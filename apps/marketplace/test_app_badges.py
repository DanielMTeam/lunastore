"""Tests for universal LunaStore application badge endpoints (SVG & PNG)."""
import io
from unittest import mock
from xml.etree import ElementTree as ET

import requests
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from apps.core.middleware import FallbackGeoRedirectMiddleware
from apps.marketplace.models import Application
from apps.marketplace.services.badges import (
    BADGE_HEIGHT,
    ICON_MAX_TOTAL_SECONDS,
    MAX_ICON_BYTES,
    MAX_WIDTH,
    compute_badge_layout,
)
from apps.user.models import User


def _make_png_bytes(color=(255, 102, 0, 255), size=(64, 64)) -> bytes:
    img = Image.new("RGBA", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _mock_http_response(status_code=200, chunks=None, content_length=None):
    resp = mock.MagicMock()
    resp.status_code = status_code
    headers = {}
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    resp.headers = headers
    resp.iter_content.return_value = iter(chunks or [])
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


@override_settings(
    ROOT_URLCONF="lunastore.urls",
    LUNASPIRE_URL="https://spire.example.test",
    LUNASPIRE_INTERNAL_URL="",
)
class AppBadgeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("badgeowner", "badgeowner@example.test", "password")
        cls.app = Application.objects.create(
            user=cls.owner,
            title="Firefox",
            title_en="Firefox",
            title_ru="Фаерфокс",
            title_uk="Файєрфокс",
            title_be="Фаерфокс",
            title_kk="Файрфокс",
            description="Retro browser",
            icon_path="ugc/app_icons/firefox.png",
        )
        cls.no_icon_app = Application.objects.create(
            user=cls.owner,
            title="Winamp",
            title_en="Winamp",
            description="Audio player",
            icon_path="",
        )
        cls.long_app = Application.objects.create(
            user=cls.owner,
            title="Microsoft Visual C++ 2005-2019 Redistributable Package AIO Edition",
            title_en="Microsoft Visual C++ 2005-2019 Redistributable Package AIO Edition",
            description="Runtime pack",
            icon_path="",
        )
        cls.private_app = Application.objects.create(
            user=cls.owner,
            title="Secret App",
            title_en="Secret App",
            is_private=True,
        )
        cls.dmca_app = Application.objects.create(
            user=cls.owner,
            title="DMCA App",
            title_en="DMCA App",
            is_under_dmca=True,
        )
        cls.deleted_app = Application.objects.create(
            user=cls.owner,
            title="Deleted App",
            title_en="Deleted App",
        )
        cls.deleted_app.delete()

    def setUp(self):
        cache.clear()

    def test_app_badge_svg_default_with_app_icon(self):
        icon_bytes = _make_png_bytes()
        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
            mock_get.return_value = _mock_http_response(200, chunks=[icon_bytes])
            url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/svg+xml; charset=utf-8")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Cross-Origin-Resource-Policy"], "cross-origin")
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertIn("max-age=3600", response["Cache-Control"])
        self.assertEqual(
            response["Content-Security-Policy"],
            "default-src 'none'; img-src data:; style-src 'unsafe-inline'",
        )
        self.assertTrue(response["ETag"].startswith('"') and response["ETag"].endswith('"'))

        body = response.content.decode("utf-8")
        ET.fromstring(body)
        self.assertIn("GET FIREFOX ON", body)
        self.assertIn("LunaStore", body)
        self.assertEqual(body.count("data:image/png;base64,"), 1)
        self.assertNotIn("xlink:href=", body)
        self.assertNotIn("letter-spacing=", body)
        mock_get.assert_called_once()
        _, kwargs = mock_get.call_args
        self.assertFalse(kwargs["allow_redirects"])

    def test_app_badge_svg_lunastore_icon_and_aliases_skip_cdn(self):
        for icon_param in ("lunastore", "store", "logo"):
            with self.subTest(icon=icon_param):
                with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
                    url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})
                    response = self.client.get(url, {"icon": icon_param})
                self.assertEqual(response.status_code, 200)
                mock_get.assert_not_called()
                body = response.content.decode("utf-8")
                ET.fromstring(body)
                self.assertIn("GET FIREFOX ON", body)
                self.assertIn("data:image/png;base64,", body)

    def test_app_badge_fallback_when_cdn_fails_or_invalid(self):
        cases = (
            ("timeout", requests.Timeout("timed out"), None),
            ("http_500", None, _mock_http_response(500)),
            ("bad_bytes", None, _mock_http_response(200, chunks=[b"not-an-image"])),
            ("oversized_header", None, _mock_http_response(200, content_length=MAX_ICON_BYTES + 1)),
            ("oversized_stream", None, _mock_http_response(200, chunks=[b"a" * (MAX_ICON_BYTES + 1)])),
        )
        for name, side_effect, return_value in cases:
            with self.subTest(case=name):
                cache.clear()
                with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
                    if side_effect is not None:
                        mock_get.side_effect = side_effect
                    else:
                        mock_get.return_value = return_value
                    url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})
                    response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode("utf-8")
                ET.fromstring(body)
                self.assertIn("data:image/png;base64,", body)

    def test_app_badge_fallback_when_icon_path_empty(self):
        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
            url = reverse("app_badge", kwargs={"app_id": self.no_icon_app.pk, "ext": "svg"})
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        mock_get.assert_not_called()
        self.assertIn("GET WINAMP ON", response.content.decode("utf-8"))

    def test_app_badge_all_supported_languages_and_accept_language_independence(self):
        expected = {
            "en": "GET FIREFOX ON",
            "ru": "СКАЧАТЬ ФАЕРФОКС В",
            "uk": "ЗАВАНТАЖИТИ ФАЙЄРФОКС У",
            "be": "СПАМПАВАЦЬ ФАЕРФОКС У",
            "kk": "ФАЙРФОКС ЖҮКТЕУ",
        }
        url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})
        for lang, phrase in expected.items():
            with self.subTest(lang=lang):
                response = self.client.get(url, {"lang": lang, "icon": "lunastore"})
                self.assertEqual(response.status_code, 200)
                self.assertIn(phrase, response.content.decode("utf-8"))

        # Accept-Language must not change the default English badge.
        response_default = self.client.get(url, {"icon": "lunastore"}, HTTP_ACCEPT_LANGUAGE="ru-RU,ru;q=0.9")
        self.assertEqual(response_default.status_code, 200)
        self.assertIn("GET FIREFOX ON", response_default.content.decode("utf-8"))

    def test_app_badge_generic_label_and_aliases(self):
        url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})
        for label_param in ("generic", "short", "default"):
            with self.subTest(label=label_param):
                response = self.client.get(url, {"label": label_param, "icon": "lunastore"})
                self.assertEqual(response.status_code, 200)
                body = response.content.decode("utf-8")
                self.assertIn("GET IT ON", body)
                self.assertNotIn("FIREFOX", body)

        response_ru = self.client.get(url, {"label": "generic", "lang": "ru", "icon": "lunastore"})
        self.assertEqual(response_ru.status_code, 200)
        self.assertIn("СКАЧАТЬ В", response_ru.content.decode("utf-8"))

    def test_long_title_step_down_and_truncation(self):
        # Medium-long title should fit via font size step-down without ellipsis.
        medium_layout = compute_badge_layout("Mozilla Firefox ESR Portable", "en", "app")
        self.assertLessEqual(medium_layout.width, MAX_WIDTH)
        self.assertNotIn("…", medium_layout.top_text)
        self.assertIn("MOZILLA FIREFOX ESR PORTABLE", medium_layout.top_text)

        # Very long title should truncate cleanly with ellipsis inside template at MAX_WIDTH.
        url = reverse("app_badge", kwargs={"app_id": self.long_app.pk, "ext": "svg"})
        response = self.client.get(url, {"icon": "lunastore"})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        root = ET.fromstring(body)
        self.assertEqual(root.attrib["width"], str(MAX_WIDTH))
        self.assertIn("… ON", body)
        self.assertTrue(body.find("GET ") != -1)

    def test_app_badge_png_scales_and_headers(self):
        icon_bytes = _make_png_bytes()
        url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "png"})
        for scale_param, expected_scale in (("1", 1), ("2", 2), ("3", 3), ("99", 1), ("abc", 1)):
            with self.subTest(scale=scale_param):
                with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
                    mock_get.return_value = _mock_http_response(200, chunks=[icon_bytes])
                    response = self.client.get(url, {"scale": scale_param})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "image/png")
                self.assertEqual(response["Content-Security-Policy"], "default-src 'none'")
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                with Image.open(io.BytesIO(response.content)) as img:
                    self.assertEqual(img.format, "PNG")
                    self.assertEqual(img.mode, "RGBA")
                    self.assertEqual(img.height, BADGE_HEIGHT * expected_scale)

    def test_standalone_lunastore_badge_zero_queries(self):
        svg_url = reverse("lunastore_badge", kwargs={"ext": "svg"})
        png_url = reverse("lunastore_badge", kwargs={"ext": "png"})

        with self.assertNumQueries(0):
            svg_resp = self.client.get(svg_url, {"lang": "ru"})
        self.assertEqual(svg_resp.status_code, 200)
        self.assertIn("СКАЧАТЬ В", svg_resp.content.decode("utf-8"))

        with self.assertNumQueries(0):
            png_resp = self.client.get(png_url, {"scale": "2"})
        self.assertEqual(png_resp.status_code, 200)
        with Image.open(io.BytesIO(png_resp.content)) as img:
            self.assertEqual(img.height, BADGE_HEIGHT * 2)

    def test_visibility_and_http_methods(self):
        for app in (self.private_app, self.dmca_app, self.deleted_app):
            with self.subTest(app=app.title):
                url = reverse("app_badge", kwargs={"app_id": app.pk, "ext": "svg"})
                self.assertEqual(self.client.get(url).status_code, 404)

        self.assertEqual(self.client.get("/badge/app/999999999.svg").status_code, 404)
        self.assertEqual(self.client.get("/badge/app/0.svg").status_code, 404)
        self.assertEqual(self.client.get("/badge/app/9999999999999999999.svg").status_code, 404)
        self.assertEqual(self.client.get(f"/badge/app/{self.app.pk}.jpg").status_code, 404)
        self.assertEqual(self.client.head(f"/badge/app/{self.no_icon_app.pk}.svg").status_code, 200)
        self.assertEqual(self.client.head("/badge/lunastore.png").status_code, 200)
        self.assertEqual(self.client.post(f"/badge/app/{self.app.pk}.svg").status_code, 405)
        self.assertEqual(self.client.post("/badge/lunastore.png").status_code, 405)

    def test_svg_xml_escaping(self):
        evil_title = '<script>alert("x")</script> & \'test\''
        evil_app = Application.objects.create(
            user=self.owner,
            title=evil_title,
            title_en=evil_title,
        )
        url = reverse("app_badge", kwargs={"app_id": evil_app.pk, "ext": "svg"})
        response = self.client.get(url, {"icon": "lunastore"})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;SCRIPT&gt;", body)
        self.assertIn("&amp;", body)
        ET.fromstring(body)

    def test_ssrf_icon_paths_rejected_without_http_request(self):
        bad_paths = (
            "http://127.0.0.1/secret.png",
            "https://evil.example/x.png",
            "//evil.example/x.png",
            "../etc/passwd",
            "ugc/foo/../../secret.png",
            "ugc/foo@bar/icon.png",
            "ugc/foo/icon.png?token=1",
            "ugc\\icon.png",
            "%2e%2e/secret.png",
            "ugc/%2e%2e/x.png",
            "ugc/a%00.png",
        )
        for bad_path in bad_paths:
            with self.subTest(icon_path=bad_path):
                cache.clear()
                app = Application.objects.create(
                    user=self.owner,
                    title="SSRF Test",
                    title_en="SSRF Test",
                    icon_path=bad_path,
                )
                with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
                    url = reverse("app_badge", kwargs={"app_id": app.pk, "ext": "svg"})
                    response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                mock_get.assert_not_called()

    def test_etag_not_modified_and_auto_invalidation(self):
        url = reverse("app_badge", kwargs={"app_id": self.no_icon_app.pk, "ext": "svg"})
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]
        self.assertTrue(etag)

        not_modified = self.client.get(url, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified.content, b"")
        self.assertEqual(not_modified["ETag"], etag)
        self.assertEqual(not_modified["Cross-Origin-Resource-Policy"], "cross-origin")

        weak_not_modified = self.client.get(url, HTTP_IF_NONE_MATCH=f"W/{etag}")
        self.assertEqual(weak_not_modified.status_code, 304)

        # Updating app title immediately invalidates cache and ETag.
        self.no_icon_app.title_en = "Winamp Pro"
        self.no_icon_app.save(update_fields=["title_en"])
        updated = self.client.get(url)
        self.assertEqual(updated.status_code, 200)
        self.assertNotEqual(updated["ETag"], etag)
        self.assertIn("GET WINAMP PRO ON", updated.content.decode("utf-8"))

    def test_leading_punctuation_long_title_truncates_cleanly(self):
        title = "--- Super Long Application Name That Exceeds Maximum Badge Width ---"
        layout = compute_badge_layout(title, "en", "app")
        self.assertEqual(layout.width, MAX_WIDTH)
        self.assertNotEqual(layout.top_text, "GET IT ON")
        self.assertIn("… ON", layout.top_text)
        self.assertIn("SUPER LONG", layout.top_text)

    def test_decompression_bomb_and_slow_read_fallback(self):
        url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})

        # DecompressionBombError falls back to LunaStore logo with degraded Cache-Control.
        real_image_open = Image.open
        call_count = {"n": 0}

        def bomb_once(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise Image.DecompressionBombError("bomb")
            return real_image_open(*args, **kwargs)

        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get, mock.patch(
            "apps.marketplace.services.badges.Image.open",
            side_effect=bomb_once,
        ):
            mock_get.return_value = _mock_http_response(200, chunks=[_make_png_bytes()])
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "public, max-age=60")

        # Slow-read exceeding ICON_MAX_TOTAL_SECONDS aborts and falls back gracefully.
        cache.clear()
        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get, mock.patch(
            "apps.marketplace.services.badges.time.monotonic",
            side_effect=[0.0, ICON_MAX_TOTAL_SECONDS + 1.0],
        ):
            mock_get.return_value = _mock_http_response(200, chunks=[b"partial"])
            resp_slow = self.client.get(url)
        self.assertEqual(resp_slow.status_code, 200)
        self.assertEqual(resp_slow["Cache-Control"], "public, max-age=60")

    def test_degraded_fallback_uses_short_cache_control(self):
        url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})
        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
            mock_get.return_value = _mock_http_response(503)
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "public, max-age=60")

        # Second request hits the short-lived cache and still reports degraded Cache-Control.
        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
            resp2 = self.client.get(url)
        mock_get.assert_not_called()
        self.assertEqual(resp2["Cache-Control"], "public, max-age=60")

    def test_badge_rate_limit(self):
        url = reverse("lunastore_badge", kwargs={"ext": "svg"})
        with override_settings(BADGE_RATE_LIMIT=2, BADGE_RATE_WINDOW=60):
            self.assertEqual(self.client.get(url).status_code, 200)
            self.assertEqual(self.client.get(url).status_code, 200)
            limited = self.client.get(url)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited["Retry-After"], "60")
        self.assertEqual(limited["Cache-Control"], "no-store")

    def test_fallback_geo_redirect_middleware_skips_badges(self):
        factory = RequestFactory()
        middleware = FallbackGeoRedirectMiddleware(lambda req: HttpResponse("OK"))
        fake_config = mock.MagicMock(GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS=True)
        with mock.patch("apps.core.middleware.config", fake_config), mock.patch(
            "apps.core.utils.get_geo_domains",
            return_value={"BASE_URL": "ru.lunastore.app"},
        ):
            req = factory.get(f"/badge/app/{self.app.pk}.svg", HTTP_HOST="lunastore.app")
            resp = middleware(req)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"OK")
