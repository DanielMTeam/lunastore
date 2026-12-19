from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django_smart_ratelimit.backends.memory import MemoryBackend

from apps.marketplace.admin_comparison import comparison_rows
from apps.marketplace.forms import DistributionCreateForm
from apps.marketplace.models import (
    Application,
    Distribution,
    DistributionCreateRequests,
    DistributionEditRequests,
    Platform,
)
from apps.marketplace.services.distribution_metadata import (
    parse_distribution_reference,
    validate_package_family_name,
)
from apps.marketplace.services.moderation import approve_dist_create_request, approve_dist_edit_request
from apps.user.models import User


@override_settings(
    ROOT_URLCONF="lunastore.urls",
    TELEGRAM_LOGGER_ENABLED=False,
    MEILISEARCH_ENABLED=False,
    LANGUAGE_CODE="ru",
    ALLOWED_HOSTS=["testserver", "lunastore.app", ".lunastore.app"],
    API_URL="api.lunastore.app",
    MIDDLEWARE=[
        "django.contrib.sessions.middleware.SessionMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ],
)
class WindowsPhoneDistributionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create(username="wp_owner", email="wp_owner@example.test")
        cls.other = User.objects.create(username="wp_other", email="wp_other@example.test")
        group, _ = Group.objects.get_or_create(name="Разработчики")
        cls.owner.groups.add(group)
        cls.other.groups.add(group)

        cls.xp, _ = Platform.objects.get_or_create(code="windows_xp", defaults={"name": "Windows XP"})
        cls.wp10, _ = Platform.objects.get_or_create(
            code="windows_10_mobile", defaults={"name": "Windows 10 Mobile"}
        )
        cls.wp81, _ = Platform.objects.get_or_create(
            code="windows_phone_8_1", defaults={"name": "Windows Phone 8.1"}
        )

        cls.app = Application.objects.create(
            user=cls.owner,
            title="WP Client",
            description="Windows Phone test app",
        )
        cls.app.platforms.add(cls.xp, cls.wp10, cls.wp81)

        cls.dep_app = Application.objects.create(
            user=cls.other,
            title="Microsoft.VCLibs.140.00",
            description="Runtime dependency",
        )
        cls.dep_app.platforms.add(cls.wp10)
        cls.dep_dist = Distribution.objects.create(
            app=cls.dep_app,
            platform=cls.wp10,
            version="14.0.30704.0",
            url="https://example.test/vclibs.appx",
            package_family_name="Microsoft.VCLibs.140.00_8wekyb3d8bbwe",
        )
        cls.dep_dist.platforms.add(cls.wp10)

        cls.private_app = Application.objects.create(
            user=cls.other,
            title="Secret Runtime",
            description="Private app",
            is_private=True,
        )
        cls.private_app.platforms.add(cls.wp10)
        cls.private_dist = Distribution.objects.create(
            app=cls.private_app,
            platform=cls.wp10,
            version="1.0",
            url="https://example.test/secret.appx",
            package_family_name="Secret.Runtime_8wekyb3d8bbwe",
        )
        cls.private_dist.platforms.add(cls.wp10)

        cls.dmca_app = Application.objects.create(
            user=cls.other,
            title="DMCA App",
            description="DMCA blocked",
            is_under_dmca=True,
        )
        cls.dmca_app.platforms.add(cls.wp10)
        cls.dmca_dist = Distribution.objects.create(
            app=cls.dmca_app,
            platform=cls.wp10,
            version="1.0",
            url="https://example.test/dmca.appx",
            package_family_name="DMCA.App_8wekyb3d8bbwe",
        )
        cls.dmca_dist.platforms.add(cls.wp10)

    def setUp(self):
        cache.clear()
        backend = MemoryBackend()
        self.addCleanup(backend.shutdown)
        backend_patch = patch("django_smart_ratelimit.decorator.get_backend", return_value=backend)
        backend_patch.start()
        self.addCleanup(backend_patch.stop)
        self.client.force_login(self.owner)
        self.manage_url = reverse("manage_distributions") + f"?id={self.app.pk}"
        self.resolve_url = reverse("distribution_resolve")

    def test_validate_package_family_name(self):
        valid_cases = (
            ("Microsoft.WindowsCalculator_8wekyb3d8bbwe", "Microsoft.WindowsCalculator_8wekyb3d8bbwe"),
            ("  TelegramMessengerLLP.TelegramMessenger_t4vj0pshhgkwm  ", "TelegramMessengerLLP.TelegramMessenger_t4vj0pshhgkwm"),
            ("5b04b775-356b-4aa0-aaf8-6491ffea5615_cw5n1h2txyewy", "5b04b775-356b-4aa0-aaf8-6491ffea5615_cw5n1h2txyewy"),
            ("4b30d148-cd43-4f42-b9dd-4450b049ffcb", "4b30d148-cd43-4f42-b9dd-4450b049ffcb"),
            ("  {4B30D148-CD43-4F42-B9DD-4450B049FFCB}  ", "4b30d148-cd43-4f42-b9dd-4450b049ffcb"),
        )
        for raw, expected in valid_cases:
            with self.subTest(value=raw):
                cleaned = validate_package_family_name(raw)
                self.assertEqual(cleaned, expected)

        invalid_cases = (
            "",
            "no_underscore_invalid",
            "Microsoft.Calculator_short",
            "Microsoft.Calculator_8wekyb3d8bbwi",  # 'i' is excluded in crockford base32
            "Microsoft.Calculator_8wekyb3d8bbwl",  # 'l' is excluded
            "Microsoft.Calculator_8wekyb3d8bbwo",  # 'o' is excluded
            "Microsoft.Calculator_8wekyb3d8bbwu",  # 'u' is excluded
            "ab_8wekyb3d8bbwe",  # package name shorter than 3 chars
            "Bad..Name_8wekyb3d8bbwe",
            "CON.App_8wekyb3d8bbwe",
            "App With Spaces_8wekyb3d8bbwe",
            "4b30d148-cd43-4f42-b9dd-4450b049ffcz",
            "{4b30d148-cd43-4f42-b9dd-4450b049ffcb",
            "4b30d148-cd43-4f42-b9dd-4450b049ffcb}",
        )
        for value in invalid_cases:
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    validate_package_family_name(value)

    def test_parse_distribution_reference(self):
        hosts = {"lunastore.app", ".lunastore.app", "api.lunastore.app", "testserver"}
        valid = (
            ("42", ("distribution", 42)),
            ("#42", ("distribution", 42)),
            ("/get_dist_file/42/", ("distribution", 42)),
            ("https://lunastore.app/download.php?id=10#dist-42", ("distribution", 42)),
            ("https://ru.lunastore.app/download.php?id=10&dist=42", ("distribution", 42)),
            ("https://lunastore.app/distribution_edit.php/42/", ("distribution", 42)),
            ("https://api.lunastore.app/v3/distributions/42/", ("distribution", 42)),
            ("https://api.lunastore.app/v3/distributions/42/download/", ("distribution", 42)),
            ("https://api.lunastore.app/method/v2/distribution/42/", ("distribution", 42)),
            ("https://lunastore.app/app.php?id=10", ("app", 10)),
            ("https://lunastore.app/download.php?id=10", ("app", 10)),
        )
        for raw, expected in valid:
            with self.subTest(raw=raw):
                self.assertEqual(parse_distribution_reference(raw, allowed_hosts=hosts), expected)

        invalid = (
            "",
            "https://evil.example/get_dist_file/42/",
            "javascript:alert(1)",
            "https://lunastore.app/index.php",
            "0",
        )
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(ValidationError):
                    parse_distribution_reference(raw, allowed_hosts=hosts)

    def test_distribution_resolve_endpoint_checks_visibility_and_cycles(self):
        # resolve direct distribution download anchor link
        res = self.client.get(
            self.resolve_url,
            {"q": f"https://lunastore.app/download.php?id={self.dep_app.pk}#dist-{self.dep_dist.pk}"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["valid"])
        self.assertEqual(data["kind"], "distribution")
        self.assertEqual(data["distribution"]["id"], self.dep_dist.pk)
        self.assertEqual(data["distribution"]["package_family_name"], "Microsoft.VCLibs.140.00_8wekyb3d8bbwe")

        # resolve app link into candidate distribution list for picker
        app_res = self.client.get(self.resolve_url, {"q": f"/app.php?id={self.dep_app.pk}"})
        self.assertEqual(app_res.status_code, 200)
        app_data = app_res.json()
        self.assertTrue(app_data["valid"])
        self.assertEqual(app_data["kind"], "app")
        self.assertEqual(app_data["distributions"][0]["id"], self.dep_dist.pk)

        # private and dmca distributions return generic error without leaking existence
        for hidden_dist in (self.private_dist, self.dmca_dist):
            hidden_res = self.client.get(self.resolve_url, {"q": f"/get_dist_file/{hidden_dist.pk}/"})
            self.assertEqual(hidden_res.status_code, 200)
            self.assertFalse(hidden_res.json()["valid"])

        # reject linking distribution to itself
        self_res = self.client.get(
            self.resolve_url,
            {"q": str(self.dep_dist.pk), "exclude_dist_id": str(self.dep_dist.pk)},
        )
        self.assertFalse(self_res.json()["valid"])

        # reject circular dependency dep_dist -> dist_b -> dep_dist
        dist_b = Distribution.objects.create(
            app=self.app,
            platform=self.wp10,
            version="2.0",
            url="https://example.test/b.appx",
            package_family_name="WP.ClientB_8wekyb3d8bbwe",
        )
        self.dep_dist.dependencies.add(dist_b)
        self.addCleanup(lambda: self.dep_dist.dependencies.remove(dist_b))
        cycle_res = self.client.get(
            self.resolve_url,
            {"q": str(self.dep_dist.pk), "exclude_dist_id": str(dist_b.pk)},
        )
        self.assertFalse(cycle_res.json()["valid"])

    def test_wp_requires_pfn_while_non_wp_clears_wp_fields(self):
        # submitting wp build without pfn must fail validation
        missing_pfn = self.client.post(
            self.manage_url,
            {
                "version": "1.0",
                "platforms": [self.wp10.pk],
                "url": "https://example.test/wp.appx",
                "lunabox_type": "file",
                "package_family_name": "",
            },
        )
        self.assertEqual(missing_pfn.status_code, 200)
        self.assertTrue(missing_pfn.context["form"].errors.get("package_family_name"))
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())

        # non-wp build saves without pfn and strips stray wp fields
        non_wp = self.client.post(
            self.manage_url,
            {
                "version": "1.0-xp",
                "platforms": [self.xp.pk],
                "url": "https://example.test/xp.zip",
                "lunabox_type": "file",
                "package_family_name": "Should.BeCleared_8wekyb3d8bbwe",
                "dependencies": [self.dep_dist.pk],
            },
        )
        self.assertEqual(non_wp.status_code, 302)
        req = DistributionCreateRequests.objects.get(app=self.app, version="1.0-xp")
        self.assertEqual(req.package_family_name, "")
        self.assertEqual(req.dependencies.count(), 0)

    def test_wp_create_moderation_edit_comparison_and_download_page(self):
        res = self.client.post(
            self.manage_url,
            {
                "version": "1.2.0",
                "platforms": [self.wp10.pk],
                "url": "https://example.test/wp12.appxbundle",
                "lunabox_type": "file",
                "package_family_name": "WP.Client_8wekyb3d8bbwe",
                "dependencies": [self.dep_dist.pk],
                "changelog_ru": "Первый билд WP",
            },
        )
        self.assertEqual(res.status_code, 302)
        req = DistributionCreateRequests.objects.get(app=self.app, version="1.2.0")
        self.assertEqual(req.package_family_name, "WP.Client_8wekyb3d8bbwe")
        self.assertEqual(list(req.dependencies.values_list("pk", flat=True)), [self.dep_dist.pk])

        with patch("apps.marketplace.services.moderation.send_notification"):
            dist = approve_dist_create_request(req, actor=self.owner)
        self.assertIsNotNone(dist)
        self.assertEqual(dist.package_family_name, "WP.Client_8wekyb3d8bbwe")
        self.assertEqual(list(dist.dependencies.values_list("pk", flat=True)), [self.dep_dist.pk])

        # download page renders dist anchor, pfn, and dependency link
        dl_page = self.client.get(reverse("download") + f"?id={self.app.pk}")
        self.assertEqual(dl_page.status_code, 200)
        self.assertContains(dl_page, f'id="dist-{dist.pk}"')
        self.assertContains(dl_page, "WP.Client_8wekyb3d8bbwe")
        self.assertContains(dl_page, "Microsoft.VCLibs.140.00")
        self.assertContains(dl_page, f"#dist-{self.dep_dist.pk}")

        # editing wp build updates pfn, clears deps, and records changes in diff table
        edit_url = reverse("distribution_edit", kwargs={"dist_pk": dist.pk})
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "Microsoft.VCLibs.140.00")

        edit_post = self.client.post(
            edit_url,
            {
                "version": "1.2.1",
                "platforms": [self.wp81.pk],
                "url": "https://example.test/wp121.appxbundle",
                "lunabox_type": "file",
                "package_family_name": "WP.ClientEdited_8wekyb3d8bbwe",
                "dependencies": [],
            },
        )
        self.assertEqual(edit_post.status_code, 302)
        edit_req = DistributionEditRequests.objects.get(target_distribution=dist)
        diff_labels = {row["label"]: row for row in comparison_rows(edit_req)}
        self.assertIn("WP.Client_8wekyb3d8bbwe", str(diff_labels.values()))
        self.assertIn("WP.ClientEdited_8wekyb3d8bbwe", str(diff_labels.values()))

        with patch("apps.marketplace.services.moderation.send_notification"):
            updated = approve_dist_edit_request(edit_req, actor=self.owner)
        self.assertEqual(updated.package_family_name, "WP.ClientEdited_8wekyb3d8bbwe")
        self.assertEqual(updated.dependencies.count(), 0)

    def test_selected_dependencies_json_escapes_script_breakout(self):
        xss_app = Application.objects.create(
            user=self.other,
            title='Bad </script><script>alert(1)</script> App',
            description="XSS title test",
        )
        xss_app.platforms.add(self.wp10)
        xss_dist = Distribution.objects.create(
            app=xss_app,
            platform=self.wp10,
            version="1.0",
            url="https://example.test/xss.appx",
            package_family_name="Bad.App_8wekyb3d8bbwe",
        )
        xss_dist.platforms.add(self.wp10)
        form = DistributionCreateForm(
            app=self.app,
            initial={"dependencies": [xss_dist.pk]},
        )
        serialized = form.get_selected_dependencies_json()
        self.assertNotIn("</script>", serialized)
        self.assertIn("\\u003c/script\\u003e", serialized)

    def test_selected_dependencies_json_guards_bigint_and_limit(self):
        # oversized integers must not raise postgresql bigint DataError during form re-render
        form = DistributionCreateForm(
            app=self.app,
            data={
                "version": "1.0",
                "platforms": [self.wp10.pk],
                "url": "https://example.test/wp.appx",
                "lunabox_type": "file",
                "package_family_name": "",
                "dependencies": ["9" * 40, str(self.dep_dist.pk)],
            },
        )
        self.assertFalse(form.is_valid())
        serialized = form.get_selected_dependencies_json()
        self.assertIn(f'"id": {self.dep_dist.pk}', serialized)

        only_huge = DistributionCreateForm(
            app=self.app,
            data={"dependencies": ["9" * 40]},
        )
        self.assertEqual(only_huge.get_selected_dependencies_json(), "[]")

        # valid ids above MAX_DISTRIBUTION_DEPENDENCIES are truncated cleanly
        extra_ids = [str(i) for i in range(100000, 100025)] + [str(self.dep_dist.pk)]
        capped_form = DistributionCreateForm(
            app=self.app,
            data={
                "version": "1.0",
                "platforms": [self.wp10.pk],
                "url": "https://example.test/wp.appx",
                "lunabox_type": "file",
                "package_family_name": "",
                "dependencies": extra_ids,
            },
        )
        self.assertEqual(capped_form.get_selected_dependencies_json(), "[]")

    def test_resolve_rejects_post_and_filters_cycles_in_app_picker(self):
        self.assertEqual(self.client.post(self.resolve_url, {"q": str(self.dep_dist.pk)}).status_code, 405)

        # huge exclude_dist_id is ignored instead of raising bigint error
        res = self.client.get(self.resolve_url, {"q": str(self.dep_dist.pk), "exclude_dist_id": "9" * 40})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["valid"])

        # app picker omits builds that would create a cycle with exclude_dist_id
        dist_b = Distribution.objects.create(
            app=self.app,
            platform=self.wp10,
            version="2.0",
            url="https://example.test/b.appx",
            package_family_name="WP.ClientB_8wekyb3d8bbwe",
        )
        self.dep_dist.dependencies.add(dist_b)
        self.addCleanup(lambda: self.dep_dist.dependencies.remove(dist_b))
        picker_res = self.client.get(
            self.resolve_url,
            {"q": f"/app.php?id={self.dep_app.pk}", "exclude_dist_id": str(dist_b.pk)},
        )
        self.assertEqual(picker_res.status_code, 200)
        self.assertFalse(picker_res.json()["valid"])

    @override_settings(ROOT_URLCONF="lunastore.urls_private")
    def test_admin_preview_with_dependencies_works_under_urls_private(self):
        from apps.marketplace.admin_preview import build_dist_request_preview
        from apps.marketplace.services.distribution_metadata import serialize_dependency_preview

        req = DistributionCreateRequests.objects.create(
            app=self.app,
            user=self.owner,
            platform=self.wp10,
            version="1.5.0",
            url="https://example.test/wp15.appx",
            package_family_name="WP.Client_8wekyb3d8bbwe",
        )
        req.platforms.add(self.wp10)
        req.dependencies.add(self.dep_dist)

        direct_dep = serialize_dependency_preview(self.dep_dist)
        self.assertEqual(direct_dep["url"], f"/download.php?id={self.dep_app.pk}#dist-{self.dep_dist.pk}")

        request = RequestFactory().get("/admin/marketplace/distributioncreaterequests/1/change/")
        preview = build_dist_request_preview(request, req)
        dist_preview = preview["panes"][0]["distributions"][0]
        self.assertEqual(dist_preview["package_family_name"], "WP.Client_8wekyb3d8bbwe")
        self.assertEqual(
            dist_preview["dependencies"][0]["url"],
            f"/download.php?id={self.dep_app.pk}#dist-{self.dep_dist.pk}",
        )

    def test_distribution_suggest_deps_matches_pfn_prefix_title_and_arch(self):
        suggest_url = reverse("distribution_suggest_deps")
        self.assertEqual(self.client.post(suggest_url, {"dep": "Microsoft.VCLibs.140.00"}).status_code, 405)

        # exact pfn match with architecture sorting preference (arm before x86)
        xaml_app = Application.objects.create(
            user=self.other,
            title="Microsoft UI XAML 2.4",
            description="UI runtime",
        )
        xaml_app.platforms.add(self.wp10)
        xaml_x86 = Distribution.objects.create(
            app=xaml_app,
            platform=self.wp10,
            version="2.4.1-x86",
            url="https://example.test/xaml_x86.appx",
            package_family_name="Microsoft.UI.Xaml.2.4_8wekyb3d8bbwe",
        )
        xaml_arm = Distribution.objects.create(
            app=xaml_app,
            platform=self.wp10,
            version="2.4.1-ARM",
            url="https://example.test/xaml_arm.appx",
            package_family_name="Microsoft.UI.Xaml.2.4_8wekyb3d8bbwe",
        )
        xaml_other_pub = Distribution.objects.create(
            app=xaml_app,
            platform=self.wp10,
            version="2.4.1-ARM",
            url="https://example.test/xaml_fork.appx",
            package_family_name="Microsoft.UI.Xaml.2.4_t4vj0pshhgkwm",
        )
        # non-downloadable build must never be suggested
        Distribution.objects.create(
            app=xaml_app,
            platform=self.wp10,
            version="2.4.9-ARM",
            url="",
            cdn_file_id=None,
            package_family_name="Microsoft.UI.Xaml.2.4_8wekyb3d8bbwe",
        )

        # title fallback match when no pfn is filled yet
        title_app = Application.objects.create(
            user=self.other,
            title="Microsoft.NET.Native.Runtime.1.7",
            description="NET Native runtime",
        )
        title_app.platforms.add(self.wp10)
        title_dist = Distribution.objects.create(
            app=title_app,
            platform=self.wp10,
            version="1.7.0",
            url="https://example.test/netnative.appx",
        )

        # prefix match without publisher
        prefix_res = self.client.get(
            suggest_url,
            {
                "dep": [
                    "Microsoft.UI.Xaml.2.4_8wekyb3d8bbwe",
                    "Microsoft.VCLibs.140.00",
                    "Microsoft.NET.Native.Runtime.1.7",
                    "Secret.Runtime_8wekyb3d8bbwe",
                    "DMCA.App_8wekyb3d8bbwe",
                    "Missing.Dep",
                ],
                "arch": "arm",
            },
        )
        self.assertEqual(prefix_res.status_code, 200)
        payload = prefix_res.json()
        self.assertTrue(payload["valid"])
        by_name = {item["name"]: item for item in payload["suggestions"]}

        # exact pfn excludes other publisher and prefers arm over x86
        xaml_ids = [m["id"] for m in by_name["Microsoft.UI.Xaml.2.4"]["matches"]]
        self.assertEqual(xaml_ids, [xaml_arm.pk, xaml_x86.pk])
        self.assertNotIn(xaml_other_pub.pk, xaml_ids)

        # prefix match finds vclibs without publisher suffix
        self.assertEqual(
            [m["id"] for m in by_name["Microsoft.VCLibs.140.00"]["matches"]],
            [self.dep_dist.pk],
        )

        # title fallback finds net native runtime with empty pfn
        self.assertEqual(
            [m["id"] for m in by_name["Microsoft.NET.Native.Runtime.1.7"]["matches"]],
            [title_dist.pk],
        )

        # private, dmca, and missing entries return empty matches
        self.assertEqual(by_name["Secret.Runtime"]["matches"], [])
        self.assertEqual(by_name["DMCA.App"]["matches"], [])
        self.assertEqual(by_name["Missing.Dep"]["matches"], [])

        # self and cycle exclusion via exclude_dist_id
        self.dep_dist.dependencies.add(xaml_arm)
        self.addCleanup(lambda: self.dep_dist.dependencies.remove(xaml_arm))
        excl_res = self.client.get(
            suggest_url,
            {
                "dep": "Microsoft.VCLibs.140.00_8wekyb3d8bbwe",
                "exclude_dist_id": str(xaml_arm.pk),
            },
        )
        self.assertEqual(excl_res.json()["suggestions"][0]["matches"], [])

        # cap at 20 deps per request
        many_res = self.client.get(suggest_url, {"dep": [f"Fake.Dep.{i}" for i in range(25)]})
        self.assertEqual(len(many_res.json()["suggestions"]), 20)

        # unauthenticated requests redirect to login
        self.client.logout()
        anon_res = self.client.get(suggest_url, {"dep": "Microsoft.VCLibs.140.00"})
        self.assertIn(anon_res.status_code, (302, 401, 403))

        # manage page exposes suggestDepsUrl in DIST_WP_CONFIG
        self.client.force_login(self.owner)
        page_res = self.client.get(self.manage_url)
        self.assertEqual(page_res.status_code, 200)
        self.assertContains(page_res, suggest_url)
        self.assertContains(page_res, "suggestDepsUrl")
