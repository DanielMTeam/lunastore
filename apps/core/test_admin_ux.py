from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.conf import settings
from django.contrib import admin
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.template.loader import render_to_string
from django.urls import resolve, reverse
from django.utils.translation import gettext, override
from django.views.i18n import set_language

from apps.core.dashboard import callback, queue_badge
from apps.marketplace.admin import ReviewAdmin
from apps.marketplace.admin_comparison import comparison_rows
from apps.marketplace.models import AppCreateRequests, PendingReview, Review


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

    def test_sidebar_has_one_active_link_on_list_detail_and_history(self):
        for model in ("review", "pendingreview", "application", "appeditrequests"):
            for action, args in (("changelist", None), ("change", [1]), ("history", [1])):
                with self.subTest(model=model, action=action):
                    request = self.request(reverse(f"admin:marketplace_{model}_{action}", args=args))
                    navigation = admin.site.get_sidebar_list(request)
                    active = [item for group in navigation for item in group["items"] if item["active"]]
                    self.assertEqual(len(active), 1)
                    self.assertEqual(str(active[0]["link"]), reverse(f"admin:marketplace_{model}_changelist"))

    def test_custom_pages_have_one_active_link(self):
        for name in ("admin:index", "broadcast", "admin_nospam_mass_scan"):
            request = self.request(reverse(name))
            active = [item for group in admin.site.get_sidebar_list(request)
                      for item in group["items"] if item["active"]]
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
    def test_language_switch_keeps_admin_url_and_localizes_components(self):
        expected = {"ru": "Рабочий стол", "en": "Dashboard", "uk": "Робочий стіл",
                    "be": "Працоўны стол", "kk": "Жұмыс үстелі"}
        url = reverse("admin:marketplace_review_changelist") + "?rating__exact=5"
        for language, label in expected.items():
            response = self.client.post(reverse("set_language"), {"language": language, "next": url})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.cookies[settings.LANGUAGE_COOKIE_NAME].value, language)
            self.assertEqual(response.url, url)
            with override(language):
                self.assertEqual(gettext("PAGE_ADMIN_PANEL_DASHBOARD"), label)

    def test_review_form_labels_use_named_keys_in_all_languages(self):
        model_admin = ReviewAdmin(Review, admin.site)
        request = self.request(reverse("admin:marketplace_review_changelist"))
        expected = {"ru": "Заметка модератора", "en": "Moderator note", "uk": "Нотатка модератора",
                    "be": "Нататка мадэратара", "kk": "Модератор жазбасы"}
        for language, label in expected.items():
            with self.subTest(language=language), override(language):
                field = model_admin.formfield_for_dbfield(Review._meta.get_field("moderation_note"), request)
                self.assertEqual(str(field.label), label)
                message = gettext("PAGE_ADMIN_PANEL_REVIEWS_APPROVED_MESSAGE %(count)s") % {"count": 3}
                self.assertIn("3", message)
                self.assertNotIn("PAGE_ADMIN_PANEL_", message)

    def test_dashboard_without_permissions_does_not_query_or_disclose_data(self):
        request = self.request(reverse("admin:index"))
        request.user.has_perm.return_value = False
        result = callback(request, {})
        self.assertEqual(result["moderation_queues"], [])
        self.assertEqual(result["statistics"], [])
        self.assertEqual(result["pending_total"], 0)

    def test_dashboard_uses_pending_visible_queue_and_oldest_item(self):
        request = self.request(reverse("admin:index"))
        request.user.has_perm.side_effect = lambda permission: permission == "marketplace.view_appcreaterequests"
        queryset = Mock()
        queryset.filter.return_value = queryset
        queryset.aggregate.return_value = {"total": 3, "oldest": None}
        queryset.order_by.return_value.first.return_value = SimpleNamespace(pk=7, title="Old request", created_at=None)
        with patch.object(admin.site._registry[AppCreateRequests], "get_queryset", return_value=queryset):
            result = callback(request, {})
        self.assertEqual(result["pending_total"], 3)
        self.assertEqual(len(result["moderation_queues"]), 1)
        self.assertIn("status__exact=pending", result["moderation_queues"][0]["url"])
        queryset.filter.assert_any_call(status="pending")
        queryset.filter.assert_any_call(deleted__isnull=True)
        self.assertEqual(result["oldest_requests"][0]["preview"], "Old request")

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
        obj.ai_score = None
        obj.ai_flags = []
        with override("en"):
            self.assertIn("Not scored", model_admin.ai_score_badge(obj))
            self.assertIn("Not scored", model_admin.ai_flags_display(obj))

    def test_review_filters_preserve_search_and_reset_page(self):
        model_admin = ReviewAdmin(Review, admin.site)
        request = self.request(reverse("admin:marketplace_review_changelist") + "?q=XP&p=3&rating__exact=5")
        with patch("lunastore.admin_site.LunaModelAdmin.changelist_view") as view:
            model_admin.changelist_view(request)
        links = view.call_args.kwargs["extra_context"]["review_status_links"]
        for item in links:
            self.assertIn("q=XP", item["url"])
            self.assertIn("rating__exact=5", item["url"])
            self.assertNotIn("p=3", item["url"])

    def test_comparison_respects_retained_file_and_shows_translation_changes(self):
        target = SimpleNamespace(version="1.0", url="https://example.com/old", lunabox_manifest={}, cdn_file_id=17)
        obj = SimpleNamespace(target_distribution=target, version="2.0", url=target.url,
                              lunabox_manifest={}, cdn_file_id=None)
        for code, _label in settings.LANGUAGES:
            setattr(target, f"changelog_{code}", "old")
            setattr(obj, f"changelog_{code}", "old")
        obj.changelog_en = '<script>alert("x")</script>'
        with override("en"):
            rows = comparison_rows(obj)
            self.assertEqual([row["label"] for row in rows], ["Version", "Changelog (en)"])
            html = render_to_string("admin/decline_forms/comparison.html",
                                    {"request_comparison": rows, "original": {"status": "pending"}})
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)

    def test_comparison_is_absent_on_other_request_forms(self):
        html = render_to_string("admin/decline_forms/comparison.html", {})
        self.assertNotIn("luna-comparison", html)

    def test_detail_action_urls_and_modal_compatibility(self):
        approve_url = reverse("admin:marketplace_appcreaterequests_approve_request", args=[42])
        reject_url = reverse("admin:marketplace_appcreaterequests_reject_request", args=[42])
        login_as_url = reverse("admin:user_user_login_as_user", args=[7])
        self.assertTrue(approve_url.endswith("/42/approve-request/"))
        self.assertIn("/reject_request/", reject_url)
        self.assertIn("/login_as_user/", login_as_url)

    def test_review_get_actions_detail_hides_approve_for_approved_review(self):
        model_admin = ReviewAdmin(Review, admin.site)
        request = self.request(reverse("admin:marketplace_review_changelist"))
        approved = SimpleNamespace(status=Review.STATUS_APPROVED)
        pending = SimpleNamespace(status=Review.STATUS_PENDING)
        with patch.object(model_admin, "get_object", return_value=approved):
            names = [a.name for a in model_admin.get_actions_detail(request, "1")]
        self.assertNotIn("approve_detail", names)
        self.assertIn("reject_detail", names)
        with patch.object(model_admin, "get_object", return_value=pending):
            names_pending = [a.name for a in model_admin.get_actions_detail(request, "1")]
        self.assertIn("approve_detail", names_pending)
        self.assertIn("reject_detail", names_pending)

    def test_admin_error_templates_render_with_lunastore_ui(self):
        request = self.request(reverse("admin:index"))
        context = {
            "request": request,
            "user": request.user,
            "title": "Error",
            "sidebar_navigation": [],
            "selected_theme": "classic_light",
            "selected_theme_css": "",
        }
        for tpl in ("admin/403.html", "admin/404.html", "admin/500.html"):
            with self.subTest(template=tpl):
                html = render_to_string(tpl, context)
                self.assertIn("luna-admin", html)
                self.assertIn("admin_luna.css", html)
                self.assertNotIn("unfold", html)


