from django import forms


# rich html editor with visual, source and preview modes
class LunaHtmlEditorWidget(forms.Textarea):
    template_name = "admin/widgets/html_editor.html"

    class Media:
        js = ("js/legal_html_editor.js",)

    def build_attrs(self, base_attrs, extra_attrs=None):
        attrs = super().build_attrs(base_attrs, extra_attrs)
        classes = attrs.get("class", "").split()
        if "luna-html-source" not in classes:
            classes.append("luna-html-source")
        attrs["class"] = " ".join(classes)
        attrs.setdefault("rows", "16")
        attrs["data-luna-source"] = "1"
        return attrs
