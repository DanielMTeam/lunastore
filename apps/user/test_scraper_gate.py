from datetime import timedelta
from unittest.mock import Mock, patch

from captcha.models import CaptchaStore
from constance.test import override_config
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test import Client, RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.api.token_sessions import issue_tokens
from apps.core.models import Banner
from apps.user.models import NetworkGateEntry, ScraperGateEvent, User
from apps.user.services import abuseipdb, asn, bot_verify
from apps.user.services.scraper_gate import (
    CAPTCHA_PASS_COOKIE_NAME,
    ScraperGateService,
    get_subnet_cidr,
    is_non_routable_ip,
)


def _reset_all_gate_state():
    cache.clear()
    ScraperGateService.reset_caches()
    bot_verify.reset_bot_verify_cache()
    asn.reset_asn_reader()
    asn.reset_hosting_asn_cache()


class AsnServiceTests(TestCase):
    def setUp(self):
        _reset_all_gate_state()

    def tearDown(self):
        _reset_all_gate_state()

    def test_parse_geolite2_and_ipinfo_records(self):
        geolite_rec = {
            "autonomous_system_number": 45102,
            "autonomous_system_organization": "Alibaba (US) Technology Co., Ltd.",
        }
        ipinfo_rec = {
            "asn": "AS132203",
            "as_name": "Tencent Building, Kejizhongyi Avenue",
        }
        info1 = asn._parse_asn_record(geolite_rec)
        info2 = asn._parse_asn_record(ipinfo_rec)
        self.assertEqual(info1, asn.AsnInfo(asn=45102, org="Alibaba (US) Technology Co., Ltd."))
        self.assertEqual(info2, asn.AsnInfo(asn=132203, org="Tencent Building, Kejizhongyi Avenue"))

    def test_hosting_asn_curated_heuristic_isp_and_allowlist(self):
        # Curated hosting ASN
        is_host, reason = asn.is_hosting_asn(asn.AsnInfo(asn=45102, org="Alibaba"))
        self.assertTrue(is_host)
        self.assertIn("45102", reason)

        # Keyword heuristic match
        is_host, _ = asn.is_hosting_asn(asn.AsnInfo(asn=999999, org="SuperFast Cloud VPS Ltd"))
        self.assertTrue(is_host)

        # ISP keyword exclusion overrides hosting keyword
        is_host, _ = asn.is_hosting_asn(asn.AsnInfo(asn=999998, org="Rostelecom Cloud Broadband Telecom"))
        self.assertFalse(is_host)

        # Allowed ASNs override curated list
        is_host, _ = asn.is_hosting_asn(
            asn.AsnInfo(asn=45102, org="Alibaba"),
            allowed_asns=frozenset({45102}),
        )
        self.assertFalse(is_host)

        # Custom hosting ASNs
        is_host, _ = asn.is_hosting_asn(
            asn.AsnInfo(asn=777777, org="Some Provider"),
            custom_hosting_asns=frozenset({777777}),
        )
        self.assertTrue(is_host)

    @override_settings(GEOIP_ASN="nonexistent_asn_db_test.mmdb")
    def test_missing_asn_mmdb_degrades_gracefully(self):
        asn.reset_asn_reader()
        self.assertIsNone(asn.lookup_asn("47.128.1.1"))
        status = asn.get_asn_db_status()
        self.assertFalse(status["exists"])
        self.assertFalse(status["loaded"])


