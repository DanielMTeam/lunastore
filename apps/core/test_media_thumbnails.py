from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.core.admin import CustomThemeAdmin
from apps.core.local import set_current_request
from apps.core.media import THUMBNAIL_PRESETS, extract_spire_public_hash, spire_thumb_url
from apps.core.models import CustomTheme
from apps.core.search.service import SearchService
from apps.marketplace.admin import (
    AppCreateRequestsAdmin,
    AppEditRequestsAdmin,
    ApplicationAdmin,
)
from apps.marketplace.models import Application, Platform

User = get_user_model()

HASH_PNG = "ab" + "cd" + "1" * 60
HASH_JPG = "ef" + "01" + "2" * 60
HASH_THEME = "34" + "56" + "7" * 60
PNG_PATH = f"public/ab/cd/{HASH_PNG}.png"
JPG_PATH = f"public/ef/01/{HASH_JPG}.jpg"
THEME_PATH = f"public/34/56/{HASH_THEME}.png"


@override_settings(LUNASPIRE_URL="//spire.example.test")
class SpireThumbnailHelperTests(TestCase):
    def tearDown(self):
        set_current_request(None)

    def test_extract_spire_public_hash(self):
        self.assertEqual(extract_spire_public_hash(PNG_PATH), (HASH_PNG, "png"))
        self.assertEqual(extract_spire_public_hash("/" + JPG_PATH), (HASH_JPG, "jpg"))
        self.assertEqual(extract_spire_public_hash(f"public/ab/cd/{HASH_PNG}"), (HASH_PNG, ""))
        self.assertEqual(extract_spire_public_hash(f"public/AB/CD/{HASH_PNG.upper()}.PNG"), (HASH_PNG, "png"))
        self.assertIsNone(extract_spire_public_hash(f"PUBLIC/AB/CD/{HASH_PNG.upper()}.PNG"))
        # mismatched shards
        self.assertIsNone(extract_spire_public_hash(f"public/00/cd/{HASH_PNG}.png"))
        self.assertIsNone(extract_spire_public_hash(f"public/ab/00/{HASH_PNG}.png"))
        # non-cas paths and query/fragment
        self.assertIsNone(extract_spire_public_hash("icons/test.png"))
        self.assertIsNone(extract_spire_public_hash("cdn/icon.png"))
        self.assertIsNone(extract_spire_public_hash(f"{PNG_PATH}?v=1"))
        self.assertIsNone(extract_spire_public_hash(f"{PNG_PATH}#top"))
        self.assertIsNone(extract_spire_public_hash(""))

    def test_presets_all_use_proportional_height_zero(self):
        for name, (w, h, _ext) in THUMBNAIL_PRESETS.items():
            self.assertGreater(w, 0, msg=name)
            self.assertEqual(h, 0, msg=name)

    def test_spire_thumb_url_variants(self):
        # empty / none
        self.assertEqual(spire_thumb_url(""), "")
        self.assertEqual(spire_thumb_url(None), "")

        # raw cas paths
        self.assertEqual(
            spire_thumb_url(PNG_PATH, "icon"),
            f"//spire.example.test/img/{HASH_PNG}@96x0.png",
        )
        self.assertEqual(
            spire_thumb_url("/" + JPG_PATH, "avatar"),
            f"//spire.example.test/img/{HASH_JPG}@96x0.jpg",
        )
        # screenshots and theme previews always force jpg
        self.assertEqual(
            spire_thumb_url(PNG_PATH, "screenshot"),
            f"//spire.example.test/img/{HASH_PNG}@240x0.jpg",
        )
        self.assertEqual(
            spire_thumb_url(THEME_PATH, "theme_preview"),
            f"//spire.example.test/img/{HASH_THEME}@360x0.jpg",
        )

        # protocol-relative and full spire urls
        self.assertEqual(
            spire_thumb_url(f"//spire.example.test/{PNG_PATH}", "icon_lg"),
            f"//spire.example.test/img/{HASH_PNG}@128x0.png",
        )
        self.assertEqual(
            spire_thumb_url(f"https://spire.example.test/{JPG_PATH}", "icon_sm"),
            f"https://spire.example.test/img/{HASH_JPG}@64x0.jpg",
        )
        self.assertEqual(
            spire_thumb_url(f"http://spire.example.test/{PNG_PATH}", "avatar_sm"),
            f"http://spire.example.test/img/{HASH_PNG}@64x0.png",
        )

        # fallbacks stay untouched
        self.assertEqual(spire_thumb_url("/staticfiles/img/noavatar_64.jpg", "icon"), "/staticfiles/img/noavatar_64.jpg")
        self.assertEqual(spire_thumb_url("/media/otherdata/banner.png", "icon"), "/media/otherdata/banner.png")
        self.assertEqual(
            spire_thumb_url(f"https://other.example.test/{PNG_PATH}", "icon"),
            f"https://other.example.test/{PNG_PATH}",
        )
        self.assertEqual(
            spire_thumb_url("icons/test.png", "icon"),
            "//spire.example.test/icons/test.png",
        )
        self.assertEqual(
            spire_thumb_url("cdn/icon.png", "icon"),
            "//spire.example.test/cdn/icon.png",
        )
        self.assertEqual(
            spire_thumb_url(f"//spire.example.test/public/00/cd/{HASH_PNG}.png", "icon"),
            f"//spire.example.test/public/00/cd/{HASH_PNG}.png",
        )
        self.assertEqual(
            spire_thumb_url(f'//spire.example.test/file" onerror="alert(1)', "screenshot"),
            f'//spire.example.test/file" onerror="alert(1)',
        )

    def test_geo_spire_override(self):
        req = RequestFactory().get("/", HTTP_HOST="ru.lunastore.test")
        req.geo_domains = {"SPIRE_URL": "https://ru-spire.example.test"}
        set_current_request(req)
        self.assertEqual(
            spire_thumb_url(f"//ru-spire.example.test/{PNG_PATH}", "icon"),
            f"//ru-spire.example.test/img/{HASH_PNG}@96x0.png",
        )
        self.assertEqual(
            spire_thumb_url(PNG_PATH, "icon"),
            f"//ru-spire.example.test/img/{HASH_PNG}@96x0.png",
        )

    def test_unknown_preset_raises(self):
        with self.assertRaises(ValueError):
            spire_thumb_url(PNG_PATH, "does_not_exist")


