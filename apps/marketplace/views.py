from django.utils.http import content_disposition_header
from apps.marketplace.services.visibility import ensure_app_view_access, can_view_app, public_app_filter
import jwt
import logging
import os
import time
import urllib.parse
from constance import config
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.models import CHANGE
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import EmptyPage, PageNotAnInteger, Paginator
from django.http import Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import redirect, render
from apps.core.objects import get_integer_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _
from django.views.decorators.http import require_GET, require_POST
from django_smart_ratelimit import ratelimit
from apps.analytics.services import (
    get_app_analytics,
    track_app_download,
    track_app_rate,
    track_app_view,
)
from apps.core.utils import get_ip_limit_key, get_safe_redirect_url
from apps.core.search import (
    SearchService,
    SearchUnavailableError,
    is_query_too_short,
    normalize_query,
    parse_is_free,
    parse_optional_int,
)
from apps.core.search.fallback import application_text_query
from apps.core.search.pagination import MeilisearchPaginator
from apps.core.search.service import SEARCH_PAGE_SIZE
from apps.user.decorators import developer_required, require_modern_browser
from apps.user.models import User
from .decorators import guard_private_app
from .forms import (
    AppCreateForm,
    DelegatedAppEditForm,
    CommunityAccessConfirmationForm,
    CommunityAppEditForm,
    AppReportForm,
    DistributionCreateForm,
    DistributionEditForm,
    ProblemReportForm,
)
from .services.lunabox import notify_unfilled_lunabox_manifests
from .services.catalog import (
    CATALOG_MAX_ALL_ITEMS,
    parse_catalog_per_page,
    serialize_catalog_partial,
)
from .services.distributions import (
    can_submit_community_distribution,
    distribution_upload_context,
    filter_distributions_for_language,
)
from .services.distribution_metadata import eligible_dependency_distributions_qs, serialize_dependency_preview
from .services.moderation import auto_approve_request
from .services.access import can_manage_app, application_role, request_origin, accessible_app_ids
from django.db import transaction
from django.db.models import Avg, Case, Count, OuterRef, Prefetch, Subquery, Value, When
from .models import (
    AppCreateRequests,
    Application,
    ApplicationAccess,
    Category,
    Collection,
    CollectionItem,
    Distribution,
    AppEditRequests,
    DistributionCreateRequests,
    DistributionEditRequests,
    Review,
)
from .views_collections import collections
from constance import config
from .services.ai_moderation import moderate_review_text
from apps.core.logger import TelegramLogger, record_admin_log
from .services.reviews import (
    ReviewsDisabledError,
    can_delete_review_reply,
    can_moderate_review_replies,
    can_reply_to_review,
    submit_review,
)
from .tasks import moderate_review_task

logger = logging.getLogger(__name__)


def _format_legacy_date(value):
    return value.strftime("%d.%m.%Y %H:%M") if value else ""


# redirect to home (index.php) page from (/) page
def home_redirect(request):
    return redirect("/index.php")


# home page
def marketplace(request):
    from apps.marketplace.services.home import (
        HOME_LAYOUT_COMPACT,
        HOME_LAYOUT_RICH,
        build_rich_home_context,
        resolve_home_layout,
    )

    layout = resolve_home_layout(request)
    if layout == HOME_LAYOUT_COMPACT:
        categories = Category.objects.all()
        return render(
            request,
            "index.html",
            {"categories": categories, "home_layout": HOME_LAYOUT_COMPACT},
        )
    context = build_rich_home_context(request)
    return render(request, "index_rich.html", context)


def _can_user_add_addon(parent_app, user):
    if not (
        user
        and user.is_authenticated
        and parent_app.has_addons
        and not parent_app.is_under_dmca
        and parent_app.parent_app_id is None
    ):
        return False
    if not (user.is_superuser or user.groups.filter(name="Разработчики").exists()):
        return False
    if parent_app.is_private:
        return can_manage_app(parent_app, user, "info")
    return True


def _build_query_string(params, exclude=()):
    copy = params.copy()
    for key in exclude:
        if key in copy:
            del copy[key]
    return copy.urlencode()


def _catalog_pagination_context(
    request,
    page_obj,
    per_page,
    *,
    extra_params=None,
    allow_show_all=True,
    allow_autoload=True,
):
    base_params = request.GET.copy()
    for key in ("page", "partial"):
        if key in base_params:
            del base_params[key]
    if extra_params:
        for key, value in extra_params.items():
            if value is not None:
                base_params[key] = value
    paginator_qs = base_params.urlencode()

    no_per_page = base_params.copy()
    if "per_page" in no_per_page:
        del no_per_page["per_page"]

    show_all_params = no_per_page.copy()
    show_all_params["per_page"] = "all"

    if not allow_autoload:
        catalog_autoload_enabled = False
    elif request.user.is_authenticated:
        catalog_autoload_enabled = bool(getattr(request.user, "catalog_autoload", True))
    else:
        catalog_autoload_enabled = True

    autoload_qs = paginator_qs
    return {
        "per_page": per_page,
        "allow_show_all": allow_show_all,
        "paginator_base_url": f"?{paginator_qs}" if paginator_qs else "?",
        "autoload_base_url": f"?{autoload_qs}&partial=1" if autoload_qs else "?partial=1",
        "show_all_url": f"?{show_all_params.urlencode()}" if allow_show_all else "",
        "catalog_autoload_enabled": catalog_autoload_enabled,
    }


def store_listing(request):
    # store.php?show=top — monthly popular apps listing
    valid_shows = frozenset({"top", "new"})
    valid_views = frozenset({"tiles", "list"})
    show = request.GET.get("show", "top")
    if show not in valid_shows:
        show = "top"
    page = request.GET.get("page")
    view_mode = request.GET.get("view", "tiles")
    if view_mode not in valid_views:
        view_mode = "tiles"

    from apps.analytics.services import get_popular_apps
    from apps.marketplace.services.home import hydrate_apps_by_ids, public_apps_qs

    if show == "top":
        popular = get_popular_apps(days=30, limit=100, event_type="download")
        popular_ids = [item["app_id"] for item in popular]
        apps = hydrate_apps_by_ids(popular_ids)
        if not apps:
            apps = public_apps_qs().order_by("-published")[:CATALOG_MAX_ALL_ITEMS]
        title = _("INDEX_MONTHLY_TOP_TITLE")
        description = _("INDEX_MONTHLY_TOP_DESC")
    else:
        apps = public_apps_qs().order_by("-published")[:CATALOG_MAX_ALL_ITEMS]
        title = _("INDEX_STORE_LISTING_TITLE")
        description = ""

    total_count = len(apps) if isinstance(apps, list) else apps.count()
    per_page, page_size = parse_catalog_per_page(request.GET.get("per_page"), total_count=total_count)
    paginator = Paginator(apps, page_size)
    page_obj = paginator.get_page(page)
    if request.GET.get("partial") == "1":
        return serialize_catalog_partial(
            request,
            template_name="includes/catalog_cards.html",
            context={"items": page_obj, "view_mode": view_mode, "button_style": "category"},
            page_obj=page_obj,
        )
    page_range = paginator.get_elided_page_range(
        number=page_obj.number, on_each_side=2, on_ends=1
    )
    context = {
        "page_obj": page_obj,
        "page_range": page_range,
        "name": title,
        "description": description,
        "view_mode": view_mode,
        "count": total_count,
        "show": show,
        "active_category": None,
        **_catalog_pagination_context(request, page_obj, per_page, extra_params={"show": show, "view": view_mode}),
    }
    return render(request, "store_listing.html", context)


