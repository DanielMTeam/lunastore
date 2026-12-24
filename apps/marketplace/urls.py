# url configuration for marketplace app
from django.urls import path, re_path

from . import views, views_badges
from .views_rights import application_rights

urlpatterns = [
    path("app_rights.php/<int:pk>/", application_rights, name="app_rights"),
    path("app_rights_add.php/<int:pk>/", application_rights, {"add": True}, name="app_rights_add"),
    path("app_rights_edit.php/<int:pk>/<int:user_id>/", application_rights, name="app_rights_edit"),
    path("", views.home_redirect, name="home"),
    path("index.php", views.marketplace, name="index"),
    path("store.php", views.store_listing, name="store_listing"),
    path("category.php", views.category, name="category"),
    path("addons.php", views.app_addons, name="app_addons"),
    path("app.php", views.app, name="app"),
    path("app_add.php", views.app_add, name="app_add"),
    path("settings_apps.php", views.settings_apps, name="settings_apps"),
    path(
        "edit_app_info.php/<int:pk>/", views.application_edit_info, name="edit_app_info"
    ),
    path("app_stats.php/<int:pk>/", views.application_stats, name="app_stats"),
    path("community_access.php/<int:pk>/", views.community_access, name="community_access"),
    path("search.php", views.search, name="search"),
    path("report_app.php", views.report_app, name="report_app"),
    path("report_problem.php", views.report_problem, name="report_problem"),
    path("download.php", views.download_list, name="download"),
    path("distributions.php", views.manage_distributions, name="manage_distributions"),
    path(
        "distribution_edit.php/<int:dist_pk>/",
        views.distribution_edit,
        name="distribution_edit",
    ),
    path(
        "distribution_delete.php/<int:dist_pk>/",
        views.distribution_delete,
        name="distribution_delete",
    ),
    path(
        "distribution_create.php/<int:app_id>/",
        views.distribution_create,
        name="distribution_create",
    ),
    path("distribution_resolve.php", views.distribution_resolve, name="distribution_resolve"),
    path("distribution_suggest_deps.php", views.distribution_suggest_deps, name="distribution_suggest_deps"),
    path("get_dist_file/<int:dist_pk>/", views.get_file_action, name="download_action"),
    path("rate_app.php", views.rate_app, name="rate_app"),
    path("delete_review.php", views.delete_review, name="delete_review"),
    path("reply_review.php", views.reply_review, name="reply_review"),
    path("delete_review_reply.php", views.delete_review_reply, name="delete_review_reply"),
    path("collections.php", views.collections, name="collections"),
    re_path(
        r"^badge/app/(?P<app_id>[0-9]{1,19})\.(?P<ext>svg|png)$",
        views_badges.app_badge,
        name="app_badge",
    ),
    re_path(
        r"^badge/lunastore\.(?P<ext>svg|png)$",
        views_badges.lunastore_badge,
        name="lunastore_badge",
    ),
]
