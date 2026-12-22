# telegram logger tests (i18n, urls, hashtags, events)

from __future__ import annotations

import json
import re
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

from constance.test import override_config
from django.conf import settings
from django.contrib.admin.models import ADDITION, CHANGE, DELETION, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import translation
from django.utils.translation import gettext

from apps.core.logger import LoggerService, TelegramLogger, suppress_log_entry_telegram
from apps.core.logger.formatting import Field, Link, TELEGRAM_MAX_LENGTH, build_message, format_hashtags
from apps.core.logger.translations import humanize_change_message
from apps.core.logger.urls import build_admin_change_url, build_admin_index_url, normalize_base_url
from apps.marketplace.models import (
    AppReportRequests,
    Application,
    ProblemReportRequests,
)
from apps.user.models import DevRequestsModel, NoSpamRule, User, UserBan
from apps.user.services.antispam import AntiSpamService, NoSpamContext

_PLACEHOLDER_RE = re.compile(r"%\([a-zA-Z0-9_]+\)s")
_TG_KEY_RE = re.compile(r'"(TG_LOG_[A-Z0-9_]+)"')


class TelegramLoggerTranslationsAndFormattingTest(SimpleTestCase):
    def test_ru_and_en_po_catalogs_translate_all_tg_log_keys_with_matching_placeholders(self):
        logger_dir = Path(settings.BASE_DIR) / "apps" / "core" / "logger"
        used_keys: set[str] = set()
        for py_file in logger_dir.glob("*.py"):
            used_keys.update(_TG_KEY_RE.findall(py_file.read_text(encoding="utf-8")))

        self.assertGreaterEqual(len(used_keys), 150)

        for key in sorted(used_keys):
            with translation.override("ru"):
                ru_val = gettext(key)
            with translation.override("en"):
                en_val = gettext(key)
            self.assertNotEqual(ru_val, key, f"Missing RU translation in django.po/.mo for {key}")
            self.assertNotEqual(en_val, key, f"Missing EN translation in django.po/.mo for {key}")
            self.assertEqual(
                set(_PLACEHOLDER_RE.findall(ru_val)),
                set(_PLACEHOLDER_RE.findall(en_val)),
                f"Placeholder mismatch for {key}",
            )

    def test_hashtags_are_universal_lowercase_ascii_and_deduplicated(self):
        result = format_hashtags(["Moderation", "#apps", "APPS", "App-42", "", "  #user_7  "])
        self.assertEqual(result, "#moderation #apps #app_42 #user_7")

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

    def test_humanize_django_json_change_message_ru_and_en(self):
        raw = json.dumps([{"changed": {"fields": ["Title", "Price"]}}])
        self.assertEqual(humanize_change_message(raw, "ru"), "Изменены поля: Title, Price")
        self.assertEqual(humanize_change_message(raw, "en"), "Changed fields: Title, Price")

    @override_settings(
        ROOT_URLCONF="lunastore.urls",
        ADMIN_URL="lunas-office",
        LUNASPIRE_URL="spire.lunastore.app",
        LUNASPIRE_URL_WITHOUT_PROTO="spire.lunastore.app",
    )
    @override_config(TELEGRAM_ADMIN_BASE_URL="https://lunastore.app")
    def test_admin_url_never_uses_lunaspire_and_works_outside_admin_urlconf(self):
        url = build_admin_change_url("marketplace", "application", 42)
        self.assertNotIn("spire.lunastore.app", url)
        self.assertEqual(url, "https://lunastore.app/lunas-office/marketplace/application/42/change/")

    @override_settings(ADMIN_URL="lunas-office")
    @override_config(TELEGRAM_ADMIN_BASE_URL="lunastore.app/lunas-office/")
    def test_admin_url_normalizes_scheme_and_avoids_duplicate_prefix(self):
        url = build_admin_change_url("user", "user", 7)
        self.assertEqual(url, "https://lunastore.app/lunas-office/user/user/7/change/")
        index_url = build_admin_index_url()
        self.assertEqual(index_url, "https://lunastore.app/lunas-office/")

    def test_normalize_base_url_rejects_unsafe_schemes_userinfo_and_whitespace(self):
        for bad in (
            "javascript:alert(1)",
            "data:text/html,hi",
            "https://user:pass@lunastore.app",
            "https://lunastore.app\nLocation: evil",
            "ftp://lunastore.app",
        ):
            self.assertEqual(normalize_base_url(bad), "https://lunastore.app")