@override_settings(ROOT_URLCONF="lunastore.urls_private", MEILISEARCH_ENABLED=False)
class AdminLunaUIRenderTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        from apps.user.models import User

        cls.superuser = User.objects.create_superuser(
            username="luna_admin_test",
            email="luna_admin_test@example.com",
            password="AdminPassword123!",
        )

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
        urls = [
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
        ]
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "luna-admin")
                self.assertContains(response, "admin_luna.css")
                self.assertNotContains(response, "unfold")

    def test_user_change_renders_detail_action_and_dark_theme(self):
        self.superuser.theme = "classic_dark"
        self.superuser.save(update_fields=["theme"])
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:user_user_change", args=[self.superuser.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "theme-classic-dark")
        self.assertContains(response, reverse("admin:user_user_login_as_user", args=[self.superuser.pk]))

    def test_legal_document_uses_luna_markdown_editor(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:terms_legaldocument_add"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "md-editor-container")
        self.assertContains(response, "md-toolbar")

    def test_application_translated_markdown_preserves_mt_classes(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:marketplace_application_add"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn("mt-field-description-ru", html)
        self.assertNotIn('class="md-textarea" class="', html)

    def test_admin_russian_labels_and_action_placeholder(self):
        self.client.force_login(self.superuser)
        with override("ru"):
            list_resp = self.client.get(reverse("admin:marketplace_application_changelist"))
            self.assertEqual(list_resp.status_code, 200)
            self.assertContains(list_resp, "<h1>Приложения</h1>")
            self.assertContains(list_resp, "+ Добавить")
            self.assertNotContains(list_resp, "Выберите Приложение")

            user_list_resp = self.client.get(reverse("admin:user_user_changelist"))
            self.assertEqual(user_list_resp.status_code, 200)
            self.assertContains(user_list_resp, "<h1>Пользователи</h1>")
            self.assertContains(user_list_resp, "— Выберите действие —")
            self.assertNotContains(user_list_resp, "Select an option")

            add_resp = self.client.get(reverse("admin:marketplace_application_add"))
            self.assertEqual(add_resp.status_code, 200)
            self.assertContains(add_resp, "<h1>Создание: Приложение</h1>")
            self.assertNotContains(add_resp, "Добавить Приложение")

            edit_resp = self.client.get(reverse("admin:user_user_change", args=[self.superuser.pk]))
            self.assertEqual(edit_resp.status_code, 200)
            self.assertContains(edit_resp, "<h1>Редактирование: Пользователь</h1>")
            self.assertNotContains(edit_resp, "Изменить Пользователь")

    def test_app_request_change_pages_render_real_storepage_preview(self):
        from apps.marketplace.models import (
            AppCreateRequests,
            AppEditRequests,
            Application,
            Platform,
        )

        platform, _created = Platform.objects.get_or_create(
            code="winxp-preview",
            defaults={"name": "Windows XP"},
        )
        create_req = AppCreateRequests.objects.create(
            user=self.superuser,
            title_ru="Тестовое приложение",
            title_en="Test App",
            slogan_ru="**Супер** слоган",
            description_ru="Описание **жирным** <script>alert(1)</script>",
            requirements_ru="Pentium III",
            original_author="DM Team",
            icon_path="icons/test.png",
            screenshots=["screens/one.png"],
        )
        create_req.platforms.add(platform)

        self.client.force_login(self.superuser)
        resp = self.client.get(reverse("admin:marketplace_appcreaterequests_change", args=[create_req.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "stpage.css")
        self.assertContains(resp, "luna-preview-stage")
        self.assertContains(resp, "st_general_card")
        self.assertContains(resp, "Тестовое приложение")
        self.assertContains(resp, "Test App")
        self.assertContains(resp, "<b>Супер</b> слоган")
        self.assertContains(resp, "<b>жирным</b>")
        self.assertNotContains(resp, "<script>alert(1)</script>")
        self.assertContains(resp, "icons/test.png")
        self.assertContains(resp, "screens/one.png")

        app = Application.objects.create(
            user=self.superuser,
            title_ru="Старое имя",
            description_ru="Старое описание",
            requirements_ru="Win98",
            icon_path="icons/existing.png",
            screenshots=["screens/existing.png"],
        )
        app.platforms.add(platform)
        edit_req = AppEditRequests.objects.create(
            target_application=app,
            user=self.superuser,
            title_ru="Новое имя",
            description_ru="Новое описание",
            requirements_ru="WinXP",
            icon_path="",
            screenshots=None,
        )
        edit_req.platforms.add(platform)

        edit_resp = self.client.get(reverse("admin:marketplace_appeditrequests_change", args=[edit_req.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, "Новое имя")
        self.assertContains(edit_resp, "icons/existing.png")
        self.assertContains(edit_resp, "screens/existing.png")

    def test_dist_request_change_pages_render_real_download_list_preview(self):
        from apps.marketplace.models import (
            Application,
            Distribution,
            DistributionCreateRequests,
            DistributionEditRequests,
            Platform,
        )

        platform, _created = Platform.objects.get_or_create(
            code="win2k-preview",
            defaults={"name": "Windows 2000"},
        )
        app = Application.objects.create(
            user=self.superuser,
            title_ru="Утилита",
            slogan_ru="Быстрый запуск",
            description_ru="Описание",
            requirements_ru="Win2000",
            icon_path="icons/util.png",
        )
        app.platforms.add(platform)

        dist_req = DistributionCreateRequests.objects.create(
            app=app,
            platform=platform,
            user=self.superuser,
            version="2.0.1",
            url="https://example.com/util-2.0.1.exe",
            virustotal_url="https://www.virustotal.com/gui/file/abc",
            changelog_ru="**Исправлены** баги",
            changelog_en="**Fixed** bugs",
        )
        dist_req.platforms.add(platform)

        self.client.force_login(self.superuser)
        resp = self.client.get(reverse("admin:marketplace_distributioncreaterequests_change", args=[dist_req.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "stpage.css")
        self.assertContains(resp, "download_version_table")
        self.assertContains(resp, "2.0.1")
        self.assertContains(resp, "Windows 2000")
        self.assertContains(resp, "<b>Исправлены</b> баги")
        self.assertContains(resp, "<b>Fixed</b> bugs")
        self.assertContains(resp, "https://example.com/util-2.0.1.exe")

        dist = Distribution.objects.create(
            app=app,
            platform=platform,
            version="1.0.0",
            cdn_file_id=77,
            changelog_ru="Первый релиз",
        )
        dist.platforms.add(platform)
        dist_edit = DistributionEditRequests.objects.create(
            app=app,
            target_distribution=dist,
            platform=platform,
            user=self.superuser,
            version="1.0.1",
            cdn_file_id=None,
            changelog_ru="Правка **описания**",
        )
        dist_edit.platforms.add(platform)

        edit_resp = self.client.get(reverse("admin:marketplace_distributioneditrequests_change", args=[dist_edit.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        self.assertContains(edit_resp, "download_version_table")
        self.assertContains(edit_resp, "1.0.1")
        self.assertContains(edit_resp, "Правка <b>описания</b>")

    def test_mutating_detail_action_requires_post_and_change_permission(self):
        from django.contrib.auth.models import Permission
        from apps.marketplace.models import AppCreateRequests
        from apps.user.models import User

        req = AppCreateRequests.objects.create(
            user=self.superuser,
            title_ru="Security Test App",
            description_ru="Desc",
        )
        approve_url = reverse("admin:marketplace_appcreaterequests_approve_request", args=[req.pk])

        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(approve_url).status_code, 405)

        readonly_staff = User.objects.create_user(
            username="readonly_staff_test",
            email="readonly_staff@example.com",
            password="ReadonlyPass123!",
            is_staff=True,
        )
        view_perm = Permission.objects.get(codename="view_appcreaterequests")
        readonly_staff.user_permissions.add(view_perm)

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
