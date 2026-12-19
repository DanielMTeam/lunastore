# django gettext helpers for telegram logger (translations live in locale/*/LC_MESSAGES/django.po)

from __future__ import annotations

import json
from typing import Any

from django.utils import translation
from django.utils.translation import gettext, gettext_noop

from .config import get_logger_language, normalize_language

MODEL_KEYS: dict[str, str] = {
    "application": gettext_noop("TG_LOG_MODEL_APPLICATION"),
    "distribution": gettext_noop("TG_LOG_MODEL_DISTRIBUTION"),
    "appcreaterequests": gettext_noop("TG_LOG_MODEL_APPCREATEREQUESTS"),
    "appeditrequests": gettext_noop("TG_LOG_MODEL_APPEDITREQUESTS"),
    "distributioncreaterequests": gettext_noop("TG_LOG_MODEL_DISTRIBUTIONCREATEREQUESTS"),
    "distributioneditrequests": gettext_noop("TG_LOG_MODEL_DISTRIBUTIONEDITREQUESTS"),
    "appreportrequests": gettext_noop("TG_LOG_MODEL_APPREPORTREQUESTS"),
    "problemreportrequests": gettext_noop("TG_LOG_MODEL_PROBLEMREPORTREQUESTS"),
    "review": gettext_noop("TG_LOG_MODEL_REVIEW"),
    "pendingreview": gettext_noop("TG_LOG_MODEL_PENDINGREVIEW"),
    "category": gettext_noop("TG_LOG_MODEL_CATEGORY"),
    "homecategoryblock": gettext_noop("TG_LOG_MODEL_HOMECATEGORYBLOCK"),
    "badge": gettext_noop("TG_LOG_MODEL_BADGE"),
    "platform": gettext_noop("TG_LOG_MODEL_PLATFORM"),
    "collection": gettext_noop("TG_LOG_MODEL_COLLECTION"),
    "collectionfavorite": gettext_noop("TG_LOG_MODEL_COLLECTIONFAVORITE"),
    "applicationaccess": gettext_noop("TG_LOG_MODEL_APPLICATIONACCESS"),
    "user": gettext_noop("TG_LOG_MODEL_USER"),
    "userban": gettext_noop("TG_LOG_MODEL_USERBAN"),
    "devrequestsmodel": gettext_noop("TG_LOG_MODEL_DEVREQUESTSMODEL"),
    "blacklistedusername": gettext_noop("TG_LOG_MODEL_BLACKLISTEDUSERNAME"),
    "invitetoken": gettext_noop("TG_LOG_MODEL_INVITETOKEN"),
    "nospamrule": gettext_noop("TG_LOG_MODEL_NOSPAMRULE"),
    "nospamevent": gettext_noop("TG_LOG_MODEL_NOSPAMEVENT"),
    "networkgateentry": gettext_noop("TG_LOG_MODEL_NETWORKGATEENTRY"),
    "scrapergateevent": gettext_noop("TG_LOG_MODEL_SCRAPERGATEEVENT"),
    "lunapassportlink": gettext_noop("TG_LOG_MODEL_LUNAPASSPORTLINK"),
    "oidcidentity": gettext_noop("TG_LOG_MODEL_OIDCIDENTITY"),
    "useractivitylog": gettext_noop("TG_LOG_MODEL_USERACTIVITYLOG"),
    "banner": gettext_noop("TG_LOG_MODEL_BANNER"),
    "legaldocument": gettext_noop("TG_LOG_MODEL_LEGALDOCUMENT"),
    "group": gettext_noop("TG_LOG_MODEL_GROUP"),
}

APP_REPORT_REASONS: dict[str, str] = {
    "1": gettext_noop("TG_LOG_REPORT_REASON_1"),
    "2": gettext_noop("TG_LOG_REPORT_REASON_2"),
    "3": gettext_noop("TG_LOG_REPORT_REASON_3"),
}

ACCESS_ROLES: dict[str, str] = {
    "owner": gettext_noop("TG_LOG_ACCESS_ROLE_OWNER"),
    "admin": gettext_noop("TG_LOG_ACCESS_ROLE_ADMIN"),
    "editor": gettext_noop("TG_LOG_ACCESS_ROLE_EDITOR"),
    "none": gettext_noop("TG_LOG_ACCESS_ROLE_NONE"),
}