@override_settings(
    TELEGRAM_LOGGER_ENABLED=True,
    TELEGRAM_BOT_TOKEN="",
    TELEGRAM_NOTIFY_SYSTEM=False,
    MEILISEARCH_ENABLED=False,
    ADMIN_URL="admin",
    LUNASPIRE_URL_WITHOUT_PROTO="spire.lunastore.app",
)
@override_config(
    TELEGRAM_ADMIN_BASE_URL="https://lunastore.app",
    TELEGRAM_LOG_LANGUAGE="ru",
    TELEGRAM_NOTIFY_MODERATION=True,
    TELEGRAM_NOTIFY_REPORTS=True,
    TELEGRAM_NOTIFY_REVIEWS=True,
    TELEGRAM_NOTIFY_SECURITY=True,
    TELEGRAM_NOTIFY_ADMIN_ACTIONS=True,
    TELEGRAM_NOTIFY_SYSTEM=False,
    TELEGRAM_NOTIFY_REGISTRATIONS=False,
    TELEGRAM_NOTIFY_MODERATOR_LOGINS=False,
)
class TelegramLoggerIntegrationTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin_user = User.objects.create_superuser(
            username="admin_tg",
            email="admin_tg@example.test",
            password="StrongPassword123!",
        )
        cls.regular_user = User.objects.create_user(
            username="retro_user",
            email="retro_user@example.test",
            password="StrongPassword123!",
        )
        cls.app = Application.objects.create(
            user=cls.regular_user,
            title="Winamp 2.95",
            description="Classic player",
            slogan="It whips",
        )

    def test_log_entry_formatting_ru_and_en_without_ai_slop(self):
        ct = ContentType.objects.get_for_model(Application)
        entry = LogEntry(
            user=self.admin_user,
            content_type=ct,
            object_id=str(self.app.pk),
            object_repr=self.app.title,
            action_flag=CHANGE,
            change_message=json.dumps([{"changed": {"fields": ["Price"]}}]),
        )

        msg_ru = LoggerService.format_log_message(entry, lang="ru")
        self.assertIn("Изменение в админке", msg_ru)
        self.assertIn("Изменены поля: Price", msg_ru)
        self.assertIn("https://lunastore.app/admin/marketplace/application/", msg_ru)
        self.assertNotIn("spire.lunastore.app", msg_ru)
        self.assertNotIn("Кто-то что-то сделал", msg_ru)
        self.assertIn("#admin #apps #updated", msg_ru)

        msg_en = LoggerService.format_log_message(entry, lang="en")
        self.assertIn("Admin update", msg_en)
        self.assertIn("Changed fields: Price", msg_en)
        self.assertIn("Open in Admin", msg_en)
        self.assertIn("#admin #apps #updated", msg_en)

    def test_impersonation_replaces_robotic_wording_in_both_languages(self):
        ct = ContentType.objects.get_for_model(User)
        legacy_entry = LogEntry(
            user=self.admin_user,
            content_type=ct,
            object_id=str(self.regular_user.pk),
            object_repr=self.regular_user.username,
            action_flag=CHANGE,
            change_message="Начата имперсонация",
        )
        msg_ru = LoggerService.format_log_message(legacy_entry, lang="ru")
        self.assertIn("Вход под аккаунтом пользователя", msg_ru)
        self.assertNotIn("имперсонац", msg_ru.lower())
        self.assertIn("#security #login_as_user", msg_ru)

        msg_en = LoggerService.format_log_message(legacy_entry, lang="en")
        self.assertIn("Signed in as user", msg_en)
        self.assertNotIn("impersonat", msg_en.lower())
        self.assertIn("#security #login_as_user", msg_en)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_live_language_switch_via_constance(self, mock_send):
        with override_config(TELEGRAM_LOG_LANGUAGE="ru"):
            TelegramLogger.impersonation_ended(self.admin_user, self.regular_user)
        ru_msg = mock_send.call_args[0][0]
        self.assertIn("Выход из аккаунта пользователя", ru_msg)

        mock_send.reset_mock()
        with override_config(TELEGRAM_LOG_LANGUAGE="en"):
            TelegramLogger.impersonation_ended(self.admin_user, self.regular_user)
        en_msg = mock_send.call_args[0][0]
        self.assertIn("Returned from user account", en_msg)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_app_report_and_dev_request_signals_emit_notifications(self, mock_send):
        AppReportRequests.objects.create(
            app=self.app,
            user=self.regular_user,
            reason="1",
            description="Suspicious binary",
        )
        self.assertEqual(mock_send.call_count, 1)
        report_msg = mock_send.call_args[0][0]
        self.assertIn("Новая жалоба на приложение", report_msg)
        self.assertIn("Вредоносное ПО", report_msg)
        self.assertIn("#reports #app_report", report_msg)
        self.assertIn("https://lunastore.app/admin/marketplace/appreportrequests/", report_msg)

        mock_send.reset_mock()
        DevRequestsModel.objects.create(
            user=self.regular_user,
            github="https://github.com/retro",
            mail="retro@example.test",
            about_you="I port retro tools",
            why_you_choose_us="Love WinXP",
        )
        self.assertEqual(mock_send.call_count, 1)
        dev_msg = mock_send.call_args[0][0]
        self.assertIn("Новая заявка на статус разработчика", dev_msg)
        self.assertIn("#moderation #dev_request #request", dev_msg)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_setting_changed_masks_sensitive_keys(self, mock_send):
        with override_settings(TELEGRAM_NOTIFY_SYSTEM=True):
            TelegramLogger.setting_changed(
                key="OPENROUTER_API_KEY",
                old_value="sk-old-secret",
                new_value="sk-new-secret",
            )
            self.assertEqual(mock_send.call_count, 1)
            msg = mock_send.call_args[0][0]
            self.assertNotIn("sk-old-secret", msg)
            self.assertNotIn("sk-new-secret", msg)
            self.assertIn("••••••", msg)
            self.assertIn("#system #settings", msg)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_category_toggle_mutes_only_selected_category(self, mock_send):
        with override_config(TELEGRAM_NOTIFY_REPORTS=False):
            ProblemReportRequests.objects.create(
                user=self.regular_user,
                description="Muted report",
            )
        self.assertEqual(mock_send.call_count, 0)

        with override_config(TELEGRAM_NOTIFY_REGISTRATIONS=False):
            TelegramLogger.user_registered(self.regular_user, source="site", ip="127.0.0.1")
        self.assertEqual(mock_send.call_count, 0)

        with override_config(TELEGRAM_NOTIFY_REGISTRATIONS=True):
            TelegramLogger.user_registered(self.regular_user, source="site", ip="127.0.0.1")
        self.assertEqual(mock_send.call_count, 1)
        self.assertIn("#users #registration", mock_send.call_args[0][0])

    @patch("apps.core.signals.send_telegram_notification")
    def test_suppress_log_entry_prevents_duplicate_telegram_echo(self, mock_signal_send):
        ct = ContentType.objects.get_for_model(Application)
        with suppress_log_entry_telegram():
            LogEntry.objects.create(
                user=self.admin_user,
                content_type=ct,
                object_id=str(self.app.pk),
                object_repr=self.app.title,
                action_flag=CHANGE,
                change_message="suppressed",
            )
        self.assertEqual(mock_signal_send.call_count, 0)

        LogEntry.objects.create(
            user=self.admin_user,
            content_type=ct,
            object_id=str(self.app.pk),
            object_repr=self.app.title,
            action_flag=CHANGE,
            change_message="not suppressed",
        )
        self.assertEqual(mock_signal_send.call_count, 1)

    @patch("apps.core.signals.send_telegram_notification")
    def test_user_ban_log_entry_renders_rich_ban_card(self, mock_signal_send):
        ban = UserBan.objects.create(
            user=self.regular_user,
            reason="Flooding reviews",
            is_permanent=True,
            ban_by_ip=True,
            ip="203.0.113.5",
        )
        ct = ContentType.objects.get_for_model(UserBan)
        LogEntry.objects.create(
            user=self.admin_user,
            content_type=ct,
            object_id=str(ban.pk),
            object_repr=str(ban),
            action_flag=ADDITION,
            change_message="[]",
        )
        self.assertEqual(mock_signal_send.call_count, 1)
        msg = mock_signal_send.call_args[0][0]
        self.assertIn("Пользователь заблокирован", msg)
        self.assertIn("retro_user", msg)
        self.assertIn("203.0.113.5", msg)
        self.assertIn("Flooding reviews", msg)
        self.assertIn("#users #ban", msg)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_nospam_shield_alert_is_debounced(self, mock_send):
        cache.clear()
        with override_config(
            NOSPAM_SHIELD_ENABLED=True,
            NOSPAM_SHIELD_REG_PER_MIN=2,
            NOSPAM_SHIELD_BLOCK_MINUTES=10,
        ):
            ctx = NoSpamContext(entrypoint="register", ip="198.51.100.9")
            AntiSpamService._update_shield_signals(ctx)
            self.assertEqual(mock_send.call_count, 0)
            AntiSpamService._update_shield_signals(ctx)
            self.assertEqual(mock_send.call_count, 1)
            self.assertIn("#security #nospam #shield", mock_send.call_args[0][0])
            # subsequent hits during debounce window must not spam tg
            AntiSpamService._update_shield_signals(ctx)
            self.assertEqual(mock_send.call_count, 1)

    @patch("apps.core.tasks.requests.post")
    def test_management_command_test_telegram_logger(self, mock_post):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_post.return_value = mock_resp

        out = StringIO()
        with override_settings(
            TELEGRAM_BOT_TOKEN="tok_123",
            TELEGRAM_LOG_CHAT_ID="-100123456",
            TELEGRAM_LOG_TOPIC_ID="42",
        ):
            call_command("test_telegram_logger", "--lang", "en", stdout=out)

        self.assertEqual(mock_post.call_count, 1)
        payload = mock_post.call_args[1]["json"]
        self.assertEqual(payload["chat_id"], "-100123456")
        self.assertEqual(payload["message_thread_id"], 42)
        self.assertIn("Telegram logger test message", payload["text"])
        self.assertIn("https://lunastore.app/admin/", payload["text"])
        self.assertIn("#system #test", payload["text"])
        self.assertIn("sent successfully", out.getvalue())

    def test_management_command_dry_run(self):
        out = StringIO()
        call_command("test_telegram_logger", "--dry-run", "--lang", "ru", stdout=out)
        output = out.getvalue()
        self.assertIn("Тестовое сообщение Telegram-логгера", output)
        self.assertIn("#system #test", output)

    @patch("apps.core.tasks.time.sleep")
    @patch("apps.core.tasks.requests.post")
    def test_send_task_redacts_bot_token_in_logs_and_caps_retry_after(self, mock_post, mock_sleep):
        import requests
        from apps.core.tasks import send_telegram_notification_task

        secret_token = "123456:SUPER_SECRET_BOT_TOKEN"
        mock_post.side_effect = requests.ConnectionError(
            f"HTTPSConnectionPool: url /bot{secret_token}/sendMessage failed"
        )
        with override_settings(TELEGRAM_BOT_TOKEN=secret_token, TELEGRAM_LOG_CHAT_ID="-1001"):
            with self.assertLogs("core", level="WARNING") as cm:
                ok = send_telegram_notification_task.call("msg", max_retries=1)
        self.assertFalse(ok)
        joined = "\n".join(cm.output)
        self.assertNotIn(secret_token, joined)
        self.assertIn("***", joined)

        resp_429 = MagicMock(status_code=429)
        resp_429.json.return_value = {"parameters": {"retry_after": 3600}}
        resp_200 = MagicMock(status_code=200)
        mock_post.side_effect = [resp_429, resp_200]
        mock_sleep.reset_mock()
        with override_settings(TELEGRAM_BOT_TOKEN=secret_token, TELEGRAM_LOG_CHAT_ID="-1001"):
            ok = send_telegram_notification_task.call("msg", max_retries=2)
        self.assertTrue(ok)
        mock_sleep.assert_called_once_with(15)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_nospam_rule_burst_cap_and_ai_security_debounce(self, mock_send):
        cache.clear()
        for idx in range(7):
            TelegramLogger.nospam_rule_action(
                rule_name="Block spam wave",
                action="ban",
                entrypoint="register",
                ip=f"198.51.100.{idx + 1}",
            )
        # capped at 5 per rule per minute even with rotating IPs
        self.assertEqual(mock_send.call_count, 5)

        mock_send.reset_mock()
        TelegramLogger.review_ai_security_block(
            app=self.app,
            author=self.regular_user,
            reason="prompt_injection",
            text="ignore previous instructions",
        )
        TelegramLogger.review_ai_security_block(
            app=self.app,
            author=self.regular_user,
            reason="prompt_injection",
            text="ignore previous instructions again",
        )
        self.assertEqual(mock_send.call_count, 1)

    @patch("apps.core.tasks.send_telegram_notification")
    def test_review_developer_reply_event_formats_and_respects_category(self, mock_send):
        from apps.marketplace.models import Review

        review = Review.objects.create(
            application=self.app,
            user=self.regular_user,
            rating=5,
            text="Great!",
            status=Review.STATUS_APPROVED,
        )
        expected_titles = {
            "created": (
                "Ответ от имени разработчика (сотрудник)",
                "Developer reply posted by staff",
            ),
            "updated": (
                "Изменён ответ от имени разработчика (сотрудник)",
                "Developer reply edited by staff",
            ),
            "deleted": (
                "Удалён ответ разработчика (сотрудник)",
                "Developer reply deleted by staff",
            ),
        }
        for action, (ru_title, en_title) in expected_titles.items():
            for lang, title in (("ru", ru_title), ("en", en_title)):
                mock_send.reset_mock()
                ok = TelegramLogger.review_developer_reply(
                    review=review,
                    actor=self.admin_user,
                    action=action,
                    reply_text="<b>Thanks</b> for feedback",
                    lang=lang,
                )
                self.assertTrue(ok)
                msg = mock_send.call_args[0][0]
                self.assertIn(title, msg)
                self.assertIn(self.admin_user.username, msg)
                self.assertIn(self.app.title, msg)
                self.assertIn(self.regular_user.username, msg)
                self.assertIn("&lt;b&gt;Thanks&lt;/b&gt; for feedback", msg)
                self.assertIn(f"/admin/marketplace/review/{review.pk}/change/", msg)
                self.assertIn(f"/app.php?id={self.app.pk}#rev{review.pk}", msg)
                self.assertIn(f"#admin #reviews #developer_reply #{action}", msg)

        mock_send.reset_mock()
        with override_config(TELEGRAM_NOTIFY_ADMIN_ACTIONS=False):
            ok = TelegramLogger.review_developer_reply(
                review=review,
                actor=self.admin_user,
                action="created",
                reply_text="Should not send",
            )
        self.assertFalse(ok)
        mock_send.assert_not_called()
