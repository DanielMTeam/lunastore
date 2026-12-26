"""Consolidated ClickHouse analytics unit, buffering, flushing, config, and security tests."""
from __future__ import annotations

import concurrent.futures
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from io import StringIO
from typing import Iterator
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from django.core.management import call_command
from django.http import HttpRequest
from django.test import SimpleTestCase, override_settings

from apps.analytics.buffer import (
    clear_buffer,
    clear_memory_buffers,
    get_all_buffer_lengths,
    get_buffer_length,
    pop_buffer_batch,
    push_event_to_buffer,
    set_memory_fallback,
)
from apps.analytics.client import NullAnalyticsClient, get_analytics_client, reset_analytics_client
from apps.analytics.config import (
    DEFAULT_BUFFER_MAX_SIZE,
    DEFAULT_CIRCUIT_BREAKER_TIMEOUT,
    DEFAULT_FLUSH_BATCH_SIZE,
    DEFAULT_FLUSH_INTERVAL,
    DEFAULT_FLUSH_THRESHOLD,
    get_buffer_max_size,
    get_circuit_breaker_timeout,
    get_flush_batch_size,
    get_flush_interval,
    get_flush_threshold,
)
from apps.analytics.extractors import extract_request_meta
from apps.analytics.flusher import (
    _format_batch_rows,
    flush_all_analytics_buffers,
    flush_table_buffer,
    is_circuit_open,
    record_circuit_failure,
    record_circuit_success,
)
from apps.analytics.models import (
    AppAnalyticsSummary,
    AppEvent,
    AppEventType,
    BaseAnalyticsEvent,
    CollectionEvent,
    CollectionEventType,
    TimeseriesPoint,
)
from apps.analytics.reporting import report_analytics_error
from apps.analytics.services import (
    get_app_analytics,
    get_app_of_the_day_id,
    get_collection_analytics,
    get_popular_apps,
    get_popular_collections,
    get_similar_app_ids,
    is_enabled,
    ping,
    track_app_collection_add,
    track_app_collection_remove,
    track_app_download,
    track_app_event,
    track_app_like,
    track_app_rate,
    track_app_view,
    track_collection_favorite,
    track_collection_item_change,
    track_collection_view,
)
from apps.analytics.tasks import flush_analytics_task
from tests.helpers import mock_constance_config


@contextmanager
def _quiet_analytics_logs() -> Iterator[None]:
    with (
        patch("apps.analytics.client.logger.exception"),
        patch("apps.analytics.reporting.logger.error"),
        patch("apps.analytics.reporting.logger.warning"),
        patch("apps.analytics.services.logger.error"),
        patch("apps.analytics.tasks.logger.error"),
    ):
        yield


class AnalyticsModelsTests(SimpleTestCase):
    def test_events_serialization_and_clickhouse_rows(self) -> None:
        now = datetime(2026, 8, 15, 12, 0, 0, tzinfo=timezone.utc)
        base = BaseAnalyticsEvent(
            event_time=now, user_id=1, ip="127.0.0.1", country="US", os_name="Windows XP", browser="IE 6.0", meta={"key": "val"},
        )
        self.assertEqual((base.to_dict()["user_id"], base.to_dict()["country"], base.to_dict()["event_time"]), (1, "US", now.isoformat()))
        self.assertEqual(base.meta_json(), '{"key": "val"}')

        app_row = AppEvent(
            event_time=now, event_type=AppEventType.DOWNLOAD, app_id=42, distribution_id=101, category_id=5,
            user_id=7, ip="192.168.1.5", country="RU", os_name="Windows 2000", os_version="5.0",
            browser="RetroIE 6", referer="https://example.com", session_id="sess_123", meta={"source": "direct"},
        ).to_clickhouse_row()
        self.assertEqual(app_row, [
            now, "download", 42, 101, 5, 7, "192.168.1.5", "RU",
            "Windows 2000", "5.0", "RetroIE 6", "https://example.com", "sess_123", '{"source": "direct"}',
        ])

        col_row = CollectionEvent(
            event_time=now, event_type=CollectionEventType.FAVORITE, collection_id=88, owner_id=10, user_id=15,
            app_id=None, is_system=True, is_public=False, ip="10.0.0.1", country="BY", os_name="Linux", browser="Firefox 52",
        ).to_clickhouse_row()
        self.assertEqual(len(col_row), len(CollectionEvent.COLUMN_NAMES))
        self.assertEqual(col_row[:10], [now, "favorite", 88, 10, 15, None, 1, 0, "10.0.0.1", "BY"])


