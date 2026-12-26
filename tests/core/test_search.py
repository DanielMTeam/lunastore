"""Consolidated Meilisearch indexing, resilience, fallback, swap, and concurrency tests."""
from io import StringIO
from queue import Queue
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from safedelete.config import HARD_DELETE

from apps.core.search.client import SearchUnavailableError
from apps.core.search.documents import application_is_indexable, application_to_document, user_to_document
from apps.core.search.indexes import APPLICATIONS_INDEX, USERS_INDEX
from apps.core.search.locks import index_write_lock
from apps.core.search.pagination import MeilisearchPaginator
from apps.core.search.service import (
    SearchService,
    _build_app_filters,
    _ensure_index,
    _join_filters,
    _wait_for_task,
    is_query_too_short,
    normalize_query,
    parse_is_free,
    parse_optional_int,
)
from apps.core.search.tasks import sync_application_task, sync_user_task
from apps.marketplace.models import Application
from apps.user.models import User
from tests.helpers import make_app, make_category, make_platform, make_user


def _mock_meili_index_client(return_value):
    mock_index = MagicMock()
    mock_index.search.return_value = return_value
    mock_client = MagicMock()
    mock_client.index.return_value = mock_index
    return mock_client, mock_index


@override_settings(MEILISEARCH_ENABLED=False, RATELIMIT_BACKEND="memory")
class DatabaseFallbackTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("FallbackDeveloper", "fallback@example.com", description="Retro engineer", is_active=True)
        cls.category = make_category("Tools")
        cls.xp = make_platform("windows_xp", "Windows XP")
        cls.win7 = make_platform("windows_7", "Windows 7")
        cls.apps = [make_app(cls.user, title, "", price=0) for title in ("Fallback Browser", "Fallback Editor", "Fallback Player")]
        cls.apps[0].categories.add(cls.category)
        cls.apps[0].platforms.add(cls.xp)
        for flags in ({"is_private": True}, {"is_under_dmca": True}, {}):
            app = make_app(cls.user, "Fallback Hidden", "", **flags)
            if not flags:
                app.delete()
        make_user("FallbackInactive", "inactive@example.com", is_active=False)
        make_user("FallbackDeleted", "deleted@example.com", is_active=True).delete()

    def test_application_ids_count_and_slice_are_bounded(self):
        with self.assertNumQueries(2):
            ids, total = SearchService.search_application_ids("fallback", limit=1, offset=1)
        self.assertEqual((ids, total), ([self.apps[1].pk], 3))

    def test_out_of_range_offset_returns_count_without_sql_slice(self):
        for offset in (3, 9223372036854775808, 10 ** 100):
            with self.subTest(offset=offset), self.assertNumQueries(1):
                self.assertEqual(SearchService.search_application_ids("fallback", offset=offset), ([], 3))
            with self.subTest(user_offset=offset), self.assertNumQueries(1):
                self.assertEqual(SearchService.search_user_ids("Fallback", offset=offset), ([], 1))

    def test_empty_results_skip_sql_slice_and_huge_page_safe(self):
        with self.assertNumQueries(1):
            self.assertEqual(SearchService.search_application_ids("absent", offset=10 ** 100), ([], 0))
        self.assertEqual(self.client.get("/search.php", {"q": "Fallback", "page": str(10 ** 100)}).status_code, 200)

    def test_filters_platforms_and_visibility(self):
        self.assertEqual(
            SearchService.search_application_ids("fallback", category_id=str(self.category.pk), author_id=str(self.user.pk), is_free=True),
            ([self.apps[0].pk], 1),
        )
        self.assertEqual(SearchService.search_application_ids("fallback", platform_id=self.xp.pk), ([self.apps[0].pk], 1))
        self.assertEqual(SearchService.search_application_ids("fallback", platform_id=self.win7.pk), ([], 0))
        self.assertIn(self.xp.pk, application_to_document(self.apps[0])["platform_ids"])

        Application.objects.filter(pk=self.apps[0].pk).update(price=10)
        self.assertEqual(SearchService.search_application_ids("fallback", is_free=True)[1], 2)
        self.assertEqual(SearchService.search_application_ids("fallback", author_id=-1), ([], 0))

    def test_translations_slogan_and_original_author(self):
        for field in ("title_ru", "description_en", "slogan_uk", "title_be", "description_kk", "original_author"):
            with self.subTest(field=field):
                Application.objects.filter(pk=self.apps[0].pk).update(**{field: "UniqueNeedle"})
                self.assertEqual(SearchService.search_application_ids("uniqueneedle")[0], [self.apps[0].pk])
                Application.objects.filter(pk=self.apps[0].pk).update(**{field: ""})

    def test_users_search_public_fields_only(self):
        self.assertEqual(SearchService.search_user_ids("Fallback"), ([self.user.pk], 1))
        self.assertEqual(SearchService.search_user_ids("engineer"), ([self.user.pk], 1))

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.service.get_meili_client")
    def test_connection_error_falls_back(self, get_client):
        get_client.return_value.index.return_value.search.side_effect = SearchUnavailableError("down")
        self.assertEqual(SearchService.search_application_ids("fallback")[1], 3)
        self.assertEqual(SearchService.search_user_ids("Fallback")[1], 1)
        get_client.return_value.multi_search.side_effect = TimeoutError("down")
        data = SearchService.suggest("Fallback", limit=4)
        self.assertEqual((len(data["apps"]), len(data["users"])), (2, 1))

    def test_short_empty_queries_and_web_suggest_fallback(self):
        self.assertEqual(SearchService.search_application_ids(" "), ([], 0))
        self.assertEqual(SearchService.search_user_ids(None), ([], 0))
        self.assertEqual(SearchService.search_application_ids("F")[1], 3)
        self.assertEqual(SearchService.suggest("F"), {"apps": [], "users": []})
        data = SearchService.suggest("Fallback", limit=2, search_type="apps")
        self.assertEqual((len(data["apps"]), data["users"]), (2, []))
        self.assertEqual(data["apps"][0]["url"], f"/app.php?id={self.apps[0].pk}")

        page = self.client.get("/search.php", {"q": "Fallback"})
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context["results"].paginator.count, 3)
        suggest = self.client.get("/search.php", {"q": "Fallback", "mode": "suggest"})
        self.assertEqual((suggest.status_code, len(suggest.json()["apps"])), (200, 3))

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.service.get_meili_client")
    def test_stale_suggest_hits_are_filtered_by_current_database_state(self, get_client):
        app_ids = list(Application.objects.all_with_deleted().values_list("pk", flat=True))
        user_ids = list(User.objects.all_with_deleted().values_list("pk", flat=True))
        app_ids.reverse()
        app_ids.append(99999999)
        user_ids.append(99999999)
        get_client.return_value.multi_search.return_value = {"results": [
            {"indexUid": "applications", "hits": [{"id": pk, "title": "Outdated", "icon_url": "//old/icon.png"} for pk in app_ids]},
            {"indexUid": "users", "hits": [{"id": pk, "username": "Outdated", "avatar_url": "//old/avatar.png"} for pk in user_ids]},
        ]}
        with self.assertNumQueries(2):
            data = SearchService.suggest("Fallback", limit=20)
        self.assertEqual([a["id"] for a in data["apps"]], [a.pk for a in reversed(self.apps)])
        self.assertEqual([a["title"] for a in data["apps"]], [a.title for a in reversed(self.apps)])
        self.assertEqual([u["id"] for u in data["users"]], [self.user.pk])
        self.assertEqual(data["users"][0]["username"], self.user.username)

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.service.get_meili_client")
    def test_web_suggest_hides_newly_private_app_before_index_update(self, get_client):
        get_client.return_value.multi_search.return_value = {"results": [{
            "indexUid": "applications", "hits": [{"id": self.apps[0].pk, "title": "Previously public"}],
        }]}
        Application.objects.filter(pk=self.apps[0].pk).update(is_private=True)
        response = self.client.get("/search.php", {"q": "Fallback", "mode": "suggest"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"apps": [], "users": []})


