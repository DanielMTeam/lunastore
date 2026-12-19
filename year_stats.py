#!/usr/bin/env python3
"""
Standalone read-only year-end (or custom period) statistics generator for LunaStore.

Intended as a local helper script for preparing channel summary posts.
Supports local execution, `docker-compose.dev.yml`, and stdin piping into `docker-compose.selfhost.yml`:

    python year_stats.py --year 2026
    docker compose -f docker-compose.dev.yml exec web python year_stats.py --year 2026
    docker compose -f docker-compose.selfhost.yml exec -T lunastore python - --year 2026 < year_stats.py
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _resolve_project_root() -> Path:
    if "__file__" in globals():
        candidate = Path(__file__).resolve().parent
        if (candidate / "lunastore" / "settings.py").exists():
            return candidate
    cwd = Path.cwd().resolve()
    if (cwd / "lunastore" / "settings.py").exists():
        return cwd
    for parent in cwd.parents:
        if (parent / "lunastore" / "settings.py").exists():
            return parent
    return cwd


def _parse_iso_date(value: str) -> date:
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"Неверный формат даты {value!r}; ожидается YYYY-MM-DD"
        ) from exc


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    current_year = datetime.now(timezone.utc).year
    parser = argparse.ArgumentParser(
        prog="year_stats.py",
        description="Сбор годовой/периодной статистики LunaStore (PostgreSQL + ClickHouse) для итогового поста.",
    )
    parser.add_argument(
        "--year",
        type=int,
        default=None,
        help=f"Календарный год (UTC) для расчёта статистики за период (по умолчанию: {current_year}).",
    )
    parser.add_argument(
        "--from",
        dest="date_from",
        type=_parse_iso_date,
        default=None,
        help="Начальная дата периода включительно (YYYY-MM-DD, UTC).",
    )
    parser.add_argument(
        "--to",
        dest="date_to",
        type=_parse_iso_date,
        default=None,
        help="Конечная дата периода включительно (YYYY-MM-DD, UTC).",
    )
    parser.add_argument(
        "--all-time",
        action="store_true",
        help="Собрать статистику за всё время без ограничения по датам.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=10,
        help="Сколько позиций показывать в топ-списках (по умолчанию: 10).",
    )
    parser.add_argument(
        "--min-reviews",
        type=int,
        default=3,
        help="Минимум одобренных отзывов для топа приложений по рейтингу (по умолчанию: 3).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "markdown", "json"),
        default="text",
        help="Формат вывода: text, markdown или json (по умолчанию: text).",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default=None,
        help="Сохранить результат в файл (UTF-8).",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Не выводить отчёт в stdout (использовать вместе с --output).",
    )
    parser.add_argument(
        "--no-clickhouse",
        action="store_true",
        help="Пропустить запросы к ClickHouse (только PostgreSQL).",
    )
    parser.add_argument(
        "--ch-timeout",
        type=float,
        default=60.0,
        help="Таймаут запросов к ClickHouse в секундах (по умолчанию: 60.0).",
    )

    args = parser.parse_args(argv)

    if args.top < 1:
        parser.error("--top должен быть >= 1")
    if args.min_reviews < 1:
        parser.error("--min-reviews должен быть >= 1")
    if args.ch_timeout <= 0:
        parser.error("--ch-timeout должен быть > 0")
    if args.quiet and not args.output:
        parser.error("--quiet имеет смысл только вместе с --output")

    has_custom_range = args.date_from is not None or args.date_to is not None
    if args.all_time and (args.year is not None or has_custom_range):
        parser.error("--all-time нельзя совмещать с --year, --from или --to")
    if args.year is not None and has_custom_range:
        parser.error("--year нельзя совмещать с --from или --to")

    if args.all_time:
        args.start_utc = None
        args.end_utc = None
        args.period_label = "За всё время"
    elif has_custom_range:
        today_utc = datetime.now(timezone.utc).date()
        end_date = args.date_to or today_utc
        start_date = args.date_from or date(end_date.year, 1, 1)
        if start_date > end_date:
            parser.error(f"Дата --from ({start_date}) не может быть позже --to ({end_date})")
        args.start_utc = datetime.combine(start_date, time.min, tzinfo=timezone.utc)
        args.end_utc = datetime.combine(end_date + timedelta(days=1), time.min, tzinfo=timezone.utc)
        args.period_label = f"{start_date.isoformat()} — {end_date.isoformat()} (UTC)"
    else:
        target_year = args.year if args.year is not None else current_year
        args.start_utc = datetime(target_year, 1, 1, tzinfo=timezone.utc)
        args.end_utc = datetime(target_year + 1, 1, 1, tzinfo=timezone.utc)
        args.period_label = f"{target_year} год (UTC)"

    return args


def _bootstrap_django() -> None:
    project_root = _resolve_project_root()
    root_str = str(project_root)
    if root_str not in sys.path:
        sys.path.insert(0, root_str)
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "lunastore.settings")
    import django

    django.setup()


def _pct(part: int | float, whole: int | float, digits: int = 1) -> float:
    if not whole:
        return 0.0
    return round((float(part) / float(whole)) * 100.0, digits)


def _period_kwargs(
    field_name: str,
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> dict[str, Any]:
    if start_utc is None or end_utc is None:
        return {}
    return {
        f"{field_name}__gte": start_utc,
        f"{field_name}__lt": end_utc,
    }


def _safe_run(
    warnings: list[str],
    section_name: str,
    fn: Any,
    fallback: Any,
) -> Any:
    try:
        return fn()
    except Exception as exc:
        warnings.append(f"[{section_name}] {type(exc).__name__}: {exc}")
        return fallback


def _collect_applications_stats(
    start_utc: datetime | None,
    end_utc: datetime | None,
    top: int,
) -> dict[str, Any]:
    from django.conf import settings
    from django.contrib.admin.models import LogEntry
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Count, Exists, OuterRef, Q
    from apps.marketplace.models import (
        AppCreateRequests,
        Application,
        Category,
        Distribution,
        Platform,
    )
    from apps.marketplace.services.visibility import public_app_filter

    public_apps = Application.objects.filter(public_app_filter())
    downloadable_dist_q = Q(deleted__isnull=True) & (
        Q(cdn_file_id__isnull=False) | (Q(url__isnull=False) & ~Q(url=""))
    )
    has_download_subquery = Distribution.objects.filter(app_id=OuterRef("pk")).filter(
        downloadable_dist_q
    )
    annotated_public = public_apps.annotate(has_download=Exists(has_download_subquery))

    public_total = public_apps.count()
    public_with_downloads = annotated_public.filter(has_download=True).count()
    public_without_downloads = public_total - public_with_downloads

    public_non_demo = public_apps.filter(is_demo=False).count()
    public_demo = public_apps.filter(is_demo=True).count()
    public_free = public_apps.filter(price=0).count()
    public_paid = public_apps.filter(price__gt=0).count()
    public_community_allowed = public_apps.filter(allow_community_distributions=True).count()

    hidden_private = Application.objects.filter(is_private=True).count()
    hidden_dmca = Application.objects.filter(is_under_dmca=True).count()
    soft_deleted = Application.objects.deleted_only().count()
    total_in_db_including_deleted = Application.objects.all_with_deleted().count()

    # Platform breakdown (M2M: one app may support multiple platforms)
    platforms = list(Platform.objects.order_by("name").values("id", "code", "name"))
    plat_total_map = {
        row["platforms__id"]: row["cnt"]
        for row in public_apps.filter(platforms__isnull=False)
        .values("platforms__id")
        .annotate(cnt=Count("id", distinct=True))
        .order_by()
    }
    plat_dl_map = {
        row["platforms__id"]: row["cnt"]
        for row in annotated_public.filter(has_download=True, platforms__isnull=False)
        .values("platforms__id")
        .annotate(cnt=Count("id", distinct=True))
        .order_by()
    }
    by_platform = []
    for plat in platforms:
        pid = plat["id"]
        cnt = plat_total_map.get(pid, 0)
        dl_cnt = plat_dl_map.get(pid, 0)
        by_platform.append({
            "id": pid,
            "code": plat["code"],
            "name": plat["name"],
            "public_apps": cnt,
            "with_downloads": dl_cnt,
            "share_pct": _pct(cnt, public_total),
        })
    by_platform.sort(key=lambda item: (-item["public_apps"], item["name"]))

    apps_without_platform = public_apps.filter(platforms__isnull=True).count()
    multi_platform_apps = (
        public_apps.annotate(plat_cnt=Count("platforms", distinct=True))
        .filter(plat_cnt__gte=2)
        .count()
    )

    # Category breakdown
    categories = list(Category.objects.order_by("name").values("id", "name", "is_admin_only"))
    cat_total_map = {
        row["categories__id"]: row["cnt"]
        for row in public_apps.filter(categories__isnull=False)
        .values("categories__id")
        .annotate(cnt=Count("id", distinct=True))
        .order_by()
    }
    cat_dl_map = {
        row["categories__id"]: row["cnt"]
        for row in annotated_public.filter(has_download=True, categories__isnull=False)
        .values("categories__id")
        .annotate(cnt=Count("id", distinct=True))
        .order_by()
    }
    by_category = []
    for cat in categories:
        cid = cat["id"]
        cnt = cat_total_map.get(cid, 0)
        by_category.append({
            "id": cid,
            "name": cat["name"],
            "is_admin_only": cat["is_admin_only"],
            "public_apps": cnt,
            "with_downloads": cat_dl_map.get(cid, 0),
            "share_pct": _pct(cnt, public_total),
        })
    by_category.sort(key=lambda item: (-item["public_apps"], item["name"]))

    # Catalog translation coverage (title_<lang>)
    translations = []
    for lang_code, lang_name in getattr(settings, "LANGUAGES", ()):
        field_name = f"title_{lang_code}"
        if not hasattr(Application, field_name):
            continue
        translated_cnt = (
            public_apps.exclude(**{f"{field_name}__isnull": True})
            .exclude(**{field_name: ""})
            .count()
        )
        translations.append({
            "code": lang_code,
            "label": str(lang_name),
            "count": translated_cnt,
            "share_pct": _pct(translated_cnt, public_total),
        })

    # Period activity (approved AppCreateRequests are soft-deleted on approval, so check LogEntry + all_with_deleted)
    ct_app_create = ContentType.objects.get_for_model(AppCreateRequests)
    log_app_approved = LogEntry.objects.filter(
        content_type=ct_app_create,
        change_message__startswith="status approved:",
        **_period_kwargs("action_time", start_utc, end_utc),
    ).count()
    db_app_approved = AppCreateRequests.objects.all_with_deleted().filter(
        status="approved",
        **_period_kwargs("created_at", start_utc, end_utc),
    ).count()
    approved_create_requests_in_period = max(log_app_approved, db_app_approved)
    published_touched_in_period = public_apps.filter(
        **_period_kwargs("published", start_utc, end_utc),
    ).count()

    # Top authors by public apps count
    top_author_rows = (
        public_apps.filter(user__isnull=False, user__deleted__isnull=True)
        .values("user_id", "user__username", "user__is_trusted")
        .annotate(apps_count=Count("id", distinct=True))
        .order_by("-apps_count", "user__username")[:top]
    )
    top_authors = [
        {
            "user_id": row["user_id"],
            "username": row["user__username"],
            "is_trusted": bool(row["user__is_trusted"]),
            "apps_count": row["apps_count"],
        }
        for row in top_author_rows
    ]

    return {
        "public_total": public_total,
        "public_with_downloads": public_with_downloads,
        "public_without_downloads": public_without_downloads,
        "public_non_demo": public_non_demo,
        "public_demo": public_demo,
        "public_free": public_free,
        "public_paid": public_paid,
        "public_community_allowed": public_community_allowed,
        "hidden_private": hidden_private,
        "hidden_dmca": hidden_dmca,
        "soft_deleted": soft_deleted,
        "total_in_db_including_deleted": total_in_db_including_deleted,
        "apps_without_platform": apps_without_platform,
        "multi_platform_apps": multi_platform_apps,
        "by_platform": by_platform,
        "by_category": by_category,
        "translations": translations,
        "approved_create_requests_in_period": approved_create_requests_in_period,
        "published_touched_in_period": published_touched_in_period,
        "top_authors": top_authors,
    }


def _collect_distributions_stats(
    start_utc: datetime | None,
    end_utc: datetime | None,
    public_with_downloads: int,
) -> dict[str, Any]:
    from django.contrib.admin.models import LogEntry
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Count, Q
    from apps.marketplace.models import (
        Distribution,
        DistributionCreateRequests,
        Platform,
    )

    real_dists = Distribution.objects.filter(
        deleted__isnull=True,
        app__deleted__isnull=True,
        app__is_private=False,
        app__is_under_dmca=False,
    )
    downloadable_q = Q(cdn_file_id__isnull=False) | (Q(url__isnull=False) & ~Q(url=""))
    real_downloadable = real_dists.filter(downloadable_q)

    real_total = real_dists.count()
    real_downloadable_count = real_downloadable.count()
    real_cdn = real_dists.filter(cdn_file_id__isnull=False).count()
    real_external = real_dists.filter(
        cdn_file_id__isnull=True, url__isnull=False
    ).exclude(url="").count()
    real_no_download = real_total - real_downloadable_count

    real_with_pfn = (
        real_downloadable.exclude(package_family_name__isnull=True)
        .exclude(package_family_name="")
        .count()
    )
    real_with_dependencies = (
        real_downloadable.filter(dependencies__isnull=False).distinct().count()
    )

    lunabox_filled = 0
    lunabox_types: dict[str, int] = {}
    for manifest in (
        real_downloadable.values_list("lunabox_manifest", flat=True)
        .order_by("id")
        .iterator(chunk_size=1000)
    ):
        if isinstance(manifest, dict) and manifest.get("type"):
            lunabox_filled += 1
            mtype = str(manifest.get("type"))
            path = str(manifest.get("path") or "")
            if mtype == "program":
                resolved = "app_zip" if path else "program"
            elif mtype == "installer":
                resolved = "installer_zip" if path else "installer"
            else:
                resolved = mtype
            lunabox_types[resolved] = lunabox_types.get(resolved, 0) + 1

    all_active_dists_count = Distribution.objects.count()
    hidden_app_distributions = max(0, all_active_dists_count - real_total)
    soft_deleted = Distribution.objects.deleted_only().count()
    avg_per_public_app = (
        round(real_downloadable_count / public_with_downloads, 2)
        if public_with_downloads
        else 0.0
    )

    # Platform breakdown matching Distribution.display_platforms semantics
    all_platforms = list(Platform.objects.order_by("name").values("id", "code", "name"))
    dist_all_counts: dict[int, int] = {}
    dist_dl_counts: dict[int, int] = {}
    multi_platform_dists = 0
    dists_without_platform = 0

    for dist in (
        real_dists.select_related("platform")
        .prefetch_related("platforms")
        .order_by("id")
        .iterator(chunk_size=500)
    ):
        m2m_plats = list(dist.platforms.all())
        effective = m2m_plats or ([dist.platform] if dist.platform_id else [])
        seen_pids: set[int] = set()
        unique_plats = []
        for plat in effective:
            if plat and plat.pk not in seen_pids:
                seen_pids.add(plat.pk)
                unique_plats.append(plat)

        if not unique_plats:
            dists_without_platform += 1
        elif len(unique_plats) >= 2:
            multi_platform_dists += 1

        is_dl = bool(dist.cdn_file_id or (dist.url or "").strip())
        for plat in unique_plats:
            dist_all_counts[plat.pk] = dist_all_counts.get(plat.pk, 0) + 1
            if is_dl:
                dist_dl_counts[plat.pk] = dist_dl_counts.get(plat.pk, 0) + 1

    by_platform = []
    for plat in all_platforms:
        pid = plat["id"]
        dl_cnt = dist_dl_counts.get(pid, 0)
        all_cnt = dist_all_counts.get(pid, 0)
        by_platform.append({
            "id": pid,
            "code": plat["code"],
            "name": plat["name"],
            "downloadable": dl_cnt,
            "total_real": all_cnt,
            "share_pct": _pct(dl_cnt, real_downloadable_count),
        })
    by_platform.sort(key=lambda item: (-item["downloadable"], -item["total_real"], item["name"]))

    # Period creation & origin breakdown (DistributionCreateRequests are hard-deleted on approval, so check LogEntry)
    ct_dist_create = ContentType.objects.get_for_model(DistributionCreateRequests)
    log_dist_approved = LogEntry.objects.filter(
        content_type=ct_dist_create,
        change_message__startswith="status approved:",
        **_period_kwargs("action_time", start_utc, end_utc),
    ).count()
    approved_req_qs = DistributionCreateRequests.objects.all_with_deleted().filter(
        status="approved",
        **_period_kwargs("created_at", start_utc, end_utc),
    )
    approved_create_requests_in_period = max(log_dist_approved, approved_req_qs.count())
    approved_by_origin = {
        row["request_origin"]: row["cnt"]
        for row in approved_req_qs.values("request_origin").annotate(cnt=Count("id")).order_by()
    }
    published_touched_in_period = real_downloadable.filter(
        **_period_kwargs("published", start_utc, end_utc),
    ).count()

    return {
        "real_total": real_total,
        "real_downloadable": real_downloadable_count,
        "real_cdn": real_cdn,
        "real_external": real_external,
        "real_no_download": real_no_download,
        "real_with_pfn": real_with_pfn,
        "real_with_dependencies": real_with_dependencies,
        "real_with_lunabox_manifest": lunabox_filled,
        "lunabox_types": dict(sorted(lunabox_types.items(), key=lambda kv: (-kv[1], kv[0]))),
        "hidden_app_distributions": hidden_app_distributions,
        "soft_deleted": soft_deleted,
        "avg_per_public_app": avg_per_public_app,
        "multi_platform_dists": multi_platform_dists,
        "dists_without_platform": dists_without_platform,
        "by_platform": by_platform,
        "approved_create_requests_in_period": approved_create_requests_in_period,
        "approved_by_origin_in_period": approved_by_origin,
        "published_touched_in_period": published_touched_in_period,
    }


def _collect_users_stats(
    start_utc: datetime | None,
    end_utc: datetime | None,
) -> dict[str, Any]:
    from django.db.models import Count
    from django.db.models.functions import TruncMonth
    from apps.marketplace.models import Application
    from apps.marketplace.services.visibility import public_app_filter
    from apps.user.models import LunaPassportLink, OIDCIdentity, User
    from apps.user.services.bans import active_bans

    active_ban_user_ids = active_bans().values("user_id")
    real_users = User.objects.filter(is_active=True).exclude(pk__in=active_ban_user_ids)

    total_non_deleted = User.objects.count()
    real_active_non_banned = real_users.count()
    inactive = User.objects.filter(is_active=False).count()
    currently_banned = User.objects.filter(pk__in=active_ban_user_ids).distinct().count()
    soft_deleted = User.objects.deleted_only().count()

    period_join_q = _period_kwargs("date_joined", start_utc, end_utc)
    new_in_period_total = User.objects.filter(**period_join_q).count()
    new_in_period_real = real_users.filter(**period_join_q).count()

    monthly_total_map = {}
    for row in (
        User.objects.filter(**period_join_q)
        .annotate(month=TruncMonth("date_joined"))
        .values("month")
        .annotate(cnt=Count("id"))
        .order_by("month")
    ):
        if row["month"] is not None:
            monthly_total_map[row["month"].strftime("%Y-%m")] = row["cnt"]

    monthly_real_map = {}
    for row in (
        real_users.filter(**period_join_q)
        .annotate(month=TruncMonth("date_joined"))
        .values("month")
        .annotate(cnt=Count("id"))
        .order_by("month")
    ):
        if row["month"] is not None:
            monthly_real_map[row["month"].strftime("%Y-%m")] = row["cnt"]

    all_months = sorted(set(monthly_total_map) | set(monthly_real_map))
    new_by_month = [
        {
            "month": month_key,
            "total": monthly_total_map.get(month_key, 0),
            "real": monthly_real_map.get(month_key, 0),
        }
        for month_key in all_months
    ]

    active_login_in_period = real_users.filter(
        **_period_kwargs("last_login", start_utc, end_utc)
    ).count()

    developers_group = real_users.filter(groups__name="Разработчики").distinct().count()
    authors_with_public_apps = (
        Application.objects.filter(public_app_filter(), user__isnull=False)
        .values("user_id")
        .distinct()
        .count()
    )
    trusted_authors = real_users.filter(is_trusted=True).count()
    supporters_total = real_users.filter(is_supporter=True).count()
    supporters_by_level = {
        str(row["supporter_level"]): row["cnt"]
        for row in real_users.filter(is_supporter=True)
        .values("supporter_level")
        .annotate(cnt=Count("id"))
        .order_by("supporter_level")
    }

    staff_count = real_users.filter(is_staff=True).count()
    superusers_count = real_users.filter(is_superuser=True).count()
    moderators_group = real_users.filter(groups__name="Модераторы").distinct().count()
    totp_2fa_enabled = real_users.filter(totp_enabled=True).count()

    lunapassport_linked_total = LunaPassportLink.objects.count()
    lunapassport_linked_in_period = LunaPassportLink.objects.filter(
        **_period_kwargs("linked_at", start_utc, end_utc)
    ).count()
    oidc_linked_total = OIDCIdentity.objects.count()

    invited_total = User.objects.filter(invited_by__isnull=False).count()
    invited_in_period = User.objects.filter(
        invited_by__isnull=False, **period_join_q
    ).count()

    return {
        "total_non_deleted": total_non_deleted,
        "real_active_non_banned": real_active_non_banned,
        "inactive": inactive,
        "currently_banned": currently_banned,
        "soft_deleted": soft_deleted,
        "new_in_period_total": new_in_period_total,
        "new_in_period_real": new_in_period_real,
        "new_by_month": new_by_month,
        "active_login_in_period": active_login_in_period,
        "developers_group": developers_group,
        "authors_with_public_apps": authors_with_public_apps,
        "trusted_authors": trusted_authors,
        "supporters_total": supporters_total,
        "supporters_by_level": supporters_by_level,
        "staff_count": staff_count,
        "superusers_count": superusers_count,
        "moderators_group": moderators_group,
        "totp_2fa_enabled": totp_2fa_enabled,
        "lunapassport_linked_total": lunapassport_linked_total,
        "lunapassport_linked_in_period": lunapassport_linked_in_period,
        "oidc_linked_total": oidc_linked_total,
        "invited_total": invited_total,
        "invited_in_period": invited_in_period,
    }


def _collect_community_and_moderation_stats(
    start_utc: datetime | None,
    end_utc: datetime | None,
    top: int,
    min_reviews: int,
) -> dict[str, Any]:
    from django.contrib.admin.models import LogEntry
    from django.contrib.contenttypes.models import ContentType
    from django.db.models import Avg, Count, Q
    from apps.core.logger import AUTO_APPROVAL_MARKER
    from apps.marketplace.models import (
        AppCreateRequests,
        AppEditRequests,
        Application,
        AppReportRequests,
        Collection,
        CollectionFavorite,
        CollectionItem,
        DistributionCreateRequests,
        DistributionEditRequests,
        ProblemReportRequests,
        Review,
    )
    from apps.marketplace.services.visibility import public_app_filter
    from apps.user.models import DevRequestsModel, NoSpamEvent, UserBan

    # Reviews (hard-delete model)
    public_reviews = Review.objects.filter(
        status=Review.STATUS_APPROVED
    ).filter(public_app_filter("application__"))
    period_reviews = public_reviews.filter(**_period_kwargs("created_at", start_utc, end_utc))

    approved_total = public_reviews.count()
    approved_in_period = period_reviews.count()
    with_text_in_period = period_reviews.exclude(text="").count()
    avg_all_raw = public_reviews.aggregate(avg=Avg("rating"))["avg"]
    avg_period_raw = period_reviews.aggregate(avg=Avg("rating"))["avg"]

    rating_dist_map = {
        row["rating"]: row["cnt"]
        for row in period_reviews.values("rating").annotate(cnt=Count("id")).order_by()
    }
    rating_distribution_in_period = {
        str(stars): rating_dist_map.get(stars, 0) for stars in (5, 4, 3, 2, 1)
    }

    dev_replies_qs = public_reviews.exclude(developer_reply="")
    developer_replies_total = dev_replies_qs.count()
    if start_utc is not None and end_utc is not None:
        developer_replies_in_period = dev_replies_qs.filter(
            Q(developer_reply_at__isnull=False, **_period_kwargs("developer_reply_at", start_utc, end_utc))
            | Q(developer_reply_at__isnull=True, **_period_kwargs("updated_at", start_utc, end_utc))
        ).count()
    else:
        developer_replies_in_period = developer_replies_total

    pending_now = Review.objects.filter(status=Review.STATUS_PENDING).count()
    rejected_in_period = Review.objects.filter(
        status=Review.STATUS_REJECTED,
        **_period_kwargs("created_at", start_utc, end_utc),
    ).count()
    ai_moderated_in_period = Review.objects.filter(
        ai_score__isnull=False,
        **_period_kwargs("created_at", start_utc, end_utc),
    ).count()

    top_rated_apps = [
        {
            "id": app.pk,
            "title": app.title,
            "rating": round(float(app.rating_cache), 2),
            "reviews_count": app.reviews_count,
        }
        for app in Application.objects.filter(
            public_app_filter(),
            reviews_count__gte=min_reviews,
        ).order_by("-rating_cache", "-reviews_count", "title")[:top]
    ]

    # Collections & Likes
    custom_public_qs = Collection.objects.filter(is_system=False, is_public=True)
    custom_public_total = custom_public_qs.count()
    custom_public_created_in_period = custom_public_qs.filter(
        **_period_kwargs("created_at", start_utc, end_utc)
    ).count()
    custom_private_total = Collection.objects.filter(is_system=False, is_public=False).count()

    likes_qs = CollectionItem.objects.filter(
        collection__is_system=True,
        collection__deleted__isnull=True,
    ).filter(public_app_filter("application__"))
    likes_period_qs = likes_qs.filter(**_period_kwargs("added_at", start_utc, end_utc))
    likes_total = likes_qs.count()
    likes_in_period = likes_period_qs.count()

    custom_items_added_in_period = (
        CollectionItem.objects.filter(
            collection__is_system=False,
            collection__deleted__isnull=True,
            **_period_kwargs("added_at", start_utc, end_utc),
        )
        .filter(public_app_filter("application__"))
        .count()
    )

    favorites_qs = CollectionFavorite.objects.filter(
        collection__deleted__isnull=True,
        collection__is_system=False,
        collection__is_public=True,
    )
    favorites_total = favorites_qs.count()
    favorites_in_period = favorites_qs.filter(
        **_period_kwargs("created_at", start_utc, end_utc)
    ).count()

    top_liked_apps_in_period = [
        {
            "id": row["application_id"],
            "title": row["application__title"] or f"App #{row['application_id']}",
            "likes": row["likes"],
        }
        for row in likes_period_qs.values("application_id", "application__title")
        .annotate(likes=Count("id"))
        .order_by("-likes", "application__title")[:top]
    ]
    top_liked_apps_all_time = [
        {
            "id": row["application_id"],
            "title": row["application__title"] or f"App #{row['application_id']}",
            "likes": row["likes"],
        }
        for row in likes_qs.values("application_id", "application__title")
        .annotate(likes=Count("id"))
        .order_by("-likes", "application__title")[:top]
    ]
    top_favorited_collections = [
        {
            "id": col.pk,
            "title": col.title,
            "owner": col.owner.username if col.owner_id else "",
            "favorites": col.fav_count,
        }
        for col in custom_public_qs.select_related("owner")
        .annotate(fav_count=Count("favorites"))
        .filter(fav_count__gt=0)
        .order_by("-fav_count", "-updated_at")[:top]
    ]

    # Moderation queues (processed requests are soft/hard-deleted, so combine LogEntry + all_with_deleted)
    moderation_queues: dict[str, dict[str, int]] = {}
    total_decisions_in_period = 0
    for key, model in (
        ("app_create", AppCreateRequests),
        ("app_edit", AppEditRequests),
        ("dist_create", DistributionCreateRequests),
        ("dist_edit", DistributionEditRequests),
    ):
        ct = ContentType.objects.get_for_model(model)
        log_qs = LogEntry.objects.filter(
            content_type=ct,
            **_period_kwargs("action_time", start_utc, end_utc),
        )
        approved_log = log_qs.filter(change_message__startswith="status approved:").count()
        auto_approved = log_qs.filter(
            change_message__startswith="status approved:",
            change_message__contains=AUTO_APPROVAL_MARKER,
        ).count()
        rejected_log = log_qs.filter(change_message__startswith="status rejected:").count()

        db_qs = model.objects.all_with_deleted().filter(
            **_period_kwargs("created_at", start_utc, end_utc)
        )
        db_status_map = {
            row["status"]: row["cnt"]
            for row in db_qs.values("status").annotate(cnt=Count("id")).order_by()
        }
        approved = max(approved_log, db_status_map.get("approved", 0))
        rejected = max(rejected_log, db_status_map.get("rejected", 0))
        pending_now = model.objects.filter(status="pending").count()
        decisions = approved + rejected
        total_decisions_in_period += decisions
        moderation_queues[key] = {
            "total": decisions + pending_now,
            "decisions": decisions,
            "approved": approved,
            "auto_approved": auto_approved,
            "rejected": rejected,
            "pending": pending_now,
        }

    reports: dict[str, dict[str, int]] = {}
    for key, model, resolved_msg, dismissed_msg in (
        ("app_reports", AppReportRequests, "report resolved", "report dismissed"),
        ("problem_reports", ProblemReportRequests, "problem report resolved", "problem report dismissed"),
    ):
        ct = ContentType.objects.get_for_model(model)
        log_qs = LogEntry.objects.filter(
            content_type=ct,
            **_period_kwargs("action_time", start_utc, end_utc),
        )
        resolved_log = log_qs.filter(change_message=resolved_msg).count()
        dismissed_log = log_qs.filter(change_message=dismissed_msg).count()

        db_qs = model.objects.all_with_deleted().filter(
            **_period_kwargs("created_at", start_utc, end_utc)
        )
        db_status_map = {
            row["status"]: row["cnt"]
            for row in db_qs.values("status").annotate(cnt=Count("id")).order_by()
        }
        resolved = max(resolved_log, db_status_map.get("resolved", 0))
        dismissed = max(dismissed_log, db_status_map.get("dismissed", 0))
        pending_now = model.objects.filter(status="pending").count()
        reports[key] = {
            "total": resolved + dismissed + pending_now,
            "pending": pending_now,
            "resolved": resolved,
            "dismissed": dismissed,
        }

    dev_requests_active = DevRequestsModel.objects.count()

    # Security / noSpam
    nospam_qs = NoSpamEvent.objects.filter(**_period_kwargs("created_at", start_utc, end_utc))
    nospam_by_action = {
        row["action"]: row["cnt"]
        for row in nospam_qs.values("action").annotate(cnt=Count("id")).order_by()
    }
    bans_qs = UserBan.objects.filter(**_period_kwargs("created_at", start_utc, end_utc))

    return {
        "reviews": {
            "approved_total": approved_total,
            "approved_in_period": approved_in_period,
            "with_text_in_period": with_text_in_period,
            "avg_rating_all": round(float(avg_all_raw), 2) if avg_all_raw is not None else 0.0,
            "avg_rating_in_period": (
                round(float(avg_period_raw), 2) if avg_period_raw is not None else 0.0
            ),
            "rating_distribution_in_period": rating_distribution_in_period,
            "developer_replies_total": developer_replies_total,
            "developer_replies_in_period": developer_replies_in_period,
            "pending_now": pending_now,
            "rejected_in_period": rejected_in_period,
            "ai_moderated_in_period": ai_moderated_in_period,
            "top_rated_apps": top_rated_apps,
        },
        "collections": {
            "custom_public_total": custom_public_total,
            "custom_public_created_in_period": custom_public_created_in_period,
            "custom_private_total": custom_private_total,
            "likes_total": likes_total,
            "likes_in_period": likes_in_period,
            "custom_items_added_in_period": custom_items_added_in_period,
            "favorites_total": favorites_total,
            "favorites_in_period": favorites_in_period,
            "top_liked_apps_in_period": top_liked_apps_in_period,
            "top_liked_apps_all_time": top_liked_apps_all_time,
            "top_favorited_collections": top_favorited_collections,
        },
        "moderation": {
            "queues_in_period": moderation_queues,
            "total_decisions_in_period": total_decisions_in_period,
            "reports_in_period": reports,
            "dev_requests_active_in_queue": dev_requests_active,
        },
        "security": {
            "nospam_events_in_period": sum(nospam_by_action.values()),
            "nospam_by_action_in_period": {
                "ban": nospam_by_action.get("ban", 0),
                "delete": nospam_by_action.get("delete", 0),
                "log": nospam_by_action.get("log", 0),
            },
            "user_bans_in_period": bans_qs.count(),
            "user_bans_permanent_in_period": bans_qs.filter(is_permanent=True).count(),
            "user_bans_ip_in_period": bans_qs.filter(ban_by_ip=True).count(),
        },
    }


def _collect_clickhouse_stats(
    start_utc: datetime | None,
    end_utc: datetime | None,
    top: int,
    ch_timeout: float,
    warnings: list[str],
) -> dict[str, Any]:
    from django.conf import settings
    from apps.analytics.services import is_enabled as analytics_is_enabled
    from apps.marketplace.models import Application, Category, Collection
    from apps.marketplace.services.visibility import public_app_filter

    analytics_enabled_setting = False
    try:
        analytics_enabled_setting = bool(analytics_is_enabled())
    except Exception:
        analytics_enabled_setting = bool(getattr(settings, "ANALYTICS_ENABLED", False))

    host = getattr(settings, "CLICKHOUSE_HOST", "127.0.0.1")
    port = int(getattr(settings, "CLICKHOUSE_PORT", 8123))
    database = getattr(settings, "CLICKHOUSE_DATABASE", "lunastore_analytics")

    result: dict[str, Any] = {
        "available": False,
        "analytics_enabled_setting": analytics_enabled_setting,
        "host": host,
        "port": port,
        "database": database,
        "error": None,
        "tables": [],
        "app_events": None,
        "collection_events": None,
        "raw_events": None,
    }

    try:
        import clickhouse_connect
    except ImportError as exc:
        result["error"] = f"clickhouse-connect не установлен: {exc}"
        return result

    client = None
    try:
        client = clickhouse_connect.get_client(
            host=host,
            port=port,
            username=getattr(settings, "CLICKHOUSE_USER", "analytics"),
            password=getattr(settings, "CLICKHOUSE_PASSWORD", ""),
            database=database,
            secure=bool(getattr(settings, "CLICKHOUSE_SECURE", False)),
            connect_timeout=float(getattr(settings, "CLICKHOUSE_CONNECT_TIMEOUT", 2.0)),
            send_receive_timeout=float(ch_timeout),
        )
        ping_res = client.query("SELECT 1")
        if not ping_res.result_rows:
            result["error"] = "ClickHouse вернул пустой ответ на SELECT 1"
            return result
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    try:
        tables = {str(r[0]) for r in (client.query("SHOW TABLES").result_rows or [])}
        result["available"] = True
        result["tables"] = sorted(tables)

        params: dict[str, Any] = {
            "top": int(top),
            "fetch_limit": int(top * 3),
        }
        if start_utc is not None and end_utc is not None:
            time_cond = "event_time >= %(start)s AND event_time < %(end)s"
            params["start"] = start_utc
            params["end"] = end_utc
        else:
            time_cond = "1 = 1"

        actor_expr = (
            "if(user_id IS NOT NULL, concat('u:', toString(user_id)), concat('ip:', ip))"
        )
        valid_actor_cond = "(user_id IS NOT NULL OR ip != '')"

        # 1. analytics_app_events
        if "analytics_app_events" in tables:
            def _query_app_events() -> dict[str, Any]:
                cov_all = client.query(
                    "SELECT min(event_time), max(event_time), count() FROM analytics_app_events"
                ).result_rows
                cov_period = client.query(
                    f"""
                    SELECT
                        min(event_time),
                        max(event_time),
                        count(),
                        countIf(event_type = 'view'),
                        countIf(event_type = 'download'),
                        countIf(event_type = 'like'),
                        countIf(event_type = 'unlike'),
                        countIf(event_type = 'rate'),
                        countIf(event_type = 'add_to_collection'),
                        countIf(event_type = 'remove_from_collection'),
                        countIf(event_type = 'external_link'),
                        uniqIf({actor_expr}, {valid_actor_cond}),
                        uniqIf({actor_expr}, event_type = 'view' AND {valid_actor_cond}),
                        uniqIf({actor_expr}, event_type = 'download' AND {valid_actor_cond}),
                        uniqIf(user_id, user_id IS NOT NULL),
                        uniqIf(app_id, event_type = 'view'),
                        uniqIf(app_id, event_type = 'download'),
                        uniqIf(country, country != '')
                    FROM analytics_app_events
                    WHERE {time_cond}
                    """,
                    parameters=params,
                ).result_rows

                all_row = cov_all[0] if cov_all else (None, None, 0)
                p_row = cov_period[0] if cov_period else [None, None] + [0] * 16

                total_events = int(p_row[2] or 0)
                views = int(p_row[3] or 0)
                downloads = int(p_row[4] or 0)

                monthly_rows = client.query(
                    f"""
                    SELECT
                        toYYYYMM(event_time) AS month_ym,
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'download') AS downloads,
                        uniqIf({actor_expr}, {valid_actor_cond}) AS uniq_actors
                    FROM analytics_app_events
                    WHERE {time_cond}
                    GROUP BY month_ym
                    ORDER BY month_ym ASC
                    """,
                    parameters=params,
                ).result_rows
                monthly = []
                for r in monthly_rows:
                    ym = int(r[0] or 0)
                    month_str = f"{ym // 100:04d}-{ym % 100:02d}" if ym > 0 else "unknown"
                    monthly.append({
                        "month": month_str,
                        "views": int(r[1] or 0),
                        "downloads": int(r[2] or 0),
                        "unique_visitors": int(r[3] or 0),
                    })

                peak_view_rows = client.query(
                    f"""
                    SELECT toDate(event_time) AS dt, count() AS cnt
                    FROM analytics_app_events
                    WHERE event_type = 'view' AND {time_cond}
                    GROUP BY dt
                    ORDER BY cnt DESC, dt ASC
                    LIMIT 1
                    """,
                    parameters=params,
                ).result_rows
                peak_dl_rows = client.query(
                    f"""
                    SELECT toDate(event_time) AS dt, count() AS cnt
                    FROM analytics_app_events
                    WHERE event_type = 'download' AND {time_cond}
                    GROUP BY dt
                    ORDER BY cnt DESC, dt ASC
                    LIMIT 1
                    """,
                    parameters=params,
                ).result_rows

                top_dl_rows = client.query(
                    f"""
                    SELECT
                        app_id,
                        countIf(event_type = 'download') AS downloads,
                        countIf(event_type = 'view') AS views,
                        uniqIf({actor_expr}, event_type = 'download' AND {valid_actor_cond}) AS uniq_dl
                    FROM analytics_app_events
                    WHERE {time_cond}
                    GROUP BY app_id
                    HAVING downloads > 0
                    ORDER BY downloads DESC, views DESC
                    LIMIT %(fetch_limit)s
                    """,
                    parameters=params,
                ).result_rows

                top_view_rows = client.query(
                    f"""
                    SELECT
                        app_id,
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'download') AS downloads,
                        uniqIf({actor_expr}, event_type = 'view' AND {valid_actor_cond}) AS uniq_views
                    FROM analytics_app_events
                    WHERE {time_cond}
                    GROUP BY app_id
                    HAVING views > 0
                    ORDER BY views DESC, downloads DESC
                    LIMIT %(fetch_limit)s
                    """,
                    parameters=params,
                ).result_rows

                candidate_app_ids = {
                    int(r[0]) for r in list(top_dl_rows) + list(top_view_rows) if r and r[0]
                }
                public_app_titles = {
                    app.pk: app.title
                    for app in Application.objects.filter(
                        public_app_filter(), pk__in=candidate_app_ids
                    )
                }

                top_downloaded_apps = []
                skipped_dl_non_public = 0
                for r in top_dl_rows:
                    aid = int(r[0])
                    if aid not in public_app_titles:
                        skipped_dl_non_public += 1
                        continue
                    if len(top_downloaded_apps) < top:
                        top_downloaded_apps.append({
                            "app_id": aid,
                            "title": public_app_titles[aid],
                            "downloads": int(r[1] or 0),
                            "views": int(r[2] or 0),
                            "unique_downloaders": int(r[3] or 0),
                        })

                top_viewed_apps = []
                skipped_view_non_public = 0
                for r in top_view_rows:
                    aid = int(r[0])
                    if aid not in public_app_titles:
                        skipped_view_non_public += 1
                        continue
                    if len(top_viewed_apps) < top:
                        top_viewed_apps.append({
                            "app_id": aid,
                            "title": public_app_titles[aid],
                            "views": int(r[1] or 0),
                            "downloads": int(r[2] or 0),
                            "unique_viewers": int(r[3] or 0),
                        })

                # Categories
                cat_rows = client.query(
                    f"""
                    SELECT
                        category_id,
                        countIf(event_type = 'download') AS downloads,
                        countIf(event_type = 'view') AS views
                    FROM analytics_app_events
                    WHERE category_id IS NOT NULL AND {time_cond}
                    GROUP BY category_id
                    ORDER BY downloads DESC, views DESC
                    LIMIT %(fetch_limit)s
                    """,
                    parameters=params,
                ).result_rows
                cat_ids = [int(r[0]) for r in cat_rows if r and r[0] is not None]
                cat_names = dict(
                    Category.objects.filter(pk__in=cat_ids).values_list("id", "name")
                )
                top_categories = []
                for r in cat_rows:
                    cid = int(r[0])
                    if cid not in cat_names:
                        continue
                    if len(top_categories) < top:
                        top_categories.append({
                            "category_id": cid,
                            "name": cat_names[cid],
                            "downloads": int(r[1] or 0),
                            "views": int(r[2] or 0),
                        })

                # Countries
                country_rows = client.query(
                    f"""
                    SELECT
                        country,
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'download') AS downloads
                    FROM analytics_app_events
                    WHERE country != '' AND {time_cond}
                    GROUP BY country
                    ORDER BY views DESC, downloads DESC
                    LIMIT %(top)s
                    """,
                    parameters=params,
                ).result_rows
                top_countries = [
                    {
                        "country": str(r[0]),
                        "views": int(r[1] or 0),
                        "downloads": int(r[2] or 0),
                        "views_share_pct": _pct(int(r[1] or 0), views),
                    }
                    for r in country_rows
                ]

                # OS breakdown (Top 15) + Retro Windows highlight
                os_expr = (
                    "if(os_name = '', 'Unknown', "
                    "if(os_version != '' AND NOT endsWith(os_name, os_version), "
                    "concat(os_name, ' ', os_version), os_name))"
                )
                os_rows = client.query(
                    f"""
                    SELECT
                        {os_expr} AS os_label,
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'download') AS downloads
                    FROM analytics_app_events
                    WHERE {time_cond}
                    GROUP BY os_label
                    ORDER BY views DESC, downloads DESC
                    LIMIT 15
                    """,
                    parameters=params,
                ).result_rows
                top_os = [
                    {
                        "name": str(r[0]),
                        "views": int(r[1] or 0),
                        "downloads": int(r[2] or 0),
                        "views_share_pct": _pct(int(r[1] or 0), views),
                    }
                    for r in os_rows
                ]

                retro_win_cond = (
                    "positionCaseInsensitive(os_name, 'windows') > 0 AND ("
                    "positionCaseInsensitive(os_name, 'xp') > 0 "
                    "OR positionCaseInsensitive(os_name, '2000') > 0 "
                    "OR positionCaseInsensitive(os_name, '98') > 0 "
                    "OR positionCaseInsensitive(os_name, '95') > 0 "
                    "OR positionCaseInsensitive(os_name, 'windows me') > 0 "
                    "OR positionCaseInsensitive(os_name, 'vista') > 0 "
                    "OR positionCaseInsensitive(os_name, 'windows 7') > 0 "
                    "OR positionCaseInsensitive(os_name, 'windows nt') > 0 "
                    "OR positionCaseInsensitive(os_name, 'windows ce') > 0 "
                    "OR positionCaseInsensitive(os_name, 'phone') > 0 "
                    "OR startsWith(os_version, '4.') "
                    "OR startsWith(os_version, '5.') "
                    "OR startsWith(os_version, '6.0') "
                    "OR startsWith(os_version, '6.1') "
                    "OR lower(os_version) IN ('xp', '2000', '98', '95', 'me', 'vista', '7')"
                    ")"
                )
                retro_os_rows = client.query(
                    f"""
                    SELECT
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'download') AS downloads
                    FROM analytics_app_events
                    WHERE {time_cond} AND ({retro_win_cond})
                    """,
                    parameters=params,
                ).result_rows
                retro_os_views = int(retro_os_rows[0][0] or 0) if retro_os_rows else 0
                retro_os_downloads = int(retro_os_rows[0][1] or 0) if retro_os_rows else 0

                # Browsers (Top 15) + Retro browser highlight
                browser_rows = client.query(
                    f"""
                    SELECT
                        if(browser = '', 'Unknown', browser) AS br,
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'download') AS downloads
                    FROM analytics_app_events
                    WHERE {time_cond}
                    GROUP BY br
                    ORDER BY views DESC, downloads DESC
                    LIMIT 15
                    """,
                    parameters=params,
                ).result_rows
                top_browsers = [
                    {
                        "name": str(r[0]),
                        "views": int(r[1] or 0),
                        "downloads": int(r[2] or 0),
                        "views_share_pct": _pct(int(r[1] or 0), views),
                    }
                    for r in browser_rows
                ]

                retro_browser_cond = (
                    "positionCaseInsensitive(browser, 'msie') > 0 "
                    "OR positionCaseInsensitive(browser, 'internet explorer') > 0 "
                    "OR startsWith(lower(browser), 'ie ') "
                    "OR positionCaseInsensitive(browser, 'retrozilla') > 0 "
                    "OR positionCaseInsensitive(browser, 'k-meleon') > 0 "
                    "OR positionCaseInsensitive(browser, 'mypal') > 0 "
                    "OR positionCaseInsensitive(browser, 'supermium') > 0 "
                    "OR positionCaseInsensitive(browser, 'pale moon') > 0 "
                    "OR positionCaseInsensitive(browser, 'seamonkey') > 0 "
                    "OR positionCaseInsensitive(browser, 'netscape') > 0 "
                    "OR startsWith(lower(browser), 'firefox 1.') "
                    "OR startsWith(lower(browser), 'firefox 2.') "
                    "OR startsWith(lower(browser), 'firefox 3.') "
                    "OR startsWith(lower(browser), 'opera 7') "
                    "OR startsWith(lower(browser), 'opera 8') "
                    "OR startsWith(lower(browser), 'opera 9') "
                    "OR startsWith(lower(browser), 'opera 10') "
                    "OR startsWith(lower(browser), 'opera 11') "
                    "OR startsWith(lower(browser), 'opera 12')"
                )
                retro_br_rows = client.query(
                    f"""
                    SELECT
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'download') AS downloads
                    FROM analytics_app_events
                    WHERE {time_cond} AND ({retro_browser_cond})
                    """,
                    parameters=params,
                ).result_rows
                retro_br_views = int(retro_br_rows[0][0] or 0) if retro_br_rows else 0
                retro_br_downloads = int(retro_br_rows[0][1] or 0) if retro_br_rows else 0

                # Top 10 external referrers
                ref_rows = client.query(
                    f"""
                    SELECT
                        domain(referer) AS ref_domain,
                        count() AS cnt
                    FROM analytics_app_events
                    WHERE referer != ''
                      AND domain(referer) != ''
                      AND positionCaseInsensitive(domain(referer), 'lunastore') = 0
                      AND {time_cond}
                    GROUP BY ref_domain
                    ORDER BY cnt DESC
                    LIMIT 10
                    """,
                    parameters=params,
                ).result_rows
                top_referrers = [
                    {"domain": str(r[0]), "events": int(r[1] or 0)}
                    for r in ref_rows
                ]

                return {
                    "all_time_rows": int(all_row[2] or 0),
                    "all_time_min": all_row[0].isoformat() if all_row[0] else None,
                    "all_time_max": all_row[1].isoformat() if all_row[1] else None,
                    "period_min": p_row[0].isoformat() if p_row[0] else None,
                    "period_max": p_row[1].isoformat() if p_row[1] else None,
                    "total_events": total_events,
                    "views": views,
                    "downloads": downloads,
                    "likes": int(p_row[5] or 0),
                    "unlikes": int(p_row[6] or 0),
                    "rates": int(p_row[7] or 0),
                    "add_to_collection": int(p_row[8] or 0),
                    "remove_from_collection": int(p_row[9] or 0),
                    "external_link": int(p_row[10] or 0),
                    "conversion_pct": _pct(downloads, views),
                    "unique_visitors": int(p_row[11] or 0),
                    "unique_viewers": int(p_row[12] or 0),
                    "unique_downloaders": int(p_row[13] or 0),
                    "unique_auth_users": int(p_row[14] or 0),
                    "unique_apps_viewed": int(p_row[15] or 0),
                    "unique_apps_downloaded": int(p_row[16] or 0),
                    "unique_countries": int(p_row[17] or 0),
                    "monthly": monthly,
                    "peak_views_day": (
                        {"date": str(peak_view_rows[0][0]), "count": int(peak_view_rows[0][1])}
                        if peak_view_rows
                        else None
                    ),
                    "peak_downloads_day": (
                        {"date": str(peak_dl_rows[0][0]), "count": int(peak_dl_rows[0][1])}
                        if peak_dl_rows
                        else None
                    ),
                    "top_downloaded_apps": top_downloaded_apps,
                    "top_viewed_apps": top_viewed_apps,
                    "skipped_dl_non_public": skipped_dl_non_public,
                    "skipped_view_non_public": skipped_view_non_public,
                    "top_categories": top_categories,
                    "top_countries": top_countries,
                    "top_os": top_os,
                    "retro_windows_highlight": {
                        "views": retro_os_views,
                        "downloads": retro_os_downloads,
                        "views_share_pct": _pct(retro_os_views, views),
                        "downloads_share_pct": _pct(retro_os_downloads, downloads),
                    },
                    "top_browsers": top_browsers,
                    "retro_browsers_highlight": {
                        "views": retro_br_views,
                        "downloads": retro_br_downloads,
                        "views_share_pct": _pct(retro_br_views, views),
                        "downloads_share_pct": _pct(retro_br_downloads, downloads),
                    },
                    "top_referrers": top_referrers,
                }

            result["app_events"] = _safe_run(
                warnings, "clickhouse.analytics_app_events", _query_app_events, None
            )

        # 2. analytics_collection_events
        if "analytics_collection_events" in tables:
            def _query_collection_events() -> dict[str, Any]:
                rows = client.query(
                    f"""
                    SELECT
                        count(),
                        countIf(event_type = 'view'),
                        countIf(event_type = 'favorite'),
                        countIf(event_type = 'unfavorite'),
                        countIf(event_type = 'add_item'),
                        countIf(event_type = 'remove_item'),
                        countIf(event_type = 'share'),
                        uniqIf({actor_expr}, event_type = 'view' AND {valid_actor_cond})
                    FROM analytics_collection_events
                    WHERE {time_cond}
                    """,
                    parameters=params,
                ).result_rows
                r = rows[0] if rows else [0] * 8

                top_col_rows = client.query(
                    f"""
                    SELECT
                        collection_id,
                        countIf(event_type = 'view') AS views,
                        countIf(event_type = 'favorite') AS favorites
                    FROM analytics_collection_events
                    WHERE is_system = 0 AND is_public = 1 AND {time_cond}
                    GROUP BY collection_id
                    HAVING views > 0
                    ORDER BY views DESC, favorites DESC
                    LIMIT %(fetch_limit)s
                    """,
                    parameters=params,
                ).result_rows
                col_ids = [int(cr[0]) for cr in top_col_rows if cr and cr[0]]
                cols_by_id = {
                    col.pk: col
                    for col in Collection.objects.filter(
                        pk__in=col_ids, is_system=False, is_public=True
                    ).select_related("owner")
                }
                top_collections = []
                for cr in top_col_rows:
                    cid = int(cr[0])
                    col_obj = cols_by_id.get(cid)
                    if col_obj is None:
                        continue
                    if len(top_collections) < top:
                        top_collections.append({
                            "collection_id": cid,
                            "title": col_obj.title,
                            "owner": col_obj.owner.username if col_obj.owner_id else "",
                            "views": int(cr[1] or 0),
                            "favorites": int(cr[2] or 0),
                        })

                return {
                    "total_events": int(r[0] or 0),
                    "views": int(r[1] or 0),
                    "favorites": int(r[2] or 0),
                    "unfavorites": int(r[3] or 0),
                    "add_item": int(r[4] or 0),
                    "remove_item": int(r[5] or 0),
                    "shares": int(r[6] or 0),
                    "unique_viewers": int(r[7] or 0),
                    "top_collections": top_collections,
                }

            result["collection_events"] = _safe_run(
                warnings,
                "clickhouse.analytics_collection_events",
                _query_collection_events,
                None,
            )

        # 3. analytics_events (generic product analytics)
        if "analytics_events" in tables:
            def _query_raw_events() -> dict[str, Any]:
                cnt_rows = client.query(
                    f"SELECT count() FROM analytics_events WHERE {time_cond}",
                    parameters=params,
                ).result_rows
                total_raw = int(cnt_rows[0][0] or 0) if cnt_rows else 0
                top_names = []
                if total_raw > 0:
                    name_rows = client.query(
                        f"""
                        SELECT event_name, count() AS cnt
                        FROM analytics_events
                        WHERE {time_cond}
                        GROUP BY event_name
                        ORDER BY cnt DESC
                        LIMIT 10
                        """,
                        parameters=params,
                    ).result_rows
                    top_names = [
                        {"event_name": str(nr[0]), "count": int(nr[1] or 0)}
                        for nr in name_rows
                    ]
                return {"total_events": total_raw, "top_event_names": top_names}

            result["raw_events"] = _safe_run(
                warnings, "clickhouse.analytics_events", _query_raw_events, None
            )
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    return result


def collect_stats(args: argparse.Namespace) -> dict[str, Any]:
    from django.conf import settings

    warnings: list[str] = []
    start_utc: datetime | None = args.start_utc
    end_utc: datetime | None = args.end_utc

    apps_stats = _safe_run(
        warnings,
        "applications",
        lambda: _collect_applications_stats(start_utc, end_utc, args.top),
        {},
    )
    public_with_dl = int(apps_stats.get("public_with_downloads", 0))
    dists_stats = _safe_run(
        warnings,
        "distributions",
        lambda: _collect_distributions_stats(start_utc, end_utc, public_with_dl),
        {},
    )
    users_stats = _safe_run(
        warnings,
        "users",
        lambda: _collect_users_stats(start_utc, end_utc),
        {},
    )
    community_stats = _safe_run(
        warnings,
        "community_and_moderation",
        lambda: _collect_community_and_moderation_stats(
            start_utc, end_utc, args.top, args.min_reviews
        ),
        {},
    )

    if args.no_clickhouse:
        ch_stats: dict[str, Any] = {
            "available": False,
            "skipped": True,
            "error": "Пропущено по флагу --no-clickhouse",
        }
    else:
        ch_stats = _safe_run(
            warnings,
            "clickhouse",
            lambda: _collect_clickhouse_stats(
                start_utc, end_utc, args.top, args.ch_timeout, warnings
            ),
            {"available": False, "error": "Непредвиденная ошибка ClickHouse"},
        )

    return {
        "meta": {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "period_label": args.period_label,
            "start_utc": start_utc.isoformat() if start_utc else None,
            "end_utc": end_utc.isoformat() if end_utc else None,
            "lunastore_version": str(getattr(settings, "VERSION", "")),
            "top_limit": args.top,
            "min_reviews": args.min_reviews,
        },
        "applications": apps_stats,
        "distributions": dists_stats,
        "users": users_stats,
        "community_and_moderation": community_stats,
        "clickhouse": ch_stats,
        "warnings": warnings,
    }


def _fmt_int(value: int | float | None) -> str:
    if value is None:
        return "0"
    return f"{int(value):,}".replace(",", " ")


def _fmt_float(value: float | None, digits: int = 1) -> str:
    if value is None:
        return "0"
    return f"{float(value):.{digits}f}"


def _format_table(
    headers: list[str],
    rows: list[list[str]],
    *,
    right_align_cols: set[int] | None = None,
    markdown: bool = False,
) -> list[str]:
    if not rows:
        return ["(нет данных)"]
    right_cols = right_align_cols or set()
    widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))

    def _pad(cell: str, idx: int) -> str:
        return cell.rjust(widths[idx]) if idx in right_cols else cell.ljust(widths[idx])

    lines: list[str] = []
    if markdown:
        lines.append("| " + " | ".join(headers) + " |")
        sep_cells = ["---:" if idx in right_cols else "---" for idx in range(len(headers))]
        lines.append("| " + " | ".join(sep_cells) + " |")
        for row in rows:
            lines.append("| " + " | ".join(row) + " |")
    else:
        lines.append("  ".join(_pad(h, i) for i, h in enumerate(headers)))
        lines.append("  ".join("-" * w for w in widths))
        for row in rows:
            lines.append("  ".join(_pad(c, i) for i, c in enumerate(row)))
    return lines


def _render_report(stats: dict[str, Any], *, markdown: bool = False) -> str:
    lines: list[str] = []
    meta = stats.get("meta", {})
    apps = stats.get("applications", {})
    dists = stats.get("distributions", {})
    users = stats.get("users", {})
    cm = stats.get("community_and_moderation", {})
    ch = stats.get("clickhouse", {})
    warnings = stats.get("warnings", [])

    def h1(title: str) -> None:
        if markdown:
            lines.append(f"# {title}")
        else:
            lines.append("=" * 72)
            lines.append(title)
            lines.append("=" * 72)

    def h2(title: str) -> None:
        lines.append("")
        if markdown:
            lines.append(f"## {title}")
        else:
            lines.append(f"--- {title} " + "-" * max(4, 66 - len(title)))

    def h3(title: str) -> None:
        lines.append("")
        lines.append(f"### {title}" if markdown else f"[{title}]")

    def bullet(text: str) -> None:
        lines.append(f"- {text}" if markdown else f"  * {text}")

    h1(f"LunaStore — Статистика ({meta.get('period_label', '')})")
    bullet(f"Сгенерировано (UTC): {meta.get('generated_at', '')}")
    if meta.get("lunastore_version"):
        bullet(f"Версия LunaStore: {meta['lunastore_version']}")

    if warnings:
        h2("Предупреждения при сборе")
        for w in warnings:
            bullet(w)

    # 1. Applications
    h2("1. Приложения (реальный каталог)")
    if apps:
        bullet(f"Публичных реальных приложений: {_fmt_int(apps.get('public_total'))}")
        bullet(
            f"  из них с рабочими дистрибуциями (CDN/ссылка): "
            f"{_fmt_int(apps.get('public_with_downloads'))} "
            f"(без дистрибуций: {_fmt_int(apps.get('public_without_downloads'))})"
        )
        bullet(
            f"Полноценных / демо: {_fmt_int(apps.get('public_non_demo'))} / "
            f"{_fmt_int(apps.get('public_demo'))}"
        )
        bullet(
            f"Бесплатных / платных: {_fmt_int(apps.get('public_free'))} / "
            f"{_fmt_int(apps.get('public_paid'))}"
        )
        bullet(
            f"Открыты для community-дистрибуций: {_fmt_int(apps.get('public_community_allowed'))}"
        )
        bullet(
            f"Одобрено заявок на новые приложения за период: "
            f"{_fmt_int(apps.get('approved_create_requests_in_period'))}"
        )
        bullet(
            f"Обновлялись/публиковались за период (поле published, auto_now=True): "
            f"{_fmt_int(apps.get('published_touched_in_period'))}"
        )
        bullet(
            f"Вне публичного каталога — приватных: {_fmt_int(apps.get('hidden_private'))}, "
            f"под DMCA: {_fmt_int(apps.get('hidden_dmca'))}, "
            f"в корзине (soft-deleted): {_fmt_int(apps.get('soft_deleted'))}"
        )

        h3("Приложения по платформам (M2M — одно приложение может поддерживать несколько ОС)")
        bullet(
            f"Мультиплатформенных приложений (2+ платформы): "
            f"{_fmt_int(apps.get('multi_platform_apps'))}; "
            f"без указанной платформы: {_fmt_int(apps.get('apps_without_platform'))}"
        )
        plat_rows = [
            [
                p["name"],
                p["code"],
                _fmt_int(p["public_apps"]),
                _fmt_int(p["with_downloads"]),
                f"{_fmt_float(p['share_pct'])}%",
            ]
            for p in apps.get("by_platform", [])
        ]
        lines.extend(
            _format_table(
                ["Платформа", "Код", "Публичных", "С файлами", "Доля"],
                plat_rows,
                right_align_cols={2, 3, 4},
                markdown=markdown,
            )
        )

        h3("Приложения по категориям")
        cat_rows = [
            [
                c["name"] + (" [admin]" if c["is_admin_only"] else ""),
                _fmt_int(c["public_apps"]),
                _fmt_int(c["with_downloads"]),
                f"{_fmt_float(c['share_pct'])}%",
            ]
            for c in apps.get("by_category", [])
        ]
        lines.extend(
            _format_table(
                ["Категория", "Публичных", "С файлами", "Доля"],
                cat_rows,
                right_align_cols={1, 2, 3},
                markdown=markdown,
            )
        )

        if apps.get("translations"):
            h3("Локализация карточек приложений (заполнен title_<lang>)")
            tr_rows = [
                [
                    f"{t['code']} ({t['label']})",
                    _fmt_int(t["count"]),
                    f"{_fmt_float(t['share_pct'])}%",
                ]
                for t in apps["translations"]
            ]
            lines.extend(
                _format_table(
                    ["Язык", "Переведено", "Покрытие"],
                    tr_rows,
                    right_align_cols={1, 2},
                    markdown=markdown,
                )
            )

        if apps.get("top_authors"):
            h3(f"Топ-{len(apps['top_authors'])} авторов по числу публичных приложений")
            author_rows = [
                [
                    str(idx),
                    a["username"] + (" [trusted]" if a["is_trusted"] else ""),
                    _fmt_int(a["apps_count"]),
                ]
                for idx, a in enumerate(apps["top_authors"], 1)
            ]
            lines.extend(
                _format_table(
                    ["#", "Автор", "Приложений"],
                    author_rows,
                    right_align_cols={0, 2},
                    markdown=markdown,
                )
            )

    # 2. Distributions
    h2("2. Дистрибуции (реальные релизы/файлы)")
    if dists:
        bullet(
            f"Реальных дистрибуций с доступным скачиванием: {_fmt_int(dists.get('real_downloadable'))} "
            f"(всего активных в публичных приложениях: {_fmt_int(dists.get('real_total'))}, "
            f"без файла/ссылки: {_fmt_int(dists.get('real_no_download'))})"
        )
        bullet(
            f"Хранение: в LunaSpire CDN — {_fmt_int(dists.get('real_cdn'))}, "
            f"внешние ссылки — {_fmt_int(dists.get('real_external'))}"
        )
        bullet(
            f"Среднее кол-во дистрибуций на публичное приложение с файлами: "
            f"{_fmt_float(dists.get('avg_per_public_app'), 2)}"
        )
        bullet(
            f"С заполненным LunaBox-манифестом: {_fmt_int(dists.get('real_with_lunabox_manifest'))} "
            f"(зависимости: {_fmt_int(dists.get('real_with_dependencies'))}, "
            f"Windows Phone PFN/ProductID: {_fmt_int(dists.get('real_with_pfn'))})"
        )
        if dists.get("lunabox_types"):
            lb_summary = ", ".join(
                f"{k}: {_fmt_int(v)}" for k, v in dists["lunabox_types"].items()
            )
            bullet(f"Типы LunaBox-манифестов: {lb_summary}")
        bullet(
            f"Одобрено заявок на новые дистрибуции за период: "
            f"{_fmt_int(dists.get('approved_create_requests_in_period'))}"
        )
        if dists.get("approved_by_origin_in_period"):
            origin_summary = ", ".join(
                f"{k}: {_fmt_int(v)}"
                for k, v in sorted(dists["approved_by_origin_in_period"].items())
            )
            bullet(f"  по источнику (request_origin): {origin_summary}")
        bullet(
            f"Обновлялись/публиковались за период (поле published, auto_now=True): "
            f"{_fmt_int(dists.get('published_touched_in_period'))}"
        )
        bullet(
            f"Скрытые (у приватных/DMCA/удалённых приложений): "
            f"{_fmt_int(dists.get('hidden_app_distributions'))}, "
            f"в корзине (soft-deleted): {_fmt_int(dists.get('soft_deleted'))}"
        )

        h3("Реальные дистрибуции по платформам (учитывая display_platforms: M2M || FK)")
        bullet(
            f"Мультиплатформенных дистрибуций: {_fmt_int(dists.get('multi_platform_dists'))}; "
            f"без платформы: {_fmt_int(dists.get('dists_without_platform'))}"
        )
        dist_plat_rows = [
            [
                p["name"],
                p["code"],
                _fmt_int(p["downloadable"]),
                _fmt_int(p["total_real"]),
                f"{_fmt_float(p['share_pct'])}%",
            ]
            for p in dists.get("by_platform", [])
        ]
        lines.extend(
            _format_table(
                ["Платформа", "Код", "Скачиваемых", "Всего реальных", "Доля"],
                dist_plat_rows,
                right_align_cols={2, 3, 4},
                markdown=markdown,
            )
        )

    # 3. Users
    h2("3. Пользователи и авторы")
    if users:
        bullet(
            f"Реальных активных (без банов и удалённых): "
            f"{_fmt_int(users.get('real_active_non_banned'))} "
            f"(всего не удалённых: {_fmt_int(users.get('total_non_deleted'))})"
        )
        bullet(
            f"Новых регистраций за период: {_fmt_int(users.get('new_in_period_real'))} реальных "
            f"({_fmt_int(users.get('new_in_period_total'))} всего)"
        )
        bullet(f"Заходили на сайт за период (last_login): {_fmt_int(users.get('active_login_in_period'))}")
        bullet(
            f"Статус разработчика (группа «Разработчики»): {_fmt_int(users.get('developers_group'))}; "
            f"авторов с хотя бы 1 публичным приложением: {_fmt_int(users.get('authors_with_public_apps'))}; "
            f"доверенных авторов (is_trusted): {_fmt_int(users.get('trusted_authors'))}"
        )
        sup_lvl = users.get("supporters_by_level", {})
        sup_detail = (
            f" (ур.1: {_fmt_int(sup_lvl.get('1', 0))}, "
            f"ур.2: {_fmt_int(sup_lvl.get('2', 0))}, "
            f"ур.3: {_fmt_int(sup_lvl.get('3', 0))})"
            if sup_lvl
            else ""
        )
        bullet(f"Поддерживают проект (is_supporter): {_fmt_int(users.get('supporters_total'))}{sup_detail}")
        bullet(
            f"Безопасность и авторизация: 2FA (TOTP) — {_fmt_int(users.get('totp_2fa_enabled'))}, "
            f"LunaPassport — {_fmt_int(users.get('lunapassport_linked_total'))} "
            f"(+{_fmt_int(users.get('lunapassport_linked_in_period'))} за период), "
            f"OIDC — {_fmt_int(users.get('oidc_linked_total'))}, "
            f"по инвайтам — {_fmt_int(users.get('invited_total'))} "
            f"(+{_fmt_int(users.get('invited_in_period'))} за период)"
        )
        bullet(
            f"Команда: персонал (is_staff) — {_fmt_int(users.get('staff_count'))}, "
            f"модераторы — {_fmt_int(users.get('moderators_group'))}, "
            f"суперпользователи — {_fmt_int(users.get('superusers_count'))}"
        )
        bullet(
            f"Неактивных: {_fmt_int(users.get('inactive'))}, "
            f"под активным баном: {_fmt_int(users.get('currently_banned'))}, "
            f"удалённых (soft-deleted): {_fmt_int(users.get('soft_deleted'))}"
        )

        if users.get("new_by_month"):
            h3("Новые регистрации по месяцам")
            reg_rows = [
                [m["month"], _fmt_int(m["real"]), _fmt_int(m["total"])]
                for m in users["new_by_month"]
            ]
            lines.extend(
                _format_table(
                    ["Месяц", "Реальных", "Всего"],
                    reg_rows,
                    right_align_cols={1, 2},
                    markdown=markdown,
                )
            )

    # 4. Community, Reviews, Moderation, Security
    h2("4. Сообщество, отзывы, модерация и защита")
    rev = cm.get("reviews", {})
    if rev:
        h3("Отзывы и рейтинги")
        bullet(
            f"Одобренных отзывов за период: {_fmt_int(rev.get('approved_in_period'))} "
            f"(с текстом: {_fmt_int(rev.get('with_text_in_period'))}, "
            f"всего за всё время: {_fmt_int(rev.get('approved_total'))})"
        )
        bullet(
            f"Средняя оценка: за период — {_fmt_float(rev.get('avg_rating_in_period'), 2)} ★, "
            f"за всё время — {_fmt_float(rev.get('avg_rating_all'), 2)} ★"
        )
        rdist = rev.get("rating_distribution_in_period", {})
        bullet(
            "Распределение оценок за период: "
            + ", ".join(f"{s}★: {_fmt_int(rdist.get(s, 0))}" for s in ("5", "4", "3", "2", "1"))
        )
        bullet(
            f"Ответов разработчиков: {_fmt_int(rev.get('developer_replies_in_period'))} за период "
            f"(всего: {_fmt_int(rev.get('developer_replies_total'))})"
        )
        bullet(
            f"Модерация отзывов: проверено ИИ за период — {_fmt_int(rev.get('ai_moderated_in_period'))}, "
            f"отклонено за период — {_fmt_int(rev.get('rejected_in_period'))}, "
            f"ждут проверки сейчас — {_fmt_int(rev.get('pending_now'))}"
        )
        if rev.get("top_rated_apps"):
            h3(
                f"Топ-{len(rev['top_rated_apps'])} приложений по рейтингу "
                f"(от {meta.get('min_reviews', 3)} одобренных отзывов)"
            )
            rated_rows = [
                [
                    str(idx),
                    a["title"],
                    _fmt_float(a["rating"], 2),
                    _fmt_int(a["reviews_count"]),
                ]
                for idx, a in enumerate(rev["top_rated_apps"], 1)
            ]
            lines.extend(
                _format_table(
                    ["#", "Приложение", "Рейтинг", "Отзывов"],
                    rated_rows,
                    right_align_cols={0, 2, 3},
                    markdown=markdown,
                )
            )

    cols = cm.get("collections", {})
    if cols:
        h3("Коллекции и лайки")
        bullet(
            f"Лайков приложений за период: {_fmt_int(cols.get('likes_in_period'))} "
            f"(всего за всё время: {_fmt_int(cols.get('likes_total'))})"
        )
        bullet(
            f"Публичных пользовательских коллекций: {_fmt_int(cols.get('custom_public_total'))} "
            f"(создано за период: {_fmt_int(cols.get('custom_public_created_in_period'))}, "
            f"приватных: {_fmt_int(cols.get('custom_private_total'))})"
        )
        bullet(
            f"Добавлено приложений в коллекции за период: {_fmt_int(cols.get('custom_items_added_in_period'))}; "
            f"добавлений коллекций в избранное: {_fmt_int(cols.get('favorites_in_period'))} "
            f"(всего: {_fmt_int(cols.get('favorites_total'))})"
        )
        if cols.get("top_liked_apps_in_period"):
            h3("Топ приложений по лайкам за период")
            like_rows = [
                [str(idx), a["title"], _fmt_int(a["likes"])]
                for idx, a in enumerate(cols["top_liked_apps_in_period"], 1)
            ]
            lines.extend(
                _format_table(
                    ["#", "Приложение", "Лайки"],
                    like_rows,
                    right_align_cols={0, 2},
                    markdown=markdown,
                )
            )
        if cols.get("top_liked_apps_all_time"):
            h3("Топ приложений по лайкам за всё время")
            like_all_rows = [
                [str(idx), a["title"], _fmt_int(a["likes"])]
                for idx, a in enumerate(cols["top_liked_apps_all_time"], 1)
            ]
            lines.extend(
                _format_table(
                    ["#", "Приложение", "Лайки"],
                    like_all_rows,
                    right_align_cols={0, 2},
                    markdown=markdown,
                )
            )
        if cols.get("top_favorited_collections"):
            h3("Топ публичных коллекций по избранному")
            col_rows = [
                [str(idx), c["title"], c["owner"], _fmt_int(c["favorites"])]
                for idx, c in enumerate(cols["top_favorited_collections"], 1)
            ]
            lines.extend(
                _format_table(
                    ["#", "Коллекция", "Автор", "В избранном"],
                    col_rows,
                    right_align_cols={0, 3},
                    markdown=markdown,
                )
            )

    mod = cm.get("moderation", {})
    if mod:
        h3("Модерация заявок и жалоб за период")
        bullet(f"Всего решений модераторов (одобрено + отклонено): {_fmt_int(mod.get('total_decisions_in_period'))}")
        q_labels = {
            "app_create": "Новые приложения",
            "app_edit": "Правки приложений",
            "dist_create": "Новые дистрибуции",
            "dist_edit": "Правки дистрибуций",
        }
        q_rows = []
        for q_key, q_title in q_labels.items():
            q_data = mod.get("queues_in_period", {}).get(q_key, {})
            auto_cnt = q_data.get("auto_approved", 0)
            approved_str = _fmt_int(q_data.get("approved", 0))
            if auto_cnt:
                approved_str = f"{approved_str} (авто: {_fmt_int(auto_cnt)})"
            q_rows.append([
                q_title,
                _fmt_int(q_data.get("decisions", q_data.get("approved", 0) + q_data.get("rejected", 0))),
                approved_str,
                _fmt_int(q_data.get("rejected", 0)),
                _fmt_int(q_data.get("pending", 0)),
            ])
        lines.extend(
            _format_table(
                ["Очередь", "Решений", "Одобрено", "Отклонено", "В очереди сейчас"],
                q_rows,
                right_align_cols={1, 2, 3, 4},
                markdown=markdown,
            )
        )
        rep = mod.get("reports_in_period", {})
        app_rep = rep.get("app_reports", {})
        prob_rep = rep.get("problem_reports", {})
        bullet(
            f"Жалобы на приложения: {_fmt_int(app_rep.get('total', 0))} "
            f"(новых: {_fmt_int(app_rep.get('pending', 0))}, "
            f"в работе: {_fmt_int(app_rep.get('resolved', 0))}, "
            f"отклонено: {_fmt_int(app_rep.get('dismissed', 0))})"
        )
        bullet(
            f"Сообщения о проблемах: {_fmt_int(prob_rep.get('total', 0))} "
            f"(новых: {_fmt_int(prob_rep.get('pending', 0))}, "
            f"в работе: {_fmt_int(prob_rep.get('resolved', 0))}, "
            f"отклонено: {_fmt_int(prob_rep.get('dismissed', 0))})"
        )
        bullet(
            f"Активных заявок на статус разработчика в очереди сейчас: "
            f"{_fmt_int(mod.get('dev_requests_active_in_queue', 0))}"
        )

    sec = cm.get("security", {})
    if sec:
        h3("Безопасность и noSpam за период")
        nb = sec.get("nospam_by_action_in_period", {})
        bullet(
            f"Срабатываний noSpam: {_fmt_int(sec.get('nospam_events_in_period'))} "
            f"(ban: {_fmt_int(nb.get('ban', 0))}, "
            f"delete: {_fmt_int(nb.get('delete', 0))}, "
            f"log: {_fmt_int(nb.get('log', 0))})"
        )
        bullet(
            f"Выдано блокировок (UserBan): {_fmt_int(sec.get('user_bans_in_period'))} "
            f"(перманентных: {_fmt_int(sec.get('user_bans_permanent_in_period'))}, "
            f"с баном по IP: {_fmt_int(sec.get('user_bans_ip_in_period'))})"
        )

    # 5. ClickHouse
    h2("5. Аналитика ClickHouse")
    if not ch.get("available"):
        bullet(f"ClickHouse недоступен или пропущен: {ch.get('error', 'нет данных')}")
        bullet(
            f"Настройка ANALYTICS_ENABLED={ch.get('analytics_enabled_setting')}; "
            f"цель: {ch.get('host', '')}:{ch.get('port', '')}/{ch.get('database', '')}"
        )
    else:
        bullet(
            f"Подключено к {ch.get('host')}:{ch.get('port')}/{ch.get('database')} "
            f"(ANALYTICS_ENABLED={ch.get('analytics_enabled_setting')})"
        )
        ae = ch.get("app_events")
        if ae:
            h3("События приложений (analytics_app_events)")
            bullet(
                f"Покрытие данных в БД: всего {_fmt_int(ae.get('all_time_rows'))} строк "
                f"({ae.get('all_time_min') or '—'} .. {ae.get('all_time_max') or '—'})"
            )
            if ae.get("period_min") or ae.get("period_max"):
                bullet(
                    f"Фактические границы в выбранном периоде: "
                    f"{ae.get('period_min') or '—'} .. {ae.get('period_max') or '—'}"
                )
            bullet(
                f"Просмотров страниц приложений: {_fmt_int(ae.get('views'))}; "
                f"скачиваний: {_fmt_int(ae.get('downloads'))} "
                f"(конверсия: {_fmt_float(ae.get('conversion_pct'))}%)"
            )
            bullet(
                f"Уникальных посетителей (user/IP): {_fmt_int(ae.get('unique_visitors'))} "
                f"(смотрели: {_fmt_int(ae.get('unique_viewers'))}, "
                f"скачивали: {_fmt_int(ae.get('unique_downloaders'))}, "
                f"авторизованных: {_fmt_int(ae.get('unique_auth_users'))})"
            )
            bullet(
                f"Уникальных приложений с просмотрами / скачиваниями: "
                f"{_fmt_int(ae.get('unique_apps_viewed'))} / "
                f"{_fmt_int(ae.get('unique_apps_downloaded'))}; "
                f"стран: {_fmt_int(ae.get('unique_countries'))}"
            )
            bullet(
                f"Прочие события за период: лайки={_fmt_int(ae.get('likes'))}, "
                f"оценки={_fmt_int(ae.get('rates'))}, "
                f"добавления в коллекции={_fmt_int(ae.get('add_to_collection'))}, "
                f"внешние ссылки={_fmt_int(ae.get('external_link'))}, "
                f"всего событий={_fmt_int(ae.get('total_events'))}"
            )
            if ae.get("peak_views_day"):
                pv = ae["peak_views_day"]
                bullet(f"Пиковый день по просмотрам: {pv['date']} ({_fmt_int(pv['count'])})")
            if ae.get("peak_downloads_day"):
                pd = ae["peak_downloads_day"]
                bullet(f"Пиковый день по скачиваниям: {pd['date']} ({_fmt_int(pd['count'])})")

            if ae.get("monthly"):
                h3("Динамика просмотров и скачиваний по месяцам")
                m_rows = [
                    [
                        m["month"],
                        _fmt_int(m["views"]),
                        _fmt_int(m["downloads"]),
                        _fmt_int(m["unique_visitors"]),
                    ]
                    for m in ae["monthly"]
                ]
                lines.extend(
                    _format_table(
                        ["Месяц", "Просмотры", "Скачивания", "Уник. посетители"],
                        m_rows,
                        right_align_cols={1, 2, 3},
                        markdown=markdown,
                    )
                )

            if ae.get("top_downloaded_apps"):
                h3(f"Топ-{len(ae['top_downloaded_apps'])} самых скачиваемых приложений (публичный каталог)")
                dl_rows = [
                    [
                        str(idx),
                        a["title"],
                        _fmt_int(a["downloads"]),
                        _fmt_int(a["views"]),
                        _fmt_int(a["unique_downloaders"]),
                    ]
                    for idx, a in enumerate(ae["top_downloaded_apps"], 1)
                ]
                lines.extend(
                    _format_table(
                        ["#", "Приложение", "Скачивания", "Просмотры", "Уник. качавших"],
                        dl_rows,
                        right_align_cols={0, 2, 3, 4},
                        markdown=markdown,
                    )
                )

            if ae.get("top_viewed_apps"):
                h3(f"Топ-{len(ae['top_viewed_apps'])} самых просматриваемых приложений")
                vw_rows = [
                    [
                        str(idx),
                        a["title"],
                        _fmt_int(a["views"]),
                        _fmt_int(a["downloads"]),
                        _fmt_int(a["unique_viewers"]),
                    ]
                    for idx, a in enumerate(ae["top_viewed_apps"], 1)
                ]
                lines.extend(
                    _format_table(
                        ["#", "Приложение", "Просмотры", "Скачивания", "Уник. зрителей"],
                        vw_rows,
                        right_align_cols={0, 2, 3, 4},
                        markdown=markdown,
                    )
                )

            if ae.get("top_categories"):
                h3("Популярные категории (по событиям ClickHouse)")
                ch_cat_rows = [
                    [c["name"], _fmt_int(c["downloads"]), _fmt_int(c["views"])]
                    for c in ae["top_categories"]
                ]
                lines.extend(
                    _format_table(
                        ["Категория", "Скачивания", "Просмотры"],
                        ch_cat_rows,
                        right_align_cols={1, 2},
                        markdown=markdown,
                    )
                )

            if ae.get("top_countries"):
                h3("География посетителей (топ стран)")
                co_rows = [
                    [
                        c["country"],
                        _fmt_int(c["views"]),
                        _fmt_int(c["downloads"]),
                        f"{_fmt_float(c['views_share_pct'])}%",
                    ]
                    for c in ae["top_countries"]
                ]
                lines.extend(
                    _format_table(
                        ["Страна", "Просмотры", "Скачивания", "Доля просмотров"],
                        co_rows,
                        right_align_cols={1, 2, 3},
                        markdown=markdown,
                    )
                )

            rw = ae.get("retro_windows_highlight", {})
            if ae.get("top_os"):
                h3("Операционные системы посетителей (топ-15)")
                bullet(
                    f"Ретро-Windows (95/98/ME/2000/XP/Vista/7/NT/Phone): "
                    f"{_fmt_int(rw.get('views', 0))} просмотров "
                    f"({_fmt_float(rw.get('views_share_pct', 0))}%), "
                    f"{_fmt_int(rw.get('downloads', 0))} скачиваний "
                    f"({_fmt_float(rw.get('downloads_share_pct', 0))}%)"
                )
                os_rows = [
                    [
                        o["name"],
                        _fmt_int(o["views"]),
                        _fmt_int(o["downloads"]),
                        f"{_fmt_float(o['views_share_pct'])}%",
                    ]
                    for o in ae["top_os"]
                ]
                lines.extend(
                    _format_table(
                        ["ОС", "Просмотры", "Скачивания", "Доля просмотров"],
                        os_rows,
                        right_align_cols={1, 2, 3},
                        markdown=markdown,
                    )
                )

            rb = ae.get("retro_browsers_highlight", {})
            if ae.get("top_browsers"):
                h3("Браузеры посетителей (топ-15)")
                bullet(
                    f"Ретро-браузеры (IE/MSIE, Opera <=12, RetroZilla, MyPal, K-Meleon и др.): "
                    f"{_fmt_int(rb.get('views', 0))} просмотров "
                    f"({_fmt_float(rb.get('views_share_pct', 0))}%), "
                    f"{_fmt_int(rb.get('downloads', 0))} скачиваний "
                    f"({_fmt_float(rb.get('downloads_share_pct', 0))}%)"
                )
                br_rows = [
                    [
                        b["name"],
                        _fmt_int(b["views"]),
                        _fmt_int(b["downloads"]),
                        f"{_fmt_float(b['views_share_pct'])}%",
                    ]
                    for b in ae["top_browsers"]
                ]
                lines.extend(
                    _format_table(
                        ["Браузер", "Просмотры", "Скачивания", "Доля просмотров"],
                        br_rows,
                        right_align_cols={1, 2, 3},
                        markdown=markdown,
                    )
                )

            if ae.get("top_referrers"):
                h3("Внешние источники трафика (топ-10 доменов)")
                ref_rows = [
                    [r["domain"], _fmt_int(r["events"])]
                    for r in ae["top_referrers"]
                ]
                lines.extend(
                    _format_table(
                        ["Домен", "События"],
                        ref_rows,
                        right_align_cols={1},
                        markdown=markdown,
                    )
                )

        ce = ch.get("collection_events")
        if ce:
            h3("События коллекций (analytics_collection_events)")
            bullet(
                f"Просмотров коллекций: {_fmt_int(ce.get('views'))} "
                f"(уник. зрителей: {_fmt_int(ce.get('unique_viewers'))}), "
                f"добавлений в избранное: {_fmt_int(ce.get('favorites'))}, "
                f"кнопок «Поделиться»: {_fmt_int(ce.get('shares'))}"
            )
            if ce.get("top_collections"):
                ce_rows = [
                    [str(idx), c["title"], c["owner"], _fmt_int(c["views"]), _fmt_int(c["favorites"])]
                    for idx, c in enumerate(ce["top_collections"], 1)
                ]
                lines.extend(
                    _format_table(
                        ["#", "Коллекция", "Автор", "Просмотры", "В избранное"],
                        ce_rows,
                        right_align_cols={0, 3, 4},
                        markdown=markdown,
                    )
                )

        re_data = ch.get("raw_events")
        if re_data and re_data.get("total_events", 0) > 0:
            h3("Прочие события (analytics_events)")
            bullet(f"Всего событий: {_fmt_int(re_data['total_events'])}")
            for item in re_data.get("top_event_names", []):
                bullet(f"  {item['event_name']}: {_fmt_int(item['count'])}")

    # 6. Post-ready highlights
    h2("6. Готовая выжимка для новогоднего поста")
    if apps:
        top_plats = [
            f"{p['name']} — {_fmt_int(p['public_apps'])}"
            for p in apps.get("by_platform", [])
            if p["public_apps"] > 0
        ]
        plat_text = f" ({', '.join(top_plats)})" if top_plats else ""
        bullet(
            f"Каталог: {_fmt_int(apps.get('public_total'))} реальных приложений"
            f"{plat_text}; одобрено новых за период: {_fmt_int(apps.get('approved_create_requests_in_period'))}."
        )
    if dists:
        bullet(
            f"Дистрибуции: {_fmt_int(dists.get('real_downloadable'))} доступных релизов "
            f"(CDN: {_fmt_int(dists.get('real_cdn'))}, внешние ссылки: {_fmt_int(dists.get('real_external'))}); "
            f"одобрено новых за период: {_fmt_int(dists.get('approved_create_requests_in_period'))}."
        )
    if users:
        bullet(
            f"Сообщество: {_fmt_int(users.get('real_active_non_banned'))} активных пользователей "
            f"(+{_fmt_int(users.get('new_in_period_real'))} за период), "
            f"из них {_fmt_int(users.get('authors_with_public_apps'))} авторов приложений "
            f"и {_fmt_int(users.get('supporters_total'))} саппортеров проекта."
        )
    if rev or cols:
        bullet(
            f"Активность: {_fmt_int(rev.get('approved_in_period', 0))} новых отзывов "
            f"(средняя оценка {_fmt_float(rev.get('avg_rating_in_period', 0), 2)} ★), "
            f"{_fmt_int(cols.get('likes_in_period', 0))} лайков приложениям, "
            f"{_fmt_int(cols.get('custom_public_created_in_period', 0))} новых публичных коллекций."
        )
    if mod or sec:
        bullet(
            f"Модерация и защита: рассмотрено {_fmt_int(mod.get('total_decisions_in_period', 0))} заявок; "
            f"noSpam сработал {_fmt_int(sec.get('nospam_events_in_period', 0))} раз."
        )
    if ch.get("available") and ch.get("app_events"):
        ae = ch["app_events"]
        top_app = ae["top_downloaded_apps"][0] if ae.get("top_downloaded_apps") else None
        top_app_str = (
            f" Лидер по скачиваниям: «{top_app['title']}» ({_fmt_int(top_app['downloads'])})."
            if top_app
            else ""
        )
        rw = ae.get("retro_windows_highlight", {})
        rb = ae.get("retro_browsers_highlight", {})
        bullet(
            f"Аналитика (ClickHouse): {_fmt_int(ae.get('views'))} просмотров и "
            f"{_fmt_int(ae.get('downloads'))} скачиваний из {_fmt_int(ae.get('unique_countries'))} стран; "
            f"ретро-Windows — {_fmt_float(rw.get('views_share_pct', 0))}% просмотров, "
            f"ретро-браузеры — {_fmt_float(rb.get('views_share_pct', 0))}%."
            f"{top_app_str}"
        )

    return "\n".join(lines) + "\n"


def render_output(stats: dict[str, Any], fmt: str) -> str:
    if fmt == "json":
        return json.dumps(stats, ensure_ascii=False, indent=2, default=str) + "\n"
    if fmt == "markdown":
        return _render_report(stats, markdown=True)
    return _render_report(stats, markdown=False)


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    args = parse_args(argv)
    _bootstrap_django()
    stats = collect_stats(args)
    rendered = render_output(stats, args.format)

    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")

    if not args.quiet:
        sys.stdout.write(rendered)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
