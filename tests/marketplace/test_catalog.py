"""Consolidated marketplace catalog, home, collections, pagination, add-ons, and badge tests."""
import io
from unittest import mock
from unittest.mock import patch
from xml.etree import ElementTree as ET

import requests
from constance.test import override_config
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.db.models import Count, Prefetch
from django.http import HttpResponse
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import translation
from PIL import Image
from rest_framework.test import APIClient

from apps.core.middleware import FallbackGeoRedirectMiddleware
from apps.core.search.documents import application_is_indexable
from apps.core.search.fallback import application_matches
from apps.marketplace.models import (
    AppCreateRequests,
    Application,
    ApplicationAccess,
    Category,
    Collection,
    CollectionFavorite,
    CollectionItem,
    Distribution,
    HomeCategoryBlock,
    Review,
    get_or_create_likes_collection,
)
from apps.marketplace.serializers import CollectionSerializer
from apps.marketplace.services.badges import (
    BADGE_HEIGHT,
    ICON_MAX_TOTAL_SECONDS,
    MAX_ICON_BYTES,
    MAX_WIDTH,
    compute_badge_layout,
)
from apps.marketplace.services.home import build_rich_home_context, get_app_of_the_day, get_apps_for_category, public_apps_qs
from apps.marketplace.services.moderation import approve_app_create_request, auto_approve_request
from tests.helpers import (
    MARKETPLACE_TEST_SETTINGS,
    MarketplaceTestCase,
    make_app,
    make_category,
    make_distribution,
    make_platform,
    make_user,
)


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


class HomePageTest(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("HomeUser", "homeuser@example.com", "password123")
        cls.category = make_category("HomeCat", "Home category desc", icon="themes")
        cls.app = make_app(
            cls.user, "HomeApp", "Home description long enough",
            slogan="Home slogan", price=0, categories=(cls.category,),
        )

    def test_url_by_url(self):
        with override_config(ANALYTICS_ENABLED=False):
            resp = self.client.get("/index.php")
        self.assertEqual(resp.status_code, 200)

    def test_rich_home_default(self):
        with override_config(ANALYTICS_ENABLED=False):
            resp = self.client.get(reverse("index"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "index_rich.html")
        self.assertContains(resp, "HomeApp")

    def test_compact_home_via_cookie(self):
        self.client.cookies["home_layout"] = "compact"
        with override_config(ANALYTICS_ENABLED=False):
            resp = self.client.get(reverse("index"))
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "index.html")

    def test_user_home_layout_overrides_cookie(self):
        self.user.home_layout = "compact"
        self.user.save(update_fields=["home_layout"])
        self.client.force_login(self.user)
        self.client.cookies["home_layout"] = "rich"
        with override_config(ANALYTICS_ENABLED=False):
            resp = self.client.get(reverse("index"))
        self.assertTemplateUsed(resp, "index.html")

    def test_editor_choice_hidden_for_zero_or_missing_category(self):
        for category_id in (0, 999999):
            with self.subTest(category_id=category_id), override_config(
                ANALYTICS_ENABLED=False,
                HOME_EDITOR_CHOICE_CATEGORY_ID=category_id,
                HOME_APP_OF_THE_DAY_ID=0,
            ):
                resp = self.client.get(reverse("index"))
                self.assertIsNone(resp.context["editor_choice"])

    def test_home_category_block(self):
        HomeCategoryBlock.objects.create(category=self.category, sort_order=1, is_enabled=True, apps_limit=4)
        with override_config(
            ANALYTICS_ENABLED=False,
            HOME_EDITOR_CHOICE_CATEGORY_ID=0,
            HOME_APP_OF_THE_DAY_ID=0,
        ):
            resp = self.client.get(reverse("index"))
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(len(resp.context["category_blocks"]), 1)
        self.assertContains(resp, "HomeCat")

    def test_store_listing_top(self):
        with override_config(ANALYTICS_ENABLED=False):
            resp = self.client.get(reverse("store_listing") + "?show=top")
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "store_listing.html")

    def test_store_listing_rejects_xss_show(self):
        with override_config(ANALYTICS_ENABLED=False):
            resp = self.client.get(reverse("store_listing") + "?show=top'-alert(1)-'")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["show"], "top")
        self.assertNotContains(resp, "alert(1)")

    def test_soft_deleted_category_block_hidden(self):
        deleted_cat = make_category("GoneCat", "x")
        HomeCategoryBlock.objects.create(category=deleted_cat, sort_order=0, is_enabled=True, apps_limit=4)
        deleted_cat.delete()
        with override_config(
            ANALYTICS_ENABLED=False,
            HOME_EDITOR_CHOICE_CATEGORY_ID=0,
            HOME_APP_OF_THE_DAY_ID=0,
        ):
            resp = self.client.get(reverse("index"))
        names = [b["category"].name for b in resp.context["category_blocks"]]
        self.assertNotIn("GoneCat", names)

    def test_web_category_filters_by_platform(self):
        xp = make_platform("windows_xp", "Windows XP")
        self.app.platforms.add(xp)
        response = self.client.get(reverse("category"), {"id": self.category.pk, "platform": "windows_7"})
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "HomeApp")
        response = self.client.get(reverse("category"), {"id": self.category.pk, "platform": "windows_xp"})
        self.assertContains(response, "HomeApp")


