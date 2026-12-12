from django.test import TestCase
from django.urls import reverse


class HelpCenterViewsTests(TestCase):
    def test_help_center_default_and_donate_pages(self):
        for url in (
            reverse("help_center"),
            f"{reverse('help_center')}?page=donate",
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertTemplateUsed(response, "help_center.html")

    def test_help_center_client_page_renders_with_translations(self):
        url = f"{reverse('help_center')}?page=client"

        response_ru = self.client.get(url, HTTP_ACCEPT_LANGUAGE="ru")
        self.assertEqual(response_ru.status_code, 200)
        self.assertTemplateUsed(response_ru, "client_download.html")
        self.assertContains(response_ru, "css/client.css")
        self.assertContains(response_ru, "Интегрируйте LunaStore в свой Windows")
        self.assertContains(response_ru, "Установить")

        response_en = self.client.get(url, HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response_en.status_code, 200)
        self.assertTemplateUsed(response_en, "client_download.html")
        self.assertContains(response_en, "Integrate LunaStore into your Windows")
        self.assertContains(response_en, "Install")