def category(request):
    from .models import Platform
    platform_code = request.GET.get("platform", "")
    valid_views = frozenset({"tiles", "list"})
    id = request.GET.get("id")
    page = request.GET.get("page")
    view_mode = request.GET.get("view", "tiles")
    if view_mode not in valid_views:
        view_mode = "tiles"

    # get model objects
    obj_category = get_integer_object_or_404(Category, id=id)
    obj_apps = Application.objects.select_related("user").prefetch_related(
        "categories", "badges").annotate(
        cached_avg_rating=Avg('reviews__rating')).filter(
            public_app_filter(), parent_app__isnull=True, categories=obj_category).order_by("-published")
    if platform_code:
        obj_apps = obj_apps.filter(platforms__code=platform_code)

    total_count = obj_apps.count()
    per_page, page_size = parse_catalog_per_page(request.GET.get("per_page"), total_count=total_count)

    # paginator logic
    paginator = Paginator(obj_apps, page_size)
    page_obj = paginator.get_page(page)
    if request.GET.get("partial") == "1":
        return serialize_catalog_partial(
            request,
            template_name="includes/catalog_cards.html",
            context={"items": page_obj, "view_mode": view_mode, "button_style": "category"},
            page_obj=page_obj,
        )
    page_range = paginator.get_elided_page_range(
        number=page_obj.number, on_each_side=2, on_ends=1
    )

    context = {
        "page_obj": page_obj,
        "page_range": page_range,
        "active_category": obj_category,
        "name": obj_category.name,
        "view_mode": view_mode,
        "description": obj_category.description,
        "count": total_count,
        "platforms": Platform.objects.all(),
        "selected_platform": platform_code,
        **_catalog_pagination_context(
            request,
            page_obj,
            per_page,
            extra_params={"id": str(obj_category.id), "platform": platform_code, "view": view_mode},
        ),
    }
    return render(request, "category.html", context)


@guard_private_app
def app_addons(request):
    from .models import Platform

    parent_id = request.GET.get("id")
    parent_app = get_integer_object_or_404(
        Application.objects.select_related("user", "custom_theme"),
        id=parent_id,
    )
    if parent_app.parent_app_id:
        return redirect(f"{reverse('app_addons')}?id={parent_app.parent_app_id}")
    if parent_app.is_under_dmca:
        raise Http404

    request.app_custom_theme = parent_app.custom_theme if parent_app.custom_theme_id else None

    addons_qs = Application.objects.select_related("user").prefetch_related(
        "categories", "badges"
    ).annotate(
        cached_avg_rating=Avg("reviews__rating")
    ).filter(
        public_app_filter(check_parent=False),
        parent_app=parent_app,
    ).order_by("-published", "-pk")

    unfiltered_addons_count = addons_qs.count()
    if not parent_app.has_addons and unfiltered_addons_count == 0:
        raise Http404

    query = normalize_query(request.GET.get("q"))
    if query:
        addons_qs = addons_qs.rewrite(False).filter(application_text_query(query))

    platform_code = request.GET.get("platform", "")
    if platform_code:
        addons_qs = addons_qs.filter(platforms__code=platform_code)

    valid_views = frozenset({"tiles", "list"})
    view_mode = request.GET.get("view", "tiles")
    if view_mode not in valid_views:
        view_mode = "tiles"

    total_count = addons_qs.count()
    per_page, page_size = parse_catalog_per_page(request.GET.get("per_page"), total_count=total_count)
    paginator = Paginator(addons_qs, page_size)
    page_obj = paginator.get_page(request.GET.get("page"))

    if request.GET.get("partial") == "1":
        return serialize_catalog_partial(
            request,
            template_name="includes/catalog_cards.html",
            context={"items": page_obj, "view_mode": view_mode, "button_style": "search"},
            page_obj=page_obj,
        )

    page_range = paginator.get_elided_page_range(
        number=page_obj.number, on_each_side=2, on_ends=1
    )

    context = {
        "app": parent_app,
        "parent_app": parent_app,
        "app_id": parent_app.pk,
        "developer_id": parent_app.user_id,
        "developer_site": parent_app.developer_site,
        "icon_url": parent_app.icon_url,
        "slogan": parent_app.slogan,
        "description": parent_app.description,
        "is_addons_page": True,
        "app_addons_count": unfiltered_addons_count,
        "can_add_addon": _can_user_add_addon(parent_app, request.user),
        "can_propose_changes": can_submit_community_distribution(parent_app, request.user),
        "page_obj": page_obj,
        "page_range": page_range,
        "view_mode": view_mode,
        "query": query,
        "count": total_count,
        "platforms": Platform.objects.all(),
        "selected_platform": platform_code,
        **_catalog_pagination_context(
            request,
            page_obj,
            per_page,
            extra_params={
                "id": str(parent_app.pk),
                "platform": platform_code,
                "q": query,
                "view": view_mode,
            },
        ),
    }
    return render(request, "addons.html", context)


@guard_private_app
def app(request):
    id = request.GET.get("id")
    obj = get_integer_object_or_404(
        Application.objects.select_related("user", "custom_theme", "parent_app"),
        id=id,
    )
    request.app_custom_theme = obj.custom_theme if obj.custom_theme_id else None
    first_cat_id = obj.categories.values_list("id", flat=True).first()
    track_app_view(request, app_id=obj.pk, category_id=first_cat_id)
    app_dists = Distribution.objects.filter(
        app=obj, app__is_under_dmca=False
    ).order_by("-published", "-id")
    dist_filter = filter_distributions_for_language(app_dists)
    obj_dist = dist_filter.distributions[0] if dist_filter.distributions else None
    download_page_url = f"{reverse('download')}?id={obj.id}"

    addons_qs = Application.objects.filter(
        public_app_filter(check_parent=False), parent_app=obj
    ).select_related("user").prefetch_related("badges").annotate(
        cached_avg_rating=Avg("reviews__rating")
    ).order_by("-published", "-pk")
    addons_count = addons_qs.count() if obj.parent_app_id is None else 0
    addons_preview = list(addons_qs[:4]) if (obj.parent_app_id is None and (obj.has_addons or addons_count > 0)) else []
    can_add_addon = _can_user_add_addon(obj, request.user)

    # get all approved reviews for this app
    reviews = Review.objects.filter(
        application=obj,
        status=Review.STATUS_APPROVED,
    ).select_related("user", "developer_reply_by").order_by('-created_at')
    review_count = reviews.count()

    # calculate average rating
    avg_rating = reviews.aggregate(Avg('rating'))['rating__avg']
    avg_rating_display = round(avg_rating, 1) if avg_rating else "0,0"
    if avg_rating:
        avg_rating_display = str(avg_rating_display).replace(".", ",")

    # calculate css class for stars
    star_class = ""
    if avg_rating:
        rounded_val = round(avg_rating * 2) / 2
        star_class = "r" + str(rounded_val).replace(".5",
                                                    "_5").replace(".0", "")

    # get current user rating if logged in
    user_review = None
    if request.user.is_authenticated:
        user_review = Review.objects.filter(
            application=obj, user=request.user
        ).exclude(status=Review.STATUS_REJECTED).first()

    # set up paginator for reviews list
    page = request.GET.get("page", 1)
    paginator = Paginator(reviews, 10)
    page_obj = paginator.get_page(page)
    page_range = paginator.get_elided_page_range(
        number=page_obj.number, on_each_side=2, on_ends=1
    )

    is_liked = False
    likes_count = CollectionItem.objects.filter(
        application=obj, collection__is_system=True
    ).count()
    if request.user.is_authenticated:
        likes_collection = Collection.objects.filter(
            owner=request.user, is_system=True
        ).first()
        if likes_collection is not None:
            is_liked = CollectionItem.objects.filter(
                collection=likes_collection, application=obj
            ).exists()

    context = {
        "app_id": obj.id,
        "app": obj,
        "is_demo": obj.is_demo,
        "is_dmca": obj.is_under_dmca,
        "is_under_dmca": obj.is_under_dmca,
        "price": obj.price,
        "original_author": obj.original_author,
        "developer_site": obj.developer_site,
        "allow_reviews": obj.allow_reviews,
        "developer_id": obj.user_id,
        "download_page_url": download_page_url,
        "is_translated_to_current_lang": obj.is_translated_to_current_lang,
        "latest_distribution": obj_dist,
        "badges": obj.badges.all(),
        "icon_url": obj.icon_url,
        "title": obj.title,
        "slogan": obj.slogan,
        "description": obj.description,
        "screenshot_urls": obj.screenshot_urls,
        "developer_name": obj.user.username if obj.user else _("COMMUNITY_AUTHOR"),
        "can_propose_changes": can_submit_community_distribution(obj, request.user),
        "icon_path": obj.icon_path,
        "requirements": obj.requirements,
        "review_count": review_count,
        "avg_rating_display": avg_rating_display,
        "star_class": star_class,
        "user_review": user_review,
        "page_obj": page_obj,
        "page_range": page_range,
        "collection_saves_count": CollectionItem.objects.filter(application=obj).count(),
        "likes_count": likes_count,
        "is_liked": is_liked,
        "is_app_page": True,
        "is_app_developer": can_reply_to_review(request.user, obj),
        "can_delete_dev_reply": can_moderate_review_replies(request.user, obj),
        "parent_app": obj.parent_app,
        "addons_count": addons_count,
        "app_addons_count": addons_count,
        "addons_preview": addons_preview,
        "can_add_addon": can_add_addon,
    }
    return render(request, "storepage.html", context)


