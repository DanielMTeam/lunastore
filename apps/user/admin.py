from .services.bans import active_bans
from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, DELETION
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group
from django.db import models
from django.shortcuts import redirect, render
from django.utils.html import format_html
from lunastore.admin_site import LunaModelAdmin, action
from django.http import HttpResponseNotAllowed, HttpResponseRedirect
from django.core.exceptions import PermissionDenied
from django.urls import reverse
from apps.core.logger import (
    TelegramLogger,
    record_admin_log,
    record_admin_logs,
    suppress_log_entry_telegram,
)
from apps.core.tasks import send_notification

from lunastore.mixins import SafeDeleteAdmin

from .forms import AddToGroupForm, UserBanForm
from .models import (
    BlacklistedUsername,
    DevRequestsModel,
    InviteToken,
    LunaPassportLink,
    NetworkGateEntry,
    NoSpamEvent,
    NoSpamRule,
    OIDCIdentity,
    ScraperGateEvent,
    User,
    UserActivityLog,
    UserBan,
)
from .tasks import CACHE_KEY


@admin.register(User)
class UserAdmin(BaseUserAdmin, LunaModelAdmin):
    fieldsets = (("Основная информация",
                  {"fields": ("username",
                              "email",
                              "description",
                              "password",
                              "avatar_path",
                              "avatar_id",
                              "badges",
                              "is_supporter",
                              "supporter_level",
                              "profile_splash",
                              "is_staff",
                              "is_superuser",
                              "is_active",
                              "invited_by",
                              ),
                   "description": 'Статус сотрудника разрешает вход в админ-панель. Суперпользователь имеет все права. Назначайте эти статусы только сотрудникам, которым нужен соответствующий доступ.',
                   },
                  ),
                 ("Дополнительная информация",
                  {"fields": ("telegram",
                              "discord",
                              "openvk",
                              "website")},
                  ),
                 ("Модерация",
                  {"fields": ("is_trusted",),
                   "description": "Доверенные авторы: заявки на публикацию и правку приложений/дистрибуций одобряются автоматически. Одобрение всё равно попадает в лог админки и в Telegram.",
                   },
                  ),
                 ("Безопасность (2FA)",
                  {"fields": ("totp_enabled",
                              "totp_secret")},
                  ),
                 )
    list_display = ["pk", "display_username", "email", "invited_by",
                    "is_trusted", "is_supporter"]
    list_filter = [
        "is_supporter",
        "is_trusted",
        "is_staff",
        "is_superuser",
        "is_active",
        "groups",
    ]
    search_fields = ["username", "email", "pk"]
    actions = ["disable_2fa"]
    actions_detail = ["login_as_user"]

    @admin.display(description="Юзернейм", ordering="username")
    def display_username(self, obj):
        return obj.username

    @action(description="Принудительно отключить 2FA", variant="warning")
    def disable_2fa(self, request, queryset):
        targets = list(queryset.only("id", "username"))
        count = queryset.update(totp_enabled=False, totp_secret=None)
        if targets:
            record_admin_logs(request.user, targets, "2FA force-disabled", action_flag=CHANGE)
            TelegramLogger.user_2fa_disabled(
                actor=request.user,
                usernames=[u.username for u in targets],
                user_ids=[u.pk for u in targets],
            )
        self.message_user(
            request,
            f"2FA успешно отключен для {count} пользователей.")

    @action(description="Войти от имени пользователя", permissions=["view"], variant="primary", method="GET")
    def login_as_user(self, request, object_id):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        if request.session.get("impersonated_by"):
            raise PermissionDenied("Сначала вернитесь в свой аккаунт.")
        from constance import config

        change_url = reverse("admin:user_user_change", args=[object_id])
        if not request.user.is_superuser and not (
            config.ALLOW_MODERATOR_LOGIN_AS_USER and request.user.groups.filter(name="Модераторы").exists()
        ):
            self.message_user(
                request,
                "Только суперпользователи (или модераторы, если разрешено) могут входить от чужого имени.",
                messages.ERROR,
            )
            return redirect(change_url)

        user_to_impersonate = self.get_object(request, object_id)
        if not user_to_impersonate or not user_to_impersonate.is_active:
            raise PermissionDenied("Этот аккаунт недоступен или отключён.")
        if user_to_impersonate.is_staff or user_to_impersonate.is_superuser:
            raise PermissionDenied("Вход от имени сотрудников и суперпользователей запрещён.")
        if active_bans().filter(user=user_to_impersonate).exists():
            raise PermissionDenied("Этот аккаунт заблокирован.")

        if request.method == "GET":
            request.current_app = self.admin_site.name
            return render(request, "admin/user/user/login_as_user.html", {
                **self.admin_site.each_context(request),
                "title": "Войти от имени пользователя",
                "target_user": user_to_impersonate,
                "change_url": change_url,
            })

        original_admin_id = request.user.id
        original_auth_hash = request.user.get_session_auth_hash()
        original_backend = request.session.get("_auth_user_backend")
        host = request.get_host()
        return_url = reverse("admin:user_user_changelist")
        frontend_url = "/index.php"
        if host.endswith(":8088"):
            return_url = f"//{host}{return_url}"
            frontend_url = f"//{host.removesuffix(':8088')}:9088{frontend_url}"
        elif host == "admin.lunastore.app":
            return_url = f"//{host}{return_url}"
            frontend_url = f"//lunastore.app{frontend_url}"

        with suppress_log_entry_telegram():
            self.log_change(request, user_to_impersonate, "Вход под аккаунтом пользователя")
        TelegramLogger.impersonation_started(request.user, user_to_impersonate)

        from django.contrib.auth import login
        login(
            request,
            user_to_impersonate,
            backend="django.contrib.auth.backends.ModelBackend")

        request.session["impersonated_by"] = original_admin_id
        request.session["impersonator_auth_hash"] = original_auth_hash
        request.session["impersonator_backend"] = original_backend
        request.session["impersonator_return_url"] = return_url
        return redirect(frontend_url)

    def save_model(self, request, obj, form, change):
        if obj.password:
            if not obj.password.startswith(
                ("bcrypt", "pbkdf2_sha256", "pbkdf2_sha1", "argon2", "scrypt")
            ):
                obj.set_password(obj.password)

            super().save_model(request, obj, form, change)


