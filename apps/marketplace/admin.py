from constance import config
from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, DELETION
from apps.core.logger import TelegramLogger, record_admin_log, record_admin_logs
from django.core.exceptions import ImproperlyConfigured
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils.html import format_html, format_html_join
from urllib.parse import unquote
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from lunastore.admin_site import LunaModelAdmin, action
from apps.core.tasks import send_notification
from safedelete.models import HARD_DELETE
from lunastore.mixins import SafeDeleteAdmin
from . import translation
from .admin_comparison import RequestComparisonMixin
from .admin_preview import RequestPreviewMixin
from .forms import (
    ApplicationAdminForm,
    DistributionAdminForm,
    build_lunabox_manifest,
    clean_wp_distribution_fields,
    get_translated_widgets_dict,
    LUNABOX_PATH_REQUIRED_TYPES,
    LUNABOX_TYPE_CHOICES,
)
from .widgets import LunaMarkdownTextareaWidget
from .models import *
from .services.distributions import normalize_distribution_language_fields
from .services.moderation import (
    approve_app_create_request,
    approve_app_edit_request,
    approve_dist_create_request,
    approve_dist_edit_request,
)
from modeltranslation.admin import TabbedTranslationAdmin, TranslationTabularInline, TranslationStackedInline
import logging
import time
import jwt
from uuid import uuid4


logger = logging.getLogger(__name__)


@admin.register(Platform)
class PlatformAdmin(LunaModelAdmin):
    list_display = ("name", "code")
    search_fields = ("name", "code")
    readonly_fields = ("code",)

    def get_readonly_fields(self, request, obj=None):
        return self.readonly_fields if obj else ()

    def has_delete_permission(self, request, obj=None):
        return False


def _build_direct_cdn_download_url(obj) -> str | None:
    if not obj.cdn_file_id:
        return None

    if not settings.LUNASPIRE_SECRET_KEY:
        logger.warning("missing LUNASPIRE_SECRET_KEY, cannot build direct CDN url")
        return None

    try:
        payload = {
            "type": "cdn-download",
            "file_id": int(obj.cdn_file_id),
            "exp": int(time.time()) + 600,
            "jti": uuid4().hex,
        }
        if getattr(obj, "app_id", None):
            payload["app_id"] = int(obj.app_id)

        download_token = jwt.encode(
            payload,
            settings.LUNASPIRE_SECRET_KEY,
            algorithm="HS256",
        )

        spire_url = str(settings.LUNASPIRE_URL).strip()
        if not spire_url:
            raise ImproperlyConfigured("LUNASPIRE_URL is empty")
        if not spire_url.startswith(("http://", "https://")):
            spire_url = f"https://{spire_url}"
        return f"{spire_url.rstrip('/')}/cdn/download?token={download_token}"
    except Exception:
        logger.exception(
            "failed to build direct cdn download url for file_id=%s",
            obj.cdn_file_id,
        )
        return None


def _render_distribution_security_check(obj, refresh_url: str | None = None) -> str:
    if not obj.cdn_hash:
        return '<div class="info_splash_noicon">Файл не загружался (только внешняя ссылка).</div>'

    if obj.virustotal_url:
        vt_link = format_html(
            '<a href="{url}" target="_blank" rel="noopener noreferrer" class="action_button">'
            'Перейти к отчету VirusTotal</a>',
            url=obj.virustotal_url,
        )
        vt_link_text = format_html(
            '<div class="luna-sec-url">{url}</div>',
            url=obj.virustotal_url,
        )
    else:
        vt_link = '<div class="error_splash"><div class="error_icon_small"></div><div class="splash_text"><b>Ссылка VirusTotal не указана.</b></div></div>'
        vt_link_text = ""

    download_link_id = f"cdn_download_link_{obj.id}"
    download_status_id = f"cdn_download_status_{obj.id}"
    download_action_url = None
    if refresh_url:
        download_action_url = refresh_url.replace(
            "/refresh-cdn-download/",
            "/direct-cdn-download/",
        )
    direct_cdn_url = _build_direct_cdn_download_url(obj)
    if direct_cdn_url:
        refresh_button = ""
        refresh_script = ""
        if refresh_url and obj.cdn_file_id:
            refresh_button = f"""
                <button type="button" onclick="refreshCdnDownloadLink_{obj.id}()"
                        class="action_button action_button_secondary">
                    Обновить ссылку
                </button>
            """
            refresh_script = f"""
                <script>
                    async function fetchFreshCdnDownloadLink_{obj.id}() {{
                        const linkElem = document.getElementById("{download_link_id}");
                        const statusElem = document.getElementById("{download_status_id}");
                        if (!linkElem || !statusElem) {{
                            return null;
                        }}

                        statusElem.textContent = "Обновление...";
                        linkElem.classList.add("luna-btn-disabled");
                        try {{
                            const refreshUrl = "{refresh_url}" + "?_ts=" + Date.now();
                            const response = await fetch(refreshUrl, {{
                                cache: "no-store",
                                credentials: "same-origin",
                                headers: {{
                                    "X-Requested-With": "XMLHttpRequest",
                                }},
                            }});
                            const data = await response.json();
                            if (!response.ok) {{
                                throw new Error(data.error || "Не удалось обновить ссылку");
                            }}

                            linkElem.href = data.url;
                            statusElem.textContent = "Ссылка обновлена";
                            window.setTimeout(function () {{
                                statusElem.textContent = "";
                            }}, 3000);
                            return data.url;
                        }} catch (error) {{
                            statusElem.textContent = error.message || "Ошибка обновления ссылки";
                            return null;
                        }} finally {{
                            linkElem.classList.remove("luna-btn-disabled");
                        }}
                    }}

                    async function refreshCdnDownloadLink_{obj.id}() {{
                        await fetchFreshCdnDownloadLink_{obj.id}();
                    }}

                    async function downloadWithFreshLink_{obj.id}(event) {{
                        event.preventDefault();
                        window.open(event.currentTarget.href, "_blank", "noopener,noreferrer");
                    }}
                </script>
            """

        download_link = format_html(
            """
            <div class="luna-btn-row">
                <a id="{link_id}" href="{download_href}" target="_blank" rel="noopener noreferrer"
                   onclick="downloadWithFreshLink_{obj_id}(event)"
                   class="action_button luna-btn-approve">
                    Скачать файл напрямую
                </a>
                {refresh_button}
                <span id="{status_id}" class="luna-muted"></span>
            </div>
            {refresh_script}
            """,
            link_id=download_link_id,
            download_href=download_action_url or direct_cdn_url,
            obj_id=obj.id,
            refresh_button=mark_safe(refresh_button),
            status_id=download_status_id,
            refresh_script=mark_safe(refresh_script),
        )
    elif obj.cdn_file_id:
        download_link = '<span class="status-text rejected">Не удалось сформировать прямую ссылку на CDN.</span>'
    else:
        download_link = '<span class="luna-muted">Файл в CDN не найден.</span>'

    input_id = f"vt_input_{obj.id}"
    result_id = f"vt_result_{obj.id}"

    html = f"""
    <div class="section luna-sec-box">
        <div class="luna-sec-row">
            <strong>Хэш на CDN (LunaSpire):</strong><br>
            <code class="luna-code-block">{obj.cdn_hash}</code>
        </div>

        <div class="luna-sec-row">
            <div class="luna-btn-row">{vt_link}</div>
            {vt_link_text}
            <div style="margin-top: 8px;">{download_link}</div>
        </div>

        <div class="info_splash_noicon" style="margin-bottom: 0;">
            <label for="{input_id}" style="display: block; font-weight: bold; margin-bottom: 5px;">
                Вставьте хэш с VirusTotal для сверки:
            </label>
            <div class="luna-btn-row">
                <input
                    type="text"
                    id="{input_id}"
                    class="input-text"
                    style="flex: 1; min-width: 240px;"
                    placeholder="Вставьте хэш сюда..."
                >
                <button type="button" onclick="compareHashes_{obj.id}()" class="action_button">
                    Сверить
                </button>
            </div>
            <div id="{result_id}" style="margin-top: 8px;"></div>
        </div>

        <script>
            function compareHashes_{obj.id}() {{
                const cdnHash = "{obj.cdn_hash}".toLowerCase().trim();
                const inputElem = document.getElementById("{input_id}");
                const resultElem = document.getElementById("{result_id}");
                const vtHash = inputElem.value.toLowerCase().trim();

                if (!vtHash) {{
                    resultElem.innerHTML = "<div class='info_splash_noicon' style='margin:0;'>Пожалуйста, вставьте хэш в поле.</div>";
                    return;
                }}

                if (vtHash === cdnHash) {{
                    resultElem.innerHTML = "<div class='good_splash' style='margin:0;'><div class='good_icon_small'></div><div class='splash_text'><b>Хэши совпадают! Файл подлинный.</b></div></div>";
                }} else {{
                    resultElem.innerHTML = "<div class='error_splash' style='margin:0;'><div class='error_icon_small'></div><div class='splash_text'><b>Хэши не совпадают! Это другой файл.</b></div></div>";
                }}
            }}
        </script>
    </div>
    """
    return html


