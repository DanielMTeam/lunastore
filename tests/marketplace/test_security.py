"""Consolidated marketplace RBAC, TOCTOU, concurrency, security, and screenshot-form tests."""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import jwt
from constance.test import override_config
from django.conf import settings
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import AnonymousUser, Group
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connections, transaction
from django.forms.utils import ErrorDict
from django.template import Context, Template
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.core.mixins import CDNTokenValidationMixin
from apps.marketplace.admin import ApplicationAdmin
from apps.marketplace.admin_comparison import comparison_rows
from apps.marketplace.admin_preview import build_app_request_preview
from apps.marketplace.forms import AppCreateForm, AppScreenshotForm, BaseDistributionForm, DelegatedAppEditForm
from apps.marketplace.models import (
    AppEditRequests,
    Application,
    ApplicationAccess,
    Badge,
    Collection,
    CollectionItem,
    Distribution,
    DistributionCreateRequests,
    DistributionEditRequests,
)
from apps.marketplace.services.access import application_role, can_manage_app, set_application_access
from apps.marketplace.services.moderation import (
    approve_app_edit_request,
    approve_dist_create_request,
    approve_dist_edit_request,
    auto_approve_request,
)
from apps.marketplace.services.visibility import can_access_private_app, can_view_app
from apps.user.models import User, UserBan
from tests.helpers import (
    MARKETPLACE_TEST_SETTINGS,
    MarketplaceTestCase,
    make_app,
    make_category,
    make_distribution,
    make_platform,
    make_user,
)


