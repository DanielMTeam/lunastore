from apps.marketplace.services.visibility import public_app_filter
import time
from uuid import UUID
from apps.user.models import APISession
from django.contrib.sessions.models import Session
from .services.bans import active_bans, is_ip_banned
from .services.login_security import (
    TOTP_WINDOW, allow_password_attempt, allow_totp_attempt, clear_totp_challenge, start_totp_challenge, verify_totp,
)
from datetime import timedelta
from .models import UserSession
from .decorators import require_modern_browser
from .validators import validate_invite_limit
from .models import (
    BlacklistedUsername,
    DevRequestsModel,
    InviteToken,
    User,
    UserActivityLog,
)
import io
import re
from multiprocessing.process import active_children

from constance import config
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login as dj_login
from django.contrib.auth import logout as dj_logout
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.models import Group
from django.http import FileResponse, Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from apps.core.objects import get_integer_object_or_404
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from PIL import Image
from safedelete import HARD_DELETE
from apps.core.notifications.services import NotificationService
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from .tasks import process_login_notification
from apps.core.tasks import send_notification
from django_smart_ratelimit import ratelimit
import pyotp
import qrcode
import base64
import logging

from apps.marketplace.models import Application

from .forms import (
    AvatarUpdateForm,
    DevStatusForm,
    EmailChangeForm,
    InviteCodeForm,
    PasswordChangeForm,
    PasswordConfirmationForm,
    ProfileUpdateForm,
    UserRegistrationForm,
    CustomPasswordResetForm,
)
from django.utils.decorators import method_decorator
from apps.core.utils import get_client_ip, get_country_from_request, get_ip_limit_key
from .services.antispam import AntiSpamService, NoSpamContext

logger = logging.getLogger("user")


def _should_deny_on_nospam_error() -> bool:
    fail_mode = str(getattr(config, "NOSPAM_FAIL_MODE", "allow")).lower()
    return fail_mode == "deny"


def _run_nospam(
    request,
    entrypoint: str,
    user=None,
    email: str = "",
    username: str = "",
    invite_code: str = "",
    target_user=None,
    target_object=None,
):
    context = NoSpamContext(
        entrypoint=entrypoint,
        ip=get_client_ip(request),
        email=email,
        username=username,
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
        invite_code=invite_code,
        user=user,
        extra={"path": request.path, "country_code": get_country_from_request(request)},
    )
    try:
        return AntiSpamService.evaluate_and_apply(
            context=context,
            target_user=target_user,
            target_object=target_object,
        )
    except Exception as exc:
        logger.exception("nospam guard failed at %s: %s", entrypoint, exc)
        return None


def _login_template_context(request, next_url=None, **extra):
    from apps.user.services import lunapassport as passport_svc
    ctx = {
        "next": next_url,
        "lunapassport_enabled": passport_svc.is_enabled(),
        "pending_passport": passport_svc.get_pending_profile(request),
    }
    ctx.update(extra)
    return ctx


@method_decorator(ratelimit(key=get_ip_limit_key,
                  rate='15/h', block=True), name='post')
@method_decorator(ratelimit(key='post:email',
                  rate='10/h', block=True), name='post')
class RateLimitedPasswordResetView(auth_views.PasswordResetView):
    form_class = CustomPasswordResetForm
    template_name = "user/password_reset_form.html"
    email_template_name = "user/password_reset_email.html"
    html_email_template_name = "user/password_reset_email_html.html"
    subject_template_name = "user/password_reset_subject.txt"


