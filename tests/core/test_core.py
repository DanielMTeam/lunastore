import json
import os
import tempfile
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import requests
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache
from django.core.checks import Tags, run_checks
from django.core.management import call_command
from django.db.utils import OperationalError
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.core.admin import CustomThemeAdmin
from apps.core.local import set_current_request
from apps.core.media import extract_spire_public_hash, spire_thumb_url
from apps.core.middleware import FallbackGeoRedirectMiddleware, RateLimitMiddleware
from apps.core.mixins import CDNTokenValidationMixin
from apps.core.models import CustomTheme
from apps.core.search.service import SearchService
from apps.core.staticfiles import StaticFilesStorage
from apps.core.tasks import send_telegram_notification, send_telegram_notification_task
from apps.core.utils import get_client_ip, get_country_from_request, get_geo_domains
from apps.marketplace.admin import AppCreateRequestsAdmin, AppEditRequestsAdmin, ApplicationAdmin
from apps.marketplace.models import Collection, CollectionItem
from apps.user.models import User
from tests.helpers import make_app, make_category, make_distribution, make_platform, make_user

HASH_PNG = "ab" + "cd" + "1" * 60
HASH_JPG = "ef" + "01" + "2" * 60
HASH_THEME = "34" + "56" + "7" * 60
PNG_PATH = f"public/ab/cd/{HASH_PNG}.png"
JPG_PATH = f"public/ef/01/{HASH_JPG}.jpg"
THEME_PATH = f"public/34/56/{HASH_THEME}.png"


class SitemapAndRobotsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.author = make_user("author_user", "author@example.com", "testpassword123", is_active=True)
        cls.inactive_user = make_user("inactive_user", "inactive@example.com", "testpassword123", is_active=False)
        cls.public_category = make_category("PublicCategory", "Public category description", is_admin_only=False)
        cls.admin_category = make_category("AdminCategory", "Admin category description", is_admin_only=True)
        xp = make_platform("windows_xp", "Windows XP")

        cls.public_app = make_app(cls.author, "PublicApp", "Public app description", platforms=(xp,), categories=(cls.public_category,))
        cls.dmca_app = make_app(cls.author, "DmcaApp", "Dmca app description", platforms=(xp,), is_under_dmca=True)
        make_distribution(cls.public_app, xp, "1.0.0", "https://example.com/dist.zip", changelog="Initial release")
        make_distribution(cls.dmca_app, xp, "1.0.0", "https://example.com/dmca.zip", changelog="DMCA release")
        cls.private_app = make_app(cls.author, "PrivateApp", "Private app description", is_private=True)
        cls.deleted_app = make_app(cls.author, "DeletedApp", "Deleted app description")
        cls.deleted_app.delete()

        cls.public_collection = Collection.objects.create(
            owner=cls.author, title="PublicCollection", description="Public", is_public=True, is_system=False,
        )
        CollectionItem.objects.create(collection=cls.public_collection, application=cls.public_app)
        cls.empty_collection = Collection.objects.create(
            owner=cls.author, title="EmptyCollection", description="Empty", is_public=True, is_system=False,
        )
        cls.private_collection = Collection.objects.create(
            owner=cls.author, title="PrivateCollection", description="Private", is_public=False, is_system=False,
        )
        cls.system_collection = Collection.objects.create(
            owner=cls.author, title="Likes", description="System likes", is_public=True, is_system=True,
        )

    def test_sitemap_xml_response(self):
        response = self.client.get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)
        self.assertIn("application/xml", response.headers["Content-Type"])
        content = response.content.decode("utf-8")

        for expected in (
            "/index.php",
            f"/category.php?id={self.public_category.id}",
            f"/app.php?id={self.public_app.id}",
            f"/download.php?id={self.public_app.id}",
            f"/collections.php?page=view&amp;id={self.public_collection.id}",
            f"/profile.php?id={self.author.id}",
            "/help_center.php?page=faq",
        ):
            self.assertIn(expected, content)

        for hidden in (
            f"/app.php?id={self.dmca_app.id}",
            f"/download.php?id={self.dmca_app.id}",
            f"/category.php?id={self.admin_category.id}",
            f"/app.php?id={self.private_app.id}",
            f"/app.php?id={self.deleted_app.id}",
            f"/collections.php?page=view&amp;id={self.empty_collection.id}",
            f"/collections.php?page=view&amp;id={self.private_collection.id}",
            f"/collections.php?page=view&amp;id={self.system_collection.id}",
            f"/profile.php?id={self.inactive_user.id}",
            "/admin/",
            "/login.php",
        ):
            self.assertNotIn(hidden, content)

    def test_sitemap_sections(self):
        for section in ("static", "categories", "apps", "downloads", "collections", "authors"):
            with self.subTest(section=section):
                response = self.client.get(f"/sitemap-{section}.xml")
                self.assertEqual(response.status_code, 200)
                self.assertIn("application/xml", response.headers["Content-Type"])

    def test_robots_txt_response(self):
        response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/plain", response.headers["Content-Type"])
        self.assertEqual(response.headers.get("Cache-Control"), "public, max-age=86400")
        content = response.content.decode("utf-8")
        for expected in (
            "User-agent: *", "Disallow: /admin/", "Disallow: /method/",
            "Disallow: /login.php", "Disallow: /register.php", "Disallow: /settings.php",
            "Disallow: /app_add.php", "Sitemap: https://testserver/sitemap.xml",
        ):
            self.assertIn(expected, content)


