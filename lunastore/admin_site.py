import json
from dataclasses import dataclass
from functools import update_wrapper

from django.conf import settings
from django.contrib import admin
from django.contrib.admin.options import ActionLocation
from django.contrib.auth import logout as auth_logout
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseNotAllowed, HttpResponseRedirect
from django.urls import path, reverse
from django.utils.module_loading import import_string
from django.utils.translation import get_language


_ADMIN_TEXTS = {
    "select_action": {
        "ru": "— Выберите действие —",
        "en": "— Select action —",
        "uk": "— Оберіть дію —",
        "be": "— Абярыце дзеянне —",
        "kk": "— Әрекетті таңдаңыз —",
    },
    "add": {
        "ru": "Добавить",
        "en": "Add",
        "uk": "Додати",
        "be": "Дадаць",
        "kk": "Қосу",
    },
    "create_prefix": {
        "ru": "Создание",
        "en": "Create",
        "uk": "Створення",
        "be": "Стварэнне",
        "kk": "Құру",
    },
    "edit_prefix": {
        "ru": "Редактирование",
        "en": "Edit",
        "uk": "Редагування",
        "be": "Рэдагаванне",
        "kk": "Өңдеу",
    },
    "view_prefix": {
        "ru": "Просмотр",
        "en": "View",
        "uk": "Перегляд",
        "be": "Прагляд",
        "kk": "Қарау",
    },
    "confirm_delete_single": {
        "ru": "Вы уверены, что хотите удалить этот объект? Указанные ниже связанные объекты также будут удалены.",
        "en": "Are you sure you want to delete this object? All of the following related items will also be deleted.",
        "uk": "Ви впевнені, що хочете видалити цей об'єкт? Зазначені нижче пов'язані об'єкти також будуть видалені.",
        "be": "Вы ўпэўненыя, што хочаце выдаліць гэты аб'ект? Указаныя ніжэй звязаныя аб'екты таксама будуць выдаленыя.",
        "kk": "Бұл нысанды жойғыңыз келетініне сенімдісіз бе? Төмендегі байланысты нысандар да жойылады.",
    },
    "confirm_delete_multiple": {
        "ru": "Вы уверены, что хотите удалить выбранные объекты? Все указанные ниже объекты и связанные с ними элементы также будут удалены.",
        "en": "Are you sure you want to delete the selected objects? All of the following objects and their related items will also be deleted.",
        "uk": "Ви впевнені, що хочете видалити вибрані об'єкти? Усі зазначені нижче об'єкти та пов'язані з ними елементи також будуть видалені.",
        "be": "Вы ўпэўненыя, што хочаце выдаліць выбраныя аб'єкты? Усе ўказаныя ніжэй аб'екты і звязаныя з імі элементы таксама будуць выдаленыя.",
        "kk": "Таңдалған нысандарды жойғыңыз келетініне сенімдісіз бе? Төмендегі барлық нысандар мен оларға байланысты элементтер де жойылады.",
    },
}


def get_admin_text(key):
    lang = (get_language() or "ru").split("-")[0].lower()
    variants = _ADMIN_TEXTS.get(key, {})
    return variants.get(lang) or variants.get("ru") or key


def get_all_admin_texts():
    return {key: get_admin_text(key) for key in _ADMIN_TEXTS}


def action(
    function=None,
    *,
    permissions=None,
    description=None,
    url_path=None,
    variant="primary",
    method="POST",
):
    def decorator(func):
        if permissions is not None:
            func.allowed_permissions = permissions
        if description is not None:
            func.short_description = description
        if url_path is not None:
            func.url_path = url_path
        func.luna_variant = variant or "primary"
        func.luna_method = (method or "POST").upper()
        return func

    if function is None:
        return decorator
    return decorator(function)


@dataclass
class DetailAction:
    name: str
    title: str
    url: str
    variant: str = "primary"
    method: str = "POST"