class DistributionRequestSecurityMixin:
    """Shared admin helpers for distribution request security checks."""

    @admin.display(description=_("FORM_PLATFORMS"))
    def platforms_display(self, obj):
        return ", ".join(str(platform) for platform in obj.display_platforms)

    def get_urls(self):
        urls = super().get_urls()
        info = self.model._meta.app_label, self.model._meta.model_name
        custom_urls = [
            path(
                "<path:object_id>/refresh-cdn-download/",
                self.admin_site.admin_view(self.refresh_cdn_download_link),
                name="%s_%s_refresh_cdn_download" % info,
            ),
            path(
                "<path:object_id>/direct-cdn-download/",
                self.admin_site.admin_view(self.direct_cdn_download),
                name="%s_%s_direct_cdn_download" % info,
            ),
        ]
        return custom_urls + urls

    def refresh_cdn_download_link(self, request, object_id):
        if request.method != "GET":
            return JsonResponse({"error": "Method not allowed"}, status=405)

        obj = self.get_object(request, unquote(object_id))
        if obj is None:
            return JsonResponse({"error": "Заявка не найдена"}, status=404)

        download_url = _build_direct_cdn_download_url(obj)
        if not download_url:
            return JsonResponse(
                {"error": "Не удалось сформировать прямую ссылку на CDN"},
                status=500,
            )

        response = JsonResponse({"url": download_url})
        response["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response["Pragma"] = "no-cache"
        response["Expires"] = "0"
        return response

    def direct_cdn_download(self, request, object_id):
        obj = self.get_object(request, unquote(object_id))
        if obj is None:
            return JsonResponse({"error": "Заявка не найдена"}, status=404)

        download_url = _build_direct_cdn_download_url(obj)
        if not download_url:
            return JsonResponse(
                {"error": "Не удалось сформировать прямую ссылку на CDN"},
                status=500,
            )
        return redirect(download_url)

    def _get_security_check_refresh_url(self, obj) -> str:
        info = self.model._meta.app_label, self.model._meta.model_name
        return reverse(
            "admin:%s_%s_refresh_cdn_download" % info,
            args=[obj.pk],
        )

    @admin.display(description="Проверка хэша")
    def security_check(self, obj):
        refresh_url = self._get_security_check_refresh_url(obj)
        return mark_safe(_render_distribution_security_check(obj, refresh_url))

    @admin.display(description="Инструкция для LunaBox")
    def lunabox_manifest_display(self, obj):
        if not obj.lunabox_manifest_is_filled:
            return "-"
        labels = dict(LUNABOX_TYPE_CHOICES)
        label = labels.get(obj.lunabox_type, obj.lunabox_type)
        path = obj.lunabox_path
        if path:
            return f"{label} — путь: {path}"
        return label

    @admin.display(description=_("FORM_DIST_DEPENDENCIES"))
    def dependencies_display(self, obj):
        deps = list(obj.dependencies.select_related("app").order_by("id"))
        if not deps:
            return "-"
        return format_html_join(
            mark_safe("<br>"),
            '<a href="{}" target="_blank">{} {} (#{})</a>',
            (
                (
                    reverse("admin:marketplace_distribution_change", args=[dep.pk]),
                    dep.app.title,
                    dep.version,
                    dep.pk,
                )
                for dep in deps
            ),
        )


class ModerationRequestActionsMixin:
    """Shared detail and changelist bulk moderation actions for request admins."""

    def _get_moderation_requests(self, request, queryset=None, object_id=None, select_related=()):
        is_bulk = queryset is not None
        requests_qs = queryset if is_bulk else self.get_queryset(request).filter(pk=object_id)
        if select_related:
            requests_qs = requests_qs.select_related(*select_related)
        return is_bulk, list(requests_qs)

    def _handle_approve_requests(
        self,
        request,
        *,
        queryset=None,
        object_id=None,
        approver,
        changelist_url_name: str,
        select_related: tuple[str, ...] = (),
        success_msg: str,
        fail_msg: str,
        already_msg: str = "Уже одобрено",
    ):
        is_bulk, items = self._get_moderation_requests(
            request, queryset=queryset, object_id=object_id, select_related=select_related,
        )
        if not items:
            self.message_user(request, "Заявка не найдена", messages.WARNING)
            return None if is_bulk else redirect(reverse(changelist_url_name))

        approved = 0
        already_approved = 0
        failed = 0
        for req in items:
            if req.status == "approved":
                already_approved += 1
                continue
            if approver(req, actor=request.user) is None:
                failed += 1
            else:
                approved += 1

        if not is_bulk:
            if already_approved:
                self.message_user(request, already_msg, messages.WARNING)
            elif failed:
                self.message_user(request, fail_msg, messages.ERROR)
            else:
                self.message_user(request, success_msg, messages.SUCCESS)
            return redirect(reverse(changelist_url_name))

        if approved:
            self.message_user(request, f"Одобрено заявок: {approved}.", messages.SUCCESS)
        if already_approved:
            self.message_user(request, f"Уже были одобрены: {already_approved}.", messages.WARNING)
        if failed:
            self.message_user(request, f"Не удалось одобрить заявок: {failed}.", messages.ERROR)
        return None

    def _handle_reject_requests(
        self,
        request,
        *,
        queryset=None,
        object_id=None,
        kind: str,
        changelist_url_name: str,
        notif_title_key: str,
        notif_content_key: str,
        select_related: tuple[str, ...] = (),
        single_msg: str,
        bulk_msg_prefix: str = "Отклонено заявок",
        hard_delete: bool = False,
    ):
        is_bulk, items = self._get_moderation_requests(
            request, queryset=queryset, object_id=object_id, select_related=select_related,
        )
        if not items:
            self.message_user(request, "Заявка не найдена", messages.WARNING)
            return None if is_bulk else redirect(reverse(changelist_url_name))

        reason = (request.POST.get("reject_reason") or "").strip() or "Нарушение правил площадки"
        for req in items:
            req.status = "rejected"
            req.save()

            is_dist = kind in ("dist_create", "dist_edit")
            if is_dist:
                app_title = str(req.app.title) if getattr(req, "app", None) else ""
                app_id = getattr(req, "app_id", None)
                version = str(getattr(req, "version", "") or "")
                notif_context = {"app_name": app_title, "version": version, "reason": reason}
            else:
                target_app = getattr(req, "target_application", None)
                app_title = str(req.title or (target_app.title if target_app else ""))
                app_id = getattr(req, "target_application_id", None)
                version = ""
                notif_context = {"app_name": req.title or app_title, "reason": reason}

            if req.user_id:
                send_notification.enqueue(
                    user_id=req.user_id,
                    title_key=notif_title_key,
                    content_key=notif_content_key,
                    context=notif_context,
                    meta={"icon": "help.png"},
                )
            record_admin_log(
                request.user,
                req,
                f"status rejected: {reason}",
                action_flag=CHANGE,
            )
            TelegramLogger.request_rejected(
                kind=kind,
                author=req.user,
                actor=request.user,
                app_title=app_title,
                app_id=app_id,
                version=version,
                reason=reason,
            )
            if hard_delete:
                req.delete(force_policy=HARD_DELETE)
            else:
                req.delete()

        if not is_bulk:
            self.message_user(request, single_msg, messages.INFO)
            return redirect(reverse(changelist_url_name))

        self.message_user(request, f"{bulk_msg_prefix}: {len(items)}.", messages.INFO)
        return None


class DistributionInlineForm(forms.ModelForm):
    dist_file = forms.FileField(
        label="Файл дистрибуции (CDN)",
        required=False,
    )
    cdn_confirm_token = forms.CharField(
        widget=forms.HiddenInput(), required=False)
    lunabox_type = forms.ChoiceField(
        choices=LUNABOX_TYPE_CHOICES,
        required=True,
        initial="file",
        label=_("PAGE_DIST_FORM_LUNABOX_TYPE_TITLE"))
    lunabox_path = forms.CharField(
        max_length=255,
        required=False,
        label=_("PAGE_DIST_FORM_LUNABOX_PATH_TITLE"),
        widget=forms.TextInput(
            attrs={"placeholder": "folder1/inst.exe"}))

    class Meta:
        model = Distribution
        fields = "__all__"
        widgets = get_translated_widgets_dict({
            "changelog": LunaMarkdownTextareaWidget(attrs={"rows": 3}),
        })
        widgets["cdn_file_id"] = forms.HiddenInput()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["platforms"].required = True
        if self.instance and self.instance.pk:
            self.fields["lunabox_type"].initial = self.instance.lunabox_type
            self.fields["lunabox_path"].initial = self.instance.lunabox_path

    def clean(self):
        from apps.core.mixins import CDNTokenValidationMixin
        mixin = CDNTokenValidationMixin()
        cleaned_data = super().clean()
        platforms = cleaned_data.get("platforms")
        if platforms:
            self.instance.platform = platforms[0]
            if self.instance.app_id and platforms.exclude(pk__in=self.instance.app.platforms.values("pk")).exists():
                self.add_error("platforms", _("ERROR_DIST_PLATFORM_UNSUPPORTED"))
        target_dist = self.instance if self.instance and self.instance.pk else None
        clean_wp_distribution_fields(self, cleaned_data, target_dist=target_dist, validate_deps=False)
        cdn_token = cleaned_data.get("cdn_confirm_token")
        if cdn_token:
            decoded = mixin.validate_cdn_token(cdn_token)
            cleaned_data["cdn_file_id"] = decoded.get("file_id")
            self.instance.cdn_file_id = decoded.get("file_id")

        lunabox_type = cleaned_data.get("lunabox_type")
        lunabox_path = cleaned_data.get("lunabox_path") or ""
        if lunabox_type in LUNABOX_PATH_REQUIRED_TYPES:
            if not lunabox_path.strip():
                self.add_error("lunabox_path", _("PAGE_DIST_FORM_LUNABOX_PATH_REQUIRED"))
        else:
            lunabox_path = ""
        cleaned_data["lunabox_manifest"] = build_lunabox_manifest(
            lunabox_type or "file", lunabox_path)
        language, is_default = normalize_distribution_language_fields(
            cleaned_data.get("language"), cleaned_data.get("is_default", False)
        )
        cleaned_data["language"] = language
        cleaned_data["is_default"] = is_default
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.lunabox_manifest = self.cleaned_data.get("lunabox_manifest")
        if "cdn_file_id" in self.cleaned_data and self.cleaned_data["cdn_file_id"]:
            instance.cdn_file_id = self.cleaned_data["cdn_file_id"]
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class DistributionInline(TranslationStackedInline):
    model = Distribution
    form = DistributionInlineForm
    fields = (
        "version",
        "platforms",
        "language",
        "is_default",
        "package_family_name",
        "dist_file",
        "cdn_confirm_token",
        "cdn_file_id",
        "url",
        "changelog",
        "lunabox_type",
        "lunabox_path",
        "published_display")
    readonly_fields = ("published_display",)
    extra = 0

    @admin.display(description="Опубликовано")
    def published_display(self, obj):
        return obj.published if obj and obj.pk else "—"


@admin.register(Distribution)
class DistributionAdmin(SafeDeleteAdmin, TabbedTranslationAdmin):
    form = DistributionAdminForm
    list_display = ("app", "version", "language", "is_default", "published_display", "download_preview")
    list_filter = SafeDeleteAdmin.list_filter + ["language", "is_default", "app"]
    search_fields = ("app__title", "version", "package_family_name")
    autocomplete_fields = ("dependencies",)
    readonly_fields = ("published_display", "download_preview")
    ordering = ["-published"]

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "app",
                    "platforms",
                    "version",
                    "language",
                    "is_default",
                    "package_family_name",
                    "dependencies",
                    "dist_file",
                    "cdn_confirm_token",
                    "cdn_file_id",
                    "url",
                    "changelog",
                    "lunabox_type",
                    "lunabox_path",
                    "published_display",
                )
            },
        ),
    )

    @admin.display(description="Опубликовано", ordering="published")
    def published_display(self, obj):
        return obj.published if obj and obj.pk else "—"

    class Media:
        # markdown toolbar for changelog + cdn uploader
        js = (
            "js/markdown_client.js",
            "js/markdown_editor.js",
            "js/marketplace_cdn.js",
        )

    def render_change_form(
            self,
            request,
            context,
            add=False,
            change=False,
            form_url='',
            obj=None):
        import json
        context.update({"cdn_config": json.dumps({"uploadUrl": f"{getattr(request,
                                                                          'geo_domains',
                                                                          {}).get('SPIRE_URL',
                                                                                  settings.LUNASPIRE_URL)}/cdn/upload",
                                                  "tokenUrl": reverse("web-public-upload-token"),
                                                  "privTokenUrl": reverse("web-private-upload-token"),
                                                  "appId": obj.app_id if obj else None,
                                                  }),
                        "luna_i18n": json.dumps({"uploading": "Загрузка в LunaSpire...",
                                                 "error": "Ошибка: ",
                                                 "retry": "Повторить",
                                                 "tokenError": "Ошибка токена",
                                                 "fileError": "Ошибка файла: ",
                                                 }),
                        })
        return super().render_change_form(request, context, add=add,
                                          change=change, form_url=form_url, obj=obj)

    def save_model(self, request, obj, form, change):
        file_id = form.cleaned_data.get("cdn_file_id")
        if file_id:
            obj.cdn_file_id = file_id
        super().save_model(request, obj, form, change)

    @admin.display(description="Ссылка")
    def download_preview(self, obj):
        if obj.cdn_file_id:
            return format_html(
                '<a href="/get_dist_file/{}" target="_blank">файл</a>',
                obj.cdn_file_id)
        if obj.url:
            return format_html(
                '<a href="{url}" target="_blank">{url}</a>',
                url=obj.url)
        return "-"