class RequestMetadataExtractorTests(SimpleTestCase):
    @override_settings(TRUSTED_PROXIES=["192.168.1.100/32"])
    def test_extract_with_request(self) -> None:
        request = HttpRequest()
        request.META.update({
            "REMOTE_ADDR": "192.168.1.100",
            "HTTP_USER_AGENT": "Mozilla/4.0 (compatible; MSIE 6.0; Windows NT 5.1)",
            "HTTP_CF_IPCOUNTRY": "KZ",
            "HTTP_REFERER": "http://lunastore.app/catalog",
        })
        meta = extract_request_meta(request)
        self.assertEqual((meta.ip, meta.country, meta.referer), ("192.168.1.100", "KZ", "http://lunastore.app/catalog"))
        self.assertTrue(meta.os_name)

    @override_settings(TRUSTED_PROXIES=[])
    @patch("apps.core.utils.get_country_code", return_value="Unknown")
    def test_extract_ignores_country_headers_without_trusted_proxy(self, mock_lookup) -> None:
        request = HttpRequest()
        request.META.update({"REMOTE_ADDR": "192.168.1.101", "HTTP_CF_IPCOUNTRY": "KZ", "HTTP_X_COUNTRY_CODE": "RU"})
        meta = extract_request_meta(request)
        self.assertEqual(meta.country, "")
        mock_lookup.assert_called_once_with("192.168.1.101")

    def test_extract_authenticated_user(self) -> None:
        request = HttpRequest()
        request.META["REMOTE_ADDR"] = "127.0.0.1"
        request.user = MagicMock(is_authenticated=True, pk=999)
        self.assertEqual(extract_request_meta(request).user_id, 999)


class AnalyticsTrackingTests(SimpleTestCase):
    def setUp(self) -> None:
        cache.clear()
        set_memory_fallback(True)
        clear_memory_buffers()
        record_circuit_success()

    def tearDown(self) -> None:
        cache.clear()
        reset_analytics_client()
        clear_memory_buffers()

    @override_settings(ANALYTICS_ENABLED=False)
    def test_disabled_skips_tracking_and_returns_null_client(self) -> None:
        with mock_constance_config(ANALYTICS_ENABLED=False):
            self.assertFalse(is_enabled())
            self.assertFalse(ping())
            track_app_view(None, 42)
            track_collection_view(None, 99)
            self.assertEqual(get_buffer_length(AppEvent.TABLE_NAME), 0)
            self.assertEqual(get_buffer_length(CollectionEvent.TABLE_NAME), 0)
            client = get_analytics_client()
            self.assertIsInstance(client, NullAnalyticsClient)
            self.assertFalse(client.ping())
            self.assertEqual(client.query_rows("SELECT 1"), [])

    def test_enabled_tracking_buffers_app_and_collection_events(self) -> None:
        with mock_constance_config(ANALYTICS_ENABLED=True):
            track_app_view(None, 42, category_id=3)
            track_app_download(None, 10, distribution_id=55)
            track_app_like(None, 12, is_like=True)
            track_app_rate(None, 12, rating=5)
            track_app_collection_add(None, 12, collection_id=77)
            track_app_collection_remove(None, 12, collection_id=77)
            track_collection_view(None, 7, owner_id=2)
            track_collection_favorite(None, 7, is_favorite=True)
            track_collection_item_change(None, 7, app_id=10, is_added=True)

        app_rows = pop_buffer_batch(AppEvent.TABLE_NAME)
        self.assertEqual(len(app_rows), 6)
        self.assertEqual((app_rows[0][1], app_rows[0][2], app_rows[0][4]), ("view", 42, 3))
        self.assertEqual((app_rows[1][1], app_rows[1][2], app_rows[1][3]), ("download", 10, 55))
        self.assertEqual(get_buffer_length(CollectionEvent.TABLE_NAME), 3)

    def test_deduplication_uses_real_cache_and_isolates_targets(self) -> None:
        req = HttpRequest()
        req.META["REMOTE_ADDR"] = "192.0.2.100"
        with mock_constance_config(ANALYTICS_ENABLED=True):
            track_app_download(req, 100, distribution_id=1, deduplicate=True)
            track_app_download(req, 100, distribution_id=1, deduplicate=True)
            track_app_download(req, 100, distribution_id=2, deduplicate=True)
            track_app_view(req, 200, deduplicate=True)
            track_app_view(req, 200, deduplicate=True)
            track_app_view(req, 201, deduplicate=True)
        # 2 distinct downloads + 2 distinct views = 4 buffered rows (2 duplicates suppressed)
        self.assertEqual(get_buffer_length(AppEvent.TABLE_NAME), 4)