def login(request):
    ip = get_client_ip(request)
    user_agent = request.META.get('HTTP_USER_AGENT', '')

    if is_ip_banned(ip):
        return render(request, "banned_ip.html", {"admin_email": settings.ADMIN_EMAIL}, status=403)

    if request.user.is_authenticated:
        return redirect("home")

    next_url = request.GET.get("next") or request.POST.get("next")

    if request.method == "POST":
        username_val = request.POST.get(
            "login") or request.POST.get("username")
        password_val = request.POST.get("password")
        if not allow_password_attempt(request, username_val):
            messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
            return render(request, "login_splash.html", _login_template_context(request, next_url), status=429)
        clear_totp_challenge(request)
        nospam_decision = _run_nospam(
            request=request,
            entrypoint="login",
            username=username_val or "",
        )
        if nospam_decision and nospam_decision.should_block:
            messages.error(request, _("VIEW_LOGIN_INVALID_CREDENTIALS"))
            return render(
                request, "login_splash.html", _login_template_context(
                    request, next_url), status=403)
        if nospam_decision is None and _should_deny_on_nospam_error():
            messages.error(request, _("VIEW_LOGIN_INVALID_CREDENTIALS"))
            return render(
                request, "login_splash.html", _login_template_context(
                    request, next_url), status=503)

        form_data = {"username": username_val, "password": password_val}
        form = AuthenticationForm(request, data=form_data)

        if form.is_valid():
            user = form.get_user()
            user_nospam_decision = _run_nospam(
                request=request,
                entrypoint="login",
                user=user,
                email=user.email,
                username=user.username,
                target_user=user,
            )
            if user_nospam_decision and user_nospam_decision.should_block:
                messages.error(request, _("VIEW_LOGIN_INVALID_CREDENTIALS"))
                return render(
                    request, "login_splash.html", _login_template_context(
                        request, next_url), status=403)
            if user_nospam_decision is None and _should_deny_on_nospam_error():
                messages.error(request, _("VIEW_LOGIN_INVALID_CREDENTIALS"))
                return render(
                    request, "login_splash.html", _login_template_context(
                        request, next_url), status=503)
            ban = active_bans().filter(user=user).first()
            if ban:
                reason = ban.reason
                if not ban.is_permanent and ban.expires_at:
                    reason += f" (до {ban.expires_at:%d.%m.%Y %H:%M})"
                messages.error(request, _("VIEW_LOGIN_BANNED_REASON") % {"reason": reason})
                return render(request, "login_splash.html", _login_template_context(request, next_url))

            if user.totp_enabled:
                start_totp_challenge(request, user, next_url)
                return redirect("two_factor_attempt")

            dj_login(request, user)

            UserActivityLog.objects.create(
                user=user, ip=ip, action="login_save_ip")

            process_login_notification.enqueue(
                user_id=user.id,
                ip=ip,
                user_agent=user_agent
            )

            from apps.user.views_passport import try_auto_bind_pending_after_login
            try_auto_bind_pending_after_login(request, user)

            if next_url and url_has_allowed_host_and_scheme(
                url=next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)

            messages.success(
                request, _("VIEW_LOGIN_SUCCESS") % {"username": user.username}
            )
            return redirect("home")
        else:
            messages.error(request, _("VIEW_LOGIN_INVALID_CREDENTIALS"))

    return render(
        request,
        "login_splash.html",
        _login_template_context(request, next_url),
    )


@require_POST
def logout(request):
    dj_logout(request)
    return redirect("/index.php")


@ratelimit(key=get_ip_limit_key, rate='20/10m', block=True)
def register(request):
    invite_obj = None

    if not config.REGISTRATION_IS_ENABLED:
        if request.user.is_authenticated:
            return redirect("home")
        return render(request, "register.html")

    if config.INVITES_ON_REGISTER:
        invite_code = request.session.get("allowed_invite_code")

        if not invite_code:
            return redirect("invite_code")

        try:
            invite_obj = InviteToken.objects.get(code=invite_code)
        except InviteToken.DoesNotExist:
            del request.session["allowed_invite_code"]
            return redirect("invite_code")

    if request.method == "POST":
        if request.user.is_authenticated:
            return redirect("home")
        ip = get_client_ip(request)
        if is_ip_banned(ip):
            return render(request, "banned_ip.html", {"admin_email": settings.ADMIN_EMAIL}, status=403)
        raw_username = request.POST.get("username", "").lower().strip()
        raw_email = request.POST.get("email", "").lower().strip()
        raw_invite_code = request.session.get("allowed_invite_code", "")
        if not config.INVITES_ON_REGISTER:
            raw_invite_code = request.POST.get("code", "").strip()
        nospam_decision = _run_nospam(
            request=request,
            entrypoint="register",
            email=raw_email,
            username=raw_username,
            invite_code=raw_invite_code,
        )
        if nospam_decision and nospam_decision.should_block:
            return redirect("502_error")
        if nospam_decision is None and _should_deny_on_nospam_error():
            return redirect("502_error")
        from .utils import get_cached_blacklist
        blacklist = get_cached_blacklist()
        is_blocked = False

        is_blocked = any(
            re.search(item.word, raw_username)
            if item.is_regex
            else item.word.lower() in raw_username
            for item in blacklist
        )
        if is_blocked:
            return redirect("502_error")
        form = UserRegistrationForm(request.POST, request=request)
        if form.is_valid():
            if not config.INVITES_ON_REGISTER and raw_invite_code:
                invite_form = InviteCodeForm({"code": raw_invite_code})
                if not invite_form.is_valid():
                    for error in invite_form.errors.get("code", []):
                        form.add_error("code", error)
                    return render(
                        request,
                        "register_on.html",
                        {"form": form, "invite_obj": None},
                    )
                invite_obj = InviteToken.objects.get(code=raw_invite_code)
            if config.INVITES_ON_REGISTER and invite_obj:
                if not validate_invite_limit(invite_obj.owner):
                    return redirect("invite_code")
            user = form.save(commit=False)
            if invite_obj:
                user.invited_by = invite_obj.owner
            user.save()
            post_create_nospam_decision = _run_nospam(
                request=request,
                entrypoint="register",
                user=user,
                email=user.email,
                username=user.username,
                invite_code=raw_invite_code,
                target_user=user,
            )
            if post_create_nospam_decision and post_create_nospam_decision.action == "delete":
                dj_logout(request)
                return redirect("502_error")
            if post_create_nospam_decision and post_create_nospam_decision.action == "ban":
                dj_logout(request)
                return redirect("502_error")
            if post_create_nospam_decision is None and _should_deny_on_nospam_error():
                dj_logout(request)
                return redirect("502_error")
            if config.INVITES_ON_REGISTER:
                request.session.pop("allowed_invite_code", None)
            user_group = Group.objects.get(name="Пользователи")
            user.groups.add(user_group)
            UserActivityLog.objects.create(
                user=user, ip=get_client_ip(request), action="register_save_ip"
            )
            from apps.core.logger import TelegramLogger

            TelegramLogger.user_registered(user, source="site", ip=ip)
            user.backend = "django.contrib.auth.backends.ModelBackend"
            dj_login(request, user)
            from apps.user.views_passport import try_auto_bind_pending_after_login
            try_auto_bind_pending_after_login(request, user)
            send_notification.enqueue(
                user_id=user.id,
                title_key="NOTIF_WELCOME_TITLE",
                content_key="NOTIF_WELCOME_DESCRIPTION",
                meta={"icon": "welcome.png"}
            )
            return redirect("home")
    else:
        if request.user.is_authenticated:
            return redirect("home")
        invite_code = None
        if config.INVITES_ON_REGISTER:
            invite_code = request.session.get("allowed_invite_code")
        form = UserRegistrationForm(request=request, invite_code=invite_code)
    return render(
        request, "register_on.html", {
            "form": form, "invite_obj": invite_obj})