class VerifiedBotTests(TestCase):
    def setUp(self):
        _reset_all_gate_state()

    def tearDown(self):
        _reset_all_gate_state()

    def test_non_bot_ua_makes_zero_dns_calls(self):
        with patch("apps.user.services.bot_verify._verify_rdns_fdns") as mock_dns:
            verified, label = bot_verify.is_verified_search_bot(
                "47.128.1.2",
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0",
            )
            self.assertFalse(verified)
            self.assertEqual(label, "")
            mock_dns.assert_not_called()

    def test_valid_googlebot_verified_and_spoofed_rejected(self):
        with patch("apps.user.services.bot_verify._verify_rdns_fdns", return_value=True):
            verified, label = bot_verify.is_verified_search_bot(
                "66.249.66.1",
                "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            )
            self.assertTrue(verified)
            self.assertEqual(label, "googlebot")

        with patch("apps.user.services.bot_verify._verify_rdns_fdns", return_value=False):
            verified, label = bot_verify.is_verified_search_bot(
                "47.128.99.9",
                "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            )
            self.assertFalse(verified)
            self.assertEqual(label, "")


class AbuseIPDBTests(TestCase):
    def setUp(self):
        _reset_all_gate_state()

    def tearDown(self):
        _reset_all_gate_state()

    def test_score_mapping_and_quota(self):
        self.assertEqual(abuseipdb.score_for_abuse_confidence(10)[0], 0)
        self.assertEqual(abuseipdb.score_for_abuse_confidence(30)[0], 20)
        self.assertEqual(abuseipdb.score_for_abuse_confidence(65)[0], 30)
        self.assertEqual(abuseipdb.score_for_abuse_confidence(90)[0], 45)
        self.assertEqual(abuseipdb.score_for_abuse_confidence(0, in_blacklist=True)[0], 45)

    @override_config(ABUSEIPDB_API_KEY="test-key")
    def test_enqueue_respects_daily_quota_and_dedup(self):
        with patch("apps.user.tasks.check_abuseipdb_ip_task") as mock_task:
            self.assertTrue(abuseipdb.maybe_enqueue_abuseipdb_check("47.128.1.5", daily_limit=10))
            # Duplicate within 5 minutes is suppressed
            self.assertFalse(abuseipdb.maybe_enqueue_abuseipdb_check("47.128.1.5", daily_limit=10))
            mock_task.enqueue.assert_called_once_with(ip="47.128.1.5")

        # Quota exhausted -> does not enqueue
        cache.set(abuseipdb._quota_key(), 10, timeout=3600)
        with patch("apps.user.tasks.check_abuseipdb_ip_task") as mock_task:
            self.assertFalse(abuseipdb.maybe_enqueue_abuseipdb_check("47.128.1.6", daily_limit=10))
            mock_task.enqueue.assert_not_called()


@override_settings(TRUSTED_PROXIES=["127.0.0.1/32"])
class ScraperGateEngineAndMiddlewareTests(TestCase):
    def setUp(self):
        _reset_all_gate_state()
        self.client = Client()
        self.user = User.objects.create_user(
            username="legituser",
            email="legit@example.com",
            password="StrongPassword123!",
        )

    def tearDown(self):
        _reset_all_gate_state()

    def test_subnet_and_non_routable_helpers(self):
        self.assertEqual(get_subnet_cidr("47.128.15.42"), "47.128.15.0/24")
        self.assertEqual(get_subnet_cidr("2001:db8:abcd:1234::5"), "2001:db8:abcd::/48")
        self.assertTrue(is_non_routable_ip("127.0.0.1"))
        self.assertTrue(is_non_routable_ip("10.0.0.5"))
        self.assertTrue(is_non_routable_ip("192.168.1.10"))
        self.assertFalse(is_non_routable_ip("47.128.15.42"))

    @override_config(
        SCRAPER_GATE_MODE="enforce",
        SCRAPER_GATE_ASN_HOSTING_ENABLED=True,
        SCRAPER_GATE_ASN_HOSTING_SCORE=30,
        SCRAPER_GATE_ABUSEIPDB_ENABLED=True,
        SCRAPER_GATE_CAPTCHA_THRESHOLD=50,
        SCRAPER_GATE_AUTH_THRESHOLD=70,
        SCRAPER_GATE_CAPTCHA_PASS_MINUTES=10,
    )
    def test_two_tier_thresholds_captcha_then_auth_wall_and_zero_banner_sql(self):
        Banner.objects.create(title="Ad", url="https://example.com", is_active=True)

        # Clean VPN (Hosting ASN = +30 only) -> < 50 -> allowed
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=24940, org="Hetzner Online GmbH"),
        ):
            resp = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="95.216.1.10")
            self.assertEqual(resp.status_code, 200)

        # Hosting (+30) + AbuseIPDB low (+20) = 50 -> Captcha Gate (403, no Umami, no random_banner SQL)
        cache.set("sg:abuse:95.216.1.11", 30, timeout=3600)
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=24940, org="Hetzner Online GmbH"),
        ):
            with CaptureQueriesContext(connection) as queries:
                resp = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="95.216.1.11")
            self.assertEqual(resp.status_code, 403)
            self.assertEqual(resp.get("X-Scraper-Gate"), "captcha")
            self.assertEqual(resp.get("X-Robots-Tag"), "noindex, nofollow")
            body = resp.content.decode("utf-8")
            self.assertNotIn("analytics.myslivets.com", body)
            self.assertIn("verify_human.php", body)
            self.assertIn("авторизацией", body.lower())
            # Ensure context processor random_banner did not query core_banner
            self.assertFalse(any("core_banner" in q["sql"] for q in queries))

            # Repeat GET reuses the same unsolved CaptchaStore row (does not spam DB)
            count_before = CaptchaStore.objects.count()
            resp2 = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="95.216.1.11")
            self.assertEqual(resp2.status_code, 403)
            self.assertEqual(CaptchaStore.objects.count(), count_before)

            # Solve captcha on /verify_human.php -> gets signed cookie and passes
            store = CaptchaStore.objects.order_by("-id").first()
            solve_resp = self.client.post(
                "/verify_human.php",
                {"captcha_0": store.hashkey, "captcha_1": store.response, "next": "/index.php"},
                REMOTE_ADDR="127.0.0.1",
                HTTP_X_REAL_IP="95.216.1.11",
            )
            self.assertEqual(solve_resp.status_code, 302)
            self.assertIn(CAPTCHA_PASS_COOKIE_NAME, solve_resp.cookies)

            # Subsequent GET passes while score < 70
            pass_resp = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="95.216.1.11")
            self.assertEqual(pass_resp.status_code, 200)

            # Score climbs to >= 70 (Hosting +30 + AbuseIPDB >= 85 -> +45 = 75) -> overrides captcha pass -> Auth-Wall!
            cache.set("sg:abuse:95.216.1.11", 95, timeout=3600)
            with CaptureQueriesContext(connection) as queries_wall:
                wall_resp = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="95.216.1.11")
            self.assertEqual(wall_resp.status_code, 403)
            self.assertEqual(wall_resp.get("X-Scraper-Gate"), "auth_wall")
            wall_body = wall_resp.content.decode("utf-8")
            self.assertNotIn("analytics.myslivets.com", wall_body)
            self.assertIn("/login.php", wall_body)
            self.assertFalse(any("core_banner" in q["sql"] for q in queries_wall))

    @override_config(
        SCRAPER_GATE_MODE="enforce",
        SCRAPER_GATE_ASN_HOSTING_ENABLED=True,
        SCRAPER_GATE_ASN_HOSTING_SCORE=30,
        SCRAPER_GATE_ABUSEIPDB_ENABLED=True,
        SCRAPER_GATE_CAPTCHA_PASS_MINUTES=0,
    )
    def test_zero_captcha_pass_minutes_requires_captcha_every_request(self):
        cache.set("sg:abuse:95.216.1.22", 30, timeout=3600)
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=24940, org="Hetzner"),
        ):
            resp = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="95.216.1.22")
            self.assertEqual(resp.status_code, 403)
            store = CaptchaStore.objects.order_by("-id").first()
            solve_resp = self.client.post(
                "/verify_human.php",
                {"captcha_0": store.hashkey, "captcha_1": store.response, "next": "/index.php"},
                REMOTE_ADDR="127.0.0.1",
                HTTP_X_REAL_IP="95.216.1.22",
            )
            self.assertEqual(solve_resp.status_code, 302)
            self.assertNotIn(CAPTCHA_PASS_COOKIE_NAME, solve_resp.cookies)

            resp2 = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="95.216.1.22")
            self.assertEqual(resp2.status_code, 403)
            self.assertEqual(resp2.get("X-Scraper-Gate"), "captcha")

    @override_config(
        SCRAPER_GATE_MODE="enforce",
        SCRAPER_GATE_BEHAVIORAL_ENABLED=True,
        SCRAPER_GATE_SEARCH_WARN=3,
        SCRAPER_GATE_SEARCH_HIGH=6,
        SCRAPER_GATE_IP_BURST_WARN=100,
        SCRAPER_GATE_IP_BURST_HIGH=200,
    )
    def test_search_flood_triggers_captcha_then_auth_wall_even_on_residential_ip(self):
        rf = RequestFactory()
        with patch("apps.user.services.scraper_gate.lookup_asn", return_value=None):
            for i in range(1, 7):
                req = rf.get(f"/search.php?q=app{i}")
                decision = ScraperGateService.evaluate(req, ip="81.19.82.50")
                if i < 3:
                    self.assertEqual(decision.decision, ScraperGateEvent.Decision.ALLOW)
                elif i < 6:
                    self.assertEqual(decision.decision, ScraperGateEvent.Decision.ALLOW)
                else:
                    self.assertGreaterEqual(decision.score, 45)

        # Combine search_warn (+25) + Hosting ASN (+30) = 55 -> CAPTCHA
        _reset_all_gate_state()
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=45102, org="Alibaba"),
        ):
            for i in range(1, 4):
                req = rf.get(f"/search.php?q=item{i}")
                decision = ScraperGateService.evaluate(req, ip="47.128.10.20")
            self.assertEqual(decision.decision, ScraperGateEvent.Decision.CAPTCHA)
            self.assertGreaterEqual(decision.score, 50)

            # Climb to 6 searches -> +30 +45 = 75 -> AUTH_WALL and persists NetworkGateEntry
            for i in range(4, 7):
                req = rf.get(f"/search.php?q=item{i}")
                decision = ScraperGateService.evaluate(req, ip="47.128.10.20")
            self.assertEqual(decision.decision, ScraperGateEvent.Decision.AUTH_WALL)
            self.assertTrue(
                NetworkGateEntry.objects.filter(
                    target_type=NetworkGateEntry.TargetType.IP,
                    target_value="47.128.10.20",
                    source=NetworkGateEntry.Source.AUTO_IP,
                ).exists()
            )

    @override_config(
        SCRAPER_GATE_MODE="enforce",
        SCRAPER_GATE_ASN_HOSTING_ENABLED=True,
        SCRAPER_GATE_ASN_HOSTING_SCORE=30,
        SCRAPER_GATE_SUBNET_MIN_IPS=4,
        SCRAPER_GATE_SUBNET_MAX_UNIQUE_URLS=4,
        SCRAPER_GATE_SUBNET_MAX_REQS=100,
        SCRAPER_GATE_SUBNET_CGNAT_AUTH_USERS=3,
        SCRAPER_GATE_SUBNET_SCORE=40,
        SCRAPER_GATE_IP_BURST_WARN=100,
        SCRAPER_GATE_IP_BURST_HIGH=200,
        SCRAPER_GATE_IP_UNIQUE_URLS_WARN=100,
        SCRAPER_GATE_IP_UNIQUE_URLS_HIGH=200,
    )
    def test_subnet_auto_escalation_and_cgnat_damper(self):
        rf = RequestFactory()
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=45102, org="Alibaba Singapore"),
        ):
            for idx in range(1, 5):
                req = rf.get(f"/download.php?id={idx}")
                decision = ScraperGateService.evaluate(req, ip=f"47.128.55.{idx}")

            # 4th IP hits subnet anomaly (+40) + Hosting ASN (+30) = 70 -> AUTH_WALL
            self.assertEqual(decision.decision, ScraperGateEvent.Decision.AUTH_WALL)
            self.assertTrue(
                NetworkGateEntry.objects.filter(
                    target_type=NetworkGateEntry.TargetType.CIDR,
                    target_value="47.128.55.0/24",
                    source=NetworkGateEntry.Source.AUTO_SUBNET,
                ).exists()
            )

            # 5th brand new IP in same /24 immediately gets AUTH_WALL
            req5 = rf.get("/index.php")
            decision5 = ScraperGateService.evaluate(req5, ip="47.128.55.99")
            self.assertEqual(decision5.decision, ScraperGateEvent.Decision.AUTH_WALL)

        # CGNAT Damper: if 3+ authenticated users seen in a /24, subnet auto-gate MUST NOT fire
        _reset_all_gate_state()
        for uid in (101, 102, 103):
            ScraperGateService.mark_authenticated_subnet(f"81.19.83.{uid}", uid)

        with patch("apps.user.services.scraper_gate.lookup_asn", return_value=None):
            for idx in range(1, 6):
                req = rf.get(f"/download.php?id={idx}")
                decision_cgnat = ScraperGateService.evaluate(req, ip=f"81.19.83.{idx}")
                self.assertEqual(decision_cgnat.decision, ScraperGateEvent.Decision.ALLOW)
            self.assertFalse(
                NetworkGateEntry.objects.filter(
                    target_type=NetworkGateEntry.TargetType.CIDR,
                    target_value="81.19.83.0/24",
                ).exists()
            )

        # IPv6 /48 subnet auto-escalation
        _reset_all_gate_state()
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=45102, org="Alibaba Singapore"),
        ):
            for idx in range(1, 5):
                req = rf.get(f"/download.php?id={idx}")
                decision_v6 = ScraperGateService.evaluate(req, ip=f"2606:4700:4700:{idx}::1")
            self.assertEqual(decision_v6.decision, ScraperGateEvent.Decision.AUTH_WALL)
            self.assertTrue(
                NetworkGateEntry.objects.filter(
                    target_type=NetworkGateEntry.TargetType.CIDR,
                    target_value="2606:4700:4700::/48",
                    source=NetworkGateEntry.Source.AUTO_SUBNET,
                ).exists()
            )

    @override_config(
        SCRAPER_GATE_MODE="enforce",
        SCRAPER_GATE_ASN_HOSTING_ENABLED=True,
        SCRAPER_GATE_ASN_HOSTING_SCORE=75,
    )
    def test_safety_rails_auth_user_private_ip_exempt_paths_and_shadow_mode(self):
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=45102, org="Alibaba"),
        ):
            # 1. Anonymous user on /index.php gets gated
            resp_anon = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.1.50")
            self.assertEqual(resp_anon.status_code, 403)

            # 2. Exempt paths (/login.php, /robots.txt) are NEVER gated
            self.assertEqual(
                self.client.get("/login.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.1.50").status_code,
                200,
            )
            self.assertEqual(
                self.client.get("/robots.txt", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.1.50").status_code,
                200,
            )

            # 3. Private / loopback IP is NEVER gated
            self.assertEqual(
                self.client.get("/index.php", REMOTE_ADDR="127.0.0.1").status_code,
                200,
            )

            # 4. Authenticated user is NEVER gated even from same hosting IP
            self.client.force_login(self.user)
            self.assertEqual(
                self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.1.50").status_code,
                200,
            )

        # 5. Shadow mode logs event but allows 200 OK
        self.client.logout()
        _reset_all_gate_state()
        with override_config(SCRAPER_GATE_MODE="shadow"):
            with patch(
                "apps.user.services.scraper_gate.lookup_asn",
                return_value=asn.AsnInfo(asn=45102, org="Alibaba"),
            ):
                resp_shadow = self.client.get("/index.php", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.1.51")
                self.assertEqual(resp_shadow.status_code, 200)
                self.assertTrue(
                    ScraperGateEvent.objects.filter(ip="47.128.1.51", mode="shadow").exists()
                )

    @override_config(
        SCRAPER_GATE_MODE="enforce",
        SCRAPER_GATE_ASN_HOSTING_ENABLED=True,
        SCRAPER_GATE_ASN_HOSTING_SCORE=75,
    )
    @override_settings(ROOT_URLCONF="lunastore.urls_private", ALLOWED_HOSTS=["localhost", "testserver"])
    def test_admin_service_urls_private_is_never_blocked(self):
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=45102, org="Alibaba"),
        ):
            resp = self.client.get("/", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.1.77")
            self.assertNotEqual(resp.status_code, 403)

    @override_config(
        SCRAPER_GATE_MODE="enforce",
        SCRAPER_GATE_ASN_HOSTING_ENABLED=True,
        SCRAPER_GATE_ASN_HOSTING_SCORE=75,
        SCRAPER_GATE_API_ENABLED=False,
    )
    @override_settings(ROOT_URLCONF="lunastore.urls_api", ALLOWED_HOSTS=["localhost", "testserver"])
    def test_api_throttle_respects_flag_and_jwt_auth(self):
        api_client = APIClient()
        with patch(
            "apps.user.services.scraper_gate.lookup_asn",
            return_value=asn.AsnInfo(asn=45102, org="Alibaba"),
        ):
            # When SCRAPER_GATE_API_ENABLED=False, anonymous API requests pass
            resp = api_client.get("/v3/health/", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.2.1")
            self.assertEqual(resp.status_code, 200)

            # When SCRAPER_GATE_API_ENABLED=True, anonymous gated IP gets 429 throttled, while JWT passes
            with override_config(SCRAPER_GATE_API_ENABLED=True):
                ScraperGateService.invalidate_config_cache()
                resp_anon = api_client.get("/v3/apps/", REMOTE_ADDR="127.0.0.1", HTTP_X_REAL_IP="47.128.2.1")
                self.assertEqual(resp_anon.status_code, 429)

                tokens = issue_tokens(self.user)
                resp_jwt = api_client.get(
                    "/v3/apps/",
                    REMOTE_ADDR="127.0.0.1",
                    HTTP_X_REAL_IP="47.128.2.1",
                    HTTP_AUTHORIZATION=f"Bearer {tokens['access']}",
                )
                self.assertEqual(resp_jwt.status_code, 200)

    def test_clear_trash_and_model_normalization(self):
        entry = NetworkGateEntry.objects.create(
            target_type=NetworkGateEntry.TargetType.ASN,
            target_value="AS45102",
            action=NetworkGateEntry.Action.REQUIRE_AUTH,
            source=NetworkGateEntry.Source.AUTO_ASN,
            expires_at=timezone.now() - timedelta(days=10),
        )
        self.assertEqual(entry.target_value, "45102")

        old_event = ScraperGateEvent.objects.create(
            ip="47.128.3.1",
            score=75,
            decision=ScraperGateEvent.Decision.AUTH_WALL,
            mode="enforce",
        )
        ScraperGateEvent.objects.filter(pk=old_event.pk).update(
            created_at=timezone.now() - timedelta(days=40),
        )

        call_command("clear_trash", days=30)
        self.assertFalse(NetworkGateEntry.objects.filter(pk=entry.pk).exists())
        self.assertFalse(ScraperGateEvent.objects.filter(pk=old_event.pk).exists())
