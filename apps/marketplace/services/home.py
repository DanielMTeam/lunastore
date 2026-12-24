# assemble rich homepage context (ClickHouse + Postgres + Constance)

from __future__ import annotations

import logging
from typing import Any, Optional

from django.db.models import Avg, QuerySet
from django.http import HttpRequest

from apps.marketplace.models import Application, Category, HomeCategoryBlock
from apps.user.models import User

logger = logging.getLogger("marketplace")

HOME_LAYOUT_RICH = User.HOME_LAYOUT_RICH
HOME_LAYOUT_COMPACT = User.HOME_LAYOUT_COMPACT
VALID_HOME_LAYOUTS = frozenset({HOME_LAYOUT_RICH, HOME_LAYOUT_COMPACT})

# cap admin-configured block size so one section cannot pull hundreds of rows
MAX_CATEGORY_APPS_LIMIT = 24
HOME_POPULAR_POOL_LIMIT = 200


def resolve_home_layout(request: HttpRequest) -> str:
    # authenticated user preference wins; guests use cookie; default rich
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        layout = getattr(user, "home_layout", None) or HOME_LAYOUT_RICH
        if layout in VALID_HOME_LAYOUTS:
            return layout
    cookie = request.COOKIES.get("home_layout", "")
    if cookie in VALID_HOME_LAYOUTS:
        return cookie
    return HOME_LAYOUT_RICH


def public_apps_qs() -> QuerySet:
    return (
        Application.objects.filter(is_private=False, is_under_dmca=False, parent_app__isnull=True)
        .select_related("user")
        .prefetch_related("categories", "badges")
        .annotate(cached_avg_rating=Avg("reviews__rating"))
    )


def hydrate_apps_by_ids(
    app_ids: list[int],
    *,
    limit: Optional[int] = None,
    category: Optional[Category] = None,
) -> list[Application]:
    # preserve order of app_ids; skip missing/private
    if not app_ids:
        return []
    qs = public_apps_qs().filter(pk__in=app_ids)
    if category is not None:
        qs = qs.filter(categories=category)
    by_id = {app.pk: app for app in qs}
    ordered: list[Application] = []
    for app_id in app_ids:
        app = by_id.get(app_id)
        if app is not None:
            ordered.append(app)
        if limit is not None and len(ordered) >= limit:
            break
    return ordered


def _fill_latest_apps(
    apps: list[Application],
    *,
    limit: int,
    category: Optional[Category] = None,
) -> list[Application]:
    if len(apps) >= limit:
        return apps[:limit]
    existing = {app.pk for app in apps}
    qs = public_apps_qs().exclude(pk__in=existing)
    if category is not None:
        qs = qs.filter(categories=category)
    fillers = list(qs.order_by("-published")[: max(0, limit - len(apps))])
    return apps + fillers


def _fallback_latest_apps(limit: int = 1) -> list[Application]:
    return list(public_apps_qs().order_by("-published")[:limit])


def get_app_of_the_day() -> Optional[Application]:
    from constance import config

    override_id = int(getattr(config, "HOME_APP_OF_THE_DAY_ID", 0) or 0)
    if override_id > 0:
        apps = hydrate_apps_by_ids([override_id], limit=1)
        if apps:
            return apps[0]

    from apps.analytics.services import get_app_of_the_day_id

    try:
        app_id = get_app_of_the_day_id()
    except Exception:
        logger.exception("get_app_of_the_day_id failed")
        app_id = None

    if app_id:
        apps = hydrate_apps_by_ids([app_id], limit=1)
        if apps:
            return apps[0]

    fallback = _fallback_latest_apps(1)
    return fallback[0] if fallback else None


def get_for_you_apps(user_id: int, *, limit: int = 6) -> list[Application]:
    from apps.analytics.services import get_similar_app_ids

    try:
        ids = get_similar_app_ids(user_id, limit=limit)
    except Exception:
        logger.exception("get_similar_app_ids failed for user_id=%s", user_id)
        return []
    return hydrate_apps_by_ids(ids, limit=limit)