def profile(request):
    id = request.GET.get("id")

    if id:
        obj = get_integer_object_or_404(User, id=id)
    else:
        if not request.user.is_authenticated:
            raise Http404(
                "No ID provided and you (maybe; or you just have a problem with your cookie) is anonymous"
            )
        obj = get_integer_object_or_404(User, id=request.user.id)
    apps_count = Application.objects.filter(public_app_filter(), user=obj).count()
    badges = obj.badge_list
    active_ban = active_bans().filter(user=obj).first()
    from apps.marketplace.models import Review
    from django.core.paginator import Paginator

    act = request.GET.get("act")
    reviews_page = None
    recent_reviews = None
    profile_collection_items = None
    profile_collections_count = 0

    is_profile_owner = request.user.is_authenticated and (
        request.user.id == obj.id or request.user.is_staff
    )

    if act == "show_reviews":
        if is_profile_owner:
            reviews_list = Review.objects.filter(user=obj)
        else:
            reviews_list = Review.objects.filter(user=obj, status=Review.STATUS_APPROVED)
        reviews_list = reviews_list.filter(public_app_filter("application__")).select_related(
            'application',
            'user').order_by('-created_at')
        paginator = Paginator(reviews_list, 5)
        page_number = request.GET.get("page")
        reviews_page = paginator.get_page(page_number)
    elif act == "show_collections":
        from django.db.models import Count
        from apps.marketplace.models import Collection

        is_owner = request.user.is_authenticated and request.user.id == obj.id
        collections_qs = Collection.objects.filter(owner=obj).annotate(
            items_count=Count("items", filter=public_app_filter("items__application__"))
        ).order_by("-is_system", "-updated_at")
        if not is_owner:
            collections_qs = collections_qs.filter(is_public=True)
        profile_collection_items = []
        for col in collections_qs:
            if col.is_system and col.items_count == 0:
                continue
            profile_collection_items.append(
                {
                    "collection": col,
                    "mosaic": col.mosaic_icons(4),
                    "saves_count": col.favorites.count(),
                    "apps_count": col.items_count,
                    "is_owner": is_owner,
                }
            )
        profile_collections_count = len(profile_collection_items)
    else:
        if is_profile_owner:
            recent_qs = Review.objects.filter(user=obj)
        else:
            recent_qs = Review.objects.filter(user=obj, status=Review.STATUS_APPROVED)
        recent_reviews = recent_qs.filter(public_app_filter("application__")).select_related(
            'application', 'user').order_by('-created_at')[:5]

    return render(
        request,
        "profile.html",
        context={
            "obj": obj,
            "apps_count": apps_count,
            "active_ban": active_ban,
            "badges": badges,
            "act": act,
            "reviews_page": reviews_page,
            "recent_reviews": recent_reviews,
            "profile_collection_items": profile_collection_items,
            "profile_collections_count": profile_collections_count,
        },
    )


