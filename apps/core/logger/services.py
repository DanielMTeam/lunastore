# django admin LogEntry -> telegram formatter

from __future__ import annotations

import re

from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.utils.translation import gettext_noop

from .events import (
    TelegramLogger,
    _REQUEST_APPROVED_KEYS,
    _REQUEST_AUTO_APPROVED_KEYS,
)
from .formatting import Field, Link, build_message
from .translations import (
    ACCESS_ROLES,
    humanize_change_message,
    resolve_lang,
    t,
    translate_choice,
    translate_model_name,
)
from .urls import build_admin_change_url, build_site_url

# marker in LogEntry.change_message for trusted auto-approvals
AUTO_APPROVAL_MARKER = "автоодобрение"

IMPERSONATION_START_MESSAGES = frozenset({
    "Начата имперсонация",
    "login_as_user:start",
    "Вход под аккаунтом пользователя",
})
IMPERSONATION_END_MESSAGES = frozenset({
    "login_as_user:end",
    "Выход из аккаунта пользователя",
})
IMPERSONATION_MESSAGES = IMPERSONATION_START_MESSAGES | IMPERSONATION_END_MESSAGES

_ACCESS_CHANGE_RE = re.compile(
    r"^Application access:\s*user\s*#(\d+):\s*(\w+)\s*->\s*(\w+)$",
    re.IGNORECASE,
)

_MODEL_DOMAIN_TAGS: dict[str, list[str]] = {
    "application": ["apps"],
    "distribution": ["apps", "distributions"],
    "category": ["apps", "categories"],
    "homecategoryblock": ["apps", "home"],
    "badge": ["apps", "badges"],
    "platform": ["apps", "platforms"],
    "collection": ["apps", "collections"],
    "collectionfavorite": ["apps", "collections"],
    "applicationaccess": ["apps", "access"],
    "appcreaterequests": ["moderation", "app_create"],
    "appeditrequests": ["moderation", "app_edit"],
    "distributioncreaterequests": ["moderation", "dist_create"],
    "distributioneditrequests": ["moderation", "dist_edit"],
    "appreportrequests": ["reports", "app_report"],
    "problemreportrequests": ["reports", "problem_report"],
    "review": ["reviews"],
    "pendingreview": ["reviews"],
    "user": ["users"],
    "userban": ["users", "ban"],
    "devrequestsmodel": ["moderation", "dev_request"],
    "blacklistedusername": ["security", "blacklist"],
    "invitetoken": ["users", "invites"],
    "nospamrule": ["security", "nospam"],
    "nospamevent": ["security", "nospam"],
    "lunapassportlink": ["users", "passport"],
    "oidcidentity": ["security", "oidc"],
    "group": ["users", "permissions"],
    "banner": ["system", "banners"],
    "legaldocument": ["system", "legal"],
}

_ACTION_META: dict[int, tuple[str, str, str]] = {
    ADDITION: ("🟢", gettext_noop("TG_LOG_EVENT_ADMIN_CREATED"), "created"),
    CHANGE: ("🟡", gettext_noop("TG_LOG_EVENT_ADMIN_UPDATED"), "updated"),
    DELETION: ("🔴", gettext_noop("TG_LOG_EVENT_ADMIN_DELETED"), "deleted"),
}


def is_login_log_entry(log_entry: LogEntry) -> bool:
    msg = str(log_entry.change_message or "")
    return (
        msg.startswith("Вход в систему")
        or msg.startswith("Неудачная попытка входа")
        or msg.startswith("staff_login:")
        or msg.startswith("staff_login_failed:")
    )


def _extract_ip_from_message(msg: str) -> str:
    if "IP: " in msg:
        return msg.split("IP: ", 1)[1].rstrip(")").strip()
    if msg.startswith(("staff_login:", "staff_login_failed:")):
        return msg.split(":", 1)[1].strip()
    return ""