# lazy badge wrapper so sidebar assembly does not hit the db
class _LazyBadge:
    def __init__(self, resolver, raw_badge, request):
        self._resolver = resolver
        self._raw_badge = raw_badge
        self._request = request
        self._evaluated = False
        self._value = ""

    def _compute(self):
        if not self._evaluated:
            result = self._resolver(self._raw_badge, self._request)
            self._value = str(result) if result else ""
            self._evaluated = True
        return self._value

    def __bool__(self):
        return bool(self._compute())

    def __str__(self):
        return self._compute()


class LunaAdminSite(admin.AdminSite):
    def _resolve_callable(self, value, request):
        if callable(value):
            return value(request)
        if isinstance(value, str):
            return import_string(value)(request)
        return value

    def get_sidebar_list(self, request):
        from lunastore.admin_navigation import SIDEBAR

        groups = []
        for group in SIDEBAR.get("navigation", []):
            resolved_items = []
            has_visible = False
            for raw_item in group.get("items", []):
                perm_check = raw_item.get("permission")
                if perm_check is None:
                    has_perm = True
                else:
                    has_perm = bool(self._resolve_callable(perm_check, request))

                active_check = raw_item.get("active", False)
                is_active = bool(self._resolve_callable(active_check, request)) if active_check else False

                badge_val = ""
                if has_perm and raw_item.get("badge"):
                    badge_val = _LazyBadge(self._resolve_callable, raw_item["badge"], request)

                if has_perm:
                    has_visible = True

                resolved_items.append({
                    "title": raw_item["title"],
                    "icon": raw_item.get("icon", "other"),
                    "link": str(raw_item["link"]),
                    "active": is_active,
                    "has_permission": has_perm,
                    "badge": badge_val,
                })

            groups.append({
                "title": group.get("title", ""),
                "collapsible": group.get("collapsible", False),
                "primary": bool(group.get("primary", False)),
                "items": resolved_items,
                "has_visible_items": has_visible,
            })
        return groups

    def _build_main_site_base(self, request):
        if settings.DEBUG:
            host = request.get_host()
            if ":8088" in host:
                return f"{request.scheme}://{host.replace(':8088', ':9088')}"
        return (getattr(settings, "TELEGRAM_SITE_BASE_URL", "") or "").strip().rstrip("/")

    def _build_main_site_url(self, request, path_suffix="/index.php"):
        base_site = self._build_main_site_base(request)
        if base_site:
            return f"{base_site}{path_suffix}"
        return path_suffix

    def each_context(self, request):
        context = super().each_context(request)
        env_label, env_level = ("Development", "dev") if settings.DEBUG else ("Production", "prod")
        context.update({
            "sidebar_navigation": self.get_sidebar_list(request) if request.user.is_staff else [],
            "environment_label": env_label,
            "environment_level": env_level,
            "luna_site_url": self._build_main_site_url(request, "/index.php"),
            "luna_admin_texts": get_all_admin_texts(),
        })
        return context

    def login(self, request, extra_context=None):
        if request.user.is_authenticated:
            if request.user.is_active and request.user.is_staff:
                return HttpResponseRedirect(reverse("admin:index"))
            return HttpResponseRedirect(self._build_main_site_url(request, "/index.php"))
        return HttpResponseRedirect(
            self._build_main_site_url(request, "/login.php?next=/admin_redirect.php")
        )

    def logout(self, request, extra_context=None):
        if request.method == "POST":
            auth_logout(request)
            return HttpResponseRedirect(self._build_main_site_url(request, "/login.php"))
        return HttpResponseRedirect(reverse("admin:index"))

    def index(self, request, extra_context=None):
        from apps.core.dashboard import callback as dashboard_callback

        context = dict(extra_context or {})
        dashboard_callback(request, context)
        return super().index(request, extra_context=context)