@login_required
def profile_settings(request):
    user = request.user
    forms = {
        "profile_form": ProfileUpdateForm(instance=user),
        "avatar_form": AvatarUpdateForm(instance=user),
        "del_acc_form": PasswordConfirmationForm(user=user),
        "cdn_base_url": getattr(request, 'geo_domains', {}).get('SPIRE_URL', settings.LUNASPIRE_URL),
        "is_developer": request.user.groups.filter(name="Разработчики").exists(),
        "dev_status_enabled": config.DEVELOPER_REGISTRATION_IS_ENABLED,
    }
    if request.method == "POST":
        form_type = request.POST.get("form_type")

        if form_type == "profile":
            proposed_username = request.POST.get("username", "")
            decision = _run_nospam(
                request=request,
                entrypoint="profile_username",
                user=user,
                email=user.email,
                username=proposed_username,
                target_user=user,
            )
            if decision and decision.should_block:
                messages.error(request, _("ERROR_ACCESS_DENIED_PROFILE"))
                return redirect("settings")
            if decision is None and _should_deny_on_nospam_error():
                messages.error(request, _("ERROR_ACCESS_DENIED_PROFILE"))
                return redirect("settings")
            forms["profile_form"] = ProfileUpdateForm(
                request.POST, instance=user)
            if forms["profile_form"].is_valid():
                forms["profile_form"].save()
                messages.success(request, _("INFO_PROFILE_IS_UPDATED"))
                return redirect("settings")
            else:
                for field, errors in forms["profile_form"].errors.items():
                    for error in errors:
                        messages.error(request, error)
        elif form_type == "avatar":
            # initialize form
            forms["avatar_form"] = AvatarUpdateForm(
                request.POST, request.FILES, instance=user, user=user)

            if forms["avatar_form"].is_valid():
                forms["avatar_form"].save()

                messages.success(request, _("INFO_AVATAR_WAS_UPLOADED"))
                return redirect("settings")
            else:
                # print errors via messages.error form
                for field, errors in forms["avatar_form"].errors.items():
                    for error in errors:
                        messages.error(request, error)
        elif form_type == "init_delete":
            request.session["can_view_delete_page"] = True
            return redirect("delete_account")
    return render(request, "settings.html", forms)


@login_required
def settings_ui(request):
    from apps.marketplace.services.home import (
        HOME_LAYOUT_COMPACT,
        HOME_LAYOUT_RICH,
        VALID_HOME_LAYOUTS,
    )

    from apps.user.forms import ThemePreferenceForm

    user = request.user
    if request.method == "POST" and request.POST.get("action") == "theme":
        form = ThemePreferenceForm(request.POST, current_theme=user.theme)
        if form.is_valid():
            user.theme = form.cleaned_data["theme"]
            user.save(update_fields=["theme"])
            messages.success(request, _("INFO_THEME_UPDATED"))
        else:
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
        return redirect("settings_ui")

    if request.method == "POST":
        layout = request.POST.get("home_view", "")
        if layout in VALID_HOME_LAYOUTS:
            user.home_layout = layout
            user.save(update_fields=["home_layout"])
            messages.success(request, _("INFO_HOME_LAYOUT_UPDATED"))
            response = redirect("settings_ui")
            response.set_cookie(
                "home_layout",
                layout,
                max_age=365 * 24 * 60 * 60,
                path="/",
                httponly=True,
                samesite="Lax",
            )
            return response
        messages.error(request, _("ERROR_HOME_LAYOUT_INVALID"))
        return redirect("settings_ui")

    current = getattr(user, "home_layout", None) or HOME_LAYOUT_RICH
    if current not in VALID_HOME_LAYOUTS:
        current = HOME_LAYOUT_RICH
    return render(
        request,
        "settings_ui.html",
        {
            "home_layout": current,
            "HOME_LAYOUT_RICH": HOME_LAYOUT_RICH,
            "HOME_LAYOUT_COMPACT": HOME_LAYOUT_COMPACT,
        },
    )


@login_required
def dev_status(request):
    user = request.user
    is_developer = request.user.groups.filter(name="Разработчики").exists()
    has_pending_request = DevRequestsModel.objects.filter(
        user=request.user).exists()
    # initialize the form
    if request.method == "POST":
        decision = _run_nospam(
            request=request,
            entrypoint="dev_status",
            user=user,
            email=request.POST.get("mail", ""),
            username=user.username,
            target_user=user,
        )
        if decision and decision.should_block:
            messages.error(request, _("ERROR_ACCESS_DENIED_PROFILE"))
            return redirect("home")
        if decision is None and _should_deny_on_nospam_error():
            messages.error(request, _("ERROR_ACCESS_DENIED_PROFILE"))
            return redirect("home")
        form = DevStatusForm(request.POST, instance=user)
        if form.is_valid():
            # save model data
            form.save()
            # get cleaned data
            cd = form.cleaned_data

            # create DevRequestsModel entry
            DevRequestsModel.objects.create(
                user=user,
                github=cd.get("github"),
                mail=cd.get("mail"),
                about_you=cd.get("about_you"),
                why_you_choose_us=cd.get("why_you_choose_us"),
            )

            messages.success(request, _("INFO_APP_CREATE_REQUEST_WAS_SENT"))
            return redirect("home")
    else:
        form = DevStatusForm(instance=user)

    # render the template with the form
    return render(request,
                  "dev_add.html",
                  {"dev_request_form": form,
                   "is_developer": is_developer,
                   "has_pending_request": has_pending_request,
                   "registration_enabled_status": config.DEVELOPER_REGISTRATION_IS_ENABLED,
                   },
                  )