@override_settings(
    LUNASPIRE_URL="//spire.example.test",
    MEILISEARCH_ENABLED=False,
    RATELIMIT_BACKEND="memory",
)
class SpireThumbnailIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="thumbuser",
            email="thumbuser@example.test",
            password="password123",
            avatar_path=PNG_PATH,
        )
        cls.invited = User.objects.create_user(
            username="thumbinvited",
            email="thumbinvited@example.test",
            password="password123",
            avatar_path=JPG_PATH,
            invited_by=cls.user,
        )
        cls.platform, _ = Platform.objects.get_or_create(code="winxp-thumb", defaults={"name": "Windows XP"})
        cls.app = Application.objects.create(
            user=cls.user,
            title="Thumb App",
            description="Description",
            requirements="XP",
            slogan="Slogan",
            icon_path=PNG_PATH,
            screenshots=[PNG_PATH],
        )
        cls.app.platforms.add(cls.platform)
        cls.theme = CustomTheme.objects.create(
            slug="thumb-theme",
            name="Thumb Theme",
            scope=CustomTheme.SCOPE_GLOBAL,
            is_active=True,
            preview_image_path=THEME_PATH,
            raw_css="body { color: #000; }",
        )

    def test_app_page_renders_thumbnail_src_and_full_href(self):
        resp = self.client.get(reverse("app"), {"id": self.app.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_PNG}@128x0.png"')
        self.assertContains(resp, f'href="//spire.example.test/{PNG_PATH}"')
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_PNG}@240x0.jpg"')

    def test_profile_page_renders_thumbnails(self):
        resp = self.client.get(reverse("profile"), {"id": self.user.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_PNG}@128x0.png"')
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_PNG}@96x0.png"')
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_JPG}@96x0.jpg"')

    def test_search_suggest_web_rewrites_but_service_keeps_original(self):
        original_app_url = f"//spire.example.test/{PNG_PATH}"
        original_user_url = f"//spire.example.test/{JPG_PATH}"
        service_payload = {
            "apps": [{"id": self.app.pk, "title": "Thumb App", "icon_url": original_app_url, "url": f"/app.php?id={self.app.pk}"}],
            "users": [{"id": self.invited.pk, "username": "thumbinvited", "avatar_url": original_user_url, "url": f"/profile.php?id={self.invited.pk}"}],
        }
        with patch.object(SearchService, "suggest", return_value=service_payload):
            resp = self.client.get(reverse("search"), {"mode": "suggest", "q": "thumb", "type": "all"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["apps"][0]["icon_url"], f"//spire.example.test/img/{HASH_PNG}@64x0.png")
        self.assertEqual(data["users"][0]["avatar_url"], f"//spire.example.test/img/{HASH_JPG}@64x0.jpg")

        # direct suggest keeps original urls
        direct = SearchService.suggest("Thumb App", limit=4, search_type="apps")
        self.assertEqual(direct["apps"][0]["icon_url"], original_app_url)

    def test_settings_ui_renders_theme_preview_thumbnail(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("settings_ui"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_THEME}@360x0.jpg"')

    def test_admin_helpers_render_thumbnails_and_full_links(self):
        app_stub = SimpleNamespace(
            icon_path=PNG_PATH,
            icon_url=f"//spire.example.test/{PNG_PATH}",
            screenshots=[PNG_PATH],
            screenshot_urls=[f"//spire.example.test/{PNG_PATH}"],
        )
        scr_html = ApplicationAdmin.display_screenshots(None, app_stub)
        self.assertIn(f'href="//spire.example.test/{PNG_PATH}"', scr_html)
        self.assertIn(f'src="//spire.example.test/img/{HASH_PNG}@240x0.jpg"', scr_html)

        create_icon_html = AppCreateRequestsAdmin.icon_preview(None, app_stub)
        self.assertIn(f'href="//spire.example.test/{PNG_PATH}"', create_icon_html)
        self.assertIn(f'src="//spire.example.test/img/{HASH_PNG}@96x0.png"', create_icon_html)

        edit_scr_html = AppEditRequestsAdmin.display_screenshots(None, app_stub)
        self.assertIn(f'href="//spire.example.test/{PNG_PATH}"', edit_scr_html)
        self.assertIn(f'src="//spire.example.test/img/{HASH_PNG}@240x0.jpg"', edit_scr_html)

        edit_icon_html = AppEditRequestsAdmin.icon_preview(None, app_stub)
        self.assertIn(f'href="//spire.example.test/{PNG_PATH}"', edit_icon_html)
        self.assertIn(f'src="//spire.example.test/img/{HASH_PNG}@96x0.png"', edit_icon_html)

        theme_html = CustomThemeAdmin.preview_display(None, self.theme)
        self.assertIn(f'href="//spire.example.test/{THEME_PATH}"', theme_html)
        self.assertIn(f'src="//spire.example.test/img/{HASH_THEME}@360x0.jpg"', theme_html)