class LunaModelAdmin(admin.ModelAdmin):
    actions_detail = ()
    list_before_template = None

    def _has_detail_action_permission(self, request, method):
        allowed = getattr(method, "allowed_permissions", None)
        if not allowed:
            return self.has_change_permission(request)
        for perm in allowed:
            if "." in perm:
                if not request.user.has_perm(perm):
                    return False
            else:
                checker = getattr(self, f"has_{perm}_permission", None)
                if checker is None or not checker(request):
                    return False
        return True

    def get_detail_action_url_name(self, action_name):
        info = self.opts.app_label, self.opts.model_name
        return f"{info[0]}_{info[1]}_{action_name}"

    def _wrap_detail_action(self, action_name, method):
        required_method = getattr(method, "luna_method", "POST")

        def view(request, object_id):
            if not self._has_detail_action_permission(request, method):
                raise PermissionDenied
            if required_method == "POST" and request.method != "POST":
                return HttpResponseNotAllowed(["POST"])
            return method(request, object_id=object_id)

        view = self.admin_site.admin_view(view)
        return update_wrapper(view, method)

    def get_urls(self):
        urls = super().get_urls()
        detail_urls = []
        for action_name in self.actions_detail or ():
            method = getattr(self, action_name, None)
            if method is None:
                continue
            url_segment = getattr(method, "url_path", None) or action_name
            detail_urls.append(
                path(
                    f"<path:object_id>/{url_segment}/",
                    self._wrap_detail_action(action_name, method),
                    name=self.get_detail_action_url_name(action_name),
                )
            )
        return detail_urls + urls

    def get_actions_detail(self, request, object_id):
        if not object_id:
            return []
        actions = []
        for action_name in self.actions_detail or ():
            method = getattr(self, action_name, None)
            if method is None or not self._has_detail_action_permission(request, method):
                continue
            url_name = f"admin:{self.get_detail_action_url_name(action_name)}"
            title = getattr(method, "short_description", action_name.replace("_", " ").capitalize())
            variant = getattr(method, "luna_variant", "primary")
            http_method = getattr(method, "luna_method", "POST")
            actions.append(
                DetailAction(
                    name=action_name,
                    title=str(title),
                    url=reverse(url_name, args=[object_id]),
                    variant=variant,
                    method=http_method,
                )
            )
        return actions

    def get_action_choices(self, request, default_choices=None, action_location=ActionLocation.CHANGE_LIST):
        if default_choices is None:
            default_choices = [("", get_admin_text("select_action"))]
        return super().get_action_choices(
            request,
            default_choices=default_choices,
            action_location=action_location,
        )

    def get_inline_formsets(self, request, formsets, inline_instances, obj=None):
        inline_formsets = super().get_inline_formsets(request, formsets, inline_instances, obj=obj)
        add_label = get_admin_text("add")
        for inline_fs in inline_formsets:
            original_data_fn = inline_fs.inline_formset_data

            def _make_data_fn(fn, verbose_name):
                def _wrapped():
                    raw = fn()
                    try:
                        data = json.loads(raw)
                        data.setdefault("options", {})["addText"] = f"+ {add_label}: {verbose_name}"
                        return json.dumps(data)
                    except (TypeError, ValueError):
                        return raw
                return _wrapped

            inline_fs.inline_formset_data = _make_data_fn(
                original_data_fn,
                str(inline_fs.opts.verbose_name),
            )
        return inline_formsets

    def changelist_view(self, request, extra_context=None):
        context = dict(extra_context or {})
        context.setdefault("title", str(self.opts.verbose_name_plural).capitalize())
        if self.list_before_template:
            context.setdefault("list_before_template", self.list_before_template)
        response = super().changelist_view(request, extra_context=context)
        if (
            hasattr(response, "context_data")
            and isinstance(response.context_data, dict)
            and "cl" in response.context_data
        ):
            response.context_data["title"] = str(self.opts.verbose_name_plural).capitalize()
        return response

    def add_view(self, request, form_url="", extra_context=None):
        context = dict(extra_context or {})
        context.setdefault("title", f"{get_admin_text('create_prefix')}: {self.opts.verbose_name}")
        return super().add_view(request, form_url=form_url, extra_context=context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        context = dict(extra_context or {})
        context["detail_actions"] = self.get_actions_detail(request, object_id)
        prefix_key = "edit_prefix" if self.has_change_permission(request) else "view_prefix"
        context.setdefault("title", f"{get_admin_text(prefix_key)}: {self.opts.verbose_name}")
        return super().change_view(request, object_id, form_url=form_url, extra_context=context)