class AnalyticsReportingTests(SimpleTestCase):
    def setUp(self) -> None:
        cache.clear()

    def tearDown(self) -> None:
        cache.clear()
        reset_analytics_client()

    def test_reporting_parsers(self) -> None:
        mock_client = MagicMock()
        mock_client.query_rows.side_effect = [
            [(150, 45, 12, 8, 110, 40)],
            [("2026-08-01", 10, 3), ("2026-08-02", 20, 5)],
            [("RU", 80), ("US", 30)],
            [("Windows XP", 70), ("Windows 7", 40)],
            [(101, 35), (102, 10)],
            [(60, 15, 5, 45)],
            [("2026-08-01", 5, 2)],
            [("KZ", 30), ("RU", 15)],
        ]
        with mock_constance_config(ANALYTICS_ENABLED=True), patch("apps.analytics.client.get_analytics_client", return_value=mock_client):
            app_summary = get_app_analytics(42)
            col_summary = get_collection_analytics(88)
        self.assertEqual((app_summary.app_id, app_summary.total_views, app_summary.total_downloads, app_summary.distributions_breakdown[0].name), (42, 150, 45, "101"))
        self.assertEqual((col_summary.collection_id, col_summary.total_views, col_summary.total_favorites, len(col_summary.countries_breakdown)), (88, 60, 15, 2))

    def test_popular_and_recommendations_caching_and_error_handling(self) -> None:
        mock_client = MagicMock()
        mock_client.query_rows.return_value = [(101, 500), (102, 350)]
        with mock_constance_config(ANALYTICS_ENABLED=True), patch("apps.analytics.client.get_analytics_client", return_value=mock_client):
            first = get_popular_apps(days=30, limit=10, event_type="download")
            second = get_popular_apps(days=30, limit=10, event_type="download")
            self.assertEqual(first, second)
            self.assertEqual(mock_client.query_rows.call_count, 1)

            get_popular_apps(days=30, limit=10, event_type="download", cache_ttl=0)
            get_popular_apps(days=30, limit=10, event_type="download", cache_ttl=0)
            self.assertEqual(mock_client.query_rows.call_count, 3)

            self.assertEqual(get_popular_apps(days=7, limit=5, category_id=3)[0]["app_id"], 101)
            self.assertEqual(mock_client.query_rows.call_args[0][1]["category_id"], 3)

            mock_client.query_rows.return_value = [(5, 120)]
            self.assertEqual(get_popular_collections(days=7, limit=1), [{"collection_id": 5, "count": 120}])

            mock_client.query_rows.return_value = [(42, 99)]
            self.assertEqual(get_app_of_the_day_id(), 42)
            self.assertEqual(get_app_of_the_day_id(), 42)

            mock_client.query_rows.side_effect = [[(1,), (2,)], [(10, 5), (11, 3)]]
            self.assertEqual(get_similar_app_ids(7, limit=6), [10, 11])
            cache.clear()
            mock_client.query_rows.side_effect = None
            mock_client.query_rows.return_value = [(1,)]
            self.assertEqual(get_similar_app_ids(7, min_history=2), [])

    def test_get_popular_apps_does_not_cache_on_error(self) -> None:
        mock_client = MagicMock()
        mock_client.query_rows.side_effect = [RuntimeError("ClickHouse timeout"), [(201, 42)]]
        with _quiet_analytics_logs(), mock_constance_config(ANALYTICS_ENABLED=True), patch("apps.analytics.client.get_analytics_client", return_value=mock_client):
            self.assertEqual(get_popular_apps(days=30, limit=10, event_type="download"), [])
            record_circuit_success()
            self.assertEqual(get_popular_apps(days=30, limit=10, event_type="download"), [{"app_id": 201, "count": 42}])
        self.assertEqual(mock_client.query_rows.call_count, 2)

    @override_settings(SENTRY_ENABLED=True, SENTRY_DSN="http://dsn/1")
    def test_report_analytics_error_sentry_toggle(self) -> None:
        scope = MagicMock()
        cm = MagicMock()
        cm.__enter__.return_value = scope
        cm.__exit__.return_value = False
        with _quiet_analytics_logs(), patch("sentry_sdk.push_scope", return_value=cm), patch("sentry_sdk.capture_exception") as mock_capture:
            report_analytics_error(RuntimeError("x"), "hello")
        mock_capture.assert_called_once()
        scope.set_tag.assert_called_once_with("module", "analytics")

        with override_settings(SENTRY_ENABLED=False, SENTRY_DSN=""), _quiet_analytics_logs(), patch("sentry_sdk.capture_exception") as mock_capture:
            report_analytics_error(RuntimeError("x"), "hello")
        mock_capture.assert_not_called()

    def test_summary_chart_bars_calculation(self) -> None:
        today = datetime.now(timezone.utc).date()
        d1, d2 = (today - timedelta(days=1)).isoformat(), today.isoformat()
        summary = AppAnalyticsSummary(
            app_id=1, days=2,
            views_history=[TimeseriesPoint(date=d1, count=100), TimeseriesPoint(date=d2, count=50)],
            downloads_history=[TimeseriesPoint(date=d1, count=20), TimeseriesPoint(date=d2, count=10)],
        )
        self.assertTrue(summary.has_chart_data)
        self.assertEqual([(b.date, b.height1, b.height2) for b in summary.chart_bars], [(d1, 85, 17), (d2, 42, 8)])
        self.assertFalse(AppAnalyticsSummary(app_id=1).has_chart_data)
        self.assertEqual(AppAnalyticsSummary(app_id=1).chart_bars, [])


