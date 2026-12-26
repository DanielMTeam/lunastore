"""Consolidated admin UX/RBAC tests and Telegram logger tests."""
from __future__ import annotations

import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import requests
from constance.test import override_config
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import ADDITION, CHANGE, LogEntry
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import resolve, reverse
from django.utils.translation import override
from django.views.i18n import set_language

from apps.core.dashboard import callback, queue_badge
from apps.core.logger import LoggerService, TelegramLogger, suppress_log_entry_telegram
from apps.core.logger.formatting import Field, Link, TELEGRAM_MAX_LENGTH, build_message, format_hashtags
from apps.core.logger.urls import build_admin_change_url, build_admin_index_url, normalize_base_url
from apps.core.tasks import send_telegram_notification_task
from apps.marketplace.admin import ReviewAdmin
from apps.marketplace.admin_comparison import comparison_rows
from apps.marketplace.models import (
    AppCreateRequests,
    AppEditRequests,
    AppReportRequests,
    Application,
    DistributionCreateRequests,
    DistributionEditRequests,
    ProblemReportRequests,
    Review,
)
from apps.user.models import DevRequestsModel, User, UserBan
from apps.user.services.antispam import AntiSpamService, NoSpamContext
from tests.helpers import make_app, make_distribution, make_platform, make_user