@override_settings(
    **{
        **MARKETPLACE_TEST_SETTINGS,
        "LUNASPIRE_SECRET_KEY": "application-access-test-secret-32-bytes",
        "LUNASPIRE_URL": "//spire.example.test",
    }
)
class ApplicationAccessTests(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("owner", password="password")
        cls.admin = make_user("appadmin", "admin@example.test", "password")
        cls.editor = make_user("editor", password="password")
        cls.other = make_user("other", password="password")
        cls.platform = make_platform("windows_xp", "Windows XP")
        cls.app = make_app(cls.owner, "Test app", "Description", platforms=(cls.platform,))
        cls.second = make_app(cls.owner, "Second app")
        cls.dist = make_distribution(cls.app, cls.platform, version="1.0", url="https://example.test/app.zip")
        cls.category = make_category("Tools")
        for user, role in ((cls.admin, "admin"), (cls.editor, "editor")):
            ApplicationAccess.objects.create(application=cls.app, user=user, role=role, granted_by=cls.owner)

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)

    def edit_data(self, **extra):
        return {
            "title_ru": "Updated", "description_ru": "New description", "price": "0",
            "categories": [self.category.pk], "platforms": [self.platform.pk], **extra,
        }

    def app_request(self, user=None, origin="admin", **extra):
        req = AppEditRequests.objects.create(
            target_application=self.app, user=user or self.admin, request_origin=origin,
            title="Updated", description="New description", **extra,
        )
        req.platforms.add(self.platform)
        return req

    def test_capability_matrix_and_application_isolation(self):
        for user, expected in (
            (self.owner, (True, True, True)), (self.admin, (True, True, False)),
            (self.editor, (True, False, False)), (self.other, (False, False, False)),
            (AnonymousUser(), (False, False, False)),
        ):
            with self.subTest(user=user):
                self.assertEqual(tuple(can_manage_app(self.app, user, cap) for cap in ("info", "files", "rights")), expected)
        self.assertFalse(can_manage_app(self.second, self.admin))
        self.assertFalse(can_manage_app(self.second, self.editor))

    def test_banned_inactive_and_deleted_accounts_have_no_access(self):
        ban = UserBan.objects.create(user=self.admin, is_permanent=True, reason="Test")
        self.assertIsNone(application_role(self.app, self.admin))
        ban.is_permanent = False
        ban.expires_at = timezone.now() - timedelta(seconds=1)
        ban.save()
        self.assertEqual(application_role(self.app, self.admin), "admin")
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        self.assertIsNone(application_role(self.app, self.admin))
        User.objects.filter(pk=self.admin.pk).update(is_active=True, deleted=timezone.now())
        self.assertIsNone(application_role(self.app, self.admin))

    def test_owner_can_add_change_and_revoke_without_duplicates(self):
        url = reverse("app_rights_add", kwargs={"pk": self.app.pk})
        self.assertEqual(self.client.get(url).status_code, 200)
        for role in ("editor", "admin", "admin"):
            self.assertEqual(self.client.post(url, {"username": self.other.username, "role": role}).status_code, 302)
        self.assertEqual(ApplicationAccess.objects.filter(application=self.app, user=self.other).count(), 1)
        edit = reverse("app_rights_edit", kwargs={"pk": self.app.pk, "user_id": self.other.pk})
        self.assertEqual(self.client.post(edit, {"role": "none"}).status_code, 302)
        self.assertFalse(ApplicationAccess.objects.filter(application=self.app, user=self.other).exists())
        self.assertTrue(LogEntry.objects.filter(change_message__contains="Application access:").exists())

    def test_owner_unknown_user_and_invalid_role_are_rejected(self):
        url = reverse("app_rights_add", kwargs={"pk": self.app.pk})
        for data in (
            {"username": self.owner.username, "role": "admin"},
            {"username": "missing", "role": "editor"},
            {"username": self.other.username, "role": "owner"},
        ):
            response = self.client.post(url, data)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["form"].errors)
        self.assertFalse(ApplicationAccess.objects.filter(user=self.owner).exists())

    def test_none_role_is_only_available_when_editing(self):
        add_url = reverse("app_rights_add", kwargs={"pk": self.app.pk})
        edit_url = reverse("app_rights_edit", kwargs={"pk": self.app.pk, "user_id": self.editor.pk})
        self.assertNotContains(self.client.get(add_url), 'value="none"')
        self.assertContains(self.client.get(edit_url), 'value="none"')
        response = self.client.post(add_url, {"username": self.editor.username, "role": "none"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertTrue(ApplicationAccess.objects.filter(application=self.app, user=self.editor).exists())

    def test_only_owner_can_manage_members(self):
        for user in (self.admin, self.editor, self.other):
            self.client.force_login(user)
            for route in ("app_rights", "app_rights_add"):
                url = reverse(route, kwargs={"pk": self.app.pk})
                self.assertEqual(self.client.get(url).status_code, 403)
                self.assertEqual(self.client.post(url, {"username": self.other.username, "role": "admin"}).status_code, 403)

    def test_csrf_and_get_do_not_change_membership(self):
        url = reverse("app_rights_add", kwargs={"pk": self.app.pk})
        self.client.get(url, {"username": self.other.username, "role": "admin"})
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.owner)
        self.assertEqual(csrf_client.post(url, {"username": self.other.username, "role": "admin"}).status_code, 403)
        self.assertFalse(ApplicationAccess.objects.filter(user=self.other).exists())

    def test_database_rejects_duplicate_and_unknown_roles(self):
        for role in ("admin", "owner"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                ApplicationAccess.objects.create(
                    application=self.app, user=self.admin if role == "admin" else self.other, role=role,
                )

    def test_delegated_apps_and_role_in_settings(self):
        self.client.force_login(self.editor)
        response = self.client.get(reverse("settings_apps"))
        self.assertEqual(list(response.context["managed_apps"]), [self.app])
        self.assertNotContains(response, "Second app")

    def test_settings_survives_revocation_after_app_query(self):
        self.client.force_login(self.editor)
        revoked = False

        def revoke_after_app_query(execute, sql, params, many, context):
            nonlocal revoked
            result = execute(sql, params, many, context)
            if not revoked and sql.startswith("SELECT") and 'FROM "marketplace_application"' in sql:
                revoked = True
                set_application_access(self.app.pk, self.owner, self.editor, "none")
            return result

        with connections["default"].execute_wrapper(revoke_after_app_query):
            response = self.client.get(reverse("settings_apps"))
        self.assertTrue(revoked)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(self.client.get(reverse("settings_apps")).context["managed_apps"]), [])

    def test_editor_form_hides_files_screenshots_settings_and_rights(self):
        self.client.force_login(self.editor)
        response = self.client.get(reverse("edit_app_info", kwargs={"pk": self.app.pk}))
        self.assertEqual(response.status_code, 200)
        for field in ("is_private", "allow_reviews", "upload_screenshots", "cdn_screenshots_tokens"):
            self.assertNotIn(field, response.context["form"].fields)
        for route in ("app_rights", "community_access"):
            self.assertNotContains(response, reverse(route, kwargs={"pk": self.app.pk}))

    def test_application_forms_include_upload_confirmation_fields(self):
        group, _ = Group.objects.get_or_create(name="Разработчики")
        self.owner.groups.add(group)
        for url in (reverse("app_add"), reverse("edit_app_info", kwargs={"pk": self.app.pk})):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            for field in ("cdn_icon_confirm_token", "cdn_screenshots_tokens"):
                self.assertContains(response, f'name="{field}"')

    def test_edit_without_screenshot_data_preserves_existing_screenshots(self):
        self.app.screenshots = ["screenshots/original.png"]
        self.app.save()
        self.assertEqual(self.client.post(reverse("edit_app_info", kwargs={"pk": self.app.pk}), self.edit_data()).status_code, 302)
        self.assertEqual(AppEditRequests.objects.get(target_application=self.app).screenshots, self.app.screenshots)

    def test_owner_edit_request_preserves_existing_and_concurrently_added_badges(self):
        badge1 = Badge.objects.create(name="Editor's Choice", predefined_style="editor_choice")
        badge2 = Badge.objects.create(name="Verified", predefined_style="verified")
        self.app.badges.add(badge1)
        response = self.client.post(reverse("edit_app_info", kwargs={"pk": self.app.pk}), self.edit_data(title_ru="Updated title"))
        self.assertEqual(response.status_code, 302)
        req = AppEditRequests.objects.get(target_application=self.app)
        self.assertEqual(list(req.badges.values_list("pk", flat=True)), [badge1.pk])
        rows = comparison_rows(req)
        self.assertFalse(any("Editor's Choice" in str(r["current"]) or "Editor's Choice" in str(r["proposed"]) for r in rows))
        self.assertIn(badge1, build_app_request_preview(None, req)["badges"])
        self.app.badges.add(badge2)
        with patch("apps.marketplace.services.moderation.send_notification"):
            self.assertIsNotNone(approve_app_edit_request(req, actor=self.owner))
        self.app.refresh_from_db()
        self.assertCountEqual(self.app.badges.values_list("pk", flat=True), [badge1.pk, badge2.pk])

    def test_trusted_owner_auto_approved_edit_preserves_badges(self):
        badge = Badge.objects.create(name="Exclusive", predefined_style="exclusive")
        self.app.badges.add(badge)
        self.owner.is_trusted = True
        self.owner.save(update_fields=["is_trusted"])
        with (
            patch("apps.marketplace.services.moderation.send_notification"),
            patch("apps.marketplace.services.moderation.TelegramLogger.request_approved"),
        ):
            response = self.client.post(
                reverse("edit_app_info", kwargs={"pk": self.app.pk}), self.edit_data(title_ru="Auto updated title"),
            )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(AppEditRequests.objects.filter(target_application=self.app).exists())
        self.app.refresh_from_db()
        self.assertEqual(self.app.title_ru, "Auto updated title")
        self.assertEqual(list(self.app.badges.values_list("pk", flat=True)), [badge.pk])

    def test_legacy_pending_owner_edit_request_with_empty_badges_preserves_app_badges(self):
        badge = Badge.objects.create(name="Legacy Badge", predefined_style="custom")
        self.app.badges.add(badge)
        req = AppEditRequests.objects.create(
            user=self.owner, target_application=self.app, title_ru="Legacy Edit",
            description_ru="Legacy description", request_origin="owner",
        )
        req.platforms.add(self.platform)
        rows = comparison_rows(req)
        self.assertFalse(any("Legacy Badge" in str(r["current"]) or "Legacy Badge" in str(r["proposed"]) for r in rows))
        self.assertIn(badge, build_app_request_preview(None, req)["badges"])
        with patch("apps.marketplace.services.moderation.send_notification"):
            self.assertIsNotNone(approve_app_edit_request(req, actor=self.owner))
        self.app.refresh_from_db()
        self.assertEqual(list(self.app.badges.values_list("pk", flat=True)), [badge.pk])

    def test_editor_forged_fields_cannot_change_screenshots_or_settings(self):
        self.app.screenshots = ["screenshots/original.png"]
        self.app.save()
        self.client.force_login(self.editor)
        response = self.client.post(reverse("edit_app_info", kwargs={"pk": self.app.pk}), self.edit_data(
            is_private="on", allow_reviews="", cdn_screenshots_data='["forged.png"]',
            cdn_screenshots_tokens='["invalid-token"]', allow_community_distributions="on",
        ))
        self.assertEqual(response.status_code, 302)
        req = AppEditRequests.objects.get(target_application=self.app)
        self.assertEqual(req.request_origin, "editor")
        self.assertEqual(req.screenshots, ["screenshots/original.png"])
        self.app.screenshots = ["screenshots/current.png"]
        self.app.is_private = True
        self.app.allow_reviews = False
        self.app.save()
        with patch("apps.marketplace.services.moderation.send_notification"):
            self.assertIsNotNone(approve_app_edit_request(req, actor=self.owner))
        self.app.refresh_from_db()
        self.assertEqual(self.app.screenshots, ["screenshots/current.png"])
        self.assertTrue(self.app.is_private)
        self.assertFalse(self.app.allow_reviews)
        self.assertFalse(self.app.allow_community_distributions)

    def test_editor_cannot_manage_distributions_even_with_developer_status(self):
        self.editor.groups.add(Group.objects.get_or_create(name="Разработчики")[0])
        self.app.allow_community_distributions = True
        self.app.save()
        self.client.force_login(self.editor)
        for url in (
            reverse("manage_distributions") + f"?id={self.app.pk}",
            reverse("distribution_edit", kwargs={"dist_pk": self.dist.pk}),
            reverse("distribution_create", kwargs={"app_id": self.app.pk}),
        ):
            self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(reverse("distribution_delete", kwargs={"dist_pk": self.dist.pk})).status_code, 403)

    def test_editor_does_not_see_community_release_actions(self):
        self.editor.groups.add(Group.objects.get_or_create(name="Разработчики")[0])
        self.app.allow_community_distributions = True
        self.app.save()
        self.client.force_login(self.editor)
        response = self.client.get(reverse("download") + f"?id={self.app.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, reverse("distribution_create", kwargs={"app_id": self.app.pk}))
        self.assertNotContains(response, reverse("distribution_edit", kwargs={"dist_pk": self.dist.pk}))

    def test_editor_grant_during_community_release_validation_prevents_save(self):
        self.other.groups.add(Group.objects.get_or_create(name="Разработчики")[0])
        self.app.allow_community_distributions = True
        self.app.save()
        self.client.force_login(self.other)
        original_clean = BaseDistributionForm.clean

        def grant_editor_during_validation(form):
            result = original_clean(form)
            set_application_access(self.app.pk, self.owner, self.other, "editor")
            return result

        for route, kwargs, model in (
            ("distribution_create", {"app_id": self.app.pk}, DistributionCreateRequests),
            ("distribution_edit", {"dist_pk": self.dist.pk}, DistributionEditRequests),
        ):
            with self.subTest(route=route):
                set_application_access(self.app.pk, self.owner, self.other, "none")
                with patch.object(BaseDistributionForm, "clean", grant_editor_during_validation):
                    response = self.client.post(reverse(route, kwargs=kwargs), {
                        "version": "2.0", "url": "https://example.test/new.zip", "lunabox_type": "file",
                        "platform": self.platform.pk,
                    })
                self.assertEqual(response.status_code, 403)
                self.assertFalse(model.objects.filter(app=self.app, user=self.other).exists())

    def test_editor_cannot_approve_earlier_community_release_requests(self):
        self.other.groups.add(Group.objects.get_or_create(name="Разработчики")[0])
        self.app.allow_community_distributions = True
        self.app.save()
        create = DistributionCreateRequests.objects.create(
            app=self.app, user=self.other, platform=self.platform, version="2", request_origin="community",
        )
        edit = DistributionEditRequests.objects.create(
            app=self.app, target_distribution=self.dist, user=self.other, platform=self.platform,
            version="3", request_origin="community",
        )
        set_application_access(self.app.pk, self.owner, self.other, "editor")
        self.assertIsNone(approve_dist_create_request(create, actor=self.owner))
        self.assertIsNone(approve_dist_edit_request(edit, actor=self.owner))
        self.dist.refresh_from_db()
        self.assertEqual(self.dist.version, "1.0")
        self.assertEqual(Distribution.objects.filter(app=self.app).count(), 1)

    def test_capabilities_reuse_loaded_app_and_queries_across_included_templates(self):
        template = Template(
            '{% load app_access %}{% app_capabilities app user as first %}'
            '{% include "includes/app_management_tabs.html" with app=app user=user request=request only %}'
            '{% app_capabilities app.pk user as second %}{{ first.role }}:{{ second.role }}'
        )
        context = Context({"request": RequestFactory().get("/"), "app": self.app, "user": self.editor})
        with self.assertNumQueries(3):
            rendered = template.render(context)
        self.assertIn("editor:editor", rendered)

    def test_presentation_cache_does_not_cache_authorization_or_other_requests(self):
        from apps.marketplace.templatetags.app_access import app_capabilities

        context = Context({"request": RequestFactory().get("/")})
        self.assertTrue(app_capabilities(context, self.app, self.admin)["files"])
        set_application_access(self.app.pk, self.owner, self.admin, "editor")
        self.assertFalse(can_manage_app(self.app, self.admin, "files"))
        self.assertFalse(app_capabilities(Context({"request": RequestFactory().get("/")}), self.app, self.admin)["files"])

    def test_admin_without_developer_status_can_submit_release(self):
        self.client.force_login(self.admin)
        url = reverse("manage_distributions") + f"?id={self.app.pk}"
        self.assertEqual(self.client.get(url).status_code, 200)
        response = self.client.post(url, {
            "version": "2.0", "url": "https://example.test/new.zip", "lunabox_type": "file", "platform": self.platform.pk,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(DistributionCreateRequests.objects.get(app=self.app).request_origin, "admin")

    def test_distribution_delete_requires_post_and_admin_role(self):
        self.client.force_login(self.admin)
        url = reverse("distribution_delete", kwargs={"dist_pk": self.dist.pk})
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertTrue(Distribution.objects.filter(pk=self.dist.pk).exists())
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(Distribution.objects.filter(pk=self.dist.pk).exists())

    def test_stats_for_both_roles(self):
        with patch("apps.marketplace.views.get_app_analytics", return_value={}):
            for user in (self.admin, self.editor):
                self.client.force_login(user)
                self.assertEqual(self.client.get(reverse("app_stats", kwargs={"pk": self.app.pk})).status_code, 200)

    def test_revoke_rejects_all_delegated_requests_and_regrant_does_not_restore(self):
        app_req = self.app_request()
        create = DistributionCreateRequests.objects.create(
            app=self.app, user=self.admin, platform=self.platform, version="2", request_origin="admin",
        )
        edit = DistributionEditRequests.objects.create(
            app=self.app, target_distribution=self.dist, user=self.admin, platform=self.platform,
            version="3", request_origin="admin",
        )
        set_application_access(self.app.pk, self.owner, self.admin, "none")
        set_application_access(self.app.pk, self.owner, self.admin, "admin")
        for req, approve in ((app_req, approve_app_edit_request), (create, approve_dist_create_request), (edit, approve_dist_edit_request)):
            req.refresh_from_db()
            self.assertEqual(req.status, "rejected")
            self.assertIsNone(approve(req, actor=self.owner))

    def test_downgrade_rejects_admin_requests_but_not_editor_requests(self):
        req = self.app_request()
        editor_req = self.app_request(origin="editor")
        set_application_access(self.app.pk, self.owner, self.admin, "editor")
        req.refresh_from_db()
        editor_req.refresh_from_db()
        self.assertEqual(req.status, "rejected")
        self.assertEqual(editor_req.status, "pending")

    def test_approval_rechecks_role_even_if_membership_changed_outside_service(self):
        req = self.app_request()
        ApplicationAccess.objects.filter(user=self.admin).delete()
        self.app.allow_community_distributions = True
        self.app.save()
        self.assertIsNone(approve_app_edit_request(req, actor=self.owner))

    def test_trusted_delegated_author_uses_existing_autoapproval(self):
        self.admin.is_trusted = True
        self.admin.save()
        with patch("apps.marketplace.services.moderation.send_notification"):
            self.assertIsNotNone(auto_approve_request(self.app_request()))

    def test_private_upload_tokens_respect_roles_and_revocation(self):
        from apps.api.v2.views import UserViewSet

        self.app.is_private = True
        self.app.save()
        view = UserViewSet.as_view({"get": "get_private_upload_token"})
        for user, status in ((self.owner, 200), (self.admin, 200), (self.editor, 403), (self.other, 403)):
            request = APIRequestFactory().get("/token", {"app_id": self.app.pk})
            force_authenticate(request, user)
            self.assertEqual(view(request).status_code, status)
        set_application_access(self.app.pk, self.owner, self.admin, "none")
        request = APIRequestFactory().get("/token", {"app_id": self.app.pk})
        force_authenticate(request, self.admin)
        self.assertEqual(view(request).status_code, 403)

    def test_all_locales_render_translated_rights_pages(self):
        for lang in ("ru", "en", "uk", "be", "kk"):
            with override(lang):
                for route in ("app_rights", "app_rights_add"):
                    response = self.client.get(reverse(route, kwargs={"pk": self.app.pk}))
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, "PAGE_ADMIN_APP_RIGHTS_")
                    self.assertNotContains(response, "FORM_APP_RIGHTS_")

    @override_settings(ROOT_URLCONF="lunastore.urls_api")
    def test_private_application_and_distributions_v2_v3(self):
        from apps.api.v2.views import DistributionViewSet as DistributionV2, MarketplaceViewSet as MarketplaceV2
        from apps.api.v3.catalog import ApplicationViewSet as ApplicationV3, DistributionViewSet as DistributionV3

        self.app.is_private = True
        self.app.save()
        for user in (self.owner, self.admin, self.editor, self.other, AnonymousUser()):
            allowed = user in (self.owner, self.admin, self.editor)
            for viewset, action, data, kwargs in (
                (MarketplaceV2, "retrieve", {}, {"pk": self.app.pk}),
                (DistributionV2, "retrieve", {}, {"pk": self.dist.pk}),
                (DistributionV2, "by_app", {"app_id": self.app.pk}, {}),
                (ApplicationV3, "retrieve", {}, {"pk": self.app.pk}),
                (ApplicationV3, "distributions", {}, {"pk": self.app.pk}),
                (DistributionV3, "retrieve", {}, {"pk": self.dist.pk}),
            ):
                with self.subTest(user=user, viewset=viewset, action=action):
                    request = APIRequestFactory().get("/resource", data)
                    force_authenticate(request, user)
                    self.assertEqual(viewset.as_view({"get": action})(request, **kwargs).status_code == 200, allowed)

        for user in (self.owner, self.admin, self.editor):
            request = APIRequestFactory().get("/v2/marketplace/")
            force_authenticate(request, user)
            response = MarketplaceV2.as_view({"get": "list"})(request)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn(self.app.pk, [row["id"] for row in response.data["results"]])

    def test_private_app_files_and_web_pages(self):
        self.app.is_private = True
        self.app.save()
        for user, allowed in ((self.owner, True), (self.admin, True), (self.editor, True), (self.other, False)):
            self.client.force_login(user)
            for url in (
                reverse("app") + f"?id={self.app.pk}",
                reverse("download") + f"?id={self.app.pk}",
                reverse("download_action", kwargs={"dist_pk": self.dist.pk}),
            ):
                with self.subTest(user=user, url=url):
                    self.assertEqual(self.client.get(url).status_code in (200, 302), allowed)

    def test_staff_superuser_and_moderators_can_view_private_app_web_and_api(self):
        from apps.api.v2.views import DistributionViewSet as DistributionV2, MarketplaceViewSet as MarketplaceV2
        from apps.api.v3.catalog import ApplicationViewSet as ApplicationV3, DistributionViewSet as DistributionV3

        self.app.is_private = True
        self.app.save()
        superuser = User.objects.create_superuser("supermod", "supermod@example.test", "password")
        staff_user = make_user("staffmod", "staffmod@example.test", "password", is_staff=True)
        moderator = make_user("groupmod", "groupmod@example.test", "password")
        moderator.groups.add(Group.objects.get_or_create(name="Модераторы")[0])

        for user in (superuser, staff_user, moderator):
            with self.subTest(user=user.username):
                self.assertTrue(can_access_private_app(self.app, user))
                self.assertTrue(can_view_app(self.app, user))
                for cap in ("info", "files", "rights", "stats", "view"):
                    self.assertFalse(can_manage_app(self.app, user, cap))

                self.client.force_login(user)
                for url, expected_status in (
                    (reverse("app") + f"?id={self.app.pk}", 200),
                    (reverse("download") + f"?id={self.app.pk}", 200),
                    (reverse("download_action", kwargs={"dist_pk": self.dist.pk}), 302),
                ):
                    self.assertEqual(self.client.get(url).status_code, expected_status)
                self.assertEqual(list(self.client.get(reverse("settings_apps")).context["managed_apps"]), [])

                for url in (
                    reverse("edit_app_info", kwargs={"pk": self.app.pk}),
                    reverse("manage_distributions") + f"?id={self.app.pk}",
                    reverse("app_rights", kwargs={"pk": self.app.pk}),
                    reverse("app_stats", kwargs={"pk": self.app.pk}),
                ):
                    self.assertEqual(self.client.get(url).status_code, 403)

                with override_settings(ROOT_URLCONF="lunastore.urls_api"):
                    for viewset, action, data, kwargs, expected_status in (
                        (MarketplaceV2, "retrieve", {}, {"pk": self.app.pk}, 200),
                        (DistributionV2, "retrieve", {}, {"pk": self.dist.pk}, 200),
                        (DistributionV2, "by_app", {"app_id": self.app.pk}, {}, 200),
                        (ApplicationV3, "retrieve", {}, {"pk": self.app.pk}, 200),
                        (ApplicationV3, "distributions", {}, {"pk": self.app.pk}, 200),
                        (DistributionV3, "retrieve", {}, {"pk": self.dist.pk}, 200),
                        (DistributionV3, "download", {}, {"pk": self.dist.pk}, 302),
                    ):
                        request = APIRequestFactory().get("/resource", data)
                        force_authenticate(request, user)
                        self.assertEqual(viewset.as_view({"get": action})(request, **kwargs).status_code, expected_status)

                    for viewset, expected_id in (
                        (MarketplaceV2, self.app.pk), (ApplicationV3, self.app.pk),
                        (DistributionV2, self.dist.pk), (DistributionV3, self.dist.pk),
                    ):
                        request = APIRequestFactory().get("/list")
                        force_authenticate(request, user)
                        response = viewset.as_view({"get": "list"})(request)
                        self.assertEqual(response.status_code, 200)
                        self.assertNotIn(expected_id, [row["id"] for row in response.data["results"]])

    def test_banned_inactive_and_deleted_moderators_cannot_view_private_app(self):
        self.app.is_private = True
        self.app.save()
        moderator = make_user("revokedmod", "revokedmod@example.test", "password", is_staff=True)
        moderator.groups.add(Group.objects.get_or_create(name="Модераторы")[0])
        self.assertTrue(can_access_private_app(self.app, moderator))

        ban = UserBan.objects.create(user=moderator, is_permanent=True, reason="Test")
        self.assertFalse(can_access_private_app(self.app, moderator))
        self.client.force_login(moderator)
        self.assertEqual(self.client.get(reverse("app") + f"?id={self.app.pk}").status_code, 403)
        ban.delete()

        User.objects.filter(pk=moderator.pk).update(is_active=False)
        self.assertFalse(can_access_private_app(self.app, moderator))
        User.objects.filter(pk=moderator.pk).update(is_active=True, deleted=timezone.now())
        self.assertFalse(can_access_private_app(self.app, moderator))

    def test_admin_can_change_privacy_but_not_community_mode(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse("edit_app_info", kwargs={"pk": self.app.pk}), self.edit_data(
            is_private="on", allow_reviews="", allow_community_distributions="on",
        ))
        self.assertEqual(response.status_code, 302)
        req = AppEditRequests.objects.get(target_application=self.app)
        self.assertEqual(req.request_origin, "admin")
        with patch("apps.marketplace.services.moderation.send_notification"):
            self.assertIsNotNone(approve_app_edit_request(req, actor=self.owner))
        self.app.refresh_from_db()
        self.assertTrue(self.app.is_private)
        self.assertFalse(self.app.allow_reviews)
        self.assertFalse(self.app.allow_community_distributions)
        self.assertEqual(self.client.get(reverse("community_access", kwargs={"pk": self.app.pk})).status_code, 403)

    def test_admin_approval_preserves_newer_review_setting(self):
        url = reverse("edit_app_info", kwargs={"pk": self.app.pk})
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, self.edit_data(allow_reviews="")).status_code, 302)
        req = AppEditRequests.objects.get(target_application=self.app)
        self.app.refresh_from_db()
        self.assertFalse(self.app.allow_reviews)

        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(url, self.edit_data(allow_reviews="on")).status_code, 302)
        self.app.refresh_from_db()
        self.assertTrue(self.app.allow_reviews)
        with patch("apps.marketplace.services.moderation.send_notification"):
            self.assertIsNotNone(approve_app_edit_request(req, actor=self.owner))
        self.app.refresh_from_db()
        self.assertTrue(self.app.allow_reviews)

    def test_role_change_during_form_validation_prevents_save(self):
        original_clean = DelegatedAppEditForm.clean
        for new_role, extra in (("none", {}), ("editor", {"is_private": "on"})):
            with self.subTest(new_role=new_role):
                set_application_access(self.app.pk, self.owner, self.admin, "admin")

                def change_role_during_validation(form, role=new_role):
                    result = original_clean(form)
                    set_application_access(self.app.pk, self.owner, self.admin, role)
                    return result

                self.client.force_login(self.admin)
                with patch.object(DelegatedAppEditForm, "clean", change_role_during_validation):
                    response = self.client.post(reverse("edit_app_info", kwargs={"pk": self.app.pk}), self.edit_data(**extra))
                self.assertEqual(response.status_code, 403)
                self.assertFalse(AppEditRequests.objects.filter(target_application=self.app).exists())

    def test_revoked_signed_upload_cannot_create_release(self):
        self.client.force_login(self.admin)
        token_response = self.client.get(reverse("web-private-upload-token"), {"app_id": self.app.pk})
        claims = jwt.decode(token_response.json()["upload_token"], settings.LUNASPIRE_SECRET_KEY, algorithms=["HS256"])
        confirmation = jwt.encode(
            {"type": "cdn-confirm", "file_id": 123, "guard": claims["guard"], "exp": claims["exp"]},
            settings.LUNASPIRE_SECRET_KEY, algorithm="HS256",
        )

        def revoke_during_cdn_validation(*args, **kwargs):
            set_application_access(self.app.pk, self.owner, self.admin, "none")
            return {"hash": "test-hash"}

        with patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info", side_effect=revoke_during_cdn_validation):
            response = self.client.post(reverse("manage_distributions") + f"?id={self.app.pk}", {
                "version": "2.0", "lunabox_type": "file", "cdn_confirm_token": confirmation,
                "platform": self.platform.pk, "virustotal_url": "https://www.virustotal.com/gui/file/test-hash",
            })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())

    def test_role_changes_notify_the_recipient_after_commit(self):
        transitions = (
            ("none", "admin", "GRANTED", "GRANTED_ADMIN"),
            ("none", "editor", "GRANTED", "GRANTED_EDITOR"),
            ("editor", "admin", "PROMOTED", "PROMOTED"),
            ("admin", "editor", "DEMOTED", "DEMOTED"),
            ("admin", "none", "REVOKED", "REVOKED"),
            ("editor", "none", "REVOKED", "REVOKED"),
        )
        for previous, role, event, description in transitions:
            with self.subTest(previous=previous, role=role):
                ApplicationAccess.objects.filter(application=self.app, user=self.other).delete()
                if previous != "none":
                    ApplicationAccess.objects.create(application=self.app, user=self.other, role=previous)
                with patch("apps.marketplace.services.access.send_notification") as notification_task:
                    enqueue = notification_task.enqueue
                    with self.captureOnCommitCallbacks(execute=True):
                        set_application_access(self.app.pk, self.owner, self.other, role)
                        enqueue.assert_not_called()
                    enqueue.assert_called_once_with(
                        user_id=self.other.pk, title_key=f"NOTIF_APP_ACCESS_{event}_TITLE",
                        content_key=f"NOTIF_APP_ACCESS_{description}_DESCRIPTION",
                        context={"app_name": self.app.title},
                        meta={"type": "info", "app_id": self.app.pk, "role": role, "previous_role": previous},
                    )

    def test_unchanged_and_rolled_back_roles_do_not_send_notifications(self):
        with patch("apps.marketplace.services.access.send_notification") as notification_task:
            enqueue = notification_task.enqueue
            with self.captureOnCommitCallbacks(execute=True):
                set_application_access(self.app.pk, self.owner, self.admin, "admin")
                set_application_access(self.app.pk, self.owner, self.editor, "editor")
                set_application_access(self.app.pk, self.owner, self.other, "none")
                with self.assertRaises(RuntimeError), transaction.atomic():
                    set_application_access(self.app.pk, self.owner, self.other, "admin")
                    raise RuntimeError("Abort role change")
            enqueue.assert_not_called()
        self.assertFalse(ApplicationAccess.objects.filter(application=self.app, user=self.other).exists())

    def test_notification_escapes_application_title_and_is_localized_in_worker(self):
        from apps.core.tasks import send_notification

        self.app.title = '<img src=x onerror="alert(1)">'
        self.app.save()
        with patch("apps.marketplace.services.access.send_notification") as notification_task:
            enqueue = notification_task.enqueue
            with self.captureOnCommitCallbacks(execute=True):
                set_application_access(self.app.pk, self.owner, self.other, "editor")
        payload = enqueue.call_args.kwargs
        self.assertNotIn("<img", payload["context"]["app_name"])
        self.assertIn("&lt;img", payload["context"]["app_name"])
        for language in ("ru", "en", "uk", "be", "kk"):
            self.other.language = language
            with self.subTest(language=language), patch(
                "apps.core.tasks.User.objects.get", return_value=self.other,
            ), patch("apps.core.tasks.NotificationService.send_notification") as deliver:
                send_notification.call(**payload)
                message = deliver.call_args.kwargs
                self.assertEqual(message["user_id"], self.other.pk)
                self.assertNotIn("NOTIF_APP_ACCESS_", message["title"])
                self.assertNotIn("NOTIF_APP_ACCESS_", message["content"])
                self.assertNotIn("%(app_name)s", message["content"])
                self.assertIn("&lt;img", message["content"])


