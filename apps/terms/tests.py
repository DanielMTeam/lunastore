from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import translation


class HelpCenterViewsTests(TestCase):
    def test_help_center_default_and_donate_pages(self):
        for url in (
            reverse("help_center"),
            f"{reverse('help_center')}?page=donate",
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, "help_center.html")

    def test_help_center_client_page_renders_all_locales(self):
        url = f"{reverse('help_center')}?page=client"
        expected_http = {
            "ru": ("Интегрируйте LunaStore в свой Windows", "Установить", "~3 МБ"),
            "en": ("Integrate LunaStore into your Windows", "Install", "~3 MB"),
            "uk": ("Інтегруйте LunaStore у свій Windows", "Встановити", "~3 МБ"),
            "be": ("Інтэгруйце LunaStore у свой Windows", "Усталяваць", "~3 МБ"),
            "kk": ("LunaStore-ды Windows жүйеңізге біріктіріңіз", "Орнату", "~3 МБ"),
        }

        for lang, (title_text, btn_text, size_text) in expected_http.items():
            with self.subTest(lang=lang):
                response = self.client.get(url, HTTP_ACCEPT_LANGUAGE=lang)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "client_download.html")
                self.assertContains(response, "<title>LunaBox - LunaStore</title>")
                self.assertContains(response, "css/client.css")
                self.assertContains(response, title_text)
                self.assertContains(response, btn_text)
                self.assertContains(response, size_text)
                self.assertNotContains(response, "PAGE_CLIENT_")

        with translation.override("ja"):
            self.assertEqual(translation.gettext("PAGE_CLIENT_PAGETITLE"), "LunaBox")
            self.assertEqual(translation.gettext("PAGE_CLIENT_TITLE"), "LunaStoreをWindowsに統合")
            self.assertEqual(translation.gettext("PAGE_CLIENT_BTN_INSTALL"), "インストール")
            self.assertIn("約3 MB", translation.gettext("PAGE_CLIENT_DISCLAIMER"))

    @override_settings(
        ALLOWED_HOSTS=[
            "testserver",
            "lunastore.app",
            "ru.lunastore.app",
            "evil-lunastore.app",
            "example.com",
        ]
    )
    def test_lunabox_sidebar_button_visibility_by_host_for_guests(self):
        url = f"{reverse('help_center')}?page=client"

        for host in ("lunastore.app", "ru.lunastore.app"):
            with self.subTest(visible_host=host):
                response = self.client.get(url, HTTP_HOST=host)
                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response,
                    '<a class="lunastore" id="active" href="/help_center.php?page=client">LunaBox</a>',
                    html=True,
                )

        for host in ("testserver", "example.com", "evil-lunastore.app"):
            with self.subTest(hidden_host=host):
                response = self.client.get(url, HTTP_HOST=host)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, 'class="lunastore"')