class TLSVerificationChecksTest(SimpleTestCase):
    def _security_issue_ids(self):
        return [issue.id for issue in run_checks(tags=[Tags.security])]

    def test_tls_check_warnings(self):
        with override_settings(OIDC_VERIFY_SSL=False):
            self.assertIn("core.W001", self._security_issue_ids())
        with override_settings(OIDC_VERIFY_SSL="certs/definitely-missing.pem"):
            self.assertIn("core.W002", self._security_issue_ids())
        with mock.patch.dict(os.environ, {"LUNAPASSPORT_VERIFY_SSL": "False"}):
            self.assertIn("core.W004", self._security_issue_ids())
        with override_settings(SENTRY_CA_BUNDLE="certs/definitely-missing.pem"):
            self.assertIn("core.W005", self._security_issue_ids())

        with tempfile.NamedTemporaryFile("wb", suffix=".pem", delete=False) as fh:
            fh.write(b"not a pem certificate")
            bundle_path = fh.name
        try:
            with mock.patch.dict(os.environ, {"LUNAPASSPORT_CA_BUNDLE": bundle_path}):
                self.assertIn("core.W003", self._security_issue_ids())
        finally:
            os.unlink(bundle_path)


class TasksAndWorkerIntegrationTest(TestCase):
    def test_send_telegram_notification_missing_config(self):
        with override_settings(TELEGRAM_BOT_TOKEN="", TELEGRAM_LOG_CHAT_ID=""):
            self.assertFalse(send_telegram_notification_task.call("test message"))

    @mock.patch("apps.core.tasks.requests.post")
    def test_send_telegram_notification_success(self, mock_post):
        mock_post.return_value.status_code = 200
        with override_settings(TELEGRAM_BOT_TOKEN="mock_token", TELEGRAM_LOG_CHAT_ID="12345", TELEGRAM_LOG_TOPIC_ID=678):
            self.assertTrue(send_telegram_notification_task.call("hello telegram"))
        payload = mock_post.call_args[1]["json"]
        self.assertEqual((payload["chat_id"], payload["text"], payload["message_thread_id"]), ("12345", "hello telegram", 678))

    @mock.patch("apps.core.tasks.time.sleep")
    @mock.patch("apps.core.tasks.requests.post")
    def test_send_telegram_notification_retry_on_network_failure(self, mock_post, _mock_sleep):
        mock_post.side_effect = requests.RequestException("Connection timed out")
        with override_settings(TELEGRAM_BOT_TOKEN="mock_token", TELEGRAM_LOG_CHAT_ID="12345"):
            self.assertFalse(send_telegram_notification_task.call("fail test", max_retries=3, retry_delay=0.1))
        self.assertEqual(mock_post.call_count, 3)

    def test_send_telegram_notification_helper_enqueues(self):
        with mock.patch("apps.core.tasks.send_telegram_notification_task") as mock_task:
            with self.captureOnCommitCallbacks(execute=True):
                send_telegram_notification("queue test message")
            mock_task.enqueue.assert_called_once_with("queue test message")

    def test_run_tasks_worker_recovers_from_db_operational_error(self):
        mock_backend = mock.MagicMock()
        mock_backend.get_client.return_value = mock.MagicMock()
        mock_result = mock.MagicMock(id="task-87654321", status="SUCCESSFUL")
        with (
            mock.patch("django.tasks.task_backends", {"default": mock_backend}),
            mock.patch("apps.core.management.commands.run_tasks_worker.close_old_connections") as mock_close,
            mock.patch("apps.core.management.commands.run_tasks_worker.connections.close_all") as mock_close_all,
            mock.patch(
                "apps.core.management.commands.run_tasks_worker.executor.process_one_task",
                side_effect=[OperationalError("the connection is closed"), mock_result],
            ) as mock_process,
        ):
            out = StringIO()
            call_command("run_tasks_worker", continuous=True, max_tasks=1, interval=0, stdout=out)

        self.assertEqual(mock_process.call_count, 2)
        mock_close_all.assert_called_once()
        self.assertEqual(mock_close.call_count, 4)
        self.assertIn("Processed task task-876", out.getvalue())