@override_settings(TELEGRAM_LOGGER_ENABLED=False, MEILISEARCH_ENABLED=False)
class ConcurrentApplicationAccessTests(TransactionTestCase):
    @patch("apps.marketplace.services.access.send_notification")
    def test_revocation_and_approval_serialize_on_application(self, _enqueue):
        owner = make_user("lock_owner")
        admin = make_user("lock_admin")
        app = make_app(owner, "Original")
        ApplicationAccess.objects.create(application=app, user=admin, role="admin", granted_by=owner)
        req = AppEditRequests.objects.create(
            target_application=app, user=admin, request_origin="admin", title="Forbidden update",
        )
        started = Event()

        def approve_in_other_connection():
            try:
                started.set()
                return approve_app_edit_request(req, actor=owner)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Application.objects.select_for_update().get(pk=app.pk)
                set_application_access(app.pk, owner, admin, "none")
                future = pool.submit(approve_in_other_connection)
                self.assertTrue(started.wait(timeout=5))
                self.assertFalse(future.done())
            self.assertIsNone(future.result(timeout=10))
        app.refresh_from_db()
        req.refresh_from_db()
        self.assertEqual((app.title, req.status), ("Original", "rejected"))


class CDNConfirmationTests(SimpleTestCase):
    def test_guard_is_bound_to_user_and_upload_target_and_consumed_once(self):
        validator = CDNTokenValidationMixin()
        token = jwt.encode(
            {"type": "cdn-confirm", "guard": "test-guard", "file_id": 5},
            settings.LUNASPIRE_SECRET_KEY, algorithm="HS256",
        )
        cache.set("cdn_guard_101_test-guard", {"object": "screenshot", "mode": "public"}, timeout=60)
        validator.user = SimpleNamespace(pk=102, id=102)
        with self.assertRaises(ValidationError):
            validator.validate_cdn_token(token, expected_object="screenshot", expected_mode="public")
        validator.user = SimpleNamespace(pk=101, id=101)
        with self.assertRaises(ValidationError):
            validator.validate_cdn_token(token, expected_object="icon", expected_mode="public")
        self.assertEqual(
            validator.validate_cdn_token(token, expected_object="screenshot", expected_mode="public")["file_id"], 5,
        )
        with self.assertRaises(ValidationError):
            validator.validate_cdn_token(token, expected_object="screenshot", expected_mode="public")

    def test_existing_screenshot_urls_are_escaped_in_admin(self):
        app = SimpleNamespace(screenshots=["present"], screenshot_urls=['/file" onerror="alert(1)'])
        preview = ApplicationAdmin.display_screenshots(None, app)
        self.assertNotIn(' onerror="alert(1)"', preview)
        self.assertIn("&quot;", preview)