@guard_private_app
def download_list(request):
    app_id = request.GET.get("id")
    if not app_id:
        return redirect("home")

    app_obj = get_integer_object_or_404(
        Application.objects.select_related("custom_theme", "parent_app"),
        id=app_id,
    )
    request.app_custom_theme = app_obj.custom_theme if app_obj.custom_theme_id else None
    sort_field = request.GET.get("sort", "version")
    order = request.GET.get("order", "asc")
    show_all_languages = request.GET.get("lang") == "all"

    valid_fields = {"version": "version", "published": "published"}
    sort_field = sort_field if sort_field in valid_fields else "version"
    order = "desc" if order == "desc" else "asc"
    db_sort_field = valid_fields[sort_field]

    sort_prefix = "-" if order == "desc" else ""

    distributions = Distribution.objects.filter(app=app_obj, app__is_under_dmca=False).select_related(
        "platform"
    ).prefetch_related(
        "platforms",
        Prefetch(
            "dependencies",
            queryset=eligible_dependency_distributions_qs().order_by("id"),
            to_attr="visible_dependencies",
        ),
    ).order_by(
        f"{sort_prefix}{db_sort_field}"
    )

    lang_filter = filter_distributions_for_language(distributions, show_all=show_all_languages)
    filtered_distributions = lang_filter.distributions

    latest_dist = max(
        filtered_distributions,
        key=lambda d: (d.published, d.id),
        default=None,
    )
    latest_id = latest_dist.id if latest_dist else None

    dist_rows = []
    for dist in filtered_distributions:
        dist_rows.append(
            {
                "id": dist.id,
                "version": dist.version,
                "platforms": dist.display_platforms,
                "changelog": dist.changelog,
                "published": _format_legacy_date(dist.published),
                "is_latest": dist.id == latest_id,
                "link": dist.link,
                "has_download": dist.has_download,
                "is_external": dist.is_external,
                "language": dist.language,
                "language_label": dist.get_language_display(),
                "is_default": dist.is_default,
                "package_family_name": dist.package_family_name,
                "dependencies": [serialize_dependency_preview(dep) for dep in dist.visible_dependencies],
            }
        )

    page_num = request.GET.get("page", 1)
    paginator = Paginator(dist_rows, 10)

    try:
        page_obj = paginator.page(page_num)
    except PageNotAnInteger:
        page_obj = paginator.page(1)
    except EmptyPage:
        page_obj = paginator.page(paginator.num_pages)

    page_range = page_obj.paginator.get_elided_page_range(
        page_obj.number, on_each_side=1, on_ends=1
    )

    lang_qs = "&lang=all" if show_all_languages else ""
    sort_links = {}
    for field in ("version", "published"):
        next_order = "desc" if sort_field == field and order == "asc" else "asc"
        sort_links[field] = (
            f"{reverse('download')}?id={app_obj.id}&sort={field}&order={next_order}{lang_qs}"
        )

    toggle_lang_suffix = "" if show_all_languages else "&lang=all"
    toggle_lang_url = (
        f"{reverse('download')}?id={app_obj.id}&sort={sort_field}&order={order}{toggle_lang_suffix}"
    )
    app_addons_count = (
        Application.objects.filter(public_app_filter(check_parent=False), parent_app=app_obj).count()
        if app_obj.parent_app_id is None
        else 0
    )

    context = {
        "app": app_obj,
        "app_id": app_obj.id,
        "parent_app": app_obj.parent_app,
        "app_addons_count": app_addons_count,
        "developer_id": app_obj.user_id,
        "is_download_page": True,
        # pass proxy flag to template
        "is_proxy_enabled": getattr(config, 'ENABLE_DISTRIBUTION_PROXY', False),
        "icon_url": app_obj.icon_url,
        "is_demo": app_obj.is_demo,
        "is_under_dmca": app_obj.is_under_dmca,
        "slogan": app_obj.slogan,
        "description": app_obj.description,
        "developer_site": app_obj.developer_site,
        "distributions": page_obj,
        "page_range": page_range,
        "page_obj": page_obj,
        "manage_url": f"{reverse('manage_distributions')}?id={app_obj.id}",
        "current_sort": sort_field,
        "current_order": order,
        "sort_links": sort_links,
        "show_all_languages": show_all_languages,
        "hidden_languages_count": lang_filter.hidden_count,
        "used_default_fallback": lang_filter.used_default_fallback,
        "has_language_variants": lang_filter.has_language_variants,
        "active_language_code": lang_filter.active_language.upper(),
        "toggle_lang_url": toggle_lang_url,
        "owner_can_manage": request.user.is_authenticated
        and can_manage_app(app_obj, request.user, "files"),
        "can_submit_distribution": can_submit_community_distribution(app_obj, request.user),
        "app_link": f"/app.php?id={app_obj.id}",
    }
    return render(request, "download_list.html", context)


@developer_required
@require_modern_browser
@ratelimit(key=get_ip_limit_key, rate='10/5m', block=True)
def app_add(request):
    parent_id = request.GET.get("parent") or request.POST.get("parent_app")
    parent_app = None
    if parent_id:
        parent_app = get_integer_object_or_404(Application, id=parent_id)
        if parent_app.parent_app_id is not None or not parent_app.has_addons or parent_app.is_under_dmca:
            raise Http404
        if parent_app.is_private and not can_manage_app(parent_app, request.user, "info"):
            raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))

    if request.method == "POST":
        form = AppCreateForm(request.POST, request.FILES, user=request.user, parent_app=parent_app)
        if form.is_valid():
            app_request = form.save(commit=False)
            app_request.user = request.user
            if parent_app is not None:
                app_request.parent_app = parent_app
                app_request.has_addons = False
            app_request.save()
            form.save_m2m()

            if auto_approve_request(app_request):
                messages.success(request, _("MSG_TRUSTED_AUTO_APPROVED_APP"))
            else:
                messages.success(request, _("PAGE_ADDAPP_SUCCESS"))
            if parent_app is not None:
                return redirect(f"{reverse('app_addons')}?id={parent_app.pk}")
            return redirect("home")
        else:
            # print only system/global errors (e.g. if CDN token is invalid)
            for error in form.non_field_errors():
                messages.error(request, error)

            other_errors = {
                k: v for k,
                v in form.errors.items() if k not in [
                    '__all__',
                    'captcha']}

            if other_errors:
                messages.error(request, _("ERROR_CHECK_FORM"))
    else:
        form = AppCreateForm(parent_app=parent_app)

    template_name = "addon_add.html" if parent_app is not None else "app_add.html"
    context = {
        "form": form,
        "parent_app": parent_app,
        # this will go to JS for file upload handling (cdn_upload_url &
        # token_upload_url)
        "cdn_upload_url": f"{getattr(request, 'geo_domains', {}).get('SPIRE_URL', settings.LUNASPIRE_URL)}/cdn/upload",
        "token_upload_url": reverse("web-public-upload-token"),
    }
    if parent_app is not None:
        context.update({
            "app": parent_app,
            "app_id": parent_app.pk,
            "developer_id": parent_app.user_id,
            "developer_site": parent_app.developer_site,
            "app_addons_count": Application.objects.filter(
                public_app_filter(check_parent=False), parent_app=parent_app
            ).count(),
            "is_addons_page": True,
        })
    return render(request, template_name, context)