@admin.register(UserBan)
class UserBanAdmin(SafeDeleteAdmin):
    form = UserBanForm
    list_display = (
        "get_username",
        "reason",
        "is_permanent_display",
        "expires_at",
        "ban_by_ip_display",
        "created_at",
    )
    list_filter = SafeDeleteAdmin.list_filter + [
        "created_at",
        "is_permanent",
        "ban_by_ip",
    ]
    search_fields = ["user__username", "reason", "ip"]
    actions = SafeDeleteAdmin.actions + ["unban_selected_users", "remove_ip_ban_only"]

    @admin.display(description="Пользователь", ordering="user__username")
    def get_username(self, obj):
        return obj.user.username

    @admin.display(description="Бан по IP?", ordering="ip")
    def ban_by_ip_display(self, obj):
        return obj.ip

    @admin.display(description="Перманентный?", ordering="is_permanent")
    def is_permanent_display(self, obj):
        return obj.is_permanent

    @admin.action(description="Разблокировать пользователей")
    def unban_selected_users(self, request, queryset):
        bans = list(queryset.select_related("user"))
        unbanned_names = [b.user.username for b in bans if b.user]
        unbanned_ids = [b.user_id for b in bans if b.user]
        for ban_entry in bans:
            ban_entry.delete()
        if bans:
            record_admin_logs(request.user, bans, "user unbanned", action_flag=DELETION)
            TelegramLogger.users_unbanned(
                actor=request.user,
                usernames=unbanned_names,
                user_ids=unbanned_ids,
            )
            self.message_user(
                request, f"Успешно разблокировано {len(bans)} пользователей.")

    @admin.action(description="Снять блокировку по IP (но, оставить бан аккаунта)")
    def remove_ip_ban_only(self, request, queryset):
        ip_bans = list(queryset.filter(ban_by_ip=True).select_related("user"))
        updated_count = queryset.filter(
            ban_by_ip=True).update(
            ban_by_ip=False, ip=None)

        if updated_count > 0:
            from django.core.cache import cache

            cache.delete(CACHE_KEY)
            record_admin_logs(request.user, ip_bans, "IP ban removed", action_flag=CHANGE)
            TelegramLogger.ip_bans_removed(
                actor=request.user,
                count=updated_count,
                usernames=[b.user.username for b in ip_bans if b.user],
            )
            self.message_user(
                request, f"Успешно снята блокировка по IP для {updated_count} записей")
        else:
            self.message_user(
                request,
                "Среди выбранных записей нет блокировок по IP",
                level=messages.WARNING,
            )


