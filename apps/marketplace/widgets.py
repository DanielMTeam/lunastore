from django import forms


# textarea with native lunastore markdown toolbar
class LunaMarkdownTextareaWidget(forms.Textarea):
    template_name = "admin/widgets/markdown_textarea.html"

    def build_attrs(self, base_attrs, extra_attrs=None):
        attrs = super().build_attrs(base_attrs, extra_attrs)
        classes = attrs.get("class", "").split()
        if "md-textarea" not in classes:
            classes.append("md-textarea")
        attrs["class"] = " ".join(classes)
        return attrs
