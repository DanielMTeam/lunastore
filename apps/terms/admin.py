from django import forms
from django.contrib import admin
from django.utils.html import format_html

from apps.core.local import get_current_request
from lunastore.admin_site import LunaAdminSite, LunaModelAdmin

from .models import LegalDocument
from .widgets import LunaHtmlEditorWidget


SITE_DOC_TYPES = ("privacy", "rules")


class LegalDocumentAdminForm(forms.ModelForm):
    class Meta:
        model = LegalDocument
        fields = "__all__"
        widgets = {
            "doc_type": forms.TextInput(attrs={"placeholder": "rules / privacy"}),
            "content": LunaHtmlEditorWidget(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["doc_type"].help_text = (
            "Основные типы на сайте: rules (правила), privacy (политика конфиденциальности)."
        )


@admin.register(LegalDocument)
class LegalDocumentAdmin(LunaModelAdmin):
    form = LegalDocumentAdminForm
    list_display = ("doc_type", "language", "last_updated", "site_link")
    list_filter = ("doc_type", "language")
    search_fields = ("doc_type", "content")
    readonly_fields = ("last_updated", "site_link")

    def get_fields(self, request, obj=None):
        if obj is not None:
            return ("doc_type", "language", "site_link", "last_updated", "content")
        return ("doc_type", "language", "content")

    @admin.display(description="Страница на сайте")
    def site_link(self, obj):
        if obj and obj.doc_type in SITE_DOC_TYPES:
            path = f"/help_center.php?page={obj.doc_type}"
            request = get_current_request()
            url = path
            if request is not None and isinstance(self.admin_site, LunaAdminSite):
                url = self.admin_site._build_main_site_url(request, path)
            return format_html(
                '<a href="{}" target="_blank" rel="noopener noreferrer">Открыть на сайте</a>',
                url,
            )
        return "—"
