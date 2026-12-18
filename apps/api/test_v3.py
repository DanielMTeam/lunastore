from unittest.mock import patch

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.api.authentication import CustomJWTAuthentication
from apps.api.token_sessions import issue_tokens
from apps.api.v3.batch import MAX_BATCH_BYTES
from apps.marketplace.models import (
    Application, Badge, Category, Collection, CollectionItem, Distribution, Platform, Review,
)
from apps.user.models import User


@override_settings(ROOT_URLCONF="lunastore.urls_api", MEILISEARCH_ENABLED=False)
class CatalogContractTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user(username="publisher")
        cls.platform = Platform.objects.create(code="mobile", name="Windows Mobile")
        cls.category = Category.objects.create(name="Utilities", icon="util")
        cls.badge = Badge.objects.create(
            name_ru="Выбор редакции",
            name_en="Editor's Choice",
            predefined_style="editor_choice",
            icon_class="award",
            bg_color="#123456",
            text_color="#ffffff",
            border_color="#000000",
        )
        cls.app = Application.objects.create(user=cls.owner, title="Mobile Cleaner", price=0)
        cls.app.platforms.add(cls.platform)
        cls.app.categories.add(cls.category)
        cls.app.badges.add(cls.badge)
        cls.distribution = Distribution.objects.create(
            app=cls.app,
            version="1.0",
            changelog_ru="Первый выпуск",
            changelog_en="Initial release",
            url="https://example.test/cleaner.zip",
            platform=cls.platform,
        )
        cls.private = Application.objects.create(user=cls.owner, title="Hidden Cleaner", is_private=True)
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
        link = distributions.data["results"][0]["download_url"]
        self.assertEqual(self.client.get(link).status_code, 302)

    def test_collection_owner_filter_and_apps(self):
        response = self.client.get("/v3/collections/", {"user_id": self.owner.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["results"][0]["items_count"], 1)
        apps = self.client.get(f"/v3/collections/{self.collection.pk}/apps/")
        self.assertEqual(apps.data["results"][0]["id"], self.app.pk)

    def test_errors_follow_problem_details(self):
        response = self.client.get("/v3/apps/", {"limit": "101", "author": "invalid"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response["Content-Type"], "application/problem+json")
        self.assertEqual(response.data["code"], "validation_error")
        self.assertEqual({error["path"] for error in response.data["errors"]}, {"limit", "author"})
        response = self.client.get(f"/v3/apps/{self.private.pk}/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response["Content-Type"], "application/problem+json")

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
        with patch.object(
            CustomJWTAuthentication, "authenticate", autospec=True,
            side_effect=CustomJWTAuthentication.authenticate,
        ) as authenticate:
            response = self.client.post("/v3/batch/", {"requests": [
                {"id": "one", "operation": "v3_apps_retrieve", "params": params},
                {"id": "two", "operation": "v3_apps_retrieve", "params": params},
            ]}, format="json")
        self.assertEqual(direct.status_code, 200)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item["body"] for item in response.data["results"]], [direct.data, direct.data])
        authenticate.assert_called_once()

    @override_settings(LUNASPIRE_URL="//spire.example.test", LUNASPIRE_SECRET_KEY="test-signing-key-for-downloads-32")
    def test_v3_cdn_download_uses_https_and_disables_caching(self):
        self.distribution.cdn_file_id = "42"
        self.distribution.save(update_fields=["cdn_file_id"])
        response = self.client.get(
            f"/v3/distributions/{self.distribution.pk}/download/", HTTP_USER_AGENT="MSIE 6",
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("https://spire.example.test/cdn/download?token="))
        self.assertIn("no-store", response["Cache-Control"])

    def test_batch_rejects_empty_oversized_and_duplicate_ids(self):
        valid = {"id": "same", "operation": "v3_platforms_list"}
        for calls in ([], [valid, valid], [{**valid, "id": str(index)} for index in range(26)]):
            with self.subTest(length=len(calls)):
                response = self.client.post("/v3/batch/", {"requests": calls}, format="json")
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response["Content-Type"], "application/problem+json")

    def test_batch_rejects_oversized_body_before_json_parsing(self):
        response = self.client.generic("POST", "/v3/batch/", b" " * (MAX_BATCH_BYTES + 1), "application/json")
        self.assertEqual(response.status_code, 413, response.data)
        self.assertEqual(response.data["code"], "batch_too_large")

    @patch("apps.core.search.SearchService.search_application_ids", return_value=([], 0))
    def test_batch_limits_distinct_searches_without_blocking_browse(self, search):
        operations = [
            {"id": str(i), "operation": "v3_apps_list", "params": {"q": query}}
            for i, query in enumerate(("first", "second", "third"))
        ]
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
        self.assertEqual(item["status"], 503)
        self.assertEqual(item["body"]["code"], "batch_timeout")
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
        self.assertEqual(browse.data["count"], 1)
        self.assertEqual(browse.data["results"], [])
        search.return_value = ([], 1)
        response = self.client.get("/v3/apps/", {"q": "Cleaner", **params})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(search.call_args.kwargs["limit"], 1)
        self.assertEqual(search.call_args.kwargs["offset"], 1)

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
                "requests": [{"id": str(index), "operation": operation} for index, operation in enumerate(operations)],
            }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item["body"] for item in response.data["results"]], [item.data for item in responses])

        def catalog_reads(queries):
            return sum(
                query["sql"].startswith("SELECT")
                and "pg_settings" not in query["sql"]
                and "set_config" not in query["sql"]
                for query in queries
            )

        self.assertLess(catalog_reads(bundled), catalog_reads(direct))
        self.assertLess(len(response.content), sum(len(item.content) for item in responses) + 100 * len(operations))

    def test_application_collection_membership_fields_and_cache_headers(self):
        other = User.objects.create_user(username="reader", email="reader@example.test")
        likes = Collection.objects.create(owner=other, title="Likes", is_system=True, is_public=True)
        custom = Collection.objects.create(owner=other, title="Favorites", is_public=False)
        deleted_col = Collection.objects.create(owner=other, title="Old", is_public=True)
        CollectionItem.objects.create(collection=likes, application=self.app)
        CollectionItem.objects.create(collection=custom, application=self.app)
        CollectionItem.objects.create(collection=deleted_col, application=self.app)
        deleted_col.delete()

        # Anonymous requests get empty membership and Vary: Authorization without no-store
        for path in (
            "/v3/apps/",
            f"/v3/apps/{self.app.pk}/",
            f"/v3/categories/{self.category.pk}/apps/",
            f"/v3/collections/{self.collection.pk}/apps/",
        ):
            with self.subTest(anonymous_path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertIn("Authorization", response.get("Vary", ""))
                card = response.data if "id" in response.data else response.data["results"][0]
                self.assertIs(card["in_collection"], False)
                self.assertIs(card["is_liked"], False)
                self.assertEqual(card["collection_ids"], [])

        # Authenticated user sees only their own active collections (ignoring deleted & others' collections)
        tokens = issue_tokens(other)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
        expected_ids = sorted([likes.pk, custom.pk])
        for path in (
            "/v3/apps/",
            f"/v3/apps/{self.app.pk}/",
            f"/v3/categories/{self.category.pk}/apps/",
            f"/v3/collections/{self.collection.pk}/apps/",
        ):
            with self.subTest(authenticated_path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertIn("no-store", response["Cache-Control"])
                self.assertIn("Authorization", response.get("Vary", ""))
                card = response.data if "id" in response.data else response.data["results"][0]
                self.assertIs(card["in_collection"], True)
                self.assertIs(card["is_liked"], True)
                self.assertEqual(card["collection_ids"], expected_ids)

        # Owner has app in custom collection only (not system likes)
        owner_tokens = issue_tokens(self.owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {owner_tokens['access']}")
        detail = self.client.get(f"/v3/apps/{self.app.pk}/")
        self.assertIs(detail.data["in_collection"], True)
        self.assertIs(detail.data["is_liked"], False)
        self.assertEqual(detail.data["collection_ids"], [self.collection.pk])

        # Batch preserves authenticated membership fields and rejects write operations
        batch = self.client.post("/v3/batch/", {"requests": [
            {"id": "detail", "operation": "v3_apps_retrieve", "params": {"pk": self.app.pk}},
            {"id": "write", "operation": "v3_collections_apps_add", "params": {"pk": self.collection.pk}},
        ]}, format="json")
        self.assertEqual(batch.status_code, 200, batch.data)
        self.assertEqual(batch.data["results"][0]["body"]["collection_ids"], [self.collection.pk])
        self.assertEqual(batch.data["results"][1]["status"], 400)
        self.assertEqual(batch.data["results"][1]["body"]["code"], "unknown_operation")

    def test_application_list_collection_membership_avoids_n_plus_one(self):
        tokens = issue_tokens(self.owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")

        with CaptureQueriesContext(connection) as before:
            first = self.client.get("/v3/apps/")
        self.assertEqual(first.status_code, 200)

        for idx in range(5):
            extra = Application.objects.create(user=self.owner, title=f"Extra App {idx}", price=0)
            CollectionItem.objects.create(collection=self.collection, application=extra)

        with CaptureQueriesContext(connection) as after:
            second = self.client.get("/v3/apps/")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.data["count"], 6)
        self.assertEqual(len(after), len(before))

    def test_app_reviews_list_filters_visibility_batch_and_no_n_plus_one(self):
        reviewer1 = User.objects.create_user(username="rev1", email="rev1@example.test")
        reviewer2 = User.objects.create_user(username="rev2", email="rev2@example.test")
        User.objects.filter(pk=reviewer1.pk).update(avatar_path="cdn/rev1.png")

        rev_low = Review.objects.create(
            application=self.app,
            user=reviewer1,
            rating=2,
            text="Needs polish",
            status=Review.STATUS_APPROVED,
            developer_reply="Working on a fix",
            developer_reply_at=timezone.now(),
            developer_reply_by=self.owner,
        )
        rev_high = Review.objects.create(
            application=self.app,
            user=reviewer2,
            rating=5,
            text="Great on XP",
            status=Review.STATUS_APPROVED,
        )
        pending_user = User.objects.create_user(username="pending-u", email="pending@example.test")
        Review.objects.create(
            application=self.app,
            user=pending_user,
            rating=1,
            text="Pending moderation",
            status=Review.STATUS_PENDING,
        )
        rejected_user = User.objects.create_user(username="rejected-u", email="rejected@example.test")
        Review.objects.create(
            application=self.app,
            user=rejected_user,
            rating=1,
            text="Rejected review",
            status=Review.STATUS_REJECTED,
        )

        # rating summary on app card
        app_detail = self.client.get(f"/v3/apps/{self.app.pk}/")
        self.assertEqual(app_detail.status_code, 200)
        self.assertEqual(app_detail.data["rating"], 3.5)
        self.assertEqual(app_detail.data["reviews_count"], 2)
        self.assertIs(app_detail.data["allow_reviews"], True)

        # only approved reviews, no internal moderation fields
        listed = self.client.get(f"/v3/apps/{self.app.pk}/reviews/")
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data["count"], 2)
        self.assertEqual([item["id"] for item in listed.data["results"]], [rev_high.pk, rev_low.pk])
        first_item = listed.data["results"][1]
        self.assertEqual(first_item["app_id"], self.app.pk)
        self.assertEqual(first_item["status"], Review.STATUS_APPROVED)
        self.assertEqual(first_item["developer_reply"], "Working on a fix")
        self.assertTrue(first_item["developer_reply_at"].endswith("Z"))
        self.assertEqual(first_item["developer_reply_by"]["id"], self.owner.pk)
        self.assertTrue(first_item["user"]["avatar_url"].startswith("https://"))
        for hidden_field in ("ai_score", "ai_flags", "ai_reason", "ai_raw_response", "moderation_note"):
            self.assertNotIn(hidden_field, first_item)

        # filter & ordering
        filtered = self.client.get(f"/v3/apps/{self.app.pk}/reviews/", {"rating": 5})
        self.assertEqual([item["id"] for item in filtered.data["results"]], [rev_high.pk])
        ordered = self.client.get(f"/v3/apps/{self.app.pk}/reviews/", {"ordering": "rating", "limit": 1, "offset": 1})
        self.assertEqual([item["id"] for item in ordered.data["results"]], [rev_high.pk])

        invalid = self.client.get(f"/v3/apps/{self.app.pk}/reviews/", {"rating": 6, "ordering": "unknown"})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid["Content-Type"], "application/problem+json")

        # private / dmca apps
        dmca_app = Application.objects.create(user=self.owner, title="DMCA App", is_under_dmca=True)
        self.assertEqual(self.client.get(f"/v3/apps/{self.private.pk}/reviews/").status_code, 404)
        self.assertEqual(self.client.get(f"/v3/apps/{dmca_app.pk}/reviews/").status_code, 404)

        owner_tokens = issue_tokens(self.owner)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {owner_tokens['access']}")
        self.assertEqual(self.client.get(f"/v3/apps/{self.private.pk}/reviews/").status_code, 200)
        self.client.credentials()

        # batch allows read and blocks write
        batch = self.client.post("/v3/batch/", {"requests": [
            {"id": "reviews", "operation": "v3_apps_reviews_list", "params": {"pk": self.app.pk}},
            {"id": "write", "operation": "v3_apps_reviews_me_upsert", "params": {"pk": self.app.pk}},
            {"id": "delete", "operation": "v3_apps_reviews_me_delete", "params": {"pk": self.app.pk}},
        ]}, format="json")
        self.assertEqual(batch.status_code, 200, batch.data)
        self.assertEqual(batch.data["results"][0]["status"], 200)
        self.assertEqual(batch.data["results"][0]["body"], listed.data)
        self.assertEqual(batch.data["results"][1]["status"], 400)
        self.assertEqual(batch.data["results"][1]["body"]["code"], "unknown_operation")
        self.assertEqual(batch.data["results"][2]["status"], 400)
        self.assertEqual(batch.data["results"][2]["body"]["code"], "unknown_operation")

        # avoid n+1 on review list
        with CaptureQueriesContext(connection) as before_extra:
            self.assertEqual(self.client.get(f"/v3/apps/{self.app.pk}/reviews/").status_code, 200)
        for idx in range(5):
            extra_user = User.objects.create_user(username=f"extra-rev-{idx}", email=f"extra-rev-{idx}@example.test")
            Review.objects.create(
                application=self.app,
                user=extra_user,
                rating=4,
                text=f"Extra review {idx}",
                status=Review.STATUS_APPROVED,
                developer_reply="Thanks!",
                developer_reply_at=timezone.now(),
                developer_reply_by=self.owner,
            )
        with CaptureQueriesContext(connection) as after_extra:
            many = self.client.get(f"/v3/apps/{self.app.pk}/reviews/")
        self.assertEqual(many.status_code, 200)
        self.assertEqual(many.data["count"], 7)
        self.assertEqual(len(after_extra), len(before_extra))

    def test_app_badges_and_distribution_release_description_in_v3(self):
        app_en = self.client.get(f"/v3/apps/{self.app.pk}/", HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(app_en.status_code, 200, app_en.data)
        self.assertEqual(len(app_en.data["badges"]), 1)
        badge_data = app_en.data["badges"][0]
        self.assertEqual(badge_data["id"], self.badge.pk)
        self.assertEqual(badge_data["name"], "Editor's Choice")
        self.assertEqual(badge_data["predefined_style"], "editor_choice")
        self.assertEqual(badge_data["icon_class"], "award")
        self.assertEqual(badge_data["bg_color"], "#123456")
        self.assertEqual(badge_data["text_color"], "#ffffff")
        self.assertEqual(badge_data["border_color"], "#000000")

        app_ru = self.client.get(f"/v3/apps/{self.app.pk}/", HTTP_ACCEPT_LANGUAGE="ru")
        self.assertEqual(app_ru.status_code, 200)
        self.assertEqual(app_ru.data["badges"][0]["name"], "Выбор редакции")

        apps_list = self.client.get("/v3/apps/", HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(apps_list.status_code, 200)
        self.assertEqual(apps_list.data["results"][0]["badges"][0]["id"], self.badge.pk)

        dist_list_en = self.client.get(
            f"/v3/apps/{self.app.pk}/distributions/", HTTP_ACCEPT_LANGUAGE="en",
        )
        self.assertEqual(dist_list_en.status_code, 200, dist_list_en.data)
        self.assertEqual(dist_list_en.data["results"][0]["release_description"], "Initial release")

        dist_detail_ru = self.client.get(
            f"/v3/distributions/{self.distribution.pk}/", HTTP_ACCEPT_LANGUAGE="ru",
        )
        self.assertEqual(dist_detail_ru.status_code, 200, dist_detail_ru.data)
        self.assertEqual(dist_detail_ru.data["release_description"], "Первый выпуск")

        batch = self.client.post("/v3/batch/", {"requests": [
            {"id": "app", "operation": "v3_apps_retrieve", "params": {"pk": self.app.pk}},
            {"id": "dists", "operation": "v3_apps_distributions_list", "params": {"pk": self.app.pk}},
        ]}, format="json", HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(batch.status_code, 200, batch.data)
        self.assertEqual(batch.data["results"][0]["body"]["badges"][0]["name"], "Editor's Choice")
        self.assertEqual(
            batch.data["results"][1]["body"]["results"][0]["release_description"],
            "Initial release",
        )

    def test_v3_distribution_exposes_pfn_and_dependencies_without_n_plus_one(self):
        wp10, _ = Platform.objects.get_or_create(
            code="windows_10_mobile", defaults={"name": "Windows 10 Mobile"},
        )
        dep_app = Application.objects.create(user=self.owner, title="VCLibs", price=0)
        dep_app.platforms.add(wp10)
        dep_dist = Distribution.objects.create(
            app=dep_app,
            version="14.0",
            url="https://example.test/vclibs.appx",
            platform=wp10,
            package_family_name="Microsoft.VCLibs.140.00_8wekyb3d8bbwe",
        )
        dep_dist.platforms.add(wp10)

        hidden_dist = Distribution.objects.create(
            app=self.private,
            version="1.0",
            url="https://example.test/hidden.appx",
            platform=wp10,
            package_family_name="Hidden.Dep_8wekyb3d8bbwe",
        )

        wp_app = Application.objects.create(user=self.owner, title="WP App", price=0)
        wp_app.platforms.add(wp10)
        wp_dist = Distribution.objects.create(
            app=wp_app,
            version="1.0",
            url="https://example.test/wpapp.appxbundle",
            platform=wp10,
            package_family_name="WP.App_8wekyb3d8bbwe",
        )
        wp_dist.platforms.add(wp10)
        wp_dist.dependencies.add(dep_dist, hidden_dist)

        detail = self.client.get(f"/v3/distributions/{wp_dist.pk}/")
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["package_family_name"], "WP.App_8wekyb3d8bbwe")
        self.assertEqual(len(detail.data["dependencies"]), 1)
        dep_payload = detail.data["dependencies"][0]
        self.assertEqual(dep_payload["id"], dep_dist.pk)
        self.assertEqual(dep_payload["app"], dep_app.pk)
        self.assertEqual(dep_payload["app_title"], "VCLibs")
        self.assertEqual(dep_payload["package_family_name"], "Microsoft.VCLibs.140.00_8wekyb3d8bbwe")
        self.assertTrue(dep_payload["has_download"])
        self.assertIn(f"/v3/distributions/{dep_dist.pk}/download/", dep_payload["download_url"])
        self.assertEqual(self.client.get(dep_payload["download_url"]).status_code, 302)

        # v2 endpoint must not expose package_family_name or dependencies
        v2_detail = self.client.get(f"/v2/distribution/{wp_dist.pk}/")
        self.assertEqual(v2_detail.status_code, 200)
        self.assertNotIn("package_family_name", v2_detail.data)
        self.assertNotIn("dependencies", v2_detail.data)

        # query count must stay flat as more distributions with deps are listed
        with CaptureQueriesContext(connection) as before:
            self.client.get(f"/v3/apps/{wp_app.pk}/distributions/")
        for i in range(4):
            extra_dep = Distribution.objects.create(
                app=dep_app,
                version=f"14.{i + 1}",
                url=f"https://example.test/vclibs-{i}.appx",
                platform=wp10,
                package_family_name="Microsoft.VCLibs.140.00_8wekyb3d8bbwe",
            )
            extra_dep.platforms.add(wp10)
            extra_dist = Distribution.objects.create(
                app=wp_app,
                version=f"1.{i + 1}",
                url=f"https://example.test/wpapp-{i}.appxbundle",
                platform=wp10,
                package_family_name="WP.App_8wekyb3d8bbwe",
            )
            extra_dist.platforms.add(wp10)
            extra_dist.dependencies.add(extra_dep)
        with CaptureQueriesContext(connection) as after:
            listed = self.client.get(f"/v3/apps/{wp_app.pk}/distributions/")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.data["count"], 5)
        self.assertEqual(len(after), len(before))