class AnalyticsBufferAndFlusherTests(SimpleTestCase):
    def setUp(self) -> None:
        set_memory_fallback(True)
        clear_memory_buffers()
        record_circuit_success()

    def tearDown(self) -> None:
        clear_memory_buffers()
        record_circuit_success()

    def test_buffer_push_pop_lengths_and_clear(self) -> None:
        r1 = ["2026-09-25T12:00:00+00:00", "view", 1, None, None, None, "", "", "", "", "", "", "", "{}"]
        r2 = ["2026-09-25T12:01:00+00:00", "download", 2, None, None, None, "", "", "", "", "", "", "", "{}"]
        self.assertTrue(push_event_to_buffer("test_table", r1))
        self.assertTrue(push_event_to_buffer("test_table", r2))
        self.assertEqual(pop_buffer_batch("test_table", batch_size=1)[0][1], "view")
        self.assertEqual(pop_buffer_batch("test_table", batch_size=10)[0][1], "download")
        self.assertEqual(pop_buffer_batch("empty_table"), [])

        push_event_to_buffer(AppEvent.TABLE_NAME, ["dummy"])
        push_event_to_buffer(CollectionEvent.TABLE_NAME, ["dummy"])
        lengths = get_all_buffer_lengths()
        self.assertEqual((lengths[AppEvent.TABLE_NAME], lengths[CollectionEvent.TABLE_NAME], lengths["analytics_events"]), (1, 1, 0))
        clear_buffer(AppEvent.TABLE_NAME)
        self.assertEqual(get_buffer_length(AppEvent.TABLE_NAME), 0)

    def test_flush_table_buffer_success_and_all(self) -> None:
        mock_client = MagicMock()
        push_event_to_buffer(AppEvent.TABLE_NAME, ["2026-09-25T12:00:00+00:00", "view", 10, None, None, None, "", "", "", "", "", "", "", "{}"])
        push_event_to_buffer(CollectionEvent.TABLE_NAME, ["2026-09-25T12:00:00+00:00", "view", 2, None, None, None, 0, 1, "", "", "", "", "", "", "{}"])
        with mock_constance_config(ANALYTICS_ENABLED=True):
            stats = flush_all_analytics_buffers(client=mock_client)
        self.assertEqual((stats[AppEvent.TABLE_NAME], stats[CollectionEvent.TABLE_NAME], stats["analytics_events"]), (1, 1, 0))
        self.assertEqual(get_buffer_length(AppEvent.TABLE_NAME), 0)

        push_event_to_buffer(AppEvent.TABLE_NAME, ["2026-09-25T12:00:00+00:00", "view", 10, None, None, None, "", "", "", "", "", "", "", "{}"])
        mock_client.reset_mock()
        with mock_constance_config(ANALYTICS_ENABLED=True):
            self.assertEqual(flush_table_buffer(AppEvent.TABLE_NAME, batch_size=1000, client=mock_client), 1)
        args, kwargs = mock_client.insert_rows.call_args
        self.assertEqual((args[0], args[2], kwargs.get("wait_for_async_insert")), (AppEvent.TABLE_NAME, AppEvent.COLUMN_NAMES, 1))

    def test_flush_requeues_on_transient_errors_and_respects_circuit_breaker(self) -> None:
        mock_client = MagicMock()
        mock_client.insert_rows.side_effect = RuntimeError("ClickHouse connection refused")
        push_event_to_buffer(AppEvent.TABLE_NAME, ["2026-09-25T12:00:00+00:00", "view", 99, None, None, None, "", "", "", "", "", "", "", "{}"])
        with _quiet_analytics_logs(), mock_constance_config(ANALYTICS_ENABLED=True):
            self.assertEqual(flush_table_buffer(AppEvent.TABLE_NAME, batch_size=1000, client=mock_client), 0)
            self.assertTrue(is_circuit_open())
            mock_client.reset_mock()
            self.assertEqual(flush_table_buffer(AppEvent.TABLE_NAME, client=mock_client), 0)
            mock_client.insert_rows.assert_not_called()
            for _ in range(3):
                record_circuit_success()
                self.assertEqual(flush_table_buffer(AppEvent.TABLE_NAME, client=mock_client), 0)
        self.assertEqual(get_buffer_length(AppEvent.TABLE_NAME), 1)

    def test_format_batch_rows_dynamic_columns(self) -> None:
        formatted = _format_batch_rows([["app_installed", 123, "2026-10-02T15:30:00+00:00", '{"src": "test"}']], ["event_name", "user_id", "event_time", "properties"])
        self.assertEqual((formatted[0][0], formatted[0][1], formatted[0][3]), ("app_installed", 123, '{"src": "test"}'))
        self.assertIsInstance(formatted[0][2], datetime)

    def test_flush_task_and_management_command(self) -> None:
        mock_client = MagicMock()
        row = ["2026-09-25T12:00:00+00:00", "view", 5, None, None, None, "", "", "", "", "", "", "", "{}"]
        push_event_to_buffer(AppEvent.TABLE_NAME, row)
        with mock_constance_config(ANALYTICS_ENABLED=True), patch("apps.analytics.client.get_analytics_client", return_value=mock_client):
            self.assertEqual(flush_analytics_task.call().get(AppEvent.TABLE_NAME), 1)

        push_event_to_buffer(AppEvent.TABLE_NAME, row)
        out = StringIO()
        with mock_constance_config(ANALYTICS_ENABLED=True), patch("apps.analytics.client.get_analytics_client", return_value=mock_client):
            call_command("analytics_flush", stdout=out)
        self.assertIn("1", out.getvalue())
        self.assertEqual(get_buffer_length(AppEvent.TABLE_NAME), 0)