admin.site.unregister(Group)


class GroupAdmin(LunaModelAdmin):
    form = AddToGroupForm
    filter_horizontal = ["permissions",]

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if "users" not in self.filter_horizontal:
            self.filter_horizontal = tuple(self.filter_horizontal) + ("users",)

        return form


admin.site.register(Group, GroupAdmin)
admin.site.register(UserActivityLog)


@admin.register(DevRequestsModel)
class DevRequestsAdmin(SafeDeleteAdmin):
    change_list_template = "admin/decline_forms/change_list_custom.html"
    change_form_template = "admin/decline_forms/change_form_custom.html"

    list_display = ("id", "user", "github", "mail")
    search_fields = ["github", "mail"]
    list_filter = SafeDeleteAdmin.list_filter
    actions = SafeDeleteAdmin.actions + ["approve_request", "reject_request"]
    actions_detail = ["approve_request", "reject_request"]
    readonly_fields = (
        "user_info_link",
        "user",
        "mail",
        "github",
        "about_you",
        "why_you_choose_us",
    )

    def user_info_link(self, obj):
        if not obj.user:
            return "No user associated"

        url_site = f"/profile.php?id={obj.user.id}"

        return format_html(
            """
            <div style="line-height: 1.5;">
                <a href="{}" target="_blank" style="font-weight: bold;">🔗 Профиль на сайте</a><br>
                <br>
                <span style="color: #666;">Email:</span> {}<br>
                <span style="color: #666;">Юзернейм:</span> {}<br>
                <span style="color: #666;">Дата регистрации:</span> {}
            </div>
            """,
            url_site,
            obj.user.email,
            obj.user.username,
            obj.user.date_joined.strftime("%d.%m.%Y %H:%M"),
        )

    user_info_link.short_description = ""

    @action(description="Одобрить заявку", variant="approve")
    def approve_request(
            self,
            request,
            queryset=None,
            object_id=None,
            **kwargs):
        if queryset is None:
            queryset = self.get_queryset(request).filter(pk=object_id)
        group, created = Group.objects.get_or_create(name="Разработчики")

        success_count = 0
        for dev_request in queryset.select_related("user"):
            user = dev_request.user
            if user:
                user.groups.add(group)
                success_count += 1
                send_notification.enqueue(
                    user_id=dev_request.user.id,
                    title_key="NOTIF_DEVSTATUS_ACCEPTED_TITLE",
                    content_key="NOTIF_DEVSTATUS_ACCEPTED_DESCRIPTION",
                    meta={"icon": "help.png"}
                )
                record_admin_log(request.user, dev_request, "dev request approved", action_flag=CHANGE)
                TelegramLogger.dev_request_decision(
                    approved=True,
                    target_user=user,
                    actor=request.user,
                )
                dev_request.delete()
        self.message_user(
            request,
            f"Успешно одобрено {success_count} заявок и добавлено в группу 'Разработчики'.",
            messages.SUCCESS,
        )
        opts = self.model._meta
        return redirect(f"admin:{opts.app_label}_{opts.model_name}_changelist")

    @action(description="Отклонить заявку", variant="danger")
    def reject_request(self, request, queryset=None, object_id=None, **kwargs):
        if queryset is None:
            queryset = self.get_queryset(request).filter(pk=object_id)

        opts = self.model._meta
        changelist_url = reverse(
            f"admin:{
                opts.app_label}_{
                opts.model_name}_changelist")
        reason = request.POST.get("reject_reason")

        if not reason:
            self.message_user(
                request,
                "Ошибка: Причина не была указана.",
                messages.ERROR)
            referer = request.META.get("HTTP_REFERER", changelist_url)
            return HttpResponseRedirect(referer)

        count = queryset.count()
        for dev_request in queryset.select_related("user"):
            if dev_request.user:
                send_notification.enqueue(
                    user_id=dev_request.user.id,
                    title_key="NOTIF_DEVSTATUS_DECLINED_TITLE",
                    content_key="NOTIF_DEVSTATUS_DECLINED_DESCRIPTION",
                    context={"reason": reason},
                    meta={"icon": "help.png"}
                )
                record_admin_log(request.user, dev_request, f"dev request rejected: {reason}", action_flag=CHANGE)
                TelegramLogger.dev_request_decision(
                    approved=False,
                    target_user=dev_request.user,
                    actor=request.user,
                    reason=str(reason),
                )

        queryset.delete()
        self.message_user(
            request, f"Отклонено и удалено заявок: {count}", messages.SUCCESS
        )
        opts = self.model._meta
        return redirect(f"admin:{opts.app_label}_{opts.model_name}_changelist")

    fieldsets = (("Основная информация по заявке",
                  {"fields": ("user",
                              "mail",
                              "github",
                              "about_you",
                              "why_you_choose_us"),
                   "description": "Информация, предоставленная пользователем в заявке на статус разработчика",
                   },
                  ),
                 ("Информация по объекту User (пользователю)",
                  {"fields": ("user_info_link",
                              ),
                   "description": "Информация о пользователе, подавшем заявку",
                   },
                  ),
                 )


