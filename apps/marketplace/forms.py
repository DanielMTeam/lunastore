import json
import os
import uuid
from urllib.parse import urlparse

import jwt
import pyotp
from captcha.fields import CaptchaField
from constance import config
from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _
from modeltranslation.forms import TranslationModelForm
from . import translation
from .models import (
    AppCreateRequests,
    AppEditRequests,
    Application,
    AppReportRequests,
    DISTRIBUTION_LANGUAGE_ALL,
    DISTRIBUTION_LANGUAGE_CHOICES,
    Distribution,
    DistributionCreateRequests,
    DistributionEditRequests,
    ProblemReportRequests,
    Collection,
)
from apps.core.mixins import CDNTokenValidationMixin
from apps.marketplace.services.distribution_metadata import (
    MAX_DISTRIBUTION_DEPENDENCIES,
    eligible_dependency_distributions_qs,
    get_windows_phone_platform_ids,
    is_windows_phone_platforms,
    normalize_package_family_name,
    parse_positive_int,
    serialize_dependency_preview,
    validate_distribution_dependencies,
    validate_package_family_name,
)
from apps.marketplace.services.distributions import normalize_distribution_language_fields
from apps.marketplace.widgets import LunaMarkdownTextareaWidget
from apps.user.forms import PasswordConfirmationForm

_TRANS_FIELDS = ["title", "slogan", "description", "requirements", "changelog"]


class CommunityAccessConfirmationForm(PasswordConfirmationForm):
    enabled = forms.ChoiceField(
        choices=(("1", _("COMMUNITY_ENABLE")), ("0", _("COMMUNITY_DISABLE"))),
        label=_("COMMUNITY_ACCESS_TITLE"),
        widget=forms.Select(attrs={"class": "input-text"}),
    )
    totp_code = forms.RegexField(
        regex=r"^[0-9]{6}$",
        max_length=6,
        label=_("PAGE_2FA_ENTER_CODE"),
        widget=forms.TextInput(attrs={"class": "input-text", "autocomplete": "one-time-code"}),
    )

    def __init__(self, user, *args, **kwargs):
        super().__init__(user, *args, **kwargs)
        self.fields["password"].widget.attrs["class"] = "input-text"
        if not user.totp_enabled:
            self.fields.pop("totp_code")

    def clean_totp_code(self):
        code = self.cleaned_data["totp_code"]
        if not self.user.totp_secret or not pyotp.TOTP(self.user.totp_secret).verify(code):
            raise ValidationError(_("ERROR_2FA_INVALID_CODE"))
        return code


def get_translated_fields_list(base_fields):
    expanded = []
    for field in base_fields:
        if field in _TRANS_FIELDS:
            for lang_code, _ in settings.LANGUAGES:
                expanded.append(f"{field}_{lang_code}")
        else:
            expanded.append(field)
    return expanded


def get_translated_widgets_dict(base_widgets_configs):
    widgets = {}
    for field, widget in base_widgets_configs.items():
        if field in _TRANS_FIELDS:
            for lang_code, _ in settings.LANGUAGES:
                widgets[f"{field}_{lang_code}"] = widget
        else:
            widgets[field] = widget
    return widgets


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def to_python(self, data):
        return data

    def clean(self, data, initial=None):
        if not data and not self.required:
            return None
        return data