@admin.register(DistributionCreateRequests)
class DistributionCreateAdmin(
        ModerationRequestActionsMixin,
        RequestPreviewMixin,
        DistributionRequestSecurityMixin,
        SafeDeleteAdmin,
        TabbedTranslationAdmin):
    change_list_template = "admin/decline_forms/change_list_custom.html"
    change_form_template = "admin/decline_forms/change_form_custom.html"

    list_display = ("id", "app", "version", "user", "status", "created_at")
    search_fields = ["app__title", "version", "user__username"]
    list_filter = SafeDeleteAdmin.list_filter + ["status", "created_at"]
    actions = SafeDeleteAdmin.actions + ["approve_request", "reject_request"]
    actions_detail = ["approve_request", "reject_request"]

    readonly_fields = (
        "app",
        "user",
        "status",
        "version", "platforms_display",
        "language", "is_default",
        "package_family_name",
        "dependencies_display",
        "cdn_file_id",
        "url",
        "changelog",
        "lunabox_manifest_display",
        "security_check")

    fieldsets = (
        ("Информация о дистрибуции", {
            "fields": (
                "app", "platforms_display", "version", "language", "is_default", "package_family_name",
                "dependencies_display", "changelog", "url", "cdn_file_id", "lunabox_manifest_display",
            )
        }),
        ("Безопасность", {
            "fields": ("security_check",),
            "description": "Сверка хэша от CDN (LunaSpire) с результатами VirusTotal. Если ссылка и хэш не указаны, проверка не выполняется."
        }),
        ("Статус и автор", {
            "fields": ("user", "status")
        }),
    )

    @action(description="Одобрить заявку", variant="approve")
    def approve_request(self, request, queryset=None, object_id=None):
        return self._handle_approve_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            approver=approve_dist_create_request,
            changelist_url_name="admin:marketplace_distributioncreaterequests_changelist",
            select_related=("app", "user"),
            success_msg="Дистрибуция успешно создана и опубликована!",
            fail_msg="Не удалось одобрить заявку",
        )

    @action(description="Отклонить заявку", variant="danger")
    def reject_request(self, request, queryset=None, object_id=None):
        return self._handle_reject_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            kind="dist_create",
            changelist_url_name="admin:marketplace_distributioncreaterequests_changelist",
            notif_title_key="NOTIF_DISTREQ_DECLINED_TITLE",
            notif_content_key="NOTIF_DISTREQ_DECLINED_DESCRIPTION",
            select_related=("app", "user"),
            single_msg="Заявка на дистрибуцию отклонена",
            hard_delete=True,
        )