class AnalyticsConfigTests(SimpleTestCase):
    def _read_all(self):
        return (
            get_circuit_breaker_timeout(), get_flush_threshold(), get_buffer_max_size(),
            get_flush_batch_size(), get_flush_interval(),
        )

    def test_config_precedence_and_bounds(self) -> None:
        null_constance = {
            "ANALYTICS_CIRCUIT_BREAKER_TIMEOUT": None, "ANALYTICS_FLUSH_THRESHOLD": None,
            "ANALYTICS_BUFFER_MAX_SIZE": None, "ANALYTICS_FLUSH_BATCH_SIZE": None, "ANALYTICS_FLUSH_INTERVAL": None,
        }
        cases = (
            ("defaults", null_constance, null_constance, (
                DEFAULT_CIRCUIT_BREAKER_TIMEOUT, DEFAULT_FLUSH_THRESHOLD, DEFAULT_BUFFER_MAX_SIZE,
                DEFAULT_FLUSH_BATCH_SIZE, DEFAULT_FLUSH_INTERVAL,
            )),
            ("settings", null_constance, {
                "ANALYTICS_CIRCUIT_BREAKER_TIMEOUT": 45, "ANALYTICS_FLUSH_THRESHOLD": 300,
                "ANALYTICS_BUFFER_MAX_SIZE": 50000, "ANALYTICS_FLUSH_BATCH_SIZE": 250, "ANALYTICS_FLUSH_INTERVAL": 2.5,
            }, (45, 300, 50000, 250, 2.5)),
            ("constance_priority", {
                "ANALYTICS_CIRCUIT_BREAKER_TIMEOUT": 90, "ANALYTICS_FLUSH_THRESHOLD": 700,
                "ANALYTICS_BUFFER_MAX_SIZE": 200000, "ANALYTICS_FLUSH_BATCH_SIZE": 500, "ANALYTICS_FLUSH_INTERVAL": 10.0,
            }, {"ANALYTICS_CIRCUIT_BREAKER_TIMEOUT": 15, "ANALYTICS_FLUSH_THRESHOLD": 100}, (90, 700, 200000, 500, 10.0)),
            ("clamped_bounds", {
                "ANALYTICS_CIRCUIT_BREAKER_TIMEOUT": -10, "ANALYTICS_FLUSH_THRESHOLD": 0,
                "ANALYTICS_BUFFER_MAX_SIZE": 10, "ANALYTICS_FLUSH_BATCH_SIZE": 999_999, "ANALYTICS_FLUSH_INTERVAL": 0.001,
            }, {}, (1, 1, 100, 50_000, 0.1)),
        )
        for name, constance_vals, setting_vals, expected in cases:
            with self.subTest(case=name), mock_constance_config(**constance_vals), override_settings(**setting_vals):
                self.assertEqual(self._read_all(), expected)

    def test_record_circuit_failure_respects_timeout(self) -> None:
        with mock_constance_config(ANALYTICS_CIRCUIT_BREAKER_TIMEOUT=120), patch.object(cache, "set") as mock_set:
            record_circuit_failure()
            mock_set.assert_called_with("analytics:circuit_open", 1, timeout=120)
            record_circuit_failure(timeout=15)
            mock_set.assert_called_with("analytics:circuit_open", 1, timeout=15)


