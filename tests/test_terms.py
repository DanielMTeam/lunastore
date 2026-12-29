from django.test import TestCase, override_settings
from django.urls import reverse

from apps.terms.models import LegalDocument
from tests.helpers import make_user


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

    def test_rules_and_privacy_render_legal_documents_cleanly(self):
        rules_html = "<h2>Правила</h2><ul><li>Пункт 1</li></ul>"
        privacy_html = "<h2>Конфиденциальность</h2><p>Текст политики.</p>"
        LegalDocument.objects.create(doc_type="rules", language="en", content="<h2>English rules</h2>")
        LegalDocument.objects.create(doc_type="privacy", language="ru", content=privacy_html)

        # fallback to en when ru doc is missing, without outer <p>
        rules_response = self.client.get(f"{reverse('help_center')}?page=rules", HTTP_ACCEPT_LANGUAGE="ru")
        self.assertEqual(rules_response.status_code, 200)
        self.assertContains(rules_response, 'class="legal-doc-content"')
        self.assertContains(rules_response, "<h2>English rules</h2>")
        self.assertNotContains(rules_response, "<p><h2>English rules</h2></p>")

        LegalDocument.objects.create(doc_type="rules", language="ru", content=rules_html)
        ru_rules_response = self.client.get(f"{reverse('help_center')}?page=rules", HTTP_ACCEPT_LANGUAGE="ru")
        self.assertContains(ru_rules_response, rules_html)
        self.assertNotContains(ru_rules_response, f"<p>{rules_html}</p>")

        privacy_response = self.client.get(f"{reverse('help_center')}?page=privacy", HTTP_ACCEPT_LANGUAGE="ru")
        self.assertEqual(privacy_response.status_code, 200)
        self.assertContains(privacy_response, 'class="privacy-text legal-doc-content"')
        self.assertContains(privacy_response, privacy_html)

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


@override_settings(ROOT_URLCONF="lunastore.urls_private", ALLOWED_HOSTS=["testserver"])
class LegalDocumentAdminTests(TestCase):
    def setUp(self):
        self.admin_user = make_user(
            "terms_admin",
            password="password123",
            is_staff=True,
            is_superuser=True,
        )
        self.client.force_login(self.admin_user)
        self.doc = LegalDocument.objects.create(
            doc_type="rules",
            language="ru",
            content="<div><h2>Правила</h2><p>Текст</p></div>",
        )

    def test_change_page_renders_html_editor_widget_not_markdown_editor(self):
        url = reverse("admin:terms_legaldocument_change", args=[self.doc.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "data-luna-html-editor")
        self.assertContains(response, "data-luna-visual")
        self.assertContains(response, "data-luna-preview")
        self.assertContains(response, "js/legal_html_editor.js")
        self.assertNotContains(response, "md-toolbar")
        self.assertNotContains(response, "js/markdown_editor.js")

    def test_change_page_saves_updated_html_content(self):
        url = reverse("admin:terms_legaldocument_change", args=[self.doc.pk])
        updated_html = "<h2>Новые правила</h2>\n<ul>\n  <li>Пункт 1</li>\n</ul>"
        response = self.client.post(
            url,
            {
                "doc_type": "rules",
                "language": "ru",
                "content": updated_html,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.content, updated_html)

    def test_site_link_display_for_known_and_custom_doc_types(self):
        from django.contrib import admin

        model_admin = admin.site._registry[LegalDocument]
        for doc_type, expected in (
            ("rules", "/help_center.php?page=rules"),
            ("privacy", "/help_center.php?page=privacy"),
        ):
            with self.subTest(doc_type=doc_type):
                doc = LegalDocument(doc_type=doc_type, language="ru", content="ok")
                rendered = model_admin.site_link(doc)
                self.assertIn(expected, rendered)
                self.assertIn('target="_blank"', rendered)

        donate_doc = LegalDocument(doc_type="donate", language="ru", content="ok")
        self.assertEqual(model_admin.site_link(donate_doc), "—")
