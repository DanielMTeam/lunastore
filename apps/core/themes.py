"""Public-site themes; browser capability is checked locally before loading Windows 7."""
from dataclasses import dataclass
import re

from django.core.cache import cache
from django.utils.translation import gettext_lazy as _


@dataclass(frozen=True)
class Theme:
    id: str
    label: str
    stylesheet: str
    requires_capabilities: bool = False


THEMES = (
    Theme("classic_light", _("THEME_CLASSIC_LIGHT"), ""),
    Theme("classic_dark", _("THEME_CLASSIC_DARK"), "css/darkthm.css"),
    Theme("windows7", _("THEME_WINDOWS7"), "css/windows7.css", True),
)
THEME_CHOICES = tuple((theme.id, theme.label) for theme in THEMES)
VALID_THEMES = frozenset(theme.id for theme in THEMES)

SAFE_THEME_URL_NAMES = frozenset({
    "login",
    "logout",
    "register",
    "invite_code",
    "two_factor_attempt",
    "password_reset",
    "password_reset_done",
    "password_reset_confirm",
    "password_reset_complete",
    "settings_security",
    "settings_2fa_set",
    "delete_account",
    "passport_login",
    "passport_link",
    "passport_callback",
    "passport_unlink",
    "passport_confirm_pending",
    "admin_panel",
    "admin_redirect",
})

GLOBAL_THEMES_CACHE_KEY = "custom_themes:global_list:v1"


def supports_modern_custom_theme(request) -> bool:
    from apps.user.decorators import is_modern_browser

    if not is_modern_browser(request):
        return False
    ua = request.META.get("HTTP_USER_AGENT", "") or ""
    if re.search(r"MSIE\s+8\b", ua, re.IGNORECASE):
        return False
    return True


def is_safe_theme_request(request) -> bool:
    if request.GET.get("safe_theme") == "1":
        return True
    match = getattr(request, "resolver_match", None)
    return bool(match and match.url_name in SAFE_THEME_URL_NAMES)


def get_available_user_custom_themes():
    from apps.core.models import CustomTheme

    cached = cache.get(GLOBAL_THEMES_CACHE_KEY)
    if cached is not None:
        return cached
    themes = list(
        CustomTheme.objects.filter(
            is_active=True,
            scope__in=(CustomTheme.SCOPE_GLOBAL, CustomTheme.SCOPE_BOTH),
        )
        .select_related("author_user")
        .order_by("sort_order", "name")
    )
    cache.set(GLOBAL_THEMES_CACHE_KEY, themes, timeout=300)
    return themes


def resolve_theme(request):
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated and user.theme in VALID_THEMES:
        return user.theme
    return "classic_dark" if request.COOKIES.get("dark_theme") == "on" else "classic_light"


def resolve_active_theme(request):
    from apps.core.models import CustomTheme

    selected_builtin = resolve_theme(request)
    user = getattr(request, "user", None)
    safe_mode = is_safe_theme_request(request)

    user_custom = None
    if user is not None and user.is_authenticated and getattr(user, "custom_theme_id", None):
        candidate = user.custom_theme
        if (
            candidate is not None
            and candidate.is_active
            and candidate.scope in (CustomTheme.SCOPE_GLOBAL, CustomTheme.SCOPE_BOTH)
            and candidate.css_hash
        ):
            user_custom = candidate

    selected_theme_value = f"custom:{user_custom.slug}" if user_custom is not None else selected_builtin

    if safe_mode:
        if request.GET.get("safe_theme") == "1":
            selected_builtin = "classic_light"
        return {
            "selected_theme": selected_builtin,
            "active_custom_theme": None,
            "active_theme_source": "safe_fallback",
            "is_safe_theme_mode": True,
            "selected_theme_value": selected_theme_value,
        }

    modern_ok = supports_modern_custom_theme(request)

    app_theme = getattr(request, "app_custom_theme", None)
    user_allows_app_themes = (
        user is None
        or not user.is_authenticated
        or getattr(user, "show_app_themes", True)
    )
    if (
        app_theme is not None
        and app_theme.is_active
        and app_theme.css_hash
        and user_allows_app_themes
        and (not app_theme.requires_modern_browser or modern_ok)
    ):
        return {
            "selected_theme": selected_builtin,
            "active_custom_theme": app_theme,
            "active_theme_source": "app",
            "is_safe_theme_mode": False,
            "selected_theme_value": selected_theme_value,
        }

    if user_custom is not None and (not user_custom.requires_modern_browser or modern_ok):
        return {
            "selected_theme": selected_builtin,
            "active_custom_theme": user_custom,
            "active_theme_source": "user_custom",
            "is_safe_theme_mode": False,
            "selected_theme_value": selected_theme_value,
        }

    return {
        "selected_theme": selected_builtin,
        "active_custom_theme": None,
        "active_theme_source": "builtin",
        "is_safe_theme_mode": False,
        "selected_theme_value": selected_theme_value,
    }


def theme_context(request):
    resolved = resolve_active_theme(request)
    selected = resolved["selected_theme"]
    definition = next(theme for theme in THEMES if theme.id == selected)
    active_custom = resolved["active_custom_theme"]
    return {
        "selected_theme": selected,
        "selected_theme_css": definition.stylesheet,
        "site_themes": THEMES,
        "active_custom_theme": active_custom,
        "active_custom_theme_css_url": active_custom.stylesheet_url if active_custom else "",
        "active_theme_source": resolved["active_theme_source"],
        "is_safe_theme_mode": resolved["is_safe_theme_mode"],
        "selected_theme_value": resolved["selected_theme_value"],
    }