@override_settings(ROOT_URLCONF="lunastore.urls_private")
class ApplicationAdminPageTests(TestCase):
    def test_private_application_change_page_renders(self):
        staff = User.objects.create_superuser(username="catalogstaff", email="staff@example.test")
        platform = make_platform("windows_xp", "Windows XP")
        app = make_app(staff, "Private app", is_private=True, screenshots=["public/screenshot.png"])
        make_distribution(app, platform, version="1")
        self.client.force_login(staff)
        response = self.client.get(reverse("admin:marketplace_application_change", args=[app.pk]))
        self.assertContains(response, "public/screenshot.png")


@override_settings(RATELIMIT_BACKEND="memory")
class CatalogVisibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("catalogowner", "catalog@example.test")
        cls.private = make_app(cls.owner, "Private", icon_path="private.png", is_private=True)
        cls.dmca = make_app(cls.owner, "DMCA", icon_path="dmca.png", is_under_dmca=True)
        platform = make_platform("windows_xp", "Windows XP")
        cls.private_file = make_distribution(cls.private, platform, version="1", url="https://example.test/private")
        cls.dmca_file = make_distribution(cls.dmca, platform, version="1", url="https://example.test/dmca")
        cls.collection = Collection.objects.create(owner=cls.owner, title="Public", is_public=True)
        for app in (cls.private, cls.dmca):
            CollectionItem.objects.create(collection=cls.collection, application=app)

    def test_download_visibility_is_enforced_before_signing_or_redirecting(self):
        private_url = reverse("download_action", kwargs={"dist_pk": self.private_file.pk})
        dmca_url = reverse("download_action", kwargs={"dist_pk": self.dmca_file.pk})
        self.assertEqual(self.client.get(private_url).status_code, 403)
        self.assertEqual(self.client.get(dmca_url).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(private_url).status_code, 302)
        self.assertEqual(self.client.get(dmca_url).status_code, 404)

    def test_existing_public_collection_hides_private_and_dmca_items(self):
        placeholders = ["/staticfiles/img/noavatar_64.jpg"] * 4
        self.assertEqual(self.collection.mosaic_icons(), placeholders)
        response = APIClient().get(f"/method/v2/collection/{self.collection.pk}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["items_count"], 0)
        self.assertEqual(response.data["mosaic_icons"], placeholders)

    def test_review_limit_runs_before_moderation(self):
        app = make_app(self.owner, "Public app")
        self.client.force_login(self.owner)
        url = reverse("rate_app")
        for _ in range(60):
            self.client.post(url, {"id": app.pk, "rating": 0})
        with patch("apps.marketplace.views.moderate_review_text") as moderate:
            response = self.client.post(url, {"id": app.pk, "rating": 5, "text": "test"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(app.reviews.exists())
        moderate.assert_not_called()

    def test_private_review_is_denied_before_ai_moderation(self):
        other = make_user("reviewer", "reviewer@example.test")
        self.client.force_login(other)
        with patch("apps.marketplace.views.moderate_review_text") as moderate:
            response = self.client.post(reverse("rate_app"), {"id": self.private.pk, "rating": 5, "text": "test"})
        self.assertEqual(response.status_code, 404)
        moderate.assert_not_called()


@override_config(SCREENSHOT_COUNT=5)
class ScreenshotLimitTests(SimpleTestCase):
    def test_upload_accepts_five_and_rejects_six(self):
        form = AppCreateForm(data={})
        form._errors = ErrorDict()
        with patch.object(form, "validate_cdn_token", side_effect=lambda token, **kwargs: {"file_id": token}), patch.object(
            form, "get_cdn_file_info", side_effect=lambda file_id, fields: {"path": file_id},
        ):
            form.cleaned_data = {"cdn_screenshots_tokens": json.dumps([str(i) for i in range(5)])}
            self.assertEqual(len(form.clean()["cdn_screenshots_data"]), 5)
            form.cleaned_data = {"cdn_screenshots_tokens": json.dumps([str(i) for i in range(6)])}
            with self.assertRaises(ValidationError):
                form.clean()

    def test_screenshot_form_follows_configured_limit(self):
        form = AppScreenshotForm()
        self.assertIn("screenshot_5", form.fields)
        self.assertNotIn("screenshot_6", form.fields)
        self.assertEqual(AppCreateForm(data={}).screenshot_limit, 5)


class ScreenshotPayloadBoundsTests(MarketplaceTestCase):
    @patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info")
    def test_screenshot_token_payload_must_be_a_bounded_list(self, file_info):
        owner = make_user("shot_owner", developer=True)
        platform = make_platform("windows_xp", "Windows XP")
        category = make_category("Utilities")
        app = make_app(owner, "Original", "Description", platforms=(platform,))
        self.client.force_login(owner)
        edit_url = reverse("edit_app_info", kwargs={"pk": app.pk})
        for payload in ({"token": "bad"}, None, ["bad"] * 100):
            data = {
                "title_ru": "Proposed", "description_ru": "New", "slogan_ru": "Slogan", "price": "0",
                "categories": [category.pk], "platforms": [platform.pk], "cdn_screenshots_tokens": json.dumps(payload),
            }
            self.assertEqual(self.client.post(edit_url, data).status_code, 200)
        self.assertFalse(AppEditRequests.objects.filter(target_application=app).exists())
        file_info.assert_not_called()
