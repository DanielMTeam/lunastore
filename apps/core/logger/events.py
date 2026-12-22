# event formatters and dispatcher for telegram logger

from __future__ import annotations

import contextvars
import hashlib
import logging
from contextlib import contextmanager
from typing import Any, Iterable

from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.utils.translation import gettext_noop

from .config import (
    get_admin_base_url,
    is_category_enabled,
    is_sensitive_setting,
)
from .formatting import Field, Link, build_message, truncate
from .translations import (
    ACCESS_ROLES,
    APP_REPORT_REASONS,
    NOSPAM_ACTIONS,
    REGISTRATION_SOURCES,
    REQUEST_ORIGINS,
    SHIELD_TRIGGERS,
    resolve_lang,
    t,
    translate_choice,
    translate_model_name,
)
from .urls import (
    build_admin_change_url,
    build_admin_changelist_url,
    build_admin_index_url,
    build_admin_object_url,
    build_site_url,
)

logger = logging.getLogger("core")

_REQUEST_APPROVED_KEYS = {
    "app_create": gettext_noop("TG_LOG_EVENT_REQUEST_APPROVED_APP_CREATE"),
    "app_edit": gettext_noop("TG_LOG_EVENT_REQUEST_APPROVED_APP_EDIT"),
    "dist_create": gettext_noop("TG_LOG_EVENT_REQUEST_APPROVED_DIST_CREATE"),
    "dist_edit": gettext_noop("TG_LOG_EVENT_REQUEST_APPROVED_DIST_EDIT"),
}
_REQUEST_AUTO_APPROVED_KEYS = {
    "app_create": gettext_noop("TG_LOG_EVENT_REQUEST_AUTO_APPROVED_APP_CREATE"),
    "app_edit": gettext_noop("TG_LOG_EVENT_REQUEST_AUTO_APPROVED_APP_EDIT"),
    "dist_create": gettext_noop("TG_LOG_EVENT_REQUEST_AUTO_APPROVED_DIST_CREATE"),
    "dist_edit": gettext_noop("TG_LOG_EVENT_REQUEST_AUTO_APPROVED_DIST_EDIT"),
}
_REQUEST_REJECTED_KEYS = {
    "app_create": gettext_noop("TG_LOG_EVENT_REQUEST_REJECTED_APP_CREATE"),
    "app_edit": gettext_noop("TG_LOG_EVENT_REQUEST_REJECTED_APP_EDIT"),
    "dist_create": gettext_noop("TG_LOG_EVENT_REQUEST_REJECTED_DIST_CREATE"),
    "dist_edit": gettext_noop("TG_LOG_EVENT_REQUEST_REJECTED_DIST_EDIT"),
}
_REPORT_HANDLED_KEYS = {
    ("app_report", True): gettext_noop("TG_LOG_EVENT_APP_REPORT_RESOLVED"),
    ("app_report", False): gettext_noop("TG_LOG_EVENT_APP_REPORT_DISMISSED"),
    ("problem_report", True): gettext_noop("TG_LOG_EVENT_PROBLEM_REPORT_RESOLVED"),
    ("problem_report", False): gettext_noop("TG_LOG_EVENT_PROBLEM_REPORT_DISMISSED"),
}

_suppress_log_entry_var: contextvars.ContextVar[int] = contextvars.ContextVar(
    "telegram_suppress_log_entry",
    default=0,
)


@contextmanager
def suppress_log_entry_telegram():
    # mutes LogEntry post_save mirroring when a richer event is already sent
    token = _suppress_log_entry_var.set(_suppress_log_entry_var.get() + 1)
    try:
        yield
    finally:
        _suppress_log_entry_var.reset(token)


def is_log_entry_telegram_suppressed() -> bool:
    return _suppress_log_entry_var.get() > 0


def record_admin_log(
    user: Any,
    obj: Any,
    change_message: str,
    action_flag: int = CHANGE,
) -> LogEntry | None:
    # writes LogEntry for django admin history without duplicate tg ping
    if user is None or getattr(user, "pk", None) is None or obj is None:
        return None
    try:
        ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
        with suppress_log_entry_telegram():
            return LogEntry.objects.create(
                user_id=user.pk,
                content_type_id=ct.pk,
                object_id=str(getattr(obj, "pk", "") or ""),
                object_repr=str(obj)[:200],
                action_flag=action_flag,
                change_message=change_message,
            )
    except Exception as exc:
        logger.warning("Failed to record admin LogEntry: %s", exc)
        return None


def record_admin_logs(
    user: Any,
    objs: Iterable[Any],
    change_message: str,
    action_flag: int = CHANGE,
) -> int:
    # bulk insert LogEntry rows for batch admin actions (1 query, no post_save echo)
    items = [obj for obj in objs if obj is not None]
    if user is None or getattr(user, "pk", None) is None or not items:
        return 0
    try:
        ct = ContentType.objects.get_for_model(items[0], for_concrete_model=False)
        entries = [
            LogEntry(
                user_id=user.pk,
                content_type_id=ct.pk,
                object_id=str(getattr(obj, "pk", "") or ""),
                object_repr=str(obj)[:200],
                action_flag=action_flag,
                change_message=change_message,
            )
            for obj in items
        ]
        LogEntry.objects.bulk_create(entries)
        return len(entries)
    except Exception as exc:
        logger.warning("Failed to bulk-record admin LogEntry: %s", exc)
        return 0


def _join_preview(items: list[str], limit: int = 15) -> str:
    shown = ", ".join(items[:limit])
    return f"{shown}…" if len(items) > limit else shown


def _cache_key(prefix: str, *parts: Any) -> str:
    raw = "|".join(str(p) for p in parts).encode("utf-8", errors="replace")
    return f"{prefix}_{hashlib.sha256(raw).hexdigest()[:16]}"


def _bump_rate_bucket(key: str, limit: int, ttl: int) -> bool:
    # returns true if within budget, false once limit is exceeded
    if cache.add(key, 1, timeout=ttl):
        return True
    try:
        count = int(cache.incr(key))
    except Exception:
        cache.set(key, 1, timeout=ttl)
        return True
    return count <= limit


