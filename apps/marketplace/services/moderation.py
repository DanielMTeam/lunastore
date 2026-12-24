"""Shared moderation logic for publish/edit requests.

The approval recipes used to live inline in the admin actions. They are moved
here so the very same code path can be triggered automatically right after a
request is created, for authors marked as trusted (``User.is_trusted``).

Every approval - manual or automatic - keeps the usual audit trail:

* ``django.contrib.admin.models.LogEntry`` is written with the ``status
  approved: ...`` message, which ``apps.core.signals.notify_on_admin_action``
  picks up and mirrors to the moderator Telegram chat;
* an extra, explicitly labelled Telegram message is sent for automatic
  approvals so moderators can tell them apart from their own actions;
* the author still receives the regular in-app notification.
"""

from django.conf import settings
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from safedelete.models import HARD_DELETE

import logging

from apps.core.logger import (
    AUTO_APPROVAL_MARKER,
    TelegramLogger,
    suppress_log_entry_telegram,
)
from apps.core.tasks import send_notification
from .distribution_metadata import (
    MAX_DISTRIBUTION_DEPENDENCIES,
    eligible_dependency_distributions_qs,
    has_dependency_cycle,
    is_windows_phone_platforms,
)
from .distributions import community_request_is_current, normalize_distribution_language_fields

from ..models import (
    Application,
    AppCreateRequests,
    AppEditRequests,
    Distribution,
    DistributionCreateRequests,
    DistributionEditRequests,
)


STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"

APP_TRANS_FIELDS = ("title", "description", "requirements", "slogan")

DEFAULT_APPROVAL_LOG_MESSAGE = "status approved: Одобрена заявка"

APPROVAL_LOG_MESSAGES = {
    AppCreateRequests: "status approved: Одобрена заявка на приложение",
    AppEditRequests: "status approved: Одобрена заявка на изменение приложения",
    DistributionCreateRequests: "status approved: Одобрена заявка на дистрибуцию",
    DistributionEditRequests:
        "status approved: Одобрена заявка на изменение дистрибуции",
}

logger = logging.getLogger(__name__)


def is_trusted_user(user) -> bool:
    """True when the given user is allowed to skip human moderation."""
    if user is None:
        return False
    return bool(getattr(user, "is_trusted", False))


def is_eligible_for_auto_approval(req) -> bool:
    if getattr(req, "status", None) != STATUS_PENDING:
        return False
    if isinstance(req, AppEditRequests):
        target = getattr(req, "target_application", None)
        if target is None:
            return False
        if req.user_id != target.user_id and req.request_origin not in ("admin", "editor"):
            return False
    elif isinstance(req, (DistributionCreateRequests, DistributionEditRequests)):
        app = getattr(req, "app", None)
        if app is None:
            return False
        if req.user_id != app.user_id and req.request_origin != "admin":
            return False
    return is_trusted_user(getattr(req, "user", None))


def _copy_app_translations(source, target) -> None:
    for field in APP_TRANS_FIELDS:
        for lang_code, _ in settings.LANGUAGES:
            lang_field = f"{field}_{lang_code}"
            setattr(target, lang_field, getattr(source, lang_field, None))


def _copy_changelog_translations(source, target, only_if_present=False) -> None:
    for lang_code, _ in settings.LANGUAGES:
        lang_field = f"changelog_{lang_code}"
        if only_if_present and not hasattr(source, lang_field):
            continue
        setattr(target, lang_field, getattr(source, lang_field, None))


def _mark_approved(req) -> None:
    req.status = STATUS_APPROVED
    req.save()


def _push_user_notification(req, title_key, content_key, context) -> None:
    send_notification.enqueue(
        user_id=req.user.id,
        title_key=title_key,
        content_key=content_key,
        context=context,
        meta={"icon": "help.png"},
    )


def _log_approval(req, actor=None, auto=False) -> LogEntry:
    # write LogEntry for admin history; tg message is sent once via TelegramLogger
    change_message = APPROVAL_LOG_MESSAGES.get(
        type(req),
        DEFAULT_APPROVAL_LOG_MESSAGE)

    if auto:
        change_message = f"{change_message} ({AUTO_APPROVAL_MARKER}: доверенный автор)"

    with suppress_log_entry_telegram():
        return LogEntry.objects.create(
            user_id=actor.id if actor is not None else None,
            content_type_id=ContentType.objects.get_for_model(req).pk,
            object_id=str(req.id),
            object_repr=str(req),
            action_flag=CHANGE,
            change_message=change_message,
        )


