from django.test import TestCase, override_settings
from django.urls import reverse


class HelpCenterViewsTests(TestCase):
    def test_help_center_pages_and_locales(self):
        for url in (reverse("help_center"), f"{reverse('help_center')}?page=donate"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, "help_center.html")

        client_url = f"{reverse('help_center')}?page=client"
        for lang in ("ru", "en", "uk", "be", "kk"):
            with self.subTest(lang=lang):
                response = self.client.get(client_url, HTTP_ACCEPT_LANGUAGE=lang)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "client_download.html")
                self.assertContains(response, "css/client.css")
                self.assertNotContains(response, "PAGE_CLIENT_")

    @override_settings(
        ALLOWED_HOSTS=["testserver", "lunastore.app", "ru.lunastore.app", "evil-lunastore.app", "example.com"],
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