@admin.register(BlacklistedUsername)
class BlacklistedUsernameAdmin(SafeDeleteAdmin):
    list_display = ("word", "is_regex")
    search_fields = ["word"]
    list_filter = SafeDeleteAdmin.list_filter + [
        "is_regex",
    ]


@admin.register(InviteToken)
class InviteTokenAdmin(LunaModelAdmin):
    list_display = ("owner", "code", "created_at")
    list_filter = ("created_at",)


@admin.register(NoSpamRule)
class NoSpamRuleAdmin(LunaModelAdmin):
    list_display = (
        "name",
        "is_enabled",
        "priority",
        "entrypoints",
        "action",
        "match_type",
        "updated_at",
    )
    search_fields = ("name", "pattern", "reason_template", "entrypoints")
    list_filter = ("is_enabled", "action", "match_type", "is_permanent", "ban_by_ip")
    actions = ("enable_rules", "disable_rules")
    actions_detail = ("enable_rule_detail", "disable_rule_detail")
    fieldsets = (
        (
            "Как работать",
            {
                "fields": (),
                "description": (
                    "<p><strong>Быстрый старт:</strong></p>"
                    "<ol>"
                    "<li>Включите <code>NOSPAM_ENABLED</code> в "
                    "<em>Настройки сайта → NoSpam и anti-raider</em>.</li>"
                    "<li>Создайте правило с действием <strong>Только лог</strong> "
                    "и проверьте срабатывания в разделе "
                    "<em>noSpam события</em>.</li>"
                    "<li>Если правило ловит нужных — смените действие на "
                    "<strong>Бан</strong> или <strong>Удаление</strong>.</li>"
                    "</ol>"
                    "<p><strong>Типы фильтров:</strong></p>"
                    "<ul>"
                    "<li><strong>Домен email</strong> — паттерн: <code>tempmail.com</code></li>"
                    "<li><strong>Email / Username / User-Agent / Invite regex</strong> — "
                    "обычное regex, например <code>^bot</code> или <code>.*@mail\\.ru$</code></li>"
                    "<li><strong>IP CIDR</strong> — подсеть, например <code>10.0.0.0/8</code></li>"
                    "<li><strong>Код страны</strong> — ISO-код: <code>RU</code>, <code>US</code></li>"
                    "<li><strong>Диапазон ID</strong> — формат <code>мин:макс</code>, "
                    "например <code>100:500</code> (можно одно значение: <code>42</code>)</li>"
                    "<li><strong>Сигнал скорости</strong> — в payload: "
                    "<code>{\"max_hits\": 5, \"window_seconds\": 60}</code></li>"
                    "</ul>"
                    "<p><strong>Точки входа</strong> (через запятую): "
                    "<code>register</code>, <code>login</code>, <code>jwt_token</code>, "
                    "<code>profile_email</code>, <code>profile_username</code>, "
                    "<code>dev_status</code>. Если поле пустое — правило работает везде.</p>"
                    "<p><strong>Пример:</strong> блок домена на регистрации — "
                    "тип <em>Домен email</em>, паттерн <code>guerrillamail.com</code>, "
                    "точки входа <code>register</code>, действие <em>Бан</em>.</p>"
                ),
            },
        ),
        (
            "Основное",
            {
                "fields": (
                    "name",
                    "is_enabled",
                    "priority",
                    "entrypoints",
                    "action",
                    "reason_template",
                ),
            },
        ),
        (
            "Условие срабатывания",
            {
                "fields": (
                    "match_type",
                    "pattern",
                    "payload",
                ),
                "description": (
                    "Поле <strong>Паттерн</strong> зависит от типа фильтра. "
                    "Для <em>Сигнала скорости</em> используйте "
                    "<strong>Доп. настройки</strong> (JSON), а не паттерн."
                ),
            },
        ),
        (
            "Параметры бана",
            {
                "fields": (
                    "ban_by_ip",
                    "is_permanent",
                    "ban_duration_minutes",
                ),
                "description": (
                    "Используется только при действии <strong>Бан</strong>. "
                    "Если перманентный бан выключен — срок берётся из "
                    "<em>Длительность бана (мин)</em>."
                ),
            },
        ),
    )

    def _log_rules_toggle(self, request, rules, enabled: bool) -> None:
        if not rules:
            return
        msg = "noSpam rule enabled" if enabled else "noSpam rule disabled"
        record_admin_logs(request.user, rules, msg, action_flag=CHANGE)
        TelegramLogger.nospam_rules_toggled(
            actor=request.user,
            enabled=enabled,
            rule_names=[r.name for r in rules],
        )

    @admin.action(description="Включить выбранные правила")
    def enable_rules(self, request, queryset):
        rules = list(queryset.only("id", "name"))
        count = queryset.update(is_enabled=True)
        self._log_rules_toggle(request, rules, enabled=True)
        self.message_user(request, f"Включено правил: {count}", level=messages.SUCCESS)

    @admin.action(description="Выключить выбранные правила")
    def disable_rules(self, request, queryset):
        rules = list(queryset.only("id", "name"))
        count = queryset.update(is_enabled=False)
        self._log_rules_toggle(request, rules, enabled=False)
        self.message_user(request, f"Выключено правил: {count}", level=messages.SUCCESS)

    @action(description="Включить правило", variant="approve")
    def enable_rule_detail(self, request, object_id):
        rule = self.get_object(request, object_id)
        if rule is None:
            self.message_user(request, "Правило не найдено.", level=messages.ERROR)
            return redirect(reverse("admin:user_nospamrule_changelist"))
        rule.is_enabled = True
        rule.save(update_fields=["is_enabled"])
        self._log_rules_toggle(request, [rule], enabled=True)
        self.message_user(request, f"Правило «{rule.name}» включено.", level=messages.SUCCESS)
        return redirect(reverse("admin:user_nospamrule_change", args=[object_id]))

    @action(description="Выключить правило", variant="warning")
    def disable_rule_detail(self, request, object_id):
        rule = self.get_object(request, object_id)
        if rule is None:
            self.message_user(request, "Правило не найдено.", level=messages.ERROR)
            return redirect(reverse("admin:user_nospamrule_changelist"))
        rule.is_enabled = False
        rule.save(update_fields=["is_enabled"])
        self._log_rules_toggle(request, [rule], enabled=False)
        self.message_user(request, f"Правило «{rule.name}» выключено.", level=messages.SUCCESS)
        return redirect(reverse("admin:user_nospamrule_change", args=[object_id]))