@login_required
def settings_apps(request):
    if getattr(request, 'rate_limit_exceeded', False):
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        return redirect(request.META.get('HTTP_REFERER', '/'))

    membership = ApplicationAccess.objects.filter(application_id=OuterRef("pk"), user=request.user)
    managed_apps = Application.objects.filter(
        pk__in=accessible_app_ids(request.user)
    ).select_related("parent_app").annotate(
        management_role=Case(
            When(user=request.user, then=Value("owner")),
            default=Subquery(membership.values("role")[:1]),
        ),
    )
    app_requests = AppCreateRequests.objects.filter(user=request.user).select_related("parent_app")
    total_app_requests = app_requests.count() + managed_apps.count()
    return render(
        request,
        "settings_apps.html",
        {
            "managed_apps": managed_apps,
            "app_requests": app_requests,
            "total_app_requests": total_app_requests,
        },
    )


@login_required
@require_modern_browser
@ratelimit(key=get_ip_limit_key, rate='20/3m', block=True)
def application_edit_info(request, pk):
    if getattr(request, 'rate_limit_exceeded', False):
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        return redirect(request.META.get('HTTP_REFERER', '/'))

    obj = get_integer_object_or_404(Application, pk=pk)
    is_proposal = not can_manage_app(obj, request.user)
    if is_proposal and not can_submit_community_distribution(obj, request.user):
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    form_class = CommunityAppEditForm if is_proposal else DelegatedAppEditForm
    if is_proposal and AppEditRequests.objects.filter(target_application=obj, status="pending").exists():
        messages.info(request, _("COMMUNITY_PENDING_PROPOSAL"))
        return redirect(reverse("app") + "?id=" + str(obj.pk))

    if request.method == "POST":
        form = form_class(
            target_app=obj,
            user=request.user,
            data=request.POST,
            files=request.FILES)

        if form.is_valid():
            # CDN validation above must finish before acquiring database locks.
            with transaction.atomic():
                current = get_integer_object_or_404(Application.objects.select_for_update(), pk=pk)
                if is_proposal:
                    if not can_submit_community_distribution(current, request.user):
                        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
                    if AppEditRequests.objects.filter(target_application=current, status="pending").exists():
                        messages.info(request, _("COMMUNITY_PENDING_PROPOSAL"))
                        return redirect(reverse("app") + "?id=" + str(current.pk))
                elif not can_manage_app(current, request.user) or application_role(current, request.user) != form.access_role:
                    raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
                if current.published != obj.published:
                    return HttpResponse(_("PAGE_ADMIN_APP_MSG_SAVE_ERROR"), status=409)
                obj = current
                form.target_app = current
                if not is_proposal:
                    direct_fields = []
                    if 'allow_reviews' in form.cleaned_data:
                        obj.allow_reviews = form.cleaned_data['allow_reviews']
                        direct_fields.append('allow_reviews')
                    if not obj.parent_app_id and 'has_addons' in form.cleaned_data:
                        obj.has_addons = form.cleaned_data['has_addons']
                        direct_fields.append('has_addons')
                    if direct_fields:
                        obj.save(update_fields=direct_fields)

                edit_request = form.save(commit=False)
                edit_request.user = request.user
                edit_request.request_origin = request_origin(current, request.user) if not is_proposal else "community"
                edit_request.save()
                form.save_m2m()
                edit_request.badges.set(current.badges.all())

                if auto_approve_request(edit_request):
                    messages.success(request, _("MSG_TRUSTED_AUTO_APPROVED_APP_EDIT"))
                else:
                    messages.success(request, _("PAGE_ADMIN_APP_MSG_SAVE_SUCCESS"))
            request.session.save()
            if is_proposal:
                return redirect(reverse("app") + "?id=" + str(obj.pk))
            return redirect("edit_app_info", pk=obj.pk)
        else:
            messages.error(request, _("PAGE_ADMIN_APP_MSG_SAVE_ERROR"))
            request.session.save()
    else:
        form = form_class(target_app=obj, user=request.user)

    return render(request,
                  "admin_app.html",
                  {"obj": obj,
                   "app": obj,
                   "form": form,
                   "is_edit_page": True,
                   "is_community_proposal": is_proposal,
                   "can_propose_changes": is_proposal,
                   "app_id": obj.pk,
                   "developer_id": obj.user_id,
                   "developer_site": obj.developer_site,
                   "cdn_upload_url": f"{getattr(request,
                                                'geo_domains',
                                                {}).get('SPIRE_URL',
                                                        settings.LUNASPIRE_URL)}/cdn/upload",
                   "cdn_token_url": reverse("web-public-upload-token"),
                   },
                  )


@login_required
@require_modern_browser
@ratelimit(key=get_ip_limit_key, rate='30/1m', block=True)
def application_stats(request, pk):
    if getattr(request, 'rate_limit_exceeded', False):
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        return redirect(request.META.get('HTTP_REFERER', '/'))

    obj = get_integer_object_or_404(Application, pk=pk)
    if not can_manage_app(obj, request.user, "stats"):
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    stats = get_app_analytics(app_id=obj.pk, days=30, chart_days=14)

    return render(
        request,
        "admin_app_stats.html",
        {
            "obj": obj,
            "app": obj,
            "stats": stats,
            "is_stats_page": True,
            "app_id": obj.pk,
            "developer_id": obj.user_id,
            "developer_site": obj.developer_site,
        },
    )


@login_required
@require_modern_browser
@ratelimit(key='user', rate='5/5m', skip_if=lambda request: request.method != 'POST', block=False)
@transaction.atomic
def community_access(request, pk):
    user_queryset = User.objects.select_for_update() if request.method == "POST" else User.objects
    confirmation_user = get_integer_object_or_404(user_queryset, pk=request.user.pk, is_active=True)
    app_queryset = Application.objects.select_for_update() if request.method == "POST" else Application.objects
    obj = get_integer_object_or_404(app_queryset, pk=pk)
    if not can_manage_app(obj, request.user, "community"):
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    rate_limited = request.method == "POST" and getattr(request, "rate_limit_exceeded", False)
    form = CommunityAccessConfirmationForm(
        confirmation_user,
        request.POST if request.method == "POST" and not rate_limited else None,
        initial={"enabled": "1" if obj.allow_community_distributions else "0"},
    )
    context = {
        "app": obj,
        "form": form,
        "app_id": obj.pk,
        "developer_id": obj.user_id,
        "developer_site": obj.developer_site,
        "is_edit_page": True,
    }
    if rate_limited:
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        return render(request, "community_access.html", context, status=429)
    if request.method == "POST" and form.is_valid():
        enabled = form.cleaned_data["enabled"] == "1"
        if enabled and (obj.is_private or obj.is_under_dmca):
            form.add_error(None, _("COMMUNITY_PUBLIC_APP_REQUIRED"))
        else:
            obj.allow_community_distributions = enabled
            obj.community_protected = obj.community_protected or enabled
            obj.save(update_fields=["allow_community_distributions", "community_protected"])
            messages.success(request, _("COMMUNITY_ACCESS_SAVED"))
            return redirect("edit_app_info", pk=obj.pk)
    if request.method == "POST":
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
    return render(request, "community_access.html", context)