class AppScreenshotForm(TranslationModelForm):
    class Meta:
        model = Application
        fields = [
            "title",
            "categories",
            "description",
            "slogan",
            "developer_site",
            "is_demo",
            "is_under_dmca",
            "price",
        ]
        widgets = {
            "title": forms.TextInput(
                attrs={
                    "class": "input-text",
                    "style": "width: 100%;"}),
            "slogan": forms.Textarea(
                attrs={
                    "class": "brief_intro",
                    "rows": 3,
                    "style": "resize: none;"}),
            "description": forms.Textarea(
                attrs={
                    "class": "brief_intro",
                    "style": "height: 150px;"}),
            "requirements": forms.Textarea(
                attrs={
                    "class": "brief_intro",
                    "style": "height: 150px;"}),
            "original_author": forms.TextInput(
                attrs={
                    "class": "input-text"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        for i in range(1, config.SCREENSHOT_COUNT + 1):
            self.fields[f"screenshot_{i}"] = forms.ImageField(required=False, label=f"Скриншот {i}")
            self.fields[f"clear_screenshot_{i}"] = forms.BooleanField(required=False, label="Удалить")

        if 'categories' in self.fields:
            from .models import Category
            self.fields['categories'].queryset = Category.objects.filter(
                is_admin_only=False)

        # check existing screenshots
        if self.instance and self.instance.pk:
            # get screenshots list
            screenshots = self.instance.screenshots or []

            for i in range(1, config.SCREENSHOT_COUNT + 1):
                field_name = f"screenshot_{i}"
                clear_field_name = f"clear_screenshot_{i}"
                list_index = i - 1

                # check if screenshot exists
                if len(screenshots) > list_index and screenshots[list_index]:
                    path = screenshots[list_index]
                    url = f"/staticfiles/{path}"
                    self.fields[field_name].help_text = mark_safe(
                        f'<a href="{url}" target="_blank">'
                        f'<img src="{url}" style="max-width: 150px; max-height: 150px; border: 1px solid #ccc;"/>'
                        f"</a>"
                    )
                else:
                    # if no screenshot, hide clear checkbox
                    self.fields[clear_field_name].widget = forms.HiddenInput()
                    self.fields[clear_field_name].label = ""

    def save(self, commit=True):
        app_instance = super().save(commit=False)
        destination_dir = os.path.join(
            settings.MEDIA_ROOT, "ugc", "screenshots")
        os.makedirs(destination_dir, exist_ok=True)

        # put current screenshots in a list
        current_paths = (
            app_instance.screenshots
            if isinstance(app_instance.screenshots, list)
            else []
        )
        # we will build the final paths list here
        final_paths = (current_paths + [None] * config.SCREENSHOT_COUNT)[
            : config.SCREENSHOT_COUNT
        ]

        for i in range(1, config.SCREENSHOT_COUNT + 1):
            clear_field_name = f"clear_screenshot_{i}"
            upload_field_name = f"screenshot_{i}"
            path_index = i - 1

            # get uploaded file
            uploaded_file = self.cleaned_data.get(upload_field_name)

            # if user wants to clear the screenshot
            if self.cleaned_data.get(clear_field_name):
                if path_to_delete := final_paths[path_index]:
                    full_path = os.path.join(
                        settings.MEDIA_ROOT, path_to_delete)
                    if os.path.exists(full_path):
                        os.remove(full_path)
                final_paths[path_index] = None  # <-- change to None
                continue

            # upload new file
            if uploaded_file:
                # if there is an old file, delete it
                if old_path := final_paths[path_index]:
                    full_path = os.path.join(settings.MEDIA_ROOT, old_path)
                    if os.path.exists(full_path):
                        os.remove(full_path)

                # save new file
                ext = os.path.splitext(uploaded_file.name)[1]
                file_name = f"{uuid.uuid4().hex}{ext}"  # hex to avoid dashes
                file_path = os.path.join(destination_dir, file_name)

                with open(file_path, "wb+") as destination:
                    for chunk in uploaded_file.chunks():
                        destination.write(chunk)

                path_for_json = f"ugc/screenshots/{file_name}"
                final_paths[path_index] = path_for_json

        # save final paths back to the instance (in JSONfield)
        # remove trailing None values
        while final_paths and final_paths[-1] is None:
            final_paths.pop()

        app_instance.screenshots = final_paths

        if commit:
            app_instance.save()

        return app_instance


class AppCreateForm(forms.ModelForm, CDNTokenValidationMixin):
    @property
    def screenshot_limit(self):
        return config.SCREENSHOT_COUNT

    upload_screenshots = MultipleFileField(
        widget=MultipleFileInput(
            attrs={
                "multiple": True,
                "id": "inp_scr",
                "class": "action_button",
                "accept": "image/png, image/jpeg",
                "onchange": "previewScreenshots(this)",
            }
        ),
        label=_("FORM_SCREENSHOTS"),
        required=False,
    )

    icon_file = forms.ImageField(
        widget=forms.FileInput(
            attrs={
                "id": "inp_icon",
                "class": "action_button",
                "accept": "image/png, image/jpeg",
                "onchange": "previewIcon(this)",
            }
        ),
        required=False,
    )

    cdn_icon_confirm_token = forms.CharField(
        widget=forms.HiddenInput(), required=False)
    cdn_screenshots_tokens = forms.CharField(
        widget=forms.HiddenInput(), required=False)

    cdn_icon_path = forms.CharField(widget=forms.HiddenInput(), required=False)
    cdn_screenshots_data = forms.CharField(
        widget=forms.HiddenInput(), required=False)

    agree_with_site_rules = forms.BooleanField(
        required=True,
        widget=forms.CheckboxInput(attrs={"id": "inp_agree"}),
        label=_("FORM_AGREE_RULES"),
    )

    captcha = CaptchaField(label=_("FORM_CAPTCHA"))

    class Meta:
        model = AppCreateRequests
        _base_names = [
            "categories",
            "platforms",
            "title",
            "slogan",
            "original_author",
            "developer_site",
            "description",
            "requirements",
            "is_demo",
            "price",
            "is_private",
            "allow_reviews",
            "has_addons"]
        fields = get_translated_fields_list(_base_names)
        widgets = get_translated_widgets_dict(
            {
                "categories": forms.SelectMultiple(
                    attrs={
                        "class": "input-text",
                        "style": "width: 100%;"}),
                "title": forms.TextInput(
                    attrs={
                        "class": "input-text"}),
                "slogan": forms.Textarea(
                    attrs={
                        "class": "brief_intro",
                        "rows": 3,
                        "style": "resize: none;"}),
                "developer_site": forms.TextInput(
                    attrs={
                        "id": "inp_site",
                        "class": "input-text"}),
                "description": forms.Textarea(
                    attrs={
                        "class": "brief_intro",
                        "style": "height: 150px; resize: none;"}),
                "requirements": forms.Textarea(
                    attrs={
                        "class": "brief_intro",
                        "style": "height: 150px; resize: none;"}),
                "original_author": forms.TextInput(
                    attrs={
                        "class": "input-text"}),
                "is_demo": forms.CheckboxInput(
                    attrs={
                        "class": "checkbox_item",
                        "style": "margin: 0; padding: 0; vertical-align: middle;"}),
                "price": forms.NumberInput(
                    attrs={
                        "class": "input-text",
                        "step": "0.01",
                        "min": "0"}),
                "is_private": forms.CheckboxInput(
                    attrs={
                        "class": "checkbox-element"}),
                "allow_reviews": forms.CheckboxInput(
                    attrs={
                        "class": "checkbox-element"}),
                "has_addons": forms.CheckboxInput(
                    attrs={
                        "class": "checkbox-element"})})

    def clean(self):
        cleaned_data = super().clean()

        cleaned_data["cdn_icon_path"] = None
        cleaned_data["cdn_screenshots_data"] = []
        if self.errors:
            return cleaned_data

        # validate icon token
        icon_token = cleaned_data.get("cdn_icon_confirm_token")
        if icon_token:
            decoded = self.validate_cdn_token(icon_token, expected_object="icon", expected_mode="public")
            # request path (path) because it's an image
            info = self.get_cdn_file_info(
                decoded.get("file_id"), fields="path")
            cleaned_data["cdn_icon_path"] = info.get(
                "path")  # now path is validated

        # validate screenshots tokens
        scr_tokens_json = cleaned_data.get("cdn_screenshots_tokens")
        if scr_tokens_json:
            try:
                token_list = json.loads(scr_tokens_json)
                if not isinstance(token_list, list) or len(token_list) > config.SCREENSHOT_COUNT:
                    raise ValidationError(_("ERROR_CDN_CHECKSUM_MISMATCH_SCREENSHOTS"))
                safe_paths = []
                for token in token_list:
                    decoded = self.validate_cdn_token(token, expected_object="screenshot", expected_mode="public")
                    info = self.get_cdn_file_info(
                        decoded.get("file_id"), fields="path")
                    if info.get("path"):
                        safe_paths.append(info.get("path"))

                cleaned_data["cdn_screenshots_data"] = safe_paths
            except (json.JSONDecodeError, ValidationError):
                raise ValidationError(
                    _("ERROR_CDN_CHECKSUM_MISMATCH_SCREENSHOTS"))

        return cleaned_data

    def save(self, commit=True):
        app_instance = super().save(commit=False)
        app_instance.user = self.user
        app_instance.icon_path = self.cleaned_data.get("cdn_icon_path")
        if self.parent_app is not None:
            app_instance.parent_app = self.parent_app
            app_instance.has_addons = False

        # take screenshots data and convert it back to a list
        scr_data = self.cleaned_data.get("cdn_screenshots_data")
        if scr_data:
            if isinstance(scr_data, list):
                app_instance.screenshots = scr_data
            else:
                try:
                    app_instance.screenshots = json.loads(scr_data)
                except (json.JSONDecodeError, TypeError):
                    app_instance.screenshots = []
        else:
            app_instance.screenshots = []

        if commit:
            app_instance.save()
        return app_instance

    def get_trans_fields(self):
        flags = {
            'ru': '🇷🇺 RU',
            'en': '🇬🇧 EN',
            'be': '🇧🇾 BE',
            'uk': '🇺🇦 UK',
            'kk': '🇰🇿 KK'}
        data = {}
        for field_name in _TRANS_FIELDS:
            data[field_name] = []
            for lang_code, _ in settings.LANGUAGES:
                full_name = f"{field_name}_{lang_code}"
                if full_name in self.fields:
                    data[field_name].append({
                        'code': lang_code,
                        'label': flags.get(lang_code, lang_code.upper()),
                        'input': self[full_name]
                    })
        return data

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        self.parent_app = kwargs.pop('parent_app', None)
        super().__init__(*args, **kwargs)

        if self.parent_app is not None:
            self.fields.pop("has_addons", None)
            if "categories" in self.fields:
                self.fields["categories"].required = False
            if not self.is_bound:
                if not self.initial.get("platforms"):
                    self.initial["platforms"] = list(self.parent_app.platforms.values_list("pk", flat=True))
                for req_field in ("requirements_ru", "requirements_en"):
                    if req_field in self.fields and not self.initial.get(req_field):
                        self.initial[req_field] = self.parent_app.title

        if not self.is_bound and not self.initial.get("platforms"):
            from .models import Platform
            self.initial["platforms"] = list(Platform.objects.filter(code="windows_xp").values_list("pk", flat=True))

        if 'categories' in self.fields:
            from .models import Category
            self.fields['categories'].queryset = Category.objects.filter(
                is_admin_only=False)


class AppEditForm(AppCreateForm):
    upload_screenshots = MultipleFileField(
        widget=MultipleFileInput(
            attrs={
                "multiple": True,
                "id": "inp_scr",
                "class": "action_button",
                "accept": "image/png, image/jpeg",
                "onchange": "previewScreenshots(this)",
            }
        ),
        label=_("FORM_SCREENSHOTS"),
        required=False,
    )

    icon_file = forms.ImageField(
        widget=forms.FileInput(
            attrs={
                "id": "inp_icon",
                "class": "action_button",
                "accept": "image/png, image/jpeg",
                "onchange": "previewIcon(this)",
            }
        ),
        required=False,
    )
    cdn_icon_path = forms.CharField(widget=forms.HiddenInput(), required=False)
    cdn_screenshots_data = forms.CharField(
        widget=forms.HiddenInput(), required=False)

    class Meta(AppCreateForm.Meta):
        model = AppEditRequests
        fields = AppCreateForm.Meta.fields
        widgets = AppCreateForm.Meta.widgets

    def __init__(self, target_app=None, *args, **kwargs):
        if target_app:
            kwargs["initial"] = model_to_dict(target_app)
            self.target_app = target_app
        super().__init__(*args, **kwargs)

        self.fields.pop("captcha", None)
        self.fields.pop("agree_with_site_rules", None)
        if target_app and target_app.community_protected:
            self.fields.pop("is_private", None)

    def clean(self):
        # read the raw submitted value before the parent overwrites it
        original_json = self.data.get("cdn_screenshots_data")

        cleaned_data = super().clean()

        if not original_json and hasattr(self, "target_app"):
            cleaned_data["cdn_screenshots_data"] = self.target_app.screenshots

        platforms = cleaned_data.get("platforms")
        if platforms is not None and hasattr(self, "target_app"):
            selected = set(platforms.values_list("pk", flat=True))
            used = self.target_app.distributions.values_list("platform_id", "platforms__pk")
            if any(pk not in selected for pair in used for pk in pair if pk is not None):
                self.add_error("platforms", _("ERROR_APP_PLATFORM_IN_USE"))

        if original_json and hasattr(self, "target_app"):
            try:
                original_paths = json.loads(original_json)
                if not isinstance(original_paths, list) or len(original_paths) > config.SCREENSHOT_COUNT:
                    raise ValidationError(_("ERROR_CDN_CHECKSUM_MISMATCH_SCREENSHOTS"))

                safe_new_paths = cleaned_data.get("cdn_screenshots_data", [])
                if not isinstance(safe_new_paths, list):
                    safe_new_paths = []

                final_paths = []
                for p in original_paths:
                    if self.target_app.screenshots and p in self.target_app.screenshots:
                        final_paths.append(p)
                    elif p in safe_new_paths:
                        final_paths.append(p)

                cleaned_data["cdn_screenshots_data"] = final_paths
            except (json.JSONDecodeError, TypeError):
                pass

        return cleaned_data

    def save(self, commit=True):
        submission = super().save(commit=False)

        if hasattr(self, "target_app"):
            submission.target_application = self.target_app

            new_icon = self.cleaned_data.get("cdn_icon_path")
            submission.icon_path = new_icon if new_icon else self.target_app.icon_path

            # take screenshots data and convert it back to a list
            new_scr = self.cleaned_data.get("cdn_screenshots_data")
            if new_scr is not None:
                if isinstance(new_scr, list):
                    submission.screenshots = new_scr
                else:
                    try:
                        submission.screenshots = json.loads(new_scr)
                    except (json.JSONDecodeError, TypeError):
                        submission.screenshots = self.target_app.screenshots
            else:
                submission.screenshots = self.target_app.screenshots

        if commit:
            submission.save()

        return submission


class DelegatedAppEditForm(AppEditForm):
    """Restrict fields before validation; never trust submitted capabilities."""

    def __init__(self, *args, **kwargs):
        from .services.access import application_role
        super().__init__(*args, **kwargs)
        self.access_role = application_role(self.target_app, self.user)
        self.fields.pop("allow_community_distributions", None)
        if self.access_role == "editor":
            for name in ("is_private", "allow_reviews", "has_addons", "upload_screenshots", "cdn_screenshots_tokens",
                         "cdn_screenshots_data", "screenshots_data", "screenshots"):
                self.fields.pop(name, None)
        elif self.target_app.parent_app_id:
            self.fields.pop("has_addons", None)

    def save(self, commit=True):
        submission = super().save(commit=False)
        if self.access_role == "editor":
            submission.screenshots = self.target_app.screenshots
            submission.is_private = self.target_app.is_private
            submission.allow_reviews = self.target_app.allow_reviews
            submission.has_addons = self.target_app.has_addons
        elif self.target_app.parent_app_id:
            submission.has_addons = False
        submission.allow_community_distributions = self.target_app.allow_community_distributions
        if commit:
            submission.save()
        return submission


class ApplicationAccessForm(forms.Form):
    username = forms.CharField(
        max_length=150, label=_("FORM_APP_RIGHTS_USERNAME"),
        widget=forms.TextInput(attrs={
            "class": "input-text search_suggest_input", "autocomplete": "off",
            "data-suggest-type": "users", "data-suggest-select": "username",
        }),
    )
    role = forms.ChoiceField(
        label=_("FORM_APP_RIGHTS_ROLE"), widget=forms.RadioSelect,
        choices=(("admin", _("PAGE_ADMIN_APP_RIGHTS_ROLE_ADMIN")),
                 ("editor", _("PAGE_ADMIN_APP_RIGHTS_ROLE_EDITOR")),
                 ("none", _("PAGE_ADMIN_APP_RIGHTS_ROLE_NONE"))),
    )

    def __init__(self, *args, target_user=None, **kwargs):
        self.target_user = target_user
        super().__init__(*args, **kwargs)
        if target_user is not None:
            self.fields.pop("username")
        else:
            self.fields["role"].choices = [
                (value, label) for value, label in self.fields["role"].choices if value != "none"
            ]

    def clean(self):
        from apps.user.models import User
        from .services.access import user_can_access
        data = super().clean()
        if self.target_user is None and data.get("username"):
            self.target_user = User.objects.filter(username=data["username"]).first()
        if self.target_user is None or (data.get("role") != "none" and not user_can_access(self.target_user)):
            raise ValidationError(_("ERROR_APP_RIGHTS_USER"))
        return data


class CommunityAppEditForm(AppEditForm):
    """Proposals may change content, but never application access settings."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in ("is_private", "allow_reviews", "has_addons", "allow_community_distributions"):
            self.fields.pop(field, None)

    def save(self, commit=True):
        submission = super().save(commit=False)
        submission.is_private = self.target_app.is_private
        submission.allow_reviews = self.target_app.allow_reviews
        submission.has_addons = self.target_app.has_addons
        submission.allow_community_distributions = self.target_app.allow_community_distributions
        if commit:
            submission.save()
        return submission


class AppReportForm(forms.ModelForm):
    class Meta:
        model = AppReportRequests
        fields = ["reason", "description"]
        widgets = {
            "reason": forms.RadioSelect(attrs={"class": "radio_item"}),
            "description": forms.Textarea(
                attrs={"class": "brief_intro", "cols": "500", "name": "whois"}
            ),
            "cols": "500",
            "name": "whois",
        }


class ProblemReportForm(forms.ModelForm):
    class Meta:
        model = ProblemReportRequests
        fields = ["description"]
        widgets = {
            "description": forms.Textarea(
                attrs={"class": "brief_intro", "cols": "500", "name": "whois"}
            ),
            "cols": "500",
            "name": "whois",
        }


class ApplicationAdminForm(forms.ModelForm, CDNTokenValidationMixin):
    icon_file = forms.ImageField(
        label=_("ACTION_CHOOSE_ICON"),
        required=False,
    )
    screenshots_files = MultipleFileField(
        label=_("FORM_SCREENSHOTS"),
        required=False,
    )

    cdn_icon_path = forms.CharField(widget=forms.HiddenInput(), required=False)
    cdn_screenshots_data = forms.CharField(
        widget=forms.HiddenInput(), required=False)
    cdn_icon_confirm_token = forms.CharField(
        widget=forms.HiddenInput(), required=False)
    cdn_screenshots_tokens = forms.CharField(
        widget=forms.HiddenInput(), required=False)

    class Meta:
        model = Application
        fields = "__all__"
        # use textarea so admin save keeps newlines/indentation
        widgets = get_translated_widgets_dict({
            "description": LunaMarkdownTextareaWidget(attrs={"rows": 10}),
            "requirements": LunaMarkdownTextareaWidget(attrs={"rows": 8}),
            "slogan": LunaMarkdownTextareaWidget(attrs={"rows": 3}),
        })

    def clean_platforms(self):
        platforms = self.cleaned_data["platforms"]
        if self.instance.pk:
            selected = set(platforms.values_list("pk", flat=True))
            used = self.instance.distributions.values_list("platform_id", "platforms__pk")
            if any(pk not in selected for pair in used for pk in pair if pk is not None):
                raise ValidationError(_("ERROR_APP_PLATFORM_IN_USE"))
        return platforms

    def save(self, commit=True):
        app_instance = super().save(commit=False)
        new_icon = self.cleaned_data.get("cdn_icon_path")
        if new_icon:
            app_instance.icon_path = new_icon

        scr_data = self.cleaned_data.get("cdn_screenshots_data")
        if scr_data:
            if isinstance(scr_data, list):
                new_scr = scr_data
            else:
                try:
                    new_scr = json.loads(scr_data)
                except (json.JSONDecodeError, TypeError):
                    new_scr = []

            new_scr = [p for p in new_scr if p]

            if new_scr:
                if isinstance(app_instance.screenshots, list):
                    app_instance.screenshots.extend(new_scr)
                else:
                    app_instance.screenshots = new_scr

        if commit:
            app_instance.save()
        return app_instance

    def clean(self):
        cleaned_data = super().clean()

        cleaned_data["cdn_icon_path"] = None
        cleaned_data["cdn_screenshots_data"] = []
        if self.errors:
            return cleaned_data

        # validate icon token
        icon_token = cleaned_data.get("cdn_icon_confirm_token")
        if icon_token:
            decoded = self.validate_cdn_token(icon_token, expected_object="icon", expected_mode="public")
            info = self.get_cdn_file_info(
                decoded.get("file_id"), fields="path")
            cleaned_data["cdn_icon_path"] = info.get("path")

        # validate screenshots tokens
        scr_tokens_json = cleaned_data.get("cdn_screenshots_tokens")
        if scr_tokens_json:
            try:
                token_list = json.loads(scr_tokens_json)
                if not isinstance(token_list, list) or len(token_list) > config.SCREENSHOT_COUNT:
                    raise ValidationError(_("ERROR_CDN_CHECKSUM_MISMATCH_SCREENSHOTS"))
                safe_paths = []
                for token in token_list:
                    decoded = self.validate_cdn_token(token, expected_object="screenshot", expected_mode="public")
                    info = self.get_cdn_file_info(
                        decoded.get("file_id"), fields="path")
                    if info.get("path"):
                        safe_paths.append(info.get("path"))

                cleaned_data["cdn_screenshots_data"] = safe_paths
            except (json.JSONDecodeError, ValidationError) as exc:
                raise ValidationError(_("ERROR_CDN_CHECKSUM_MISMATCH_SCREENSHOTS")) from exc

        return cleaned_data


ALLOWED_EXTENSIONS = ["exe", "zip", "rar", "7z", "xap", "appx", "appxbundle", "msix", "msixbundle"]


# extract field list uniformly from QueryDict or plain dict
def _get_data_list(data, field_name):
    if hasattr(data, "getlist"):
        return data.getlist(field_name)
    val = data.get(field_name)
    if isinstance(val, (list, tuple)):
        return list(val)
    return [val] if val else []


# require valid pfn and deps on wp builds, clear both on non-wp builds
def clean_wp_distribution_fields(form, cleaned_data, *, target_dist=None, validate_deps=True):
    platforms = cleaned_data.get("platforms")
    if platforms:
        form.instance._cleaned_platforms = list(platforms)

    is_wp = is_windows_phone_platforms(platforms or [])
    if is_wp:
        pfn = normalize_package_family_name(cleaned_data.get("package_family_name"))
        if not pfn:
            form.add_error("package_family_name", _("ERROR_DIST_PFN_REQUIRED"))
        else:
            try:
                pfn = validate_package_family_name(pfn)
            except ValidationError as exc:
                form.add_error("package_family_name", exc)
        cleaned_data["package_family_name"] = pfn

        if validate_deps and "dependencies" in cleaned_data:
            deps = list(cleaned_data.get("dependencies") or [])
            try:
                cleaned_data["dependencies"] = validate_distribution_dependencies(
                    [dep.pk for dep in deps],
                    target_dist=target_dist,
                )
            except ValidationError as exc:
                form.add_error("dependencies", exc)
    else:
        cleaned_data["package_family_name"] = ""
        if "dependencies" in cleaned_data:
            cleaned_data["dependencies"] = Distribution.objects.none()
    return is_wp


# UI-level types for the lunabox manifest. Stored values:
#   program        - self contained app (already installed, use directly)
#   installer      - installer, executed right after download
#   app_zip        - self contained app inside a zip archive (requires path)
#   installer_zip  - installer inside a zip archive (requires path)
#   file           - other file, download and do nothing
LUNABOX_TYPE_CHOICES = [
    ("program", _("PAGE_DIST_FORM_LUNABOX_TYPE_PROGRAM")),
    ("installer", _("PAGE_DIST_FORM_LUNABOX_TYPE_INSTALLER")),
    ("app_zip", _("PAGE_DIST_FORM_LUNABOX_TYPE_APP_ZIP")),
    ("installer_zip", _("PAGE_DIST_FORM_LUNABOX_TYPE_INSTALLER_ZIP")),
    ("file", _("PAGE_DIST_FORM_LUNABOX_TYPE_FILE")),
]

# UI types that require a path inside the archive
LUNABOX_PATH_REQUIRED_TYPES = ("app_zip", "installer_zip")


def build_lunabox_manifest(lunabox_type, lunabox_path=""):
    """Convert the UI-level type to the manifest dict stored on the model."""
    path = (lunabox_path or "").strip()

    if lunabox_type == "app_zip":
        return {"type": "program", "path": path}
    if lunabox_type == "installer_zip":
        return {"type": "installer", "path": path}
    if lunabox_type == "program":
        return {"type": "program", "path": ""}
    if lunabox_type == "installer":
        return {"type": "installer", "path": ""}
    return {"type": "file", "path": ""}


class DistributionAdminForm(forms.ModelForm):
    dist_file = forms.FileField(
        label="Файл дистрибуции (CDN)",
        required=False,
    )
    cdn_confirm_token = forms.CharField(
        widget=forms.HiddenInput(), required=False)
    lunabox_type = forms.ChoiceField(
        choices=LUNABOX_TYPE_CHOICES,
        required=True,
        initial="file",
        label=_("PAGE_DIST_FORM_LUNABOX_TYPE_TITLE"))
    lunabox_path = forms.CharField(
        max_length=255,
        required=False,
        label=_("PAGE_DIST_FORM_LUNABOX_PATH_TITLE"),
        widget=forms.TextInput(
            attrs={"placeholder": "folder1/inst.exe"}))

    class Meta:
        model = Distribution
        fields = "__all__"
        widgets = get_translated_widgets_dict({
            "changelog": LunaMarkdownTextareaWidget(attrs={"rows": 3}),
        })

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["platforms"].required = True
        if "dependencies" in self.fields:
            self.fields["dependencies"].queryset = eligible_dependency_distributions_qs()
        if self.instance and self.instance.pk:
            self.fields["lunabox_type"].initial = self.instance.lunabox_type
            self.fields["lunabox_path"].initial = self.instance.lunabox_path

    def clean(self):
        from apps.core.mixins import CDNTokenValidationMixin
        mixin = CDNTokenValidationMixin()
        cleaned_data = super().clean()
        platforms = cleaned_data.get("platforms")
        if platforms:
            self.instance.platform = platforms[0]
            app = cleaned_data.get("app")
            if app and app.pk and platforms.exclude(pk__in=app.platforms.values("pk")).exists():
                self.add_error("platforms", _("ERROR_DIST_PLATFORM_UNSUPPORTED"))
        target_dist = self.instance if self.instance and self.instance.pk else None
        clean_wp_distribution_fields(self, cleaned_data, target_dist=target_dist, validate_deps=True)
        cdn_token = cleaned_data.get("cdn_confirm_token")
        if cdn_token:
            decoded = mixin.validate_cdn_token(cdn_token)
            cleaned_data["cdn_file_id"] = decoded.get("file_id")
            self.instance.cdn_file_id = decoded.get("file_id")

        lunabox_type = cleaned_data.get("lunabox_type")
        lunabox_path = cleaned_data.get("lunabox_path") or ""
        if lunabox_type in LUNABOX_PATH_REQUIRED_TYPES:
            if not lunabox_path.strip():
                self.add_error(
                    "lunabox_path",
                    ValidationError(_("PAGE_DIST_FORM_LUNABOX_PATH_REQUIRED")))
        else:
            lunabox_path = ""
        cleaned_data["lunabox_manifest"] = build_lunabox_manifest(
            lunabox_type or "file", lunabox_path)
        language, is_default = normalize_distribution_language_fields(
            cleaned_data.get("language"), cleaned_data.get("is_default", False)
        )
        cleaned_data["language"] = language
        cleaned_data["is_default"] = is_default
        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.lunabox_manifest = self.cleaned_data.get("lunabox_manifest")
        if "cdn_file_id" in self.cleaned_data and self.cleaned_data["cdn_file_id"]:
            instance.cdn_file_id = self.cleaned_data["cdn_file_id"]
        if commit:
            instance.save()
            self.save_m2m()
        return instance


class BaseDistributionForm(forms.ModelForm, CDNTokenValidationMixin):
    cdn_confirm_token = forms.CharField(
        widget=forms.HiddenInput(), required=False)
    url = forms.URLField(
        required=False,
        widget=forms.URLInput(
            attrs={
                "class": "input-text"}))

    # field for security
    virustotal_url = forms.URLField(
        required=False,
        widget=forms.URLInput(
            attrs={
                "class": "input-text"}))

    lunabox_type = forms.ChoiceField(
        choices=LUNABOX_TYPE_CHOICES,
        required=True,
        initial="file",
        label=_("PAGE_DIST_FORM_LUNABOX_TYPE_TITLE"),
        widget=forms.Select(
            attrs={
                "class": "input-text"}))

    lunabox_path = forms.CharField(
        max_length=255,
        required=False,
        label=_("PAGE_DIST_FORM_LUNABOX_PATH_TITLE"),
        widget=forms.TextInput(
            attrs={
                "class": "input-text",
                "placeholder": "folder1/inst.exe"}))

    package_family_name = forms.CharField(
        max_length=64,
        required=False,
        label=_("FORM_DIST_PACKAGE_FAMILY_NAME"),
        widget=forms.TextInput(
            attrs={
                "class": "input-text",
                "placeholder": "Microsoft.WindowsCalculator_8wekyb3d8bbwe",
                "autocomplete": "off",
            }
        ),
    )

    dependencies = forms.ModelMultipleChoiceField(
        queryset=Distribution.objects.none(),
        required=False,
        label=_("FORM_DIST_DEPENDENCIES"),
    )

    language = forms.ChoiceField(
        choices=DISTRIBUTION_LANGUAGE_CHOICES,
        required=False,
        initial=DISTRIBUTION_LANGUAGE_ALL,
        label=_("FORM_DIST_LANGUAGE"),
        widget=forms.Select(attrs={"class": "input-text"}),
    )

    is_default = forms.BooleanField(
        required=False,
        label=_("FORM_DIST_IS_DEFAULT"),
        widget=forms.CheckboxInput(attrs={"class": "checkbox-element"}),
    )

    def __init__(self, *args, **kwargs):
        self.user = kwargs.pop('user', None)
        self.app = kwargs.pop('app', None)
        # the target distribution for edit mode
        self.target_dist = kwargs.pop('target_dist', None)
        data = args[0] if args else kwargs.get("data")
        if data is not None and "platforms" not in data and data.get("platform"):
            data = data.copy()
            if hasattr(data, "setlist"):
                data.setlist("platforms", [data.get("platform")])
            else:
                data["platforms"] = [data["platform"]]
            if args:
                args = (data,) + args[1:]
            else:
                kwargs["data"] = data
        super().__init__(*args, **kwargs)
        app = self.app or (self.target_dist.app if self.target_dist else None)
        platform_field = self.fields["platforms"]
        if app:
            platform_field.queryset = app.platforms.all()
        platform_field.widget.attrs["class"] = "input-text"
        self._wp_platform_ids = get_windows_phone_platform_ids()
        platform_field.widget.attrs["data-wp-platform-ids"] = json.dumps(self._wp_platform_ids)
        platform_field.required = True
        self.fields["dependencies"].queryset = eligible_dependency_distributions_qs()
        if self.target_dist and not self.is_bound:
            self.initial["platforms"] = [platform.pk for platform in self.target_dist.display_platforms]
            self.initial.setdefault("package_family_name", self.target_dist.package_family_name)
            self.initial.setdefault(
                "dependencies",
                list(self.target_dist.dependencies.values_list("pk", flat=True)),
            )
            self.initial.setdefault("language", self.target_dist.language or DISTRIBUTION_LANGUAGE_ALL)
            self.initial.setdefault("is_default", bool(self.target_dist.is_default))

    @property
    def is_wp_initially_selected(self) -> bool:
        wp_ids = set(self._wp_platform_ids)
        if not wp_ids:
            return False
        raw_ids = _get_data_list(self.data, "platforms") if self.is_bound else (self.initial.get("platforms") or [])
        return any(parse_positive_int(str(pk)) in wp_ids for pk in raw_ids)

    def get_selected_dependencies_json(self) -> str:
        if self.is_bound:
            raw_ids = _get_data_list(self.data, "dependencies")
        else:
            initial_deps = self.initial.get("dependencies") or []
            raw_ids = [getattr(item, "pk", item) for item in initial_deps]

        ordered_ids = []
        seen = set()
        for raw in raw_ids:
            pk = parse_positive_int(str(raw).strip())
            if pk is not None and pk not in seen:
                seen.add(pk)
                ordered_ids.append(pk)
                if len(ordered_ids) >= MAX_DISTRIBUTION_DEPENDENCIES:
                    break

        if not ordered_ids:
            return "[]"

        by_id = {
            dist.pk: dist
            for dist in eligible_dependency_distributions_qs().filter(pk__in=ordered_ids)
        }
        payload = [serialize_dependency_preview(by_id[pk]) for pk in ordered_ids if pk in by_id]
        raw_json = json.dumps(payload, ensure_ascii=False)
        return (
            raw_json
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )

    def clean(self):
        cleaned_data = super().clean()

        platforms = cleaned_data.get("platforms")
        if platforms:
            self.instance.platform = platforms[0]

        clean_wp_distribution_fields(self, cleaned_data, target_dist=self.target_dist, validate_deps=True)

        lunabox_type = cleaned_data.get("lunabox_type")
        lunabox_path = cleaned_data.get("lunabox_path") or ""

        if lunabox_type in LUNABOX_PATH_REQUIRED_TYPES:
            if not lunabox_path.strip():
                self.add_error(
                    "lunabox_path",
                    ValidationError(_("PAGE_DIST_FORM_LUNABOX_PATH_REQUIRED")))
        else:
            lunabox_path = ""

        cleaned_data["lunabox_manifest"] = build_lunabox_manifest(
            lunabox_type or "file", lunabox_path)
        language, is_default = normalize_distribution_language_fields(
            cleaned_data.get("language"), cleaned_data.get("is_default", False)
        )
        cleaned_data["language"] = language
        cleaned_data["is_default"] = is_default

        cdn_token = cleaned_data.get("cdn_confirm_token")
        url = cleaned_data.get("url")

        # check if there's an existing file (for edit mode)
        has_existing = self.target_dist and (
            self.target_dist.cdn_file_id or self.target_dist.url)

        if not cdn_token and not url and not has_existing:
            raise ValidationError(_("ERROR_DIST_FORM_NO_FILE_OR_URL"))

        if cdn_token:
            if not cleaned_data.get("virustotal_url"):
                raise ValidationError(_("ERROR_DIST_FORM_NO_VT_LINK"))

            app_id = self.target_dist.app_id if self.target_dist else getattr(self.app, "pk", None)
            if app_id is None:
                raise ValidationError(_("ERROR_CDN_TOKEN_INVALID"))
            decoded = self.validate_cdn_token(cdn_token, expected_object=app_id, expected_mode="private")
            file_id = decoded.get("file_id")
            if not isinstance(file_id, int) or isinstance(file_id, bool) or file_id <= 0:
                raise ValidationError(_("ERROR_CDN_TOKEN_INVALID"))

            cleaned_data["cdn_file_id"] = file_id

            # go to CDN and get hash
            info = self.get_cdn_file_info(file_id, fields="hash")
            extracted_hash = info.get("hash")
            if not extracted_hash:
                raise ValidationError(_("ERROR_DIST_FORM_CDN_INFO_FAIL"))

            cleaned_data["cdn_hash_extracted"] = extracted_hash
        else:
            if self.target_dist:
                cleaned_data["cdn_file_id"] = self.target_dist.cdn_file_id
                cleaned_data["url"] = url or self.target_dist.url
        return cleaned_data

    def get_trans_fields(self):
        flags = {
            'ru': '🇷🇺 RU',
            'en': '🇬🇧 EN',
            'be': '🇧🇾 BE',
            'uk': '🇺🇦 UK',
            'kk': '🇰🇿 KK'}
        data = {}
        fields_to_translate = ["changelog"]

        for field_name in fields_to_translate:
            data[field_name] = []
            for lang_code, _ in settings.LANGUAGES:
                short_code = lang_code.split('-')[0].lower()
                full_name = f"{field_name}_{lang_code}"
                alt_name = f"{field_name}_{short_code}"

                target_field = None
                if full_name in self.fields:
                    target_field = full_name
                elif alt_name in self.fields:
                    target_field = alt_name

                if target_field:
                    data[field_name].append({
                        'code': short_code,
                        'label': flags.get(short_code, short_code.upper()),
                        'input': self[target_field]
                    })
        return data


class DistributionCreateForm(BaseDistributionForm):
    class Meta:
        model = DistributionCreateRequests
        fields = get_translated_fields_list(
            ["version", "url", "changelog", "platforms"]) + [
            "language", "is_default", "virustotal_url", "lunabox_type", "lunabox_path",
            "package_family_name", "dependencies"]
        widgets = get_translated_widgets_dict(
            {
                "version": forms.TextInput(
                    attrs={
                        "class": "input-text"}),
                "changelog": forms.Textarea(
                    attrs={
                        "class": "brief_intro",
                        "rows": 3,
                        "style": "resize:none;"}),
            })

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.cdn_file_id = self.cleaned_data.get("cdn_file_id")
        instance.lunabox_manifest = self.cleaned_data.get("lunabox_manifest")
        instance.package_family_name = self.cleaned_data.get("package_family_name", "")

        if "cdn_hash_extracted" in self.cleaned_data:
            true_hash = self.cleaned_data["cdn_hash_extracted"]
            instance.cdn_hash = true_hash

        if commit:
            instance.save()
            self.save_m2m()
        return instance


class DistributionEditForm(BaseDistributionForm):
    class Meta:
        model = DistributionEditRequests
        fields = get_translated_fields_list(
            ["version", "url", "changelog", "platforms"]) + [
            "language", "is_default", "virustotal_url", "lunabox_type", "lunabox_path",
            "package_family_name", "dependencies"]
        widgets = get_translated_widgets_dict(
            {
                "version": forms.TextInput(
                    attrs={
                        "class": "input-text"}),
                "changelog": forms.Textarea(
                    attrs={
                        "class": "brief_intro",
                        "rows": 3,
                        "style": "resize:none;"}),
            })

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.target_distribution = self.target_dist
        instance.user = self.user
        instance.cdn_file_id = self.cleaned_data.get("cdn_file_id")
        instance.lunabox_manifest = self.cleaned_data.get("lunabox_manifest")
        instance.package_family_name = self.cleaned_data.get("package_family_name", "")

        # write true hash from CDN
        if "cdn_hash_extracted" in self.cleaned_data:
            true_hash = self.cleaned_data["cdn_hash_extracted"]
            instance.cdn_hash = true_hash

        if commit:
            instance.save()
            self.save_m2m()
        return instance


# create/edit collection with multilingual title and description
class CollectionForm(forms.ModelForm):
    class Meta:
        model = Collection
        fields = get_translated_fields_list(["title", "description"]) + ["is_public"]
        widgets = get_translated_widgets_dict(
            {
                "title": forms.TextInput(
                    attrs={"class": "input-text", "style": "width: 100%;"}
                ),
                "description": forms.Textarea(
                    attrs={
                        "class": "brief_intro",
                        "rows": 4,
                        "style": "width: 100%; height: 100px; resize: none;",
                    }
                ),
            }
        )
        widgets["is_public"] = forms.CheckboxInput(
            attrs={"class": "checkbox-element"}
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for lang_code, _lang_name in settings.LANGUAGES:
            title_name = f"title_{lang_code}"
            desc_name = f"description_{lang_code}"
            if title_name in self.fields:
                self.fields[title_name].label = ""
                self.fields[title_name].required = lang_code == settings.LANGUAGE_CODE
            if desc_name in self.fields:
                self.fields[desc_name].label = ""
                self.fields[desc_name].required = False
        if "is_public" in self.fields:
            self.fields["is_public"].label = _("PAGE_COLLECTION_FIELD_PUBLIC")

    def get_trans_fields(self):
        flags = {
            "ru": "🇷🇺 RU",
            "en": "🇬🇧 EN",
            "be": "🇧🇾 BE",
            "uk": "🇺🇦 UK",
            "kk": "🇰🇿 KK",
        }
        data: dict = {}
        for field_name in ("title", "description"):
            data[field_name] = []
            for lang_code, _ in settings.LANGUAGES:
                full_name = f"{field_name}_{lang_code}"
                if full_name in self.fields:
                    data[field_name].append(
                        {
                            "code": lang_code,
                            "label": flags.get(lang_code, lang_code.upper()),
                            "input": self[full_name],
                        }
                    )
        return data

    def save(self, commit: bool = True):
        instance = super().save(commit=False)
        # Keep raw base columns aligned with the default language without going
        # through modeltranslation descriptors (which overwrite the active language).
        default_lang = settings.LANGUAGE_CODE
        title_val = self.cleaned_data.get(f"title_{default_lang}") or ""
        desc_val = self.cleaned_data.get(f"description_{default_lang}") or ""
        instance.__dict__["title"] = title_val
        instance.__dict__["description"] = desc_val
        if commit:
            instance.save()
        return instance