@admin.register(NoSpamEvent)
class NoSpamEventAdmin(LunaModelAdmin):
    list_display = ("created_at", "entrypoint", "action", "ip", "user", "rule", "reason")
    search_fields = ("entrypoint", "reason", "ip", "matched_value")
    list_filter = ("entrypoint", "action", "created_at")
    fieldsets = (
        (
            "О событии",
            {
                "fields": (
                    "created_at",
                    "entrypoint",
                    "action",
                    "reason",
                    "rule",
                    "user",
                    "ip",
                    "matched_value",
                    "context",
                ),
                "description": (
                    "Журнал срабатываний noSpam. Используйте его для проверки правил "
                    "в режиме <strong>Только лог</strong> перед включением бана или удаления."
                ),
            },
        ),
    )
    readonly_fields = (
        "created_at",
        "entrypoint",
        "action",
        "ip",
        "user",
        "rule",
        "reason",
        "matched_value",
        "context",
    )

    def has_add_permission(self, request):
        return False


@admin.register(LunaPassportLink)
class LunaPassportLinkAdmin(SafeDeleteAdmin):
    list_display = ("id", "user", "sign_in", "passport_name", "sub", "linked_at")
    search_fields = ("sub", "sign_in", "passport_name", "user__username", "user__email")
    list_filter = SafeDeleteAdmin.list_filter + ["linked_at"]
    readonly_fields = ("linked_at",)
    raw_id_fields = ("user",)


