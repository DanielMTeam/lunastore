# live config reader for telegram logger (constance first, fallback to settings)

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Any

from django.conf import settings

_skip_constance_var: contextvars.ContextVar[int] = contextvars.ContextVar(
    "telegram_skip_constance_reads",
    default=0,
)


@contextmanager
def skip_constance_reads():
    # prevents re-entering constance backend lock inside config_updated
    token = _skip_constance_var.set(_skip_constance_var.get() + 1)
    try:
        yield
    finally:
        _skip_constance_var.reset(token)


SUPPORTED_LANGUAGES = ("ru", "en")
DEFAULT_LANGUAGE = "ru"
DEFAULT_SITE_URL = "https://lunastore.app"

CATEGORY_SETTINGS: dict[str, tuple[str, bool]] = {
    "moderation": ("TELEGRAM_NOTIFY_MODERATION", True),
    "reports": ("TELEGRAM_NOTIFY_REPORTS", True),
    "reviews": ("TELEGRAM_NOTIFY_REVIEWS", True),
    "security": ("TELEGRAM_NOTIFY_SECURITY", True),
    "moderator_logins": ("TELEGRAM_NOTIFY_MODERATOR_LOGINS", False),
    "admin_actions": ("TELEGRAM_NOTIFY_ADMIN_ACTIONS", True),
    "system": ("TELEGRAM_NOTIFY_SYSTEM", True),
    "registrations": ("TELEGRAM_NOTIFY_REGISTRATIONS", False),
}

_SENSITIVE_KEY_PARTS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "API_KEY",
    "MASTER_KEY",
    "PRIVATE_KEY",
    "DSN",
)


def _is_mock(value: Any) -> bool:
    return (
        hasattr(value, "_mock_return_value")
        or getattr(type(value), "__module__", "").startswith("unittest.mock")
    )


def is_dynamically_overridden(key: str) -> bool:
    # true only when @override_settings is active for this key
    from django.conf import UserSettingsHolder

    holder = getattr(settings, "_wrapped", None)
    while isinstance(holder, UserSettingsHolder):
        if key in holder.__dict__:
            return True
        holder = getattr(holder, "default_settings", None)
    return False


def get_setting(key: str, default: Any = None) -> Any:
    try:
        if is_dynamically_overridden(key):
            return getattr(settings, key, default)
    except Exception:
        pass

    if _skip_constance_var.get() == 0:
        try:
            from constance import config

            value = getattr(config, key, None)
            if value is not None and not _is_mock(value):
                return value
        except Exception:
            pass

    try:
        value = getattr(settings, key, None)
        if value is not None and not _is_mock(value):
            return value
    except Exception:
        pass

    return default


def is_logger_enabled() -> bool:
    return bool(get_setting("TELEGRAM_LOGGER_ENABLED", False))


def is_category_enabled(category: str) -> bool:
    if not is_logger_enabled():
        return False
    spec = CATEGORY_SETTINGS.get(category)
    if spec is None:
        return True
    setting_key, default = spec
    return bool(get_setting(setting_key, default))


def normalize_language(lang: Any) -> str:
    raw = str(lang or "").strip().lower()
    if raw.startswith("en"):
        return "en"
    if raw.startswith("ru"):
        return "ru"
    return DEFAULT_LANGUAGE


def get_logger_language() -> str:
    return normalize_language(get_setting("TELEGRAM_LOG_LANGUAGE", DEFAULT_LANGUAGE))


def get_admin_base_url() -> str:
    # always resolve lunastore domain, never lunaspire
    for key in ("TELEGRAM_ADMIN_BASE_URL", "SITE_URL", "API_MEDIA_BASE_URL"):
        raw = str(get_setting(key, "") or "").strip()
        if raw and raw not in ("...", "None"):
            return raw

    admin_url = str(getattr(settings, "ADMIN_URL", "") or "").strip()
    if admin_url.startswith(("http://", "https://")):
        return admin_url

    origins = getattr(settings, "CSRF_TRUSTED_ORIGINS", None) or []
    for origin in origins:
        cleaned = str(origin or "").strip()
        if cleaned.startswith(("http://", "https://")):
            return cleaned

    return DEFAULT_SITE_URL


def get_site_base_url() -> str:
    for key in ("TELEGRAM_SITE_BASE_URL", "SITE_URL", "TELEGRAM_ADMIN_BASE_URL", "API_MEDIA_BASE_URL"):
        raw = str(get_setting(key, "") or "").strip()
        if raw and raw not in ("...", "None"):
            return raw
    return DEFAULT_SITE_URL


def get_chat_id() -> str:
    return str(get_setting("TELEGRAM_LOG_CHAT_ID", "") or "").strip()


def get_topic_id() -> Any:
    return get_setting("TELEGRAM_LOG_TOPIC_ID", "")


def is_sensitive_setting(key: str) -> bool:
    upper = str(key or "").upper()
    return any(part in upper for part in _SENSITIVE_KEY_PARTS)