@override_settings(ROOT_URLCONF="lunastore.urls_private")
class AdminUXTest(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def request(self, url):
        request = self.factory.get(url)
        request.resolver_match = resolve(request.path)
        request.user = Mock(is_active=True, is_staff=True, is_superuser=True)
        request.user.has_perm.return_value = True
        return request

    def test_sidebar_has_one_active_link_on_list_detail_history_and_custom_pages(self):
        for model in ("review", "pendingreview", "application", "appeditrequests"):
            for action, args in (("changelist", None), ("change", [1]), ("history", [1])):
                with self.subTest(model=model, action=action):
                    request = self.request(reverse(f"admin:marketplace_{model}_{action}", args=args))
                    active = [item for group in admin.site.get_sidebar_list(request) for item in group["items"] if item["active"]]
                    self.assertEqual(len(active), 1)
                    self.assertEqual(str(active[0]["link"]), reverse(f"admin:marketplace_{model}_changelist"))

        for name in ("admin:index", "broadcast", "admin_nospam_mass_scan"):
            with self.subTest(page=name):
                active = [item for group in admin.site.get_sidebar_list(self.request(reverse(name))) for item in group["items"] if item["active"]]
                self.assertEqual(len(active), 1)

    def test_language_form_posts_inside_admin_prefix(self):
        endpoint = reverse("set_language")
        self.assertEqual(endpoint, reverse("admin:index") + "i18n/setlang/")
        self.assertIs(resolve(endpoint).func, set_language)
        html = render_to_string("admin/includes/language_form.html", {
            "language": {"code": "en", "name_local": "English"},
            "redirect_to": reverse("admin:index"),
        })
        self.assertIn(f'action="{endpoint}"', html)
        self.assertIn('method="post"', html)

    @override_settings(MIDDLEWARE=[])
    def test_language_switch_keeps_admin_url_and_cookie(self):
        url = reverse("admin:marketplace_review_changelist") + "?rating__exact=5"
        for language, _label in settings.LANGUAGES:
            with self.subTest(language=language):
                response = self.client.post(reverse("set_language"), {"language": language, "next": url})
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.cookies[settings.LANGUAGE_COOKIE_NAME].value, language)
                self.assertEqual(response.url, url)

    def test_dashboard_without_permissions_does_not_query_or_disclose_data(self):
        request = self.request(reverse("admin:index"))
        request.user.has_perm.return_value = False
        result = callback(request, {})
        self.assertEqual(result["moderation_queues"], [])
        self.assertEqual(result["statistics"], [])
        self.assertEqual(result["pending_total"], 0)

    def test_queue_badges_reuse_counts_and_hide_unauthorized_data(self):
        request = self.request(reverse("admin:index"))
        request._luna_queue_counts = {AppCreateRequests: 3}
        self.assertEqual(queue_badge(request, AppCreateRequests), "3")
        request.user.has_perm.return_value = False
        self.assertEqual(queue_badge(request, AppCreateRequests), "")

    def test_sidebar_uses_change_and_proxy_permissions(self):
        request = self.request(reverse("admin:index"))
        request.user.has_perm.side_effect = lambda permission: permission in (
            "marketplace.change_application", "marketplace.view_pendingreview",
        )
        items = {str(item["link"]): item for group in admin.site.get_sidebar_list(request) for item in group["items"]}
        self.assertTrue(items[reverse("admin:marketplace_application_changelist")]["has_permission"])
        self.assertTrue(items[reverse("admin:marketplace_pendingreview_changelist")]["has_permission"])
        self.assertFalse(items[reverse("admin:marketplace_review_changelist")]["has_permission"])

    def test_review_text_and_flags_are_escaped(self):
        model_admin = ReviewAdmin(Review, admin.site)
        obj = SimpleNamespace(text='<script>alert("x")</script>', ai_score=0.5, ai_flags=['<img src=x onerror=alert(1)>'])
        self.assertNotIn("<script>", model_admin.text_preview(obj))
        self.assertIn("&lt;script&gt;", model_admin.text_preview(obj))
        self.assertNotIn("<img", model_admin.ai_flags_display(obj))

    def test_review_filters_preserve_search_and_reset_page(self):
        model_admin = ReviewAdmin(Review, admin.site)
        request = self.request(reverse("admin:marketplace_review_changelist") + "?q=XP&p=3&rating__exact=5")
        with patch("lunastore.admin_site.LunaModelAdmin.changelist_view") as view:
            model_admin.changelist_view(request)
        for item in view.call_args.kwargs["extra_context"]["review_status_links"]:
            self.assertIn("q=XP", item["url"])
            self.assertIn("rating__exact=5", item["url"])
            self.assertNotIn("p=3", item["url"])

    def test_comparison_respects_retained_file_and_escapes_xss(self):
        target = SimpleNamespace(version="1.0", url="https://example.com/old", lunabox_manifest={}, cdn_file_id=17)
        obj = SimpleNamespace(target_distribution=target, version="2.0", url=target.url, lunabox_manifest={}, cdn_file_id=None)
        for code, _label in settings.LANGUAGES:
            setattr(target, f"changelog_{code}", "old")
            setattr(obj, f"changelog_{code}", "old")
        obj.changelog_en = '<script>alert("x")</script>'
        with override("en"):
            rows = comparison_rows(obj)
            self.assertEqual([row["label"] for row in rows], ["Version", "Changelog (en)"])
            html = render_to_string("admin/decline_forms/comparison.html", {"request_comparison": rows, "original": {"status": "pending"}})
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_review_get_actions_detail_hides_approve_for_approved_review(self):
        model_admin = ReviewAdmin(Review, admin.site)
        request = self.request(reverse("admin:marketplace_review_changelist"))
        with patch.object(model_admin, "get_object", return_value=SimpleNamespace(status=Review.STATUS_APPROVED)):
            names = [a.name for a in model_admin.get_actions_detail(request, "1")]
        self.assertNotIn("approve_detail", names)
        self.assertIn("reject_detail", names)
        with patch.object(model_admin, "get_object", return_value=SimpleNamespace(status=Review.STATUS_PENDING)):
            names_pending = [a.name for a in model_admin.get_actions_detail(request, "1")]
        self.assertIn("approve_detail", names_pending)
        self.assertIn("reject_detail", names_pending)


