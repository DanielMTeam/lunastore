"""Shared permissions and upload configuration for community distributions."""

import logging
import time
from typing import NamedTuple

import jwt
from django.conf import settings
from django.http import Http404
from django.urls import reverse
from django.utils.translation import get_language

from apps.analytics.services import track_app_download

logger = logging.getLogger(__name__)

RETRO_IE_SIGNATURES = ("MSIE 5", "MSIE 6", "MSIE 7", "MSIE 8")


class DistributionLanguageFilterResult(NamedTuple):
    distributions: list
    hidden_count: int
    used_default_fallback: bool
    has_language_variants: bool
    active_language: str


def normalize_distribution_language_fields(language: str | None, is_default: bool) -> tuple[str, bool]:
    lang = language or "all"
    return lang, False if lang == "all" else bool(is_default)


def normalize_distribution_language(lang_code: str | None = None) -> str:
    raw = (lang_code or get_language() or settings.LANGUAGE_CODE or "ru").split("-")[0].lower()
    supported = {code.split("-")[0].lower() for code, _label in settings.LANGUAGES}
    if raw in supported:
        return raw
    fallback = (settings.LANGUAGE_CODE or "ru").split("-")[0].lower()
    return fallback if fallback in supported else "ru"


def filter_distributions_for_language(
    distributions,
    active_lang: str | None = None,
    *,
    show_all: bool = False,
) -> DistributionLanguageFilterResult:
    all_dists = list(distributions)
    has_language_variants = any(getattr(d, "language", "all") != "all" for d in all_dists)
    lang = normalize_distribution_language(active_lang)

    if show_all or not has_language_variants:
        return DistributionLanguageFilterResult(
            distributions=all_dists,
            hidden_count=0,
            used_default_fallback=False,
            has_language_variants=has_language_variants,
            active_language=lang,
        )

    has_exact_match = any(getattr(d, "language", "all") == lang for d in all_dists)
    if has_exact_match:
        filtered = [d for d in all_dists if getattr(d, "language", "all") in ("all", lang)]
        used_default_fallback = False
    else:
        filtered = [
            d for d in all_dists
            if getattr(d, "language", "all") == "all" or getattr(d, "is_default", False)
        ]
        if filtered:
            used_default_fallback = any(
                getattr(d, "is_default", False) and getattr(d, "language", "all") != "all"
                for d in filtered
            )
        else:
            filtered = all_dists
            used_default_fallback = False

    return DistributionLanguageFilterResult(
        distributions=filtered,
        hidden_count=len(all_dists) - len(filtered),
        used_default_fallback=used_default_fallback,
        has_language_variants=has_language_variants,
        active_language=lang,
    )


class DownloadTarget(NamedTuple):
    url: str
    is_cdn: bool


def resolve_distribution_download(request, dist, *, allow_http_cdn=False) -> DownloadTarget:
    app = dist.app
    # track download analytics (first category for CH category filters)
    first_cat_id = app.categories.values_list("id", flat=True).first()
    track_app_download(
        request,
        app_id=app.pk,
        distribution_id=dist.pk,
        category_id=first_cat_id,
    )

    if dist.cdn_file_id:
        payload = {
            "type": "cdn-download",
            "file_id": int(dist.cdn_file_id),
            "exp": int(time.time()) + 600,
            "app_id": int(app.id),
        }
        if request.user.is_authenticated:
            payload["user_id"] = int(request.user.id)
        try:
            download_token = jwt.encode(
                payload, settings.LUNASPIRE_SECRET_KEY, algorithm="HS256"
            )
        except Exception:
            logger.exception("failed to encode cdn download jwt")
            raise Http404("File not found")

        user_agent = request.META.get("HTTP_USER_AGENT", "")
        is_retro = allow_http_cdn and any(sig in user_agent for sig in RETRO_IE_SIGNATURES)
        protocol = "http" if is_retro else "https"
        spire_url = getattr(request, "geo_domains", {}).get("SPIRE_URL", settings.LUNASPIRE_URL)
        domain = spire_url.replace("https://", "").replace("http://", "").lstrip("/").rstrip("/")
        return DownloadTarget(url=f"{protocol}://{domain}/cdn/download?token={download_token}", is_cdn=True)

    if dist.url:
        return DownloadTarget(url=dist.url, is_cdn=False)

    raise Http404("File not found")


def can_submit_community_distribution(app, user):
    from .access import application_role, user_can_access
    from .visibility import can_view_app
    return (
        user_can_access(user)
        and can_view_app(app, user)
        and app.allow_community_distributions
        and application_role(app, user) != "editor"
        and (user.is_superuser or user.groups.filter(name="Разработчики").exists())
    )


def community_request_is_current(req, app, target=None):
    from .access import application_role
    origin = getattr(req, "request_origin", "legacy")
    if origin in ("admin", "editor"):
        role = application_role(app, req.user)
        allowed = role in ("owner", "admin") if origin == "admin" else role in ("owner", "admin", "editor")
        return bool(allowed and (target is None or not target.deleted))
    if origin == "owner":
        return application_role(app, req.user) == "owner"
    if req.user_id == app.user_id:
        return True
    if app.deleted or not can_submit_community_distribution(app, req.user):
        return False
    return target is None or (not target.deleted and target.published <= req.created_at)


def distribution_upload_context(request):
    spire_url = getattr(request, "geo_domains", {}).get("SPIRE_URL", settings.LUNASPIRE_URL)
    return {
        "get_token_url": reverse("web-private-upload-token"),
        "cdn_upload_url": f"{spire_url.rstrip('/')}/cdn/upload",
        "distribution_resolve_url": reverse("distribution_resolve"),
        "distribution_suggest_deps_url": reverse("distribution_suggest_deps"),
    }