@override_settings(MEILISEARCH_ENABLED=False)
class SearchDocumentsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("search_dev", "search_dev@example.com", "password123", is_active=True)
        cls.category = make_category("Games", "Games desc")
        cls.app = make_app(
            cls.user, "Luna Browser", "Fast retro browser",
            title_en="Luna Browser EN", slogan="Browse the web", categories=(cls.category,),
        )

    def test_application_document_and_indexability(self):
        doc = application_to_document(self.app)
        self.assertEqual((doc["id"], doc["title"], doc["title_en"]), (self.app.pk, "Luna Browser", "Luna Browser EN"))
        self.assertIn(self.category.id, doc["category_ids"])
        self.assertFalse(doc["is_private"])
        self.assertFalse(doc["is_under_dmca"])
        self.assertFalse(application_is_indexable(make_app(self.user, "Hidden", is_private=True)))
        self.assertFalse(application_is_indexable(make_app(self.user, "Blocked", is_under_dmca=True)))

    def test_user_document_contains_public_fields_only(self):
        doc = user_to_document(self.user)
        self.assertEqual(doc["username"], "search_dev")
        self.assertIn("description", doc)
        self.assertNotIn("email", doc)
        self.assertTrue(doc["is_active"])


class SearchFiltersAndPaginatorTest(SimpleTestCase):
    def test_filters_and_parsers(self):
        self.assertEqual(
            _join_filters(_build_app_filters(category_id="3", author_id="9", is_free=True)),
            "is_private = false AND is_under_dmca = false AND category_ids = 3 AND user_id = 9 AND price = 0",
        )
        self.assertEqual(_join_filters(_build_app_filters(category_id="bad", author_id="")), "is_private = false AND is_under_dmca = false")
        self.assertEqual(normalize_query("  hello  "), "hello")
        self.assertEqual(normalize_query("x" * 300), "x" * 200)
        self.assertEqual(normalize_query(None), "")
        self.assertTrue(is_query_too_short("a"))
        self.assertFalse(is_query_too_short("ab"))
        self.assertTrue(parse_is_free("on") and parse_is_free("1") and parse_is_free("true"))
        self.assertFalse(parse_is_free("yes") or parse_is_free(""))
        self.assertEqual(parse_optional_int("9"), 9)
        self.assertIsNone(parse_optional_int("bad"))
        self.assertIsNone(parse_optional_int(None))

    def test_paginator_reports_total_and_pages(self):
        paginator = MeilisearchPaginator(["a", "b"], 2, 25)
        page = paginator.get_page(2)
        self.assertEqual((paginator.count, paginator.num_pages, page.number), (25, 13, 2))
        self.assertTrue(page.has_previous())
        self.assertTrue(page.has_other_pages())