def critical_error(request):
    return render(request, "502.html")


@login_required
def delete_account(request):
    if request.session.get("impersonated_by"):
        return HttpResponseForbidden()
    if not request.session.get("can_view_delete_page"):
        messages.warning(request, _("ERROR_ACCESS_DENIED_PROFILE"))
        return redirect("settings")
    if request.method == "POST":
        form = PasswordConfirmationForm(request.user, request.POST)
        if form.is_valid():
            request.user.delete(force_policy=HARD_DELETE)
            logout(request)
            messages.success(request, _("INFO_ACCOUNT_WAS_DELETED"))
            return redirect("home")
    else:
        form = PasswordConfirmationForm(request.user)
    form.fields["password"].widget.attrs.update({"class": "input-text", "autocomplete": "current-password"})
    applications = Application.objects.filter(user=request.user)
    apps_loaded_count = applications.count()
    retained_apps_count = applications.filter(community_protected=True).count()
    invites = User.objects.filter(invited_by=request.user)
    return render(
        request,
        "del_acc.html",
        {"apps_count": apps_loaded_count, "retained_apps_count": retained_apps_count, "form": form, "invites": invites},
    )


@login_required
def invite_person(request):
    invite, created = InviteToken.objects.get_or_create(owner=request.user)
    invited_users_list = request.user.invited_users.all().order_by("-date_joined")

    from datetime import timedelta
    from django.utils import timezone

    time_threshold = timezone.now() - timedelta(days=int(config.MAX_INVITE_DAYS_LIMIT))
    recent_invites = request.user.invited_users.filter(
        date_joined__gte=time_threshold
    ).order_by("date_joined")

    recent_count = recent_invites.count()
    max_limit = int(config.MAX_INVITE_USES_COUNT)
    remaining_invites = max(0, max_limit - recent_count)

    can_invite = remaining_invites > 0
    next_invite_date = None

    if not can_invite and recent_invites.exists():
        oldest_recent = recent_invites.first()
        next_invite_date = oldest_recent.date_joined + \
            timedelta(days=int(config.MAX_INVITE_DAYS_LIMIT))

    limit_info_text = _("PAGE_INVITE_LIMIT_INFO") % {
        "limit": remaining_invites,
        "days": config.MAX_INVITE_DAYS_LIMIT
    }

    return render(
        request,
        "invite.html",
        {
            "invite_code": invite.refresh_code_if_expired(),
            "invited_users": invited_users_list,
            "limit_info_text": limit_info_text,
            "can_invite": can_invite,
            "next_invite_date": next_invite_date,
        },
    )


def invite_code(request):
    if not config.REGISTRATION_IS_ENABLED:
        return render(request, "register.html")
    if not config.INVITES_ON_REGISTER:
        return redirect("home")
    if request.user.is_authenticated:
        return redirect("home")
    if request.method == "POST":
        form = InviteCodeForm(request.POST)
        if form.is_valid():
            request.session["allowed_invite_code"] = form.cleaned_data["code"]
            request.session.modified = True
            request.session.save()
            return redirect("register")
        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, error)
    else:
        form = InviteCodeForm()

    return render(request, "invite_input.html", {"form": form})


@login_required
@require_modern_browser
def notifications(request):
    api_url = getattr(
        request,
        'geo_domains',
        {}).get(
        'SPIRE_URL',
        settings.LUNASPIRE_URL)
    if not api_url.startswith('http'):
        api_url = f"http://{api_url}"

    meta = NotificationService.get_notifications_meta(request.user.id)
    total_items = meta['total']

    dummy_list = range(total_items)
    paginator = Paginator(dummy_list, 10)

    page_number = request.GET.get('page', 1)
    try:
        page_obj = paginator.page(page_number)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    page_range = paginator.get_elided_page_range(
        page_obj.number, on_each_side=1, on_ends=1
    )

    # get or create notification token for the user
    context = {
        'page_obj': page_obj,
        'page_range': page_range,
        'total_unread': meta.get('total_unread', 0),
        'notify_token': NotificationService.get_receive_token(request.user.id),
        'api_url': api_url,
    }
    return render(request, "notifications.html", context)


