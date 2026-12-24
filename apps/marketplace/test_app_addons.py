from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.urls import reverse
from django_smart_ratelimit.backends.memory import MemoryBackend
from rest_framework.test import APIClient

from apps.core.search.documents import application_is_indexable
from apps.core.search.fallback import application_matches
from apps.marketplace.models import (
    AppCreateRequests,
    Application,
    ApplicationAccess,
    Category,
    Distribution,
    Platform,
)
from apps.marketplace.services.home import public_apps_qs
from apps.marketplace.services.moderation import approve_app_create_request, auto_approve_request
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
class ApplicationAddonsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create(username="addon_owner", email="addon_owner@example.test")
        cls.editor = User.objects.create(username="addon_editor", email="addon_editor@example.test")
        cls.other = User.objects.create(username="addon_other", email="addon_other@example.test")
        cls.trusted = User.objects.create(
            username="addon_trusted",
            email="addon_trusted@example.test",
            is_trusted=True,
        )
        group, _ = Group.objects.get_or_create(name="Разработчики")
        for user in (cls.owner, cls.editor, cls.other, cls.trusted):
            user.groups.add(group)

        cls.xp, _ = Platform.objects.get_or_create(code="windows_xp", defaults={"name": "Windows XP"})
        cls.win7, _ = Platform.objects.get_or_create(code="windows_7", defaults={"name": "Windows 7"})
        cls.category = Category.objects.create(name="Media", description="Media apps")

        cls.parent_app = Application.objects.create(
            user=cls.owner,
            title="Windows Media Player",
            description="Classic player",
            slogan="Player with skins",
            has_addons=True,
        )
        cls.parent_app.platforms.add(cls.xp)
        cls.parent_app.categories.add(cls.category)

        cls.addon = Application.objects.create(
            user=cls.other,
            parent_app=cls.parent_app,
            title="Luna Dark Skin",
            description="Custom skin for WMP",
            slogan="Dark skin",
            has_addons=True,  # must be forced to False on save
        )
        cls.addon.platforms.add(cls.xp)
        cls.addon.categories.add(cls.category)

        cls.addon_win7 = Application.objects.create(
            user=cls.other,
            parent_app=cls.parent_app,
            title="Aero Skin",
            description="Skin for Win7",
            slogan="Aero theme",
        )
        cls.addon_win7.platforms.add(cls.win7)

        cls.plain_app = Application.objects.create(
            user=cls.owner,
            title="Plain App",
            description="No addons enabled",
            has_addons=False,
        )
        cls.plain_app.platforms.add(cls.xp)

        cls.private_parent = Application.objects.create(
            user=cls.owner,
            title="Private Host",
            description="Private parent app",
            is_private=True,
            has_addons=True,
        )
        cls.private_parent.platforms.add(cls.xp)
        cls.private_addon = Application.objects.create(
            user=cls.owner,
            parent_app=cls.private_parent,
            title="Private Skin",
            description="Addon of private app",
        )
        cls.private_addon.platforms.add(cls.xp)

    def setUp(self):
        cache.clear()
        backend = MemoryBackend()
        self.addCleanup(backend.shutdown)
        patcher = patch("django_smart_ratelimit.decorator.get_backend", return_value=backend)
        patcher.start()
        self.addCleanup(patcher.stop)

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

        cat_resp = self.client.get(f"{reverse('category')}?id={self.category.pk}")
        self.assertContains(cat_resp, "Windows Media Player")
        self.assertNotContains(cat_resp, "Luna Dark Skin")

        store_resp = self.client.get(f"{reverse('store_listing')}?show=new")
        self.assertContains(store_resp, "Windows Media Player")
        self.assertNotContains(store_resp, "Luna Dark Skin")

        search_resp = self.client.get(f"{reverse('search')}?q=Luna")
        self.assertNotContains(search_resp, "Luna Dark Skin")

    def test_addons_page_filters_and_404_when_disabled(self):
        resp = self.client.get(f"{reverse('app_addons')}?id={self.parent_app.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Luna Dark Skin")
        self.assertContains(resp, "Aero Skin")
        self.assertNotContains(resp, "Все дополнения приложения")

        addon_resp = self.client.get(f"{reverse('app')}?id={self.addon.pk}")
        self.assertEqual(addon_resp.status_code, 200)
        self.assertContains(addon_resp, "Все дополнения приложения")
        self.assertContains(addon_resp, '<div class="boxhead_primary"><b>Дополнение</b></div>')
        self.assertNotContains(addon_resp, '<div class="boxhead_primary"><b>Приложение</b></div>')
        parent_resp = self.client.get(f"{reverse('app')}?id={self.parent_app.pk}")
        self.assertContains(parent_resp, '<div class="boxhead_primary"><b>Приложение</b></div>')

        search_resp = self.client.get(f"{reverse('app_addons')}?id={self.parent_app.pk}&q=Dark")
        self.assertContains(search_resp, "Luna Dark Skin")
        self.assertNotContains(search_resp, "Aero Skin")

        platform_resp = self.client.get(f"{reverse('app_addons')}?id={self.parent_app.pk}&platform=windows_7")
        self.assertContains(platform_resp, "Aero Skin")
        self.assertNotContains(platform_resp, "Luna Dark Skin")

        disabled_resp = self.client.get(f"{reverse('app_addons')}?id={self.plain_app.pk}")
        self.assertEqual(disabled_resp.status_code, 404)

    def test_private_parent_blocks_anonymous_access_to_addon(self):
        self.assertEqual(self.client.get(f"{reverse('app')}?id={self.private_addon.pk}").status_code, 403)
        self.assertEqual(self.client.get(f"{reverse('app_addons')}?id={self.private_parent.pk}").status_code, 403)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(f"{reverse('app')}?id={self.private_addon.pk}").status_code, 200)
        self.assertEqual(self.client.get(f"{reverse('app_addons')}?id={self.private_parent.pk}").status_code, 200)

    def test_create_and_approve_addon_request_including_trusted(self):
        req = AppCreateRequests.objects.create(
            user=self.other,
            parent_app=self.parent_app,
            title="Retro Skin",
            description="Retro WMP skin",
            has_addons=True,
        )
        req.platforms.add(self.xp)
        created = approve_app_create_request(req, actor=self.owner)
        self.assertIsNotNone(created)
        self.assertEqual(created.parent_app_id, self.parent_app.pk)
        self.assertFalse(created.has_addons)

        trusted_req = AppCreateRequests.objects.create(
            user=self.trusted,
            parent_app=self.parent_app,
            title="Trusted Skin",
            description="Auto-approved skin",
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
            application=self.plain_app,
            user=self.editor,
            role=ApplicationAccess.Role.EDITOR,
            granted_by=self.owner,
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

    def test_parent_visibility_guards_web_and_api(self):
        priv_dist = Distribution.objects.create(
            app=self.private_addon,
            platform=self.xp,
            version="1.0",
            url="https://example.test/private-skin.zip",
            changelog="Private skin",
        )
        dmca_parent = Application.objects.create(
            user=self.owner,
            title="DMCA Host",
            description="DMCA parent",
            is_under_dmca=True,
            has_addons=True,
        )
        dmca_parent.platforms.add(self.xp)
        dmca_addon = Application.objects.create(
            user=self.owner,
            parent_app=dmca_parent,
            title="DMCA Skin",
            description="Addon of DMCA app",
        )
        dmca_addon.platforms.add(self.xp)
        dmca_dist = Distribution.objects.create(
            app=dmca_addon,
            platform=self.xp,
            version="1.0",
            url="https://example.test/dmca-skin.zip",
            changelog="DMCA skin",
        )
        deleted_parent = Application.objects.create(
            user=self.owner,
            title="Deleted Host",
            description="Deleted parent",
            has_addons=True,
        )
        deleted_parent.platforms.add(self.xp)
        deleted_addon = Application.objects.create(
            user=self.owner,
            parent_app=deleted_parent,
            title="Orphan Skin",
            description="Addon of deleted parent",
        )
        deleted_addon.platforms.add(self.xp)
        deleted_dist = Distribution.objects.create(
            app=deleted_addon,
            platform=self.xp,
            version="1.0",
            url="https://example.test/deleted-skin.zip",
            changelog="Deleted skin",
        )
        # Soft-delete parent without cascading to simulate stale/partial deletion state.
        Application.objects.filter(pk=deleted_parent.pk).update(deleted=dmca_parent.published)

        # Web guards
        self.assertEqual(self.client.get(reverse("download_action", kwargs={"dist_pk": priv_dist.pk})).status_code, 403)
        self.assertEqual(self.client.get(reverse("download_action", kwargs={"dist_pk": dmca_dist.pk})).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("download_action", kwargs={"dist_pk": deleted_dist.pk})).status_code, 404
        )
        self.assertEqual(self.client.get(f"{reverse('app_addons')}?id={dmca_parent.pk}").status_code, 404)

        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"{reverse('report_app')}?id={self.private_addon.pk}").status_code, 403)

        # Owner can still access private parent's add-ons page
        self.client.force_login(self.owner)
        owner_addons_resp = self.client.get(f"{reverse('app_addons')}?id={self.private_parent.pk}")
        self.assertEqual(owner_addons_resp.status_code, 200)
        self.assertContains(owner_addons_resp, "Private Skin")

    @override_settings(ROOT_URLCONF="lunastore.urls_api")
    def test_parent_visibility_guards_api_v2_and_v3(self):
        priv_dist = Distribution.objects.create(
            app=self.private_addon,
            platform=self.xp,
            version="1.0",
            url="https://example.test/private-skin.zip",
            changelog="Private skin",
        )
        api_client = APIClient()

        # Anonymous cannot access private parent's add-on via V3 or V2
        self.assertEqual(api_client.get(f"/v3/apps/{self.private_addon.pk}/").status_code, 404)
        self.assertEqual(api_client.get(f"/v3/apps/{self.private_addon.pk}/distributions/").status_code, 404)
        self.assertEqual(api_client.get(f"/v3/distributions/{priv_dist.pk}/download/").status_code, 404)
        v3_dists = api_client.get("/v3/distributions/")
        self.assertEqual(v3_dists.status_code, 200)
        self.assertNotIn(priv_dist.pk, [item["id"] for item in v3_dists.data["results"]])

        self.assertEqual(api_client.get(f"/v2/marketplace/{self.private_addon.pk}/").status_code, 404)
        self.assertEqual(
            api_client.get(f"/v2/distribution/by_app/?app_id={self.private_addon.pk}").status_code, 403
        )

        # Owner can still list private parent's add-ons via V3 and V2 distribution/by_app
        api_client.force_authenticate(user=self.owner)
        self.assertEqual(
            api_client.get(f"/v2/distribution/by_app/?app_id={self.private_addon.pk}").status_code, 200
        )
        owner_v3_addons = api_client.get(f"/v3/apps/{self.private_parent.pk}/addons/")
        self.assertEqual(owner_v3_addons.status_code, 200)
        self.assertEqual({item["title"] for item in owner_v3_addons.data["results"]}, {"Private Skin"})
