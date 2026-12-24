from django.conf import settings
from django.urls import NoReverseMatch, reverse
from django.utils.translation import get_language, gettext as _


def _active_lang():
    lang = (get_language() or "ru").split("-")[0]
    codes = [code for code, _label in settings.LANGUAGES]
    return lang if lang in codes else codes[0]


def _main_site_url(admin_site, request, path):
    if admin_site is not None and hasattr(admin_site, "_build_main_site_url"):
        return admin_site._build_main_site_url(request, path)
    return path


def _safe_href(url):
    text = (url or "").strip()
    if text.startswith(("http://", "https://", "/")):
        return text
    return ""


def _pick_translated(obj, field, lang_code):
    val = getattr(obj, f"{field}_{lang_code}", None)
    if val:
        return val
    return getattr(obj, field, None) or ""


def build_app_request_preview(request, obj, admin_site=None):
    target = getattr(obj, "target_application", None)
    if obj.icon_path:
        icon_path = obj.icon_path
        icon_url = obj.icon_url
    elif target and target.icon_path:
        icon_path = target.icon_path
        icon_url = target.icon_url
    else:
        icon_path = ""
        icon_url = ""

    if target is not None:
        if getattr(obj, "request_origin", None) != "editor" and obj.screenshots is not None:
            screenshot_urls = obj.screenshot_urls
        else:
            screenshot_urls = target.screenshot_urls
        badges = list(target.badges.all())
        developer = target.user
        is_dmca = bool(target.is_under_dmca)
    else:
        screenshot_urls = obj.screenshot_urls
        badges = list(obj.badges.all())
        developer = obj.user
        is_dmca = False

    developer_id = developer.id if developer else None
    developer_name = developer.username if developer else _("COMMUNITY_AUTHOR")
    developer_profile_url = (
        _main_site_url(admin_site, request, f"/profile.php?id={developer_id}")
        if developer_id else ""
    )

    default_lang = _active_lang()
    panes = []
    for code, _label in settings.LANGUAGES:
        has_content = any(
            bool(getattr(obj, f"{f}_{code}", None))
            for f in ("title", "slogan", "description", "requirements")
        )
        panes.append({
            "code": code,
            "label": code.upper(),
            "active": code == default_lang,
            "has_content": has_content,
            "title": _pick_translated(obj, "title", code),
            "slogan": _pick_translated(obj, "slogan", code),
            "description": _pick_translated(obj, "description", code),
            "requirements": _pick_translated(obj, "requirements", code),
        })

    return {
        "kind": "app",
        "heading": "Предпросмотр карточки приложения",
        "is_preview": True,
        "icon_path": icon_path,
        "icon_url": icon_url,
        "screenshot_urls": screenshot_urls,
        "badges": badges,
        "developer_id": developer_id,
        "developer_name": developer_name,
        "developer_profile_url": developer_profile_url,
        "original_author": obj.original_author or "",
        "developer_site": _safe_href(obj.developer_site),
        "price": obj.price or 0,
        "is_demo": bool(obj.is_demo),
        "is_dmca": is_dmca,
        "categories": [str(item) for item in obj.categories.all()],
        "platforms": [str(item) for item in obj.platforms.all()],
        "panes": panes,
    }


def build_dist_request_preview(request, obj, admin_site=None):
    target = getattr(obj, "target_distribution", None)
    app = obj.app if obj.app_id else (target.app if target else None)
    cdn_file_id = obj.cdn_file_id or (target.cdn_file_id if target else None)
    has_download = bool(cdn_file_id or obj.url)

    preview_url = ""
    if obj.cdn_file_id:
        opts = obj._meta
        try:
            preview_url = reverse(
                f"admin:{opts.app_label}_{opts.model_name}_direct_cdn_download",
                args=[obj.pk],
            )
        except NoReverseMatch:
            preview_url = ""
    elif obj.url:
        preview_url = obj.url
    elif target and target.cdn_file_id:
        preview_url = _main_site_url(admin_site, request, target.link)

    published_dt = (target.published if target and target.published else obj.created_at)
    published = published_dt.strftime("%d.%m.%Y %H:%M") if published_dt else ""
    platforms = [str(p) for p in obj.display_platforms]

    from apps.marketplace.services.distribution_metadata import serialize_dependency_preview

    deps_manager = getattr(obj, "dependencies", None)
    preview_deps = [
        serialize_dependency_preview(
            dep,
            url_builder=lambda path: _main_site_url(admin_site, request, path),
        )
        for dep in deps_manager.select_related("app", "platform").prefetch_related("platforms").order_by("id")
    ] if deps_manager is not None else []
    icon_url = app.icon_url if (app and app.icon_path) else ""
    default_lang = _active_lang()
    panes = []
    for code, _label in settings.LANGUAGES:
        has_content = bool(getattr(obj, f"changelog_{code}", None))
        changelog = _pick_translated(obj, "changelog", code)
        panes.append({
            "code": code,
            "label": code.upper(),
            "active": code == default_lang,
            "has_content": has_content,
            "app_title": _pick_translated(app, "title", code) if app else "",
            "slogan": _pick_translated(app, "slogan", code) if app else "",
            "description": _pick_translated(app, "description", code) if app else "",
            "distributions": [{
                "id": obj.pk,
                "version": obj.version,
                "platforms": platforms,
                "published": published,
                "is_latest": True,
                "has_download": has_download,
                "preview_url": _safe_href(preview_url),
                "cdn_file_id": cdn_file_id,
                "changelog": changelog,
                "language": getattr(obj, "language", "all"),
                "language_label": obj.get_language_display() if hasattr(obj, "get_language_display") else "",
                "is_default": bool(getattr(obj, "is_default", False)),
                "package_family_name": getattr(obj, "package_family_name", ""),
                "dependencies": preview_deps,
            }],
        })

    return {
        "kind": "distribution",
        "heading": "Предпросмотр дистрибуции",
        "is_preview": True,
        "app": app,
        "icon_url": icon_url,
        "is_demo": bool(app.is_demo) if app else False,
        "is_under_dmca": bool(app.is_under_dmca) if app else False,
        "developer_site": _safe_href(app.developer_site) if app else "",
        "panes": panes,
    }


def build_request_preview(request, obj, admin_site=None):
    if hasattr(obj, "title") and hasattr(obj, "screenshots"):
        return build_app_request_preview(request, obj, admin_site=admin_site)
    if hasattr(obj, "version") and hasattr(obj, "changelog"):
        return build_dist_request_preview(request, obj, admin_site=admin_site)
    return None


class RequestPreviewMixin:
    def change_view(self, request, object_id, form_url="", extra_context=None):
        obj = self.get_object(request, object_id)
        context = dict(extra_context or {})
        if obj and self.has_view_or_change_permission(request, obj):
            context["request_preview"] = build_request_preview(request, obj, admin_site=self.admin_site)
        return super().change_view(request, object_id, form_url, extra_context=context)
