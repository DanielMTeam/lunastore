"""Consolidated API V3 catalog, batch, timeout, N+1, and OpenAPI schema contract tests."""
from unittest.mock import patch

from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.validation import validate_schema
from jsonschema import validate
from rest_framework.test import APITestCase

from apps.api.authentication import CustomJWTAuthentication
from apps.api.token_sessions import issue_tokens
from apps.api.v3.batch import BATCH_OPERATIONS, MAX_BATCH_BYTES
from apps.api.v3.openapi_urls import urlpatterns
from apps.marketplace.models import Application, Badge, Category, Collection, CollectionItem, Distribution, Platform, Review
from apps.user.models import User
from tests.helpers import make_app, make_category, make_distribution, make_platform, make_user


@override_settings(ROOT_URLCONF="lunastore.urls_api", MEILISEARCH_ENABLED=False)
class CatalogContractTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("publisher")
        cls.platform = make_platform("mobile", "Windows Mobile")
        cls.category = make_category("Utilities", icon="util")
        cls.badge = Badge.objects.create(
            name_ru="Выбор редакции", name_en="Editor's Choice", predefined_style="editor_choice",
            icon_class="award", bg_color="#123456", text_color="#ffffff", border_color="#000000",
        )
        cls.app = make_app(cls.owner, "Mobile Cleaner", "", price=0, platforms=(cls.platform,), categories=(cls.category,))
        cls.app.badges.add(cls.badge)
        cls.distribution = make_distribution(
            cls.app, cls.platform, "1.0", "https://example.test/cleaner.zip",
            changelog_ru="Первый выпуск", changelog_en="Initial release",
        )
        cls.private = make_app(cls.owner, "Hidden Cleaner", "", is_private=True)
        cls.collection = Collection.objects.create(owner=cls.owner, title="My apps", is_public=True)
        CollectionItem.objects.create(collection=cls.collection, application=cls.app)

    def test_mobile_catalog_flow(self):
        response = self.client.get("/v3/apps/", {"q": "Cleaner", "platform": "mobile", "is_free": "true"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        app = response.data["results"][0]
        self.assertEqual(app["id"], self.app.pk)
        self.assertEqual(app["platforms"][0]["code"], "mobile")
        self.assertTrue(app["categories"][0]["icon_url"].startswith("https://"))
        distributions = self.client.get(f"/v3/apps/{self.app.pk}/distributions/")
        self.assertEqual(distributions.status_code, 200, distributions.data)
        self.assertEqual(self.client.get(distributions.data["results"][0]["download_url"]).status_code, 302)

    def test_collection_owner_filter_and_apps(self):
        response = self.client.get("/v3/collections/", {"user_id": self.owner.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["results"][0]["items_count"], 1)
        self.assertEqual(self.client.get(f"/v3/collections/{self.collection.pk}/apps/").data["results"][0]["id"], self.app.pk)

    def test_errors_follow_problem_details(self):
        response = self.client.get("/v3/apps/", {"limit": "101", "author": "invalid"})
        self.assertEqual((response.status_code, response["Content-Type"], response.data["code"]), (400, "application/problem+json", "validation_error"))
        self.assertEqual({error["path"] for error in response.data["errors"]}, {"limit", "author"})
        missing = self.client.get(f"/v3/apps/{self.private.pk}/")
        self.assertEqual((missing.status_code, missing["Content-Type"]), (404, "application/problem+json"))

    @patch("apps.core.search.SearchService.search_application_ids")
    def test_batch_reuses_results_and_preserves_per_call_status(self, search):
        search.return_value = ([self.app.pk], 2)
        params = {"q": "Cleaner", "platform": "mobile", "limit": 1}
        direct = self.client.get("/v3/apps/", params)
        search.reset_mock()
        calls = [
            {"id": "first", "operation": "v3_apps_list", "params": params},
            {"id": "missing", "operation": "v3_apps_retrieve", "params": {"pk": self.private.pk}},
            {"id": "same", "operation": "v3_apps_list", "params": params},
            {"id": "private", "operation": "v3_me_retrieve"},
        ]
        response = self.client.post("/v3/batch/", {"requests": calls}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        results = response.data["results"]
        self.assertEqual([item["id"] for item in results], ["first", "missing", "same", "private"])
        self.assertEqual([item["status"] for item in results], [200, 404, 200, 400])
        self.assertEqual(results[0]["body"], direct.data)
        self.assertEqual(results[0]["body"], results[2]["body"])
        search.assert_called_once()

    @patch("apps.api.throttling.RealIPAnonRateThrottle.allow_request", return_value=True)
    def test_batch_charges_every_element_to_quota(self, throttle):
        calls = [{"id": str(index), "operation": "v3_platforms_list"} for index in range(3)]
        response = self.client.post("/v3/batch/", {"requests": calls}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(throttle.call_count, 3)

    def test_batch_authenticates_once_and_preserves_private_access(self):
        tokens = issue_tokens(self.owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        direct = self.client.get(f"/v3/apps/{self.private.pk}/")
        params = {"pk": self.private.pk}
        with patch.object(CustomJWTAuthentication, "authenticate", autospec=True, side_effect=CustomJWTAuthentication.authenticate) as authenticate:
            response = self.client.post("/v3/batch/", {"requests": [
                {"id": "one", "operation": "v3_apps_retrieve", "params": params},
                {"id": "two", "operation": "v3_apps_retrieve", "params": params},
            ]}, format="json")
        self.assertEqual((direct.status_code, response.status_code), (200, 200))
        self.assertEqual([item["body"] for item in response.data["results"]], [direct.data, direct.data])
        authenticate.assert_called_once()

    @override_settings(LUNASPIRE_URL="//spire.example.test", LUNASPIRE_SECRET_KEY="test-signing-key-for-downloads-32")
    def test_v3_cdn_download_uses_https_and_disables_caching(self):
        self.distribution.cdn_file_id = "42"
        self.distribution.save(update_fields=["cdn_file_id"])
        response = self.client.get(f"/v3/distributions/{self.distribution.pk}/download/", HTTP_USER_AGENT="MSIE 6")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("https://spire.example.test/cdn/download?token="))
        self.assertIn("no-store", response["Cache-Control"])

    def test_batch_rejects_empty_oversized_and_duplicate_ids(self):
        valid = {"id": "same", "operation": "v3_platforms_list"}
        for calls in ([], [valid, valid], [{**valid, "id": str(index)} for index in range(26)]):
            with self.subTest(length=len(calls)):
                response = self.client.post("/v3/batch/", {"requests": calls}, format="json")
                self.assertEqual((response.status_code, response["Content-Type"]), (400, "application/problem+json"))

    def test_batch_rejects_oversized_body_before_json_parsing(self):
        response = self.client.generic("POST", "/v3/batch/", b" " * (MAX_BATCH_BYTES + 1), "application/json")
        self.assertEqual((response.status_code, response.data["code"]), (413, "batch_too_large"))

    @patch("apps.core.search.SearchService.search_application_ids", return_value=([], 0))
    def test_batch_limits_distinct_searches_without_blocking_browse(self, search):
        operations = [{"id": str(i), "operation": "v3_apps_list", "params": {"q": q}} for i, q in enumerate(("first", "second", "third"))]
        operations.append({"id": "platforms", "operation": "v3_platforms_list"})
        response = self.client.post("/v3/batch/", {"requests": operations}, format="json")
        self.assertEqual([item["status"] for item in response.data["results"]], [200, 200, 400, 200])
        self.assertEqual(response.data["results"][2]["body"]["code"], "batch_search_limit")
        self.assertEqual(search.call_count, 2)

    @patch("apps.api.v3.batch.monotonic")
    def test_batch_stops_new_reads_after_deadline(self, monotonic):
        current_time = 0
        monotonic.side_effect = lambda: current_time

        def search(*args, **kwargs):
            nonlocal current_time
            current_time = 20
            return [], 0

        with patch("apps.core.search.SearchService.search_application_ids", side_effect=search):
            response = self.client.post("/v3/batch/", {"requests": [
                {"id": "search", "operation": "v3_apps_list", "params": {"q": "Cleaner"}},
                {"id": "platforms", "operation": "v3_platforms_list"},
            ]}, format="json")
        self.assertEqual([item["status"] for item in response.data["results"]], [503, 503])
        self.assertEqual({item["body"]["code"] for item in response.data["results"]}, {"batch_timeout"})

    @patch("apps.api.v3.batch.STATEMENT_TIMEOUT_MS", 20)
    def test_batch_sql_timeout_rolls_back_and_keeps_connection_usable(self):
        def search(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_sleep(0.1)")
            return [], 0

        with patch("apps.core.search.SearchService.search_application_ids", side_effect=search):
            response = self.client.post("/v3/batch/", {"requests": [
                {"id": "search", "operation": "v3_apps_list", "params": {"q": "Cleaner"}},
            ]}, format="json")
        item = response.data["results"][0]
        self.assertEqual((item["status"], item["body"]["code"]), (503, "batch_timeout"))
        self.assertEqual(self.client.get("/v3/apps/").status_code, 200)

    @patch("apps.api.v3.batch.monotonic")
    def test_batch_caps_db_and_search_timeouts_to_remaining_budget(self, monotonic):
        from apps.core.search.client import _timeout

        current_time = 0.0
        monotonic.side_effect = lambda: current_time
        observed = {}

        def search(query, *args, **kwargs):
            nonlocal current_time
            if query == "One":
                current_time = 7.9
                return [], 0
            observed["search_timeout"] = _timeout.get()
            with connection.cursor() as cursor:
                cursor.execute("SELECT setting FROM pg_settings WHERE name = 'statement_timeout'")
                observed["statement_timeout_ms"] = int(cursor.fetchone()[0])
            current_time = 8.05
            return [], 0

        with patch("apps.core.search.SearchService.search_application_ids", side_effect=search):
            response = self.client.post("/v3/batch/", {"requests": [
                {"id": "first", "operation": "v3_apps_list", "params": {"q": "One"}},
                {"id": "second", "operation": "v3_apps_list", "params": {"q": "Two"}},
            ]}, format="json")
        self.assertEqual([item["status"] for item in response.data["results"]], [200, 503])
        self.assertEqual(response.data["results"][1]["body"]["code"], "batch_timeout")
        self.assertAlmostEqual(observed["search_timeout"], 0.1, places=4)
        self.assertLessEqual(observed["statement_timeout_ms"], 100)

    @override_settings(LUNASPIRE_URL="spire.example.test", API_MEDIA_BASE_URL="https://store.example.test/")
    def test_uploaded_media_stays_on_spire_host(self):
        Application.objects.filter(pk=self.app.pk).update(icon_path="cdn/icon.png", screenshots=["cdn/shot.png"])
        User.objects.filter(pk=self.owner.pk).update(avatar_path="cdn/avatar.png")
        response = self.client.get(f"/v3/apps/{self.app.pk}/")
        self.assertEqual(response.data["icon_url"], "https://spire.example.test/cdn/icon.png")
        self.assertEqual(response.data["screenshot_urls"], ["https://spire.example.test/cdn/shot.png"])
        self.assertEqual(response.data["user"]["avatar_url"], "https://spire.example.test/cdn/avatar.png")

    @patch("apps.core.search.SearchService.search_application_ids")
    def test_catalog_pagination_uses_validated_numbers(self, search):
        params = {"limit": "1.0", "offset": "1.0"}
        browse = self.client.get("/v3/apps/", params)
        self.assertEqual((browse.data["count"], browse.data["results"]), (1, []))
        search.return_value = ([], 1)
        response = self.client.get("/v3/apps/", {"q": "Cleaner", **params})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((search.call_args.kwargs["limit"], search.call_args.kwargs["offset"]), (1, 1))

    @override_settings(API_PUBLIC_SCHEME="https")
    def test_paginated_links_use_configured_public_scheme(self):
        Category.objects.create(name="Games", icon="entertainment")
        for endpoint in ("/v2/category/", "/v3/categories/"):
            with self.subTest(endpoint=endpoint):
                response = self.client.get(endpoint, {"limit": 1})
                self.assertEqual(response.status_code, 200, response.data)
                self.assertTrue(response.data["next"].startswith(f"https://testserver{endpoint}"))

    def test_batch_reduces_catalog_queries_for_shared_sections(self):
        paths = ("/v3/categories/", "/v3/platforms/", "/v3/categories/")
        operations = ("v3_categories_list", "v3_platforms_list", "v3_categories_list")
        with CaptureQueriesContext(connection) as direct:
            responses = [self.client.get(path) for path in paths]
        with CaptureQueriesContext(connection) as bundled:
            response = self.client.post("/v3/batch/", {
                "requests": [{"id": str(index), "operation": op} for index, op in enumerate(operations)],
            }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item["body"] for item in response.data["results"]], [item.data for item in responses])

        def catalog_reads(queries):
            return sum(
                q["sql"].startswith("SELECT") and "pg_settings" not in q["sql"] and "set_config" not in q["sql"]
                for q in queries
            )

        self.assertLess(catalog_reads(bundled), catalog_reads(direct))

    def test_application_collection_membership_fields_and_cache_headers(self):
        other = make_user("reader", "reader@example.test")
        likes = Collection.objects.create(owner=other, title="Likes", is_system=True, is_public=True)
        custom = Collection.objects.create(owner=other, title="Favorites", is_public=False)
        deleted_col = Collection.objects.create(owner=other, title="Old", is_public=True)
        for col in (likes, custom, deleted_col):
            CollectionItem.objects.create(collection=col, application=self.app)
        deleted_col.delete()

        paths = ("/v3/apps/", f"/v3/apps/{self.app.pk}/", f"/v3/categories/{self.category.pk}/apps/", f"/v3/collections/{self.collection.pk}/apps/")
        for path in paths:
            with self.subTest(anonymous_path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("Authorization", response.get("Vary", ""))
                card = response.data if "id" in response.data else response.data["results"][0]
                self.assertEqual((card["in_collection"], card["is_liked"], card["collection_ids"]), (False, False, []))

        tokens = issue_tokens(other)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        expected_ids = sorted([likes.pk, custom.pk])
        for path in paths:
            with self.subTest(authenticated_path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response["Cache-Control"])
                self.assertIn("Authorization", response.get("Vary", ""))
                card = response.data if "id" in response.data else response.data["results"][0]
                self.assertEqual((card["in_collection"], card["is_liked"], card["collection_ids"]), (True, True, expected_ids))

        owner_tokens = issue_tokens(self.owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {owner_tokens['access']}")
        detail = self.client.get(f"/v3/apps/{self.app.pk}/")
        self.assertEqual((detail.data["in_collection"], detail.data["is_liked"], detail.data["collection_ids"]), (True, False, [self.collection.pk]))

        batch = self.client.post("/v3/batch/", {"requests": [
            {"id": "detail", "operation": "v3_apps_retrieve", "params": {"pk": self.app.pk}},
            {"id": "write", "operation": "v3_collections_apps_add", "params": {"pk": self.collection.pk}},
        ]}, format="json")
        self.assertEqual(batch.data["results"][0]["body"]["collection_ids"], [self.collection.pk])
        self.assertEqual((batch.data["results"][1]["status"], batch.data["results"][1]["body"]["code"]), (400, "unknown_operation"))

    def test_application_list_collection_membership_avoids_n_plus_one(self):
        tokens = issue_tokens(self.owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        with CaptureQueriesContext(connection) as before:
            self.assertEqual(self.client.get("/v3/apps/").status_code, 200)
        for idx in range(5):
            CollectionItem.objects.create(collection=self.collection, application=make_app(self.owner, f"Extra App {idx}", "", price=0))
        with CaptureQueriesContext(connection) as after:
            second = self.client.get("/v3/apps/")
        self.assertEqual((second.status_code, second.data["count"]), (200, 6))
        self.assertEqual(len(after), len(before))

    def test_app_reviews_list_filters_visibility_batch_and_no_n_plus_one(self):
        reviewer1 = make_user("rev1", "rev1@example.test")
        reviewer2 = make_user("rev2", "rev2@example.test")
        User.objects.filter(pk=reviewer1.pk).update(avatar_path="cdn/rev1.png")
        rev_low = Review.objects.create(
            application=self.app, user=reviewer1, rating=2, text="Needs polish", status=Review.STATUS_APPROVED,
            developer_reply="Working on a fix", developer_reply_at=timezone.now(), developer_reply_by=self.owner,
        )
        rev_high = Review.objects.create(application=self.app, user=reviewer2, rating=5, text="Great on XP", status=Review.STATUS_APPROVED)
        Review.objects.create(application=self.app, user=make_user("pending-u", "pending@example.test"), rating=1, text="Pending", status=Review.STATUS_PENDING)
        Review.objects.create(application=self.app, user=make_user("rejected-u", "rejected@example.test"), rating=1, text="Rejected", status=Review.STATUS_REJECTED)

        app_detail = self.client.get(f"/v3/apps/{self.app.pk}/")
        self.assertEqual((app_detail.data["rating"], app_detail.data["reviews_count"], app_detail.data["allow_reviews"]), (3.5, 2, True))

        listed = self.client.get(f"/v3/apps/{self.app.pk}/reviews/")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual([item["id"] for item in listed.data["results"]], [rev_high.pk, rev_low.pk])
        first_item = listed.data["results"][1]
        self.assertEqual((first_item["app_id"], first_item["status"], first_item["developer_reply"]), (self.app.pk, Review.STATUS_APPROVED, "Working on a fix"))
        self.assertTrue(first_item["developer_reply_at"].endswith("Z"))
        self.assertEqual(first_item["developer_reply_by"]["id"], self.owner.pk)
        self.assertTrue(first_item["user"]["avatar_url"].startswith("https://"))
        for hidden_field in ("ai_score", "ai_flags", "ai_reason", "ai_raw_response", "moderation_note"):
            self.assertNotIn(hidden_field, first_item)

        self.assertEqual([i["id"] for i in self.client.get(f"/v3/apps/{self.app.pk}/reviews/", {"rating": 5}).data["results"]], [rev_high.pk])
        self.assertEqual([i["id"] for i in self.client.get(f"/v3/apps/{self.app.pk}/reviews/", {"ordering": "rating", "limit": 1, "offset": 1}).data["results"]], [rev_high.pk])
        invalid = self.client.get(f"/v3/apps/{self.app.pk}/reviews/", {"rating": 6, "ordering": "unknown"})
        self.assertEqual((invalid.status_code, invalid["Content-Type"]), (400, "application/problem+json"))

        dmca_app = make_app(self.owner, "DMCA App", "", is_under_dmca=True)
        self.assertEqual(self.client.get(f"/v3/apps/{self.private.pk}/reviews/").status_code, 404)
        self.assertEqual(self.client.get(f"/v3/apps/{dmca_app.pk}/reviews/").status_code, 404)

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_tokens(self.owner)['access']}")
        self.assertEqual(self.client.get(f"/v3/apps/{self.private.pk}/reviews/").status_code, 200)
        self.client.credentials()

        batch = self.client.post("/v3/batch/", {"requests": [
            {"id": "reviews", "operation": "v3_apps_reviews_list", "params": {"pk": self.app.pk}},
            {"id": "write", "operation": "v3_apps_reviews_me_upsert", "params": {"pk": self.app.pk}},
        ]}, format="json")
        self.assertEqual(batch.data["results"][0]["body"], listed.data)
        self.assertEqual((batch.data["results"][1]["status"], batch.data["results"][1]["body"]["code"]), (400, "unknown_operation"))

        with CaptureQueriesContext(connection) as before_extra:
            self.assertEqual(self.client.get(f"/v3/apps/{self.app.pk}/reviews/").status_code, 200)
        for idx in range(5):
            Review.objects.create(
                application=self.app, user=make_user(f"extra-rev-{idx}"), rating=4, text=f"Extra {idx}",
                status=Review.STATUS_APPROVED, developer_reply="Thanks!", developer_reply_at=timezone.now(), developer_reply_by=self.owner,
            )
        with CaptureQueriesContext(connection) as after_extra:
            many = self.client.get(f"/v3/apps/{self.app.pk}/reviews/")
        self.assertEqual((many.status_code, many.data["count"]), (200, 7))
        self.assertEqual(len(after_extra), len(before_extra))

    def test_app_badges_and_distribution_release_description_in_v3(self):
        for lang, badge_name, desc in (("en", "Editor's Choice", "Initial release"), ("ru", "Выбор редакции", "Первый выпуск")):
            with self.subTest(lang=lang):
                app = self.client.get(f"/v3/apps/{self.app.pk}/", HTTP_ACCEPT_LANGUAGE=lang).data
                self.assertEqual((app["badges"][0]["id"], app["badges"][0]["name"]), (self.badge.pk, badge_name))
                dist = self.client.get(f"/v3/distributions/{self.distribution.pk}/", HTTP_ACCEPT_LANGUAGE=lang).data
                self.assertEqual(dist["release_description"], desc)

        batch = self.client.post("/v3/batch/", {"requests": [
            {"id": "app", "operation": "v3_apps_retrieve", "params": {"pk": self.app.pk}},
            {"id": "dists", "operation": "v3_apps_distributions_list", "params": {"pk": self.app.pk}},
        ]}, format="json", HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(batch.data["results"][0]["body"]["badges"][0]["name"], "Editor's Choice")
        self.assertEqual(batch.data["results"][1]["body"]["results"][0]["release_description"], "Initial release")

    def test_v3_distribution_exposes_pfn_and_dependencies_without_n_plus_one(self):
        wp10 = make_platform("windows_10_mobile", "Windows 10 Mobile")
        dep_app = make_app(self.owner, "VCLibs", "", price=0, platforms=(wp10,))
        dep_dist = make_distribution(
            dep_app, wp10, "14.0", "https://example.test/vclibs.appx",
            package_family_name="Microsoft.VCLibs.140.00_8wekyb3d8bbwe", add_m2m=True,
        )
        hidden_dist = make_distribution(
            self.private, wp10, "1.0", "https://example.test/hidden.appx",
            package_family_name="Hidden.Dep_8wekyb3d8bbwe",
        )
        wp_app = make_app(self.owner, "WP App", "", price=0, platforms=(wp10,))
        wp_dist = make_distribution(
            wp_app, wp10, "1.0", "https://example.test/wpapp.appxbundle",
            package_family_name="WP.App_8wekyb3d8bbwe", add_m2m=True,
        )
        wp_dist.dependencies.add(dep_dist, hidden_dist)

        detail = self.client.get(f"/v3/distributions/{wp_dist.pk}/")
        self.assertEqual((detail.status_code, detail.data["package_family_name"], len(detail.data["dependencies"])), (200, "WP.App_8wekyb3d8bbwe", 1))
        dep_payload = detail.data["dependencies"][0]
        self.assertEqual(dep_payload["id"], dep_dist.pk)
        self.assertEqual(dep_payload["package_family_name"], "Microsoft.VCLibs.140.00_8wekyb3d8bbwe")
        self.assertTrue(dep_payload["has_download"])
        self.assertEqual(self.client.get(dep_payload["download_url"]).status_code, 302)

        v2_detail = self.client.get(f"/v2/distribution/{wp_dist.pk}/")
        self.assertNotIn("package_family_name", v2_detail.data)
        self.assertNotIn("dependencies", v2_detail.data)

        with CaptureQueriesContext(connection) as before:
            self.client.get(f"/v3/apps/{wp_app.pk}/distributions/")
        for i in range(4):
            extra_dep = make_distribution(dep_app, wp10, f"14.{i + 1}", f"https://example.test/vclibs-{i}.appx", package_family_name="Microsoft.VCLibs.140.00_8wekyb3d8bbwe", add_m2m=True)
            extra_dist = make_distribution(wp_app, wp10, f"1.{i + 1}", f"https://example.test/wpapp-{i}.appxbundle", package_family_name="WP.App_8wekyb3d8bbwe", add_m2m=True)
            extra_dist.dependencies.add(extra_dep)
        with CaptureQueriesContext(connection) as after:
            listed = self.client.get(f"/v3/apps/{wp_app.pk}/distributions/")
        self.assertEqual((listed.status_code, listed.data["count"]), (200, 5))
        self.assertEqual(len(after), len(before))


@override_settings(ROOT_URLCONF="lunastore.urls_api")
class V3SchemaContractTests(SimpleTestCase):
    def test_versioned_schema_and_batch_operations(self):
        schema = SchemaGenerator(patterns=urlpatterns).get_schema(public=True)
        validate_schema(schema)
        self.assertTrue(all(path.startswith("/v3/") for path in schema["paths"]))
        operations = {op["operationId"]: op for methods in schema["paths"].values() for op in methods.values()}
        self.assertTrue(BATCH_OPERATIONS.keys() <= operations.keys())

        components = schema["components"]["schemas"]
        for hidden_field in ("ai_score", "ai_flags", "ai_reason", "ai_raw_response", "moderated_by", "moderation_note"):
            self.assertNotIn(hidden_field, components["V3Review"]["properties"])

        for op_id in (
            "v3_collections_apps_add", "v3_collections_apps_remove",
            "v3_me_likes_add", "v3_me_likes_remove",
            "v3_apps_reviews_me_upsert", "v3_apps_reviews_me_delete",
        ):
            self.assertIn({"jwtAuth": []}, operations[op_id]["security"])

        for url, expected_status, media in (
            ("/v3/health/", 200, "application/json"),
            ("/v3/apps/?limit=101", 400, "application/problem+json"),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                definition = schema["paths"][url.split("?")[0]]["get"]["responses"][str(expected_status)]
                self.assertEqual((response.status_code, response["Content-Type"]), (expected_status, media))
                validate(response.json(), {**definition["content"][media]["schema"], "components": schema["components"]})

    def test_v2_nested_app_lists_document_the_actual_response(self):
        from lunastore.urls_api import v2_patterns

        schema = SchemaGenerator(patterns=v2_patterns).get_schema(public=True)
        validate_schema(schema)
        components = schema["components"]["schemas"]
        self.assertIn("jwtAuth", schema["components"]["securitySchemes"])
        for url in ("/v2/category/{id}/apps/", "/v2/collection/{id}/apps/"):
            with self.subTest(url=url):
                payload = schema["paths"][url]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
                page = components[payload["$ref"].rsplit("/", 1)[-1]]
                entry = page["properties"]["results"]["items"]["$ref"].rsplit("/", 1)[-1]
                self.assertIn("title", components[entry]["properties"])
