from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseNotModified
from django.utils.http import parse_etags, quote_etag
from django.views.decorators.http import require_safe

from apps.core.utils import get_client_ip
from apps.marketplace.models import Application
from apps.marketplace.services.badges import (
    generate_app_badge,
    generate_lunastore_badge,
    normalize_badge_params,
)
from apps.marketplace.services.visibility import public_app_filter
from apps.user.services.login_security import increment_window

_PG_BIGINT_MAX = 9223372036854775807
_DEFAULT_RATE_LIMIT = 180
_DEFAULT_RATE_WINDOW = 60
_CACHE_CONTROL = "public, max-age=3600, s-maxage=86400, stale-while-revalidate=604800"
_DEGRADED_CACHE_CONTROL = "public, max-age=60"
_EXT_HEADERS = {
    "svg": ("image/svg+xml; charset=utf-8", "default-src 'none'; img-src data:; style-src 'unsafe-inline'"),
    "png": ("image/png", "default-src 'none'"),
}


def _check_badge_rate_limit(request) -> HttpResponse | None:
    limit = int(getattr(settings, "BADGE_RATE_LIMIT", _DEFAULT_RATE_LIMIT))
    window = int(getattr(settings, "BADGE_RATE_WINDOW", _DEFAULT_RATE_WINDOW))
    if limit <= 0 or window <= 0:
        return None
    ip = get_client_ip(request) or "unknown"
    try:
        count = increment_window(f"badge_rl:{ip}", window)
    except Exception:
        return None
    if count > limit:
        response = HttpResponse("Too many requests", status=429, content_type="text/plain; charset=utf-8")
        response["Retry-After"] = str(window)
        response["Cache-Control"] = "no-store"
        return response
    return None


def _etag_matches(if_none_match: str | None, quoted_etag: str) -> bool:
    if not if_none_match:
        return False
    etags = parse_etags(if_none_match)
    if "*" in etags:
        return True
    target = quoted_etag.strip('"')
    return any(tag.removeprefix("W/").strip('"') == target for tag in etags)


def _build_badge_response(request, payload: bytes, etag: str, ext: str, *, is_fallback: bool) -> HttpResponse:
    content_type, csp = _EXT_HEADERS[ext]
    quoted_etag = quote_etag(etag)
    if _etag_matches(request.META.get("HTTP_IF_NONE_MATCH"), quoted_etag):
        response = HttpResponseNotModified()
    else:
        response = HttpResponse(payload, content_type=content_type)

    response["ETag"] = quoted_etag
    response["Cache-Control"] = _DEGRADED_CACHE_CONTROL if is_fallback else _CACHE_CONTROL
    response["X-Content-Type-Options"] = "nosniff"
    response["Cross-Origin-Resource-Policy"] = "cross-origin"
    response["Access-Control-Allow-Origin"] = "*"
    response["Content-Security-Policy"] = csp
    return response


@require_safe
def app_badge(request, app_id: str, ext: str) -> HttpResponse:
    limited = _check_badge_rate_limit(request)
    if limited is not None:
        return limited

    try:
        pk = int(app_id)
    except (TypeError, ValueError) as exc:
        raise Http404("Application not found") from exc

    if pk < 1 or pk > _PG_BIGINT_MAX:
        raise Http404("Application not found")

    app = (
        Application.objects.filter(public_app_filter())
        .only(
            "id",
            "title",
            "title_ru",
            "title_en",
            "title_uk",
            "title_be",
            "title_kk",
            "icon_path",
        )
        .filter(pk=pk)
        .first()
    )
    if app is None:
        raise Http404("Application not found")

    options = normalize_badge_params(
        icon=request.GET.get("icon"),
        lang=request.GET.get("lang"),
        label=request.GET.get("label"),
        scale=request.GET.get("scale"),
        ext=ext,
        is_standalone=False,
    )
    payload, etag, is_fallback = generate_app_badge(app, ext, options)
    return _build_badge_response(request, payload, etag, ext, is_fallback=is_fallback)


@require_safe
def lunastore_badge(request, ext: str) -> HttpResponse:
    limited = _check_badge_rate_limit(request)
    if limited is not None:
        return limited

    options = normalize_badge_params(
        lang=request.GET.get("lang"),
        scale=request.GET.get("scale"),
        ext=ext,
        is_standalone=True,
    )
    payload, etag, is_fallback = generate_lunastore_badge(ext, options)
    return _build_badge_response(request, payload, etag, ext, is_fallback=is_fallback)
