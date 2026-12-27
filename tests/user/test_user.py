import os
import ssl
import tempfile
from types import SimpleNamespace
from unittest import mock

import requests.certs
from django.contrib.auth.models import Permission
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.translation import gettext, override
from rest_framework.test import APIClient

from apps.core.themes import resolve_theme
from apps.core.views import theme_switch
from apps.user.admin_views import _has_mass_action_permission
from apps.user.forms import NoSpamMassScanForm, ProfileUpdateForm, UserRegistrationForm
from apps.user.models import BlacklistedUsername, NoSpamEvent, NoSpamRule, User, UserBan
from apps.user.services import lunapassport as passport
from apps.user.services.antispam import AntiSpamService, NoSpamContext
from apps.user.validators import validate_english_username
from apps.user.views import _run_nospam as web_guard, settings_ui
from apps.user.views_passport import _run_nospam as passport_guard, _sanitize_username, _unique_username
from tests.helpers import make_user


class AuthPagesTest(TestCase):
    def test_logout_accepts_post_and_rejects_get(self):
        self.assertEqual(self.client.post("/logout.php").status_code, 302)
        self.assertEqual(self.client.get(reverse("logout")).status_code, 405)


@override_settings(CONSTANCE_BACKEND="constance.backends.memory.MemoryBackend")
class NoSpamServiceTest(TestCase):
    def setUp(self):
        from constance import config

        config.NOSPAM_ENABLED = True
        config.NOSPAM_CACHE_TTL = 1
        config.NOSPAM_SHIELD_ENABLED = False
        self.user = make_user("nospam_user", "nospam@example.com", "StrongPassword123!")

    def test_email_domain_rule_bans_user(self):
        NoSpamRule.objects.create(
            name="ban-example-domain", entrypoints="register,jwt_token",
            action=NoSpamRule.RuleAction.BAN, match_type=NoSpamRule.MatchType.EMAIL_DOMAIN,
            pattern="example.com", reason_template="blocked domain",
            ban_by_ip=True, is_permanent=False, ban_duration_minutes=30,
        )
        decision = AntiSpamService.evaluate_and_apply(
            context=NoSpamContext(
                entrypoint="jwt_token", ip="127.0.0.1", email=self.user.email,
                username=self.user.username, user_agent="test-agent", user=self.user,
            ),
            target_user=self.user,
        )
        self.user.refresh_from_db()
        self.assertTrue(decision.should_block)
        self.assertEqual(decision.action, NoSpamRule.RuleAction.BAN)
        self.assertTrue(self.user.is_active)
        self.assertTrue(UserBan.objects.filter(user=self.user).exists())

    def test_request_rate_signal_blocks(self):
        NoSpamRule.objects.create(
            name="rate-signal", entrypoints="login", action=NoSpamRule.RuleAction.BAN,
            match_type=NoSpamRule.MatchType.REQUEST_RATE_SIGNAL,
            payload={"max_hits": 2, "window_seconds": 60}, reason_template="too many requests",
        )
        self.assertFalse(AntiSpamService.evaluate(NoSpamContext(entrypoint="login", ip="10.0.0.2")).should_block)
        self.assertTrue(AntiSpamService.evaluate(NoSpamContext(entrypoint="login", ip="10.0.0.2")).should_block)

    def test_user_id_range_filter(self):
        target = make_user("range_user", "range@example.com", "StrongPassword123!")
        qs, label = AntiSpamService.find_users_by_filter(
            match_type=NoSpamRule.MatchType.USER_ID_RANGE, pattern=f"{target.id - 1}:{target.id + 1}",
        )
        self.assertIn(target.id, list(qs.values_list("id", flat=True)))
        self.assertIn(":", label)

    def test_jwt_token_blocked_by_nospam_rule(self):
        NoSpamRule.objects.create(
            name="jwt-block-rule", entrypoints="jwt_token", action=NoSpamRule.RuleAction.BAN,
            match_type=NoSpamRule.MatchType.USERNAME_REGEX, pattern="nospam_.*", reason_template="jwt blocked",
        )
        response = APIClient().post(
            "/method/v2/auth/token/", {"username": self.user.username, "password": "StrongPassword123!"}, format="json",
        )
        self.user.refresh_from_db()
        self.assertEqual(response.status_code, 403)
        self.assertTrue(self.user.is_active)

    def test_apply_mass_action_log_and_ban_create_events(self):
        for action, stat_key in ((NoSpamRule.RuleAction.LOG, "logged"), (NoSpamRule.RuleAction.BAN, "banned")):
            with self.subTest(action=action):
                stats = AntiSpamService.apply_mass_action(
                    users=[self.user], action=action, reason=f"test {action}", matched_value="nospam@example.com",
                )
                self.assertEqual(stats[stat_key], 1)
                self.assertTrue(NoSpamEvent.objects.filter(user=self.user, entrypoint="admin_mass_scan", action=action).exists())


