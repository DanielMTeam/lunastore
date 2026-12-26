"""Consolidated API V2 tests, routing aliases, category icon contract, execute, and web upload token tests."""
import logging
from unittest.mock import patch

import jwt
from django.conf import settings
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from rest_framework import status
from rest_framework.test import APIClient, APITestCase

from apps.api.v2.views import ApplicationSerializer as V2ApplicationSerializer
from apps.core.search import SearchUnavailableError
from apps.marketplace.models import Category, Collection, CollectionItem
from apps.marketplace.serializers import CategorySerializer
from tests.helpers import make_app, make_category, make_platform, make_user


@override_settings(ROOT_URLCONF="lunastore.urls_api", MEILISEARCH_ENABLED=True, RATELIMIT_BACKEND="memory")
class SearchAPITest(APITestCase):
    @classmethod
    def setUpTestData(cls):
        with override_settings(MEILISEARCH_ENABLED=False):
            cls.user = make_user("SearchApiUser", "searchapi@example.com", "ApiPassword123!", is_active=True)
            cls.app = make_app(cls.user, "SearchableCleaner", "Cleans via search API", slogan="Find me", price=0)

    def test_v2_search_paginated(self):
        cases = (
            ("apps.api.v2.views.SearchService.search_user_ids", [self.user.id], "/v2/user/search/", "SearchApi", "username", "SearchApiUser"),
            ("apps.api.v2.views.SearchService.search_application_ids", [self.app.id], "/v2/marketplace/search/", "Searchable", "title", "SearchableCleaner"),
        )
        for target, ids, url, query, field, expected in cases:
            with self.subTest(url=url), patch(target, return_value=(ids, 1)):
                response = self.client.get(url, {"query": query})
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["count"], 1)
                self.assertEqual(response.data["results"][0][field], expected)

    def test_v2_marketplace_search_missing_query(self):
        response = self.client.get("/v2/marketplace/search/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"], "Query parameter is required")

    @patch("apps.api.v2.views.SearchService.search_application_ids", side_effect=SearchUnavailableError("down"))
    def test_v2_marketplace_search_unavailable(self, _mock_search):
        response = self.client.get("/v2/marketplace/search/", {"query": "Searchable"})
        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)
        self.assertEqual(response.data["error"], "Search service unavailable")

    @override_settings(MEILISEARCH_ENABLED=False)
    def test_v2_database_fallback_pagination_and_filters(self):
        make_app(self.user, "SearchableSecond", "", price=10)
        response = self.client.get("/v2/marketplace/search/", {"query": "Searchable", "limit": 1, "offset": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(response.data["results"][0]["title"], "SearchableSecond")
        self.assertIsNone(response.data["next"])
        self.assertIsNotNone(response.data["previous"])
        self.assertEqual(self.client.get("/v2/marketplace/search/", {"query": "Searchable", "is_free": "true"}).data["count"], 1)

    @override_settings(MEILISEARCH_ENABLED=False)
    def test_v2_user_and_suggest_database_fallback(self):
        self.assertEqual(self.client.get("/v2/user/search/", {"query": "SearchApi"}).data["count"], 1)
        self.assertEqual(self.client.get("/v2/search/suggest/", {"query": "Searchable"}).data["apps"][0]["id"], self.app.pk)

    @override_settings(MEILISEARCH_ENABLED=False)
    def test_v2_huge_search_offset_returns_empty_page(self):
        for url, query in (("/v2/user/search/", "SearchApi"), ("/v2/marketplace/search/", "Searchable")):
            with self.subTest(url=url):
                response = self.client.get(url, {"query": query, "offset": str(10 ** 100)})
                self.assertEqual(response.status_code, 200)
                self.assertEqual((response.data["count"], response.data["results"], response.data["next"]), (1, [], None))

    @patch("apps.core.search.service.get_meili_client")
    def test_v2_suggest_excludes_stale_private_app_and_inactive_user(self, get_client):
        get_client.return_value.multi_search.return_value = {"results": [
            {"indexUid": "applications", "hits": [{"id": self.app.pk, "title": "Previously public"}]},
            {"indexUid": "users", "hits": [{"id": self.user.pk, "username": "Previously active"}]},
        ]}
        self.app.__class__.objects.filter(pk=self.app.pk).update(is_private=True)
        self.user.__class__.objects.filter(pk=self.user.pk).update(is_active=False)
        response = self.client.get("/v2/search/suggest/", {"query": "Search"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"apps": [], "users": []})


@override_settings(ROOT_URLCONF="lunastore.urls_api")
class CollectionAndExecuteV2APITest(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("ColApiUser", "colapi@example.com", "ApiPassword123!", is_active=True)
        cls.xp = make_platform("windows_xp", "Windows XP")
        cls.win7 = make_platform("windows_7", "Windows 7")
        cls.category = make_category("Tools", "Tools")
        cls.app = make_app(cls.user, "ColApiApp", "Desc", slogan="Slogan", platforms=(cls.xp,), categories=(cls.category,))
        cls.public_col = Collection.objects.create(owner=cls.user, title="Public API Col", description="Public", is_public=True)
        cls.private_col = Collection.objects.create(owner=cls.user, title="Private API Col", description="Private", is_public=False)
        CollectionItem.objects.create(collection=cls.public_col, application=cls.app)

    def test_public_collection_reads(self):
        listed = self.client.get("/v2/collection/")
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        ids = [item["id"] for item in listed.data.get("results", listed.data)]
        self.assertIn(self.public_col.id, ids)
        self.assertNotIn(self.private_col.id, ids)

        detail = self.client.get(f"/v2/collection/{self.public_col.id}/")
        self.assertEqual((detail.status_code, detail.data["id"]), (status.HTTP_200_OK, self.public_col.id))

        apps_resp = self.client.get(f"/v2/collection/{self.public_col.id}/apps/")
        self.assertIn("ColApiApp", [item["title"] for item in apps_resp.data.get("results", apps_resp.data)])

        by_user = self.client.get("/v2/collection/by_user/", {"user_id": self.user.id})
        user_ids = [item["id"] for item in by_user.data.get("results", by_user.data)]
        self.assertIn(self.public_col.id, user_ids)
        self.assertNotIn(self.private_col.id, user_ids)

    def test_retrieve_private_forbidden(self):
        request_logger = logging.getLogger("django.request")
        previous_level = request_logger.level
        request_logger.setLevel(logging.ERROR)
        try:
            response = self.client.get(f"/v2/collection/{self.private_col.id}/")
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            self.assertEqual(response.data.get("error_code"), 5001)
        finally:
            request_logger.setLevel(previous_level)

    def test_v2_category_platform_filter_and_serializer(self):
        self.assertEqual(V2ApplicationSerializer(self.app).data["platforms"][0]["code"], "windows_xp")
        response = self.client.get(f"/v2/category/{self.category.pk}/apps/", {"platform": "windows_7"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 0)

    def test_execute_collection_and_invalid_calls(self):
        response = self.client.post("/v2/execute/", {
            "code": [
                {"method": "collection.list", "params": {}},
                {"method": "collection.retrieve", "params": {"pk": self.public_col.id}},
                {"method": "collection.apps", "params": {"pk": self.public_col.id}},
                {"method": "collection.by_user", "params": {"user_id": self.user.id}},
                {"method": "collection.unknown", "params": {}},
            ],
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        responses = response.data["responses"]
        self.assertEqual(len(responses), 5)
        for item in responses[:4]:
            self.assertNotEqual(item.get("error_code"), 4005)
        self.assertEqual(responses[4]["error_code"], 4005)

        malformed = self.client.post("/method/v2/execute/", {
            "code": [None, {"method": []}, {"method": "category.list", "params": []}, {"method": "category.list"}],
        }, format="json")
        self.assertEqual(malformed.status_code, 200)
        results = malformed.data["responses"]
        self.assertEqual([item["status"] for item in results[:3]], ["error"] * 3)
        self.assertIn("results", results[3])


class V2RoutingAndIconContractTests(SimpleTestCase):
    def test_v2_legacy_aliases_resolve_to_the_same_operations(self):
        routes = (
            ("user/", "v2-user-list"),
            ("marketplace/1/", "v2-marketplace-detail"),
            ("category/1/apps/", "v2-category-apps"),
            ("distribution/by_app/", "v2-distribution-by-app"),
            ("collection/by_user/", "v2-collection-by-user"),
            ("platform/", "v2-platform-list"),
            ("auth/token/refresh/", "token_refresh"),
            ("execute/", "v2-execute"),
        )
        for route, name in routes:
            with self.subTest(route=route):
                canonical = resolve(f"/v2/{route}", urlconf="lunastore.urls_api")
                self.assertEqual(canonical.url_name, name)
                for urlconf in ("lunastore.urls_api", "lunastore.urls", "lunastore.urls_private"):
                    alias = resolve(f"/method/v2/{route}", urlconf=urlconf)
                    self.assertEqual(alias.url_name, name)
                    self.assertIs(alias.func.cls, canonical.func.cls)

    @override_settings(API_MEDIA_BASE_URL="https://assets.example.test/")
    def test_v2_keeps_legacy_icon_and_adds_absolute_url(self):
        for icon, expected in (
            ("util", "https://assets.example.test/staticfiles/img/category-icons/util.png"),
            ("emuvm", "https://assets.example.test/staticfiles/img/category-icons/emuvm.png"),
            ("", None),
            (None, None),
            ("missing", None),
        ):
            with self.subTest(icon=icon):
                result = CategorySerializer(Category(icon=icon)).data
                self.assertEqual((result["icon"], result["icon_url"]), (icon, expected))


@override_settings(MEILISEARCH_ENABLED=False, LUNASPIRE_SECRET_KEY="web-upload-test-key-32-characters")
class WebUploadTokenTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("upload-owner", "upload-owner@example.test")
        cls.other = make_user("upload-other", "upload-other@example.test")
        cls.app = make_app(cls.owner, "Upload target", is_private=True)

    def test_web_and_admin_use_same_host_session(self):
        for urlconf in ("lunastore.urls", "lunastore.urls_private"):
            with self.subTest(urlconf=urlconf), override_settings(ROOT_URLCONF=urlconf):
                client = APIClient()
                url = reverse("web-public-upload-token")
                self.assertEqual(client.get(url, {"target": "avatar"}).status_code, 403)
                client.force_login(self.owner)
                response = client.get(url, {"target": "avatar"})
                self.assertEqual(response.status_code, 200, response.data)
                self.assertIn("no-store", response["Cache-Control"])
                claims = jwt.decode(response.data["upload_token"], settings.LUNASPIRE_SECRET_KEY, algorithms=["HS256"])
                self.assertEqual((claims["user"], claims["mode"]), (str(self.owner.pk), "public"))
                self.assertEqual(cache.get(f"cdn_guard_{self.owner.pk}_{response.data['guard']}")["mode"], "public")

    def test_private_upload_preserves_app_permission(self):
        with override_settings(ROOT_URLCONF="lunastore.urls_private"):
            url = reverse("web-private-upload-token")
            client = APIClient()
            client.force_login(self.other)
            self.assertEqual(client.get(url, {"app_id": self.app.pk}).status_code, 403)
            client.force_login(self.owner)
            response = client.get(url, {"app_id": self.app.pk})
            self.assertEqual(response.status_code, 200, response.data)
            claims = jwt.decode(response.data["upload_token"], settings.LUNASPIRE_SECRET_KEY, algorithms=["HS256"])
            self.assertEqual((claims["object"], claims["mode"]), (str(self.app.pk), "private"))