def get_apps_for_category(
    category: Category,
    *,
    limit: int = 4,
    days: int = 30,
    popular_ids: Optional[list[int]] = None,
) -> list[Application]:
    # rank by global download popularity, then keep apps in this category (Postgres M2M).
    # CH category_id is incomplete historically; membership filter is the source of truth.
    from apps.analytics.services import get_popular_apps

    limit = max(1, min(int(limit or 4), MAX_CATEGORY_APPS_LIMIT))
    if popular_ids is None:
        popular_ids = []
        try:
            popular = get_popular_apps(
                days=days,
                limit=max(limit * 20, 50),
                event_type="download",
            )
            popular_ids = [item["app_id"] for item in popular]
        except Exception:
            logger.exception(
                "get_popular_apps failed for category_id=%s", category.pk
            )

    apps = hydrate_apps_by_ids(
        popular_ids, limit=limit, category=category
    )
    return _fill_latest_apps(apps, limit=limit, category=category)


def get_editor_choice_block(
    *,
    limit: int = 3,
    popular_ids: Optional[list[int]] = None,
) -> Optional[dict[str, Any]]:
    from constance import config

    category_id = int(getattr(config, "HOME_EDITOR_CHOICE_CATEGORY_ID", 0) or 0)
    if category_id <= 0:
        return None
    try:
        category = Category.objects.get(pk=category_id)
    except Category.DoesNotExist:
        logger.warning("HOME_EDITOR_CHOICE_CATEGORY_ID=%s not found", category_id)
        return None
    apps = get_apps_for_category(category, limit=limit, popular_ids=popular_ids)
    if not apps:
        return None
    return {"category": category, "apps": apps}


def get_monthly_top_apps(
    *,
    limit: int = 4,
    popular_ids: Optional[list[int]] = None,
) -> list[Application]:
    from apps.analytics.services import get_popular_apps

    if popular_ids is None:
        popular_ids = []
        try:
            popular = get_popular_apps(days=30, limit=limit * 2, event_type="download")
            popular_ids = [item["app_id"] for item in popular]
        except Exception:
            logger.exception("get_popular_apps monthly failed")
    else:
        popular_ids = popular_ids[: max(limit * 10, 20)]

    apps = hydrate_apps_by_ids(popular_ids, limit=limit)
    return _fill_latest_apps(apps, limit=limit)


def get_category_blocks(
    *,
    popular_ids: Optional[list[int]] = None,
    blocks: Optional[list[HomeCategoryBlock]] = None,
) -> list[dict[str, Any]]:
    if blocks is None:
        blocks = list(
            HomeCategoryBlock.objects.filter(
                is_enabled=True,
                category__deleted__isnull=True,
            )
            .select_related("category")
            .order_by("sort_order", "id")
        )
    result: list[dict[str, Any]] = []
    for block in blocks:
        category = block.category
        if category is None or getattr(category, "deleted", None):
            continue
        apps_limit = max(1, min(block.apps_limit or 4, MAX_CATEGORY_APPS_LIMIT))
        apps = get_apps_for_category(category, limit=apps_limit, popular_ids=popular_ids)
        if not apps:
            continue
        total_count = Application.objects.filter(
            is_private=False,
            is_under_dmca=False,
            parent_app__isnull=True,
            categories=category,
        ).count()
        result.append(
            {
                "block": block,
                "category": category,
                "apps": apps,
                "total_count": total_count,
            }
        )
    return result


def build_rich_home_context(request: HttpRequest) -> dict[str, Any]:
    from apps.analytics.services import get_popular_apps

    categories = Category.objects.all()
    blocks = list(
        HomeCategoryBlock.objects.filter(
            is_enabled=True,
            category__deleted__isnull=True,
        )
        .select_related("category")
        .order_by("sort_order", "id")
    )
    pool_limit = max(
        HOME_POPULAR_POOL_LIMIT,
        max(
            (max(1, min(b.apps_limit or 4, MAX_CATEGORY_APPS_LIMIT)) * 20 for b in blocks),
            default=HOME_POPULAR_POOL_LIMIT,
        ),
    )
    popular_ids: list[int] = []
    try:
        popular = get_popular_apps(days=30, limit=pool_limit, event_type="download")
        popular_ids = [item["app_id"] for item in popular]
    except Exception:
        logger.exception("get_popular_apps home pool failed")

    context: dict[str, Any] = {
        "categories": categories,
        "home_layout": HOME_LAYOUT_RICH,
        "app_of_the_day": get_app_of_the_day(),
        "for_you_apps": [],
        "editor_choice": get_editor_choice_block(limit=3, popular_ids=popular_ids),
        "monthly_top_apps": get_monthly_top_apps(limit=2, popular_ids=popular_ids),
        "category_blocks": get_category_blocks(popular_ids=popular_ids, blocks=blocks),
    }
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        context["for_you_apps"] = get_for_you_apps(user.pk, limit=6)
    return context
