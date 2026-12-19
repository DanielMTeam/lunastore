# task-based admin sidebar navigation

from functools import partial

from django.urls import reverse_lazy
from django.utils.translation import gettext_lazy as _


def model_active(request, model):
    match = getattr(request, "resolver_match", None)
    return bool(match and match.namespace == "admin" and match.url_name.startswith(f"{model}_"))


def view_active(request, name):
    match = getattr(request, "resolver_match", None)
    return bool(match and match.view_name == name)


def has_permission(request, permission):
    return request.user.has_perm(permission)


def model_permission(request, model, permission):
    # Reuse the actual admin's permission policy, including proxy review permissions.
    from django.contrib import admin

    label = model.replace("_", ".", 1)
    for registered_model, model_admin in admin.site._registry.items():
        if registered_model._meta.label_lower == label:
            return model_admin.has_view_or_change_permission(request)
    return has_permission(request, permission)


def _queue_badge(request, model_name):
    from apps.core.dashboard import queue_badge_by_name

    return queue_badge_by_name(request, model_name)


def model_link(title, icon, model, permission=None, badge=False):
    app, name = model.split("_", 1)
    item = {
        "title": title,
        "icon": icon,
        "link": reverse_lazy(f"admin:{model}_changelist"),
        "active": partial(model_active, model=model),
        "permission": partial(model_permission, model=model, permission=permission or f"{app}.view_{name}"),
    }
    if badge:
        item["badge"] = partial(_queue_badge, model_name=name)
    return item


SIDEBAR = {
    "navigation": [
        {"title": _("PAGE_ADMIN_PANEL_DASHBOARD"), "primary": True, "items": [
            {"title": _("PAGE_ADMIN_PANEL_OVERVIEW"), "icon": "myhome", "link": reverse_lazy("admin:index"),
             "active": partial(view_active, name="admin:index")},
        ]},
        {"title": _("PAGE_ADMIN_PANEL_MODERATION"), "collapsible": True, "primary": True, "items": [
            model_link(_("PAGE_ADMIN_PANEL_NEW_APPLICATIONS"), "updates", "marketplace_appcreaterequests", badge=True),
            model_link(_("PAGE_ADMIN_PANEL_APPLICATION_CHANGES"), "editapp", "marketplace_appeditrequests", badge=True),
            model_link(_("PAGE_ADMIN_PANEL_NEW_DISTRIBUTIONS"), "setup", "marketplace_distributioncreaterequests",
                       badge=True),
            model_link(_("PAGE_ADMIN_PANEL_DISTRIBUTION_CHANGES"), "editapp", "marketplace_distributioneditrequests",
                       badge=True),
            model_link(_("PAGE_ADMIN_PANEL_DEVELOPER_REQUESTS"), "newbie", "user_devrequestsmodel", badge=True),
            model_link(_("PAGE_ADMIN_PANEL_REVIEWS_AWAITING_MODERATION"), "review", "marketplace_pendingreview",
                       "marketplace.view_review", badge=True),
            model_link(_("PAGE_ADMIN_PANEL_APPLICATION_REPORTS"), "alert", "marketplace_appreportrequests", badge=True),
            model_link(_("PAGE_ADMIN_PANEL_PROBLEM_REPORTS"), "alert", "marketplace_problemreportrequests", badge=True),
        ]},
        {"title": _("PAGE_ADMIN_PANEL_CATALOG"), "collapsible": True, "items": [
            model_link(_("PAGE_ADMIN_PANEL_APPLICATIONS"), "entertainment", "marketplace_application"),
            model_link(_("PAGE_ADMIN_PANEL_DISTRIBUTIONS"), "setup", "marketplace_distribution"),
            model_link(_("PAGE_ADMIN_PANEL_CATEGORIES"), "collections", "marketplace_category"),
            model_link(_("PAGE_ADMIN_PANEL_HOMEPAGE_SECTIONS"), "top", "marketplace_homecategoryblock"),
            model_link(_("PAGE_ADMIN_PANEL_BADGES"), "admin", "marketplace_badge"),
            model_link(_("PAGE_ADMIN_PANEL_REVIEWS"), "review", "marketplace_review"),
        ]},
        {"title": _("PAGE_ADMIN_PANEL_USERS"), "collapsible": True, "items": [
            model_link(_("PAGE_ADMIN_PANEL_USERS"), "myhome", "user_user"),
            model_link(_("PAGE_ADMIN_PANEL_BANS"), "alert", "user_userban"),
            model_link(_("PAGE_ADMIN_PANEL_GROUPS"), "collections", "auth_group"),
            model_link(_("PAGE_ADMIN_PANEL_BLOCKED_USERNAMES"), "alert", "user_blacklistedusername"),
            model_link(_("PAGE_ADMIN_PANEL_INVITATIONS"), "newbie", "user_invitetoken"),
        ]},
        {"title": _("PAGE_ADMIN_PANEL_SECURITY"), "collapsible": True, "items": [
            model_link(_("PAGE_ADMIN_PANEL_NOSPAM_RULES"), "admin", "user_nospamrule"),
            {"title": _("PAGE_ADMIN_PANEL_BULK_SCAN"), "icon": "util",
             "link": reverse_lazy("admin_nospam_mass_scan"),
             "active": partial(view_active, name="admin_nospam_mass_scan"),
             "permission": partial(has_permission, permission="user.view_nospamrule")},
            model_link(_("PAGE_ADMIN_PANEL_NOSPAM_EVENTS"), "notify", "user_nospamevent"),
            model_link("Сетевой гейт (Auth-Wall)", "admin", "user_networkgateentry"),
            model_link("События анти-скрапинга", "notify", "user_scrapergateevent"),
        ]},
        {"title": _("PAGE_ADMIN_PANEL_SETTINGS"), "collapsible": True, "items": [
            model_link(_("PAGE_ADMIN_PANEL_SITE_SETTINGS"), "settings", "constance_config", "constance.change_config"),
            model_link(_("PAGE_ADMIN_PANEL_LEGAL_DOCUMENTS"), "office", "terms_legaldocument"),
            model_link(_("PAGE_ADMIN_PANEL_BANNERS"), "paint", "core_banner"),
            {"title": _("PAGE_ADMIN_PANEL_NOTIFICATION_BROADCAST"), "icon": "notify", "link": reverse_lazy("broadcast"),
             "active": partial(view_active, name="broadcast"),
             "permission": lambda request: request.user.is_superuser},
            model_link(_("PAGE_ADMIN_PANEL_ACTIVITY_LOG"), "updates", "admin_logentry"),
        ]},
    ],
}
