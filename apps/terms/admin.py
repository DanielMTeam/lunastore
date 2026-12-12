from django.contrib import admin
from django.db import models

from apps.marketplace.widgets import LunaMarkdownTextareaWidget
from lunastore.admin_site import LunaModelAdmin

from .models import LegalDocument


@admin.register(LegalDocument)
class LegalDocumentAdmin(LunaModelAdmin):
    list_display = ("doc_type", "language", "last_updated")
    list_filter = ("doc_type", "language")

    search_fields = ("doc_type",)

    formfield_overrides = {
        models.TextField: {
            "widget": LunaMarkdownTextareaWidget(attrs={"rows": 14}),
        }
    }

    class Media:
        js = (
            "js/markdown_client.js",
            "js/markdown_editor.js",
        )