REQUEST_ORIGINS: dict[str, str] = {
    "owner": gettext_noop("TG_LOG_REQUEST_ORIGIN_OWNER"),
    "admin": gettext_noop("TG_LOG_REQUEST_ORIGIN_ADMIN"),
    "editor": gettext_noop("TG_LOG_REQUEST_ORIGIN_EDITOR"),
    "community": gettext_noop("TG_LOG_REQUEST_ORIGIN_COMMUNITY"),
}

NOSPAM_ACTIONS: dict[str, str] = {
    "log": gettext_noop("TG_LOG_NOSPAM_ACTION_LOG"),
    "ban": gettext_noop("TG_LOG_NOSPAM_ACTION_BAN"),
    "delete": gettext_noop("TG_LOG_NOSPAM_ACTION_DELETE"),
}

SHIELD_TRIGGERS: dict[str, str] = {
    "ip": gettext_noop("TG_LOG_SHIELD_TRIGGER_IP"),
    "email_domain": gettext_noop("TG_LOG_SHIELD_TRIGGER_EMAIL_DOMAIN"),
    "user_agent": gettext_noop("TG_LOG_SHIELD_TRIGGER_USER_AGENT"),
}

REGISTRATION_SOURCES: dict[str, str] = {
    "site": gettext_noop("TG_LOG_REG_SOURCE_SITE"),
    "lunapassport": gettext_noop("TG_LOG_REG_SOURCE_LUNAPASSPORT"),
}


def resolve_lang(lang: str | None = None) -> str:
    if lang is None:
        return get_logger_language()
    return normalize_language(lang)


def t(key: str, lang: str | None = None, **kwargs: Any) -> str:
    active_lang = resolve_lang(lang)
    with translation.override(active_lang):
        text = gettext(key)
    if kwargs:
        try:
            return text % kwargs
        except Exception:
            return text
    return text


def translate_model_name(model_name: str, fallback: str = "", lang: str | None = None) -> str:
    active_lang = resolve_lang(lang)
    slug = str(model_name or "").lower()
    if slug in MODEL_KEYS:
        return t(MODEL_KEYS[slug], active_lang)
    if fallback:
        return str(fallback).capitalize()
    return t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang)


def translate_choice(mapping: dict[str, str], code: Any, lang: str | None = None) -> str:
    active_lang = resolve_lang(lang)
    raw = str(code or "").strip()
    key = mapping.get(raw.lower()) or mapping.get(raw)
    if key:
        return t(key, active_lang)
    return raw or t(gettext_noop("TG_LOG_COMMON_UNKNOWN"), active_lang)


def humanize_change_message(raw_message: str, lang: str | None = None) -> str:
    # parse django json change_message into readable text
    active_lang = resolve_lang(lang)
    text = str(raw_message or "").strip()
    if not text:
        return t(gettext_noop("TG_LOG_COMMON_NO_DETAILS"), active_lang)

    if text.startswith("["):
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None

        if isinstance(parsed, list):
            parts: list[str] = []
            for item in parsed:
                if not isinstance(item, dict):
                    parts.append(str(item))
                    continue
                if "added" in item:
                    added = item["added"]
                    if isinstance(added, dict) and added.get("name") and added.get("object"):
                        parts.append(t(
                            gettext_noop("TG_LOG_DIFF_ADDED_OBJ"),
                            active_lang,
                            name=added["name"],
                            obj=added["object"],
                        ))
                    else:
                        parts.append(t(gettext_noop("TG_LOG_DIFF_ADDED"), active_lang))
                elif "changed" in item:
                    changed = item["changed"]
                    fields = ", ".join(str(f) for f in (changed.get("fields") or []))
                    if changed.get("name") and changed.get("object"):
                        parts.append(t(
                            gettext_noop("TG_LOG_DIFF_CHANGED_OBJ"),
                            active_lang,
                            name=changed["name"],
                            obj=changed["object"],
                            fields=fields or t(gettext_noop("TG_LOG_COMMON_NO_DETAILS"), active_lang),
                        ))
                    elif fields:
                        parts.append(t(gettext_noop("TG_LOG_DIFF_CHANGED_FIELDS"), active_lang, fields=fields))
                elif "deleted" in item:
                    deleted = item["deleted"]
                    if isinstance(deleted, dict) and deleted.get("name") and deleted.get("object"):
                        parts.append(t(
                            gettext_noop("TG_LOG_DIFF_DELETED_OBJ"),
                            active_lang,
                            name=deleted["name"],
                            obj=deleted["object"],
                        ))
            if parts:
                return "; ".join(parts)

    return text