class HomeLayoutSettingsTest(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("UiUser", "uiuser@example.com", "password123")

    def test_settings_ui_requires_login(self):
        resp = self.client.get(reverse("settings_ui"))
        self.assertEqual(resp.status_code, 302)

    def test_settings_ui_post_saves_layout(self):
        self.client.force_login(self.user)
        resp = self.client.post(reverse("settings_ui"), {"home_view": "compact"})
        self.assertEqual(resp.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.home_layout, "compact")
        self.assertEqual(resp.cookies["home_layout"].value, "compact")

    def test_settings_ui_rejects_invalid(self):
        self.client.force_login(self.user)
        resp = self.client.post(reverse("settings_ui"), {"home_view": "weird"})
        self.assertEqual(resp.status_code, 302)
        self.user.refresh_from_db()
        self.assertEqual(self.user.home_layout, "rich")


class HomeServiceTest(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("SvcUser", "svcuser@example.com", "password123")
        cls.category = make_category("SvcCat", "d")
        cls.app = make_app(cls.user, "SvcApp", "desc", slogan="slogan", categories=(cls.category,))

    @override_config(HOME_APP_OF_THE_DAY_ID=0, ANALYTICS_ENABLED=False)
    def test_app_of_the_day_fallback(self):
        second_app = make_app(self.user, "SvcAppTwo", "desc", slogan="slogan", categories=(self.category,))
        with patch("apps.analytics.services.get_app_of_the_day_id", return_value=None):
            app = get_app_of_the_day()
        self.assertIsNotNone(app)
        self.assertIn(app.pk, {self.app.pk, second_app.pk})

    @override_config(HOME_APP_OF_THE_DAY_ID=0, ANALYTICS_ENABLED=False)
    def test_app_of_the_day_from_analytics(self):
        with patch("apps.analytics.services.get_app_of_the_day_id", return_value=self.app.pk):
            app = get_app_of_the_day()
        self.assertEqual(app.pk, self.app.pk)

    def test_apps_for_category_filters_popular_by_membership(self):
        other = make_category("OtherCat", "o")
        other_app = make_app(self.user, "OtherApp", "desc", slogan="slogan", categories=(other,))
        with patch(
            "apps.analytics.services.get_popular_apps",
            return_value=[
                {"app_id": other_app.pk, "count": 99},
                {"app_id": self.app.pk, "count": 10},
            ],
        ):
            apps = get_apps_for_category(self.category, limit=4)
        self.assertEqual([a.pk for a in apps], [self.app.pk])

    def test_build_rich_home_context_queries_popular_apps_once(self):
        other_cat = make_category("OtherHomeCat", "o")
        HomeCategoryBlock.objects.create(category=self.category, sort_order=1, is_enabled=True, apps_limit=4)
        HomeCategoryBlock.objects.create(category=other_cat, sort_order=2, is_enabled=True, apps_limit=4)
        request = RequestFactory().get("/index.php")

        with override_config(
            ANALYTICS_ENABLED=False,
            HOME_EDITOR_CHOICE_CATEGORY_ID=self.category.pk,
            HOME_APP_OF_THE_DAY_ID=self.app.pk,
        ), patch(
            "apps.analytics.services.get_popular_apps",
            return_value=[{"app_id": self.app.pk, "count": 10}],
        ) as mock_popular:
            ctx = build_rich_home_context(request)

        self.assertEqual(mock_popular.call_count, 1)
        self.assertIsNotNone(ctx["editor_choice"])
        self.assertGreaterEqual(len(ctx["category_blocks"]), 1)


class ProxyDownloadTest(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("TestProxyUser", password="password123")
        xp = make_platform("windows_xp", "Windows XP")
        cls.application = make_app(cls.user, "Test App Name", "Proxy testing", platforms=(xp,))
        cls.distribution = make_distribution(
            cls.application, xp, version="1.0.4",
            url="https://cloud.example.com/v1/files/download?id=123&token=abc#file.zip",
            changelog="Test proxy",
        )

    @override_config(ENABLE_DISTRIBUTION_PROXY=True)
    def test_proxy_headers(self):
        url = reverse("download_action", kwargs={"dist_pk": self.distribution.pk})
        resp = self.client.get(f"{url}?proxy=1")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["X-Accel-Redirect"], f"/_px/{self.distribution.url}")
        self.assertIn('filename="Test_App_Name_1.0.4.zip"', resp["Content-Disposition"])


class CollectionModelTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("ColUser", "coluser@example.com")
        cls.app = make_app(cls.user, "ColApp", "Desc", slogan="Slogan", price=0)
        cls.collection = Collection.objects.create(owner=cls.user, title="My Collection", description="Desc", is_public=True)
        CollectionItem.objects.create(collection=cls.collection, application=cls.app)

    def test_unique_item(self):
        with self.assertRaises(IntegrityError):
            CollectionItem.objects.create(collection=self.collection, application=self.app)

    def test_likes_collection_once(self):
        a = get_or_create_likes_collection(self.user)
        b = get_or_create_likes_collection(self.user)
        self.assertEqual(a.id, b.id)
        self.assertTrue(a.is_system)


class CollectionPageTest(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("ColPageUser", "colpage@example.com", "password123")
        cls.other = make_user("ColPageOther", "colpageother@example.com", "password123")
        cls.app = make_app(cls.user, "PageApp", "Desc", slogan="Slogan", price=0)
        cls.public_col = Collection.objects.create(owner=cls.user, title="Public Col", description="Public", is_public=True)
        cls.private_col = Collection.objects.create(owner=cls.user, title="Private Col", description="Private", is_public=False)

    def test_guest_list_redirects(self):
        self.assertEqual(self.client.get("/collections.php").status_code, 302)

    def test_list_and_public_view(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get("/collections.php").status_code, 200)
        self.assertEqual(self.client.get(f"/collections.php?page=view&id={self.public_col.id}").status_code, 200)

    def test_view_private_forbidden(self):
        self.client.force_login(self.other)
        resp = self.client.get(f"/collections.php?page=view&id={self.private_col.id}")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp.url, "/collections.php")

    def test_add_app(self):
        self.client.force_login(self.user)
        resp = self.client.post(
            f"/collections.php?act=add&appid={self.app.id}",
            {"collection_ids": self.public_col.id, "appid": self.app.id},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(CollectionItem.objects.filter(collection=self.public_col, application=self.app).exists())

    def test_favorite_toggle(self):
        self.client.force_login(self.other)
        resp = self.client.get(f"/collections.php?act=favorite&id={self.public_col.id}")
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(CollectionFavorite.objects.filter(user=self.other, collection=self.public_col).exists())

    def test_delete_collection(self):
        self.client.force_login(self.user)
        col = Collection.objects.create(owner=self.user, title="ToDelete", is_public=True)
        resp = self.client.post(f"/collections.php?page=delete&id={col.id}")
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Collection.objects.filter(id=col.id).exists())

    def test_collection_stats_view(self):
        self.client.force_login(self.user)
        resp = self.client.get(f"/collections.php?page=stats&id={self.public_col.id}")
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "collections_stats.html")

    def test_create_and_edit_collection_preserves_english_fields(self):
        self.client.force_login(self.user)
        with translation.override("en"):
            create_resp = self.client.post(
                "/collections.php?page=create",
                {
                    "title_ru": "Русское название",
                    "description_ru": "Русское описание",
                    "title_en": "English Title",
                    "description_en": "English Description",
                    "is_public": "on",
                },
            )
            self.assertEqual(create_resp.status_code, 302)
            col = Collection.objects.filter(owner=self.user, title_ru="Русское название").first()
            self.assertIsNotNone(col)
            self.assertEqual(col.title_en, "English Title")
            self.assertEqual(col.description_ru, "Русское описание")
            self.assertEqual(col.description_en, "English Description")

            edit_resp = self.client.post(
                f"/collections.php?page=edit&id={col.id}",
                {
                    "title_ru": "Русское название 2",
                    "description_ru": "Русское описание 2",
                    "title_en": "Updated English Title",
                    "description_en": "Updated English Description",
                    "is_public": "on",
                },
            )
            self.assertEqual(edit_resp.status_code, 302)
            col.refresh_from_db()
            self.assertEqual(col.title_ru, "Русское название 2")
            self.assertEqual(col.description_ru, "Русское описание 2")
            self.assertEqual(col.title_en, "Updated English Title")
            self.assertEqual(col.description_en, "Updated English Description")

        with translation.override("uk"):
            edit_uk_resp = self.client.post(
                f"/collections.php?page=edit&id={col.id}",
                {
                    "title_ru": "Русское название 3",
                    "description_ru": "Русское описание 3",
                    "title_en": "Still English Title",
                    "description_en": "Still English Description",
                    "title_uk": "Українська назва",
                    "description_uk": "Український опис",
                    "is_public": "on",
                },
            )
            self.assertEqual(edit_uk_resp.status_code, 302)
            col.refresh_from_db()
            self.assertEqual(col.title_uk, "Українська назва")
            self.assertEqual(col.description_uk, "Український опис")
            self.assertEqual(col.title_en, "Still English Title")
            self.assertEqual(col.description_en, "Still English Description")


class AppStatsViewTest(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("StatsOwner", "statsowner@example.com", "password123")
        cls.other_user = make_user("StatsOther", "statsother@example.com", "password123")
        cls.app = make_app(cls.owner, "StatsApp", "App for stats", slogan="Slogan stats", price=0)

    def test_app_stats_access_control(self):
        url = f"/app_stats.php/{self.app.pk}/"
        self.assertEqual(self.client.get(url).status_code, 302)

        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(url).status_code, 403)

        self.client.force_login(self.owner)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "admin_app_stats.html")
        self.assertTemplateUsed(resp, "includes/xp_chart.html")
        self.assertIn("stats", resp.context)