@admin.register(OIDCIdentity)
class OIDCIdentityAdmin(LunaModelAdmin):
    list_display = ("user", "issuer", "subject")
    autocomplete_fields = ("user",)

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_add_permission = has_change_permission = has_delete_permission = has_view_permission


@admin.register(NetworkGateEntry)
class NetworkGateEntryAdmin(LunaModelAdmin):
    list_display = (
        "target_type",
        "target_value",
        "action",
        "source",
        "is_active",
        "expires_at",
        "escalation_level",
        "hit_count",
        "created_at",
    )
    list_filter = ("action", "target_type", "source", "is_active", "created_at")
    search_fields = ("target_value", "reason")
    actions = ("convert_to_allowlist", "activate_entries", "deactivate_entries")
    list_before_template = "admin/user/networkgateentry_status.html"

    def changelist_view(self, request, extra_context=None):
        from django.conf import settings as dj_settings
        from apps.core.utils import get_client_ip
        from apps.user.services.abuseipdb import get_daily_quota_usage
        from apps.user.services.asn import get_asn_db_status, lookup_asn
        from apps.user.services.scraper_gate import ScraperGateService

        cfg = ScraperGateService.get_config()
        admin_ip = get_client_ip(request)
        admin_asn_info = lookup_asn(admin_ip) if admin_ip else None
        trusted_proxies = getattr(dj_settings, "TRUSTED_PROXIES", []) or []

        context = dict(extra_context or {})
        context["scraper_gate_status"] = {
            "mode": cfg.mode,
            "captcha_threshold": cfg.captcha_threshold,
            "auth_threshold": cfg.auth_threshold,
            "asn_db": get_asn_db_status(),
            "trusted_proxies_count": len(trusted_proxies),
            "abuse_quota_used": get_daily_quota_usage(),
            "abuse_quota_limit": cfg.abuseipdb_daily_limit,
            "admin_ip": admin_ip,
            "admin_asn": admin_asn_info.asn if admin_asn_info else None,
            "admin_asn_org": admin_asn_info.org if admin_asn_info else "",
        }
        return super().changelist_view(request, extra_context=context)

    @admin.action(description="Перевести в белый список (Allowlist)")
    def convert_to_allowlist(self, request, queryset):
        from apps.user.services.scraper_gate import ScraperGateService

        converted = 0
        for entry in queryset:
            allow_obj, created = NetworkGateEntry.objects.update_or_create(
                target_type=entry.target_type,
                target_value=entry.target_value,
                action=NetworkGateEntry.Action.ALLOW,
                defaults={
                    "source": NetworkGateEntry.Source.MANUAL,
                    "is_active": True,
                    "expires_at": None,
                    "reason": f"Allowlisted from {entry.source}: {entry.reason}"[:255],
                },
            )
            if entry.pk != allow_obj.pk:
                entry.is_active = False
                entry.save(update_fields=["is_active", "updated_at"])
            converted += 1
        ScraperGateService.invalidate_rules_cache()
        self.message_user(request, f"Переведено в белый список: {converted}", level=messages.SUCCESS)

    @admin.action(description="Активировать выбранные правила")
    def activate_entries(self, request, queryset):
        from apps.user.services.scraper_gate import ScraperGateService

        updated = queryset.update(is_active=True)
        ScraperGateService.invalidate_rules_cache()
        self.message_user(request, f"Активировано правил: {updated}", level=messages.SUCCESS)

    @admin.action(description="Деактивировать выбранные правила")
    def deactivate_entries(self, request, queryset):
        from apps.user.services.scraper_gate import ScraperGateService

        updated = queryset.update(is_active=False)
        ScraperGateService.invalidate_rules_cache()
        self.message_user(request, f"Деактивировано правил: {updated}", level=messages.SUCCESS)


@admin.register(ScraperGateEvent)
class ScraperGateEventAdmin(LunaModelAdmin):
    list_display = (
        "created_at",
        "mode",
        "decision",
        "score",
        "ip",
        "subnet",
        "asn",
        "country_code",
        "trigger_type",
        "path",
    )
    list_filter = ("mode", "decision", "trigger_type", "country_code", "created_at")
    search_fields = ("ip", "subnet", "asn_org", "path", "user_agent")
    readonly_fields = (
        "created_at",
        "mode",
        "decision",
        "score",
        "ip",
        "subnet",
        "asn",
        "asn_org",
        "country_code",
        "trigger_type",
        "path",
        "user_agent",
        "entry",
        "details",
    )

    def has_add_permission(self, request):
        return False