def two_factor_attempt(request):
    user_id = request.session.get("2fa_user_id")
    next_url = request.session.get("2fa_next_url")

    started_at = request.session.get("2fa_started_at", 0)
    if not user_id or time.time() >= started_at + TOTP_WINDOW:
        clear_totp_challenge(request)
        return redirect("login")

    user = User.objects.filter(pk=user_id, is_active=True, totp_enabled=True).first()
    if not user or (
        active_bans().filter(user=user).exists() or is_ip_banned(get_client_ip(request))
        or user.get_session_auth_hash() != request.session.get("2fa_auth_hash")
    ):
        clear_totp_challenge(request)
        return redirect("login")

    if request.method == "POST":
        code = request.POST.get("2fa-code")
        if not allow_totp_attempt(user):
            clear_totp_challenge(request)
            return redirect("login")
        if verify_totp(user, code):
            dj_login(
                request,
                user,
                backend="django.contrib.auth.backends.ModelBackend")
            ip = get_client_ip(request)
            user_agent = request.META.get('HTTP_USER_AGENT', '')
            UserActivityLog.objects.create(
                user=user, ip=ip, action="login_save_ip")
            process_login_notification.enqueue(
                user_id=user.id,
                ip=ip,
                user_agent=user_agent
            )
            clear_totp_challenge(request)

            from apps.user.views_passport import try_auto_bind_pending_after_login
            try_auto_bind_pending_after_login(request, user)

            if next_url and url_has_allowed_host_and_scheme(
                url=next_url,
                allowed_hosts={request.get_host()},
                require_https=request.is_secure(),
            ):
                return redirect(next_url)

            messages.success(
                request,
                _("VIEW_LOGIN_SUCCESS") % {
                    "username": user.username})
            return redirect("home")
        failures = request.session.get("2fa_failures", 0) + 1
        messages.error(request, _("ERROR_2FA_INVALID_CODE"))
        if failures >= 5:
            clear_totp_challenge(request)
            return redirect("login")
        request.session["2fa_failures"] = failures
        return redirect("two_factor_attempt")

    return render(request, "2fa_attempt.html")


@login_required
def settings_security(request):
    user = request.user
    from apps.user.models import LunaPassportLink
    from apps.user.services import lunapassport as passport_svc

    passport_link = None
    pending_passport = None
    if passport_svc.is_enabled():
        passport_link = LunaPassportLink.objects.filter(user=user).first()
        pending_passport = passport_svc.get_pending_profile(request)
        if pending_passport and pending_passport.sign_in.lower() != user.email.lower():
            passport_svc.clear_pending_link(request)
            pending_passport = None

    forms = {
        "password_form": PasswordChangeForm(user=user),
        "email_form": EmailChangeForm(user=user),
        "user": user,
        "active_sessions": UserSession.objects.filter(user=user),
        "api_sessions": APISession.objects.filter(
            user=user, expires_at__gt=timezone.now(), revoked_at__isnull=True,
        ).order_by("-created_at"),
        "current_session_key": request.session.session_key,
        "is_new_session": False,
        "lunapassport_enabled": passport_svc.is_enabled(),
        "passport_link": passport_link,
        "pending_passport": pending_passport,
        "has_usable_password": user.has_usable_password(),
    }

    current_session = UserSession.objects.filter(
        session_key=request.session.session_key, user=user).first()
    if not current_session or (
            timezone.now() -
            current_session.created_at).total_seconds() < 86400:
        forms["is_new_session"] = True

    if request.method == "POST":
        if request.session.get("impersonated_by"):
            return HttpResponseForbidden()
        if forms["is_new_session"] and request.POST.get("form_type") in ("password", "email"):
            messages.error(
                request,
                "Ваше устройство (сессия) новое. В целях безопасности смена почты и пароля недоступны первые 24 часа.")
            return redirect("settings_security")

        form_type = request.POST.get("form_type")
        if form_type == "password":
            forms["password_form"] = PasswordChangeForm(
                request.POST, user=user)
            if forms["password_form"].is_valid():
                user.set_password(
                    forms["password_form"].cleaned_data["new_password"])
                user.save()
                update_session_auth_hash(request, user)
                messages.success(request, _("INFO_PASSWORD_WAS_CHANGED"))
                return redirect("settings_security")
            else:
                for field, errors in forms["password_form"].errors.items():
                    for error in errors:
                        messages.error(request, error)
        elif form_type == "email":
            forms["email_form"] = EmailChangeForm(request.POST, user=user)
            if forms["email_form"].is_valid():
                proposed_email = forms["email_form"].cleaned_data["new_email"]
                decision = _run_nospam(
                    request=request, entrypoint="profile_email", user=user,
                    email=proposed_email, username=user.username, target_user=user,
                )
                if (decision and decision.should_block) or (decision is None and _should_deny_on_nospam_error()):
                    messages.error(request, _("ERROR_ACCESS_DENIED_PROFILE"))
                    return redirect("settings_security")
                user.email = proposed_email
                user.save()
                messages.success(request, _("INFO_EMAIL_WAS_CHANGED"))
                return redirect("settings_security")
            else:
                for field, errors in forms["email_form"].errors.items():
                    for error in errors:
                        messages.error(request, error)
        elif form_type == "revoke_api_token":
            try:
                token_id = UUID(request.POST.get("token_id", ""))
            except ValueError:
                raise Http404
            if APISession.objects.filter(pk=token_id, user=user, revoked_at__isnull=True).update(
                revoked_at=timezone.now()
            ):
                messages.success(request, _("INFO_API_SESSION_REVOKED"))
            return redirect("settings_security")

    return render(request, "settings_security.html", forms)