@override_settings(ROOT_URLCONF="lunastore.urls_private", MEILISEARCH_ENABLED=False)
class AdminLunaUIRenderTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser("luna_admin_test", "luna_admin_test@example.com", "AdminPassword123!")

    @override_settings(DEBUG=True)
    def test_admin_login_redirects_to_main_site_login(self):
        response = self.client.get(reverse("admin:login"), HTTP_HOST="localhost:8088")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://localhost:9088/login.php?next=/admin_redirect.php")

        self.client.force_login(self.superuser)
        staff_resp = self.client.get(reverse("admin:login"), HTTP_HOST="localhost:8088")
        self.assertEqual(staff_resp.status_code, 302)
        self.assertEqual(staff_resp.url, reverse("admin:index"))

    def test_admin_pages_render_without_unfold(self):
        self.client.force_login(self.superuser)
        urls = (
            reverse("admin:index"),
            reverse("admin:marketplace_application_changelist"),
            reverse("admin:marketplace_application_add"),
            reverse("admin:marketplace_review_changelist"),
            reverse("admin:marketplace_pendingreview_changelist"),
            reverse("admin:marketplace_appcreaterequests_changelist"),
            reverse("admin:marketplace_appeditrequests_changelist"),
            reverse("admin:marketplace_distributioncreaterequests_changelist"),
            reverse("admin:marketplace_distributioneditrequests_changelist"),
            reverse("admin:user_user_changelist"),
            reverse("admin:user_user_change", args=[self.superuser.pk]),
            reverse("admin:user_nospamrule_changelist"),
            reverse("admin:terms_legaldocument_add"),
            reverse("admin:constance_config_changelist"),
            reverse("broadcast"),
            reverse("admin_nospam_mass_scan"),
        )
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "unfold")

    def test_app_and_dist_request_previews_escape_xss_and_keep_existing_media(self):
        platform = make_platform("winxp-preview", "Windows XP")
        create_req = AppCreateRequests.objects.create(
            user=self.superuser, title_ru="Тестовое приложение", title_en="Test App",
            slogan_ru="**Супер** слоган", description_ru="Описание **жирным** <script>alert(1)</script>",
            requirements_ru="Pentium III", original_author="DM Team",
            icon_path="icons/test.png", screenshots=["screens/one.png"],
        )
        create_req.platforms.add(platform)

        self.client.force_login(self.superuser)
        resp = self.client.get(reverse("admin:marketplace_appcreaterequests_change", args=[create_req.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Тестовое приложение")
        self.assertNotContains(resp, "<script>alert(1)</script>")
        self.assertContains(resp, "icons/test.png")
        self.assertContains(resp, "screens/one.png")

        app = make_app(
            self.superuser, "Старое имя", "Старое описание", platforms=(platform,),
            requirements_ru="Win98", icon_path="icons/existing.png", screenshots=["screens/existing.png"],
        )
        edit_req = AppEditRequests.objects.create(
            target_application=app, user=self.superuser, title_ru="Новое имя",
            description_ru="Новое описание", requirements_ru="WinXP", icon_path="", screenshots=None,
        )
        edit_req.platforms.add(platform)
        edit_resp = self.client.get(reverse("admin:marketplace_appeditrequests_change", args=[edit_req.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, "icons/existing.png")
        self.assertContains(edit_resp, "screens/existing.png")

        dist_req = DistributionCreateRequests.objects.create(
            app=app, platform=platform, user=self.superuser, version="2.0.1",
            url="https://example.com/util-2.0.1.exe", virustotal_url="https://www.virustotal.com/gui/file/abc",
            changelog_ru="**Исправлены** баги", changelog_en="**Fixed** bugs",
        )
        dist_req.platforms.add(platform)
        dist_resp = self.client.get(reverse("admin:marketplace_distributioncreaterequests_change", args=[dist_req.pk]))
        self.assertEqual(dist_resp.status_code, 200)
        self.assertContains(dist_resp, "2.0.1")
        self.assertContains(dist_resp, "https://example.com/util-2.0.1.exe")

        dist = make_distribution(app, platform, "1.0.0", "", cdn_file_id=77, changelog_ru="Первый релиз", add_m2m=True)
        dist_edit = DistributionEditRequests.objects.create(
            app=app, target_distribution=dist, platform=platform, user=self.superuser,
            version="1.0.1", cdn_file_id=None, changelog_ru="Правка **описания**",
        )
        dist_edit.platforms.add(platform)
        dist_edit_resp = self.client.get(reverse("admin:marketplace_distributioneditrequests_change", args=[dist_edit.pk]))
        self.assertEqual(dist_edit_resp.status_code, 200)
        self.assertContains(dist_edit_resp, "1.0.1")

    def test_mutating_detail_action_requires_post_and_change_permission(self):
        req = AppCreateRequests.objects.create(user=self.superuser, title_ru="Security Test App", description_ru="Desc")
        approve_url = reverse("admin:marketplace_appcreaterequests_approve_request", args=[req.pk])

        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(approve_url).status_code, 405)

        readonly_staff = make_user("readonly_staff_test", "readonly_staff@example.com", "ReadonlyPass123!", is_staff=True)
        readonly_staff.user_permissions.add(Permission.objects.get(codename="view_appcreaterequests"))
        self.client.force_login(readonly_staff)
        self.assertEqual(self.client.post(approve_url).status_code, 403)
        change_page = self.client.get(reverse("admin:marketplace_appcreaterequests_change", args=[req.pk]))
        self.assertEqual(change_page.status_code, 200)
        self.assertNotContains(change_page, approve_url)

        model_admin = admin.site._registry[AppCreateRequests]

        def dummy(*_args, **_kwargs):
            return None

        dummy.allowed_permissions = ["nonexistent"]
        fake_req = RequestFactory().post(approve_url)
        fake_req.user = self.superuser
        self.assertFalse(model_admin._has_detail_action_permission(fake_req, dummy))


class TelegramLoggerFormattingTest(SimpleTestCase):
    def test_hashtags_are_universal_lowercase_ascii_and_deduplicated(self):
        self.assertEqual(
            format_hashtags(["Moderation", "#apps", "APPS", "App-42", "", "  #user_7  "]),
            "#moderation #apps #app_42 #user_7",
        )

    def test_html_escaping_and_4096_limit_enforced(self):
        huge_quote = "<script>alert('xss')</script> " + ("A" * 5000)
        msg = build_message(
            icon="⚠️",
            title="Test <Title> & More",
            fields=[Field("User", "<b>evil</b> & co", monospace=True)],
            quote=huge_quote,
            quote_label="Details",
            links=[Link("Open <Admin>", "https://lunastore.app/admin/")],
            hashtags=["system", "test"],
        )
        self.assertLessEqual(len(msg), TELEGRAM_MAX_LENGTH)
        self.assertNotIn("<script>", msg)
        self.assertIn("&lt;script&gt;", msg)
        self.assertIn("&lt;b&gt;evil&lt;/b&gt; &amp; co", msg)
        self.assertTrue(msg.endswith("#system #test"))

    @override_settings(
        ROOT_URLCONF="lunastore.urls", ADMIN_URL="lunas-office",
        LUNASPIRE_URL="spire.lunastore.app", LUNASPIRE_URL_WITHOUT_PROTO="spire.lunastore.app",
    )
    def test_admin_url_normalization_and_safety(self):
        with override_config(TELEGRAM_ADMIN_BASE_URL="https://lunastore.app"):
            url = build_admin_change_url("marketplace", "application", 42)
            self.assertNotIn("spire.lunastore.app", url)
            self.assertEqual(url, "https://lunastore.app/lunas-office/marketplace/application/42/change/")

        with override_config(TELEGRAM_ADMIN_BASE_URL="lunastore.app/lunas-office/"):
            self.assertEqual(build_admin_change_url("user", "user", 7), "https://lunastore.app/lunas-office/user/user/7/change/")
            self.assertEqual(build_admin_index_url(), "https://lunastore.app/lunas-office/")

        for bad in (
            "javascript:alert(1)", "data:text/html,hi", "https://user:pass@lunastore.app",
            "https://lunastore.app\nLocation: evil", "ftp://lunastore.app",
        ):
            self.assertEqual(normalize_base_url(bad), "https://lunastore.app")


@override_settings(
    TELEGRAM_LOGGER_ENABLED=True, TELEGRAM_BOT_TOKEN="", TELEGRAM_NOTIFY_SYSTEM=False,
    MEILISEARCH_ENABLED=False, ADMIN_URL="admin", LUNASPIRE_URL_WITHOUT_PROTO="spire.lunastore.app",
)
@override_config(
    TELEGRAM_ADMIN_BASE_URL="https://lunastore.app", TELEGRAM_LOG_LANGUAGE="ru",
    TELEGRAM_NOTIFY_MODERATION=True, TELEGRAM_NOTIFY_REPORTS=True, TELEGRAM_NOTIFY_REVIEWS=True,
    TELEGRAM_NOTIFY_SECURITY=True, TELEGRAM_NOTIFY_ADMIN_ACTIONS=True, TELEGRAM_NOTIFY_SYSTEM=False,
    TELEGRAM_NOTIFY_REGISTRATIONS=False, TELEGRAM_NOTIFY_MODERATOR_LOGINS=False,
)
class TelegramLoggerIntegrationTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = User.objects.create_superuser("admin_tg", "admin_tg@example.test", "StrongPassword123!")
        cls.regular_user = make_user("retro_user", "retro_user@example.test", "StrongPassword123!")
        cls.app = make_app(cls.regular_user, "Winamp 2.95", "Classic player", slogan="It whips")

    @patch("apps.core.tasks.send_telegram_notification")
    def test_log_entry_formatting_and_live_language_switch(self, mock_send):
        ct = ContentType.objects.get_for_model(Application)
        entry = LogEntry(
            user=self.admin_user, content_type=ct, object_id=str(self.app.pk),
            object_repr=self.app.title, action_flag=CHANGE,
            change_message=json.dumps([{"changed": {"fields": ["Price"]}}]),
        )
        for lang in ("ru", "en"):
            msg = LoggerService.format_log_message(entry, lang=lang)
            self.assertIn("https://lunastore.app/admin/marketplace/application/", msg)
            self.assertNotIn("spire.lunastore.app", msg)
            self.assertIn("#admin #apps #updated", msg)

        user_ct = ContentType.objects.get_for_model(User)
        imp_entry = LogEntry(
            user=self.admin_user, content_type=user_ct, object_id=str(self.regular_user.pk),
            object_repr=self.regular_user.username, action_flag=CHANGE, change_message="Начата имперсонация",
        )
        self.assertIn("#security #login_as_user", LoggerService.format_log_message(imp_entry, lang="ru"))
        self.assertNotIn("impersonat", LoggerService.format_log_message(imp_entry, lang="en").lower())

        with override_config(TELEGRAM_LOG_LANGUAGE="ru"):
            TelegramLogger.impersonation_ended(self.admin_user, self.regular_user)
        ru_msg = mock_send.call_args[0][0]
        mock_send.reset_mock()
        with override_config(TELEGRAM_LOG_LANGUAGE="en"):
            TelegramLogger.impersonation_ended(self.admin_user, self.regular_user)
        en_msg = mock_send.call_args[0][0]
        self.assertNotEqual(ru_msg, en_msg)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_app_report_and_dev_request_signals_emit_notifications(self, mock_send):
        AppReportRequests.objects.create(app=self.app, user=self.regular_user, reason="1", description="Suspicious binary")
        self.assertEqual(mock_send.call_count, 1)
        report_msg = mock_send.call_args[0][0]
        self.assertIn("#reports #app_report", report_msg)
        self.assertIn("https://lunastore.app/admin/marketplace/appreportrequests/", report_msg)

        mock_send.reset_mock()
        DevRequestsModel.objects.create(
            user=self.regular_user, github="https://github.com/retro", mail="retro@example.test",
            about_you="I port retro tools", why_you_choose_us="Love WinXP",
        )
        self.assertEqual(mock_send.call_count, 1)
        self.assertIn("#moderation #dev_request #request", mock_send.call_args[0][0])

    @patch("apps.core.tasks.send_telegram_notification")
    def test_setting_changed_masks_sensitive_keys(self, mock_send):
        with override_settings(TELEGRAM_NOTIFY_SYSTEM=True):
            TelegramLogger.setting_changed(key="OPENROUTER_API_KEY", old_value="sk-old-secret", new_value="sk-new-secret")
        msg = mock_send.call_args[0][0]
        self.assertNotIn("sk-old-secret", msg)
        self.assertNotIn("sk-new-secret", msg)
        self.assertIn("••••••", msg)
        self.assertIn("#system #settings", msg)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_category_toggle_mutes_only_selected_category(self, mock_send):
        with override_config(TELEGRAM_NOTIFY_REPORTS=False):
            ProblemReportRequests.objects.create(user=self.regular_user, description="Muted report")
        mock_send.assert_not_called()

        with override_config(TELEGRAM_NOTIFY_REGISTRATIONS=False):
            TelegramLogger.user_registered(self.regular_user, source="site", ip="127.0.0.1")
        mock_send.assert_not_called()

        with override_config(TELEGRAM_NOTIFY_REGISTRATIONS=True):
            TelegramLogger.user_registered(self.regular_user, source="site", ip="127.0.0.1")
        self.assertEqual(mock_send.call_count, 1)
        self.assertIn("#users #registration", mock_send.call_args[0][0])

    @patch("apps.core.signals.send_telegram_notification")
    def test_suppress_log_entry_prevents_duplicate_telegram_echo(self, mock_signal_send):
        ct = ContentType.objects.get_for_model(Application)
        with suppress_log_entry_telegram():
            LogEntry.objects.create(
                user=self.admin_user, content_type=ct, object_id=str(self.app.pk),
                object_repr=self.app.title, action_flag=CHANGE, change_message="suppressed",
            )
        mock_signal_send.assert_not_called()

        LogEntry.objects.create(
            user=self.admin_user, content_type=ct, object_id=str(self.app.pk),
            object_repr=self.app.title, action_flag=CHANGE, change_message="not suppressed",
        )
        self.assertEqual(mock_signal_send.call_count, 1)

    @patch("apps.core.signals.send_telegram_notification")
    def test_user_ban_log_entry_renders_ban_card(self, mock_signal_send):
        ban = UserBan.objects.create(
            user=self.regular_user, reason="Flooding reviews", is_permanent=True, ban_by_ip=True, ip="203.0.113.5",
        )
        LogEntry.objects.create(
            user=self.admin_user, content_type=ContentType.objects.get_for_model(UserBan),
            object_id=str(ban.pk), object_repr=str(ban), action_flag=ADDITION, change_message="[]",
        )
        msg = mock_signal_send.call_args[0][0]
        for expected in ("retro_user", "203.0.113.5", "Flooding reviews", "#users #ban"):
            self.assertIn(expected, msg)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_nospam_shield_alert_is_debounced(self, mock_send):
        cache.clear()
        with override_config(NOSPAM_SHIELD_ENABLED=True, NOSPAM_SHIELD_REG_PER_MIN=2, NOSPAM_SHIELD_BLOCK_MINUTES=10):
            ctx = NoSpamContext(entrypoint="register", ip="198.51.100.9")
            AntiSpamService._update_shield_signals(ctx)
            mock_send.assert_not_called()
            AntiSpamService._update_shield_signals(ctx)
            self.assertEqual(mock_send.call_count, 1)
            self.assertIn("#security #nospam #shield", mock_send.call_args[0][0])
            AntiSpamService._update_shield_signals(ctx)
            self.assertEqual(mock_send.call_count, 1)

    @patch("apps.core.tasks.requests.post")
    def test_management_command_test_telegram_logger(self, mock_post):
        mock_post.return_value = MagicMock(status_code=200)
        out = StringIO()
        with override_settings(TELEGRAM_BOT_TOKEN="tok_123", TELEGRAM_LOG_CHAT_ID="-100123456", TELEGRAM_LOG_TOPIC_ID="42"):
            call_command("test_telegram_logger", "--lang", "en", stdout=out)
        payload = mock_post.call_args[1]["json"]
        self.assertEqual((payload["chat_id"], payload["message_thread_id"]), ("-100123456", 42))
        self.assertIn("https://lunastore.app/admin/", payload["text"])
        self.assertIn("#system #test", payload["text"])
        self.assertIn("sent successfully", out.getvalue())

    def test_management_command_dry_run(self):
        out = StringIO()
        call_command("test_telegram_logger", "--dry-run", "--lang", "ru", stdout=out)
        self.assertIn("#system #test", out.getvalue())

    @patch("apps.core.tasks.time.sleep")
    @patch("apps.core.tasks.requests.post")
    def test_send_task_redacts_bot_token_in_logs_and_caps_retry_after(self, mock_post, mock_sleep):
        secret_token = "123456:SUPER_SECRET_BOT_TOKEN"
        mock_post.side_effect = requests.ConnectionError(f"HTTPSConnectionPool: url /bot{secret_token}/sendMessage failed")
        with override_settings(TELEGRAM_BOT_TOKEN=secret_token, TELEGRAM_LOG_CHAT_ID="-1001"):
            with self.assertLogs("core", level="WARNING") as cm:
                ok = send_telegram_notification_task.call("msg", max_retries=1)
        self.assertFalse(ok)
        joined = "\n".join(cm.output)
        self.assertNotIn(secret_token, joined)
        self.assertIn("***", joined)

        resp_429 = MagicMock(status_code=429)
        resp_429.json.return_value = {"parameters": {"retry_after": 3600}}
        mock_post.side_effect = [resp_429, MagicMock(status_code=200)]
        mock_sleep.reset_mock()
        with override_settings(TELEGRAM_BOT_TOKEN=secret_token, TELEGRAM_LOG_CHAT_ID="-1001"):
            self.assertTrue(send_telegram_notification_task.call("msg", max_retries=2))
        mock_sleep.assert_called_once_with(15)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_nospam_rule_burst_cap_and_ai_security_debounce(self, mock_send):
        cache.clear()
        for idx in range(7):
            TelegramLogger.nospam_rule_action(rule_name="Block spam wave", action="ban", entrypoint="register", ip=f"198.51.100.{idx + 1}")
        self.assertEqual(mock_send.call_count, 5)

        mock_send.reset_mock()
        TelegramLogger.review_ai_security_block(app=self.app, author=self.regular_user, reason="prompt_injection", text="ignore")
        TelegramLogger.review_ai_security_block(app=self.app, author=self.regular_user, reason="prompt_injection", text="ignore again")
        self.assertEqual(mock_send.call_count, 1)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_review_developer_reply_event_formats_and_respects_category(self, mock_send):
        review = Review.objects.create(application=self.app, user=self.regular_user, rating=5, text="Great!", status=Review.STATUS_APPROVED)
        for action in ("created", "updated", "deleted"):
            mock_send.reset_mock()
            ok = TelegramLogger.review_developer_reply(
                review=review, actor=self.admin_user, action=action, reply_text="<b>Thanks</b>", lang="en",
            )
            self.assertTrue(ok)
            msg = mock_send.call_args[0][0]
            self.assertIn("&lt;b&gt;Thanks&lt;/b&gt;", msg)
            self.assertIn(f"/admin/marketplace/review/{review.pk}/change/", msg)
            self.assertIn(f"/app.php?id={self.app.pk}#rev{review.pk}", msg)
            self.assertIn(f"#admin #reviews #developer_reply #{action}", msg)

        mock_send.reset_mock()
        with override_config(TELEGRAM_NOTIFY_ADMIN_ACTIONS=False):
            self.assertFalse(TelegramLogger.review_developer_reply(review=review, actor=self.admin_user, action="created", reply_text="No"))
        mock_send.assert_not_called()
