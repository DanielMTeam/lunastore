from django.contrib.admin.apps import AdminConfig


class LunaAdminConfig(AdminConfig):
    default_site = "lunastore.admin_site.LunaAdminSite"
