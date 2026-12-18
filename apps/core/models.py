from django.conf import settings
from django.core.cache import cache
from django.db import models


class Banner(models.Model):
    title = models.CharField(
        max_length=100,
        verbose_name="Название (для себя)")
    image = models.ImageField(
        upload_to="otherdata/",
        verbose_name="Изображение")
    url = models.URLField(
        verbose_name="Ссылка", blank=True, help_text="Куда ведет клик"
    )
    is_active = models.BooleanField(default=True, verbose_name="Активен")

    class Meta:
        verbose_name = "Баннер"
        verbose_name_plural = "Баннеры"

    def __str__(self) -> str:
        return str(self.title)

    @property
    def image_url(self) -> str:
        # returns protocol-relative image url for ie6 compatibility
        if self.image and hasattr(self.image, 'url'):
            url = str(self.image.url)
            if url.startswith('http://'):
                return url.replace('http://', '//', 1)
            elif url.startswith('https://'):
                return url.replace('https://', '//', 1)
            return url
        return ''


class CustomTheme(models.Model):
    SCOPE_GLOBAL = "global"
    SCOPE_APP_ONLY = "app_only"
    SCOPE_BOTH = "both"
    SCOPE_CHOICES = (
        (SCOPE_GLOBAL, "Глобальная (выбор пользователя)"),
        (SCOPE_APP_ONLY, "Только для приложений (эксклюзив)"),
        (SCOPE_BOTH, "Везде (глобальная + для приложений)"),
    )

    slug = models.SlugField(max_length=64, unique=True, verbose_name="Слаг")
    name = models.CharField(max_length=100, verbose_name="Название")
    description = models.CharField(max_length=300, blank=True, default="", verbose_name="Описание")
    author_name = models.CharField(max_length=80, blank=True, default="", verbose_name="Имя автора")
    author_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="authored_themes",
        verbose_name="Аккаунт автора",
    )
    scope = models.CharField(
        max_length=16,
        choices=SCOPE_CHOICES,
        default=SCOPE_GLOBAL,
        db_index=True,
        verbose_name="Область применения",
    )
    is_active = models.BooleanField(default=True, db_index=True, verbose_name="Активна")
    requires_modern_browser = models.BooleanField(
        default=False,
        verbose_name="Требует современный браузер (не IE6–IE8)",
    )
    preview_image_path = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name="Путь превью в LunaSpire CDN",
    )
    raw_css = models.TextField(verbose_name="Исходный CSS / .user.css")
    sanitized_css = models.TextField(blank=True, default="", editable=False, verbose_name="Очищенный CSS")
    css_hash = models.CharField(max_length=64, blank=True, default="", editable=False, db_index=True)
    sanitizer_warnings = models.JSONField(default=list, blank=True, editable=False)
    sort_order = models.PositiveIntegerField(default=100, verbose_name="Порядок сортировки")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["sort_order", "name"]
        verbose_name = "Кастомная тема"
        verbose_name_plural = "Кастомные темы"

    def __str__(self) -> str:
        return f"{self.name} ({self.slug})"

    @property
    def preview_url(self) -> str:
        if self.preview_image_path:
            from apps.core.local import spire_media_url

            return spire_media_url(self.preview_image_path)
        return "/staticfiles/img/thmdef.png"

    @property
    def stylesheet_url(self) -> str:
        if not self.css_hash:
            return ""
        # plain path: the admin service (urls_private) has no core urlconf, so reverse() would fail there
        return f"/themes/css/{self.slug}/{self.css_hash}.css"

    @property
    def author_display_name(self) -> str:
        if self.author_user_id and self.author_user:
            return self.author_user.username
        return self.author_name

    def get_asset_map(self) -> dict[str, str]:
        if not self.pk:
            return {}
        return dict(self.assets.values_list("key", "cdn_path"))

    def apply_sanitization(self, asset_map: dict[str, str] | None = None) -> None:
        from apps.core.theme_sanitizer import sanitize_theme_css

        resolved_assets = asset_map if asset_map is not None else self.get_asset_map()
        result = sanitize_theme_css(self.raw_css or "", asset_map=resolved_assets)
        self.sanitized_css = result.css
        self.css_hash = result.css_hash
        self.sanitizer_warnings = result.warnings

    @staticmethod
    def invalidate_theme_caches() -> None:
        from apps.core.themes import GLOBAL_THEMES_CACHE_KEY

        cache.delete(GLOBAL_THEMES_CACHE_KEY)

    def rebuild_sanitized_css(self, save: bool = True) -> None:
        self.apply_sanitization()
        if save and self.pk:
            type(self).objects.filter(pk=self.pk).update(
                sanitized_css=self.sanitized_css,
                css_hash=self.css_hash,
                sanitizer_warnings=self.sanitizer_warnings,
            )
            self.invalidate_theme_caches()

    def save(self, *args, **kwargs):
        self.apply_sanitization()
        super().save(*args, **kwargs)
        self.invalidate_theme_caches()

    def delete(self, *args, **kwargs):
        res = super().delete(*args, **kwargs)
        self.invalidate_theme_caches()
        return res


class CustomThemeAsset(models.Model):
    theme = models.ForeignKey(
        CustomTheme,
        on_delete=models.CASCADE,
        related_name="assets",
        verbose_name="Тема",
    )
    key = models.SlugField(
        max_length=64,
        verbose_name="Ключ (для url(\"asset:<ключ>\"))",
    )
    cdn_path = models.CharField(max_length=255, verbose_name="Путь в LunaSpire CDN")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["key", "id"]
        verbose_name = "Ассет темы"
        verbose_name_plural = "Ассеты тем"
        constraints = [
            models.UniqueConstraint(fields=["theme", "key"], name="unique_theme_asset_key"),
        ]

    def __str__(self) -> str:
        return f"{self.theme.slug}:{self.key}"

    @property
    def url(self) -> str:
        from apps.core.local import spire_media_url

        return spire_media_url(self.cdn_path)