@login_required
def settings_2fa_set(request):
    if request.session.get("impersonated_by"):
        return HttpResponseForbidden()
    user = request.user

    current_session = UserSession.objects.filter(
        session_key=request.session.session_key).first()
    if not current_session or (
            timezone.now() -
            current_session.created_at).total_seconds() < 86400:
        messages.error(
            request,
            "Ваше устройство (сессия) новое. Управление 2FA недоступно первые 24 часа.")
        return redirect("settings_security")

    if not request.session.get("2fa_sudo_mode"):
        if request.method == "POST":
            password = request.POST.get("password")
            if user.check_password(password):
                request.session["2fa_sudo_mode"] = True
                return redirect("settings_2fa_set")
            else:
                messages.error(request, _("ERROR_2FA_INVALID_PASSWORD"))
                return redirect("settings_2fa_set")
        return render(request, "2fa_password_confirm.html")

    if request.method == "POST":
        if request.POST.get("disable") == "1" and user.totp_enabled:
            user.totp_enabled = False
            user.totp_secret = None
            user.save()
            messages.success(request, _("INFO_2FA_DISABLED"))
            del request.session["2fa_sudo_mode"]
            return redirect("settings_security")

        code = request.POST.get("2fa-code")
        secret_key = request.session.get("2fa_pending_secret")
        if code and secret_key:
            totp = pyotp.TOTP(secret_key)
            if totp.verify(code):
                user.totp_secret = secret_key
                user.totp_enabled = True
                user.save()
                messages.success(request, _("INFO_2FA_ENABLED"))
                del request.session["2fa_sudo_mode"]
                if "2fa_pending_secret" in request.session:
                    del request.session["2fa_pending_secret"]
                return redirect("settings_security")
            else:
                messages.error(request, _("ERROR_2FA_INVALID_CODE"))
                return redirect("settings_2fa_set")

    context = _get_2fa_setup_context(request)
    return render(request, "2fa_set.html", context)


@login_required
@require_POST
def revert_impersonation(request):
    admin_id = request.session.get("impersonated_by")
    if admin_id:
        admin_user = get_integer_object_or_404(User, id=admin_id)
        can_impersonate = admin_user.is_superuser or (
            config.ALLOW_MODERATOR_LOGIN_AS_USER and admin_user.groups.filter(name="Модераторы").exists()
        )
        if (
            admin_user.is_staff and admin_user.is_active and can_impersonate
            and admin_user.get_session_auth_hash() == request.session.get("impersonator_auth_hash")
            and not active_bans().filter(user=admin_user).exists()
        ):
            target_user = request.user
            logger.info("User %s ended impersonation of user %s", admin_user.pk, target_user.pk)
            backend = request.session.pop("impersonator_backend", None)
            if backend not in settings.AUTHENTICATION_BACKENDS:
                return HttpResponseForbidden()
            return_url = request.session.pop("impersonator_return_url", None)
            dj_login(request, admin_user, backend=backend)
            if backend == "apps.user.auth.OIDCModel":
                request.session["oidc_identity_bound"] = True
            request.session.pop("impersonated_by", None)
            request.session.pop("impersonator_auth_hash", None)

            from apps.core.logger import TelegramLogger, record_admin_log

            record_admin_log(admin_user, target_user, "Выход из аккаунта пользователя")
            TelegramLogger.impersonation_ended(admin_user, target_user)

            if return_url:
                return redirect(return_url)

            host = request.get_host()
            if ":9088" in host:
                host = host.replace(":9088", ":8088")

            admin_path = getattr(settings, "ADMIN_URL", "admin")
            # If ADMIN_URL has HTTP:// inside it, it's a full URL.
            # In settings: ADMIN_URL = "lunas-office" or full URL.
            # wait, in settings.py: ADMIN_URL = os.getenv("ADMIN_URL", "admin")
            if admin_path.startswith("http"):
                admin_url = f"{admin_path}/user/user/"
            else:
                admin_url = f"{
                    request.scheme}://{host}/{admin_path}/user/user/"

            return redirect(admin_url)
    return redirect("home")