@admin.register(DistributionEditRequests)
class DistributionEditRequestAdmin(
        ModerationRequestActionsMixin,
        RequestPreviewMixin,
        RequestComparisonMixin,
        DistributionRequestSecurityMixin,
        SafeDeleteAdmin,
        TabbedTranslationAdmin):
    change_list_template = "admin/decline_forms/change_list_custom.html"
    change_form_template = "admin/decline_forms/change_form_custom.html"

    list_display = (
        "id",
        "target_distribution",
        "user",
        "status",
        "created_at")
    search_fields = (
        "target_distribution__app__title",
        "version",
        "user__username")
    list_filter = SafeDeleteAdmin.list_filter + ["status", "created_at"]
    actions = SafeDeleteAdmin.actions + ["approve_request", "reject_request"]
    actions_detail = ["approve_request", "reject_request"]

    readonly_fields = (
        "app",
        "target_distribution",
        "user",
        "status",
        "version",
        "platforms_display",
        "language",
        "is_default",
        "package_family_name",
        "dependencies_display",
        "cdn_file_id",
        "url",
        "changelog",
        "lunabox_manifest_display",
        "security_check")

    fieldsets = (
        ("Информация об изменениях", {
            "fields": (
                "target_distribution", "platforms_display", "version", "language", "is_default",
                "package_family_name", "dependencies_display", "changelog", "url", "cdn_file_id",
                "lunabox_manifest_display",
            )
        }),
        ("Безопасность", {
            "fields": ("security_check",),
            "description": "Сверка хэша от CDN (LunaSpire) с результатами VirusTotal. Если ссылка и хэш не указаны, проверка не выполняется."
        }),
        ("Статус и автор", {
            "fields": ("user", "status")
        }),
    )

    @action(description="Одобрить изменения", variant="approve")
    def approve_request(self, request, queryset=None, object_id=None):
        return self._handle_approve_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            approver=approve_dist_edit_request,
            changelist_url_name="admin:marketplace_distributioneditrequests_changelist",
            select_related=("app", "target_distribution", "user"),
            success_msg="Изменения успешно применены к дистрибуции!",
            fail_msg="Не удалось применить изменения: целевая дистрибуция не найдена",
        )

    @action(description="Отклонить изменения", variant="danger")
    def reject_request(self, request, queryset=None, object_id=None):
        return self._handle_reject_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            kind="dist_edit",
            changelist_url_name="admin:marketplace_distributioneditrequests_changelist",
            notif_title_key="NOTIF_DISTEDITREQ_DECLINED_TITLE",
            notif_content_key="NOTIF_DISTEDITREQ_DECLINED_DESCRIPTION",
            select_related=("app", "user"),
            single_msg="Правки отклонены",
            hard_delete=True,
        )


@admin.register(Category)
class CategoryAdmin(SafeDeleteAdmin, TabbedTranslationAdmin):
    list_display = ("name", "icon", "is_admin_only", "banner_filename")
    search_fields = ("name",)


@admin.register(HomeCategoryBlock)
class HomeCategoryBlockAdmin(LunaModelAdmin):
    list_display = ("category", "sort_order", "is_enabled", "apps_limit")
    list_editable = ("sort_order", "is_enabled", "apps_limit")
    list_filter = ("is_enabled",)
    autocomplete_fields = ("category",)
    ordering = ("sort_order", "id")


class BadgeAdminForm(forms.ModelForm):
    class Meta:
        model = Badge
        fields = "__all__"
        widgets = get_translated_widgets_dict({
            'bg_color': forms.TextInput(attrs={'type': 'color'}),
            'text_color': forms.TextInput(attrs={'type': 'color'}),
            'border_color': forms.TextInput(attrs={'type': 'color'}),
            'icon_class': forms.TextInput(attrs={'class': 'input-text'}),
            'icon_text': forms.TextInput(attrs={'class': 'input-text'}),
        })


@admin.register(Badge)
class BadgeAdmin(LunaModelAdmin, TabbedTranslationAdmin):
    form = BadgeAdminForm
    list_display = (
        "name",
        "predefined_style",
        "bg_color",
        "text_color",
        "border_color")
    list_filter = ("predefined_style",)
    search_fields = ("name",)
    fieldsets = (
        (None, {
            "fields": ("name", "predefined_style")
        }),
        ("Кастомный стиль (если выбран Выше)", {
            "fields": ("icon_class", "icon_text", "bg_color", "text_color", "border_color"),
            "description": "Эти поля будут учитываться только если Готовый стиль установлен в 'Кастомный'."
        }),
    )


@admin.register(Application)
class ApplicationAdmin(SafeDeleteAdmin, TabbedTranslationAdmin):

    form = ApplicationAdminForm
    inlines = (DistributionInline,)
    readonly_fields = ("display_screenshots",)

    class Meta:
        model = Application

    # exclude = ["user"]

    fieldsets = (
        (
            "Основная информация",
            {
                "fields": (
                    "title",
                    "user",
                    "categories",
                    "platforms",
                    "badges",
                    "description",
                    "original_author",
                    "slogan",
                    "requirements",
                    "icon_file",
                    "cdn_icon_path",
                    "icon_path",
                    "developer_site",
                    "price",
                    "is_demo",
                    "is_under_dmca",
                    "is_private",
                    "allow_community_distributions",
                    "has_addons",
                    "parent_app",
                )
            },
        ),
        (
            "Управление скриншотами",
            {
                "fields": (
                    "screenshots_files",
                    "cdn_screenshots_data",
                    "screenshots",
                    "display_screenshots",
                ),
            },
        ),
        (
            "Оформление (эксклюзив)",
            {
                "fields": ("custom_theme",),
            },
        ),
    )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "custom_theme":
            from apps.core.models import CustomTheme

            kwargs["queryset"] = CustomTheme.objects.filter(
                scope__in=(CustomTheme.SCOPE_APP_ONLY, CustomTheme.SCOPE_BOTH),
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    class Media:
        # markdown toolbar from shared textarea widget + cdn uploader
        js = (
            "js/markdown_client.js",
            "js/markdown_editor.js",
            "js/marketplace_cdn.js",
        )

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)

        class RequestForm(form_class):
            def __init__(self, *args, **form_kwargs):
                super().__init__(*args, **form_kwargs)
                self.user = request.user

        return RequestForm

    def render_change_form(
            self,
            request,
            context,
            add=False,
            change=False,
            form_url='',
            obj=None):
        import json
        context.update({"cdn_config": json.dumps({"uploadUrl": f"{getattr(request,
                                                                          'geo_domains',
                                                                          {}).get('SPIRE_URL',
                                                                                  settings.LUNASPIRE_URL)}/cdn/upload",
                                                  "tokenUrl": reverse("web-public-upload-token"),
                                                  "privTokenUrl": reverse("web-private-upload-token"),
                                                  "appId": obj.id if obj else None,
                                                  }),
                        "luna_i18n": json.dumps({"uploading": "Загрузка в LunaSpire...",
                                                 "error": "Ошибка: ",
                                                 "retry": "Повторить",
                                                 "tokenError": "Ошибка токена",
                                                 "fileError": "Ошибка файла: ",
                                                 }),
                        })
        return super().render_change_form(request, context, add=add,
                                          change=change, form_url=form_url, obj=obj)

    def save_model(self, request, obj, form, change):
        if not obj.user_id:
            obj.user = request.user
        super().save_model(request, obj, form, change)

    def display_screenshots(self, obj):
        if not obj.screenshots:
            return "Нет скриншотов"
        from apps.core.media import spire_thumb_url

        return format_html_join(
            "",
            '<a href="{}" target="_blank" rel="noopener"><img src="{}" height="90" '
            'style="margin-right: 10px; border-radius: 4px; border: 1px solid #ccc; object-fit: cover;" /></a>',
            ((url, spire_thumb_url(url, "screenshot")) for url in obj.screenshot_urls),
        )

    display_screenshots.short_description = "Предпросмотр"

    @admin.display(description="Категории")
    def display_categories(self, obj):
        return ", ".join([c.name for c in obj.categories.all()])

    @admin.display(description="Бейджи")
    def display_badges(self, obj):
        return ", ".join([b.name for b in obj.badges.all()])

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        protected = list(protected)
        for obj in objs:
            if getattr(obj, "community_protected", False):
                protected.append(f"{obj} (защищено режимом сообщества)")
        return deleted_objects, model_count, perms_needed, protected

    list_display = [
        "title",
        "user",
        "display_categories",
        "display_badges",
        "is_demo",
        "is_under_dmca",
        "price"]
    list_editable = ["is_demo", "is_under_dmca"]
    list_filter = SafeDeleteAdmin.list_filter + ["is_demo", "is_under_dmca"]
    search_fields = ["title", "user__username"]


