# builds admin and site urls via urls_private so links work across web/admin/api/worker

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from django.urls import reverse

from .config import (
    DEFAULT_SITE_URL,
    get_admin_base_url,
    get_site_base_url,
    is_dynamically_overridden,
)

ADMIN_URLCONF = "lunastore.urls_private"


_FORBIDDEN_SCHEMES = ("javascript:", "data:", "vbscript:", "file:")


def normalize_base_url(raw_url: str, fallback: str = DEFAULT_SITE_URL) -> str:
    cleaned = str(raw_url or "").strip().strip("'\"")
    if (
        not cleaned
        or cleaned in ("...", "None")
        or any(ch.isspace() for ch in cleaned)
        or cleaned.lower().startswith(_FORBIDDEN_SCHEMES)
    ):
        cleaned = fallback

    if "://" not in cleaned:
        cleaned = f"https://{cleaned.lstrip('/')}"

    parsed = urlparse(cleaned)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return fallback.rstrip("/")

    return cleaned.rstrip("/")


def _get_admin_prefix() -> str:
    raw = str(getattr(settings, "ADMIN_URL", "admin") or "admin").strip()
    if raw.startswith(("http://", "https://")):
        parsed_path = urlparse(raw).path.strip("/")
        return parsed_path or "admin"
    return raw.strip("/") or "admin"


def _join_admin_url(path: str) -> str:
    base_url = normalize_base_url(get_admin_base_url())
    normalized_path = "/" + str(path or "").lstrip("/")

    admin_prefix = _get_admin_prefix()
    base_path = urlparse(base_url).path.rstrip("/")
    prefix_segment = f"/{admin_prefix}"

    # avoid duplicating /{admin_prefix} if base_url already has it
    if base_path.endswith(prefix_segment) and normalized_path.startswith(f"{prefix_segment}/"):
        normalized_path = normalized_path[len(prefix_segment):]
    elif base_path.endswith(prefix_segment) and normalized_path == prefix_segment:
        normalized_path = "/"

    return f"{base_url}{normalized_path}"


def _can_use_cached_admin_urlconf() -> bool:
    try:
        return not is_dynamically_overridden("ADMIN_URL")
    except Exception:
        return True


def _resolve_admin_url(viewname: str, fallback_path: str, args: list[Any] | None = None) -> str:
    if _can_use_cached_admin_urlconf():
        try:
            return _join_admin_url(reverse(viewname, args=args, urlconf=ADMIN_URLCONF))
        except Exception:
            pass
    return _join_admin_url(fallback_path)


def build_admin_index_url() -> str:
    return _resolve_admin_url("admin:index", f"/{_get_admin_prefix()}/")


def build_admin_change_url(app_label: str, model_name: str, object_id: Any) -> str:
    if not app_label or not model_name or object_id in (None, ""):
        return ""
    model_slug = str(model_name).lower()
    return _resolve_admin_url(
        f"admin:{app_label}_{model_slug}_change",
        f"/{_get_admin_prefix()}/{app_label}/{model_slug}/{object_id}/change/",
        args=[object_id],
    )


def build_admin_changelist_url(app_label: str, model_name: str) -> str:
    if not app_label or not model_name:
        return ""
    model_slug = str(model_name).lower()
    return _resolve_admin_url(
        f"admin:{app_label}_{model_slug}_changelist",
        f"/{_get_admin_prefix()}/{app_label}/{model_slug}/",
    )


def build_admin_object_url(obj: Any) -> str:
    if obj is None or getattr(obj, "pk", None) is None:
        return ""
    meta = getattr(obj, "_meta", None)
    if meta is None:
        return ""
    return build_admin_change_url(meta.app_label, meta.model_name, obj.pk)


def build_site_url(path: str) -> str:
    if not path:
        return ""
    base_url = normalize_base_url(get_site_base_url())
    normalized_path = "/" + str(path).lstrip("/")
    return f"{base_url}{normalized_path}"