@override_settings(ROOT_URLCONF="lunastore.urls_private", MEILISEARCH_ENABLED=False)
class AdminBroadcastNotificationViewTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser("admin_broadcast_test", "admin_broadcast@example.com", "adminpassword123")
        cls.user1 = make_user("user1_broadcast_test", "user1_broadcast@example.com", "password123", is_active=True)
        cls.user2 = make_user("user2_broadcast_test", "user2_broadcast@example.com", "password123", is_active=True)
        cls.inactive_user = make_user("inactive_broadcast_test", "inactive_broadcast@example.com", "password123", is_active=False)

    def setUp(self):
        self.client.force_login(self.superuser)

    @mock.patch("apps.core.admin_views.broadcast_notification_task")
    def test_broadcast_to_single_user(self, mock_task):
        response = self.client.post(reverse("broadcast"), {
            "title": "Important Notification", "content": "Message for single user",
            "level": "important", "user_id": self.user1.id,
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        mock_task.enqueue.assert_called_once_with(
            user_ids=[self.user1.id], title="Important Notification",
            content="Message for single user", meta={"type": "important", "icon": "system.png"},
        )
        self.assertTrue(any(f"ID {self.user1.id}" in str(m) for m in response.context["messages"]))

    @mock.patch("apps.core.admin_views.broadcast_notification_task")
    def test_broadcast_to_all_active_users(self, mock_task):
        response = self.client.post(reverse("broadcast"), {
            "title": "Broadcast Notification", "content": "Message for all active users",
            "level": "normal", "user_id": "",
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        kwargs = mock_task.enqueue.call_args.kwargs
        self.assertIn(self.user1.id, kwargs["user_ids"])
        self.assertIn(self.user2.id, kwargs["user_ids"])
        self.assertIn(self.superuser.id, kwargs["user_ids"])
        self.assertNotIn(self.inactive_user.id, kwargs["user_ids"])
        self.assertEqual(kwargs["meta"], {"type": "normal", "icon": "system.png"})

    @mock.patch("apps.core.admin_views.broadcast_notification_task")
    def test_broadcast_to_non_existent_user(self, mock_task):
        response = self.client.post(reverse("broadcast"), {
            "title": "Missing User", "content": "Message for ghost",
            "level": "critical", "user_id": 999999,
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        mock_task.enqueue.assert_not_called()
        self.assertTrue(any(m.tags == "error" or "999999" in str(m) for m in response.context["messages"]))


class StaticFilesStorageFallbackTest(SimpleTestCase):
    def test_storage_fallback_and_normalization(self):
        storage = StaticFilesStorage()
        storage.hashed_files["css/broken.css"] = "css/broken.badhash123.css"
        self.assertEqual(storage.url("./css/broken.css"), "/staticfiles/css/broken.css")
        self.assertEqual(storage.url("./css/main.css"), storage.url("css/main.css"))


class _GeoIPTestMixin:
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.factory = RequestFactory()
        self.geo_config = SimpleNamespace(
            GEO_DOMAIN_PROXY_ENABLED=True,
            GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS=False,
            GEO_DOMAIN_OVERRIDES=json.dumps({
                "RU": {
                    "BASE_URL": "ru.lunastore.app",
                    "API_URL": "//api.ru.lunastore.app",
                    "SPIRE_URL": "//spire.ru.lunastore.app",
                }
            }),
        )
        for target in ("apps.core.utils.config", "apps.core.middleware.config"):
            patcher = mock.patch(target, self.geo_config)
            patcher.start()
            self.addCleanup(patcher.stop)
        geoip_patcher = mock.patch("apps.core.utils.get_country_code", return_value="Unknown")
        geoip_patcher.start()
        self.addCleanup(geoip_patcher.stop)


@override_settings(
    ALLOWED_HOSTS=["testserver", "lunastore.app", "ru.lunastore.app", "api.ru.lunastore.app", "spire.ru.lunastore.app"],
    TRUSTED_PROXIES=["127.0.0.1/32"],
)
class GeoIPDetectionAndRoutingTest(_GeoIPTestMixin, SimpleTestCase):
    def test_country_headers_and_priority(self):
        cases = (
            ({"HTTP_X_COUNTRY_CODE": "RU"}, "RU"),
            ({"HTTP_CF_IPCOUNTRY": "KZ"}, "KZ"),
            ({"HTTP_X_GEOIP_COUNTRY": "BY"}, "BY"),
            ({"HTTP_X_COUNTRY_CODE": "RU", "HTTP_CF_IPCOUNTRY": "US"}, "RU"),
        )
        for headers, expected in cases:
            with self.subTest(headers=headers):
                self.assertEqual(get_country_from_request(self.factory.get("/", **headers)), expected)

    @mock.patch("apps.core.utils.get_country_code", return_value="DE")
    def test_country_from_request_fallback_and_caching(self, mock_get_code):
        request = self.factory.get("/", REMOTE_ADDR="198.51.100.42")
        self.assertEqual(get_country_from_request(request), "DE")
        mock_get_code.assert_called_once_with("198.51.100.42")
        mock_get_code.reset_mock()
        self.assertEqual(get_country_from_request(request), "DE")
        mock_get_code.assert_not_called()

    def test_main_domain_does_not_select_mirror_by_country(self):
        from django.conf import settings

        with mock.patch("apps.core.utils.get_country_from_request") as country_lookup:
            request = self.factory.get("/", HTTP_HOST="lunastore.app", HTTP_X_COUNTRY_CODE="RU")
            self.assertEqual(get_geo_domains(request), {"API_URL": settings.API_URL, "SPIRE_URL": settings.LUNASPIRE_URL})
            country_lookup.assert_not_called()

    def test_api_and_cdn_mirror_hosts_select_regional_urls(self):
        for host in ("api.ru.lunastore.app", "spire.ru.lunastore.app"):
            with self.subTest(host=host):
                domains = get_geo_domains(self.factory.get("/", HTTP_HOST=host, HTTP_X_COUNTRY_CODE="DE"))
                self.assertEqual(domains["API_URL"], "//api.ru.lunastore.app")
                self.assertEqual(domains["SPIRE_URL"], "//spire.ru.lunastore.app")

    def test_opt_in_country_redirect_does_not_replace_hostname_cache(self):
        request = self.factory.get("/", HTTP_HOST="lunastore.app", HTTP_X_COUNTRY_CODE="RU")
        primary = get_geo_domains(request)
        self.assertNotIn("BASE_URL", primary)
        self.assertEqual(get_geo_domains(request, allow_country_fallback=True)["BASE_URL"], "ru.lunastore.app")
        self.assertEqual(get_geo_domains(request), primary)

    def test_geo_domains_disabled_and_invalid_values(self):
        from django.conf import settings

        request = self.factory.get("/", HTTP_HOST="ru.lunastore.app", HTTP_X_COUNTRY_CODE="RU")
        with mock.patch.object(self.geo_config, "GEO_DOMAIN_PROXY_ENABLED", False):
            self.assertNotIn("BASE_URL", get_geo_domains(request))

        for value in (None, 123, [], {}, "", "   "):
            with self.subTest(value=value):
                overrides = json.dumps({"RU": {key: value for key in ("BASE_URL", "API_URL", "SPIRE_URL")}})
                with mock.patch.object(self.geo_config, "GEO_DOMAIN_OVERRIDES", overrides):
                    self.assertEqual(
                        get_geo_domains(self.factory.get("/", HTTP_X_COUNTRY_CODE="RU")),
                        {"API_URL": settings.API_URL, "SPIRE_URL": settings.LUNASPIRE_URL},
                    )

        partial = json.dumps({"RU": {"BASE_URL": "ru.lunastore.app", "API_URL": None}})
        with mock.patch.object(self.geo_config, "GEO_DOMAIN_OVERRIDES", partial):
            domains = get_geo_domains(self.factory.get("/", HTTP_HOST="ru.lunastore.app", HTTP_X_COUNTRY_CODE="RU"))
            self.assertEqual(domains["BASE_URL"], "ru.lunastore.app")
            self.assertEqual(domains["API_URL"], settings.API_URL)

    def test_fallback_redirect_middleware_behavior(self):
        middleware = FallbackGeoRedirectMiddleware(lambda req: HttpResponse("OK"))
        request = self.factory.get("/index.php", HTTP_X_COUNTRY_CODE="RU", HTTP_HOST="lunastore.app")
        self.assertEqual(middleware(request).status_code, 200)

        with mock.patch.object(self.geo_config, "GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS", True):
            mirror_req = self.factory.get("/index.php", HTTP_X_COUNTRY_CODE="RU", HTTP_HOST="ru.lunastore.app")
            self.assertEqual(middleware(mirror_req).status_code, 200)
            self.assertEqual(
                middleware(self.factory.post("/index.php", HTTP_X_COUNTRY_CODE="RU", HTTP_HOST="lunastore.app")).status_code, 200,
            )
            for path in ("/media/test.png", "/staticfiles/js/app.js", "/method/test/"):
                self.assertEqual(middleware(self.factory.get(path, HTTP_X_COUNTRY_CODE="RU", HTTP_HOST="lunastore.app")).status_code, 200)

    def test_country_from_request_sanitization(self):
        for bad in ("XX", "T1", "RUS", "R1", "ru1", "R$", "12", "", "   ", "R\nU"):
            self.assertEqual(get_country_from_request(self.factory.get("/", HTTP_X_COUNTRY_CODE=bad)), "Unknown")
        self.assertEqual(get_country_from_request(self.factory.get("/", HTTP_X_COUNTRY_CODE="  RU  ")), "RU")

    @override_settings(TRUSTED_PROXIES=[])
    def test_country_headers_require_explicit_proxy_trust(self):
        for peer in ("127.0.0.1", "10.0.0.2", "93.184.216.34"):
            with self.subTest(peer=peer):
                request = self.factory.get(
                    "/", REMOTE_ADDR=peer, HTTP_X_COUNTRY_CODE="RU", HTTP_CF_IPCOUNTRY="RU",
                    HTTP_X_GEOIP_COUNTRY="RU", HTTP_X_GEOIP_COUNTRY_CODE="RU",
                )
                self.assertEqual(get_country_from_request(request), "Unknown")

    def test_mirror_host_does_not_override_client_country(self):
        request = self.factory.get("/", HTTP_HOST="ru.lunastore.app", HTTP_X_COUNTRY_CODE="DE")
        self.assertEqual(get_geo_domains(request)["BASE_URL"], "ru.lunastore.app")
        self.assertEqual(get_country_from_request(request), "DE")

    @mock.patch("apps.core.utils.get_country_code", return_value="DE")
    def test_country_from_request_spoofing_protection(self, mock_get_code):
        request = self.factory.get("/", HTTP_X_COUNTRY_CODE="US", REMOTE_ADDR="93.184.216.34")
        self.assertEqual(get_country_from_request(request), "DE")
        mock_get_code.assert_called_once_with("93.184.216.34")
        self.assertEqual(get_country_from_request(self.factory.get("/", HTTP_X_COUNTRY_CODE="US", REMOTE_ADDR="127.0.0.1")), "US")

    def test_geo_domains_normalization(self):
        overrides = json.dumps({
            "RU": {"BASE_URL": "https://ru.lunastore.app/", "API_URL": "//api.ru.lunastore.app", "SPIRE_URL": "//spire.ru.lunastore.app"},
        })
        with mock.patch.object(self.geo_config, "GEO_DOMAIN_OVERRIDES", overrides):
            domains = get_geo_domains(self.factory.get("/", HTTP_HOST="ru.lunastore.app", HTTP_X_COUNTRY_CODE="RU"))
        self.assertEqual(domains, {
            "BASE_URL": "ru.lunastore.app", "API_URL": "//api.ru.lunastore.app", "SPIRE_URL": "//spire.ru.lunastore.app",
        })


@override_settings(
    ALLOWED_HOSTS=["testserver", "lunastore.app", "ru.lunastore.app", "api.ru.lunastore.app", "spire.ru.lunastore.app"],
    TRUSTED_PROXIES=["127.0.0.1/32"],
)
class GeoIPClientIntegrationTest(_GeoIPTestMixin, TestCase):
    def test_invalid_geo_domain_values_do_not_break_requests(self):
        overrides = json.dumps({"RU": {"BASE_URL": 123, "SPIRE_URL": None}})
        with mock.patch.object(self.geo_config, "GEO_DOMAIN_OVERRIDES", overrides):
            self.assertEqual(self.client.get("/index.php", HTTP_X_COUNTRY_CODE="RU").status_code, 200)

    def test_fallback_redirect_through_django_client(self):
        with mock.patch.object(self.geo_config, "GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS", True):
            response = self.client.get("/index.php?q=test", HTTP_X_COUNTRY_CODE="RU", HTTP_HOST="lunastore.app")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "http://ru.lunastore.app/index.php?q=test")


class CDNFileInfoURLTest(SimpleTestCase):
    @override_settings(LUNASPIRE_SECRET_KEY="test-cdn-secret-at-least-32-characters")
    @mock.patch("apps.core.mixins.requests.get")
    def test_server_requests_use_absolute_urls(self, mock_get):
        mock_get.return_value.status_code = 200
        mock_get.return_value.json.return_value = {"status": 200, "info": [{"path": "icons/test.png"}]}
        for base_url, expected in (
            ("//spire.ru.lunastore.app/", "https://spire.ru.lunastore.app/cdn/info"),
            ("https://spire.ru.lunastore.app", "https://spire.ru.lunastore.app/cdn/info"),
            ("http://127.0.0.1:6080/", "http://127.0.0.1:6080/cdn/info"),
        ):
            with self.subTest(base_url=base_url), mock.patch("apps.core.local.get_geo_spire_url", return_value=base_url):
                self.assertEqual(CDNTokenValidationMixin().get_cdn_file_info(1, fields="path"), {"path": "icons/test.png"})
                actual_url = mock_get.call_args.args[0]
                self.assertEqual(actual_url, expected)
                self.assertEqual(requests.Request("GET", actual_url).prepare().url, expected)


class TaskPatchesTestCase(SimpleTestCase):
    def setUp(self):
        super().setUp()
        from apps.core.task_patches import patch_redis_tasks_resolver
        patch_redis_tasks_resolver()

    def test_safe_resolve_task_normal(self):
        from django_tasks_redis.backends import RedisTaskBackend

        backend = RedisTaskBackend(alias="default", params={"OPTIONS": {}})
        task = backend._resolve_task("apps.core.tasks.send_telegram_notification")
        self.assertTrue(callable(task) or hasattr(task, "func"))

    def test_safe_resolve_task_synthesizes_flush_analytics(self):
        import apps.analytics.tasks
        from django_tasks_redis.backends import RedisTaskBackend

        orig_attr = getattr(apps.analytics.tasks, "flush_analytics_task", None)
        try:
            if hasattr(apps.analytics.tasks, "flush_analytics_task"):
                delattr(apps.analytics.tasks, "flush_analytics_task")
            backend = RedisTaskBackend(alias="default", params={"OPTIONS": {}})
            with mock.patch("importlib.reload", side_effect=Exception("reload error")):
                task = backend._resolve_task("apps.analytics.tasks.flush_analytics_task")
                self.assertIsNotNone(task)
                result = task.func() if hasattr(task, "func") else task()
                self.assertIsInstance(result, dict)
        finally:
            if orig_attr is not None:
                setattr(apps.analytics.tasks, "flush_analytics_task", orig_attr)

    def test_safe_resolve_task_discards_unknown_task(self):
        from django_tasks_redis.backends import RedisTaskBackend

        backend = RedisTaskBackend(alias="default", params={"OPTIONS": {}})
        task = backend._resolve_task("apps.core.tasks.fictional_unregistered_task")
        self.assertIsNotNone(task)
        result = task.func() if hasattr(task, "func") else task()
        self.assertEqual(result.get("status"), "discarded")


class ClientIPResolutionTest(SimpleTestCase):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()

    def test_trusted_proxy_resolves_forwarded_headers(self):
        with override_settings(TRUSTED_PROXIES=["172.18.0.1/32"]):
            self.assertEqual(get_client_ip(self.factory.get(
                "/", REMOTE_ADDR="172.18.0.1", HTTP_CF_CONNECTING_IP="203.0.113.10", HTTP_X_REAL_IP="198.51.100.2",
            )), "203.0.113.10")
            self.assertEqual(get_client_ip(self.factory.get(
                "/", REMOTE_ADDR="172.18.0.1", HTTP_X_REAL_IP="198.51.100.2",
            )), "198.51.100.2")
            self.assertEqual(get_client_ip(self.factory.get(
                "/", REMOTE_ADDR="172.18.0.1", HTTP_X_FORWARDED_FOR="198.51.100.3, 172.18.0.1",
            )), "198.51.100.3")

    def test_trusted_proxy_cache_updates_with_override_settings(self):
        req = self.factory.get("/", REMOTE_ADDR="172.18.0.1", HTTP_X_REAL_IP="198.51.100.5")
        with override_settings(TRUSTED_PROXIES=["172.19.0.1/32"]):
            self.assertEqual(get_client_ip(req), "172.18.0.1")
        with override_settings(TRUSTED_PROXIES=["172.18.0.1/32"]):
            self.assertEqual(get_client_ip(req), "198.51.100.5")

    def test_untrusted_peer_ignores_forwarded_headers(self):
        with override_settings(TRUSTED_PROXIES=["172.18.0.1/32"]):
            req = self.factory.get(
                "/", REMOTE_ADDR="93.184.216.34",
                HTTP_CF_CONNECTING_IP="198.51.100.9", HTTP_X_REAL_IP="198.51.100.9", HTTP_X_FORWARDED_FOR="198.51.100.9",
            )
            self.assertEqual(get_client_ip(req), "93.184.216.34")


class RateLimitMiddlewareTests(SimpleTestCase):
    def test_configured_request_count_and_window(self):
        local_cache = LocMemCache("rate-limit-test", {})
        local_cache.clear()
        middleware = RateLimitMiddleware(lambda request: HttpResponse("OK"))
        factory = RequestFactory()
        # rate_limit_window = max requests, rate_limit = window in sec
        config = SimpleNamespace(RATE_LIMIT_WINDOW=3, RATE_LIMIT=35)

        with (
            mock.patch("apps.core.middleware.config", config),
            mock.patch("apps.user.services.login_security.cache", local_cache),
            mock.patch("django.core.cache.backends.locmem.time.time", return_value=1000) as clock,
        ):
            request = factory.get("/app.php", REMOTE_ADDR="192.0.2.1")
            for _ in range(3):
                response = middleware(request)
                self.assertEqual(response.status_code, 200)
            self.assertEqual(response["X-RateLimit-Limit"], "3")
            self.assertEqual(response["X-RateLimit-Remaining"], "0")
            self.assertEqual(middleware(request).status_code, 429)
            self.assertEqual(middleware(factory.get("/app.php", REMOTE_ADDR="192.0.2.2")).status_code, 200)

            clock.return_value = 1036
            self.assertEqual(middleware(request).status_code, 200)


class TranslationPercentTests(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        settings_override = override_settings(BASE_DIR=self.root)
        settings_override.enable()
        self.addCleanup(settings_override.disable)
        self.path = self.root / "locale/ru/LC_MESSAGES/django.po"
        self.path.parent.mkdir(parents=True)
        self.original = b'msgid "COUNT %(counter)s"\r\nmsgstr "%%(counter)s / 100%%"\r\n'
        self.path.write_bytes(self.original)

    def test_dry_run_does_not_modify_catalog(self):
        output = StringIO()
        call_command("fix_translation_percents", dry_run=True, stdout=output)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertIn("Found 1 escaped placeholders", output.getvalue())

    def test_fix_preserves_literal_percent_and_line_endings(self):
        call_command("fix_translation_percents", stdout=StringIO())
        self.assertEqual(self.path.read_bytes(), b'msgid "COUNT %(counter)s"\r\nmsgstr "%(counter)s / 100%%"\r\n')

    def test_repeated_run_has_no_replacements(self):
        call_command("fix_translation_percents", stdout=StringIO())
        output = StringIO()
        call_command("fix_translation_percents", stdout=output)
        self.assertIn("Fixed 0 escaped placeholders", output.getvalue())


@override_settings(LUNASPIRE_URL="//spire.example.test")
class SpireThumbnailHelperTests(SimpleTestCase):
    def tearDown(self):
        set_current_request(None)

    def test_extract_spire_public_hash(self):
        self.assertEqual(extract_spire_public_hash(PNG_PATH), (HASH_PNG, "png"))
        self.assertEqual(extract_spire_public_hash("/" + JPG_PATH), (HASH_JPG, "jpg"))
        self.assertEqual(extract_spire_public_hash(f"public/ab/cd/{HASH_PNG}"), (HASH_PNG, ""))
        self.assertEqual(extract_spire_public_hash(f"public/AB/CD/{HASH_PNG.upper()}.PNG"), (HASH_PNG, "png"))
        for bad in (
            f"PUBLIC/AB/CD/{HASH_PNG.upper()}.PNG", f"public/00/cd/{HASH_PNG}.png", f"public/ab/00/{HASH_PNG}.png",
            "icons/test.png", "cdn/icon.png", f"{PNG_PATH}?v=1", f"{PNG_PATH}#top", "",
        ):
            self.assertIsNone(extract_spire_public_hash(bad))

    def test_spire_thumb_url_variants(self):
        self.assertEqual(spire_thumb_url(""), "")
        self.assertEqual(spire_thumb_url(None), "")
        self.assertEqual(spire_thumb_url(PNG_PATH, "icon"), f"//spire.example.test/img/{HASH_PNG}@96x0.png")
        self.assertEqual(spire_thumb_url("/" + JPG_PATH, "avatar"), f"//spire.example.test/img/{HASH_JPG}@96x0.jpg")
        self.assertEqual(spire_thumb_url(PNG_PATH, "screenshot"), f"//spire.example.test/img/{HASH_PNG}@240x0.jpg")
        self.assertEqual(spire_thumb_url(THEME_PATH, "theme_preview"), f"//spire.example.test/img/{HASH_THEME}@360x0.jpg")
        self.assertEqual(spire_thumb_url(f"//spire.example.test/{PNG_PATH}", "icon_lg"), f"//spire.example.test/img/{HASH_PNG}@128x0.png")
        self.assertEqual(spire_thumb_url(f"https://spire.example.test/{JPG_PATH}", "icon_sm"), f"https://spire.example.test/img/{HASH_JPG}@64x0.jpg")
        self.assertEqual(spire_thumb_url(f"http://spire.example.test/{PNG_PATH}", "avatar_sm"), f"http://spire.example.test/img/{HASH_PNG}@64x0.png")
        for raw, expected in (
            ("/staticfiles/img/noavatar_64.jpg", "/staticfiles/img/noavatar_64.jpg"),
            ("/media/otherdata/banner.png", "/media/otherdata/banner.png"),
            (f"https://other.example.test/{PNG_PATH}", f"https://other.example.test/{PNG_PATH}"),
            ("icons/test.png", "//spire.example.test/icons/test.png"),
            ("cdn/icon.png", "//spire.example.test/cdn/icon.png"),
            (f"//spire.example.test/public/00/cd/{HASH_PNG}.png", f"//spire.example.test/public/00/cd/{HASH_PNG}.png"),
            ('//spire.example.test/file" onerror="alert(1)', '//spire.example.test/file" onerror="alert(1)'),
        ):
            self.assertEqual(spire_thumb_url(raw, "icon"), expected)

    def test_geo_spire_override(self):
        req = RequestFactory().get("/", HTTP_HOST="ru.lunastore.test")
        req.geo_domains = {"SPIRE_URL": "https://ru-spire.example.test"}
        set_current_request(req)
        expected = f"//ru-spire.example.test/img/{HASH_PNG}@96x0.png"
        self.assertEqual(spire_thumb_url(f"//ru-spire.example.test/{PNG_PATH}", "icon"), expected)
        self.assertEqual(spire_thumb_url(PNG_PATH, "icon"), expected)

    def test_unknown_preset_raises(self):
        with self.assertRaises(ValueError):
            spire_thumb_url(PNG_PATH, "does_not_exist")


@override_settings(LUNASPIRE_URL="//spire.example.test", MEILISEARCH_ENABLED=False, RATELIMIT_BACKEND="memory")
class SpireThumbnailIntegrationTests(TestCase):
    def setUp(self):
        super().setUp()
        set_current_request(None)
        self.addCleanup(set_current_request, None)

    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("thumbuser", "thumbuser@example.test", "password123", avatar_path=PNG_PATH)
        cls.invited = make_user("thumbinvited", "thumbinvited@example.test", "password123", avatar_path=JPG_PATH, invited_by=cls.user)
        platform = make_platform("winxp-thumb", "Windows XP")
        cls.app = make_app(
            cls.user, "Thumb App", "Description", platforms=(platform,),
            requirements="XP", slogan="Slogan", icon_path=PNG_PATH, screenshots=[PNG_PATH],
        )
        cls.theme = CustomTheme.objects.create(
            slug="thumb-theme", name="Thumb Theme", scope=CustomTheme.SCOPE_GLOBAL,
            is_active=True, preview_image_path=THEME_PATH, raw_css="body { color: #000; }",
        )

    def test_app_profile_and_settings_pages_render_thumbnails(self):
        resp = self.client.get(reverse("app"), {"id": self.app.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_PNG}@128x0.png"')
        self.assertContains(resp, f'href="//spire.example.test/{PNG_PATH}"')
        self.assertContains(resp, f'src="//spire.example.test/img/{HASH_PNG}@240x0.jpg"')

        prof = self.client.get(reverse("profile"), {"id": self.user.pk})
        self.assertEqual(prof.status_code, 200)
        self.assertContains(prof, f'src="//spire.example.test/img/{HASH_PNG}@128x0.png"')
        self.assertContains(prof, f'src="//spire.example.test/img/{HASH_PNG}@96x0.png"')
        self.assertContains(prof, f'src="//spire.example.test/img/{HASH_JPG}@96x0.jpg"')

        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("settings_ui")), f'src="//spire.example.test/img/{HASH_THEME}@360x0.jpg"')

    def test_search_suggest_web_rewrites_but_service_keeps_original(self):
        original_app_url = f"//spire.example.test/{PNG_PATH}"
        original_user_url = f"//spire.example.test/{JPG_PATH}"
        payload = {
            "apps": [{"id": self.app.pk, "title": "Thumb App", "icon_url": original_app_url, "url": f"/app.php?id={self.app.pk}"}],
            "users": [{"id": self.invited.pk, "username": "thumbinvited", "avatar_url": original_user_url, "url": f"/profile.php?id={self.invited.pk}"}],
        }
        with mock.patch.object(SearchService, "suggest", return_value=payload):
            data = self.client.get(reverse("search"), {"mode": "suggest", "q": "thumb", "type": "all"}).json()
        self.assertEqual(data["apps"][0]["icon_url"], f"//spire.example.test/img/{HASH_PNG}@64x0.png")
        self.assertEqual(data["users"][0]["avatar_url"], f"//spire.example.test/img/{HASH_JPG}@64x0.jpg")
        self.assertEqual(SearchService.suggest("Thumb App", limit=4, search_type="apps")["apps"][0]["icon_url"], original_app_url)

    def test_admin_helpers_render_thumbnails_and_full_links(self):
        app_stub = SimpleNamespace(
            icon_path=PNG_PATH, icon_url=f"//spire.example.test/{PNG_PATH}",
            screenshots=[PNG_PATH], screenshot_urls=[f"//spire.example.test/{PNG_PATH}"],
        )
        cases = (
            (ApplicationAdmin.display_screenshots, app_stub, PNG_PATH, f"{HASH_PNG}@240x0.jpg"),
            (AppCreateRequestsAdmin.icon_preview, app_stub, PNG_PATH, f"{HASH_PNG}@96x0.png"),
            (AppEditRequestsAdmin.display_screenshots, app_stub, PNG_PATH, f"{HASH_PNG}@240x0.jpg"),
            (AppEditRequestsAdmin.icon_preview, app_stub, PNG_PATH, f"{HASH_PNG}@96x0.png"),
            (CustomThemeAdmin.preview_display, self.theme, THEME_PATH, f"{HASH_THEME}@360x0.jpg"),
        )
        for helper, obj, full_path, thumb in cases:
            with self.subTest(helper=helper.__qualname__):
                html = helper(None, obj)
                self.assertIn(f'href="//spire.example.test/{full_path}"', html)
                self.assertIn(f'src="//spire.example.test/img/{thumb}"', html)


class RuntimeMemoryConfigTests(SimpleTestCase):
    def test_init_sentry_disabled_skips_import(self):
        from lunastore import sentry as sentry_mod

        with override_settings(SENTRY_ENABLED=False, SENTRY_DSN=""), mock.patch.object(
            sentry_mod, "_initialized", False
        ):
            self.assertFalse(sentry_mod.preload_sentry())
            self.assertFalse(sentry_mod.init_sentry())

    def test_gunicorn_config_hooks_run_safely(self):
        import gc
        import importlib.util
        import os
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "gunicorn_conf", Path(__file__).resolve().parents[2] / "gunicorn.conf.py"
        )
        conf = importlib.util.module_from_spec(spec)
        with mock.patch.dict(os.environ, {}, clear=False):
            spec.loader.exec_module(conf)
            self.addCleanup(gc.unfreeze)
            self.assertTrue(conf.preload_app)
            self.assertEqual(conf.worker_class, "gthread")
            self.assertGreaterEqual(conf.threads, 1)
            self.assertGreater(conf.max_requests, 0)
            conf.when_ready(None)
            with mock.patch("lunastore.sentry.init_sentry") as mock_sentry, mock.patch(
                "django.db.connections.close_all"
            ) as mock_db_close, mock.patch("django.core.cache.caches.close_all") as mock_cache_close:
                conf.post_fork(None, None)
            mock_db_close.assert_called_once()
            mock_cache_close.assert_called_once()
            mock_sentry.assert_called_once()


class BannerCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_random_banner_caches_and_invalidates_on_save_delete(self):
        from apps.core.context_processors import ACTIVE_BANNERS_CACHE_KEY, random_banner
        from apps.core.models import Banner

        banner = Banner.objects.create(title="Promo", image="otherdata/promo.png", url="https://example.test", is_active=True)
        with self.assertNumQueries(1):
            first = random_banner(None)["sidebar_banner"]
        self.assertEqual(first.pk, banner.pk)
        with self.assertNumQueries(0):
            second = random_banner(None)["sidebar_banner"]
        self.assertEqual(second.pk, banner.pk)

        banner.is_active = False
        banner.save()
        self.assertIsNone(cache.get(ACTIVE_BANNERS_CACHE_KEY))
        self.assertIsNone(random_banner(None)["sidebar_banner"])

        banner.is_active = True
        banner.save()
        self.assertIsNotNone(random_banner(None)["sidebar_banner"])
        banner.delete()
        self.assertIsNone(cache.get(ACTIVE_BANNERS_CACHE_KEY))
        self.assertIsNone(random_banner(None)["sidebar_banner"])