@admin.register(AppCreateRequests)
class AppCreateRequestsAdmin(
        ModerationRequestActionsMixin,
        RequestPreviewMixin,
        SafeDeleteAdmin,
        TabbedTranslationAdmin):
    change_list_template = "admin/decline_forms/change_list_custom.html"
    change_form_template = "admin/decline_forms/change_form_custom.html"

    list_display = ("id", "title", "user", "status")
    search_fields = ["title", "id"]
    list_filter = SafeDeleteAdmin.list_filter + ["status", "created_at"]
    actions = SafeDeleteAdmin.actions + ["approve_request", "reject_request"]
    actions_detail = ["approve_request", "reject_request"]
    readonly_fields = (
        "user_info_link",
        "user",
        "status",
        "categories",
        "platforms",
        "badges",
        "title",
        "description",
        "slogan",
        "original_author",
        "icon_preview",
        "price",
        "is_demo",
        "is_private",
        "allow_community_distributions",
        "has_addons",
        "parent_app",
        "screenshots",
        "developer_site",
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

    def icon_preview(self, obj):
        if obj.icon_path:
            from apps.core.media import spire_thumb_url

            return format_html(
                '<a href="{}" target="_blank" rel="noopener"><img src="{}" width="50" height="50" '
                'style="object-fit: contain; border-radius: 4px; border: 1px solid #ccc;" /></a>',
                obj.icon_url,
                spire_thumb_url(obj.icon_url, "icon"),
            )
        return "Нет иконки"

    user_info_link.short_description = ""

    @action(description="Одобрить заявку", variant="approve", url_path="approve-request")
    def approve_request(self, request, queryset=None, object_id=None):
        return self._handle_approve_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            approver=approve_app_create_request,
            changelist_url_name="admin:marketplace_appcreaterequests_changelist",
            select_related=("user",),
            success_msg="Приложение(-ия) успешно создано!",
            fail_msg="Не удалось одобрить заявку",
            already_msg="Эта заявка уже одобрена",
        )

    @action(description="Отклонить заявку", variant="danger")
    def reject_request(self, request, queryset=None, object_id=None):
        return self._handle_reject_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            kind="app_create",
            changelist_url_name="admin:marketplace_appcreaterequests_changelist",
            notif_title_key="NOTIF_APPREQ_DECLINED_TITLE",
            notif_content_key="NOTIF_APPREQ_DECLINED_DESCRIPTION",
            select_related=("user",),
            single_msg="Заявка отклонена",
            hard_delete=False,
        )

    fieldsets = (("Основная информация по заявке",
                  {"fields": ("user",
                              "categories",
                              "platforms",
                              "badges",
                              "title",
                              "slogan",
                              "description",
                              "price",
                              "is_demo",
                              "is_private",
                              "allow_community_distributions",
                              "has_addons",
                              "parent_app",
                              "icon_path",
                              "screenshots",
                              "developer_site",
                              ),
                   "description": "Информация, предоставленная пользователем в заявке на создание приложения",
                   },
                  ),
                 ("Информация по объекту User (пользователю)",
                  {"fields": ("user_info_link",
                              ),
                   "description": "Информация о пользователе, подавшем заявку",
                   },
                  ),
                 )


@admin.register(AppEditRequests)
class AppEditRequestsAdmin(
        ModerationRequestActionsMixin,
        RequestPreviewMixin,
        RequestComparisonMixin,
        SafeDeleteAdmin,
        TabbedTranslationAdmin):
    change_list_template = "admin/decline_forms/change_list_custom.html"
    change_form_template = "admin/decline_forms/change_form_custom.html"

    list_display = ("id", "title", "user", "status")
    search_fields = ["title", "id"]
    list_filter = SafeDeleteAdmin.list_filter + ["status", "created_at"]
    actions = SafeDeleteAdmin.actions + ["approve_request", "reject_request"]
    actions_detail = ["approve_request", "reject_request"]
    readonly_fields = (
        "user_info_link",
        "user",
        "status",
        "categories",
        "platforms",
        "badges",
        "title",
        "original_author",
        "description",
        "requirements",
        "slogan",
        "icon_preview",
        "price",
        "is_demo",
        "is_private",
        "allow_community_distributions",
        "has_addons",
        "display_screenshots",
        "developer_site",
    )

    def display_screenshots(self, obj):
        if not obj.screenshots:
            return "Нет скриншотов"
        from apps.core.media import spire_thumb_url

        return format_html_join(
            "",
            '<a href="{}" target="_blank" rel="noopener"><img src="{}" height="90" '
            'style="margin-right: 10px; border-radius: 4px; border: 1px solid #ccc; object-fit: cover;" /></a>',
            ((url, spire_thumb_url(url, "screenshot")) for url in obj.screenshot_urls),
        )

    display_screenshots.short_description = "Скриншоты"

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

    def icon_preview(self, obj):
        from apps.core.media import spire_thumb_url

        icon_url = obj.icon_url
        if not obj.icon_path and obj.target_application:
            icon_url = obj.target_application.icon_url

        return format_html(
            '<a href="{}" target="_blank" rel="noopener"><img src="{}" width="50" height="50" '
            'style="object-fit: contain; border-radius: 4px;" /></a>',
            icon_url,
            spire_thumb_url(icon_url, "icon"),
        )

    user_info_link.short_description = ""

    @action(description="Одобрить заявку", variant="approve")
    def approve_request(self, request, queryset=None, object_id=None):
        return self._handle_approve_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            approver=approve_app_edit_request,
            changelist_url_name="admin:marketplace_appeditrequests_changelist",
            select_related=("target_application", "user"),
            success_msg="Приложение успешно обновлено!",
            fail_msg="Заявка устарела, доступ сообщества отключён или приложение недоступно",
            already_msg="Заявка уже была одобрена",
        )

    @action(description="Отклонить заявку", variant="danger")
    def reject_request(self, request, queryset=None, object_id=None):
        return self._handle_reject_requests(
            request,
            queryset=queryset,
            object_id=object_id,
            kind="app_edit",
            changelist_url_name="admin:marketplace_appeditrequests_changelist",
            notif_title_key="NOTIF_APPEDITREQ_DECLINED_TITLE",
            notif_content_key="NOTIF_APPEDITREQ_DECLINED_DESCRIPTION",
            select_related=("target_application", "user"),
            single_msg="Заявка отклонена",
            hard_delete=False,
        )

    fieldsets = (("Основная информация по заявке",
                  {"fields": ("user",
                              "categories",
                              "platforms",
                              "title",
                              "slogan",
                              "description",
                              "original_author",
                              "price",
                              "is_demo",
                              "is_private",
                              "allow_community_distributions",
                              "has_addons",
                              "icon_path",
                              "screenshots",
                              "developer_site",
                              ),
                   "description": "Информация, предоставленная пользователем в заявке на изменение информации в приложении",
                   },
                  ),
                 ("Информация по объекту User (пользователю)",
                  {"fields": ("user_info_link",
                              ),
                   "description": "Информация о пользователе, подавшем заявку",
                   },
                  ),
                 )


