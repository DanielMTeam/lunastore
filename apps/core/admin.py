from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.core.exceptions import ValidationError
from django.db.models import Count
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from apps.core.mixins import CDNTokenValidationMixin
from apps.core.theme_sanitizer import MAX_RAW_CSS_BYTES, sanitize_theme_css
from lunastore.admin_site import LunaModelAdmin

from .models import Banner, CustomTheme, CustomThemeAsset


@admin.register(Banner)
class BannerAdmin(LunaModelAdmin):
    list_display = ("title", "display_image", "is_active", "url")
    list_filter = ("is_active",)

    def display_image(self, obj):
        if obj.image:
            return format_html(
                '<img src="{}" style="height: 40px; border-radius: 4px;" />',
                obj.image.url,
            )
        return "-"

    display_image.short_description = "Превью"


@admin.register(LogEntry)
class LoggerAdmin(LunaModelAdmin):
    list_display = (
        "action_time",
        "user",
        "content_type",
        "get_action_flag",
        "object_repr",
        "get_change_message"
    )

    list_filter = (
        "action_time",
        "user",
        "content_type",
        "action_flag"
    )

    search_fields = ("object_repr", "change_message", "user__username")
    date_hierarchy = "action_time"

    @admin.display(description="Действие")
    def get_action_flag(self, obj):
        from django.utils.safestring import mark_safe
        if obj.action_flag == 1:
            return mark_safe('<span style="color: green;">Добавление</span>')
        elif obj.action_flag == 2:
            return mark_safe('<span style="color: orange;">Изменение</span>')
        elif obj.action_flag == 3:
            return mark_safe('<span style="color: red;">Удаление</span>')
        return "Неизвестно"

    @admin.display(description="Детали")
    def get_change_message(self, obj):
        return obj.get_change_message()

    # protect from edit
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class CustomThemeAssetForm(CDNTokenValidationMixin, forms.ModelForm):
    asset_file = forms.ImageField(
        label="Загрузить изображение в CDN",
        required=False,
    )
    cdn_confirm_token = forms.CharField(widget=forms.HiddenInput(), required=False)

    class Meta:
        model = CustomThemeAsset
        fields = ("key", "asset_file", "cdn_path", "cdn_confirm_token")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["cdn_path"].required = False

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("DELETE"):
            return cleaned
        confirm_token = cleaned.get("cdn_confirm_token")
        if confirm_token:
            decoded = self.validate_cdn_token(
                confirm_token,
                expected_type="cdn-confirm",
                expected_object="theme_asset",
                expected_mode="public",
            )
            if not cleaned.get("cdn_path") and decoded.get("file_id"):
                info = self.get_cdn_file_info(decoded["file_id"], fields="path")
                cleaned["cdn_path"] = info.get("path", "")
        if not (cleaned.get("cdn_path") or "").strip():
            raise ValidationError("Укажите путь в LunaSpire CDN или загрузите файл изображения.")
        return cleaned


class CustomThemeAssetInline(admin.TabularInline):
    model = CustomThemeAsset
    form = CustomThemeAssetForm
    extra = 0
    fields = ("key", "asset_file", "cdn_path", "cdn_confirm_token", "preview_thumb", "css_snippet")
    readonly_fields = ("preview_thumb", "css_snippet")

    def get_formset(self, request, obj=None, **kwargs):
        formset_cls = super().get_formset(request, obj=obj, **kwargs)
        base_form = formset_cls.form

        class RequestAssetForm(base_form):
            def __init__(self, *args, **form_kwargs):
                super().__init__(*args, **form_kwargs)
                self.user = request.user

        formset_cls.form = RequestAssetForm
        return formset_cls

    @admin.display(description="Превью")
    def preview_thumb(self, obj):
        if obj and obj.pk and obj.cdn_path:
            return format_html(
                '<img src="{}" style="max-height: 40px; max-width: 120px; border: 1px solid #ccc;" />',
                obj.url,
            )
        return "—"

    @admin.display(description="Вставка в CSS")
    def css_snippet(self, obj):
        if obj and obj.pk and obj.key:
            return format_html('<code>url("asset:{}")</code>', obj.key)
        return format_html('<code>url("asset:{}")</code>', "<ключ>")