def admin_redirect(request):
    if not request.user.is_authenticated or not request.user.is_staff:
        raise Http404()

    host = request.get_host()
    if ":908" in host:
        host = host.replace(":908", ":808")

    admin_path = getattr(settings, "ADMIN_URL", None)
    if not admin_path:
        try:
            from constance import config
            admin_path = getattr(config, "ADMIN_URL", "admin")
        except Exception:
            admin_path = "admin"

    if admin_path.startswith("http://") or admin_path.startswith("https://"):
        admin_url = f"{admin_path.rstrip('/')}/"
    else:
        admin_path = admin_path.strip("/")
        admin_url = f"{request.scheme}://{host}/{admin_path}/"

    return redirect(admin_url)


def _get_2fa_setup_context(request):
    user = request.user
    if user.totp_enabled:
        return {"is_enabled": True}

    secret = request.session.get("2fa_pending_secret")
    if not secret:
        secret = pyotp.random_base32()
        request.session["2fa_pending_secret"] = secret

    totp_auth_url = pyotp.totp.TOTP(secret).provisioning_uri(
        name=user.email,
        issuer_name="LunaStore"
    )

    qr = qrcode.make(totp_auth_url)
    buffered = io.BytesIO()
    qr.save(buffered, format="PNG")
    qr_code_base64 = base64.b64encode(buffered.getvalue()).decode()

    return {
        "is_enabled": False,
        "secret_key": secret,
        "qr_code_base64": qr_code_base64
    }


@login_required
@require_POST
def terminate_session(request, session_pk):
    current_session = UserSession.objects.filter(
        session_key=request.session.session_key).first()
    if current_session and (
            timezone.now() -
            current_session.created_at).total_seconds() < 86400:
        messages.error(
            request,
            "Ваше устройство (сессия) новое. Управление сеансами недоступно первые 24 часа.")
        return redirect("settings_security")

    user_session = get_integer_object_or_404(
        UserSession, pk=session_pk, user=request.user)

    # Do not allow terminating the current session this way
    if user_session.session_key == request.session.session_key:
        messages.error(
            request,
            "Нельзя завершить текущую сессию отсюда. Воспользуйтесь выходом.")
        return redirect("settings_security")

    try:
        # Delete from Django session store
        Session.objects.filter(session_key=user_session.session_key).delete()
    except Exception:
        pass

    user_session.delete()
    messages.success(request, "Сеанс успешно завершен.")
    return redirect("settings_security")


def verify_human(request):
    from captcha.models import CaptchaStore
    from django.core.cache import cache
    from django.middleware.csrf import get_token
    from django.urls import reverse
    from django.utils import translation
    from apps.core.middleware import _get_or_create_ip_captcha_key, render_gate_template
    from apps.core.utils import get_safe_redirect_url
    from apps.user.services import lunapassport as passport_svc
    from apps.user.services.scraper_gate import (
        CAPTCHA_PASS_COOKIE_NAME,
        ScraperGateService,
        build_captcha_pass_token,
    )

    next_raw = request.POST.get("next") or request.GET.get("next") or "/index.php"
    next_url = get_safe_redirect_url(request, next_raw, fallback="/index.php")
    ip = get_client_ip(request) or ""

    if request.method != "POST":
        return redirect(next_url)

    captcha_0 = (request.POST.get("captcha_0") or "").strip()
    captcha_1 = (request.POST.get("captcha_1") or "").strip().lower()

    valid_captcha = False
    if captcha_0 and captcha_1:
        store = CaptchaStore.objects.filter(
            hashkey=captcha_0,
            expiration__gt=timezone.now(),
        ).first()
        if store is not None:
            if store.response.lower() == captcha_1:
                valid_captcha = True
            store.delete()

    cache_key = f"sg:capkey:{ip}"
    try:
        cache.delete(cache_key)
    except Exception:
        pass

    if valid_captcha:
        cfg = ScraperGateService.get_config()
        response = redirect(next_url)
        if cfg.captcha_pass_minutes > 0 and ip:
            token = build_captcha_pass_token(request, ip)
            response.set_cookie(
                CAPTCHA_PASS_COOKIE_NAME,
                token,
                max_age=cfg.captcha_pass_minutes * 60,
                httponly=True,
                samesite="Lax",
                secure=request.is_secure(),
            )
        return response

    new_key = _get_or_create_ip_captcha_key(ip) if ip else CaptchaStore.generate_key()
    passport_on = False
    try:
        passport_on = passport_svc.is_enabled()
    except Exception:
        pass

    return render_gate_template(
        "captcha_gate.html",
        {
            "LANGUAGE_CODE": translation.get_language() or "ru",
            "csrf_token": get_token(request),
            "next": next_url,
            "captcha_key": new_key,
            "captcha_image_url": reverse("captcha-image", kwargs={"key": new_key}),
            "lunapassport_enabled": passport_on,
            "admin_email": getattr(settings, "ADMIN_EMAIL", ""),
            "error_message": _("Неверный код с картинки. Попробуйте ещё раз."),
        },
        status=403,
        gate_tag="captcha",
    )