def approve_app_create_request(req, actor=None, auto=False):
    """Materialize an ``Application`` out of an ``AppCreateRequests``.

    Returns the created ``Application``, or ``None`` when the request was
    already approved (or is otherwise not processable).
    """
    if req.status == STATUS_APPROVED or not req.platforms.exists():
        return None

    parent_app = None
    if req.parent_app_id:
        parent_app = Application.objects.filter(pk=req.parent_app_id).first()
        if parent_app is None or parent_app.parent_app_id is not None or parent_app.is_under_dmca:
            return None

    app = Application(
        user=req.user,
        parent_app=parent_app,
        price=req.price,
        icon_id=req.icon_id,
        icon_path=req.icon_path,
        screenshots=req.screenshots,
        developer_site=req.developer_site,
        original_author=req.original_author,
        is_demo=req.is_demo,
        is_private=req.is_private,
        has_addons=False if parent_app is not None else req.has_addons,
    )
    _copy_app_translations(req, app)

    app.save()
    app.categories.set(req.categories.all())
    app.platforms.set(req.platforms.all())
    app.badges.set(req.badges.all())

    _mark_approved(req)
    _push_user_notification(
        req,
        "NOTIF_APPREQ_ACCEPTED_TITLE",
        "NOTIF_APPREQ_ACCEPTED_DESCRIPTION",
        {"app_name": app.title},
    )
    _log_approval(req, actor=actor, auto=auto)
    TelegramLogger.request_approved(
        kind="app_create",
        author=req.user,
        actor=actor,
        app_title=str(app.title),
        app_id=app.pk,
        target_obj=app,
        auto=auto,
    )

    req.delete()
    return app


@transaction.atomic
def approve_app_edit_request(req, actor=None, auto=False):
    """Apply an ``AppEditRequests`` to its target application.

    Returns the updated ``Application``, or ``None`` when the request was
    already approved or the target application is gone.
    """
    app = Application.objects.select_for_update().filter(pk=req.target_application_id).first()
    if app is None:
        return None
    req = AppEditRequests.objects.select_for_update().filter(pk=req.pk, status=STATUS_PENDING).first()
    if req is None:
        return None

    if req.target_application_id != app.pk or not community_request_is_current(req, app, target=app):
        return None

    selected = set(req.platforms.values_list("pk", flat=True))
    used = app.distributions.values_list("platform_id", "platforms__pk")
    if not selected or any(pk not in selected for pair in used for pk in pair if pk is not None):
        return None

    app.categories.set(req.categories.all())
    app.platforms.set(req.platforms.all())
    app.original_author = req.original_author
    app.price = req.price
    app.is_demo = req.is_demo
    app.developer_site = req.developer_site
    if (req.user_id == app.user_id or req.request_origin == "admin") and not app.community_protected:
        app.is_private = req.is_private

    if req.icon_path:
        app.icon_id = req.icon_id
        app.icon_path = req.icon_path
    if req.request_origin != "editor" and req.screenshots is not None:
        app.screenshots = req.screenshots

    # Review settings are saved on submission; an older request must not replay them.
    _copy_app_translations(req, app)
    app.save()

    _mark_approved(req)
    _push_user_notification(
        req,
        "NOTIF_APPEDITREQ_ACCEPTED_TITLE",
        "NOTIF_APPEDITREQ_ACCEPTED_DESCRIPTION",
        {"app_name": req.title},
    )
    _log_approval(req, actor=actor, auto=auto)
    TelegramLogger.request_approved(
        kind="app_edit",
        author=req.user,
        actor=actor,
        app_title=str(req.title or app.title),
        app_id=app.pk,
        target_obj=app,
        auto=auto,
    )

    req.delete()
    return app


@transaction.atomic
def approve_dist_create_request(req, actor=None, auto=False):
    """Materialize a ``Distribution`` out of a ``DistributionCreateRequests``.

    Returns the created ``Distribution``, or ``None`` when the request was
    already approved.
    """
    app = Application.objects.select_for_update().filter(pk=req.app_id).first()
    if app is None:
        return None
    req = DistributionCreateRequests.objects.select_for_update().filter(pk=req.pk, status=STATUS_PENDING).first()
    if req is None:
        return None

    if req.app_id != app.pk or not community_request_is_current(req, app):
        return None
    platforms = req.display_platforms
    if not platforms or app.platforms.filter(pk__in=[p.pk for p in platforms]).count() != len(platforms):
        return None

    is_wp = is_windows_phone_platforms(platforms)
    dist_language, dist_is_default = normalize_distribution_language_fields(
        getattr(req, "language", "all"), getattr(req, "is_default", False)
    )
    dist = Distribution(
        app=req.app,
        platform=req.platform,
        version=req.version,
        cdn_file_id=req.cdn_file_id,
        url=req.url,
        package_family_name=req.package_family_name if is_wp else "",
        language=dist_language,
        is_default=dist_is_default,
    )
    dist.lunabox_manifest = req.lunabox_manifest
    _copy_changelog_translations(req, dist)

    dist.save()
    dist.platforms.set(platforms)
    if is_wp:
        valid_dep_ids = list(
            eligible_dependency_distributions_qs()
            .filter(pk__in=req.dependencies.values("pk"))
            .values_list("pk", flat=True)[:MAX_DISTRIBUTION_DEPENDENCIES]
        )
        dist.dependencies.set(valid_dep_ids)

    _mark_approved(req)
    _push_user_notification(
        req,
        "NOTIF_DISTREQ_ACCEPTED_TITLE",
        "NOTIF_DISTREQ_ACCEPTED_DESCRIPTION",
        {"app_name": req.app.title, "version": req.version},
    )
    _log_approval(req, actor=actor, auto=auto)
    TelegramLogger.request_approved(
        kind="dist_create",
        author=req.user,
        actor=actor,
        app_title=str(req.app.title),
        app_id=req.app_id,
        version=str(req.version),
        target_obj=dist,
        auto=auto,
    )

    req.delete(force_policy=HARD_DELETE)
    return dist