def _username(user: Any, lang: str) -> str:
    if user is None:
        return t(gettext_noop("TG_LOG_COMMON_SYSTEM"), lang)
    name = getattr(user, "username", None) or str(user)
    uid = getattr(user, "pk", None)
    if uid is not None:
        return f"{name} (#{uid})"
    return str(name)


def _app_label_with_id(app: Any, lang: str) -> str:
    if app is None:
        return t(gettext_noop("TG_LOG_COMMON_DELETED_APP"), lang)
    title = getattr(app, "title", None) or str(app)
    app_id = getattr(app, "pk", None)
    if app_id is not None:
        return f"{title} (#{app_id})"
    return str(title)


def _entity_tags(*, app_id: Any = None, user_id: Any = None) -> list[str]:
    tags: list[str] = []
    if app_id not in (None, ""):
        tags.append(f"app_{app_id}")
    if user_id not in (None, ""):
        tags.append(f"user_{user_id}")
    return tags


def _format_setting_value(key: str, value: Any) -> str:
    if is_sensitive_setting(key):
        return "••••••"
    if value is None or value == "":
        return "—"
    return truncate(str(value), 180)


def _dispatch(category: str, message: str) -> bool:
    if not message or not is_category_enabled(category):
        return False
    try:
        from apps.core.tasks import send_telegram_notification

        send_telegram_notification(message)
        return True
    except Exception as exc:
        logger.warning("Failed to enqueue Telegram notification (%s): %s", category, exc)
        return False