@override_settings(TRUSTED_PROXIES=["127.0.0.1/32"])
class NoSpamProxyCountryTest(TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.factory = RequestFactory()
        config_patcher = mock.patch("apps.user.services.antispam.config", SimpleNamespace(
            NOSPAM_ENABLED=True, NOSPAM_CACHE_TTL=1, NOSPAM_SHIELD_ENABLED=False,
        ))
        config_patcher.start()
        self.addCleanup(config_patcher.stop)
        geoip_patcher = mock.patch("apps.core.utils.get_country_code", return_value="Unknown")
        geoip_patcher.start()
        self.addCleanup(geoip_patcher.stop)
        self.rule = NoSpamRule.objects.create(
            name="proxy-country-rule", entrypoints="login,register,jwt_token",
            action=NoSpamRule.RuleAction.LOG, match_type=NoSpamRule.MatchType.COUNTRY_CODE, pattern="RU",
        )

    def test_web_and_passport_guards_match_proxy_country(self):
        for guard in (web_guard, passport_guard):
            for entrypoint in ("login", "register"):
                with self.subTest(guard=guard.__module__, entrypoint=entrypoint):
                    request = self.factory.post("/login.php", HTTP_X_COUNTRY_CODE="RU")
                    with mock.patch("apps.user.services.antispam.get_country_code") as mmdb_lookup:
                        self.assertIn(self.rule, guard(request, entrypoint).matched_rules)
                        mmdb_lookup.assert_not_called()

    def test_web_guard_ignores_untrusted_country_header(self):
        request = self.factory.post("/login.php", HTTP_X_COUNTRY_CODE="RU", REMOTE_ADDR="93.184.216.34")
        self.assertEqual(web_guard(request, "login").matched_rules, [])

    def test_jwt_guard_blocks_proxy_country(self):
        self.rule.action = NoSpamRule.RuleAction.BAN
        self.rule.save(update_fields=["action"])
        user = make_user("proxy_jwt_user", password="StrongPassword123!")
        response = APIClient().post(
            "/method/v2/auth/token/", {"username": user.username, "password": "StrongPassword123!"},
            format="json", HTTP_X_COUNTRY_CODE="RU",
        )
        self.assertEqual(response.status_code, 403)
        user.refresh_from_db()
        self.assertTrue(user.is_active)


class NoSpamSecurityTest(TestCase):
    def test_mass_scan_form_confirm_and_parsers(self):
        ban_form = NoSpamMassScanForm(
            data={
                "match_type": NoSpamRule.MatchType.EMAIL_DOMAIN, "pattern": "example.com",
                "action": NoSpamRule.RuleAction.BAN, "reason": "test ban", "confirm": False,
            },
            scan_step="apply",
        )
        self.assertFalse(ban_form.is_valid())
        self.assertTrue(ban_form.non_field_errors())

        log_form = NoSpamMassScanForm(
            data={
                "match_type": NoSpamRule.MatchType.EMAIL_DOMAIN, "pattern": "example.com",
                "action": NoSpamRule.RuleAction.LOG, "reason": "test log", "confirm": False,
            },
            scan_step="apply",
        )
        self.assertTrue(log_form.is_valid())
        self.assertEqual(AntiSpamService._parse_user_id_range("500:100"), (100, 500))
        with self.assertRaises(ValueError):
            AntiSpamService._parse_user_id_range("not-a-range")
        self.assertFalse(AntiSpamService._safe_regex_match("[invalid", "value"))

    def test_mass_scan_permissions(self):
        viewer = make_user("nospam_viewer", "viewer@example.com", "StrongPassword123!", is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_nospamrule", content_type__app_label="user"))
        self.assertTrue(_has_mass_action_permission(viewer, NoSpamRule.RuleAction.LOG))
        self.assertFalse(_has_mass_action_permission(viewer, NoSpamRule.RuleAction.BAN))
        self.assertFalse(_has_mass_action_permission(viewer, NoSpamRule.RuleAction.DELETE))


class LunaPassportUnitTests(SimpleTestCase):
    def test_verify_and_ca_bundle_handling(self):
        self.assertTrue(passport.get_verify())
        with mock.patch.dict(os.environ, {"LUNAPASSPORT_VERIFY_SSL": "False"}):
            self.assertFalse(passport.get_verify())
        with mock.patch.dict(os.environ, {"LUNAPASSPORT_CA_BUNDLE": "certs/missing.pem"}):
            with self.assertRaises(passport.LunaPassportError):
                passport.get_verify()

        for content, should_raise in ((b"-----BEGIN CERTIFICATE-----\n", False), (b"not a pem certificate", True)):
            with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
                fh.write(content)
                bundle_path = fh.name
            try:
                with mock.patch.dict(os.environ, {"LUNAPASSPORT_CA_BUNDLE": bundle_path}):
                    if should_raise:
                        with self.assertRaises(passport.LunaPassportError):
                            passport.get_verify()
                    else:
                        self.assertEqual(passport.get_verify(), bundle_path)
            finally:
                os.unlink(bundle_path)

    def test_exchange_code_and_tls_context(self):
        with mock.patch.dict(os.environ, {
            "LUNAPASSPORT_BASE_URL": "https://passport.internal", "LUNAPASSPORT_CLIENT_ID": "cid",
            "LUNAPASSPORT_CLIENT_SECRET": "secret", "LUNAPASSPORT_REDIRECT_URI": "http://localhost/passport/callback.php",
            "LUNAPASSPORT_VERIFY_SSL": "False",
        }), mock.patch("apps.user.services.lunapassport.build_http_session") as mock_session_factory:
            session = mock_session_factory.return_value
            session.__enter__.return_value = session
            session.post.return_value.status_code = 200
            session.post.return_value.json.return_value = {"access_token": "tok"}
            self.assertEqual(passport.exchange_code("abc"), "tok")
            self.assertFalse(session.post.call_args.kwargs["verify"])

        context = passport.build_tls_context(requests.certs.where())
        self.assertFalse(context.verify_flags & ssl.VERIFY_X509_STRICT)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)

        real_session = passport.build_http_session(requests.certs.where())
        try:
            self.assertIsInstance(real_session.get_adapter("https://example.com"), passport._PassportTLSAdapter)
        finally:
            real_session.close()


class LunaPassportViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("passport_user", "passport_user@example.com", "TestPassword123!")

    def test_passport_endpoints_disabled_unlink_auth_and_username_helpers(self):
        self.assertEqual(self.client.get(reverse("passport_login")).status_code, 404)
        self.assertEqual(self.client.get(reverse("passport_callback")).status_code, 404)
        resp = self.client.post(reverse("passport_unlink"))
        self.assertEqual(resp.status_code, 302)
        self.assertIn("login.php", resp.url)
        self.assertEqual(_sanitize_username("Foo.Bar!"), "foo.bar")
        self.assertTrue(_unique_username("passport_user").startswith("passport_user"))


class AdminRedirectTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.regular_user = make_user("regular_user", "regular@example.com", "Password123!")
        cls.staff_user = make_user("staff_user", "staff@example.com", "Password123!", is_staff=True)

    def test_anonymous_and_regular_user_get_404(self):
        self.assertEqual(self.client.get(reverse("admin_redirect")).status_code, 404)
        self.assertEqual(self.client.get(reverse("admin_panel")).status_code, 404)
        self.client.force_login(self.regular_user)
        self.assertEqual(self.client.get(reverse("admin_redirect")).status_code, 404)

    def test_staff_user_redirects(self):
        self.client.force_login(self.staff_user)
        cases = (
            ("admin", "testserver", "http://testserver/admin/"),
            ("office", "localhost:9088", "http://localhost:8088/office/"),
            ("https://admin.lunastore.app/secret", "testserver", "https://admin.lunastore.app/secret/"),
        )
        for admin_url, host, expected in cases:
            with self.subTest(admin_url=admin_url, host=host), override_settings(ADMIN_URL=admin_url):
                response = self.client.get(reverse("admin_redirect"), HTTP_HOST=host)
                self.assertEqual((response.status_code, response.url), (302, expected))

    def test_sidebar_admin_link_visibility(self):
        self.client.force_login(self.regular_user)
        self.assertNotContains(self.client.get(reverse("index")), reverse("admin_redirect"))
        self.client.force_login(self.staff_user)
        self.assertContains(self.client.get(reverse("index")), reverse("admin_redirect"))


class EnglishUsernameValidatorTests(SimpleTestCase):
    def test_english_username_rules(self):
        for username in ("john", "alex_123", "retro.fan", "cool-dev", "user_name_99", "A1_B2"):
            with self.subTest(valid=username):
                validate_english_username(username)
        for username in (
            "Саша", "Иван123", "юзер", "Тест_Ник", "привет", "user_русский",
            "محمد", "أحمد", "مرحبا", "你好", "user🚀", "user@test", "user name",
            "12345", ".username", "username.", "user..name", "...", "",
        ):
            with self.subTest(invalid=username), self.assertRaises(ValidationError):
                validate_english_username(username)


@override_settings(MEILISEARCH_ENABLED=False)
class EnglishUsernameFormAndModelTests(TestCase):
    def test_model_and_forms_enforce_english_usernames(self):
        with self.assertRaises(ValidationError):
            User(username="РусскийНик", email="test_ru@example.com").clean()

        user = make_user("english_user", "en@gmail.com", "password123")
        with mock.patch("dns.resolver.Resolver.resolve"):
            bad = ProfileUpdateForm(data={"username": "РусскийНик", "email": "en@gmail.com"}, instance=user)
            self.assertFalse(bad.is_valid())
            self.assertIn("username", bad.errors)
            good = ProfileUpdateForm(data={"username": "new_english_nick", "email": "en@gmail.com"}, instance=user)
            self.assertTrue(good.is_valid(), good.errors)

        reg_form = UserRegistrationForm()
        for bad_name in ("РусскийНик", "محمد"):
            reg_form.cleaned_data = {"username": bad_name}
            with self.assertRaises(ValidationError):
                reg_form.clean_username()
        reg_form.cleaned_data = {"username": "valid_english_user"}
        self.assertEqual(reg_form.clean_username(), "valid_english_user")


@override_settings(MEILISEARCH_ENABLED=False)
class UserSafeDeleteUniquenessTests(TestCase):
    def test_re_registration_after_soft_delete(self):
        user1 = make_user("recycled_user", "recycled@example.com", "Password123!")
        user1.delete()
        self.assertIsNotNone(user1.deleted)
        user2 = make_user("recycled_user", "recycled@example.com", "NewPassword123!")
        self.assertIsNone(user2.deleted)
        self.assertEqual(User.all_objects.filter(username="recycled_user").count(), 2)
        self.assertEqual(User.objects.filter(username="recycled_user").count(), 1)

    def test_duplicate_active_user_raises_integrity_error(self):
        make_user("active_user", "active@example.com", "Password123!")
        for username, email in (("active_user", "different@example.com"), ("different_user", "active@example.com")):
            with self.assertRaises(IntegrityError), transaction.atomic():
                User.objects.create(username=username, email=email, password="Password123!")

    def test_blacklisted_username_recreation_after_soft_delete(self):
        w1 = BlacklistedUsername.objects.create(word="badname")
        w1.delete()
        self.assertIsNotNone(w1.deleted)
        w2 = BlacklistedUsername.objects.create(word="badname")
        self.assertIsNone(w2.deleted)
        self.assertEqual(BlacklistedUsername.objects.filter(word="badname").count(), 1)
        self.assertEqual(BlacklistedUsername.all_objects.filter(word="badname").count(), 2)


class ThemeResolutionTests(SimpleTestCase):
    def test_theme_resolution_precedence_and_legacy_fallback(self):
        for theme in ("classic_light", "classic_dark", "windows7"):
            request = RequestFactory().get("/", HTTP_COOKIE="dark_theme=on")
            request.user = SimpleNamespace(is_authenticated=True, theme=theme)
            self.assertEqual(resolve_theme(request), theme)

        for authenticated in (True, False):
            for cookie, expected in (("on", "classic_dark"), ("off", "classic_light"), ("", "classic_light")):
                request = RequestFactory().get("/", HTTP_COOKIE="dark_theme=" + cookie)
                request.user = SimpleNamespace(is_authenticated=authenticated, theme=None)
                self.assertEqual(resolve_theme(request), expected)

        request = RequestFactory().get("/")
        request.user = SimpleNamespace(is_authenticated=True, theme="unknown")
        self.assertEqual(resolve_theme(request), "classic_light")

    def test_retired_switch_never_sets_cookies(self):
        for payload in ("on", "off"):
            request = RequestFactory().get("/theme_switch.php", {"payload": payload, "next": "https://example.com"})
            response = theme_switch(request)
            self.assertEqual(response.url, reverse("settings_ui"))
            self.assertFalse(response.cookies)

    def test_theme_strings_are_translated_in_all_site_languages(self):
        for language in ("ru", "en", "uk", "be", "kk"):
            with override(language):
                for key in (
                    "THEME_CLASSIC_LIGHT", "THEME_CLASSIC_DARK", "PAGE_SETTINGS_THEME_TITLE",
                    "ERROR_THEME_UNSUPPORTED", "INFO_THEME_FALLBACK", "INFO_THEME_UPDATED",
                ):
                    self.assertNotEqual(gettext(key), key)


@override_settings(CONSTANCE_BACKEND="constance.backends.memory.MemoryBackend")
class ThemePersistenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("themeuser", "theme@example.com")

    def request(self, method="post", data=None, **headers):
        request = getattr(RequestFactory(), method)(reverse("settings_ui"), data or {}, **headers)
        request.user = User.objects.get(pk=self.user.pk)
        request.session = {}
        request._messages = FallbackStorage(request)
        return request

    def test_saves_only_theme_and_resolves_on_another_device(self):
        for theme in ("classic_light", "classic_dark", "windows7"):
            self.assertEqual(settings_ui(self.request(data={"action": "theme", "theme": theme, "windows7_supported": "1"})).status_code, 302)
            self.user.refresh_from_db()
            self.assertEqual((self.user.theme, self.user.home_layout), (theme, "rich"))
            another_device = self.request("get", HTTP_COOKIE="dark_theme=on", HTTP_USER_AGENT="MSIE 6.0")
            self.assertEqual(resolve_theme(another_device), theme)

    def test_invalid_theme_and_windows7_preservation(self):
        for data in ({"theme": "unknown"}, {"theme": "windows7"}, {}):
            settings_ui(self.request(data={"action": "theme", **data}))
            self.user.refresh_from_db()
            self.assertIsNone(self.user.theme)

        self.user.theme = "windows7"
        self.user.save(update_fields=["theme"])
        settings_ui(self.request(data={"action": "theme", "theme": "windows7"}))
        self.user.refresh_from_db()
        self.assertEqual(self.user.theme, "windows7")

        settings_ui(self.request(data={"home_view": "compact"}))
        self.user.refresh_from_db()
        self.assertEqual((self.user.home_layout, self.user.theme), ("compact", "windows7"))

    def test_theme_markup_ie6_safety(self):
        html = settings_ui(self.request("get")).content.decode()
        self.assertIn('id="theme-settings"', html)
        self.assertIn('id="theme-windows7" disabled', html)
        self.assertIn('name="home_view"', html)
        self.assertNotIn('href="/theme_switch.php', html)

        self.user.theme = "windows7"
        self.user.save(update_fields=["theme"])
        w7_html = settings_ui(self.request("get", HTTP_USER_AGENT="MSIE 6.0")).content.decode()
        self.assertNotIn('id="windows7-css"', w7_html)
        self.assertNotIn('id="darkthm-css"', w7_html)
        self.assertIn('id="theme-fallback"', w7_html)

        self.user.theme = "classic_dark"
        self.user.save(update_fields=["theme"])
        dark_html = settings_ui(self.request("get")).content.decode()
        self.assertIn('id="darkthm-css"', dark_html)
        self.assertNotIn('id="windows7-css"', dark_html)


class MemoryLeakFixTests(TestCase):
    def test_user_session_middleware_clears_thread_local_request(self):
        from django.contrib.auth.models import AnonymousUser
        from django.http import HttpResponse
        from apps.core.local import get_current_request, set_current_request
        from apps.user.middleware import UserSessionMiddleware

        rf = RequestFactory()
        set_current_request(None)

        req = rf.get("/")
        req.user = AnonymousUser()
        middleware = UserSessionMiddleware(lambda r: HttpResponse("ok"))
        self.assertEqual(middleware(req).status_code, 200)
        self.assertIsNone(get_current_request())

        def boom(r):
            raise RuntimeError("boom")

        failing_middleware = UserSessionMiddleware(boom)
        with self.assertRaises(RuntimeError):
            failing_middleware(req)
        self.assertIsNone(get_current_request())

    def test_process_login_notification_reuses_get_location_geoip(self):
        from apps.user.tasks import process_login_notification

        user = make_user("geo_login_user", "geologin@example.com", "Pass12345!")
        with mock.patch("apps.user.tasks.get_location_geoip", return_value="Berlin, Germany") as mock_geo, mock.patch(
            "apps.core.notifications.services.NotificationService.send_notification"
        ) as mock_notify:
            process_login_notification.func(user.id, "8.8.8.8", "Mozilla/5.0 Chrome/120.0.0.0")
        mock_geo.assert_called_once_with("8.8.8.8")
        self.assertEqual(mock_notify.call_args.kwargs["meta"]["device_info"]["location"], "Berlin, Germany")

    def test_user_session_middleware_caches_ban_and_session_with_signal_invalidation(self):
        from django.contrib.sessions.backends.db import SessionStore
        from django.core.cache import cache
        from django.http import HttpResponse
        from apps.user.middleware import USER_SESSION_TOUCHED_CACHE_PREFIX, UserSessionMiddleware
        from apps.user.models import UserBan, UserSession

        cache.clear()
        self.addCleanup(cache.clear)
        user = make_user("sess_cache_user", "sesscache@example.com", "Pass12345!")
        rf = RequestFactory()
        session = SessionStore()
        session["_auth_user_id"] = str(user.pk)
        session["_auth_user_backend"] = "django.contrib.auth.backends.ModelBackend"
        session.save()

        def make_req():
            req = rf.get("/")
            req.user = user
            req.session = session
            return req

        mw = UserSessionMiddleware(lambda r: HttpResponse("ok"))
        mw(make_req())
        with self.assertNumQueries(0):
            mw(make_req())

        us = UserSession.objects.get(session_key=session.session_key)
        us.delete()
        self.assertIsNone(cache.get(f"{USER_SESSION_TOUCHED_CACHE_PREFIX}{session.session_key}"))

        with mock.patch("apps.user.signals.refresh_banned_ips_cache"):
            UserBan.objects.create(user=user, reason="test")
        req_after_ban = make_req()
        mw(req_after_ban)
        self.assertFalse(req_after_ban.user.is_authenticated)
