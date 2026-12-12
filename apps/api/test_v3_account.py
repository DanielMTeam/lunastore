from unittest.mock import patch

import jwt
import pyotp
import requests
from django.conf import settings
from django.test import override_settings
from rest_framework.test import APITestCase

from apps.api.token_sessions import issue_tokens
from apps.marketplace.models import Application, Collection, CollectionItem
from apps.user.models import User


@override_settings(ROOT_URLCONF="lunastore.urls_api", MEILISEARCH_ENABLED=False)
class AccountContractTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            username="mobile-user", email="mobile@example.test", password="mobile-test-password",
        )
        cls.other = User.objects.create_user(username="other-user", email="other@example.test")

    def authenticate_as(self, user):
        pair = issue_tokens(user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {pair['access']}")
        return pair

    def test_profile_is_read_only_and_uses_token_owner(self):
        url = "/v3/me/"
        self.assertEqual(self.client.get(url).status_code, 401)
        for user in (self.user, self.other):
            self.authenticate_as(user)
            profile = self.client.get(url, {"user_id": self.other.pk})
            self.assertEqual(profile.data["id"], user.pk)
            self.assertIn("no-store", profile["Cache-Control"])
        self.assertEqual(self.client.patch(url, {"username": "changed"}).status_code, 405)

    def test_login_rotate_and_revoke(self):
        login = self.client.post("/v3/auth/token/", {
            "username": self.user.username, "password": "mobile-test-password",
        }, format="json")
        self.assertEqual(login.status_code, 200, login.data)
        original = login.data
        refresh_url = "/v3/auth/token/refresh/"
        rotated = self.client.post(refresh_url, {"refresh": original["refresh"]}, format="json")
        self.assertEqual(rotated.status_code, 200, rotated.data)
        self.assertEqual(self.client.post(refresh_url, {"refresh": original["refresh"]}, format="json").status_code, 401)
        revoke = self.client.post("/v3/auth/token/revoke/", {"refresh": rotated.data["refresh"]}, format="json")
        self.assertEqual(revoke.status_code, 204, revoke.data)
        for access in (original["access"], rotated.data["access"]):
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")
            self.assertEqual(self.client.get("/v3/me/").status_code, 401)

    def test_login_supports_totp(self):
        self.user.totp_secret = pyotp.random_base32()
        self.user.totp_enabled = True
        self.user.save(update_fields=["totp_secret", "totp_enabled"])
        credentials = {"username": self.user.username, "password": "mobile-test-password"}
        url = "/v3/auth/token/"
        required = self.client.post(url, credentials, format="json")
        self.assertEqual(required.status_code, 401, required.data)
        credentials["totp_code"] = pyotp.TOTP(self.user.totp_secret).now()
        accepted = self.client.post(url, credentials, format="json")
        self.assertEqual(accepted.status_code, 200, accepted.data)

    @patch("apps.api.v3.account.NotificationService.mark_all_read")
    @patch("apps.api.v3.account.NotificationService.list_notifications")
    def test_notification_list_and_repeated_mark_are_scoped_to_owner(self, list_notifications, mark):
        self.authenticate_as(self.user)
        list_notifications.return_value = {
            "total": 2, "total_unread": 1, "data": [
                {"ID": 1, "Title": "Ready", "Content": "Download available", "Meta": {"type": "info"},
                 "CreatedAt": 1800000000, "ViewedAt": None},
            ],
        }
        url = "/v3/me/notifications/"
        result = self.client.get(url, {"limit": 1, "user_id": self.other.pk})
        self.assertEqual(result.status_code, 200, result.data)
        list_notifications.assert_called_once_with(self.user.pk, page=1, limit=1)
        mark.assert_not_called()
        self.assertEqual(result.data["unread_count"], 1)
        self.assertIsNone(result.data["results"][0]["read_at"])
        self.assertTrue(result.data["results"][0]["created_at"].endswith("Z"))
        self.assertTrue(result.data["next"].endswith("?page=2&limit=1"))
        for _ in range(2):
            marked = self.client.post(f"{url}mark-all-read/", {"user_id": self.other.pk}, format="json")
            self.assertEqual(marked.status_code, 204, marked.data)
        self.assertEqual([call.args for call in mark.call_args_list], [(self.user.pk,), (self.user.pk,)])

    @patch("apps.core.notifications.services.requests.request", side_effect=requests.Timeout)
    def test_lunaspire_timeout_returns_problem(self, upstream):
        self.authenticate_as(self.user)
        result = self.client.get("/v3/me/notifications/")
        self.assertEqual(result.status_code, 503, result.data)
        self.assertEqual(result.data["code"], "notifications_unavailable")
        self.assertEqual(result["Content-Type"], "application/problem+json")

    @override_settings(LUNASPIRE_SECRET_KEY="notifications-service-dummy-key-32")
    @patch("apps.core.notifications.services.requests.request")
    def test_upstream_rate_limit_preserves_retry_after_and_uses_service_token(self, upstream):
        self.authenticate_as(self.user)
        upstream.return_value.status_code = 429
        upstream.return_value.headers = {"Retry-After": "42"}
        for method, path in (
            (self.client.get, "/v3/me/notifications/"),
            (self.client.post, "/v3/me/notifications/mark-all-read/"),
        ):
            with self.subTest(path=path):
                result = method(path)
                self.assertEqual(result.status_code, 429)
                self.assertEqual(result["Retry-After"], "42")
                self.assertEqual(result.data["code"], "throttled")
                kwargs = upstream.call_args.kwargs
                self.assertNotIn("token", kwargs["params"])
                token = kwargs["headers"]["Authorization"].removeprefix("Bearer ")
                claims = jwt.decode(token, settings.LUNASPIRE_SECRET_KEY, algorithms=["HS256"])
                self.assertEqual(claims["type"], "notify-service")
                self.assertEqual(claims["user_id"], self.user.pk)

    def test_collection_membership_endpoints_require_auth(self):
        app = Application.objects.create(user=self.other, title="Public App")
        collection = Collection.objects.create(owner=self.user, title="Saved", is_public=True)
        for method, path in (
            (self.client.put, f"/v3/collections/{collection.pk}/apps/{app.pk}/"),
            (self.client.delete, f"/v3/collections/{collection.pk}/apps/{app.pk}/"),
            (self.client.put, f"/v3/me/likes/{app.pk}/"),
            (self.client.delete, f"/v3/me/likes/{app.pk}/"),
        ):
            with self.subTest(method=method.__name__, path=path):
                response = method(path)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response["Content-Type"], "application/problem+json")
                self.assertIn("WWW-Authenticate", response)

    @patch("apps.marketplace.services.collections.track_app_collection_remove")
    @patch("apps.marketplace.services.collections.track_app_collection_add")
    @patch("apps.marketplace.services.collections.track_collection_item_change")
    def test_collection_add_and_remove_idempotency_and_analytics(self, track_item, track_add, track_remove):
        app = Application.objects.create(user=self.other, title="Winamp")
        collection = Collection.objects.create(owner=self.user, title="Music", is_public=True)
        self.authenticate_as(self.user)
        url = f"/v3/collections/{collection.pk}/apps/{app.pk}/"

        # First PUT creates item and fires analytics once
        added = self.client.put(url)
        self.assertEqual(added.status_code, 200, added.data)
        self.assertIn("no-store", added["Cache-Control"])
        self.assertEqual(added.data, {
            "collection_id": collection.pk,
            "app_id": app.pk,
            "in_collection": True,
            "is_liked": False,
            "collection_ids": [collection.pk],
        })
        self.assertTrue(CollectionItem.objects.filter(collection=collection, application=app).exists())
        self.assertEqual(track_item.call_count, 1)
        self.assertEqual(track_add.call_count, 1)

        # Second PUT is idempotent and does not fire duplicate analytics
        repeated = self.client.put(url)
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(repeated.data, added.data)
        self.assertEqual(CollectionItem.objects.filter(collection=collection, application=app).count(), 1)
        self.assertEqual(track_item.call_count, 1)
        self.assertEqual(track_add.call_count, 1)

        # First DELETE removes item and fires removal analytics once
        removed = self.client.delete(url)
        self.assertEqual(removed.status_code, 200, removed.data)
        self.assertIn("no-store", removed["Cache-Control"])
        self.assertEqual(removed.data, {
            "collection_id": collection.pk,
            "app_id": app.pk,
            "in_collection": False,
            "is_liked": False,
            "collection_ids": [],
        })
        self.assertFalse(CollectionItem.objects.filter(collection=collection, application=app).exists())
        self.assertEqual(track_item.call_count, 2)
        self.assertEqual(track_remove.call_count, 1)

        # Second DELETE is idempotent and does not fire duplicate analytics
        repeated_del = self.client.delete(url)
        self.assertEqual(repeated_del.status_code, 200, repeated_del.data)
        self.assertEqual(repeated_del.data, removed.data)
        self.assertEqual(track_item.call_count, 2)
        self.assertEqual(track_remove.call_count, 1)

    def test_collection_permissions_visibility_and_cleanup(self):
        public_app = Application.objects.create(user=self.other, title="Public Tool")
        private_app = Application.objects.create(user=self.user, title="Private Tool", is_private=True)
        dmca_app = Application.objects.create(user=self.other, title="DMCA Tool", is_under_dmca=True)
        own_col = Collection.objects.create(owner=self.user, title="Mine", is_public=False)
        other_public = Collection.objects.create(owner=self.other, title="Other Public", is_public=True)
        other_private = Collection.objects.create(owner=self.other, title="Other Private", is_public=False)
        deleted_col = Collection.objects.create(owner=self.user, title="Deleted", is_public=True)
        deleted_col.delete()

        self.authenticate_as(self.user)

        # Cannot modify someone else's public collection (403)
        for method in (self.client.put, self.client.delete):
            res = method(f"/v3/collections/{other_public.pk}/apps/{public_app.pk}/")
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res["Content-Type"], "application/problem+json")

        # Cannot see or modify someone else's private collection or a soft-deleted collection (404)
        for col_id in (other_private.pk, deleted_col.pk, 9999999999999999999, 0):
            for method in (self.client.put, self.client.delete):
                res = method(f"/v3/collections/{col_id}/apps/{public_app.pk}/")
                self.assertEqual(res.status_code, 404, (col_id, method.__name__, res.data))
                self.assertEqual(res["Content-Type"], "application/problem+json")

        # Cannot add private, DMCA, nonexistent, or overflowing app IDs
        for bad_app_id in (private_app.pk, dmca_app.pk, 999999, 9999999999999999999, 0):
            res = self.client.put(f"/v3/collections/{own_col.pk}/apps/{bad_app_id}/")
            self.assertEqual(res.status_code, 404, (bad_app_id, res.data))
            self.assertEqual(res["Content-Type"], "application/problem+json")

        # Can remove an app that later became private/DMCA
        CollectionItem.objects.create(collection=own_col, application=private_app)
        cleanup = self.client.delete(f"/v3/collections/{own_col.pk}/apps/{private_app.pk}/")
        self.assertEqual(cleanup.status_code, 200, cleanup.data)
        self.assertFalse(CollectionItem.objects.filter(collection=own_col, application=private_app).exists())

    def test_me_likes_lazy_creation_and_coexistence_with_custom_collections(self):
        app = Application.objects.create(user=self.other, title="Retro Browser")
        custom = Collection.objects.create(owner=self.user, title="Browsers", is_public=True)
        self.authenticate_as(self.user)

        # DELETE before any likes collection exists does not create an empty collection
        before_like = self.client.delete(f"/v3/me/likes/{app.pk}/")
        self.assertEqual(before_like.status_code, 200, before_like.data)
        self.assertEqual(before_like.data, {
            "collection_id": None,
            "app_id": app.pk,
            "in_collection": False,
            "is_liked": False,
            "collection_ids": [],
        })
        self.assertFalse(Collection.objects.filter(owner=self.user, is_system=True).exists())

        # PUT creates system likes collection lazily and adds the app
        liked = self.client.put(f"/v3/me/likes/{app.pk}/")
        self.assertEqual(liked.status_code, 200, liked.data)
        likes_col = Collection.objects.get(owner=self.user, is_system=True)
        self.assertEqual(liked.data, {
            "collection_id": likes_col.pk,
            "app_id": app.pk,
            "in_collection": True,
            "is_liked": True,
            "collection_ids": [likes_col.pk],
        })

        # Add to custom collection too
        in_both = self.client.put(f"/v3/collections/{custom.pk}/apps/{app.pk}/")
        self.assertEqual(in_both.status_code, 200, in_both.data)
        self.assertEqual(in_both.data, {
            "collection_id": custom.pk,
            "app_id": app.pk,
            "in_collection": True,
            "is_liked": True,
            "collection_ids": sorted([custom.pk, likes_col.pk]),
        })

        # Unliking keeps in_collection=True because app is still in custom collection
        unliked = self.client.delete(f"/v3/me/likes/{app.pk}/")
        self.assertEqual(unliked.status_code, 200, unliked.data)
        self.assertEqual(unliked.data, {
            "collection_id": likes_col.pk,
            "app_id": app.pk,
            "in_collection": True,
            "is_liked": False,
            "collection_ids": [custom.pk],
        })

        # Reflects immediately on GET /v3/apps/{id}/
        detail = self.client.get(f"/v3/apps/{app.pk}/")
        self.assertIs(detail.data["in_collection"], True)
        self.assertIs(detail.data["is_liked"], False)
        self.assertEqual(detail.data["collection_ids"], [custom.pk])