class TelegramLogger:
    # incoming moderation requests
    @classmethod
    def app_create_request(cls, req: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        platforms = ""
        try:
            names = [p.name for p in req.platforms.all()]
            platforms = ", ".join(names)
        except Exception:
            pass

        fields = [
            Field(
                t(gettext_noop("TG_LOG_FIELD_TITLE"), active_lang),
                str(req.title or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang)),
            ),
            Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(getattr(req, "user", None), active_lang)),
        ]
        if platforms:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_PLATFORMS"), active_lang), platforms))

        url = build_admin_object_url(req)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_REQUEST"), active_lang), url)] if url else []
        msg = build_message(
            icon="📦",
            title=t(gettext_noop("TG_LOG_EVENT_APP_CREATE_REQUEST"), active_lang),
            fields=fields,
            links=links,
            hashtags=["moderation", "app_create", "request", *_entity_tags(user_id=getattr(req, "user_id", None))],
        )
        return _dispatch("moderation", msg)

    @classmethod
    def app_edit_request(cls, req: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        target = getattr(req, "target_application", None)
        origin = getattr(req, "request_origin", "")

        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(target, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(getattr(req, "user", None), active_lang)),
        ]
        if origin:
            fields.append(Field(
                t(gettext_noop("TG_LOG_FIELD_ORIGIN"), active_lang),
                translate_choice(REQUEST_ORIGINS, origin, active_lang),
            ))

        url = build_admin_object_url(req)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_REQUEST"), active_lang), url)] if url else []
        msg = build_message(
            icon="📝",
            title=t(gettext_noop("TG_LOG_EVENT_APP_EDIT_REQUEST"), active_lang),
            fields=fields,
            links=links,
            hashtags=[
                "moderation",
                "app_edit",
                "request",
                *_entity_tags(app_id=getattr(req, "target_application_id", None)),
            ],
        )
        return _dispatch("moderation", msg)

    @classmethod
    def dist_create_request(cls, req: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        app = getattr(req, "app", None)
        origin = getattr(req, "request_origin", "")

        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_VERSION"), active_lang), f"v{req.version}", monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(getattr(req, "user", None), active_lang)),
        ]
        if origin:
            fields.append(Field(
                t(gettext_noop("TG_LOG_FIELD_ORIGIN"), active_lang),
                translate_choice(REQUEST_ORIGINS, origin, active_lang),
            ))

        url = build_admin_object_url(req)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_REQUEST"), active_lang), url)] if url else []
        msg = build_message(
            icon="📦",
            title=t(gettext_noop("TG_LOG_EVENT_DIST_CREATE_REQUEST"), active_lang),
            fields=fields,
            links=links,
            hashtags=[
                "moderation",
                "dist_create",
                "request",
                *_entity_tags(app_id=getattr(req, "app_id", None)),
            ],
        )
        return _dispatch("moderation", msg)

    @classmethod
    def dist_edit_request(cls, req: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        target_dist = getattr(req, "target_distribution", None)
        app = getattr(target_dist, "app", None) if target_dist else getattr(req, "app", None)
        old_version = getattr(target_dist, "version", None) if target_dist else None
        version_str = f"v{old_version} → v{req.version}" if old_version else f"v{req.version}"
        origin = getattr(req, "request_origin", "")

        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_VERSION"), active_lang), version_str, monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(getattr(req, "user", None), active_lang)),
        ]
        if origin:
            fields.append(Field(
                t(gettext_noop("TG_LOG_FIELD_ORIGIN"), active_lang),
                translate_choice(REQUEST_ORIGINS, origin, active_lang),
            ))

        url = build_admin_object_url(req)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_REQUEST"), active_lang), url)] if url else []
        msg = build_message(
            icon="📝",
            title=t(gettext_noop("TG_LOG_EVENT_DIST_EDIT_REQUEST"), active_lang),
            fields=fields,
            links=links,
            hashtags=[
                "moderation",
                "dist_edit",
                "request",
                *_entity_tags(app_id=getattr(app, "pk", None)),
            ],
        )
        return _dispatch("moderation", msg)

    @classmethod
    def dev_request_created(cls, req: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), _username(getattr(req, "user", None), active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_GITHUB"), active_lang), str(getattr(req, "github", "") or "")),
            Field(t(gettext_noop("TG_LOG_FIELD_EMAIL"), active_lang), str(getattr(req, "mail", "") or ""), monospace=True),
        ]
        url = build_admin_object_url(req)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_REQUEST"), active_lang), url)] if url else []
        msg = build_message(
            icon="🧑‍💻",
            title=t(gettext_noop("TG_LOG_EVENT_DEV_REQUEST_CREATED"), active_lang),
            fields=fields,
            quote=getattr(req, "about_you", "") or "",
            quote_label=t(gettext_noop("TG_LOG_FIELD_ABOUT"), active_lang),
            links=links,
            hashtags=[
                "moderation",
                "dev_request",
                "request",
                *_entity_tags(user_id=getattr(req, "user_id", None)),
            ],
        )
        return _dispatch("moderation", msg)

    # moderation decisions (approve / auto-approve / reject)
    @classmethod
    def request_approved(
        cls,
        *,
        kind: str,
        author: Any,
        actor: Any = None,
        app_title: str = "",
        app_id: Any = None,
        version: str = "",
        target_obj: Any = None,
        auto: bool = False,
        lang: str | None = None,
    ) -> bool:
        # kind: app_create | app_edit | dist_create | dist_edit
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        title_map = _REQUEST_AUTO_APPROVED_KEYS if auto else _REQUEST_APPROVED_KEYS
        title = t(title_map.get(kind, title_map["app_create"]), active_lang)
        icon = "⚡" if auto else "✅"

        app_display = f"{app_title} (#{app_id})" if app_title and app_id else (
            app_title or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang)
        )
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), app_display),
        ]
        if version:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_VERSION"), active_lang), f"v{version}", monospace=True))
        fields.append(Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(author, active_lang)))
        if auto:
            fields.append(Field(
                t(gettext_noop("TG_LOG_FIELD_NOTE"), active_lang),
                t(gettext_noop("TG_LOG_NOTE_TRUSTED_AUTO_APPROVED"), active_lang),
            ))
        elif actor is not None:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_MODERATOR"), active_lang), _username(actor, active_lang)))

        links: list[Link] = []
        admin_url = build_admin_object_url(target_obj)
        if admin_url:
            links.append(Link(t(gettext_noop("TG_LOG_LINK_OPEN_ADMIN"), active_lang), admin_url))
        if app_id not in (None, ""):
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_SITE"), active_lang),
                build_site_url(f"/app.php?id={app_id}"),
            ))

        tags = [
            "moderation",
            kind,
            "auto_approved" if auto else "approved",
            *_entity_tags(app_id=app_id),
        ]
        msg = build_message(icon=icon, title=title, fields=fields, links=links, hashtags=tags)
        return _dispatch("moderation", msg)

    @classmethod
    def request_rejected(
        cls,
        *,
        kind: str,
        author: Any,
        actor: Any,
        app_title: str = "",
        app_id: Any = None,
        version: str = "",
        reason: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        app_display = f"{app_title} (#{app_id})" if app_title and app_id else (
            app_title or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang)
        )
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), app_display),
        ]
        if version:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_VERSION"), active_lang), f"v{version}", monospace=True))
        fields.append(Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(author, active_lang)))
        fields.append(Field(t(gettext_noop("TG_LOG_FIELD_MODERATOR"), active_lang), _username(actor, active_lang)))

        msg = build_message(
            icon="❌",
            title=t(_REQUEST_REJECTED_KEYS.get(kind, _REQUEST_REJECTED_KEYS["app_create"]), active_lang),
            fields=fields,
            quote=reason or t(gettext_noop("TG_LOG_COMMON_NOT_SPECIFIED"), active_lang),
            quote_label=t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang),
            hashtags=["moderation", kind, "rejected", *_entity_tags(app_id=app_id)],
        )
        return _dispatch("moderation", msg)

    @classmethod
    def dev_request_decision(
        cls,
        *,
        approved: bool,
        target_user: Any,
        actor: Any,
        reason: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("moderation"):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), _username(target_user, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_MODERATOR"), active_lang), _username(actor, active_lang)),
        ]
        links: list[Link] = []
        if target_user is not None and getattr(target_user, "pk", None) is not None:
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_USER"), active_lang),
                build_admin_change_url("user", "user", target_user.pk),
            ))
        title_key = (
            gettext_noop("TG_LOG_EVENT_DEV_REQUEST_APPROVED")
            if approved
            else gettext_noop("TG_LOG_EVENT_DEV_REQUEST_REJECTED")
        )
        msg = build_message(
            icon="✅" if approved else "❌",
            title=t(title_key, active_lang),
            fields=fields,
            quote=(reason or None) if not approved else None,
            quote_label=t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang) if (not approved and reason) else None,
            links=links,
            hashtags=[
                "moderation",
                "dev_request",
                "approved" if approved else "rejected",
                *_entity_tags(user_id=getattr(target_user, "pk", None)),
            ],
        )
        return _dispatch("moderation", msg)

    # app and problem reports
    @classmethod
    def app_report_created(cls, report: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("reports"):
            return False
        active_lang = resolve_lang(lang)
        app = getattr(report, "app", None)
        reason_label = translate_choice(APP_REPORT_REASONS, getattr(report, "reason", ""), active_lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_REPORTER"), active_lang), _username(getattr(report, "user", None), active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang), reason_label),
        ]
        url = build_admin_object_url(report)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_REPORT"), active_lang), url)] if url else []
        if app is not None and getattr(app, "pk", None) is not None:
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_SITE"), active_lang),
                build_site_url(f"/app.php?id={app.pk}"),
            ))

        msg = build_message(
            icon="🚩",
            title=t(gettext_noop("TG_LOG_EVENT_APP_REPORT_CREATED"), active_lang),
            fields=fields,
            quote=getattr(report, "description", "") or "",
            quote_label=t(gettext_noop("TG_LOG_FIELD_DESCRIPTION"), active_lang),
            links=links,
            hashtags=["reports", "app_report", *_entity_tags(app_id=getattr(report, "app_id", None))],
        )
        return _dispatch("reports", msg)

    @classmethod
    def problem_report_created(cls, report: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("reports"):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_REPORTER"), active_lang), _username(getattr(report, "user", None), active_lang)),
        ]
        url = build_admin_object_url(report)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_REPORT"), active_lang), url)] if url else []
        msg = build_message(
            icon="⚠️",
            title=t(gettext_noop("TG_LOG_EVENT_PROBLEM_REPORT_CREATED"), active_lang),
            fields=fields,
            quote=getattr(report, "description", "") or "",
            quote_label=t(gettext_noop("TG_LOG_FIELD_DESCRIPTION"), active_lang),
            links=links,
            hashtags=[
                "reports",
                "problem_report",
                *_entity_tags(user_id=getattr(report, "user_id", None)),
            ],
        )
        return _dispatch("reports", msg)

    @classmethod
    def report_handled(
        cls,
        *,
        report_kind: str,
        resolved: bool,
        actor: Any,
        reporter: Any = None,
        app: Any = None,
        description: str = "",
        lang: str | None = None,
    ) -> bool:
        # report_kind: app_report | problem_report
        if not is_category_enabled("reports"):
            return False
        active_lang = resolve_lang(lang)
        status_key = "resolved" if resolved else "dismissed"
        title_key = _REPORT_HANDLED_KEYS[(report_kind, resolved)]

        fields: list[Field] = []
        if app is not None:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)))
        if reporter is not None:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_REPORTER"), active_lang), _username(reporter, active_lang)))
        fields.append(Field(t(gettext_noop("TG_LOG_FIELD_MODERATOR"), active_lang), _username(actor, active_lang)))

        msg = build_message(
            icon="✅" if resolved else "🗑️",
            title=t(title_key, active_lang),
            fields=fields,
            quote=description or None,
            quote_label=t(gettext_noop("TG_LOG_FIELD_DESCRIPTION"), active_lang) if description else None,
            hashtags=[
                "reports",
                report_kind,
                status_key,
                *_entity_tags(app_id=getattr(app, "pk", None)),
            ],
        )
        return _dispatch("reports", msg)

    # reviews and ai moderation
    @classmethod
    def review_pending(
        cls,
        *,
        app: Any,
        author: Any,
        rating: int,
        text: str,
        review_id: Any = None,
        ai_score: float | None = None,
        ai_flags: Iterable[str] | None = None,
        ai_reason: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("reviews"):
            return False
        active_lang = resolve_lang(lang)

        score_str = f"{ai_score:.2f}" if ai_score is not None else "N/A"
        flags_list = [str(f) for f in (ai_flags or []) if f]
        flags_str = ", ".join(flags_list) if flags_list else t(gettext_noop("TG_LOG_COMMON_NONE"), active_lang)

        if ai_reason == "ai_disabled":
            reason_display = t(gettext_noop("TG_LOG_NOTE_REVIEW_AI_DISABLED"), active_lang)
        elif ai_reason:
            reason_display = ai_reason
        else:
            reason_display = t(gettext_noop("TG_LOG_NOTE_REVIEW_MANUAL_QUEUE"), active_lang)

        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(author, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_RATING"), active_lang), f"{rating}/5 ★", monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_AI_SCORE"), active_lang), score_str, monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_FLAGS"), active_lang), flags_str),
            Field(t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang), reason_display),
        ]

        links: list[Link] = []
        if review_id not in (None, ""):
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_REVIEW"), active_lang),
                build_admin_change_url("marketplace", "pendingreview", review_id),
            ))
        else:
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_REVIEW"), active_lang),
                build_admin_changelist_url("marketplace", "pendingreview"),
            ))

        msg = build_message(
            icon="💬",
            title=t(gettext_noop("TG_LOG_EVENT_REVIEW_PENDING"), active_lang),
            fields=fields,
            quote=text,
            quote_label=t(gettext_noop("TG_LOG_FIELD_REVIEW_TEXT"), active_lang),
            links=links,
            hashtags=["reviews", "moderation", *_entity_tags(app_id=getattr(app, "pk", None))],
        )
        return _dispatch("reviews", msg)

    @classmethod
    def reviews_moderated(
        cls,
        *,
        approved: bool,
        actor: Any,
        count: int,
        review: Any = None,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("reviews") or count <= 0:
            return False
        active_lang = resolve_lang(lang)
        if count == 1 and review is not None:
            title_key = (
                gettext_noop("TG_LOG_EVENT_REVIEW_APPROVED")
                if approved
                else gettext_noop("TG_LOG_EVENT_REVIEW_REJECTED")
            )
            title = t(title_key, active_lang)
            fields = [
                Field(
                    t(gettext_noop("TG_LOG_FIELD_APP"), active_lang),
                    _app_label_with_id(getattr(review, "application", None), active_lang),
                ),
                Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(getattr(review, "user", None), active_lang)),
                Field(t(gettext_noop("TG_LOG_FIELD_MODERATOR"), active_lang), _username(actor, active_lang)),
            ]
            quote = getattr(review, "text", "") or None
            links: list[Link] = []
            if approved and getattr(review, "pk", None) is not None:
                links.append(Link(
                    t(gettext_noop("TG_LOG_LINK_OPEN_ADMIN"), active_lang),
                    build_admin_change_url("marketplace", "review", review.pk),
                ))
            tags = [
                "reviews",
                "approved" if approved else "rejected",
                *_entity_tags(app_id=getattr(review, "application_id", None)),
            ]
        else:
            title_key = (
                gettext_noop("TG_LOG_EVENT_REVIEWS_APPROVED")
                if approved
                else gettext_noop("TG_LOG_EVENT_REVIEWS_REJECTED")
            )
            title = t(title_key, active_lang, count=count)
            fields = [
                Field(t(gettext_noop("TG_LOG_FIELD_MODERATOR"), active_lang), _username(actor, active_lang)),
                Field(t(gettext_noop("TG_LOG_FIELD_COUNT"), active_lang), str(count), monospace=True),
            ]
            quote = None
            links = [Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url("marketplace", "review"),
            )]
            tags = ["reviews", "approved" if approved else "rejected"]

        msg = build_message(
            icon="✅" if approved else "🗑️",
            title=title,
            fields=fields,
            quote=quote,
            quote_label=t(gettext_noop("TG_LOG_FIELD_REVIEW_TEXT"), active_lang) if quote else None,
            links=links,
            hashtags=tags,
        )
        return _dispatch("reviews", msg)

    @classmethod
    def review_developer_reply(
        cls,
        *,
        review: Any,
        actor: Any,
        action: str,
        reply_text: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("admin_actions"):
            return False
        active_lang = resolve_lang(lang)
        meta_map = {
            "created": ("💬", gettext_noop("TG_LOG_EVENT_STAFF_DEVELOPER_REPLY_CREATED")),
            "updated": ("✏️", gettext_noop("TG_LOG_EVENT_STAFF_DEVELOPER_REPLY_UPDATED")),
            "deleted": ("🗑️", gettext_noop("TG_LOG_EVENT_STAFF_DEVELOPER_REPLY_DELETED")),
        }
        icon, title_key = meta_map.get(
            action,
            ("💬", gettext_noop("TG_LOG_EVENT_STAFF_DEVELOPER_REPLY_UPDATED")),
        )
        app = getattr(review, "application", None)
        app_id = getattr(review, "application_id", None) or getattr(app, "pk", None)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(
                t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang),
                _username(getattr(review, "user", None), active_lang),
            ),
        ]
        links: list[Link] = []
        review_pk = getattr(review, "pk", None)
        if review_pk not in (None, ""):
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_ADMIN"), active_lang),
                build_admin_change_url("marketplace", "review", review_pk),
            ))
        if app_id not in (None, ""):
            anchor = f"#rev{review_pk}" if review_pk not in (None, "") else ""
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_SITE"), active_lang),
                build_site_url(f"/app.php?id={app_id}{anchor}"),
            ))
        quote = reply_text or None
        msg = build_message(
            icon=icon,
            title=t(title_key, active_lang),
            fields=fields,
            quote=quote,
            quote_label=t(gettext_noop("TG_LOG_FIELD_MESSAGE"), active_lang) if quote else None,
            links=links,
            hashtags=[
                "admin",
                "reviews",
                "developer_reply",
                action,
                *_entity_tags(app_id=app_id, user_id=getattr(actor, "pk", None)),
            ],
        )
        return _dispatch("admin_actions", msg)

    @classmethod
    def review_ai_security_block(
        cls,
        *,
        app: Any,
        author: Any,
        reason: str,
        text: str,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security"):
            return False
        dedupe_key = _cache_key(
            "tg_ai_sec",
            getattr(author, "pk", None) or "anon",
            getattr(app, "pk", None) or "none",
        )
        if not cache.add(dedupe_key, True, timeout=60):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_AUTHOR"), active_lang), _username(author, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang), reason, monospace=True),
        ]
        msg = build_message(
            icon="🛡️",
            title=t(gettext_noop("TG_LOG_EVENT_REVIEW_AI_SECURITY_BLOCK"), active_lang),
            fields=fields,
            quote=text,
            quote_label=t(gettext_noop("TG_LOG_FIELD_REVIEW_TEXT"), active_lang),
            hashtags=[
                "security",
                "reviews",
                "prompt_injection",
                *_entity_tags(app_id=getattr(app, "pk", None), user_id=getattr(author, "pk", None)),
            ],
        )
        return _dispatch("security", msg)

    @classmethod
    def ai_moderation_error(
        cls,
        *,
        status_code: int,
        error_details: str,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("reviews"):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_HTTP_CODE"), active_lang), str(status_code), monospace=True),
            Field(
                t(gettext_noop("TG_LOG_FIELD_NOTE"), active_lang),
                t(gettext_noop("TG_LOG_NOTE_AI_FALLBACK_PENDING"), active_lang),
            ),
        ]
        msg = build_message(
            icon="⚠️",
            title=t(gettext_noop("TG_LOG_EVENT_AI_MODERATION_ERROR"), active_lang),
            fields=fields,
            quote=str(error_details or ""),
            quote_label=t(gettext_noop("TG_LOG_FIELD_ERROR"), active_lang),
            hashtags=["system", "ai_error", "reviews"],
        )
        return _dispatch("reviews", msg)

    # security and users
    @classmethod
    def format_user_ban_message(
        cls,
        ban: Any,
        *,
        actor: Any = None,
        source_label: str = "",
        lang: str | None = None,
    ) -> str:
        active_lang = resolve_lang(lang)
        target_user = getattr(ban, "user", None)
        if getattr(ban, "is_permanent", False):
            duration = t(gettext_noop("TG_LOG_COMMON_PERMANENT"), active_lang)
        elif getattr(ban, "expires_at", None):
            dt_str = ban.expires_at.strftime("%Y-%m-%d %H:%M UTC")
            duration = t(gettext_noop("TG_LOG_COMMON_UNTIL"), active_lang, dt=dt_str)
        else:
            duration = t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang)

        if getattr(ban, "ban_by_ip", False):
            ip_val = getattr(ban, "ip", None)
            yes_text = t(gettext_noop("TG_LOG_COMMON_YES"), active_lang)
            ip_ban_text = f"{yes_text} ({ip_val})" if ip_val else yes_text
        else:
            ip_ban_text = t(gettext_noop("TG_LOG_COMMON_NO"), active_lang)

        issuer = source_label or (
            _username(actor, active_lang)
            if actor is not None
            else t(gettext_noop("TG_LOG_COMMON_SYSTEM"), active_lang)
        )
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), _username(target_user, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_ISSUED_BY"), active_lang), issuer),
            Field(t(gettext_noop("TG_LOG_FIELD_DURATION"), active_lang), duration),
            Field(t(gettext_noop("TG_LOG_FIELD_IP_BAN"), active_lang), ip_ban_text),
        ]
        url = build_admin_object_url(ban)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_BAN"), active_lang), url)] if url else []
        return build_message(
            icon="🔨",
            title=t(gettext_noop("TG_LOG_EVENT_USER_BANNED"), active_lang),
            fields=fields,
            quote=getattr(ban, "reason", "") or "",
            quote_label=t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang),
            links=links,
            hashtags=["users", "ban", *_entity_tags(user_id=getattr(ban, "user_id", None))],
        )

    @classmethod
    def user_banned(
        cls,
        ban: Any,
        *,
        actor: Any = None,
        source_label: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security"):
            return False
        msg = cls.format_user_ban_message(ban, actor=actor, source_label=source_label, lang=lang)
        return _dispatch("security", msg)

    @classmethod
    def users_unbanned(
        cls,
        *,
        actor: Any,
        usernames: list[str],
        user_ids: list[int] | None = None,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security") or not usernames:
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), _join_preview(usernames)),
        ]
        tags = ["users", "unban"]
        if user_ids and len(user_ids) == 1:
            tags.append(f"user_{user_ids[0]}")
        msg = build_message(
            icon="🔓",
            title=t(gettext_noop("TG_LOG_EVENT_USERS_UNBANNED"), active_lang, count=len(usernames)),
            fields=fields,
            links=[Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url("user", "userban"),
            )],
            hashtags=tags,
        )
        return _dispatch("security", msg)

    @classmethod
    def ip_bans_removed(
        cls,
        *,
        actor: Any,
        count: int,
        usernames: list[str] | None = None,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security") or count <= 0:
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_COUNT"), active_lang), str(count), monospace=True),
        ]
        if usernames:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), _join_preview(usernames)))
        msg = build_message(
            icon="🌐",
            title=t(gettext_noop("TG_LOG_EVENT_IP_BANS_REMOVED"), active_lang, count=count),
            fields=fields,
            links=[Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url("user", "userban"),
            )],
            hashtags=["users", "ip_unban"],
        )
        return _dispatch("security", msg)

    @classmethod
    def user_2fa_disabled(
        cls,
        *,
        actor: Any,
        usernames: list[str],
        user_ids: list[int] | None = None,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security") or not usernames:
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), _join_preview(usernames)),
            Field(t(gettext_noop("TG_LOG_FIELD_COUNT"), active_lang), str(len(usernames)), monospace=True),
        ]
        tags = ["security", "twofa"]
        if user_ids and len(user_ids) == 1:
            tags.append(f"user_{user_ids[0]}")
        msg = build_message(
            icon="🔐",
            title=t(gettext_noop("TG_LOG_EVENT_USER_2FA_DISABLED"), active_lang),
            fields=fields,
            hashtags=tags,
        )
        return _dispatch("security", msg)

    @classmethod
    def format_impersonation_message(
        cls,
        *,
        started: bool,
        actor: Any,
        target_user: Any,
        target_repr: str = "",
        target_id: Any = None,
        lang: str | None = None,
    ) -> str:
        active_lang = resolve_lang(lang)
        uid = getattr(target_user, "pk", None) if target_user is not None else target_id
        account_display = (
            _username(target_user, active_lang)
            if target_user is not None
            else (
                f"{target_repr} (#{uid})"
                if uid
                else (target_repr or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang))
            )
        )
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_ACCOUNT"), active_lang), account_display),
        ]
        links: list[Link] = []
        if started and uid not in (None, ""):
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_USER"), active_lang),
                build_admin_change_url("user", "user", uid),
            ))
        title_key = (
            gettext_noop("TG_LOG_EVENT_IMPERSONATION_STARTED")
            if started
            else gettext_noop("TG_LOG_EVENT_IMPERSONATION_ENDED")
        )
        return build_message(
            icon="🔑" if started else "↩️",
            title=t(title_key, active_lang),
            fields=fields,
            links=links,
            hashtags=["security", "login_as_user", *_entity_tags(user_id=uid)],
        )

    @classmethod
    def impersonation_started(cls, actor: Any, target_user: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("security"):
            return False
        msg = cls.format_impersonation_message(
            started=True,
            actor=actor,
            target_user=target_user,
            lang=lang,
        )
        return _dispatch("security", msg)

    @classmethod
    def impersonation_ended(cls, actor: Any, target_user: Any, lang: str | None = None) -> bool:
        if not is_category_enabled("security"):
            return False
        msg = cls.format_impersonation_message(
            started=False,
            actor=actor,
            target_user=target_user,
            lang=lang,
        )
        return _dispatch("security", msg)

    @classmethod
    def format_staff_login_message(
        cls,
        *,
        success: bool,
        user: Any,
        ip: str = "",
        lang: str | None = None,
    ) -> str:
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(user, active_lang)),
            Field(
                t(gettext_noop("TG_LOG_FIELD_IP"), active_lang),
                ip or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang),
                monospace=True,
            ),
        ]
        title_key = (
            gettext_noop("TG_LOG_EVENT_STAFF_LOGIN_SUCCESS")
            if success
            else gettext_noop("TG_LOG_EVENT_STAFF_LOGIN_FAILED")
        )
        return build_message(
            icon="🔓" if success else "🚨",
            title=t(title_key, active_lang),
            fields=fields,
            hashtags=[
                "security",
                "login" if success else "login_failed",
                *_entity_tags(user_id=getattr(user, "pk", None)),
            ],
        )

    @classmethod
    def staff_login(cls, *, success: bool, user: Any, ip: str = "", lang: str | None = None) -> bool:
        if not is_category_enabled("moderator_logins"):
            return False
        msg = cls.format_staff_login_message(success=success, user=user, ip=ip, lang=lang)
        return _dispatch("moderator_logins", msg)

    @classmethod
    def nospam_shield_triggered(
        cls,
        *,
        trigger_type: str,
        trigger_value: str,
        minutes: int,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security"):
            return False
        # debounce shield alerts so bursts don't flood tg
        debounce_key = _cache_key("tg_nospam_shield", trigger_type)
        if not cache.add(debounce_key, True, timeout=max(60, int(minutes) * 60)):
            return False

        active_lang = resolve_lang(lang)
        fields = [
            Field(
                t(gettext_noop("TG_LOG_FIELD_TRIGGER"), active_lang),
                translate_choice(SHIELD_TRIGGERS, trigger_type, active_lang),
            ),
            Field(
                t(gettext_noop("TG_LOG_FIELD_MATCHED"), active_lang),
                trigger_value or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang),
                monospace=True,
            ),
            Field(
                t(gettext_noop("TG_LOG_FIELD_DURATION"), active_lang),
                t(gettext_noop("TG_LOG_NOTE_SHIELD_DURATION"), active_lang, minutes=minutes),
            ),
        ]
        msg = build_message(
            icon="🛡️",
            title=t(gettext_noop("TG_LOG_EVENT_NOSPAM_SHIELD_TRIGGERED"), active_lang),
            fields=fields,
            links=[Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url("user", "nospamevent"),
            )],
            hashtags=["security", "nospam", "shield"],
        )
        return _dispatch("security", msg)

    @classmethod
    def nospam_rule_action(
        cls,
        *,
        rule_name: str,
        action: str,
        entrypoint: str,
        ip: str | None = None,
        username: str = "",
        matched_value: str = "",
        reason: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security"):
            return False
        # throttle identical rule+ip alerts and cap per-rule burst across rotating IPs
        pair_key = _cache_key("tg_nospam_pair", rule_name, ip or username or "anon")
        if not cache.add(pair_key, True, timeout=60):
            return False
        rule_bucket_key = _cache_key("tg_nospam_rule_burst", rule_name)
        if not _bump_rate_bucket(rule_bucket_key, limit=5, ttl=60):
            return False

        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_RULE"), active_lang), rule_name),
            Field(
                t(gettext_noop("TG_LOG_FIELD_ACTION"), active_lang),
                translate_choice(NOSPAM_ACTIONS, action, active_lang),
            ),
            Field(t(gettext_noop("TG_LOG_FIELD_ENTRYPOINT"), active_lang), entrypoint, monospace=True),
        ]
        if username:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), username))
        if ip:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_IP"), active_lang), ip, monospace=True))
        if matched_value:
            fields.append(Field(
                t(gettext_noop("TG_LOG_FIELD_MATCHED"), active_lang),
                truncate(matched_value, 120),
                monospace=True,
            ))

        msg = build_message(
            icon="🛑",
            title=t(gettext_noop("TG_LOG_EVENT_NOSPAM_RULE_ACTION"), active_lang),
            fields=fields,
            quote=reason or None,
            quote_label=t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang) if reason else None,
            links=[Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url("user", "nospamevent"),
            )],
            hashtags=["security", "nospam", str(action).lower()],
        )
        return _dispatch("security", msg)

    @classmethod
    def nospam_mass_scan_applied(
        cls,
        *,
        actor: Any,
        match_type: str,
        pattern: str,
        action: str,
        stats: dict[str, int],
        reason: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security"):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_FILTER"), active_lang), f"{match_type}: {pattern}", monospace=True),
            Field(
                t(gettext_noop("TG_LOG_FIELD_ACTION"), active_lang),
                translate_choice(NOSPAM_ACTIONS, action, active_lang),
            ),
            Field(
                t(gettext_noop("TG_LOG_FIELD_RESULT"), active_lang),
                t(
                    gettext_noop("TG_LOG_NOTE_MASS_SCAN_STATS"),
                    active_lang,
                    processed=stats.get("processed", 0),
                    banned=stats.get("banned", 0),
                    deleted=stats.get("deleted", 0),
                    logged=stats.get("logged", 0),
                ),
            ),
        ]
        msg = build_message(
            icon="🧹",
            title=t(gettext_noop("TG_LOG_EVENT_NOSPAM_MASS_SCAN"), active_lang),
            fields=fields,
            quote=reason or None,
            quote_label=t(gettext_noop("TG_LOG_FIELD_REASON"), active_lang) if reason else None,
            links=[Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url("user", "nospamevent"),
            )],
            hashtags=["security", "nospam", "mass_scan"],
        )
        return _dispatch("security", msg)

    @classmethod
    def nospam_rules_toggled(
        cls,
        *,
        actor: Any,
        enabled: bool,
        rule_names: list[str],
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security") or not rule_names:
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_RULE"), active_lang), _join_preview(rule_names, limit=10)),
        ]
        title_key = (
            gettext_noop("TG_LOG_EVENT_NOSPAM_RULES_ENABLED")
            if enabled
            else gettext_noop("TG_LOG_EVENT_NOSPAM_RULES_DISABLED")
        )
        msg = build_message(
            icon="🟢" if enabled else "⚪",
            title=t(title_key, active_lang, count=len(rule_names)),
            fields=fields,
            links=[Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url("user", "nospamrule"),
            )],
            hashtags=["security", "nospam", "rules"],
        )
        return _dispatch("security", msg)

    @classmethod
    def app_access_changed(
        cls,
        *,
        app: Any,
        actor: Any,
        target_user: Any,
        previous_role: str,
        new_role: str,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("security"):
            return False
        active_lang = resolve_lang(lang)
        prev_label = translate_choice(ACCESS_ROLES, previous_role, active_lang)
        new_label = translate_choice(ACCESS_ROLES, new_role, active_lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_APP"), active_lang), _app_label_with_id(app, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_TARGET_USER"), active_lang), _username(target_user, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_ROLE"), active_lang), f"{prev_label} → {new_label}"),
        ]
        links: list[Link] = []
        app_url = build_admin_object_url(app)
        if app_url:
            links.append(Link(t(gettext_noop("TG_LOG_LINK_OPEN_ADMIN"), active_lang), app_url))
        msg = build_message(
            icon="🔑",
            title=t(gettext_noop("TG_LOG_EVENT_APP_ACCESS_CHANGED"), active_lang),
            fields=fields,
            links=links,
            hashtags=[
                "apps",
                "access",
                "security",
                *_entity_tags(app_id=getattr(app, "pk", None), user_id=getattr(target_user, "pk", None)),
            ],
        )
        return _dispatch("security", msg)

    @classmethod
    def user_registered(
        cls,
        user: Any,
        *,
        source: str = "site",
        ip: str = "",
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("registrations"):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_USER"), active_lang), _username(user, active_lang)),
            Field(
                t(gettext_noop("TG_LOG_FIELD_SOURCE"), active_lang),
                translate_choice(REGISTRATION_SOURCES, source, active_lang),
            ),
        ]
        if ip:
            fields.append(Field(t(gettext_noop("TG_LOG_FIELD_IP"), active_lang), ip, monospace=True))
        url = build_admin_object_url(user)
        links = [Link(t(gettext_noop("TG_LOG_LINK_OPEN_USER"), active_lang), url)] if url else []
        msg = build_message(
            icon="👤",
            title=t(gettext_noop("TG_LOG_EVENT_USER_REGISTERED"), active_lang),
            fields=fields,
            links=links,
            hashtags=["users", "registration", *_entity_tags(user_id=getattr(user, "pk", None))],
        )
        return _dispatch("registrations", msg)

    # safedelete trash ops
    @classmethod
    def trash_action(
        cls,
        *,
        restored: bool,
        actor: Any,
        model: Any,
        items: list[str],
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("admin_actions") or not items:
            return False
        active_lang = resolve_lang(lang)
        meta = getattr(model, "_meta", None)
        model_slug = getattr(meta, "model_name", "") if meta else ""
        app_label = getattr(meta, "app_label", "") if meta else ""
        model_display = translate_model_name(
            model_slug,
            fallback=str(getattr(meta, "verbose_name", "") or ""),
            lang=active_lang,
        )
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_SECTION"), active_lang), model_display),
            Field(t(gettext_noop("TG_LOG_FIELD_OBJECT"), active_lang), _join_preview(items, limit=10)),
        ]
        links = []
        if app_label and model_slug:
            links.append(Link(
                t(gettext_noop("TG_LOG_LINK_OPEN_LIST"), active_lang),
                build_admin_changelist_url(app_label, model_slug),
            ))
        title_key = (
            gettext_noop("TG_LOG_EVENT_TRASH_RESTORED")
            if restored
            else gettext_noop("TG_LOG_EVENT_TRASH_HARD_DELETED")
        )
        msg = build_message(
            icon="♻️" if restored else "🔥",
            title=t(title_key, active_lang, count=len(items)),
            fields=fields,
            links=links,
            hashtags=["admin", "trash_restore" if restored else "hard_delete"],
        )
        return _dispatch("admin_actions", msg)

    # system: constance settings, broadcasts, test ping
    @classmethod
    def setting_changed(
        cls,
        *,
        key: str,
        old_value: Any,
        new_value: Any,
        lang: str | None = None,
    ) -> bool:
        if old_value == new_value:
            return False
        if not is_category_enabled("system"):
            return False
        active_lang = resolve_lang(lang)
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_SETTING"), active_lang), str(key), monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_OLD_VALUE"), active_lang), _format_setting_value(key, old_value), monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_NEW_VALUE"), active_lang), _format_setting_value(key, new_value), monospace=True),
        ]
        msg = build_message(
            icon="⚙️",
            title=t(gettext_noop("TG_LOG_EVENT_SETTING_CHANGED"), active_lang),
            fields=fields,
            hashtags=["system", "settings"],
        )
        return _dispatch("system", msg)

    @classmethod
    def broadcast_sent(
        cls,
        *,
        actor: Any,
        title: str,
        content: str,
        level: str,
        recipient_count: int,
        target_user_id: Any = None,
        lang: str | None = None,
    ) -> bool:
        if not is_category_enabled("system"):
            return False
        active_lang = resolve_lang(lang)
        if target_user_id not in (None, ""):
            recipients_str = f"User #{target_user_id}"
        else:
            all_active = t(gettext_noop("TG_LOG_COMMON_ALL_ACTIVE_USERS"), active_lang)
            recipients_str = f"{all_active} ({recipient_count})"

        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), _username(actor, active_lang)),
            Field(t(gettext_noop("TG_LOG_FIELD_RECIPIENTS"), active_lang), recipients_str),
            Field(t(gettext_noop("TG_LOG_FIELD_LEVEL"), active_lang), str(level), monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_TITLE"), active_lang), str(title)),
        ]
        msg = build_message(
            icon="📢",
            title=t(gettext_noop("TG_LOG_EVENT_BROADCAST_SENT"), active_lang),
            fields=fields,
            quote=content,
            quote_label=t(gettext_noop("TG_LOG_FIELD_MESSAGE"), active_lang),
            hashtags=["system", "broadcast", *_entity_tags(user_id=target_user_id)],
        )
        return _dispatch("system", msg)

    @classmethod
    def build_test_message(cls, lang: str | None = None) -> str:
        active_lang = resolve_lang(lang)
        admin_index = build_admin_index_url()
        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_LANGUAGE"), active_lang), active_lang, monospace=True),
            Field(t(gettext_noop("TG_LOG_FIELD_ADMIN_URL"), active_lang), get_admin_base_url(), monospace=True),
            Field(
                t(gettext_noop("TG_LOG_FIELD_NOTE"), active_lang),
                t(gettext_noop("TG_LOG_NOTE_TEST_OK"), active_lang),
            ),
        ]
        return build_message(
            icon="🧪",
            title=t(gettext_noop("TG_LOG_EVENT_TEST_MESSAGE"), active_lang),
            fields=fields,
            links=[Link(t(gettext_noop("TG_LOG_LINK_OPEN_ADMIN"), active_lang), admin_index)],
            hashtags=["system", "test"],
        )
