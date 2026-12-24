from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import translation
from django_smart_ratelimit.backends.memory import MemoryBackend
from rest_framework.test import APIClient

from apps.marketplace.forms import DistributionCreateForm, DistributionEditForm
from apps.marketplace.models import (
    Application,
    Distribution,
    DistributionCreateRequests,
    DistributionEditRequests,
    Platform,
)
from apps.marketplace.services.distributions import filter_distributions_for_language
from apps.marketplace.services.moderation import (
    approve_dist_create_request,
    approve_dist_edit_request,
)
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
        "django.middleware.locale.LocaleMiddleware",
        "django.contrib.auth.middleware.AuthenticationMiddleware",
        "django.contrib.messages.middleware.MessageMiddleware",
    ],
)
class DistributionLanguageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create(username="lang_owner", email="lang_owner@example.test")
        group, _ = Group.objects.get_or_create(name="Разработчики")
        cls.owner.groups.add(group)
        cls.xp, _ = Platform.objects.get_or_create(code="windows_xp", defaults={"name": "Windows XP"})

        cls.app = Application.objects.create(
            user=cls.owner,
            title="MultiLang App",
            description="Test app with localized distributions",
        )
        cls.app.platforms.add(cls.xp)

        cls.dist_all = Distribution.objects.create(
            app=cls.app, platform=cls.xp, version="1.0-all", url="https://example.test/all.exe", language="all"
        )
        cls.dist_all.platforms.add(cls.xp)
        cls.dist_ru = Distribution.objects.create(
            app=cls.app, platform=cls.xp, version="1.0-ru", url="https://example.test/ru.exe", language="ru"
        )
        cls.dist_ru.platforms.add(cls.xp)
        cls.dist_en = Distribution.objects.create(
            app=cls.app,
            platform=cls.xp,
            version="1.0-en",
            url="https://example.test/en.exe",
            language="en",
            is_default=True,
        )
        cls.dist_en.platforms.add(cls.xp)
        cls.dist_uk = Distribution.objects.create(
            app=cls.app, platform=cls.xp, version="1.0-uk", url="https://example.test/uk.exe", language="uk"
        )
        cls.dist_uk.platforms.add(cls.xp)

    def setUp(self):
        cache.clear()
        backend = MemoryBackend()
        self.addCleanup(backend.shutdown)
        patcher = patch("django_smart_ratelimit.decorator.get_backend", return_value=backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_filter_distributions_exact_match_and_all(self):
        all_dists = list(self.app.distributions.all())
        result = filter_distributions_for_language(all_dists, active_lang="ru")
        versions = {d.version for d in result.distributions}
        self.assertEqual(versions, {"1.0-all", "1.0-ru"})
        self.assertEqual(result.hidden_count, 2)
        self.assertFalse(result.used_default_fallback)
        self.assertTrue(result.has_language_variants)

    def test_filter_distributions_fallback_to_default(self):
        all_dists = list(self.app.distributions.all())
        result = filter_distributions_for_language(all_dists, active_lang="be")
        versions = {d.version for d in result.distributions}
        self.assertEqual(versions, {"1.0-all", "1.0-en"})
        self.assertTrue(result.used_default_fallback)
        self.assertEqual(result.hidden_count, 2)

    def test_filter_distributions_fallback_to_all_when_no_default_or_universal(self):
        app2 = Application.objects.create(user=self.owner, title="OnlyLang App", description="desc")
        app2.platforms.add(self.xp)
        Distribution.objects.create(
            app=app2, platform=self.xp, version="2.0-ru", url="https://example.test/2ru.exe", language="ru"
        )
        Distribution.objects.create(
            app=app2, platform=self.xp, version="2.0-en", url="https://example.test/2en.exe", language="en"
        )
        result = filter_distributions_for_language(app2.distributions.all(), active_lang="kk")
        self.assertEqual({d.version for d in result.distributions}, {"2.0-ru", "2.0-en"})
        self.assertFalse(result.used_default_fallback)
        self.assertEqual(result.hidden_count, 0)

    def test_filter_distributions_show_all_flag(self):
        result = filter_distributions_for_language(self.app.distributions.all(), active_lang="ru", show_all=True)
        self.assertEqual(len(result.distributions), 4)
        self.assertEqual(result.hidden_count, 0)

    def test_all_language_clears_is_default_in_model_and_form(self):
        dist = Distribution(
            app=self.app,
            platform=self.xp,
            version="3.0-all",
            url="https://example.test/3all.exe",
            changelog="test",
            language="all",
            is_default=True,
        )
        dist._cleaned_platforms = [self.xp]
        dist.full_clean()
        self.assertFalse(dist.is_default)

        form = DistributionCreateForm(
            data={
                "version": "3.1-all",
                "platforms": [self.xp.pk],
                "url": "https://example.test/31all.exe",
                "language": "all",
                "is_default": "on",
                "lunabox_type": "file",
                "changelog_ru": "test",
            },
            user=self.owner,
            app=self.app,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertFalse(form.cleaned_data["is_default"])

    def test_moderation_approval_copies_language_and_default(self):
        req = DistributionCreateRequests.objects.create(
            app=self.app,
            user=self.owner,
            platform=self.xp,
            version="4.0-kk",
            url="https://example.test/4kk.exe",
            virustotal_url="https://virustotal.com/gui/file/abc",
            language="kk",
            is_default=True,
            changelog_ru="Kazakh build",
        )
        req.platforms.add(self.xp)
        created = approve_dist_create_request(req, actor=self.owner)
        self.assertIsNotNone(created)
        self.assertEqual(created.language, "kk")
        self.assertTrue(created.is_default)

        edit_req = DistributionEditRequests.objects.create(
            app=self.app,
            target_distribution=created,
            user=self.owner,
            platform=self.xp,
            version="4.0-all",
            url="https://example.test/4all.exe",
            language="all",
            is_default=True,
            changelog_ru="Updated to universal",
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
        self.assertEqual(resp.status_code, 200)
        versions = {row["version"] for row in resp.context["distributions"]}
        self.assertEqual(versions, {"1.0-all", "1.0-ru"})
        self.assertEqual(resp.context["hidden_languages_count"], 2)
        self.assertContains(resp, "lang=all")

        with translation.override("ru"):
            resp_all = self.client.get(f"{url}?id={self.app.pk}&lang=all")
        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(len(resp_all.context["distributions"]), 4)
        self.assertTrue(resp_all.context["show_all_languages"])

    def test_download_list_preserves_lang_all_in_sort_and_pagination(self):
        for idx in range(12):
            d = Distribution.objects.create(
                app=self.app,
                platform=self.xp,
                version=f"9.{idx:02d}-en",
                url=f"https://example.test/9_{idx}.exe",
                language="en",
            )
            d.platforms.add(self.xp)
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