@override_settings(MEILISEARCH_ENABLED=True, MEILISEARCH_MASTER_KEY="test", RATELIMIT_BACKEND="memory")
class SearchServiceTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        with override_settings(MEILISEARCH_ENABLED=False):
            cls.user = make_user("api_search_user", "api_search_user@example.com", "password123", is_active=True)
            cls.app = make_app(cls.user, "Searchable App", "Description")

    @patch("apps.core.search.service.get_meili_client")
    def test_search_application_ids_and_offset(self, mock_get_client):
        mock_client, mock_index = _mock_meili_index_client({"hits": [{"id": self.app.id}], "estimatedTotalHits": 1})
        mock_get_client.return_value = mock_client
        self.assertEqual(SearchService.search_application_ids("Searchable"), ([self.app.id], 1))
        args = mock_index.search.call_args[0][1]
        self.assertEqual((args["filter"], args["limit"], args["offset"]), ("is_private = false AND is_under_dmca = false", 10, 0))

        mock_index.search.return_value = {"hits": [], "estimatedTotalHits": 30}
        self.assertEqual(SearchService.search_application_ids("Searchable", limit=10, offset=20), ([], 30))
        self.assertEqual(mock_index.search.call_args[0][1]["offset"], 20)

    @patch("apps.core.search.service.get_meili_client")
    def test_search_view_uses_meilisearch_and_offset(self, mock_get_client):
        mock_client, mock_index = _mock_meili_index_client({"hits": [{"id": self.app.id}], "estimatedTotalHits": 25})
        mock_get_client.return_value = mock_client
        response = self.client.get("/search.php", {"q": "Searchable", "page": "3"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Searchable App")
        self.assertEqual(mock_index.search.call_args[0][1]["offset"], 20)


@override_settings(MEILISEARCH_ENABLED=True)
class IndexSignalsTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        with override_settings(MEILISEARCH_ENABLED=False):
            cls.user = make_user("signal_user")
            cls.category = make_category("Tools")
            cls.app = make_app(cls.user, "Before", categories=(cls.category,))

    def _assert_operations_enqueue(self, operations):
        with patch("apps.core.search.signals.sync_application_task") as queued:
            for operation in operations:
                with self.captureOnCommitCallbacks(execute=True):
                    operation()
                self.assertEqual(queued.enqueue.call_args.args, (self.app.pk,))
            self.assertEqual(queued.enqueue.call_count, len(operations))

    def test_save_only_enqueues_after_commit(self):
        with patch("apps.core.search.signals.sync_application_task") as queued, patch("apps.core.search.service.get_meili_client") as client:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                self.app.title = "After"
                self.app.save()
                queued.enqueue.assert_not_called()
                client.assert_not_called()
            self.assertEqual(len(callbacks), 1)
            queued.enqueue.assert_called_once_with(self.app.pk, using="default")

    def test_rollback_does_not_enqueue(self):
        with patch("apps.core.search.signals.sync_application_task") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                try:
                    with transaction.atomic():
                        self.app.save()
                        raise ValueError("rollback")
                except ValueError:
                    pass
            queued.enqueue.assert_not_called()

    def test_enqueue_failure_keeps_save_successful(self):
        with patch("apps.core.search.signals.sync_application_task") as queued:
            queued.enqueue.side_effect = ConnectionError("redis")
            with self.assertLogs("apps.core.search.signals", level="ERROR"), self.captureOnCommitCallbacks(execute=True):
                self.app.title = "Committed"
                self.app.save()
        self.app.refresh_from_db()
        self.assertEqual(self.app.title, "Committed")

    def test_soft_delete_restore_and_hard_delete_enqueue(self):
        app_id = self.app.pk
        with patch("apps.core.search.signals.sync_application_task") as queued:
            for operation in (self.app.delete, self.app.undelete, lambda: self.app.delete(force_policy=HARD_DELETE)):
                with self.captureOnCommitCallbacks(execute=True):
                    operation()
                self.assertEqual(queued.enqueue.call_args.args, (app_id,))
            self.assertEqual(queued.enqueue.call_count, 3)

    def test_forward_and_reverse_categories_changes_enqueue(self):
        self._assert_operations_enqueue((
            lambda: self.app.categories.remove(self.category),
            lambda: self.app.categories.add(self.category),
            self.app.categories.clear,
        ))
        accessor = Application._meta.get_field("categories").remote_field.get_accessor_name()
        reverse_mgr = getattr(self.category, accessor)
        self._assert_operations_enqueue((
            lambda: reverse_mgr.remove(self.app),
            lambda: reverse_mgr.add(self.app),
            reverse_mgr.clear,
        ))

    def test_user_save_enqueues_id_and_database(self):
        with patch("apps.core.search.signals.sync_user_task") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.user.save()
            queued.enqueue.assert_called_once_with(self.user.pk, using="default")


@override_settings(MEILISEARCH_ENABLED=True)
class IndexWorkerTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        with override_settings(MEILISEARCH_ENABLED=False):
            cls.user = make_user("worker_user")
            cls.app = make_app(cls.user, "Before")

    def setUp(self):
        self.meili = MagicMock()
        self.meili.get_tasks.return_value.results = []
        client_patch = patch("apps.core.search.tasks.get_meili_client", return_value=self.meili)
        client_patch.start()
        self.addCleanup(client_patch.stop)

    @patch("apps.core.search.tasks.sync_application_task")
    @patch("apps.core.search.tasks.SearchService.index_application")
    def test_pending_swap_defers_until_finished_then_reads_latest_state(self, index, queued):
        self.meili.get_tasks.return_value.results = [SimpleNamespace(status="processing")]
        sync_application_task.func(self.app.pk)
        index.assert_not_called()
        queued.using.return_value.enqueue.assert_called_once_with(self.app.pk, using="default")
        Application.objects.filter(pk=self.app.pk).update(title="Changed after timeout")
        self.meili.get_tasks.return_value.results = []
        sync_application_task.func(self.app.pk)
        self.assertEqual(index.call_args.args[0].title, "Changed after timeout")

    @patch("apps.core.search.tasks.time.sleep")
    @patch("apps.core.search.tasks.SearchService.index_application")
    def test_unknown_swap_status_fails_without_writing(self, index, _sleep):
        self.meili.get_tasks.side_effect = ConnectionError("unknown swap status")
        with self.assertLogs("apps.core.search.tasks", level="ERROR"), self.assertRaises(SearchUnavailableError):
            sync_application_task.func(self.app.pk)
        index.assert_not_called()
        self.assertEqual(self.meili.get_tasks.call_count, 3)

    @patch("apps.core.search.tasks.SearchService.index_application")
    def test_worker_reads_latest_state_and_can_repeat(self, index):
        Application.objects.filter(pk=self.app.pk).update(title="After")
        sync_application_task.func(self.app.pk)
        sync_application_task.func(self.app.pk)
        self.assertEqual(index.call_count, 2)
        self.assertEqual(index.call_args.args[0].title, "After")
        self.assertEqual(index.call_args.kwargs, {"wait": True})

    @patch("apps.core.search.tasks.SearchService.delete_application")
    def test_missing_and_soft_deleted_application_removed(self, delete):
        self.app.delete()
        sync_application_task.func(self.app.pk)
        sync_application_task.func(99999999)
        self.assertEqual(delete.call_count, 2)

    @patch("apps.core.search.tasks.SearchService.index_user")
    @patch("apps.core.search.tasks.SearchService.delete_user")
    def test_user_sync_and_removal(self, delete, index):
        sync_user_task.func(self.user.pk)
        index.assert_called_once()
        self.user.delete()
        sync_user_task.func(self.user.pk)
        delete.assert_called_once_with(self.user.pk, wait=True)

    @patch("apps.core.search.tasks.time.sleep")
    @patch("apps.core.search.tasks.SearchService.index_application")
    def test_failed_indexing_retries_then_raises(self, index, sleep):
        index.side_effect = SearchUnavailableError("down")
        with self.assertLogs("apps.core.search.tasks", level="ERROR"), self.assertRaises(SearchUnavailableError):
            sync_application_task.func(self.app.pk)
        self.assertEqual(index.call_count, 3)
        self.assertEqual([call.args for call in sleep.call_args_list], [(1,), (2,)])
        index.side_effect = None
        sync_application_task.func(self.app.pk)


class IndexTaskStatusTest(SimpleTestCase):
    def test_failed_or_pending_task_never_counts_as_success(self):
        for status in ("failed", "canceled", "enqueued", "processing"):
            client = MagicMock()
            client.get_task.return_value = SimpleNamespace(status=status, error="problem")
            with self.subTest(status=status), self.assertRaises(SearchUnavailableError):
                _wait_for_task(client, SimpleNamespace(task_uid=42))

    def test_timeout_checks_final_status(self):
        client = MagicMock()
        client.wait_for_task.side_effect = TimeoutError()
        client.get_task.return_value = SimpleNamespace(status="succeeded")
        _wait_for_task(client, SimpleNamespace(task_uid=42))
        client.get_task.return_value = SimpleNamespace(status="processing")
        with self.assertRaises(SearchUnavailableError):
            _wait_for_task(client, SimpleNamespace(task_uid=42))

    def test_connection_failure_does_not_create_replacement_live_index(self):
        client = MagicMock()
        client.get_index.side_effect = ConnectionError("down")
        with self.assertRaises(SearchUnavailableError):
            _ensure_index(client, "applications", {})
        client.create_index.assert_not_called()

    def test_invalid_batch_size_rejected_by_command(self):
        with self.assertRaises(CommandError):
            call_command("reindex_search", batch_size=0, stdout=StringIO())


@override_settings(MEILISEARCH_ENABLED=False)
class IndexSwapTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = make_user("swap_user")
        cls.app = make_app(cls.user, "Swap App")

    def setUp(self):
        self.client_mock = MagicMock()
        self.client_mock.get_tasks.return_value.results = []
        self.client_mock.get_task.return_value = SimpleNamespace(status="succeeded")
        self.client_mock.swap_indexes.return_value = SimpleNamespace(task_uid=999)
        for target in ("apps.core.search.reindex.get_meili_client", "apps.core.search.service.get_meili_client"):
            p = patch(target, return_value=self.client_mock)
            p.start()
            self.addCleanup(p.stop)

    def test_reindex_builds_temp_and_swaps_without_clearing_live_index(self):
        self.assertEqual(SearchService.reindex_applications(batch_size=1), 1)
        temp_uid = self.client_mock.create_index.call_args.args[0]
        self.assertTrue(temp_uid.startswith("applications_rebuild_"))
        self.client_mock.swap_indexes.assert_called_once_with([{"indexes": ["applications", temp_uid]}])
        self.client_mock.index.return_value.delete_all_documents.assert_not_called()
        self.client_mock.delete_index.assert_called_once_with(temp_uid)
        calls = [call[0] for call in self.client_mock.mock_calls]
        self.assertLess(calls.index("index().add_documents"), calls.index("swap_indexes"))

    def test_failed_settings_or_batch_keeps_live_index(self):
        for failure in ("settings", "batch"):
            with self.subTest(failure=failure):
                self.client_mock.reset_mock()
                self.client_mock.index.return_value.add_documents.side_effect = None
                self.client_mock.get_task.return_value = SimpleNamespace(status="succeeded")
                if failure == "settings":
                    self.client_mock.get_task.return_value = SimpleNamespace(status="failed", error="bad settings")
                    with self.assertLogs("apps.core.search.reindex", level="ERROR"), self.assertRaises(SearchUnavailableError):
                        SearchService.reindex_applications()
                else:
                    self.client_mock.index.return_value.add_documents.side_effect = ConnectionError("batch")
                    with self.assertRaises(SearchUnavailableError):
                        SearchService.reindex_applications()
                self.client_mock.swap_indexes.assert_not_called()
                self.client_mock.index.return_value.delete_all_documents.assert_not_called()

    def test_uncertain_or_pending_swap_retains_temporary_index(self):
        for mode in ("timeout", "pending"):
            with self.subTest(mode=mode):
                self.client_mock.reset_mock()
                self.client_mock.swap_indexes.side_effect = None
                self.client_mock.get_task.side_effect = None
                if mode == "timeout":
                    self.client_mock.swap_indexes.side_effect = TimeoutError("swap response lost")
                else:
                    self.client_mock.get_task.side_effect = lambda uid: SimpleNamespace(status="processing" if uid == 999 else "succeeded")
                with self.assertLogs("apps.core.search.reindex", level="ERROR"), self.assertRaises(SearchUnavailableError):
                    SearchService.reindex_applications()
                self.client_mock.delete_index.assert_not_called()

    def test_pending_previous_swap_blocks_another_rebuild(self):
        self.client_mock.get_tasks.return_value.results = [SimpleNamespace(status="processing")]
        with self.assertRaises(SearchUnavailableError):
            SearchService.reindex_applications()
        self.client_mock.create_index.assert_not_called()

    def test_empty_index_users_index_and_cleanup_failure(self):
        self.assertEqual(SearchService.reindex_applications(queryset=Application.objects.none()), 0)
        self.client_mock.swap_indexes.assert_called_once()
        self.assertEqual(SearchService.reindex_users(), 1)
        self.assertEqual(self.client_mock.swap_indexes.call_args.args[0][0]["indexes"][0], "users")
        self.client_mock.delete_index.side_effect = ConnectionError("cleanup")
        with self.assertLogs("apps.core.search.reindex", level="ERROR"):
            self.assertEqual(SearchService.reindex_applications(), 1)


@override_settings(MEILISEARCH_ENABLED=False)
class ConcurrentIndexWritesTest(TransactionTestCase):
    def setUp(self):
        self.user = make_user("concurrent", "concurrent@example.com")
        self.app = make_app(self.user, "Before rebuild")
        meili = MagicMock()
        meili.get_tasks.return_value.results = []
        client_patch = patch("apps.core.search.tasks.get_meili_client", return_value=meili)
        client_patch.start()
        self.addCleanup(client_patch.stop)

    def _start_worker(self, work):
        started, finished, errors = Event(), Event(), Queue()

        def run():
            try:
                started.set()
                work()
            except Exception as exc:
                errors.put(exc)
            finally:
                connections.close_all()
                finished.set()

        thread = Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(started.wait(5))
        return thread, finished, errors

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.tasks.sync_application_task")
    @patch("apps.core.search.tasks.SearchService.index_application")
    def test_worker_defers_during_rebuild_then_reads_committed_change(self, index, queued):
        with index_write_lock(APPLICATIONS_INDEX):
            thread, finished, errors = self._start_worker(lambda: sync_application_task.func(self.app.pk))
            self.assertTrue(finished.wait(5))
            index.assert_not_called()
            queued.using.assert_called_once()
            self.assertGreater(queued.using.call_args.kwargs["run_after"], timezone.now())
            queued.using.return_value.enqueue.assert_called_once_with(self.app.pk, using="default")
            Application.objects.filter(pk=self.app.pk).update(title="Changed during rebuild")
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertTrue(errors.empty())
        sync_application_task.func(self.app.pk)
        self.assertEqual(index.call_args.args[0].title, "Changed during rebuild")
        queued.using.assert_called_once()

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.tasks.sync_application_task")
    @patch("apps.core.search.tasks.SearchService.delete_application")
    def test_delete_during_rebuild_is_reconciled_after_unlock(self, delete, queued):
        with index_write_lock(APPLICATIONS_INDEX):
            thread, finished, errors = self._start_worker(lambda: sync_application_task.func(self.app.pk))
            self.assertTrue(finished.wait(5))
            delete.assert_not_called()
            queued.using.return_value.enqueue.assert_called_once_with(self.app.pk, using="default")
            Application.objects.filter(pk=self.app.pk).update(deleted=timezone.now())
        thread.join(5)
        self.assertTrue(errors.empty())
        sync_application_task.func(self.app.pk)
        delete.assert_called_once_with(self.app.pk, wait=True)

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.tasks.sync_user_task")
    @patch("apps.core.search.tasks.SearchService.index_user")
    def test_user_task_defers_when_its_index_is_locked(self, index, queued):
        with index_write_lock(USERS_INDEX):
            thread, finished, errors = self._start_worker(lambda: sync_user_task.func(self.user.pk))
            self.assertTrue(finished.wait(5))
            index.assert_not_called()
            queued.using.return_value.enqueue.assert_called_once_with(self.user.pk, using="default")
        thread.join(5)
        self.assertTrue(errors.empty())
        sync_user_task.func(self.user.pk)
        index.assert_called_once()

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.tasks.sync_application_task")
    @patch("apps.core.search.tasks.SearchService.index_application")
    def test_failed_deferred_enqueue_is_not_silently_discarded(self, index, queued):
        queued.using.return_value.enqueue.side_effect = ConnectionError("redis down")
        with index_write_lock(APPLICATIONS_INDEX):
            thread, finished, errors = self._start_worker(lambda: sync_application_task.func(self.app.pk))
            self.assertTrue(finished.wait(5))
            index.assert_not_called()
        thread.join(5)
        self.assertIsInstance(errors.get_nowait(), ConnectionError)

    @override_settings(MEILISEARCH_ENABLED=True)
    @patch("apps.core.search.tasks.SearchService.index_user")
    def test_users_can_sync_while_applications_are_rebuilding(self, index):
        with index_write_lock(APPLICATIONS_INDEX):
            thread, finished, errors = self._start_worker(lambda: sync_user_task.func(self.user.pk))
            self.assertTrue(finished.wait(5))
        thread.join(5)
        self.assertTrue(errors.empty())
        index.assert_called_once()