def _search_suggest_response(request):
    query = normalize_query(request.GET.get("q"))
    if is_query_too_short(query):
        return JsonResponse({"apps": [], "users": []})

    try:
        limit = int(request.GET.get("limit", "8"))
    except (TypeError, ValueError):
        limit = 8
    limit = max(1, min(limit, 20))

    search_type = request.GET.get("type", "all")
    if search_type not in ("all", "apps", "users"):
        search_type = "all"

    try:
        data = SearchService.suggest(query, limit=limit, search_type=search_type)
    except SearchUnavailableError:
        return JsonResponse({"apps": [], "users": [], "error": "unavailable"}, status=503)

    from apps.core.media import spire_thumb_url

    for item in data.get("apps", ()):
        if item.get("icon_url"):
            item["icon_url"] = spire_thumb_url(item["icon_url"], "icon_sm")
    for item in data.get("users", ()):
        if item.get("avatar_url"):
            item["avatar_url"] = spire_thumb_url(item["avatar_url"], "avatar_sm")

    return JsonResponse(data)


@ratelimit(key=get_ip_limit_key, rate='60/1m', block=True)
def search(request):
    from .models import Platform
    if request.GET.get("mode") == "suggest":
        return _search_suggest_response(request)

    query = normalize_query(request.GET.get("q"))
    valid_views = frozenset({"tiles", "list"})
    view_mode = request.GET.get("view", "tiles")
    if view_mode not in valid_views:
        view_mode = "tiles"
    search_type = request.GET.get("type", "apps")
    if search_type not in ("apps", "users"):
        search_type = "apps"

    f_author = parse_optional_int(request.GET.get("author"))
    is_free = parse_is_free(request.GET.get("is_free"))
    f_category = parse_optional_int(request.GET.get("category"))
    platform_code = request.GET.get("platform", "")
    platform = Platform.objects.filter(code=platform_code).first() if platform_code else None

    categories = Category.objects.all()
    search_unavailable = False

    try:
        page_number = max(1, int(request.GET.get("page", 1)))
    except (TypeError, ValueError):
        page_number = 1
    per_page, page_size = parse_catalog_per_page(request.GET.get("per_page"), allow_all=False)
    offset = (page_number - 1) * page_size

    if search_type == "users":
        results_qs = User.objects.filter(is_active=True)
        meili_total = None
        if query:
            try:
                user_ids, meili_total = SearchService.search_user_ids(
                    query,
                    limit=page_size,
                    offset=offset,
                )
                results_qs = SearchService.order_queryset_by_ids(results_qs, user_ids)
            except SearchUnavailableError:
                search_unavailable = True
                results_qs = results_qs.none()
                meili_total = 0
        else:
            results_qs = results_qs.order_by("-id")
            paginator = Paginator(results_qs, page_size)
            page_obj = paginator.get_page(page_number)
    else:
        results_qs = Application.objects.select_related("user").prefetch_related(
            "categories", "badges").annotate(
            cached_avg_rating=Avg('reviews__rating')).filter(
            is_private=False,
            is_under_dmca=False,
            parent_app__isnull=True,
        )

        if f_category is not None:
            results_qs = results_qs.filter(categories__id=f_category)
        if platform_code:
            results_qs = results_qs.filter(platforms__code=platform_code)

        meili_total = None
        if query:
            try:
                app_ids, meili_total = SearchService.search_application_ids(
                    query,
                    limit=page_size,
                    offset=offset,
                    category_id=f_category,
                    platform_id=platform.pk if platform else (-1 if platform_code else None),
                    author_id=f_author,
                    is_free=is_free,
                )
                results_qs = SearchService.order_queryset_by_ids(results_qs, app_ids)
            except SearchUnavailableError:
                search_unavailable = True
                results_qs = results_qs.none()
                meili_total = 0
        else:
            if f_author is not None:
                results_qs = results_qs.filter(user_id=f_author)
            if is_free:
                results_qs = results_qs.filter(price=0)
            results_qs = results_qs.order_by("-id")
            paginator = Paginator(results_qs, page_size)
            page_obj = paginator.get_page(page_number)

    if query and meili_total is not None:
        paginator = MeilisearchPaginator(results_qs, page_size, meili_total)
        page_obj = paginator.get_page(page_number)

    if request.GET.get("partial") == "1":
        if search_type == "users":
            return serialize_catalog_partial(
                request,
                template_name="includes/search_user_rows.html",
                context={"items": page_obj, "query": query},
                page_obj=page_obj,
            )
        return serialize_catalog_partial(
            request,
            template_name="includes/catalog_cards.html",
            context={"items": page_obj, "view_mode": view_mode, "button_style": "search"},
            page_obj=page_obj,
        )

    url_params = _build_query_string(request.GET, exclude=("page", "partial"))
    url_params_no_view = _build_query_string(request.GET, exclude=("page", "partial", "view"))
    url_params_tabs = _build_query_string(request.GET, exclude=("page", "partial", "view", "type"))

    context = {
        "results": page_obj,
        "page_obj": page_obj,
        "query": query,
        "view_mode": view_mode,
        "search_type": search_type,
        "f_author": f_author if f_author is not None else "",
        "search_unavailable": search_unavailable,
        "url_params": url_params,
        "url_params_no_view": url_params_no_view,
        "url_params_tabs": url_params_tabs,
        "categories": categories,
        "platforms": Platform.objects.all(),
        "selected_platform": platform_code,
        **_catalog_pagination_context(request, page_obj, per_page, allow_show_all=False, allow_autoload=False),
    }
    return render(request, "search.html", context)


@ratelimit(key=get_ip_limit_key, rate='20/1m', block=True)
@login_required
def report_app(request):
    id = request.GET.get("id")
    obj = get_integer_object_or_404(Application.objects.select_related("parent_app"), id=id)
    ensure_app_view_access(obj, request.user, allow_self_dmca=True)

    if request.method == "POST":
        form = AppReportForm(request.POST)
        if form.is_valid():
            report = form.save(commit=False)
            report.user = request.user
            report.app = obj
            report.save()
            messages.success(request, _("PAGE_REPORTAPP_SUCCESS_MSG"))
            return redirect("home")
    else:
        form = AppReportForm()
    context = {
        "form": form,
        "app": obj,
        "app_id": id,
        "name": obj.title,
        "developer_site": obj.developer_site,
        "developer_id": obj.user_id,
        "is_report_page": True,
        "slogan": obj.slogan,
        "icon": obj.icon_url,
    }
    return render(request, "report_app.html", context)


@ratelimit(key=get_ip_limit_key, rate='20/1m', block=True)
@login_required
def report_problem(request):
    if request.method == "POST":
        form = ProblemReportForm(request.POST)
        if form.is_valid():
            report = form.save(commit=False)
            report.user = request.user
            report.save()
            messages.success(request, _("PAGE_REPORTPROBLEM_SUCCESS_MSG"))
            return redirect("home")
    else:
        form = ProblemReportForm()
    context = {
        "form": form,
        "is_report_page": True,
    }
    return render(request, "report_problem.html", context)


