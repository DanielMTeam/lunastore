"""Shared permissions and upload configuration for community distributions."""

import logging
import time
from typing import NamedTuple

import jwt
from django.conf import settings
from django.http import Http404
from django.urls import reverse

from apps.analytics.services import track_app_download

logger = logging.getLogger(__name__)

RETRO_IE_SIGNATURES = ("MSIE 5", "MSIE 6", "MSIE 7", "MSIE 8")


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
    return (
        user_can_access(user)
        and not app.is_private
        and not app.is_under_dmca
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