class AnalyticsSecurityTests(SimpleTestCase):
    def setUp(self) -> None:
        set_memory_fallback(True)
        clear_memory_buffers()

    def tearDown(self) -> None:
        clear_memory_buffers()

    def test_invalid_table_name_rejected(self) -> None:
        for tbl in ("analytics_app_events; FLUSHALL", "../../etc/passwd", "analytics:buffer:hack", "table with spaces", "table\nnewline", "a" * 100):
            self.assertFalse(push_event_to_buffer(tbl, ["test"]))
            self.assertEqual(get_buffer_length(tbl), 0)
            self.assertEqual(pop_buffer_batch(tbl), [])

    def test_oversized_payload_rejected(self) -> None:
        self.assertFalse(push_event_to_buffer(AppEvent.TABLE_NAME, ["A" * 70_000]))
        self.assertEqual(get_buffer_length(AppEvent.TABLE_NAME), 0)

    def test_non_retryable_error_does_not_poison_queue(self) -> None:
        class DataError(Exception):
            pass

        mock_client = MagicMock()
        mock_client.insert_rows.side_effect = DataError("Type mismatch")
        push_event_to_buffer(AppEvent.TABLE_NAME, ["2026-09-25T12:00:00+00:00", "view", 1, None, None, None, "", "", "", "", "", "", "", "{}"])
        with mock_constance_config(ANALYTICS_ENABLED=True), _quiet_analytics_logs():
            flushed = flush_table_buffer(AppEvent.TABLE_NAME, client=mock_client)
        self.assertEqual((flushed, get_buffer_length(AppEvent.TABLE_NAME)), (0, 0))

    def test_threshold_flush_task_enqueue_throttled(self) -> None:
        with mock_constance_config(ANALYTICS_ENABLED=True, ANALYTICS_FLUSH_THRESHOLD=1), patch("apps.analytics.tasks.flush_analytics_task") as mock_task:
            for i in range(5):
                track_app_event(AppEvent(app_id=100 + i))
            self.assertEqual(mock_task.enqueue.call_count, 1)

    def test_memory_buffers_thread_safety(self) -> None:
        row = ["2026-10-02T12:00:00+00:00", "view", 1]
        with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
            for f in [executor.submit(lambda: [push_event_to_buffer("thread_test_table", row) for _ in range(50)]) for _ in range(5)]:
                f.result()
        self.assertEqual(get_buffer_length("thread_test_table"), 250)
        clear_buffer("thread_test_table")