class ViewModeSloganTest(MarketplaceTestCase):
    @classmethod
    @patch("apps.core.search.service.SearchService.index_application")
    @patch("apps.core.search.service.SearchService.index_user")
    def setUpTestData(cls, mock_index_user, mock_index_app):
        cls.user = make_user("SloganUser", "slogan@example.com", "password123")
        cls.category = make_category("Tools", "Tools category")
        cls.slogan_65 = "A freeware task manager and system monitor for Microsoft Windows."
        cls.app = make_app(
            cls.user, "Process Explorer", "Process Explorer desc",
            slogan=cls.slogan_65, price=0, categories=(cls.category,),
        )

    def test_view_mode_slogan_truncation(self):
        truncated = "A freeware task manager and system monitor f…"
        urls = [
            f"/category.php?id={self.category.id}",
            "/search.php",
            "/store.php?show=new",
        ]
        for base_url in urls:
            with self.subTest(url=base_url, view="tiles"):
                resp = self.client.get(f"{base_url}{'&' if '?' in base_url else '?'}view=tiles")
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, truncated)
            with self.subTest(url=base_url, view="list"):
                resp = self.client.get(f"{base_url}{'&' if '?' in base_url else '?'}view=list")
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, self.slogan_65)
                self.assertNotContains(resp, truncated)

    @patch("apps.core.search.service.SearchService.index_application")
    def test_long_slogan_in_list_view_truncated_at_85(self, _mock_idx):
        long_slogan = "A" * 120
        self.app.slogan = long_slogan
        self.app.save(update_fields=["slogan"])
        try:
            resp = self.client.get(f"/category.php?id={self.category.id}&view=list")
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "A" * 84 + "…")
            self.assertNotContains(resp, long_slogan + "</p>")
        finally:
            self.app.slogan = self.slogan_65
            self.app.save(update_fields=["slogan"])


