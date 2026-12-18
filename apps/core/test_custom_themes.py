from io import BytesIO
from unittest.mock import patch

from django.contrib.admin.sites import AdminSite
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils.safestring import SafeString
from django.utils.translation import gettext, override
from PIL import Image

from apps.core.admin import CustomThemeAdmin, CustomThemeAssetInline
from apps.core.models import CustomTheme, CustomThemeAsset
from apps.core.themes import get_available_user_custom_themes, resolve_active_theme
from apps.marketplace.models import Application
from apps.user.models import User


def _tiny_png_upload(name="preview.png") -> SimpleUploadedFile:
    buf = BytesIO()
    Image.new("RGB", (8, 8), (10, 20, 30)).save(buf, format="PNG")
    return SimpleUploadedFile(name, buf.getvalue(), content_type="image/png")


@override_settings(
    ALLOWED_HOSTS=["testserver", "localhost", "127.0.0.1", "ru.lunastore.app"],
    CONSTANCE_BACKEND="constance.backends.memory.MemoryBackend",
    MEILISEARCH_ENABLED=False,
    RATELIMIT_BACKEND="memory",
    LUNASPIRE_URL="spire.lunastore.app",
    LUNASPIRE_SECRET_KEY="test-cdn-secret-at-least-32-characters",
)
class CustomThemesIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="customthemeuser",
            email="customtheme@example.com",
            password="Password123!",
        )
        cls.staff = User.objects.create_user(
            username="themestaff",
            email="themestaff@example.com",
            password="Password123!",
            is_staff=True,
        )
        cls.global_theme = CustomTheme.objects.create(
            slug="glutastore",
            name="Glutastore",
            description="Dark blue theme",
            author_name="koke228",
            scope=CustomTheme.SCOPE_GLOBAL,
            is_active=True,
            raw_css='body { background: #020f23; } .header { background: url("asset:hdr"); }',
        )
        CustomThemeAsset.objects.create(
            theme=cls.global_theme,
            key="hdr",
            cdn_path="public/aa/bb/hdr.png",
        )
        cls.global_theme.rebuild_sanitized_css(save=True)

        cls.app_theme = CustomTheme.objects.create(
            slug="exclusive-red",
            name="Exclusive Red",
            scope=CustomTheme.SCOPE_APP_ONLY,
            is_active=True,
            raw_css='body { background: #e60c00; } .header { background: url("asset:banner"); }',
        )
        CustomThemeAsset.objects.create(
            theme=cls.app_theme,
            key="banner",
            cdn_path="public/cc/dd/banner.png",
        )
        cls.app_theme.rebuild_sanitized_css(save=True)

        cls.modern_theme = CustomTheme.objects.create(
            slug="modern-only",
            name="Modern Only",
            scope=CustomTheme.SCOPE_GLOBAL,
            is_active=True,
            requires_modern_browser=True,
            raw_css="body { background: #112233; }",
        )

        cls.app_with_theme = Application.objects.create(
            user=cls.staff,
            title="ExclusiveApp",
            description="App with exclusive theme",
            custom_theme=cls.app_theme,
        )
        cls.app_plain = Application.objects.create(
            user=cls.staff,
            title="PlainApp",
            description="App without exclusive theme",
        )

    def setUp(self):
        super().setUp()
        cache.clear()

    def test_settings_ui_lists_only_global_and_both_active_themes_and_persists_selection(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("settings_ui"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('value="custom:glutastore"', html)
        self.assertNotIn('value="custom:exclusive-red"', html)

        post_resp = self.client.post(
            reverse("settings_ui"),
            {
                "action": "theme",
                "theme": "custom:glutastore",
                "show_app_themes_present": "1",
                "show_app_themes": "1",
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.custom_theme_id, self.global_theme.id)
        self.assertTrue(self.user.show_app_themes)

        page = self.client.get(reverse("index"))
        page_html = page.content.decode("utf-8")
        self.assertIn(f'id="custom-theme-css" href="{self.global_theme.stylesheet_url}"', page_html)
        self.assertIn('data-custom-active="1"', page_html)
        self.assertNotIn('id="darkthm-css"', page_html)

    def test_custom_theme_css_endpoint_headers_geoip_and_404(self):
        url = self.global_theme.stylesheet_url
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers["Content-Type"], "text/css; charset=utf-8")
        self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(resp.headers["Content-Security-Policy"], "default-src 'none'")
        self.assertIn("immutable", resp.headers["Cache-Control"])
        self.assertIn("Host", resp.headers["Vary"])
        self.assertIn('url("//spire.lunastore.app/public/aa/bb/hdr.png")', resp.content.decode("utf-8"))

        with patch("apps.core.utils.get_geo_domains", return_value={"SPIRE_URL": "//spire.ru.lunastore.app"}):
            ru_resp = self.client.get(url, HTTP_HOST="ru.lunastore.app")
            self.assertEqual(ru_resp.status_code, 200)
            self.assertIn('url("//spire.ru.lunastore.app/public/aa/bb/hdr.png")', ru_resp.content.decode("utf-8"))

        bad_hash_url = reverse("custom_theme_css", kwargs={"slug": "glutastore", "css_hash": "deadbeefdeadbeef"})
        self.assertEqual(self.client.get(bad_hash_url).status_code, 404)

        self.global_theme.is_active = False
        self.global_theme.save(update_fields=["is_active"])
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_app_exclusive_theme_overrides_user_theme_and_respects_toggle(self):
        self.user.custom_theme = self.global_theme
        self.user.theme = "classic_dark"
        self.user.show_app_themes = True
        self.user.save(update_fields=["custom_theme", "theme", "show_app_themes"])

        self.client.force_login(self.user)

        app_resp = self.client.get(f"{reverse('app')}?id={self.app_with_theme.id}")
        app_html = app_resp.content.decode("utf-8")
        self.assertIn(f'id="custom-theme-css" href="{self.app_theme.stylesheet_url}"', app_html)
        self.assertIn("theme-app-exclusive", app_html)
        self.assertNotIn('id="darkthm-css"', app_html)
        # Ensure stpage.css is loaded before custom-theme-css
        self.assertLess(app_html.index("stpage.css"), app_html.index("custom-theme-css"))

        dl_resp = self.client.get(f"{reverse('download')}?id={self.app_with_theme.id}")
        self.assertIn(f'id="custom-theme-css" href="{self.app_theme.stylesheet_url}"', dl_resp.content.decode("utf-8"))

        plain_resp = self.client.get(f"{reverse('app')}?id={self.app_plain.id}")
        self.assertIn(f'id="custom-theme-css" href="{self.global_theme.stylesheet_url}"', plain_resp.content.decode("utf-8"))

        # Disable app themes via settings_ui POST
        self.client.post(
            reverse("settings_ui"),
            {
                "action": "theme",
                "theme": "custom:glutastore",
                "show_app_themes_present": "1",
            },
        )
        self.user.refresh_from_db()
        self.assertFalse(self.user.show_app_themes)

        app_resp_off = self.client.get(f"{reverse('app')}?id={self.app_with_theme.id}")
        self.assertIn(f'id="custom-theme-css" href="{self.global_theme.stylesheet_url}"', app_resp_off.content.decode("utf-8"))

    def test_safe_routes_and_safe_theme_param_disable_custom_themes(self):
        self.user.custom_theme = self.global_theme
        self.user.save(update_fields=["custom_theme"])
        self.client.force_login(self.user)

        for url in (
            reverse("settings_security"),
            f"{reverse('settings_ui')}?safe_theme=1",
            f"{reverse('app')}?id={self.app_with_theme.id}&safe_theme=1",
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn('id="custom-theme-css"', resp.content.decode("utf-8"))

        self.client.logout()
        for url in (reverse("login"), reverse("register"), reverse("invite_code")):
            with self.subTest(url=url):
                resp = self.client.get(url, follow=True)
                self.assertEqual(resp.status_code, 200)
                self.assertNotIn('id="custom-theme-css"', resp.content.decode("utf-8"))

    def test_modern_only_custom_theme_falls_back_in_ie6(self):
        self.user.custom_theme = self.modern_theme
        self.user.theme = "classic_light"
        self.user.save(update_fields=["custom_theme", "theme"])
        self.client.force_login(self.user)

        ie6_resp = self.client.get(reverse("index"), HTTP_USER_AGENT="Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)")
        self.assertNotIn('id="custom-theme-css"', ie6_resp.content.decode("utf-8"))

        modern_resp = self.client.get(reverse("index"), HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64)")
        self.assertIn(f'id="custom-theme-css" href="{self.modern_theme.stylesheet_url}"', modern_resp.content.decode("utf-8"))

    def test_theme_upload_tokens_require_staff(self):
        self.client.force_login(self.user)
        for target in ("theme_preview", "theme_asset"):
            resp = self.client.get(reverse("web-public-upload-token"), {"target": target})
            self.assertEqual(resp.status_code, 403)

        self.client.force_login(self.staff)
        for target in ("theme_preview", "theme_asset"):
            resp = self.client.get(reverse("web-public-upload-token"), {"target": target})
            self.assertEqual(resp.status_code, 200)
            self.assertIn("upload_token", resp.json())

    def test_admin_save_related_rebuilds_sanitized_css_for_inline_assets(self):
        theme = CustomTheme(
            slug="inline-save-test",
            name="Inline Save Test",
            scope=CustomTheme.SCOPE_GLOBAL,
            raw_css='.header { background: url("asset:logo"); }',
        )
        theme.save()
        self.assertNotIn("public/11/22/logo.png", theme.sanitized_css)

        CustomThemeAsset.objects.create(
            theme=theme,
            key="logo",
            cdn_path="public/11/22/logo.png",
        )
        admin_instance = CustomThemeAdmin(CustomTheme, AdminSite())
        request = RequestFactory().post("/")
        request.user = self.staff
        form_cls = admin_instance.get_form(request, obj=theme)
        form = form_cls(instance=theme)
        form.instance = theme
        inline = CustomThemeAssetInline(CustomTheme, AdminSite())
        formset_cls = inline.get_formset(request, obj=theme)
        formset = formset_cls(instance=theme)
        formset.new_objects = []
        formset.changed_objects = []
        formset.deleted_objects = []
        with patch("django.contrib.admin.ModelAdmin.save_related"):
            admin_instance.save_related(request, form, [formset], change=True)

        theme.refresh_from_db()
        self.assertIn("public/11/22/logo.png", theme.sanitized_css)
        self.assertTrue(theme.css_hash)

    def test_new_theme_translation_keys_present_in_all_languages(self):
        keys = (
            "PAGE_SETTINGS_CUSTOM_THEMES_TITLE",
            "PAGE_SETTINGS_CUSTOM_THEME_AUTHOR",
            "PAGE_SETTINGS_SHOW_APP_THEMES",
            "PAGE_SETTINGS_SAFE_THEME_LINK",
            "PAGE_ADMIN_PANEL_THEMES",
        )
        for lang in ("ru", "en", "uk", "be", "kk"):
            with override(lang):
                for key in keys:
                    self.assertNotEqual(gettext(key), key)

    def test_available_themes_cache_invalidation(self):
        slugs_before = {t.slug for t in get_available_user_custom_themes()}
        self.assertIn("glutastore", slugs_before)
        created = CustomTheme.objects.create(
            slug="fresh-theme",
            name="Fresh Theme",
            scope=CustomTheme.SCOPE_BOTH,
            is_active=True,
            raw_css="body { color: #fff; }",
        )
        slugs_after = {t.slug for t in get_available_user_custom_themes()}
        self.assertIn("fresh-theme", slugs_after)
        created.delete()
        self.assertNotIn("fresh-theme", {t.slug for t in get_available_user_custom_themes()})

    @override_settings(ROOT_URLCONF="lunastore.urls_private")
    def test_admin_change_page_renders_under_private_urlconf(self):
        superuser = User.objects.create_user(
            username="themesuperuser",
            email="themesuperuser@example.com",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(superuser)
        resp = self.client.get(reverse("admin:core_customtheme_change", args=[self.global_theme.pk]))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn(f"/themes/css/{self.global_theme.slug}/{self.global_theme.css_hash}.css", html)
        self.assertIn('<pre style="display: block; width: 100%; max-width: 100%;', html)
        self.assertIn('id="theme-cdn-config"', html)
        self.assertIn('id="theme-luna-i18n"', html)

    @override_settings(ROOT_URLCONF="lunastore.urls_private")
    def test_admin_changelist_and_inline_css_snippet(self):
        inline = CustomThemeAssetInline(CustomTheme, AdminSite())
        snippet = inline.css_snippet(None)
        self.assertIsInstance(snippet, SafeString)
        self.assertEqual(str(snippet), '<code>url("asset:&lt;ключ&gt;")</code>')

        superuser = User.objects.create_user(
            username="themesuperuserlist",
            email="themesuperuserlist@example.com",
            password="Password123!",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(superuser)
        resp = self.client.get(reverse("admin:core_customtheme_changelist"))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Пользователей: 0 | Приложений: 1", resp.content.decode("utf-8"))

    def test_resolve_active_theme_uses_cached_global_themes_without_extra_db_queries(self):
        User.objects.filter(pk=self.user.pk).update(custom_theme=self.global_theme)
        fresh_user = User.objects.get(pk=self.user.pk)
        get_available_user_custom_themes()

        request = RequestFactory().get("/")
        request.user = fresh_user
        with self.assertNumQueries(0):
            resolved = resolve_active_theme(request)

        self.assertEqual(resolved["active_custom_theme"].pk, self.global_theme.pk)
        self.assertEqual(resolved["active_theme_source"], "user_custom")