class CustomThemeAdminForm(CDNTokenValidationMixin, forms.ModelForm):
    preview_file = forms.ImageField(
        label="Загрузить превью (720×540)",
        required=False,
    )
    preview_confirm_token = forms.CharField(widget=forms.HiddenInput(), required=False)
    css_file = forms.FileField(
        label="Загрузить .css / .user.css файл",
        required=False,
        help_text="Если файл выбран, его содержимое заменит поле «Исходный CSS».",
    )

    class Meta:
        model = CustomTheme
        fields = "__all__"
        widgets = {
            "raw_css": forms.Textarea(attrs={
                "rows": 18,
                "style": "font-family: monospace; width: 100%; max-width: 100%; box-sizing: border-box;",
            }),
            "description": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["raw_css"].required = False

    def clean(self):
        cleaned = super().clean()
        confirm_token = cleaned.get("preview_confirm_token")
        if confirm_token:
            decoded = self.validate_cdn_token(
                confirm_token,
                expected_type="cdn-confirm",
                expected_object="theme_preview",
                expected_mode="public",
            )
            if not cleaned.get("preview_image_path") and decoded.get("file_id"):
                info = self.get_cdn_file_info(decoded["file_id"], fields="path")
                cleaned["preview_image_path"] = info.get("path", "")

        css_file = cleaned.get("css_file")
        if css_file is not None:
            raw_bytes = css_file.read(MAX_RAW_CSS_BYTES + 1)
            if len(raw_bytes) > MAX_RAW_CSS_BYTES:
                self.add_error("css_file", f"Файл превышает лимит {MAX_RAW_CSS_BYTES // 1024} КБ.")
            else:
                try:
                    cleaned["raw_css"] = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    self.add_error("css_file", "Файл CSS должен быть в кодировке UTF-8.")

        raw_css = cleaned.get("raw_css") or ""
        if not raw_css.strip():
            self.add_error("raw_css", "Введите CSS или загрузите .css / .user.css файл.")
        else:
            try:
                asset_map = self.instance.get_asset_map() if self.instance and self.instance.pk else {}
                sanitize_theme_css(raw_css, asset_map=asset_map)
            except ValueError as exc:
                self.add_error("raw_css", str(exc))

        return cleaned


@admin.register(CustomTheme)
class CustomThemeAdmin(LunaModelAdmin):
    form = CustomThemeAdminForm
    inlines = (CustomThemeAssetInline,)
    list_display = (
        "name",
        "slug",
        "scope",
        "author_display",
        "is_active",
        "modern_browser_flag",
        "sort_order_col",
        "usage_counts",
    )
    list_filter = ("scope", "is_active", "requires_modern_browser")
    search_fields = ("name", "slug", "author_name", "author_user__username")
    prepopulated_fields = {"slug": ("name",)}
    readonly_fields = (
        "preview_display",
        "css_hash",
        "stylesheet_link",
        "sanitizer_warnings_display",
        "sanitized_css_preview",
        "usage_counts",
        "created_at",
        "updated_at",
    )
    autocomplete_fields = ("author_user",)

    fieldsets = (
        (
            "Основное",
            {
                "fields": (
                    "name",
                    "slug",
                    "description",
                    "author_name",
                    "author_user",
                    "scope",
                    "is_active",
                    "requires_modern_browser",
                    "sort_order",
                ),
            },
        ),
        (
            "Превью (LunaSpire CDN)",
            {
                "fields": (
                    "preview_file",
                    "preview_confirm_token",
                    "preview_image_path",
                    "preview_display",
                ),
            },
        ),
        (
            "Стили и санитизация",
            {
                "fields": (
                    "css_file",
                    "raw_css",
                    "css_hash",
                    "stylesheet_link",
                    "sanitizer_warnings_display",
                    "sanitized_css_preview",
                ),
            },
        ),
        (
            "Статистика",
            {
                "fields": ("usage_counts", "created_at", "updated_at"),
            },
        ),
    )

    class Media:
        js = ("js/theme_cdn.js",)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .select_related("author_user")
            .annotate(
                _users_count=Count("users", distinct=True),
                _apps_count=Count("applications", distinct=True),
            )
        )

    def get_form(self, request, obj=None, change=False, **kwargs):
        form_class = super().get_form(request, obj, change=change, **kwargs)

        class RequestThemeForm(form_class):
            def __init__(self, *args, **form_kwargs):
                super().__init__(*args, **form_kwargs)
                self.user = request.user

        return RequestThemeForm

    def render_change_form(self, request, context, add=False, change=False, form_url="", obj=None):
        spire_url = getattr(request, "geo_domains", {}).get("SPIRE_URL", settings.LUNASPIRE_URL)
        context.update({
            "cdn_config": {
                "uploadUrl": f"{spire_url}/cdn/upload",
                "tokenUrl": reverse("web-public-upload-token"),
            },
            "luna_i18n": {
                "uploading": "Загрузка в LunaSpire...",
                "error": "Ошибка: ",
                "retry": "Повторить",
                "tokenError": "Ошибка токена",
                "fileError": "Ошибка файла: ",
            },
        })
        return super().render_change_form(
            request, context, add=add, change=change, form_url=form_url, obj=obj,
        )

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        form.instance.rebuild_sanitized_css(save=True)

    @admin.display(description="Автор")
    def author_display(self, obj):
        return obj.author_display_name or "—"

    @admin.display(description="Совр. браузер", boolean=True, ordering="requires_modern_browser")
    def modern_browser_flag(self, obj):
        return obj.requires_modern_browser

    @admin.display(description="Порядок", ordering="sort_order")
    def sort_order_col(self, obj):
        return obj.sort_order

    @admin.display(description="Превью")
    def preview_display(self, obj):
        if obj and obj.preview_image_path:
            from apps.core.media import spire_thumb_url

            return format_html(
                '<a href="{}" target="_blank" rel="noopener">'
                '<img src="{}" style="max-height: 135px; border-radius: 4px; border: 1px solid #ccc;" /></a>',
                obj.preview_url,
                spire_thumb_url(obj.preview_url, "theme_preview"),
            )
        return "Используется стандартное превью"

    @admin.display(description="URL таблицы стилей")
    def stylesheet_link(self, obj):
        path = obj.stylesheet_url if obj and obj.pk else ""
        if not path:
            return "—"
        from apps.core.local import get_current_request
        from lunastore.admin_site import LunaAdminSite

        request = get_current_request()
        url = path
        if request is not None and isinstance(admin.site, LunaAdminSite):
            url = admin.site._build_main_site_url(request, path)
        return format_html('<a href="{0}" target="_blank">{0}</a>', url)

    @admin.display(description="Отчёт санитайзера")
    def sanitizer_warnings_display(self, obj):
        if not obj or not obj.sanitizer_warnings:
            return "Предупреждений нет (CSS чист)."
        items = format_html_join("", "<li>{}</li>", ((w,) for w in obj.sanitizer_warnings))
        return format_html("<ul style='margin: 0; padding-left: 18px;'>{}</ul>", items)

    @admin.display(description="Очищенный CSS (предпросмотр)")
    def sanitized_css_preview(self, obj):
        if not obj or not obj.sanitized_css:
            return "—"
        snippet = obj.sanitized_css[:4000]
        if len(obj.sanitized_css) > 4000:
            snippet += "\n/* ... сокращено ... */"
        return format_html(
            '<pre style="display: block; width: 100%; max-width: 100%; min-width: 0; max-height: 260px; '
            'box-sizing: border-box; overflow: auto; white-space: pre; '
            'background: #111; color: #ddd; padding: 8px; margin: 0;">{}</pre>',
            snippet,
        )

    @admin.display(description="Использование")
    def usage_counts(self, obj):
        if not obj or not obj.pk:
            return "—"
        users_count = getattr(obj, "_users_count", None)
        apps_count = getattr(obj, "_apps_count", None)
        if users_count is None:
            users_count = obj.users.count()
        if apps_count is None:
            apps_count = obj.applications.count()
        return f"Пользователей: {users_count} | Приложений: {apps_count}"