class RatingAndCollectionOptimizationTests(TestCase):
    @classmethod
    @patch("apps.core.search.service.SearchService.index_application")
    @patch("apps.core.search.service.SearchService.index_user")
    def setUpTestData(cls, mock_index_user, mock_index_app):
        cls.user1 = make_user("rater1", "r1@example.com", "password123")
        cls.user2 = make_user("rater2", "r2@example.com", "password123")
        cls.app = make_app(cls.user1, "RatedApp", "Rated app description", price=0)

    def test_rating_cache_updates_on_review_save_and_delete(self):
        self.assertEqual((self.app.rating_cache, self.app.reviews_count, self.app.avg_rating), (0.0, 0, 0.0))

        r1 = Review.objects.create(application=self.app, user=self.user1, rating=4)
        self.app.refresh_from_db()
        self.assertEqual((self.app.rating_cache, self.app.reviews_count, self.app.avg_rating), (4.0, 1, 4.0))

        r2 = Review.objects.create(application=self.app, user=self.user2, rating=5)
        self.app.refresh_from_db()
        self.assertEqual((self.app.rating_cache, self.app.reviews_count, self.app.avg_rating), (4.5, 2, 4.5))

        r2.delete()
        self.app.refresh_from_db()
        self.assertEqual((self.app.rating_cache, self.app.reviews_count, self.app.avg_rating), (4.0, 1, 4.0))

        r1.delete()
        self.app.refresh_from_db()
        self.assertEqual((self.app.rating_cache, self.app.reviews_count, self.app.avg_rating), (0.0, 0, 0.0))

    def test_avg_rating_queries_count_is_zero(self):
        Review.objects.create(application=self.app, user=self.user1, rating=5)
        app = Application.objects.get(pk=self.app.pk)
        with self.assertNumQueries(0):
            val = app.avg_rating
            star = app.star_class
        self.assertEqual(val, 5.0)
        self.assertEqual(star, "r5")

    def test_collection_mosaic_icons_uses_prefetched_items(self):
        col = Collection.objects.create(owner=self.user1, title="TestCol")
        CollectionItem.objects.create(collection=col, application=self.app)
        prefetched_col = Collection.objects.prefetch_related(
            Prefetch("items", queryset=CollectionItem.objects.select_related("application"))
        ).get(pk=col.pk)
        with self.assertNumQueries(0):
            icons = prefetched_col.mosaic_icons(4)
        self.assertEqual(len(icons), 4)

    def test_collection_serializer_uses_annotated_items_count(self):
        col = Collection.objects.create(owner=self.user1, title="TestSerializerCol")
        CollectionItem.objects.create(collection=col, application=self.app)
        annotated_col = Collection.objects.select_related("owner").prefetch_related(
            Prefetch("items", queryset=CollectionItem.objects.select_related("application"))
        ).annotate(items_count=Count("items")).get(pk=col.pk)
        serializer = CollectionSerializer(annotated_col)
        with self.assertNumQueries(0):
            count = serializer.data["items_count"]
        self.assertEqual(count, 1)