class LoggerService:
    @staticmethod
    def format_log_message(log_entry: LogEntry, lang: str | None = None) -> str:
        active_lang = resolve_lang(lang)
        raw_message = str(log_entry.change_message or "").strip()

        # staff login / failed login
        if raw_message.startswith(("Вход в систему", "staff_login:")):
            return TelegramLogger.format_staff_login_message(
                success=True,
                user=log_entry.user,
                ip=_extract_ip_from_message(raw_message),
                lang=active_lang,
            )

        if raw_message.startswith(("Неудачная попытка входа", "staff_login_failed:")):
            return TelegramLogger.format_staff_login_message(
                success=False,
                user=log_entry.user,
                ip=_extract_ip_from_message(raw_message),
                lang=active_lang,
            )

        # login as user (also handles old "Начата имперсонация" entries)
        if raw_message in IMPERSONATION_START_MESSAGES:
            return TelegramLogger.format_impersonation_message(
                started=True,
                actor=log_entry.user,
                target_user=None,
                target_repr=str(log_entry.object_repr or ""),
                target_id=log_entry.object_id,
                lang=active_lang,
            )
        if raw_message in IMPERSONATION_END_MESSAGES:
            return TelegramLogger.format_impersonation_message(
                started=False,
                actor=log_entry.user,
                target_user=None,
                target_repr=str(log_entry.object_repr or ""),
                target_id=log_entry.object_id,
                lang=active_lang,
            )

        content_type = log_entry.content_type
        app_label = content_type.app_label if content_type else ""
        model_slug = content_type.model.lower() if content_type else ""
        model_display = translate_model_name(
            model_slug,
            fallback=(content_type.name if content_type else ""),
            lang=active_lang,
        )

        # rich card when a UserBan is added via admin form
        if (
            model_slug == "userban"
            and log_entry.action_flag == ADDITION
            and log_entry.object_id
        ):
            try:
                from apps.user.models import UserBan

                ban = UserBan.objects.select_related("user").filter(pk=log_entry.object_id).first()
                if ban is not None:
                    return TelegramLogger.format_user_ban_message(
                        ban,
                        actor=log_entry.user,
                        lang=active_lang,
                    )
            except Exception:
                pass

        # app access changes written via LogEntry
        access_match = _ACCESS_CHANGE_RE.match(raw_message)
        if access_match:
            target_uid, prev_role, next_role = access_match.groups()
            prev_label = translate_choice(ACCESS_ROLES, prev_role, active_lang)
            next_label = translate_choice(ACCESS_ROLES, next_role, active_lang)
            links: list[Link] = []
            if app_label and model_slug and log_entry.object_id:
                links.append(Link(
                    t(gettext_noop("TG_LOG_LINK_OPEN_ADMIN"), active_lang),
                    build_admin_change_url(app_label, model_slug, log_entry.object_id),
                ))
            return build_message(
                icon="🔑",
                title=t(gettext_noop("TG_LOG_EVENT_APP_ACCESS_CHANGED"), active_lang),
                fields=[
                    Field(
                        t(gettext_noop("TG_LOG_FIELD_APP"), active_lang),
                        f"{log_entry.object_repr} (#{log_entry.object_id})"
                        if log_entry.object_id
                        else str(log_entry.object_repr),
                    ),
                    Field(
                        t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang),
                        str(log_entry.user or t(gettext_noop("TG_LOG_COMMON_SYSTEM"), active_lang)),
                    ),
                    Field(t(gettext_noop("TG_LOG_FIELD_TARGET_USER"), active_lang), f"User #{target_uid}", monospace=True),
                    Field(t(gettext_noop("TG_LOG_FIELD_ROLE"), active_lang), f"{prev_label} → {next_label}"),
                ],
                links=links,
                hashtags=[
                    "apps",
                    "access",
                    "security",
                    f"app_{log_entry.object_id}" if log_entry.object_id else "",
                    f"user_{target_uid}",
                ],
            )

        # manual or auto approval via LogEntry
        lowered_msg = raw_message.lower()
        if log_entry.action_flag == CHANGE and "status" in lowered_msg and "approved" in lowered_msg:
            is_auto = AUTO_APPROVAL_MARKER in lowered_msg
            kind_map = {
                "appcreaterequests": "app_create",
                "appeditrequests": "app_edit",
                "distributioncreaterequests": "dist_create",
                "distributioneditrequests": "dist_edit",
            }
            kind = kind_map.get(model_slug, "app_create")
            title_map = _REQUEST_AUTO_APPROVED_KEYS if is_auto else _REQUEST_APPROVED_KEYS
            title_key = title_map[kind]
            icon = "⚡" if is_auto else "✅"
            actor_field = (
                gettext_noop("TG_LOG_FIELD_AUTHOR") if is_auto else gettext_noop("TG_LOG_FIELD_MODERATOR")
            )
            fields = [
                Field(
                    t(actor_field, active_lang),
                    str(log_entry.user or t(gettext_noop("TG_LOG_COMMON_SYSTEM"), active_lang)),
                ),
                Field(t(gettext_noop("TG_LOG_FIELD_SECTION"), active_lang), model_display),
                Field(
                    t(gettext_noop("TG_LOG_FIELD_OBJECT"), active_lang),
                    f"{log_entry.object_repr} (#{log_entry.object_id})"
                    if log_entry.object_id
                    else str(log_entry.object_repr),
                ),
            ]
            if is_auto:
                fields.append(Field(
                    t(gettext_noop("TG_LOG_FIELD_NOTE"), active_lang),
                    t(gettext_noop("TG_LOG_NOTE_TRUSTED_AUTO_APPROVED"), active_lang),
                ))
            return build_message(
                icon=icon,
                title=t(title_key, active_lang),
                fields=fields,
                hashtags=["moderation", kind, "auto_approved" if is_auto else "approved"],
            )

        # generic django admin crud
        icon, title_key, action_tag = _ACTION_META.get(
            log_entry.action_flag,
            ("🛠️", gettext_noop("TG_LOG_EVENT_ADMIN_ACTION"), "action"),
        )
        details = humanize_change_message(raw_message, active_lang)
        actor_display = (
            str(log_entry.user) if log_entry.user else t(gettext_noop("TG_LOG_COMMON_SYSTEM"), active_lang)
        )
        if log_entry.user_id:
            actor_display = f"{actor_display} (#{log_entry.user_id})"

        obj_display = str(log_entry.object_repr or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang))
        if log_entry.object_id:
            obj_display = f"{obj_display} (#{log_entry.object_id})"

        fields = [
            Field(t(gettext_noop("TG_LOG_FIELD_ACTOR"), active_lang), actor_display),
            Field(t(gettext_noop("TG_LOG_FIELD_SECTION"), active_lang), model_display),
            Field(t(gettext_noop("TG_LOG_FIELD_OBJECT"), active_lang), obj_display),
            Field(t(gettext_noop("TG_LOG_FIELD_DETAILS"), active_lang), details),
        ]

        links: list[Link] = []
        if content_type and log_entry.object_id and log_entry.action_flag != DELETION:
            change_url = build_admin_change_url(app_label, model_slug, log_entry.object_id)
            if change_url:
                links.append(Link(t(gettext_noop("TG_LOG_LINK_OPEN_ADMIN"), active_lang), change_url))
            if model_slug == "application":
                links.append(Link(
                    t(gettext_noop("TG_LOG_LINK_OPEN_SITE"), active_lang),
                    build_site_url(f"/app.php?id={log_entry.object_id}"),
                ))

        domain_tags = _MODEL_DOMAIN_TAGS.get(model_slug, [app_label] if app_label else [])
        entity_tags: list[str] = []
        if log_entry.object_id:
            if model_slug == "application":
                entity_tags.append(f"app_{log_entry.object_id}")
            elif model_slug == "user":
                entity_tags.append(f"user_{log_entry.object_id}")

        return build_message(
            icon=icon,
            title=t(title_key, active_lang),
            fields=fields,
            links=links,
            hashtags=["admin", *domain_tags, action_tag, *entity_tags],
        )
