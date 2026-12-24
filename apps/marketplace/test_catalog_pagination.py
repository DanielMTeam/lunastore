from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django_smart_ratelimit.backends.memory import MemoryBackend

from apps.marketplace.models import Application, Category, Platform
from apps.user.models import User


@override_settings(
    ROOT_URLCONF="lunastore.urls",
    TELEGRAM_LOGGER_ENABLED=False,
    MEILISEARCH_ENABLED=False,
    LANGUAGE_CODE="ru",
    ALLOWED_HOSTS=["testserver", "lunastore.app", ".lunastore.app"],
    API_URL="api.lunastore.app",
    MIDDLEWARE=[
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ],
)
class CatalogPaginationAndAutoloadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username="cat_user", email="cat_user@example.test")
        cls.xp, _ = Platform.objects.get_or_create(code="windows_xp", defaults={"name": "Windows XP"})
        cls.category = Category.objects.create(name="Bulk Cat", description="Many apps")

        cls.parent_app = Application.objects.create(
            user=cls.user,
            title="Addon Host",
            description="Host",
            has_addons=True,
        )
        cls.parent_app.platforms.add(cls.xp)

        apps = []
        for idx in range(60):
            app = Application(
                user=cls.user,
                title=f"Bulk App {idx:02d}",
                description=f"Desc {idx}",
                slogan=f"Slogan {idx}",
            )
            apps.append(app)
        Application.objects.bulk_create(apps)
        for app in Application.objects.filter(title__startswith="Bulk App "):
            app.platforms.add(cls.xp)
            app.categories.add(cls.category)

        addons = []
        for idx in range(15):
            addons.append(
                Application(
                    user=cls.user,
                    parent_app=cls.parent_app,
                    title=f"Host Addon {idx:02d}",
                    description="Addon desc",
                )
            )
        Application.objects.bulk_create(addons)

    def setUp(self):
        cache.clear()
        backend = MemoryBackend()
        self.addCleanup(backend.shutdown)
        patcher = patch("django_smart_ratelimit.decorator.get_backend", return_value=backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_category_per_page_options_and_partial_json(self):
        url = reverse("category")
        r_default = self.client.get(f"{url}?id={self.category.pk}")
        self.assertEqual(len(r_default.context["page_obj"]), 10)
        self.assertEqual(r_default.context["per_page"], "10")
        self.assertContains(r_default, "catalog_show_all_link")

        r_50 = self.client.get(f"{url}?id={self.category.pk}&per_page=50")
        self.assertEqual(len(r_50.context["page_obj"]), 50)

        r_100 = self.client.get(f"{url}?id={self.category.pk}&per_page=100")
        self.assertEqual(len(r_100.context["page_obj"]), 60)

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
        r_100 = self.client.get(f"{url}?show=new&per_page=100")
        self.assertEqual(r_100.status_code, 200)
        self.assertGreater(len(r_100.context["page_obj"]), 50)

        r_all = self.client.get(f"{url}?show=new&per_page=all")
        self.assertGreater(len(r_all.context["page_obj"]), 50)

    def test_search_per_page_and_partial_json(self):
        url = reverse("search")
        r_default = self.client.get(url)
        self.assertEqual(len(r_default.context["results"]), 10)
        self.assertNotContains(r_default, "catalog_show_all_link")
        self.assertContains(r_default, 'data-autoload-enabled="0"')

        self.client.force_login(self.user)
        r_auth = self.client.get(url)
        self.assertContains(r_auth, 'data-autoload-enabled="0"')
        self.client.logout()

        r_all = self.client.get(f"{url}?per_page=all")
        self.assertEqual(len(r_all.context["results"]), 10)
        self.assertEqual(r_all.context["per_page"], "10")

        r_50 = self.client.get(f"{url}?per_page=50")
        self.assertEqual(len(r_50.context["results"]), 50)

        r_partial = self.client.get(f"{url}?page=2&partial=1")
        self.assertEqual(r_partial.status_code, 200)
        data = r_partial.json()
        self.assertIn("card", data["html"])
        self.assertTrue(data["has_next"])

    def test_addons_per_page_and_partial_json(self):
        url = reverse("app_addons")
        r_default = self.client.get(f"{url}?id={self.parent_app.pk}")
        self.assertEqual(len(r_default.context["page_obj"]), 10)

        r_all = self.client.get(f"{url}?id={self.parent_app.pk}&per_page=all")
        self.assertEqual(len(r_all.context["page_obj"]), 15)

        r_partial = self.client.get(f"{url}?id={self.parent_app.pk}&page=2&partial=1")
        self.assertEqual(r_partial.status_code, 200)
        data = r_partial.json()
        self.assertFalse(data["has_next"])
        self.assertIsNone(data["next_page"])
        self.assertIn("Host Addon", data["html"])

    def test_single_page_category_hides_pagination_section(self):
        small_cat = Category.objects.create(name="Tiny Cat", description="One app")
        single_app = Application.objects.create(
            user=self.user,
            title="Only One App",
            description="Single item",
        )
        single_app.platforms.add(self.xp)
        single_app.categories.add(small_cat)

        resp = self.client.get(f"{reverse('category')}?id={small_cat.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Only One App")
        self.assertNotContains(resp, "catalog-autoload-bar")
        self.assertNotContains(resp, "catalog-paginator")
        self.assertNotIn('<div class="section">\n  \n\n\n</div>', resp.content.decode("utf-8"))

    def test_catalog_autoload_setting_in_settings_ui(self):
        self.client.force_login(self.user)
        settings_url = reverse("settings_ui")
        category_url = f"{reverse('category')}?id={self.category.pk}"

        get_resp = self.client.get(settings_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, 'id="id_catalog_autoload"')
        self.assertContains(get_resp, 'name="catalog_autoload" id="id_catalog_autoload" value="1" checked')

        off_resp = self.client.post(settings_url, {"action": "catalog"})
        self.assertEqual(off_resp.status_code, 302)
        self.user.refresh_from_db()
        self.assertFalse(self.user.catalog_autoload)

        cat_off = self.client.get(category_url)
        self.assertEqual(cat_off.status_code, 200)
        self.assertContains(cat_off, 'data-autoload-enabled="0"')
        self.assertNotContains(cat_off, "catalog-autoload-toggle")

        on_resp = self.client.post(settings_url, {"action": "catalog", "catalog_autoload": "1"})
        self.assertEqual(on_resp.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.catalog_autoload)

        cat_on = self.client.get(category_url)
        self.assertContains(cat_on, 'data-autoload-enabled="1"')
        self.assertNotContains(cat_on, "catalog-autoload-toggle")
