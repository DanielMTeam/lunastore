"""Background tasks for marketplace app."""

import logging

from django.tasks import task

from apps.core.logger import TelegramLogger

logger = logging.getLogger(__name__)


@task()
def moderate_review_task(review_id: int) -> None:
    """Asynchronously evaluate and moderate a review using the AI moderation service."""
    from .models import Review
    from .services.ai_moderation import moderate_review_text

    review = Review.objects.select_related("application", "user").filter(id=review_id).first()
    if not review:
        logger.warning("moderate_review_task: Review #%d not found", review_id)
        return

    # If the review already has no text, it is simply an approved rating
    if not review.text or not review.text.strip():
        if review.status != Review.STATUS_APPROVED:
            review.status = Review.STATUS_APPROVED
            review.save(update_fields=["status", "updated_at"])
        return

    result = moderate_review_text(
        text=review.text,
        app_title=review.application.title,
    )

    if result.decision == Review.STATUS_REJECTED:
        app = review.application
        logger.info(
            "AI Moderation for Review #%d: rejected (score=%s, reason=%s), deleting",
            review.id,
            result.score,
            result.reason,
        )
        if "prompt_injection" in (result.flags or []):
            TelegramLogger.review_ai_security_block(
                app=app,
                author=review.user,
                reason=result.reason or "prompt_injection",
                text=review.text,
            )
        review.delete()
        if app:
            app.update_rating_cache()
        return

    review.ai_score = result.score
    review.ai_flags = result.flags
    review.ai_reason = result.reason
    review.ai_raw_response = result.raw_response
    review.status = result.decision
    review.save()
    if review.status == Review.STATUS_APPROVED:
        review.application.update_rating_cache()

    logger.info(
        "AI Moderation for Review #%d: status=%s, score=%s, model=%s",
        review.id,
        result.decision,
        result.score,
        result.model_used,
    )

    # For borderline / pending cases, alert the moderators in Telegram
    if result.decision == Review.STATUS_PENDING:
        TelegramLogger.review_pending(
            app=review.application,
            author=review.user,
            rating=review.rating,
            text=review.text,
            review_id=review.id,
            ai_score=result.score,
            ai_flags=result.flags,
            ai_reason=result.reason or "",
        )