@require_GET
@login_required
@ratelimit(key=get_ip_limit_key, rate="60/1m", block=True)
def distribution_resolve(request):
    if getattr(request, "rate_limit_exceeded", False):
        return JsonResponse({"valid": False, "error": str(_("ERROR_RATE_LIMIT_EXCEEDED"))}, status=429)

    from django.core.exceptions import ValidationError
    from apps.marketplace.services.distribution_metadata import (
        get_allowed_reference_hosts,
        has_dependency_cycle,
        parse_distribution_reference,
        parse_positive_int,
    )

    query = request.GET.get("q", "")
    exclude_dist_id = parse_positive_int((request.GET.get("exclude_dist_id") or "").strip())

    try:
        kind, ref_id = parse_distribution_reference(
            query,
            allowed_hosts=get_allowed_reference_hosts(request),
        )
    except ValidationError as exc:
        return JsonResponse({"valid": False, "error": str(exc.messages[0])})

    if kind == "distribution":
        dist = eligible_dependency_distributions_qs().filter(pk=ref_id).first()
        if dist is None:
            return JsonResponse({"valid": False, "error": str(_("ERROR_DIST_DEP_NOT_FOUND"))})
        if exclude_dist_id and dist.pk == exclude_dist_id:
            return JsonResponse({"valid": False, "error": str(_("ERROR_DIST_DEP_SELF"))})
        if exclude_dist_id and has_dependency_cycle(exclude_dist_id, [dist.pk]):
            return JsonResponse({"valid": False, "error": str(_("ERROR_DIST_DEP_CYCLE"))})
        return JsonResponse({
            "valid": True,
            "kind": "distribution",
            "distribution": serialize_dependency_preview(dist),
        })

    app_obj = Application.objects.filter(public_app_filter(), pk=ref_id).first()
    if app_obj is None:
        return JsonResponse({"valid": False, "error": str(_("ERROR_DIST_DEP_NOT_FOUND"))})

    distributions = list(
        eligible_dependency_distributions_qs()
        .filter(app=app_obj)
        .order_by("-published", "-pk")[:30]
    )
    if exclude_dist_id:
        distributions = [d for d in distributions if d.pk != exclude_dist_id]
        # single bfs check first; fall back to per-item filtering only when a cycle exists
        if distributions and has_dependency_cycle(exclude_dist_id, [d.pk for d in distributions]):
            distributions = [d for d in distributions if not has_dependency_cycle(exclude_dist_id, [d.pk])]
    items = [serialize_dependency_preview(dist) for dist in distributions]
    if not items:
        return JsonResponse({"valid": False, "error": str(_("ERROR_DIST_DEP_APP_NO_DISTS"))})
    return JsonResponse({
        "valid": True,
        "kind": "app",
        "app": {
            "id": app_obj.pk,
            "title": app_obj.title,
            "icon_url": app_obj.icon_url,
        },
        "distributions": items,
    })


@require_GET
@login_required
@ratelimit(key=get_ip_limit_key, rate="60/1m", block=True)
def distribution_suggest_deps(request):
    if getattr(request, "rate_limit_exceeded", False):
        return JsonResponse({"valid": False, "error": str(_("ERROR_RATE_LIMIT_EXCEEDED"))}, status=429)

    from apps.marketplace.services.distribution_metadata import (
        parse_positive_int,
        suggest_dependencies_for_manifest,
    )

    deps = request.GET.getlist("dep")
    arch = (request.GET.get("arch") or "").strip()
    exclude_dist_id = parse_positive_int((request.GET.get("exclude_dist_id") or "").strip())

    suggestions = suggest_dependencies_for_manifest(
        deps,
        exclude_dist_id=exclude_dist_id,
        architecture=arch,
    )
    return JsonResponse({"valid": True, "suggestions": suggestions})


@login_required
@require_modern_browser
@ratelimit(key=get_ip_limit_key, rate='20/1m', block=True)
def distribution_create(request, app_id):
    app_obj = get_integer_object_or_404(Application, id=app_id)

    if can_manage_app(app_obj, request.user, "files"):
        return redirect(reverse("manage_distributions") +
                        "?id=" + str(app_obj.id))

    if application_role(app_obj, request.user) == "editor":
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    if app_obj.is_private:
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    if not (request.user.is_superuser or request.user.groups.filter(name="Разработчики").exists()):
        messages.error(request, _("ERROR_YOU_DONT_HAVE_DEVSTATUS"))
        return redirect("index")
    if not can_submit_community_distribution(app_obj, request.user):
        raise PermissionDenied(_("COMMUNITY_DISTRIBUTIONS_ARE_NOT_ALLOWED"))

    if DistributionCreateRequests.objects.filter(app=app_obj, user=request.user, status="pending").exists():
        messages.info(request, _("COMMUNITY_PENDING_PROPOSAL"))
        return redirect(reverse("download") + "?id=" + str(app_obj.pk))

    form = DistributionCreateForm(request.POST or None, request.FILES or None, user=request.user, app=app_obj)

    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            app_obj = get_integer_object_or_404(Application.objects.select_for_update(), id=app_id)
            if not can_submit_community_distribution(app_obj, request.user):
                raise PermissionDenied(_("COMMUNITY_DISTRIBUTIONS_ARE_NOT_ALLOWED"))
            if form.cleaned_data["platforms"].exclude(pk__in=app_obj.platforms.values("pk")).exists():
                return HttpResponse(_("ERROR_DIST_PLATFORM_UNSUPPORTED"), status=409)
            if DistributionCreateRequests.objects.filter(app=app_obj, user=request.user, status="pending").exists():
                messages.info(request, _("COMMUNITY_PENDING_PROPOSAL"))
                return redirect(reverse("download") + "?id=" + str(app_obj.pk))
            distribution_request = form.save(commit=False)
            distribution_request.app = app_obj
            distribution_request.user = request.user
            distribution_request.request_origin = "community"
            distribution_request.status = "pending"
            distribution_request.save()
            form.save_m2m()

        messages.success(request, _("PAGE_MANAGEDIST_CREATE_SUCCESS"))
        return redirect(reverse("download") +
                        "?id=" + str(app_obj.id))

    elif request.method == "POST" and not form.is_valid():
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, error)

    return render(
        request,
        "distribution_form.html",
        {
            "form": form,
            "app": app_obj,
            "app_id": app_obj.id,
            "is_edit_page": False,
            "download_list_url": reverse("download") + "?id=" + str(app_obj.id),
            **distribution_upload_context(request),
        },
    )


@login_required
@require_modern_browser
@ratelimit(key=get_ip_limit_key, rate='20/1m', block=True)
def manage_distributions(request):
    app_id = request.GET.get("id")
    app_obj = get_integer_object_or_404(Application, id=app_id)

    if not can_manage_app(app_obj, request.user, "files"):
        raise PermissionDenied("ERROR_YOURE_NOT_OWNER_OF_APP")

    distributions = Distribution.objects.filter(
        app=app_obj).select_related("platform").prefetch_related("platforms").order_by("-published")

    pending_requests = DistributionCreateRequests.objects.filter(
        app=app_obj, status="pending").order_by("-created_at")
    pending_edits = DistributionEditRequests.objects.filter(
        target_distribution__app=app_obj,
        status="pending").order_by("-created_at")

    form = DistributionCreateForm(request.POST or None, request.FILES or None, user=request.user, app=app_obj)

    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            app_obj = get_integer_object_or_404(Application.objects.select_for_update(), pk=app_obj.pk)
            if not can_manage_app(app_obj, request.user, "files"):
                raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
            if form.cleaned_data["platforms"].exclude(pk__in=app_obj.platforms.values("pk")).exists():
                return HttpResponse(_("ERROR_DIST_PLATFORM_UNSUPPORTED"), status=409)
            distribution = form.save(commit=False)
            distribution.app = app_obj
            distribution.user = request.user
            distribution.request_origin = request_origin(app_obj, request.user)
            distribution.save()
            form.save_m2m()
            if auto_approve_request(distribution):
                messages.success(request, _("MSG_TRUSTED_AUTO_APPROVED_DIST"))
            else:
                messages.success(request, _("PAGE_MANAGEDIST_CREATE_SUCCESS"))
        return redirect(reverse("manage_distributions") +
                        "?id=" + str(app_obj.id))
    elif request.method == "POST" and not form.is_valid():
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, error)

    # remind developers to fill in the lunabox manifest for old releases
    notify_unfilled_lunabox_manifests(request.user)

    dist_rows = []
    for dist in distributions:
        dist_rows.append({"id": dist.id,
                          "version": dist.version,
                          "platforms": dist.display_platforms,
                          "language": dist.language,
                          "language_label": dist.get_language_display(),
                          "is_default": dist.is_default,
                          "published": _format_legacy_date(dist.published),
                          "changelog": dist.changelog,
                          "edit_url": reverse("distribution_edit",
                                              kwargs={"dist_pk": dist.pk}),
                          "delete_url": reverse("distribution_delete",
                                                kwargs={"dist_pk": dist.pk}),
                          })

    page_num = request.GET.get("page", 1)
    paginator = Paginator(dist_rows, 10)

    try:
        page_obj = paginator.page(page_num)
    except (PageNotAnInteger, EmptyPage):
        page_obj = paginator.page(1)

    page_range = page_obj.paginator.get_elided_page_range(
        page_obj.number, on_each_side=1, on_ends=1
    )

    context = {"app": app_obj,
               "form": form,
               "distributions": page_obj,
               "developer_site": app_obj.developer_site,
               "developer_id": app_obj.user_id,
               "app_id": app_obj.id,
               "page_obj": page_obj,
               "is_edit_page": True,
               "page_range": page_range,
               "pending_requests": pending_requests,
               "pending_edits": pending_edits,
               **distribution_upload_context(request),
               "download_list_url": reverse("download") + "?id=" + str(app_obj.id),
               }
    return render(request, "manage_distributions.html", context)