@transaction.atomic
def approve_dist_edit_request(req, actor=None, auto=False):
    """Apply a ``DistributionEditRequests`` to its target distribution.

    Returns the updated ``Distribution``, or ``None`` when the request was
    already approved or the target distribution is gone.
    """
    app = Application.objects.select_for_update().filter(pk=req.app_id).first()
    if app is None:
        return None
    req = DistributionEditRequests.objects.select_for_update().filter(pk=req.pk, status=STATUS_PENDING).first()
    if req is None:
        return None

    dist = Distribution.objects.select_for_update().filter(pk=req.target_distribution_id, app_id=req.app_id).first()
    if req.app_id != app.pk or dist is None or not community_request_is_current(req, app, target=dist):
        return None
    platforms = req.display_platforms
    if not platforms or app.platforms.filter(pk__in=[p.pk for p in platforms]).count() != len(platforms):
        return None

    is_wp = is_windows_phone_platforms(platforms)
    dist.platform = req.platform
    dist.version = req.version
    dist.url = req.url
    dist.lunabox_manifest = req.lunabox_manifest
    dist.package_family_name = req.package_family_name if is_wp else ""
    dist_language, dist_is_default = normalize_distribution_language_fields(
        getattr(req, "language", "all"), getattr(req, "is_default", False)
    )
    dist.language = dist_language
    dist.is_default = dist_is_default

    if req.cdn_file_id:
        dist.cdn_file_id = req.cdn_file_id

    _copy_changelog_translations(req, dist, only_if_present=True)
    dist.save()
    dist.platforms.set(platforms)
    if is_wp:
        candidate_ids = list(
            eligible_dependency_distributions_qs()
            .filter(pk__in=req.dependencies.values("pk"))
            .exclude(pk=dist.pk)
            .values_list("pk", flat=True)[:MAX_DISTRIBUTION_DEPENDENCIES]
        )
        # single bfs check first; filter per item only when a cycle is detected
        if candidate_ids and has_dependency_cycle(dist.pk, candidate_ids):
            safe_ids = [dep_id for dep_id in candidate_ids if not has_dependency_cycle(dist.pk, [dep_id])]
        else:
            safe_ids = candidate_ids
        dist.dependencies.set(safe_ids)
    else:
        dist.dependencies.clear()

    _mark_approved(req)
    _push_user_notification(
        req,
        "NOTIF_DISTEDITREQ_ACCEPTED_TITLE",
        "NOTIF_DISTEDITREQ_ACCEPTED_DESCRIPTION",
        {"app_name": req.app.title, "version": req.version},
    )
    _log_approval(req, actor=actor, auto=auto)
    TelegramLogger.request_approved(
        kind="dist_edit",
        author=req.user,
        actor=actor,
        app_title=str(req.app.title),
        app_id=req.app_id,
        version=str(req.version),
        target_obj=dist,
        auto=auto,
    )

    req.delete(force_policy=HARD_DELETE)
    return dist


APPROVERS = {
    AppCreateRequests: approve_app_create_request,
    AppEditRequests: approve_app_edit_request,
    DistributionCreateRequests: approve_dist_create_request,
    DistributionEditRequests: approve_dist_edit_request,
}


def _notify_manual_fallback(req) -> None:
    notifier = {
        AppCreateRequests: TelegramLogger.app_create_request,
        AppEditRequests: TelegramLogger.app_edit_request,
        DistributionCreateRequests: TelegramLogger.dist_create_request,
        DistributionEditRequests: TelegramLogger.dist_edit_request,
    }.get(type(req))
    if notifier is not None:
        notifier(req)


def auto_approve_request(req):
    """Approve ``req`` right away when its author is a trusted one.

    Returns the created/updated ``Application``/``Distribution`` on success, or
    ``None`` when the request has to wait for a human moderator. Never raises:
    a failure to auto-approve must not break the submit form.
    """
    if not is_eligible_for_auto_approval(req):
        return None

    approver = APPROVERS.get(type(req))
    if approver is None:
        return None

    try:
        result = approver(req, actor=req.user, auto=True)
        if result is None:
            _notify_manual_fallback(req)
        return result
    except Exception:
        logger.exception(
            "Auto approval of %s #%s failed, "
            "falling back to manual moderation",
            type(req).__name__,
            req.pk,
        )
        _notify_manual_fallback(req)
        return None
