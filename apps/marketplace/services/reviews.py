# shared review submit/delete logic for web and api

from dataclasses import dataclass
from functools import partial
import logging

from constance import config
from django.db import IntegrityError, transaction

from apps.analytics.services import track_app_rate
from apps.core.logger import TelegramLogger
from apps.marketplace.models import Application, Review
from apps.marketplace.services.ai_moderation import moderate_review_text
from apps.marketplace.tasks import moderate_review_task

logger = logging.getLogger(__name__)


class ReviewsDisabledError(Exception):
    pass


@dataclass
class ReviewSubmissionResult:
    review: Review | None
    created: bool
    status: str
    outcome: str  # "rating_saved" | "approved" | "pending" | "rejected"


def submit_review(
    user,
    application: Application,
    *,
    rating: int,
    text: str = "",
    request=None,
    moderate_fn=None,
) -> ReviewSubmissionResult:
    # validate, run ai moderation outside db transaction, and upsert review
    if not application.allow_reviews:
        raise ReviewsDisabledError("Reviews are disabled for this application.")

    review_text = (text or "").strip()[:2000]
    status = Review.STATUS_APPROVED
    ai_score = None
    ai_flags: list[str] = []
    ai_reason = ""
    ai_raw_response = None
    should_enqueue_async = False
    should_notify_pending = False
    outcome = "rating_saved"

    if review_text:
        # run ai moderation before opening a db transaction
        ai_enabled = getattr(config, "AI_MODERATION_ENABLED", True)
        fast_path = getattr(config, "AI_MODERATION_FAST_PATH", True)
        moderator = moderate_fn or moderate_review_text

        if ai_enabled and fast_path:
            result = moderator(review_text, app_title=application.title)
            if result.reason == "service_error" or (result.decision == "pending" and result.score is None):
                status = Review.STATUS_PENDING
                outcome = "pending"
                ai_reason = result.reason or "service_error"
                if result.reason == "service_error":
                    should_enqueue_async = True
                else:
                    should_notify_pending = True
            elif result.decision == Review.STATUS_REJECTED:
                logger.info(
                    "Review for app %s by user %s rejected by AI: flags=%s, score=%s, reason=%s",
                    application.id,
                    user.id,
                    result.flags,
                    result.score,
                    result.reason,
                )
                if "prompt_injection" in (result.flags or []):
                    TelegramLogger.review_ai_security_block(
                        app=application,
                        author=user,
                        reason=result.reason or "prompt_injection",
                        text=review_text,
                    )
                return ReviewSubmissionResult(
                    review=None,
                    created=False,
                    status=Review.STATUS_REJECTED,
                    outcome="rejected",
                )
            elif result.decision == Review.STATUS_APPROVED:
                status = Review.STATUS_APPROVED
                outcome = "approved"
                ai_score = result.score
                ai_flags = result.flags
                ai_reason = result.reason
                ai_raw_response = result.raw_response
            else:  # pending (borderline score)
                status = Review.STATUS_PENDING
                outcome = "pending"
                ai_score = result.score
                ai_flags = result.flags
                ai_reason = result.reason
                ai_raw_response = result.raw_response
                should_notify_pending = True
        elif ai_enabled:
            status = Review.STATUS_PENDING
            outcome = "pending"
            should_enqueue_async = True
        else:
            status = Review.STATUS_PENDING
            outcome = "pending"
            ai_reason = "ai_disabled"
            should_notify_pending = True

    review_defaults = {
        "rating": rating,
        "text": review_text,
        "status": status,
        "ai_score": ai_score,
        "ai_flags": ai_flags,
        "ai_reason": ai_reason,
        "ai_raw_response": ai_raw_response,
    }

    # retry once on concurrent upsert race
    for attempt in range(2):
        try:
            with transaction.atomic():
                review, created = Review.objects.update_or_create(
                    application=application,
                    user=user,
                    defaults=review_defaults,
                )
                if should_enqueue_async:
                    transaction.on_commit(
                        partial(moderate_review_task.enqueue, review.id),
                        robust=True,
                    )
            break
        except IntegrityError:
            if attempt == 1:
                raise

    if should_notify_pending:
        TelegramLogger.review_pending(
            app=application,
            author=user,
            rating=rating,
            text=review_text,
            review_id=review.id,
            ai_score=ai_score,
            ai_flags=ai_flags,
            ai_reason=ai_reason,
        )

    if request is not None:
        track_app_rate(request, app_id=application.pk, rating=rating)

    return ReviewSubmissionResult(
        review=review,
        created=created,
        status=status,
        outcome=outcome,
    )


def can_reply_to_review(user, application: Application) -> bool:
    if not user or not user.is_authenticated:
        return False
    if application.user_id and user.pk == application.user_id:
        return True
    if not getattr(config, "ALLOW_STAFF_DEVELOPER_REPLIES", False):
        return False
    return bool(user.is_staff or user.has_perm("marketplace.change_review"))


def can_delete_review_reply(user, review: Review) -> bool:
    if not user or not user.is_authenticated:
        return False
    if review.application.user_id and user.pk == review.application.user_id:
        return True
    if review.developer_reply_by_id and user.pk == review.developer_reply_by_id:
        return True
    return bool(user.is_staff or user.has_perm("marketplace.delete_review"))


def can_moderate_review_replies(user, application: Application) -> bool:
    if not user or not user.is_authenticated:
        return False
    if application.user_id and user.pk == application.user_id:
        return True
    return bool(user.is_staff or user.has_perm("marketplace.delete_review"))


def delete_user_review(user, application_id: int) -> bool:
    # delete user's own review and refresh rating cache
    review = (
        Review.objects.select_related("application")
        .filter(application_id=application_id, user=user)
        .first()
    )
    if review is None:
        return False
    with transaction.atomic():
        review.delete()
    return True
