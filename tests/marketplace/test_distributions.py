"""Consolidated marketplace distribution tests (Windows Phone, languages, community, platforms)."""
from unittest.mock import patch

import jwt
from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import translation
from django.utils.translation import override
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.marketplace.admin_comparison import comparison_rows
from apps.marketplace.admin_preview import build_dist_request_preview
from apps.marketplace.forms import AppCreateForm, DistributionCreateForm, DistributionEditForm
from apps.marketplace.models import (
    Application,
    Distribution,
    DistributionCreateRequests,
    DistributionEditRequests,
)
from apps.marketplace.services.distribution_metadata import (
    parse_distribution_reference,
    serialize_dependency_preview,
    validate_package_family_name,
)
from apps.marketplace.services.distributions import filter_distributions_for_language
from apps.marketplace.services.moderation import approve_dist_create_request, approve_dist_edit_request
from tests.helpers import (
    LOCALE_TEST_MIDDLEWARE,
    MARKETPLACE_TEST_SETTINGS,
    MarketplaceTestCase,
    make_app,
    make_distribution,
    make_platform,
    make_user,
)


class WindowsPhoneDistributionTests(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("wp_owner", developer=True)
        cls.other = make_user("wp_other", developer=True)
        cls.xp = make_platform("windows_xp", "Windows XP")
        cls.wp10 = make_platform("windows_10_mobile", "Windows 10 Mobile")
        cls.wp81 = make_platform("windows_phone_8_1", "Windows Phone 8.1")

        cls.app = make_app(cls.owner, "WP Client", "Windows Phone test app", platforms=(cls.xp, cls.wp10, cls.wp81))
        cls.dep_app = make_app(cls.other, "Microsoft.VCLibs.140.00", "Runtime dependency", platforms=(cls.wp10,))
        cls.dep_dist = make_distribution(
            cls.dep_app, cls.wp10, version="14.0.30704.0", url="https://example.test/vclibs.appx",
            package_family_name="Microsoft.VCLibs.140.00_8wekyb3d8bbwe", add_m2m=True,
        )
        cls.private_app = make_app(cls.other, "Secret Runtime", "Private app", is_private=True, platforms=(cls.wp10,))
        cls.private_dist = make_distribution(
            cls.private_app, cls.wp10, url="https://example.test/secret.appx",
            package_family_name="Secret.Runtime_8wekyb3d8bbwe", add_m2m=True,
        )
        cls.dmca_app = make_app(cls.other, "DMCA App", "DMCA blocked", is_under_dmca=True, platforms=(cls.wp10,))
        cls.dmca_dist = make_distribution(
            cls.dmca_app, cls.wp10, url="https://example.test/dmca.appx",
            package_family_name="DMCA.App_8wekyb3d8bbwe", add_m2m=True,
        )

    def setUp(self):
        super().setUp()
        self.client.force_login(self.owner)
        self.manage_url = reverse("manage_distributions") + f"?id={self.app.pk}"
        self.resolve_url = reverse("distribution_resolve")

    def _create_cycle_dist(self):
        dist_b = make_distribution(
            self.app, self.wp10, version="2.0", url="https://example.test/b.appx",
            package_family_name="WP.ClientB_8wekyb3d8bbwe",
        )
        self.dep_dist.dependencies.add(dist_b)
        self.addCleanup(lambda: self.dep_dist.dependencies.remove(dist_b))
        return dist_b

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
                self.assertEqual(validate_package_family_name(raw), expected)

        invalid_cases = (
            "", "no_underscore_invalid", "Microsoft.Calculator_short",
            "Microsoft.Calculator_8wekyb3d8bbwi", "Microsoft.Calculator_8wekyb3d8bbwl",
            "Microsoft.Calculator_8wekyb3d8bbwo", "Microsoft.Calculator_8wekyb3d8bbwu",
            "ab_8wekyb3d8bbwe", "Bad..Name_8wekyb3d8bbwe", "CON.App_8wekyb3d8bbwe",
            "App With Spaces_8wekyb3d8bbwe", "4b30d148-cd43-4f42-b9dd-4450b049ffcz",
            "{4b30d148-cd43-4f42-b9dd-4450b049ffcb", "4b30d148-cd43-4f42-b9dd-4450b049ffcb}",
        )
        for value in invalid_cases:
            with self.subTest(value=value), self.assertRaises(ValidationError):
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

        for raw in ("", "https://evil.example/get_dist_file/42/", "javascript:alert(1)", "https://lunastore.app/index.php", "0"):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                parse_distribution_reference(raw, allowed_hosts=hosts)

    def test_distribution_resolve_endpoint_checks_visibility_and_cycles(self):
        res = self.client.get(
            self.resolve_url, {"q": f"https://lunastore.app/download.php?id={self.dep_app.pk}#dist-{self.dep_dist.pk}"},
        )
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["valid"])
        self.assertEqual(data["kind"], "distribution")
        self.assertEqual(data["distribution"]["id"], self.dep_dist.pk)
        self.assertEqual(data["distribution"]["package_family_name"], "Microsoft.VCLibs.140.00_8wekyb3d8bbwe")

        app_res = self.client.get(self.resolve_url, {"q": f"/app.php?id={self.dep_app.pk}"})
        self.assertEqual(app_res.status_code, 200)
        app_data = app_res.json()
        self.assertTrue(app_data["valid"])
        self.assertEqual(app_data["kind"], "app")
        self.assertEqual(app_data["distributions"][0]["id"], self.dep_dist.pk)

        for hidden_dist in (self.private_dist, self.dmca_dist):
            hidden_res = self.client.get(self.resolve_url, {"q": f"/get_dist_file/{hidden_dist.pk}/"})
            self.assertEqual(hidden_res.status_code, 200)
            self.assertFalse(hidden_res.json()["valid"])

        self.assertFalse(self.client.get(
            self.resolve_url, {"q": str(self.dep_dist.pk), "exclude_dist_id": str(self.dep_dist.pk)},
        ).json()["valid"])

        dist_b = self._create_cycle_dist()
        self.assertFalse(self.client.get(
            self.resolve_url, {"q": str(self.dep_dist.pk), "exclude_dist_id": str(dist_b.pk)},
        ).json()["valid"])

    def test_wp_requires_pfn_while_non_wp_clears_wp_fields(self):
        missing_pfn = self.client.post(
            self.manage_url,
            {
                "version": "1.0", "platforms": [self.wp10.pk], "url": "https://example.test/wp.appx",
                "lunabox_type": "file", "package_family_name": "",
            },
        )
        self.assertEqual(missing_pfn.status_code, 200)
        self.assertTrue(missing_pfn.context["form"].errors.get("package_family_name"))
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())

        non_wp = self.client.post(
            self.manage_url,
            {
                "version": "1.0-xp", "platforms": [self.xp.pk], "url": "https://example.test/xp.zip",
                "lunabox_type": "file", "package_family_name": "Should.BeCleared_8wekyb3d8bbwe",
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
                "version": "1.2.0", "platforms": [self.wp10.pk], "url": "https://example.test/wp12.appxbundle",
                "lunabox_type": "file", "package_family_name": "WP.Client_8wekyb3d8bbwe",
                "dependencies": [self.dep_dist.pk], "changelog_ru": "Первый билд WP",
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

        dl_page = self.client.get(reverse("download") + f"?id={self.app.pk}")
        self.assertEqual(dl_page.status_code, 200)
        self.assertContains(dl_page, f'id="dist-{dist.pk}"')
        self.assertContains(dl_page, "WP.Client_8wekyb3d8bbwe")
        self.assertContains(dl_page, "Microsoft.VCLibs.140.00")
        self.assertContains(dl_page, f"#dist-{self.dep_dist.pk}")

        edit_url = reverse("distribution_edit", kwargs={"dist_pk": dist.pk})
        edit_get = self.client.get(edit_url)
        self.assertEqual(edit_get.status_code, 200)
        self.assertContains(edit_get, "Microsoft.VCLibs.140.00")

        edit_post = self.client.post(
            edit_url,
            {
                "version": "1.2.1", "platforms": [self.wp81.pk], "url": "https://example.test/wp121.appxbundle",
                "lunabox_type": "file", "package_family_name": "WP.ClientEdited_8wekyb3d8bbwe", "dependencies": [],
            },
        )
        self.assertEqual(edit_post.status_code, 302)
        edit_req = DistributionEditRequests.objects.get(target_distribution=dist)
        diff_values = str({row["label"]: row for row in comparison_rows(edit_req)}.values())
        self.assertIn("WP.Client_8wekyb3d8bbwe", diff_values)
        self.assertIn("WP.ClientEdited_8wekyb3d8bbwe", diff_values)

        with patch("apps.marketplace.services.moderation.send_notification"):
            updated = approve_dist_edit_request(edit_req, actor=self.owner)
        self.assertEqual(updated.package_family_name, "WP.ClientEdited_8wekyb3d8bbwe")
        self.assertEqual(updated.dependencies.count(), 0)

    def test_selected_dependencies_json_escapes_script_breakout(self):
        xss_app = make_app(self.other, 'Bad </script><script>alert(1)</script> App', "XSS title test", platforms=(self.wp10,))
        xss_dist = make_distribution(
            xss_app, self.wp10, url="https://example.test/xss.appx",
            package_family_name="Bad.App_8wekyb3d8bbwe", add_m2m=True,
        )
        form = DistributionCreateForm(app=self.app, initial={"dependencies": [xss_dist.pk]})
        serialized = form.get_selected_dependencies_json()
        self.assertNotIn("</script>", serialized)
        self.assertIn("\\u003c/script\\u003e", serialized)

    def test_selected_dependencies_json_guards_bigint_and_limit(self):
        form = DistributionCreateForm(
            app=self.app,
            data={
                "version": "1.0", "platforms": [self.wp10.pk], "url": "https://example.test/wp.appx",
                "lunabox_type": "file", "package_family_name": "",
                "dependencies": ["9" * 40, str(self.dep_dist.pk)],
            },
        )
        self.assertFalse(form.is_valid())
        self.assertIn(f'"id": {self.dep_dist.pk}', form.get_selected_dependencies_json())
        self.assertEqual(DistributionCreateForm(app=self.app, data={"dependencies": ["9" * 40]}).get_selected_dependencies_json(), "[]")

        extra_ids = [str(i) for i in range(100000, 100025)] + [str(self.dep_dist.pk)]
        capped_form = DistributionCreateForm(
            app=self.app,
            data={
                "version": "1.0", "platforms": [self.wp10.pk], "url": "https://example.test/wp.appx",
                "lunabox_type": "file", "package_family_name": "", "dependencies": extra_ids,
            },
        )
        self.assertEqual(capped_form.get_selected_dependencies_json(), "[]")

    def test_resolve_rejects_post_and_filters_cycles_in_app_picker(self):
        self.assertEqual(self.client.post(self.resolve_url, {"q": str(self.dep_dist.pk)}).status_code, 405)
        res = self.client.get(self.resolve_url, {"q": str(self.dep_dist.pk), "exclude_dist_id": "9" * 40})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["valid"])

        dist_b = self._create_cycle_dist()
        picker_res = self.client.get(self.resolve_url, {"q": f"/app.php?id={self.dep_app.pk}", "exclude_dist_id": str(dist_b.pk)})
        self.assertEqual(picker_res.status_code, 200)
        self.assertFalse(picker_res.json()["valid"])

    @override_settings(ROOT_URLCONF="lunastore.urls_private")
    def test_admin_preview_with_dependencies_works_under_urls_private(self):
        req = DistributionCreateRequests.objects.create(
            app=self.app, user=self.owner, platform=self.wp10, version="1.5.0",
            url="https://example.test/wp15.appx", package_family_name="WP.Client_8wekyb3d8bbwe",
        )
        req.platforms.add(self.wp10)
        req.dependencies.add(self.dep_dist)

        expected_url = f"/download.php?id={self.dep_app.pk}#dist-{self.dep_dist.pk}"
        self.assertEqual(serialize_dependency_preview(self.dep_dist)["url"], expected_url)

        request = RequestFactory().get("/admin/marketplace/distributioncreaterequests/1/change/")
        dist_preview = build_dist_request_preview(request, req)["panes"][0]["distributions"][0]
        self.assertEqual(dist_preview["package_family_name"], "WP.Client_8wekyb3d8bbwe")
        self.assertEqual(dist_preview["dependencies"][0]["url"], expected_url)

    def test_distribution_suggest_deps_matches_pfn_prefix_title_and_arch(self):
        suggest_url = reverse("distribution_suggest_deps")
        self.assertEqual(self.client.post(suggest_url, {"dep": "Microsoft.VCLibs.140.00"}).status_code, 405)

        xaml_app = make_app(self.other, "Microsoft UI XAML 2.4", "UI runtime", platforms=(self.wp10,))
        xaml_x86 = make_distribution(
            xaml_app, self.wp10, version="2.4.1-x86", url="https://example.test/xaml_x86.appx",
            package_family_name="Microsoft.UI.Xaml.2.4_8wekyb3d8bbwe",
        )
        xaml_arm = make_distribution(
            xaml_app, self.wp10, version="2.4.1-ARM", url="https://example.test/xaml_arm.appx",
            package_family_name="Microsoft.UI.Xaml.2.4_8wekyb3d8bbwe",
        )
        xaml_other_pub = make_distribution(
            xaml_app, self.wp10, version="2.4.1-ARM", url="https://example.test/xaml_fork.appx",
            package_family_name="Microsoft.UI.Xaml.2.4_t4vj0pshhgkwm",
        )
        make_distribution(
            xaml_app, self.wp10, version="2.4.9-ARM", url="", cdn_file_id=None,
            package_family_name="Microsoft.UI.Xaml.2.4_8wekyb3d8bbwe",
        )

        title_app = make_app(self.other, "Microsoft.NET.Native.Runtime.1.7", "NET Native runtime", platforms=(self.wp10,))
        title_dist = make_distribution(title_app, self.wp10, version="1.7.0", url="https://example.test/netnative.appx")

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

        xaml_ids = [m["id"] for m in by_name["Microsoft.UI.Xaml.2.4"]["matches"]]
        self.assertEqual(xaml_ids, [xaml_arm.pk, xaml_x86.pk])
        self.assertNotIn(xaml_other_pub.pk, xaml_ids)
        self.assertEqual([m["id"] for m in by_name["Microsoft.VCLibs.140.00"]["matches"]], [self.dep_dist.pk])
        self.assertEqual([m["id"] for m in by_name["Microsoft.NET.Native.Runtime.1.7"]["matches"]], [title_dist.pk])
        for hidden in ("Secret.Runtime", "DMCA.App", "Missing.Dep"):
            self.assertEqual(by_name[hidden]["matches"], [])

        self.dep_dist.dependencies.add(xaml_arm)
        self.addCleanup(lambda: self.dep_dist.dependencies.remove(xaml_arm))
        excl_res = self.client.get(
            suggest_url, {"dep": "Microsoft.VCLibs.140.00_8wekyb3d8bbwe", "exclude_dist_id": str(xaml_arm.pk)},
        )
        self.assertEqual(excl_res.json()["suggestions"][0]["matches"], [])

        many_res = self.client.get(suggest_url, {"dep": [f"Fake.Dep.{i}" for i in range(25)]})
        self.assertEqual(len(many_res.json()["suggestions"]), 20)

        self.client.logout()
        self.assertIn(self.client.get(suggest_url, {"dep": "Microsoft.VCLibs.140.00"}).status_code, (302, 401, 403))

        self.client.force_login(self.owner)
        page_res = self.client.get(self.manage_url)
        self.assertEqual(page_res.status_code, 200)
        self.assertContains(page_res, suggest_url)
        self.assertContains(page_res, "suggestDepsUrl")

    def test_platform_form_defaults_and_distribution_validation(self):
        self.assertIn(self.xp.pk, AppCreateForm().initial["platforms"])
        vista = make_platform("windows_vista", "Windows Vista")
        self.assertIn(vista, AppCreateForm(data={}).fields["platforms"].queryset)

        xp_only_app = make_app(self.owner, "XP Only", "Tool", platforms=(self.xp,))
        form = DistributionCreateForm(user=self.owner, app=xp_only_app)
        self.assertEqual(list(form.fields["platforms"].queryset), [self.xp])
        self.assertTrue(form.fields["platforms"].widget.allow_multiple_selected)

        with self.assertRaises(ValidationError):
            Distribution(app=xp_only_app, platform=self.wp10, version="1", changelog="test").clean()


@override_settings(**{**MARKETPLACE_TEST_SETTINGS, "MIDDLEWARE": LOCALE_TEST_MIDDLEWARE})
class DistributionLanguageTests(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("lang_owner", developer=True)
        cls.xp = make_platform("windows_xp", "Windows XP")
        cls.app = make_app(cls.owner, "MultiLang App", "Test app with localized distributions", platforms=(cls.xp,))
        cls.dist_all = make_distribution(cls.app, cls.xp, "1.0-all", "https://example.test/all.exe", language="all", add_m2m=True)
        cls.dist_ru = make_distribution(cls.app, cls.xp, "1.0-ru", "https://example.test/ru.exe", language="ru", add_m2m=True)
        cls.dist_en = make_distribution(
            cls.app, cls.xp, "1.0-en", "https://example.test/en.exe", language="en", is_default=True, add_m2m=True,
        )
        cls.dist_uk = make_distribution(cls.app, cls.xp, "1.0-uk", "https://example.test/uk.exe", language="uk", add_m2m=True)

    def test_filter_distributions_modes(self):
        all_dists = list(self.app.distributions.all())
        cases = (
            ("ru", False, {"1.0-all", "1.0-ru"}, 2, False, True),
            ("be", False, {"1.0-all", "1.0-en"}, 2, True, True),
            ("ru", True, {"1.0-all", "1.0-ru", "1.0-en", "1.0-uk"}, 0, False, True),
        )
        for active_lang, show_all, expected_versions, hidden, used_default, has_variants in cases:
            with self.subTest(active_lang=active_lang, show_all=show_all):
                result = filter_distributions_for_language(all_dists, active_lang=active_lang, show_all=show_all)
                self.assertEqual({d.version for d in result.distributions}, expected_versions)
                self.assertEqual(result.hidden_count, hidden)
                self.assertEqual(result.used_default_fallback, used_default)
                self.assertEqual(result.has_language_variants, has_variants)

    def test_filter_distributions_fallback_to_all_when_no_default_or_universal(self):
        app2 = make_app(self.owner, "OnlyLang App", "desc", platforms=(self.xp,))
        make_distribution(app2, self.xp, "2.0-ru", "https://example.test/2ru.exe", language="ru")
        make_distribution(app2, self.xp, "2.0-en", "https://example.test/2en.exe", language="en")
        result = filter_distributions_for_language(app2.distributions.all(), active_lang="kk")
        self.assertEqual({d.version for d in result.distributions}, {"2.0-ru", "2.0-en"})
        self.assertFalse(result.used_default_fallback)
        self.assertEqual(result.hidden_count, 0)

    def test_all_language_clears_is_default_in_model_and_form(self):
        dist = Distribution(
            app=self.app, platform=self.xp, version="3.0-all", url="https://example.test/3all.exe",
            changelog="test", language="all", is_default=True,
        )
        dist._cleaned_platforms = [self.xp]
        dist.full_clean()
        self.assertFalse(dist.is_default)

        form = DistributionCreateForm(
            data={
                "version": "3.1-all", "platforms": [self.xp.pk], "url": "https://example.test/31all.exe",
                "language": "all", "is_default": "on", "lunabox_type": "file", "changelog_ru": "test",
            },
            user=self.owner, app=self.app,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data["is_default"])

    def test_moderation_approval_copies_language_and_default(self):
        req = DistributionCreateRequests.objects.create(
            app=self.app, user=self.owner, platform=self.xp, version="4.0-kk",
            url="https://example.test/4kk.exe", virustotal_url="https://virustotal.com/gui/file/abc",
            language="kk", is_default=True, changelog_ru="Kazakh build",
        )
        req.platforms.add(self.xp)
        created = approve_dist_create_request(req, actor=self.owner)
        self.assertIsNotNone(created)
        self.assertEqual(created.language, "kk")
        self.assertTrue(created.is_default)

        edit_req = DistributionEditRequests.objects.create(
            app=self.app, target_distribution=created, user=self.owner, platform=self.xp, version="4.0-all",
            url="https://example.test/4all.exe", language="all", is_default=True, changelog_ru="Updated to universal",
        )
        edit_req.platforms.add(self.xp)
        updated = approve_dist_edit_request(edit_req, actor=self.owner)
        self.assertIsNotNone(updated)
        self.assertEqual(updated.language, "all")
        self.assertFalse(updated.is_default)

        edit_form = DistributionEditForm(user=self.owner, target_dist=self.dist_en)
        self.assertEqual(edit_form.initial["language"], "en")
        self.assertTrue(edit_form.initial["is_default"])

    def test_download_list_filters_and_toggles_languages(self):
        url = reverse("download")
        with translation.override("ru"):
            resp = self.client.get(f"{url}?id={self.app.pk}")
            resp_all = self.client.get(f"{url}?id={self.app.pk}&lang=all")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual({row["version"] for row in resp.context["distributions"]}, {"1.0-all", "1.0-ru"})
        self.assertEqual(resp.context["hidden_languages_count"], 2)
        self.assertContains(resp, "lang=all")

        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(len(resp_all.context["distributions"]), 4)
        self.assertTrue(resp_all.context["show_all_languages"])

    def test_download_list_preserves_lang_all_in_sort_and_pagination(self):
        for idx in range(12):
            make_distribution(self.app, self.xp, f"9.{idx:02d}-en", f"https://example.test/9_{idx}.exe", language="en", add_m2m=True)
        resp = self.client.get(f"{reverse('download')}?id={self.app.pk}&lang=all")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("lang=all", resp.context["sort_links"]["version"])
        self.assertContains(resp, "lang=all&page=2")

    @override_settings(ROOT_URLCONF="lunastore.urls_api")
    def test_v3_api_exposes_and_filters_language_while_v2_does_not(self):
        api_client = APIClient()
        v3_resp = api_client.get(f"/v3/apps/{self.app.pk}/distributions/?language=ru")
        self.assertEqual(v3_resp.status_code, 200)
        results = v3_resp.data["results"]
        self.assertEqual({item["version"] for item in results}, {"1.0-all", "1.0-ru"})
        ru_item = next(item for item in results if item["version"] == "1.0-ru")
        self.assertEqual(ru_item["language"], "ru")
        self.assertFalse(ru_item["is_default"])

        v3_all = api_client.get(f"/v3/apps/{self.app.pk}/distributions/?language=all")
        self.assertEqual(v3_all.status_code, 200)
        self.assertEqual(len(v3_all.data["results"]), 4)

        v2_resp = api_client.get(f"/v2/distribution/{self.dist_en.pk}/")
        self.assertEqual(v2_resp.status_code, 200)
        self.assertNotIn("language", v2_resp.data)
        self.assertNotIn("is_default", v2_resp.data)


@override_settings(
    **{
        **MARKETPLACE_TEST_SETTINGS,
        "LUNASPIRE_SECRET_KEY": "community-distribution-test-secret",
        "LUNASPIRE_URL": "//spire.example.test",
    }
)
class CommunityDistributionTests(MarketplaceTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = make_user("owner", developer=True)
        cls.developer = make_user("contributor", developer=True)
        cls.regular = make_user("regular")
        cls.staff = make_user("staff", is_staff=True)
        cls.superuser = make_user("superuser", is_superuser=True)
        cls.platform = make_platform("windows_xp", "Windows XP")
        cls.app = make_app(
            cls.owner, "Community app", "Test application",
            allow_community_distributions=True, platforms=(cls.platform,),
        )

    def setUp(self):
        super().setUp()
        self.client.force_login(self.developer)
        self.create_url = reverse("distribution_create", kwargs={"app_id": self.app.pk})
        self.token_url = reverse("web-private-upload-token")
        self.download_url = reverse("download") + f"?id={self.app.pk}"
        self.data = {
            "version": "1.0", "url": "https://example.test/app.zip", "lunabox_type": "file",
            "platform": self.platform.pk,
        }

    def upload_data(self, payload):
        return {
            **self.data, "url": "", "virustotal_url": "https://www.virustotal.com/gui/file/test-hash",
            "cdn_confirm_token": jwt.encode(payload, settings.LUNASPIRE_SECRET_KEY, algorithm="HS256"),
        }

    def confirmation(self, app_id=None):
        response = self.client.get(self.token_url, {"app_id": app_id or self.app.pk})
        upload = jwt.decode(response.json()["upload_token"], settings.LUNASPIRE_SECRET_KEY, algorithms=["HS256"])
        return {"type": "cdn-confirm", "file_id": 123, "guard": upload["guard"], "exp": upload["exp"]}

    def test_upload_configuration_across_create_edit_and_manage(self):
        response = self.client.get(self.create_url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["get_token_url"], self.token_url)
        self.assertEqual(response.context["cdn_upload_url"], "//spire.example.test/cdn/upload")
        self.assertContains(response, f'href="{self.download_url}"')

        distribution = make_distribution(self.app, self.platform, url=self.data["url"])
        self.client.force_login(self.owner)
        for url in (
            reverse("distribution_edit", kwargs={"dist_pk": distribution.pk}),
            reverse("manage_distributions") + f"?id={self.app.pk}",
        ):
            with self.subTest(url=url):
                resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.context["get_token_url"], self.token_url)
                self.assertEqual(resp.context["cdn_upload_url"], "//spire.example.test/cdn/upload")

    def test_owner_is_redirected_to_distribution_management(self):
        self.client.force_login(self.owner)
        self.assertRedirects(
            self.client.get(self.create_url),
            reverse("manage_distributions") + f"?id={self.app.pk}",
            fetch_redirect_response=False,
        )

    def test_developer_can_submit_external_distribution_for_moderation(self):
        self.assertRedirects(self.client.post(self.create_url, self.data), self.download_url)
        req = DistributionCreateRequests.objects.get(app=self.app)
        self.assertEqual(req.user, self.developer)
        self.assertEqual(req.status, "pending")
        self.assertFalse(Distribution.objects.filter(app=self.app).exists())

    def test_multiple_platforms_survive_submission_and_approval(self):
        vista = make_platform("windows_vista", "Windows Vista")
        self.app.platforms.add(vista)
        data = {**self.data, "platforms": [self.platform.pk, vista.pk]}
        self.assertRedirects(self.client.post(self.create_url, data), self.download_url)
        req = DistributionCreateRequests.objects.get(app=self.app)
        self.assertEqual(set(req.platforms.values_list("pk", flat=True)), {self.platform.pk, vista.pk})
        with patch("apps.marketplace.services.moderation.send_notification"):
            distribution = approve_dist_create_request(req, actor=self.owner)
        self.assertIsNotNone(distribution)
        self.assertEqual(set(distribution.platforms.values_list("pk", flat=True)), {self.platform.pk, vista.pk})
        response = self.client.get(self.download_url)
        self.assertContains(response, "Windows XP")
        self.assertContains(response, "Windows Vista")

        self.client.force_login(self.owner)
        edit_url = reverse("distribution_edit", kwargs={"dist_pk": distribution.pk})
        self.assertEqual(set(self.client.get(edit_url).context["form"].initial["platforms"]), {self.platform.pk, vista.pk})
        self.assertEqual(self.client.post(edit_url, {**data, "version": "2.0"}).status_code, 302)
        edit = DistributionEditRequests.objects.get(target_distribution=distribution)
        with patch("apps.marketplace.services.moderation.send_notification"):
            updated = approve_dist_edit_request(edit, actor=self.owner)
        self.assertIsNotNone(updated)
        self.assertEqual(set(updated.platforms.values_list("pk", flat=True)), {self.platform.pk, vista.pk})

    def test_private_app_rejects_get_post_and_upload_token(self):
        self.app.is_private = True
        self.app.save()
        self.assertEqual(self.client.get(self.create_url).status_code, 403)
        self.assertEqual(self.client.post(self.create_url, self.data).status_code, 403)
        self.assertEqual(self.client.get(self.token_url, {"app_id": self.app.pk}).status_code, 403)
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())

    def test_disabled_community_distributions_reject_get_post_and_token(self):
        self.app.allow_community_distributions = False
        self.app.save()
        with override("ru"):
            response = self.client.get(self.create_url)
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, "COMMUNITY_DISTRIBUTIONS_ARE_NOT_ALLOWED", status_code=403)
        self.assertEqual(self.client.post(self.create_url, self.data).status_code, 403)
        self.assertEqual(self.client.get(self.token_url, {"app_id": self.app.pk}).status_code, 403)
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())

    def test_unauthorized_users_cannot_submit_and_have_no_add_link(self):
        for user in (self.regular, None):
            with self.subTest(user=user):
                if user is None:
                    self.client.logout()
                else:
                    self.client.force_login(user)
                self.assertEqual(self.client.post(self.create_url, self.data).status_code, 302)
                if user is not None:
                    self.assertEqual(self.client.get(self.token_url, {"app_id": self.app.pk}).status_code, 403)
                self.assertNotContains(self.client.get(self.download_url), f'href="{self.create_url}"')
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())

    def test_developer_has_add_link_and_receives_upload_token(self):
        self.assertContains(self.client.get(self.download_url), f'href="{self.create_url}"')
        response = self.client.get(self.token_url, {"app_id": self.app.pk})
        self.assertEqual(response.status_code, 200)
        payload = jwt.decode(response.json()["upload_token"], settings.LUNASPIRE_SECRET_KEY, algorithms=["HS256"])
        self.assertEqual(payload["object"], str(self.app.pk))
        self.assertEqual(payload["user"], str(self.developer.pk))
        self.assertEqual(payload["mode"], "private")

    def test_existing_owner_and_staff_upload_permissions_are_preserved(self):
        self.app.is_private = True
        self.app.allow_community_distributions = False
        self.app.save()
        for user in (self.owner, self.staff):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.token_url, {"app_id": self.app.pk}).status_code, 200)

    def test_superuser_can_submit_public_community_distribution(self):
        self.client.force_login(self.superuser)
        self.assertEqual(self.client.get(self.create_url).status_code, 200)
        self.assertEqual(self.client.get(self.token_url, {"app_id": self.app.pk}).status_code, 200)

    @patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info", return_value={"hash": "test-hash"})
    def test_uploaded_file_confirmation_creates_pending_request(self, mock_file_info):
        self.assertRedirects(self.client.post(self.create_url, self.upload_data(self.confirmation())), self.download_url)
        req = DistributionCreateRequests.objects.get(app=self.app)
        self.assertEqual((req.cdn_file_id, req.cdn_hash, req.status), (123, "test-hash", "pending"))
        mock_file_info.assert_called_once_with(123, fields="hash")

    @patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info", return_value={"hash": "test-hash"})
    def test_owner_upload_uses_guard_and_rejects_replay(self, file_info):
        self.client.force_login(self.owner)
        url = reverse("manage_distributions") + f"?id={self.app.pk}"
        data = self.upload_data(self.confirmation())
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(DistributionCreateRequests.objects.filter(app=self.app).count(), 1)
        file_info.assert_called_once()

    @patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info")
    def test_token_for_another_app_cannot_be_attached(self, file_info):
        other_app = make_app(self.developer, "Other app")
        self.assertEqual(self.client.post(self.create_url, self.upload_data(self.confirmation(other_app.pk))).status_code, 200)
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())
        file_info.assert_not_called()

    @patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info")
    def test_confirmation_from_another_user_cannot_be_reused_by_owner(self, file_info):
        payload = self.confirmation()
        self.client.force_login(self.owner)
        url = reverse("manage_distributions") + f"?id={self.app.pk}"
        self.assertEqual(self.client.post(url, self.upload_data(payload)).status_code, 200)
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())
        file_info.assert_not_called()

    @patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info")
    def test_public_media_token_cannot_be_used_as_distribution(self, file_info):
        guard = "public-media-guard"
        cache.set(f"cdn_guard_{self.developer.pk}_{guard}", True)
        payload = {"type": "cdn-confirm", "file_id": 123, "guard": guard}
        self.assertEqual(self.client.post(self.create_url, self.upload_data(payload)).status_code, 200)
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())
        file_info.assert_not_called()

    def test_cdn_validation_holds_no_app_lock_and_rechecks_disabled_access(self):
        data = self.upload_data(self.confirmation())
        with CaptureQueriesContext(connection) as queries:
            def file_info(*args, **kwargs):
                self.assertFalse(any("FOR UPDATE" in query["sql"] for query in queries))
                Application.objects.filter(pk=self.app.pk).update(allow_community_distributions=False)
                return {"hash": "test-hash"}

            with patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info", side_effect=file_info):
                self.assertEqual(self.client.post(self.create_url, data).status_code, 403)
        self.assertFalse(DistributionCreateRequests.objects.filter(app=self.app).exists())

    @patch("apps.core.mixins.CDNTokenValidationMixin.get_cdn_file_info", return_value={"hash": "test-hash"})
    def test_v2_upload_token_is_compatible_with_distribution_confirmation(self, file_info):
        from apps.api.v2.views import UserViewSet

        request = APIRequestFactory().get("/v2/user/getPrivateUploadToken/", {"app_id": self.app.pk})
        force_authenticate(request, user=self.developer)
        response = UserViewSet.as_view({"get": "get_private_upload_token"})(request)
        self.assertEqual(response.status_code, 200)
        upload = jwt.decode(response.data["upload_token"], settings.LUNASPIRE_SECRET_KEY, algorithms=["HS256"])
        payload = {"type": "cdn-confirm", "file_id": 123, "guard": upload["guard"], "exp": upload["exp"]}
        self.assertEqual(self.client.post(self.create_url, self.upload_data(payload)).status_code, 302)
        self.assertEqual(DistributionCreateRequests.objects.get(app=self.app).cdn_file_id, 123)

    def test_v2_regular_user_and_private_app_cannot_get_community_upload_token(self):
        from apps.api.v2.views import UserViewSet

        view = UserViewSet.as_view({"get": "get_private_upload_token"})
        request = APIRequestFactory().get("/v2/user/getPrivateUploadToken/", {"app_id": self.app.pk})
        force_authenticate(request, user=self.regular)
        self.assertEqual(view(request).status_code, 403)
        self.app.is_private = True
        self.app.save()
        request = APIRequestFactory().get("/v2/user/getPrivateUploadToken/", {"app_id": self.app.pk})
        force_authenticate(request, user=self.developer)
        self.assertEqual(view(request).status_code, 403)

    def test_pending_request_author_remains_visible_when_community_uploads_are_disabled(self):
        DistributionCreateRequests.objects.create(
            platform=self.platform, app=self.app, user=self.developer, version="1.0", url=self.data["url"],
        )
        self.app.allow_community_distributions = False
        self.app.save()
        self.client.force_login(self.owner)
        response = self.client.get(reverse("manage_distributions"), {"id": self.app.pk})
        self.assertContains(response, f'href="{reverse("profile")}?id={self.developer.pk}"')
        self.assertContains(response, self.developer.username)