@login_required
@require_modern_browser
@ratelimit(key=get_ip_limit_key, rate='20/1m', block=True)
def distribution_edit(request, dist_pk):
    distribution = get_integer_object_or_404(Distribution, pk=dist_pk)
    if application_role(distribution.app, request.user) == "editor":
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    is_proposal = not can_manage_app(distribution.app, request.user, "files")
    if is_proposal and not can_submit_community_distribution(distribution.app, request.user):
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    if is_proposal and DistributionEditRequests.objects.filter(
            target_distribution=distribution, status="pending").exists():
        messages.info(request, _("COMMUNITY_PENDING_PROPOSAL"))
        return redirect(reverse("download") + "?id=" + str(distribution.app_id))

    # collect initial data (including changelog translations)
    initial_data = {
        "version": distribution.version,
        "url": distribution.url,
        "language": distribution.language,
        "is_default": distribution.is_default,
        "lunabox_type": distribution.lunabox_type,
        "lunabox_path": distribution.lunabox_path,
        "package_family_name": distribution.package_family_name,
        "dependencies": list(distribution.dependencies.values_list("pk", flat=True)),
    }

    # automatically populate changelog translations
    for lang_code, lang_name in settings.LANGUAGES:
        lang_field = f"changelog_{lang_code}"
        short_lang_field = f"changelog_{lang_code.split('-')[0].lower()}"

        if hasattr(distribution, lang_field):
            initial_data[lang_field] = getattr(distribution, lang_field)
        elif hasattr(distribution, short_lang_field):
            initial_data[short_lang_field] = getattr(
                distribution, short_lang_field)

    # initialize form with initial data
    form = DistributionEditForm(
        request.POST or None,
        user=request.user,
        target_dist=distribution,
        initial=initial_data
    )

    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            app_obj = get_integer_object_or_404(Application.objects.select_for_update(), pk=distribution.app_id)
            current = get_integer_object_or_404(Distribution.objects.select_for_update(), pk=dist_pk, app=app_obj)
            if is_proposal:
                if not can_submit_community_distribution(app_obj, request.user):
                    raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
                if DistributionEditRequests.objects.filter(target_distribution=current, status="pending").exists():
                    messages.info(request, _("COMMUNITY_PENDING_PROPOSAL"))
                    return redirect(reverse("download") + "?id=" + str(app_obj.pk))
            elif not can_manage_app(app_obj, request.user, "files"):
                raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
            if current.published != distribution.published:
                return HttpResponse(_("PAGE_ADMIN_APP_MSG_SAVE_ERROR"), status=409)
            if form.cleaned_data["platforms"].exclude(pk__in=app_obj.platforms.values("pk")).exists():
                return HttpResponse(_("ERROR_DIST_PLATFORM_UNSUPPORTED"), status=409)
            distribution = current
            form.target_dist = current
            edit_req = form.save(commit=False)
            edit_req.app = app_obj
            edit_req.request_origin = "community" if is_proposal else request_origin(app_obj, request.user)
            edit_req.save()
            form.save_m2m()

            if auto_approve_request(edit_req):
                messages.success(request, _("MSG_TRUSTED_AUTO_APPROVED_DIST_EDIT"))
            else:
                messages.success(request, _("MSG_DIST_EDIT_REQ_SENT"))
        return redirect(
            reverse("download" if is_proposal else "manage_distributions") + "?id=" + str(distribution.app.id)
        )
    elif request.method == "POST" and not form.is_valid():
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, error)

    context = {
        "form": form,
        "app": distribution.app,
        "distribution": distribution,
        "developer_site": distribution.app.developer_site,
        "developer_id": distribution.app.user_id,
        "is_community_proposal": is_proposal,
        "app_id": distribution.app.id,
        "is_edit_page": True,
        **distribution_upload_context(request),
        "download_list_url": reverse("download") +
        "?id=" +
        str(
            distribution.app.id),
    }
    return render(request, "distribution_form.html", context)


def review_user_limit_key(request, *args, **kwargs):
    return f"{request.resolver_match.view_name}:user:{request.user.pk}"


@login_required
@ratelimit(key=review_user_limit_key, rate='60/1h', skip_if=lambda request: request.method != 'POST', block=False)
@ratelimit(key=get_ip_limit_key, rate='120/1h', skip_if=lambda request: request.method != 'POST', block=False)
def rate_app(request):
    if getattr(request, 'rate_limit_exceeded', False):
        app_id = request.GET.get("id") or request.POST.get("id")
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        if app_id:
            return redirect(f"{reverse('app')}?id={app_id}")
        return redirect("home")

    # save user rating here
    if request.method == "POST":
        app_id = request.GET.get("id") or request.POST.get("id")
        rating = request.POST.get("rating")

        # redirect if missing data
        if not app_id or not rating:
            return redirect("home")

        try:
            rating = int(rating)
            if rating < 1 or rating > 5:
                raise ValueError
        except ValueError:
            return redirect(f"{reverse('app')}?id={app_id}")

        # get the app object
        obj = get_integer_object_or_404(Application, id=app_id)

        if not can_view_app(obj, request.user):
            raise Http404

        try:
            result = submit_review(
                request.user,
                obj,
                rating=rating,
                text=request.POST.get("text") or "",
                request=request,
                moderate_fn=moderate_review_text,
            )
        except ReviewsDisabledError:
            messages.error(request, _("PAGE_APP_RATING_DISABLED"))
            return redirect(f"{reverse('app')}?id={app_id}")

        if result.outcome == "rejected":
            messages.error(request, _("PAGE_APP_REVIEW_REJECTED_GENERIC"))
        elif result.outcome == "approved":
            messages.success(request, _("PAGE_APP_REVIEW_APPROVED"))
        elif result.outcome == "pending":
            messages.info(request, _("PAGE_APP_REVIEW_PENDING"))
        else:
            messages.success(request, _("PAGE_APP_RATING_SUCCESS"))

        # go back to app page
        return redirect(f"{reverse('app')}?id={app_id}")
    return redirect("home")