@admin.register(AppReportRequests)
class AppReportRequestsAdmin(SafeDeleteAdmin):
    list_display = (
        "id",
        "app_link",
        "user_link",
        "get_reason_display",
        "created_at")
    list_filter = SafeDeleteAdmin.list_filter + ["created_at", "reason"]
    actions_detail = ["resolve_report_detail", "dismiss_report_detail"]
    readonly_fields = (
        "user_info_link",
        "app_details_link",
        "user",
        "app",
        "reason",
        "description",
        "created_at",
    )

    @action(description="Пометить как решенное и удалить", variant="approve")
    def resolve_report_detail(self, request, object_id):
        self._delete_report(request, object_id, "Жалоба обработана и удалена", resolved=True)
        return redirect(
            reverse("admin:marketplace_appreportrequests_changelist"))

    @action(description="Ложная жалоба (удалить)", variant="danger")
    def dismiss_report_detail(self, request, object_id):
        self._delete_report(request, object_id, "Запись удалена", resolved=False)
        return redirect(
            reverse("admin:marketplace_appreportrequests_changelist"))

    def _delete_report(self, request, object_id, message, resolved=True):
        obj = AppReportRequests.objects.select_related("app", "user").filter(id=object_id).first()
        if obj:
            record_admin_log(
                request.user,
                obj,
                "report resolved" if resolved else "report dismissed",
                action_flag=DELETION,
            )
            TelegramLogger.report_handled(
                report_kind="app_report",
                resolved=resolved,
                actor=request.user,
                reporter=obj.user,
                app=obj.app,
                description=obj.description,
            )
            obj.delete(force_policy=HARD_DELETE)
            self.message_user(request, message, messages.SUCCESS)

    def _set_status(self, object_id, status_value):
        AppReportRequests.objects.filter(
            id=object_id).update(
            status=status_value)

    def app_link(self, obj):
        if not obj.app:
            return "---"
        url = reverse(
            "admin:marketplace_application_change",
            args=[
                obj.app.id])
        return format_html(
            '<a href="{}" class="luna-object-link">{}</a>',
            url,
            obj.app.title,
        )

    app_link.short_description = "Приложение"

    def user_link(self, obj):
        if not obj.user:
            return "---"
        url = reverse("admin:user_user_change", args=[obj.user.id])
        return format_html('<a href="{}">{}</a>', url, obj.user.username)

    user_link.short_description = "Автор"

    def user_info_link(self, obj):
        if not obj.user:
            return "Нет данных пользователя"
        url_site = f"/profile.php?id={obj.user.id}"
        return format_html(
            """
            <div style="line-height: 1.5;">
                <a href="{}" target="_blank" style="font-weight: bold; color: #3b82f6;">🔗 Профиль на сайте</a><br>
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

    def app_details_link(self, obj):
        if not obj.app:
            return "Приложение не найдено"
        icon_url = obj.app.icon_url
        admin_url = reverse(
            "admin:marketplace_application_change",
            args=[
                obj.app.id])

        return format_html(
            """
            <div style="line-height: 1.5;">
                <img src="{}" width="40" height="40" style="border-radius:4px; margin-bottom:10px; object-fit: cover;"/><br>
                <a href="{}" style="font-weight: bold; color: #3b82f6;">Редактировать приложение</a><br>
                <span style="color: #666;">Название:</span> {}<br>
                <span style="color: #666;">Слоган:</span> {}<br>
                <span style="color: #666;">Описание:</span> {}<br>
                <span style="color: #666;">Сайт разработчика:</span> {}<br>
                <span style="color: #666;">Опубликовано:</span> {}<br>
                <span style="color: #666;">ID:</span> {}
            </div>
            """,
            icon_url,
            admin_url,
            obj.app.title,
            obj.app.slogan,
            obj.app.description,
            obj.app.developer_site,
            obj.app.published,
            obj.app.id,
        )

    app_details_link.short_description = ""

    fieldsets = (("Статус и вердикт",
                  {"fields": ("status",
                              ),
                   "description": "Текущее состояние обработки жалобы модератором.",
                   },
                  ),
                 ("Суть жалобы",
                  {"fields": ("reason",
                              "description",
                              "created_at"),
                   "description": "Информация, предоставленная пользователем при подаче репорта.",
                   },
                  ),
                 ("Объект жалобы (Приложение)",
                  {"fields": ("app_details_link",
                              ),
                   "description": "Сведения о приложении, на которое поступила жалоба.",
                   },
                  ),
                 ("Информация об авторе жалобы",
                  {"fields": ("user_info_link",
                              ),
                   "description": "Данные пользователя, отправившего этот репорт.",
                   },
                  ),
                 )


@admin.register(ProblemReportRequests)
class ProblemReportRequestsAdmin(SafeDeleteAdmin):
    list_display = ("id", "user_link", "created_at", "description")
    list_filter = SafeDeleteAdmin.list_filter + ["created_at"]
    actions_detail = ["resolve_report_detail", "dismiss_report_detail"]
    readonly_fields = (
        "user_info_link",
        "user",
        "description",
        "created_at",
    )

    @action(description="Пометить как решенное и удалить", variant="approve")
    def resolve_report_detail(self, request, object_id):
        self._delete_report(request, object_id, "Жалоба обработана и удалена", resolved=True)
        return redirect(
            reverse("admin:marketplace_problemreportrequests_changelist"))

    @action(description="Ложная жалоба (удалить)", variant="danger")
    def dismiss_report_detail(self, request, object_id):
        self._delete_report(request, object_id, "Запись удалена", resolved=False)
        return redirect(
            reverse("admin:marketplace_problemreportrequests_changelist"))

    def _delete_report(self, request, object_id, message, resolved=True):
        obj = ProblemReportRequests.objects.select_related("user").filter(id=object_id).first()
        if obj:
            record_admin_log(
                request.user,
                obj,
                "problem report resolved" if resolved else "problem report dismissed",
                action_flag=DELETION,
            )
            TelegramLogger.report_handled(
                report_kind="problem_report",
                resolved=resolved,
                actor=request.user,
                reporter=obj.user,
                description=obj.description,
            )
            obj.delete(force_policy=HARD_DELETE)
            self.message_user(request, message, messages.SUCCESS)

    def _set_status(self, object_id, status_value):
        ProblemReportRequests.objects.filter(
            id=object_id).update(
            status=status_value)

    def user_link(self, obj):
        if not obj.user:
            return "---"
        url = reverse("admin:user_user_change", args=[obj.user.id])
        return format_html('<a href="{}">{}</a>', url, obj.user.username)

    user_link.short_description = "Автор"

    def user_info_link(self, obj):
        if not obj.user:
            return "Нет данных пользователя"
        url_site = f"/profile.php?id={obj.user.id}"
        return format_html(
            """
            <div style="line-height: 1.5;">
                <a href="{}" target="_blank" style="font-weight: bold; color: #3b82f6;">🔗 Профиль на сайте</a><br>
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

    fieldsets = (("Статус и вердикт",
                  {"fields": ("status",
                              ),
                   "description": "Текущее состояние обработки жалобы модератором.",
                   },
                  ),
                 ("Суть жалобы",
                  {"fields": ("description",
                              "created_at"),
                   "description": "Информация, предоставленная пользователем при подаче репорта.",
                   },
                  ),
                 ("Информация об авторе жалобы",
                  {"fields": ("user_info_link",
                              ),
                   "description": "Данные пользователя, отправившего этот репорт.",
                   },
                  ),
                 )


class CollectionItemInline(admin.TabularInline):
    model = CollectionItem
    extra = 0
    raw_id_fields = ("application",)
    readonly_fields = ("added_at",)


@admin.register(Collection)
class CollectionAdmin(SafeDeleteAdmin, TabbedTranslationAdmin):
    list_display = (
        "id",
        "title",
        "owner",
        "is_system",
        "is_public",
        "updated_at",
    )
    list_filter = SafeDeleteAdmin.list_filter + ["is_system", "is_public"]
    search_fields = ("title", "owner__username")
    raw_id_fields = ("owner",)
    readonly_fields = ("created_at", "updated_at")
    inlines = (CollectionItemInline,)


@admin.register(CollectionFavorite)
class CollectionFavoriteAdmin(LunaModelAdmin):
    list_display = ("id", "user", "collection", "created_at")
    search_fields = ("user__username", "collection__title")
    raw_id_fields = ("user", "collection")
    readonly_fields = ("created_at",)


@admin.register(Review)
class ReviewAdmin(LunaModelAdmin):
    list_before_template = "admin/marketplace/review/list_tools.html"
    search_help_text = _("PAGE_ADMIN_PANEL_TEXT_AUTHOR_OR_APPLICATION")
    list_select_related = ("application", "user")
    list_display_links = ("text_preview",)
    list_display = (
        "app_link",
        "user_link",
        "rating_stars",
        "text_preview",
        "status_badge",
        "risk_summary",
        "created_date",
    )
    list_filter = (
        "status",
        "rating",
        "created_at",
    )
    search_fields = (
        "text",
        "user__username",
        "application__title",
    )
    raw_id_fields = ("application", "user", "moderated_by", "developer_reply_by")
    readonly_fields = (
        "created_at",
        "updated_at",
        "moderated_at",
        "developer_reply_at",
        "ai_score",
        "ai_flags",
        "ai_reason",
        "ai_raw_response",
    )
    fieldsets = (
        (_("PAGE_ADMIN_PANEL_REVIEW_DETAILS"), {
            "fields": (
                "application",
                "user",
                "rating",
                "text",
                "status",
            ),
        }),
        (_("PAGE_ADMIN_PANEL_DEVELOPER_REPLY"), {
            "fields": (
                "developer_reply",
                "developer_reply_by",
                "developer_reply_at",
            ),
        }),
        (_("PAGE_ADMIN_PANEL_AI_MODERATION_OPENROUTER"), {
            "fields": (
                "ai_score",
                "ai_flags",
                "ai_reason",
                "ai_raw_response",
            ),
            "classes": ("collapse",),
        }),
        (_("PAGE_ADMIN_PANEL_MANUAL_MODERATION"), {
            "fields": (
                "moderated_by",
                "moderated_at",
                "moderation_note",
            ),
        }),
        (_("PAGE_ADMIN_PANEL_TIMESTAMPS"), {
            "fields": (
                "created_at",
                "updated_at",
            ),
            "classes": ("collapse",),
        }),
    )
    list_per_page = 25
    actions = ["approve_reviews", "reject_reviews", "recheck_ai_action"]
    actions_detail = ["approve_detail", "reject_detail"]

    def get_readonly_fields(self, request, obj=None):
        readonly = list(super().get_readonly_fields(request, obj))
        if not getattr(config, "ALLOW_STAFF_DEVELOPER_REPLIES", False):
            is_owner = bool(obj and obj.application_id and obj.application.user_id == request.user.pk)
            if not is_owner:
                for field_name in ("developer_reply", "developer_reply_by"):
                    if field_name not in readonly:
                        readonly.append(field_name)
        return tuple(readonly)

    def changelist_view(self, request, extra_context=None):
        selected = request.GET.get("status__exact", "")
        links = []
        for value, title in (("", _("PAGE_ADMIN_PANEL_ALL")), (Review.STATUS_PENDING, _("PAGE_ADMIN_PANEL_AWAITING_REVIEW")),
                             (Review.STATUS_APPROVED, _("PAGE_ADMIN_PANEL_FILTER_APPROVED")), (Review.STATUS_REJECTED, _("PAGE_ADMIN_PANEL_FILTER_REJECTED"))):
            params = request.GET.copy()
            params.pop("p", None)
            params.pop("status__exact", None)
            if value:
                params["status__exact"] = value
            links.append({"title": title, "url": "?" + params.urlencode(), "active": selected == value})
        context = {**(extra_context or {}), "review_status_links": links,
                   "review_pending_only": self.model is PendingReview, "review_has_filters": bool(request.GET)}
        return super().changelist_view(request, extra_context=context)

    def get_actions_detail(self, request, object_id):
        actions = super().get_actions_detail(request, object_id)
        if not object_id:
            return actions
        review = self.get_object(request, object_id)
        if not review:
            return actions
        if review.status == Review.STATUS_APPROVED:
            return [a for a in actions if getattr(a, "name", "") != "approve_detail"]
        return actions

    def _delete_reviews(self, queryset_or_ids):
        if hasattr(queryset_or_ids, "values_list"):
            app_ids = list(queryset_or_ids.values_list("application_id", flat=True).distinct())
            count, _ = queryset_or_ids.delete()
        else:
            ids = list(queryset_or_ids)
            qs = Review.objects.filter(id__in=ids)
            app_ids = list(qs.values_list("application_id", flat=True).distinct())
            count, _ = qs.delete()
        for app in Application.objects.filter(id__in=app_ids):
            app.update_rating_cache()
        return count

    def _apply_review_status(self, queryset_or_ids, status, user):
        from django.utils import timezone
        if hasattr(queryset_or_ids, "values_list"):
            app_ids = list(queryset_or_ids.values_list("application_id", flat=True).distinct())
            count = queryset_or_ids.update(
                status=status,
                moderated_by=user,
                moderated_at=timezone.now(),
            )
        else:
            ids = list(queryset_or_ids)
            app_ids = list(Review.objects.filter(id__in=ids).values_list("application_id", flat=True).distinct())
            count = Review.objects.filter(id__in=ids).update(
                status=status,
                moderated_by=user,
                moderated_at=timezone.now(),
            )
        for app in Application.objects.filter(id__in=app_ids):
            app.update_rating_cache()
        return count

    def get_changelist_url(self):
        try:
            return reverse("admin:marketplace_review_changelist")
        except Exception:
            return "/admin/marketplace/review/"

    @action(description=_("PAGE_ADMIN_PANEL_APPROVE_SELECTED_REVIEWS"), variant="approve")
    def approve_reviews(self, request, queryset):
        reviews_list = list(queryset.select_related("application", "user"))
        count = self._apply_review_status(queryset, Review.STATUS_APPROVED, request.user)
        record_admin_logs(request.user, reviews_list, "review approved", action_flag=CHANGE)
        TelegramLogger.reviews_moderated(
            approved=True,
            actor=request.user,
            count=count,
            review=reviews_list[0] if len(reviews_list) == 1 else None,
        )
        self.message_user(request, _("PAGE_ADMIN_PANEL_REVIEWS_APPROVED_MESSAGE %(count)s") % {"count": count}, messages.SUCCESS)

    @action(description=_("PAGE_ADMIN_PANEL_REJECT_SELECTED_REVIEWS"), variant="danger")
    def reject_reviews(self, request, queryset):
        reviews_list = list(queryset.select_related("application", "user"))
        record_admin_logs(request.user, reviews_list, "review rejected", action_flag=DELETION)
        count = self._delete_reviews(queryset)
        TelegramLogger.reviews_moderated(
            approved=False,
            actor=request.user,
            count=count,
            review=reviews_list[0] if len(reviews_list) == 1 else None,
        )
        self.message_user(request, _("PAGE_ADMIN_PANEL_REVIEWS_REJECTED_MESSAGE %(count)s") % {"count": count}, messages.WARNING)

    @action(description=_("PAGE_ADMIN_PANEL_RECHECK_WITH_AI"))
    def recheck_ai_action(self, request, queryset):
        from .tasks import moderate_review_task
        for review in queryset:
            moderate_review_task.enqueue(review.id)
        self.message_user(request, _("PAGE_ADMIN_PANEL_REVIEWS_AI_RECHECK_MESSAGE %(count)s") % {"count": queryset.count()}, messages.INFO)

    @action(description=_("PAGE_ADMIN_PANEL_APPROVE_REVIEW"), variant="approve")
    def approve_detail(self, request, object_id):
        rev = Review.objects.select_related("application", "user").filter(id=object_id).first()
        changelist_url = self.get_changelist_url()
        if rev and rev.status == Review.STATUS_APPROVED:
            self.message_user(request, _("PAGE_ADMIN_PANEL_REVIEW_IS_ALREADY_APPROVED"), messages.INFO)
            return redirect(changelist_url)
        count = self._apply_review_status([object_id], Review.STATUS_APPROVED, request.user)
        if rev and count:
            record_admin_log(request.user, rev, "review approved", action_flag=CHANGE)
            TelegramLogger.reviews_moderated(
                approved=True,
                actor=request.user,
                count=1,
                review=rev,
            )
        self.message_user(request, _("PAGE_ADMIN_PANEL_REVIEW_APPROVED"), messages.SUCCESS)
        return redirect(changelist_url)

    @action(description=_("PAGE_ADMIN_PANEL_REJECT_REVIEW"), variant="danger")
    def reject_detail(self, request, object_id):
        rev = Review.objects.select_related("application", "user").filter(id=object_id).first()
        changelist_url = self.get_changelist_url()
        if not rev:
            self.message_user(request, _("PAGE_ADMIN_PANEL_REVIEW_NOT_FOUND"), messages.INFO)
            return redirect(changelist_url)
        record_admin_log(request.user, rev, "review rejected", action_flag=DELETION)
        TelegramLogger.reviews_moderated(
            approved=False,
            actor=request.user,
            count=1,
            review=rev,
        )
        self._delete_reviews([object_id])
        self.message_user(request, _("PAGE_ADMIN_PANEL_REVIEW_REJECTED_AND_DELETED"), messages.WARNING)
        return redirect(changelist_url)

    def created_date(self, obj):
        return obj.created_at
    created_date.short_description = _("PAGE_ADMIN_PANEL_CREATED")
    created_date.admin_order_field = "created_at"

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        field = super().formfield_for_dbfield(db_field, request, **kwargs)
        labels = {
            "application": _("PAGE_ADMIN_PANEL_APPLICATION"),
            "user": _("PAGE_ADMIN_PANEL_AUTHOR"),
            "rating": _("PAGE_ADMIN_PANEL_RATING"),
            "text": _("PAGE_ADMIN_PANEL_TEXT"),
            "status": _("PAGE_ADMIN_PANEL_STATUS"),
            "developer_reply": _("PAGE_ADMIN_PANEL_DEVELOPER_REPLY"),
            "developer_reply_by": _("PAGE_ADMIN_PANEL_REPLY_AUTHOR"),
            "moderated_by": _("PAGE_ADMIN_PANEL_MODERATOR"),
            "moderation_note": _("PAGE_ADMIN_PANEL_MODERATOR_NOTE"),
        }
        if field and db_field.name in labels:
            field.label = labels[db_field.name]
        return field

    def app_link(self, obj):
        if not obj.application:
            return "---"
        url = reverse("admin:marketplace_application_change", args=[obj.application.id])
        return format_html(
            '<a href="{}" class="luna-object-link">{}</a>',
            url,
            obj.application.title,
        )
    app_link.short_description = _("PAGE_ADMIN_PANEL_APPLICATION")

    def user_link(self, obj):
        if not obj.user:
            return "---"
        url = reverse("admin:user_user_change", args=[obj.user.id])
        return format_html('<a href="{}">{}</a>', url, obj.user.username)
    user_link.short_description = _("PAGE_ADMIN_PANEL_AUTHOR")

    def rating_stars(self, obj):
        return f"{obj.rating} ★"
    rating_stars.short_description = _("PAGE_ADMIN_PANEL_RATING")
    rating_stars.admin_order_field = "rating"

    def text_preview(self, obj):
        if not obj.text:
            return format_html('<span class="luna-muted">{}</span>', _("PAGE_ADMIN_PANEL_REVIEW_NO_TEXT"))
        return format_html('<span class="luna-review-preview" title="{}">{}</span>', obj.text, obj.text)
    text_preview.short_description = _("PAGE_ADMIN_PANEL_TEXT")

    def status_badge(self, obj):
        statuses = {
            Review.STATUS_APPROVED: ("approved", _("PAGE_ADMIN_PANEL_STATUS_APPROVED")),
            Review.STATUS_PENDING: ("pending", _("PAGE_ADMIN_PANEL_STATUS_PENDING")),
            Review.STATUS_REJECTED: ("rejected", _("PAGE_ADMIN_PANEL_STATUS_REJECTED")),
        }
        variant, label = statuses.get(obj.status, ("neutral", obj.get_status_display()))
        return format_html(
            '<span class="luna-badge luna-badge-{}">{}</span>', variant, label,
        )
    status_badge.short_description = _("PAGE_ADMIN_PANEL_STATUS")

    def ai_score_badge(self, obj):
        if obj.ai_score is None:
            return format_html('<span class="luna-muted">{}</span>', _("PAGE_ADMIN_PANEL_NOT_SCORED"))
        score = obj.ai_score
        if score <= 0.30:
            variant, label = "approved", _("PAGE_ADMIN_PANEL_LOW")
        elif score >= 0.80:
            variant, label = "rejected", _("PAGE_ADMIN_PANEL_HIGH")
        else:
            variant, label = "pending", _("PAGE_ADMIN_PANEL_MEDIUM")
        score_text = f"{score:.2f}"
        return format_html('<span class="luna-badge luna-badge-{}" title="{}">{} · {}</span>',
                           variant, _("PAGE_ADMIN_PANEL_AI_SCORE_HELP"), label, score_text)
    ai_score_badge.short_description = _("PAGE_ADMIN_PANEL_VIOLATION_RISK")

    def ai_flags_display(self, obj):
        if not obj.ai_flags:
            label = _("PAGE_ADMIN_PANEL_NOT_SCORED") if obj.ai_score is None else _("PAGE_ADMIN_PANEL_NO_FLAGS")
            return format_html('<span class="luna-muted">{}</span>', label)
        labels = {
            "suspicious_link": _("PAGE_ADMIN_PANEL_SUSPICIOUS_LINK"), "potential_piracy": _("PAGE_ADMIN_PANEL_POTENTIAL_PIRACY"),
            "spam": _("PAGE_ADMIN_PANEL_SPAM"), "toxicity": _("PAGE_ADMIN_PANEL_TOXICITY"), "profanity": _("PAGE_ADMIN_PANEL_PROFANITY"),
            "hate_speech": _("PAGE_ADMIN_PANEL_HATE_SPEECH"), "politics": _("PAGE_ADMIN_PANEL_POLITICAL_AGITATION"),
            "extremism": _("PAGE_ADMIN_PANEL_EXTREMISM"), "prompt_injection": _("PAGE_ADMIN_PANEL_AI_PROMPT_INJECTION"),
            "malicious": _("PAGE_ADMIN_PANEL_MALICIOUS_CONTENT"), "banned_phrase": _("PAGE_ADMIN_PANEL_BANNED_PHRASE"),
            "prohibited_content": _("PAGE_ADMIN_PANEL_PROHIBITED_CONTENT"),
        }
        return format_html_join(" ", '<span class="luna-flag" title="{}">{}</span>',
                                ((str(flag), labels.get(str(flag), str(flag))) for flag in obj.ai_flags))
    ai_flags_display.short_description = _("PAGE_ADMIN_PANEL_RISK_SIGNALS")

    def risk_summary(self, obj):
        if obj.ai_flags:
            return format_html('<div class="luna-risk-summary">{}<div>{}</div></div>',
                               self.ai_score_badge(obj), self.ai_flags_display(obj))
        return self.ai_score_badge(obj)
    risk_summary.short_description = _("PAGE_ADMIN_PANEL_VIOLATION_RISK")
    risk_summary.admin_order_field = "ai_score"


@admin.register(PendingReview)
class PendingReviewAdmin(ReviewAdmin):
    list_display = (
        "app_link",
        "user_link",
        "rating_stars",
        "text_preview",
        "risk_summary",
        "created_date",
    )
    list_filter = (
        "rating",
        "created_at",
    )

    def get_queryset(self, request):
        return super().get_queryset(request).filter(status=Review.STATUS_PENDING)

    def get_actions_detail(self, request, object_id):
        return LunaModelAdmin.get_actions_detail(self, request, object_id)

    def get_changelist_url(self):
        try:
            return reverse("admin:marketplace_pendingreview_changelist")
        except Exception:
            return "/admin/marketplace/pendingreview/"

    def has_module_permission(self, request):
        return request.user.has_perm("marketplace.view_review") or request.user.has_perm(
            "marketplace.view_pendingreview"
        )

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm("marketplace.view_review") or request.user.has_perm(
            "marketplace.view_pendingreview"
        )

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm("marketplace.change_review") or request.user.has_perm(
            "marketplace.change_pendingreview"
        )

    def has_delete_permission(self, request, obj=None):
        return request.user.has_perm("marketplace.delete_review") or request.user.has_perm(
            "marketplace.delete_pendingreview"
        )