class CatalogPaginationAndAutoloadTests(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("cat_user", "cat_user@example.test")
        cls.xp = make_platform("windows_xp", "Windows XP")
        cls.category = make_category("Bulk Cat", "Many apps")
        cls.parent_app = make_app(cls.user, "Addon Host", "Host", platforms=(cls.xp,), has_addons=True)

        Application.objects.bulk_create([
            Application(user=cls.user, title=f"Bulk App {idx:02d}", description=f"Desc {idx}", slogan=f"Slogan {idx}")
            for idx in range(60)
        ])
        bulk_ids = list(Application.objects.filter(title__startswith="Bulk App ").values_list("pk", flat=True))
        Application.platforms.through.objects.bulk_create([
            Application.platforms.through(application_id=app_id, platform_id=cls.xp.pk) for app_id in bulk_ids
        ])
        Application.categories.through.objects.bulk_create([
            Application.categories.through(application_id=app_id, category_id=cls.category.pk) for app_id in bulk_ids
        ])

        Application.objects.bulk_create([
            Application(user=cls.user, parent_app=cls.parent_app, title=f"Host Addon {idx:02d}", description="Addon desc")
            for idx in range(15)
        ])

    def test_category_per_page_options_and_partial_json(self):
        url = reverse("category")
        r_default = self.client.get(f"{url}?id={self.category.pk}")
        self.assertEqual(len(r_default.context["page_obj"]), 10)
        self.assertEqual(r_default.context["per_page"], "10")
        self.assertContains(r_default, "catalog_show_all_link")

        self.assertEqual(len(self.client.get(f"{url}?id={self.category.pk}&per_page=50").context["page_obj"]), 50)
        self.assertEqual(len(self.client.get(f"{url}?id={self.category.pk}&per_page=100").context["page_obj"]), 60)

        r_all = self.client.get(f"{url}?id={self.category.pk}&per_page=all")
        self.assertEqual(len(r_all.context["page_obj"]), 60)
        self.assertEqual(r_all.context["per_page"], "all")

        r_invalid = self.client.get(f"{url}?id={self.category.pk}&per_page=999")
        self.assertEqual(len(r_invalid.context["page_obj"]), 10)
        self.assertEqual(r_invalid.context["per_page"], "10")

        r_partial = self.client.get(f"{url}?id={self.category.pk}&page=2&partial=1")
        self.assertEqual(r_partial.status_code, 200)
        data = r_partial.json()
        self.assertTrue(data["has_next"])
        self.assertEqual(data["next_page"], 3)
        self.assertEqual(data["page"], 2)
        self.assertIn("card", data["html"])

    def test_store_listing_new_allows_more_than_50_items(self):
        url = reverse("store_listing")
        for per_page in ("100", "all"):
            with self.subTest(per_page=per_page):
                resp = self.client.get(f"{url}?show=new&per_page={per_page}")
                self.assertEqual(resp.status_code, 200)
                self.assertGreater(len(resp.context["page_obj"]), 50)

    def test_search_per_page_and_partial_json(self):
        url = reverse("search")
        r_default = self.client.get(url)
        self.assertEqual(len(r_default.context["results"]), 10)
        self.assertNotContains(r_default, "catalog_show_all_link")
        self.assertContains(r_default, 'data-autoload-enabled="0"')

        self.client.force_login(self.user)
        self.assertContains(self.client.get(url), 'data-autoload-enabled="0"')
        self.client.logout()

        r_all = self.client.get(f"{url}?per_page=all")
        self.assertEqual(len(r_all.context["results"]), 10)
        self.assertEqual(r_all.context["per_page"], "10")
        self.assertEqual(len(self.client.get(f"{url}?per_page=50").context["results"]), 50)

        r_partial = self.client.get(f"{url}?page=2&partial=1")
        self.assertEqual(r_partial.status_code, 200)
        data = r_partial.json()
        self.assertIn("card", data["html"])
        self.assertTrue(data["has_next"])

    def test_addons_per_page_and_partial_json(self):
        url = reverse("app_addons")
        self.assertEqual(len(self.client.get(f"{url}?id={self.parent_app.pk}").context["page_obj"]), 10)
        self.assertEqual(len(self.client.get(f"{url}?id={self.parent_app.pk}&per_page=all").context["page_obj"]), 15)

        r_partial = self.client.get(f"{url}?id={self.parent_app.pk}&page=2&partial=1")
        self.assertEqual(r_partial.status_code, 200)
        data = r_partial.json()
        self.assertFalse(data["has_next"])
        self.assertIsNone(data["next_page"])
        self.assertIn("Host Addon", data["html"])

    def test_single_page_category_hides_pagination_section(self):
        small_cat = make_category("Tiny Cat", "One app")
        make_app(self.user, "Only One App", "Single item", platforms=(self.xp,), categories=(small_cat,))
        resp = self.client.get(f"{reverse('category')}?id={small_cat.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Only One App")
        self.assertNotContains(resp, "catalog-autoload-bar")
        self.assertNotContains(resp, "catalog-paginator")

    def test_catalog_autoload_setting_in_settings_ui(self):
        self.client.force_login(self.user)
        settings_url = reverse("settings_ui")
        category_url = f"{reverse('category')}?id={self.category.pk}"

        get_resp = self.client.get(settings_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'name="catalog_autoload"')

        self.assertEqual(self.client.post(settings_url, {"action": "catalog"}).status_code, 302)
        self.user.refresh_from_db()
        self.assertFalse(self.user.catalog_autoload)
        cat_off = self.client.get(category_url)
        self.assertContains(cat_off, 'data-autoload-enabled="0"')

        self.assertEqual(self.client.post(settings_url, {"action": "catalog", "catalog_autoload": "1"}).status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.catalog_autoload)
        cat_on = self.client.get(category_url)
        self.assertContains(cat_on, 'data-autoload-enabled="1"')


class ApplicationAddonsTests(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("addon_owner", developer=True)
        cls.editor = make_user("addon_editor", developer=True)
        cls.other = make_user("addon_other", developer=True)
        cls.trusted = make_user("addon_trusted", developer=True, is_trusted=True)
        cls.xp = make_platform("windows_xp", "Windows XP")
        cls.win7 = make_platform("windows_7", "Windows 7")
        cls.category = make_category("Media", "Media apps")

        cls.parent_app = make_app(
            cls.owner, "Windows Media Player", "Classic player",
            slogan="Player with skins", has_addons=True,
            platforms=(cls.xp,), categories=(cls.category,),
        )
        cls.addon = make_app(
            cls.other, "Luna Dark Skin", "Custom skin for WMP",
            slogan="Dark skin", parent_app=cls.parent_app, has_addons=True,
            platforms=(cls.xp,), categories=(cls.category,),
        )
        cls.addon_win7 = make_app(
            cls.other, "Aero Skin", "Skin for Win7",
            slogan="Aero theme", parent_app=cls.parent_app, platforms=(cls.win7,),
        )
        cls.plain_app = make_app(cls.owner, "Plain App", "No addons enabled", has_addons=False, platforms=(cls.xp,))
        cls.private_parent = make_app(
            cls.owner, "Private Host", "Private parent app",
            is_private=True, has_addons=True, platforms=(cls.xp,),
        )
        cls.private_addon = make_app(
            cls.owner, "Private Skin", "Addon of private app",
            parent_app=cls.private_parent, platforms=(cls.xp,),
        )

    def test_model_validation_and_forced_has_addons_false(self):
        self.addon.refresh_from_db()
        self.assertFalse(self.addon.has_addons)

        self.parent_app.parent_app = self.parent_app
        with self.assertRaises(ValidationError):
            self.parent_app.clean()
        self.parent_app.parent_app = None

        nested = Application(user=self.owner, parent_app=self.addon, title="Nested Skin", description="Bad")
        with self.assertRaises(ValidationError):
            nested.clean()

    def test_addons_excluded_from_catalog_home_and_search(self):
        self.assertFalse(application_is_indexable(self.addon))
        self.assertNotIn(self.addon, public_apps_qs())
        self.assertNotIn(self.addon, application_matches("Luna"))

        for url in (
            f"{reverse('category')}?id={self.category.pk}",
            f"{reverse('store_listing')}?show=new",
        ):
            resp = self.client.get(url)
            self.assertContains(resp, "Windows Media Player")
            self.assertNotContains(resp, "Luna Dark Skin")

        self.assertNotContains(self.client.get(f"{reverse('search')}?q=Luna"), "Luna Dark Skin")

    def test_addons_page_filters_and_404_when_disabled(self):
        resp = self.client.get(f"{reverse('app_addons')}?id={self.parent_app.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Luna Dark Skin")
        self.assertContains(resp, "Aero Skin")

        addon_resp = self.client.get(f"{reverse('app')}?id={self.addon.pk}")
        self.assertEqual(addon_resp.status_code, 200)
        self.assertEqual(addon_resp.context["parent_app"], self.parent_app)
        self.assertContains(addon_resp, reverse("app_addons"))

        parent_resp = self.client.get(f"{reverse('app')}?id={self.parent_app.pk}")
        self.assertIsNone(parent_resp.context["parent_app"])

        search_resp = self.client.get(f"{reverse('app_addons')}?id={self.parent_app.pk}&q=Dark")
        self.assertContains(search_resp, "Luna Dark Skin")
        self.assertNotContains(search_resp, "Aero Skin")

        platform_resp = self.client.get(f"{reverse('app_addons')}?id={self.parent_app.pk}&platform=windows_7")
        self.assertContains(platform_resp, "Aero Skin")
        self.assertNotContains(platform_resp, "Luna Dark Skin")

        self.assertEqual(self.client.get(f"{reverse('app_addons')}?id={self.plain_app.pk}").status_code, 404)

    def test_create_and_approve_addon_request_including_trusted(self):
        req = AppCreateRequests.objects.create(
            user=self.other, parent_app=self.parent_app, title="Retro Skin",
            description="Retro WMP skin", has_addons=True,
        )
        req.platforms.add(self.xp)
        created = approve_app_create_request(req, actor=self.owner)
        self.assertIsNotNone(created)
        self.assertEqual(created.parent_app_id, self.parent_app.pk)
        self.assertFalse(created.has_addons)

        trusted_req = AppCreateRequests.objects.create(
            user=self.trusted, parent_app=self.parent_app,
            title="Trusted Skin", description="Auto-approved skin",
        )
        trusted_req.platforms.add(self.xp)
        auto_created = auto_approve_request(trusted_req)
        self.assertIsNotNone(auto_created)
        self.assertEqual(auto_created.parent_app_id, self.parent_app.pk)

    def test_app_add_view_accepts_parent_and_rejects_disabled_parent(self):
        self.client.force_login(self.other)
        url = reverse("app_add")
        self.assertEqual(self.client.get(f"{url}?parent={self.plain_app.pk}").status_code, 404)
        self.assertEqual(self.client.get(f"{url}?parent={self.private_parent.pk}").status_code, 403)

        resp = self.client.get(f"{url}?parent={self.parent_app.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "addon_add.html")
        self.assertEqual(resp.context["parent_app"].pk, self.parent_app.pk)
        self.assertNotIn("has_addons", resp.context["form"].fields)
        self.assertEqual(resp.context["form"].initial["requirements_ru"], self.parent_app.title)

        regular_resp = self.client.get(url)
        self.assertEqual(regular_resp.status_code, 200)
        self.assertTemplateUsed(regular_resp, "app_add.html")

    def test_edit_app_info_has_addons_permissions(self):
        ApplicationAccess.objects.create(
            application=self.plain_app, user=self.editor,
            role=ApplicationAccess.Role.EDITOR, granted_by=self.owner,
        )
        self.client.force_login(self.editor)
        editor_resp = self.client.get(reverse("edit_app_info", kwargs={"pk": self.plain_app.pk}))
        self.assertEqual(editor_resp.status_code, 200)
        self.assertNotIn("has_addons", editor_resp.context["form"].fields)

        self.client.force_login(self.owner)
        owner_resp = self.client.get(reverse("edit_app_info", kwargs={"pk": self.plain_app.pk}))
        self.assertEqual(owner_resp.status_code, 200)
        self.assertIn("has_addons", owner_resp.context["form"].fields)

        post_resp = self.client.post(
            reverse("edit_app_info", kwargs={"pk": self.plain_app.pk}),
            {
                "title_ru": self.plain_app.title,
                "description_ru": self.plain_app.description,
                "platforms": [self.xp.pk],
                "price": 0,
                "has_addons": "on",
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        self.plain_app.refresh_from_db()
        self.assertTrue(self.plain_app.has_addons)

    @override_settings(ROOT_URLCONF="lunastore.urls_api")
    def test_v3_addons_endpoint_and_fields(self):
        api_client = APIClient()
        app_detail = api_client.get(f"/v3/apps/{self.parent_app.pk}/")
        self.assertEqual(app_detail.status_code, 200)
        self.assertTrue(app_detail.data["has_addons"])
        self.assertIsNone(app_detail.data["parent_app_id"])

        addons_resp = api_client.get(f"/v3/apps/{self.parent_app.pk}/addons/")
        self.assertEqual(addons_resp.status_code, 200)
        self.assertEqual({item["title"] for item in addons_resp.data["results"]}, {"Luna Dark Skin", "Aero Skin"})

    def test_addons_filtered_sidebar_count_and_download_sort_normalization(self):
        resp = self.client.get(f"{reverse('app_addons')}?id={self.parent_app.pk}&q=nomatch")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["count"], 0)
        self.assertEqual(resp.context["app_addons_count"], 2)

        dl_resp = self.client.get(f"{reverse('download')}?id={self.parent_app.pk}&sort=bad&order=evil")
        self.assertEqual(dl_resp.status_code, 200)
        self.assertEqual(dl_resp.context["current_sort"], "version")
        self.assertEqual(dl_resp.context["current_order"], "asc")
        self.assertIn("sort=version&order=asc", dl_resp.context["toggle_lang_url"])

    def test_parent_visibility_guards_web(self):
        self.assertEqual(self.client.get(f"{reverse('app')}?id={self.private_addon.pk}").status_code, 403)
        self.assertEqual(self.client.get(f"{reverse('app_addons')}?id={self.private_parent.pk}").status_code, 403)

        priv_dist = make_distribution(
            self.private_addon, self.xp, url="https://example.test/private-skin.zip", changelog="Private skin",
        )
        dmca_parent = make_app(self.owner, "DMCA Host", "DMCA parent", is_under_dmca=True, has_addons=True, platforms=(self.xp,))
        dmca_addon = make_app(self.owner, "DMCA Skin", "Addon of DMCA app", parent_app=dmca_parent, platforms=(self.xp,))
        dmca_dist = make_distribution(dmca_addon, self.xp, url="https://example.test/dmca-skin.zip", changelog="DMCA skin")

        deleted_parent = make_app(self.owner, "Deleted Host", "Deleted parent", has_addons=True, platforms=(self.xp,))
        deleted_addon = make_app(self.owner, "Orphan Skin", "Addon of deleted parent", parent_app=deleted_parent, platforms=(self.xp,))
        deleted_dist = make_distribution(deleted_addon, self.xp, url="https://example.test/deleted-skin.zip", changelog="Deleted skin")
        # Soft-delete parent without cascading to simulate stale/partial deletion state.
        Application.objects.filter(pk=deleted_parent.pk).update(deleted=dmca_parent.published)

        self.assertEqual(self.client.get(reverse("download_action", kwargs={"dist_pk": priv_dist.pk})).status_code, 403)
        self.assertEqual(self.client.get(reverse("download_action", kwargs={"dist_pk": dmca_dist.pk})).status_code, 404)
        self.assertEqual(self.client.get(reverse("download_action", kwargs={"dist_pk": deleted_dist.pk})).status_code, 404)
        self.assertEqual(self.client.get(f"{reverse('app_addons')}?id={dmca_parent.pk}").status_code, 404)

        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"{reverse('report_app')}?id={self.private_addon.pk}").status_code, 403)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(f"{reverse('app')}?id={self.private_addon.pk}").status_code, 200)
        owner_addons_resp = self.client.get(f"{reverse('app_addons')}?id={self.private_parent.pk}")
        self.assertEqual(owner_addons_resp.status_code, 200)
        self.assertContains(owner_addons_resp, "Private Skin")

    @override_settings(ROOT_URLCONF="lunastore.urls_api")
    def test_parent_visibility_guards_api_v2_and_v3(self):
        priv_dist = make_distribution(
            self.private_addon, self.xp, url="https://example.test/private-skin.zip", changelog="Private skin",
        )
        api_client = APIClient()

        self.assertEqual(api_client.get(f"/v3/apps/{self.private_addon.pk}/").status_code, 404)
        self.assertEqual(api_client.get(f"/v3/apps/{self.private_addon.pk}/distributions/").status_code, 404)
        self.assertEqual(api_client.get(f"/v3/distributions/{priv_dist.pk}/download/").status_code, 404)
        v3_dists = api_client.get("/v3/distributions/")
        self.assertEqual(v3_dists.status_code, 200)
        self.assertNotIn(priv_dist.pk, [item["id"] for item in v3_dists.data["results"]])

        self.assertEqual(api_client.get(f"/v2/marketplace/{self.private_addon.pk}/").status_code, 404)
        self.assertEqual(api_client.get(f"/v2/distribution/by_app/?app_id={self.private_addon.pk}").status_code, 403)

        api_client.force_authenticate(user=self.owner)
        self.assertEqual(api_client.get(f"/v2/distribution/by_app/?app_id={self.private_addon.pk}").status_code, 200)
        owner_v3_addons = api_client.get(f"/v3/apps/{self.private_parent.pk}/addons/")
        self.assertEqual(owner_v3_addons.status_code, 200)
        self.assertEqual({item["title"] for item in owner_v3_addons.data["results"]}, {"Private Skin"})


@override_settings(
    ROOT_URLCONF=MARKETPLACE_TEST_SETTINGS["ROOT_URLCONF"],
    LUNASPIRE_URL="https://spire.example.test",
    LUNASPIRE_INTERNAL_URL="",
)
class AppBadgeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("badgeowner", "badgeowner@example.test", "password")
        cls.app = make_app(
            cls.owner, "Firefox", "Retro browser",
            title_en="Firefox", title_ru="Фаерфокс", title_uk="Файєрфокс",
            title_be="Фаерфокс", title_kk="Файрфокс",
            icon_path="ugc/app_icons/firefox.png",
        )
        cls.no_icon_app = make_app(cls.owner, "Winamp", "Audio player", title_en="Winamp", icon_path="")
        cls.long_app = make_app(
            cls.owner,
            "Microsoft Visual C++ 2005-2019 Redistributable Package AIO Edition",
            "Runtime pack",
            title_en="Microsoft Visual C++ 2005-2019 Redistributable Package AIO Edition",
            icon_path="",
        )
        cls.private_app = make_app(cls.owner, "Secret App", title_en="Secret App", is_private=True)
        cls.dmca_app = make_app(cls.owner, "DMCA App", title_en="DMCA App", is_under_dmca=True)
        cls.deleted_app = make_app(cls.owner, "Deleted App", title_en="Deleted App")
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
        self.assertFalse(mock_get.call_args[1]["allow_redirects"])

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
                    response = self.client.get(reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"}))
                self.assertEqual(response.status_code, 200)
                body = response.content.decode("utf-8")
                ET.fromstring(body)
                self.assertIn("data:image/png;base64,", body)

    def test_app_badge_fallback_when_icon_path_empty(self):
        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
            response = self.client.get(reverse("app_badge", kwargs={"app_id": self.no_icon_app.pk, "ext": "svg"}))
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
        medium_layout = compute_badge_layout("Mozilla Firefox ESR Portable", "en", "app")
        self.assertLessEqual(medium_layout.width, MAX_WIDTH)
        self.assertNotIn("…", medium_layout.top_text)
        self.assertIn("MOZILLA FIREFOX ESR PORTABLE", medium_layout.top_text)

        punct_layout = compute_badge_layout("--- Super Long Application Name That Exceeds Maximum Badge Width ---", "en", "app")
        self.assertEqual(punct_layout.width, MAX_WIDTH)
        self.assertNotEqual(punct_layout.top_text, "GET IT ON")
        self.assertIn("… ON", punct_layout.top_text)
        self.assertIn("SUPER LONG", punct_layout.top_text)

        url = reverse("app_badge", kwargs={"app_id": self.long_app.pk, "ext": "svg"})
        response = self.client.get(url, {"icon": "lunastore"})
        self.assertEqual(response.status_code, 200)
        body = response.content.decode("utf-8")
        root = ET.fromstring(body)
        self.assertEqual(root.attrib["width"], str(MAX_WIDTH))
        self.assertIn("… ON", body)
        self.assertIn("GET ", body)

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
                self.assertEqual(self.client.get(reverse("app_badge", kwargs={"app_id": app.pk, "ext": "svg"})).status_code, 404)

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
        evil_app = make_app(self.owner, evil_title, title_en=evil_title)
        response = self.client.get(reverse("app_badge", kwargs={"app_id": evil_app.pk, "ext": "svg"}), {"icon": "lunastore"})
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
                app = make_app(self.owner, "SSRF Test", title_en="SSRF Test", icon_path=bad_path)
                with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get:
                    response = self.client.get(reverse("app_badge", kwargs={"app_id": app.pk, "ext": "svg"}))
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
        self.assertEqual(self.client.get(url, HTTP_IF_NONE_MATCH=f"W/{etag}").status_code, 304)

        self.no_icon_app.title_en = "Winamp Pro"
        self.no_icon_app.save(update_fields=["title_en"])
        updated = self.client.get(url)
        self.assertEqual(updated.status_code, 200)
        self.assertNotEqual(updated["ETag"], etag)
        self.assertIn("GET WINAMP PRO ON", updated.content.decode("utf-8"))

    def test_decompression_bomb_and_slow_read_fallback(self):
        url = reverse("app_badge", kwargs={"app_id": self.app.pk, "ext": "svg"})
        real_image_open = Image.open
        call_count = {"n": 0}

        def bomb_once(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise Image.DecompressionBombError("bomb")
            return real_image_open(*args, **kwargs)

        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get, mock.patch(
            "apps.marketplace.services.badges.Image.open", side_effect=bomb_once,
        ):
            mock_get.return_value = _mock_http_response(200, chunks=[_make_png_bytes()])
            resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Cache-Control"], "public, max-age=60")

        cache.clear()
        with mock.patch("apps.marketplace.services.badges.requests.get") as mock_get, mock.patch(
            "apps.marketplace.services.badges.time.monotonic", side_effect=[0.0, ICON_MAX_TOTAL_SECONDS + 1.0],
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
            "apps.core.utils.get_geo_domains", return_value={"BASE_URL": "ru.lunastore.app"},
        ):
            req = factory.get(f"/badge/app/{self.app.pk}.svg", HTTP_HOST="lunastore.app")
            resp = middleware(req)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, b"OK")