@login_required
@require_POST
@ratelimit(key=review_user_limit_key, rate='60/1h', block=False)
def delete_review(request):
    if getattr(request, 'rate_limit_exceeded', False):
        review_id = request.POST.get("id")
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        if review_id:
            review = Review.objects.filter(id=review_id).first()
            if review:
                return redirect(f"{reverse('app')}?id={review.application.id}")
        return redirect("home")

    review_id = request.POST.get("id")
    if not review_id:
        return redirect("home")

    review = get_integer_object_or_404(Review, id=review_id)
    if review.user != request.user and not request.user.has_perm(
            "marketplace.delete_review"):
        messages.error(request, _("PAGE_APP_RATING_DELETE_DENIED"))
        return redirect(f"{reverse('app')}?id={review.application.id}")

    app = review.application
    app_id = app.id
    review.delete()
    app.update_rating_cache()
    messages.success(request, _("PAGE_APP_RATING_DELETE_SUCCESS"))

    next_url = get_safe_redirect_url(
        request,
        request.POST.get("next"),
        fallback=f"{reverse('app')}?id={app_id}",
    )
    return redirect(next_url)


@login_required
@require_POST
@ratelimit(key=review_user_limit_key, rate='30/1h', block=False)
def reply_review(request):
    if getattr(request, 'rate_limit_exceeded', False):
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        review_id = request.POST.get("review_id") or request.GET.get("id")
        if review_id:
            review = Review.objects.filter(id=review_id).select_related("application").first()
            if review:
                return redirect(f"{reverse('app')}?id={review.application.id}#rev{review.id}")
        return redirect("home")

    review_id = request.POST.get("review_id") or request.GET.get("id")
    if not review_id:
        return redirect("home")

    review = get_integer_object_or_404(
        Review.objects.select_related("application", "application__user", "user"),
        id=review_id,
    )

    if review.status != Review.STATUS_APPROVED:
        return HttpResponseForbidden(_("PAGE_APP_REVIEW_REPLY_DENIED"))

    if not can_reply_to_review(request.user, review.application):
        return HttpResponseForbidden(_("PAGE_APP_REVIEW_REPLY_DENIED"))

    reply_text = (request.POST.get("developer_reply") or "").strip()[:2000]
    if not reply_text:
        messages.error(request, _("PAGE_APP_REVIEW_REPLY_EMPTY"))
        return redirect(f"{reverse('app')}?id={review.application.id}#rev{review.id}")

    ai_enabled = getattr(config, "AI_MODERATION_ENABLED", True)
    if ai_enabled:
        mod_result = moderate_review_text(reply_text, app_title=review.application.title)
        if mod_result.decision == Review.STATUS_REJECTED:
            messages.error(request, _("PAGE_APP_REVIEW_REJECTED_GENERIC"))
            return redirect(f"{reverse('app')}?id={review.application.id}#rev{review.id}")

    is_edit = bool(review.developer_reply)
    is_owner = bool(review.application.user_id and request.user.pk == review.application.user_id)

    review.developer_reply = reply_text
    review.developer_reply_at = timezone.now()
    review.developer_reply_by = request.user
    review.save(update_fields=["developer_reply", "developer_reply_at", "developer_reply_by", "updated_at"])

    if not is_owner:
        action = "updated" if is_edit else "created"
        record_admin_log(
            request.user,
            review,
            f"staff developer reply {action}: {reply_text[:200]}",
            action_flag=CHANGE,
        )
        TelegramLogger.review_developer_reply(
            review=review,
            actor=request.user,
            action=action,
            reply_text=reply_text,
        )

    messages.success(request, _("PAGE_APP_REVIEW_REPLY_SUCCESS"))
    return redirect(f"{reverse('app')}?id={review.application.id}#rev{review.id}")


@login_required
@require_POST
@ratelimit(key=review_user_limit_key, rate='30/1h', block=False)
def delete_review_reply(request):
    if getattr(request, 'rate_limit_exceeded', False):
        messages.error(request, _("ERROR_RATE_LIMIT_EXCEEDED"))
        review_id = request.POST.get("review_id") or request.GET.get("id")
        if review_id:
            review = Review.objects.filter(id=review_id).select_related("application").first()
            if review:
                return redirect(f"{reverse('app')}?id={review.application.id}#rev{review.id}")
        return redirect("home")

    review_id = request.POST.get("review_id") or request.GET.get("id")
    if not review_id:
        return redirect("home")

    review = get_integer_object_or_404(
        Review.objects.select_related("application", "application__user", "user", "developer_reply_by"),
        id=review_id,
    )

    if not can_delete_review_reply(request.user, review):
        return HttpResponseForbidden(_("PAGE_APP_REVIEW_REPLY_DELETE_DENIED"))

    previous_reply = review.developer_reply
    is_owner = bool(review.application.user_id and request.user.pk == review.application.user_id)

    review.developer_reply = ""
    review.developer_reply_at = None
    review.developer_reply_by = None
    review.save(update_fields=["developer_reply", "developer_reply_at", "developer_reply_by", "updated_at"])

    if previous_reply and not is_owner:
        record_admin_log(
            request.user,
            review,
            "staff developer reply deleted",
            action_flag=CHANGE,
        )
        TelegramLogger.review_developer_reply(
            review=review,
            actor=request.user,
            action="deleted",
            reply_text=previous_reply,
        )

    messages.success(request, _("PAGE_APP_REVIEW_REPLY_DELETED"))
    return redirect(f"{reverse('app')}?id={review.application.id}#rev{review.id}")


@login_required
@require_modern_browser
@require_POST
@transaction.atomic
def distribution_delete(request, dist_pk):
    distribution = get_integer_object_or_404(Distribution, pk=dist_pk)
    app_obj = get_integer_object_or_404(Application.objects.select_for_update(), pk=distribution.app_id)
    if not can_manage_app(app_obj, request.user, "files"):
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))

    if request.method == "POST":
        distribution.delete()
        messages.success(request, _("Дистрибуция удалена"))
    else:
        messages.warning(request, _("Нужно подтвердить удаление через POST"))

    return redirect(reverse("manage_distributions") +
                    "?id=" + str(distribution.app.id))


def distribution_list_page(request, app_id):
    app_obj = get_integer_object_or_404(Application, id=app_id)
    if not can_view_app(app_obj, request.user):
        raise Http404
    distributions = app_obj.distributions.filter(
        deleted__isnull=True).order_by("-published")
    return render(
        request,
        "marketplace/download_list.html",
        {"app": app_obj, "distributions": distributions},
    )


def get_file_action(request, dist_pk):
    dist = get_integer_object_or_404(Distribution.objects.select_related("app"), pk=dist_pk)
    app = dist.app
    ensure_app_view_access(app, request.user, allow_self_dmca=False)
    return serve_distribution_download(request, dist)


def serve_distribution_download(request, dist):
    from apps.marketplace.services.distributions import resolve_distribution_download

    target = resolve_distribution_download(request, dist, allow_http_cdn=True)
    if target.is_cdn:
        return redirect(target.url)

    is_proxy_requested = request.GET.get('proxy') == '1'
    # proxy through nginx if enabled
    if is_proxy_requested and getattr(config, 'ENABLE_DISTRIBUTION_PROXY', False):
        parsed_url = urllib.parse.urlparse(target.url)
        path = parsed_url.path
        filename_root, ext = os.path.splitext(path)
        if not ext and parsed_url.fragment:
            filename_root, ext = os.path.splitext(parsed_url.fragment)

        # sanitize names
        app_name = "".join([c for c in dist.app.title if c.isalnum() or c in (
            " ", "-", "_")]).strip().replace(" ", "_")
        version = "".join([c for c in dist.version if c.isalnum() or c in (
            " ", "-", ".", "_")]).strip().replace(" ", "_")

        # build filename
        if ext:
            if version:
                filename = f"{app_name}_{version}{ext}"
            else:
                filename = f"{app_name}{ext}"
        else:
            # fallback to basename
            basename = os.path.basename(path)
            filename = basename if basename else f"{app_name}.download"

        # set proxy headers
        response = HttpResponse()
        response['X-Accel-Redirect'] = f'/_px/{target.url}'
        response['Content-Disposition'] = content_disposition_header(True, filename)
        return response

    # fallback to direct download
    return redirect(target.url)
