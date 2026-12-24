# windows phone package family name validation and distribution dependency helpers

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from urllib.parse import parse_qs, urlparse, urlsplit

from constance import config
from django.conf import settings
from django.core.exceptions import ValidationError
from django.urls import NoReverseMatch, reverse
from django.utils.translation import gettext_lazy as _

WINDOWS_PHONE_PLATFORM_CODES = frozenset({
    "windows_phone_7",
    "windows_phone_7_5",
    "windows_phone_8",
    "windows_phone_8_1",
    "windows_10_mobile",
})

MAX_DISTRIBUTION_DEPENDENCIES = 20
_MAX_BIGINT = 9223372036854775807
_MAX_CYCLE_VISITED = 1000

# format: <name 3..50 chars>_<13-char crockford base32 publisher id> or silverlight xap ProductID guid
PFN_REGEX = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9.-]{1,48}[A-Za-z0-9]_[0-9a-hj-km-np-tv-zA-HJ-KM-NP-TV-Z]{13}$"
)
_UUID_BODY = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
XAP_PRODUCT_ID_REGEX = re.compile(rf"^(?:\{{{_UUID_BODY}\}}|{_UUID_BODY})$")

RESERVED_DOS_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
})

_PLAIN_ID_RE = re.compile(r"^#?([1-9][0-9]{0,18})$")
_DIST_PATH_PATTERNS = (
    re.compile(r"^/get_dist_file/([1-9][0-9]{0,18})/?$"),
    re.compile(r"^/distribution_edit\.php/([1-9][0-9]{0,18})/?$"),
    re.compile(r"^/v3/distributions/([1-9][0-9]{0,18})(?:/download)?/?$"),
    re.compile(r"^/(?:method/)?v2/distribution/([1-9][0-9]{0,18})/?$"),
)
_DIST_FRAGMENT_RE = re.compile(r"^dist-([1-9][0-9]{0,18})$")


# check if any selected platform is a windows phone target
def is_windows_phone_platforms(platforms) -> bool:
    if not platforms:
        return False
    return any(getattr(p, "code", None) in WINDOWS_PHONE_PLATFORM_CODES for p in platforms)


# fetch primary keys of windows phone platforms from db
def get_windows_phone_platform_ids() -> list[int]:
    from apps.marketplace.models import Platform

    return list(
        Platform.objects.filter(code__in=WINDOWS_PHONE_PLATFORM_CODES).values_list("pk", flat=True)
    )


def normalize_package_family_name(value: str | None) -> str:
    return (value or "").strip()


# validate pfn or xap product guid, double dots, and dos device names
def validate_package_family_name(value: str | None) -> str:
    cleaned = normalize_package_family_name(value)
    if not cleaned:
        raise ValidationError(_("ERROR_DIST_PFN_INVALID"))

    guid_match = XAP_PRODUCT_ID_REGEX.match(cleaned)
    if guid_match:
        return guid_match.group(0).strip("{}").lower()

    if not PFN_REGEX.match(cleaned):
        raise ValidationError(_("ERROR_DIST_PFN_INVALID"))

    name_part, _publisher_id = cleaned.split("_", 1)
    if ".." in name_part:
        raise ValidationError(_("ERROR_DIST_PFN_INVALID"))
    if any(segment.upper() in RESERVED_DOS_NAMES for segment in name_part.split(".")):
        raise ValidationError(_("ERROR_DIST_PFN_INVALID"))
    return cleaned


def _extract_hostname(raw_url_or_host: str) -> str | None:
    text = (raw_url_or_host or "").strip()
    if not text or text == "*":
        return None
    if text.startswith("."):
        host = text[1:].split(":", 1)[0].strip().lower()
        return f".{host}" if host else None
    candidate = text if "://" in text or text.startswith("//") else f"//{text}"
    try:
        host = urlsplit(candidate).hostname
    except ValueError:
        return None
    return host.lower() if host else None


# collect lunastore hostnames from request, settings, and geo overrides
def get_allowed_reference_hosts(request=None) -> set[str]:
    hosts: set[str] = set()

    def _add(val):
        extracted = _extract_hostname(val)
        if extracted:
            hosts.add(extracted)

    if request is not None:
        try:
            _add(request.get_host())
        except Exception:
            pass
        geo = getattr(request, "geo_domains", None)
        if isinstance(geo, dict):
            _add(geo.get("BASE_URL", ""))
            _add(geo.get("API_URL", ""))

    for host in getattr(settings, "ALLOWED_HOSTS", ()):
        _add(host)

    _add(getattr(settings, "API_URL", ""))
    _add(getattr(settings, "API_MEDIA_BASE_URL", ""))

    try:
        raw_overrides = getattr(config, "GEO_DOMAIN_OVERRIDES", "{}")
        overrides = json.loads(raw_overrides) if isinstance(raw_overrides, str) else raw_overrides
        if isinstance(overrides, dict):
            for entry in overrides.values():
                if isinstance(entry, dict):
                    _add(entry.get("BASE_URL", ""))
                    _add(entry.get("API_URL", ""))
    except Exception:
        pass

    if getattr(settings, "DEBUG", False):
        hosts.update({"localhost", "127.0.0.1"})

    return hosts


def _is_host_allowed(hostname: str, allowed_hosts: set[str]) -> bool:
    normalized = (hostname or "").strip(".").lower()
    if not normalized:
        return False
    for entry in allowed_hosts:
        if entry.startswith("."):
            suffix = entry[1:]
            if normalized == suffix or normalized.endswith(entry):
                return True
        elif normalized == entry:
            return True
    return False


def parse_positive_int(raw_id: str | None) -> int | None:
    if not raw_id or not str(raw_id).isdigit():
        return None
    value = int(raw_id)
    if 1 <= value <= _MAX_BIGINT:
        return value
    return None


# parse distribution url, app url, or numeric id into (kind, id)
def parse_distribution_reference(
    raw: str | None,
    *,
    allowed_hosts: set[str] | None = None,
) -> tuple[str, int]:
    text = (raw or "").strip()
    if not text:
        raise ValidationError(_("ERROR_DIST_DEP_INVALID_LINK"))

    plain_match = _PLAIN_ID_RE.match(text)
    if plain_match:
        dist_id = parse_positive_int(plain_match.group(1))
        if dist_id is not None:
            return "distribution", dist_id
        raise ValidationError(_("ERROR_DIST_DEP_INVALID_LINK"))

    try:
        parsed = urlparse(text)
    except ValueError as exc:
        raise ValidationError(_("ERROR_DIST_DEP_INVALID_LINK")) from exc

    if parsed.scheme and parsed.scheme.lower() not in ("http", "https"):
        raise ValidationError(_("ERROR_DIST_DEP_INVALID_LINK"))

    if parsed.netloc:
        hosts = allowed_hosts if allowed_hosts is not None else get_allowed_reference_hosts()
        hostname = (parsed.hostname or "").lower()
        if not hostname or not _is_host_allowed(hostname, hosts):
            raise ValidationError(_("ERROR_DIST_DEP_EXTERNAL_HOST"))

    path = parsed.path or ""
    if not parsed.scheme and not parsed.netloc and not path.startswith("/"):
        path = "/" + path

    for pattern in _DIST_PATH_PATTERNS:
        match = pattern.match(path)
        if match:
            dist_id = parse_positive_int(match.group(1))
            if dist_id is not None:
                return "distribution", dist_id
            raise ValidationError(_("ERROR_DIST_DEP_INVALID_LINK"))

    query = parse_qs(parsed.query)
    if path in ("/download.php", "/download.php/"):
        frag_match = _DIST_FRAGMENT_RE.match((parsed.fragment or "").strip())
        if frag_match:
            dist_id = parse_positive_int(frag_match.group(1))
            if dist_id is not None:
                return "distribution", dist_id
        dist_values = query.get("dist")
        if dist_values:
            dist_id = parse_positive_int(dist_values[0])
            if dist_id is not None:
                return "distribution", dist_id
        app_values = query.get("id")
        if app_values:
            app_id = parse_positive_int(app_values[0])
            if app_id is not None:
                return "app", app_id

    if path in ("/app.php", "/app.php/"):
        app_values = query.get("id")
        if app_values:
            app_id = parse_positive_int(app_values[0])
            if app_id is not None:
                return "app", app_id

    raise ValidationError(_("ERROR_DIST_DEP_INVALID_LINK"))


# base queryset of public, active, non-dmca distributions allowed as dependencies
def eligible_dependency_distributions_qs():
    from apps.marketplace.models import Distribution
    from apps.marketplace.services.visibility import parent_app_visible_filter

    return (
        Distribution.objects.select_related("app", "platform")
        .prefetch_related("platforms")
        .filter(
            parent_app_visible_filter(include_private=False, prefix="app__"),
            deleted__isnull=True,
            app__deleted__isnull=True,
            app__is_under_dmca=False,
            app__is_private=False,
        )
    )


# bfs check to prevent self-links or circular dependency chains
def has_dependency_cycle(target_dist_id: int | None, candidate_ids: Iterable[int]) -> bool:
    if not target_dist_id:
        return False

    frontier = [int(pk) for pk in candidate_ids if pk]
    if target_dist_id in frontier:
        return True

    from apps.marketplace.models import Distribution

    visited: set[int] = set()
    while frontier and len(visited) < _MAX_CYCLE_VISITED:
        batch = [pk for pk in frontier if pk not in visited]
        if not batch:
            break
        visited.update(batch)
        next_ids = list(
            Distribution.objects.filter(pk__in=batch)
            .exclude(dependencies__isnull=True)
            .values_list("dependencies__pk", flat=True)
        )
        if target_dist_id in next_ids:
            return True
        frontier = [pk for pk in next_ids if pk and pk not in visited]

    return False


# verify dep ids exist, stay within limit, and do not form cycles
def validate_distribution_dependencies(dep_ids: Iterable[int], *, target_dist=None) -> list:
    unique_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in dep_ids:
        parsed_id = parse_positive_int(str(raw_id)) if not isinstance(raw_id, bool) else None
        if parsed_id is None:
            raise ValidationError(_("ERROR_DIST_DEP_NOT_FOUND"))
        if parsed_id not in seen:
            seen.add(parsed_id)
            unique_ids.append(parsed_id)

    if len(unique_ids) > MAX_DISTRIBUTION_DEPENDENCIES:
        raise ValidationError(_("ERROR_DIST_DEP_TOO_MANY"))

    if not unique_ids:
        return []

    target_id = getattr(target_dist, "pk", None)
    if target_id and target_id in seen:
        raise ValidationError(_("ERROR_DIST_DEP_SELF"))

    found = {
        dist.pk: dist
        for dist in eligible_dependency_distributions_qs().filter(pk__in=unique_ids)
    }
    if len(found) != len(unique_ids):
        raise ValidationError(_("ERROR_DIST_DEP_NOT_FOUND"))

    if target_id and has_dependency_cycle(target_id, unique_ids):
        raise ValidationError(_("ERROR_DIST_DEP_CYCLE"))

    return [found[pk] for pk in unique_ids]


# build preview dict used by dependency picker ui and download rows
def serialize_dependency_preview(dist, *, url_builder=None) -> dict:
    try:
        download_path = reverse("download")
    except NoReverseMatch:
        download_path = "/download.php"
    url = f"{download_path}?id={dist.app_id}#dist-{dist.pk}"
    if url_builder is not None:
        url = url_builder(url)
    from apps.core.media import spire_thumb_url

    return {
        "id": dist.pk,
        "app_id": dist.app_id,
        "app_title": dist.app.title,
        "app_icon_url": spire_thumb_url(dist.app.icon_url, "icon_sm"),
        "version": dist.version,
        "platforms": [str(p) for p in dist.display_platforms],
        "package_family_name": dist.package_family_name or None,
        "has_download": dist.has_download,
        "url": url,
    }


# find matching public downloadable distributions for package dependencies from a manifest
def suggest_dependencies_for_manifest(
    raw_deps: Iterable[str],
    *,
    exclude_dist_id: int | None = None,
    architecture: str | None = None,
    limit_per_dep: int = 5,
) -> list[dict]:
    from django.db.models import Q

    specs: list[tuple[str, str | None]] = []
    seen_keys: set[str] = set()
    for raw in raw_deps:
        cleaned = (raw or "").strip()
        if not cleaned or len(cleaned) > 128:
            continue
        if PFN_REGEX.match(cleaned):
            exact_pfn: str | None = cleaned
            pkg_name = cleaned.rsplit("_", 1)[0]
            dedup_key = cleaned.lower()
        else:
            exact_pfn = None
            pkg_name = cleaned
            dedup_key = cleaned.lower()
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)
        specs.append((pkg_name, exact_pfn))
        if len(specs) >= MAX_DISTRIBUTION_DEPENDENCIES:
            break

    if not specs:
        return []

    arch = (architecture or "").strip().lower()
    if arch not in ("arm", "arm64", "x86", "x64"):
        arch = ""
    arch_re = re.compile(rf"(?<![a-z0-9]){re.escape(arch)}(?![a-z0-9])") if arch else None

    query = Q()
    for pkg_name, exact_pfn in specs:
        if exact_pfn:
            query |= Q(package_family_name__iexact=exact_pfn)
        query |= Q(package_family_name__istartswith=f"{pkg_name}_")
        if len(pkg_name) >= 3:
            query |= Q(app__title__iexact=pkg_name)

    qs = (
        eligible_dependency_distributions_qs()
        .filter(Q(cdn_file_id__isnull=False) | ~Q(url=""))
        .filter(query)
        .order_by("-published", "-pk")
    )
    if exclude_dist_id:
        qs = qs.exclude(pk=exclude_dist_id)

    candidates = list(qs[:200])
    # run a single cycle check first and only filter individually if a cycle is detected
    if exclude_dist_id and candidates and has_dependency_cycle(exclude_dist_id, [d.pk for d in candidates]):
        candidates = [d for d in candidates if not has_dependency_cycle(exclude_dist_id, [d.pk])]

    suggestions: list[dict] = []
    for pkg_name, exact_pfn in specs:
        pkg_lower = pkg_name.lower()
        prefix_lower = f"{pkg_lower}_"
        matched = []
        if exact_pfn:
            exact_lower = exact_pfn.lower()
            matched = [d for d in candidates if (d.package_family_name or "").lower() == exact_lower]
        if not matched:
            matched = [d for d in candidates if (d.package_family_name or "").lower().startswith(prefix_lower)]
        if not matched and len(pkg_name) >= 3:
            matched = [d for d in candidates if (d.app.title or "").lower() == pkg_lower]

        if arch_re and matched:
            matched = sorted(
                matched,
                key=lambda d: 0 if arch_re.search((d.version or "").lower()) else 1,
            )

        suggestions.append({
            "name": pkg_name,
            "package_family_name": exact_pfn,
            "matches": [serialize_dependency_preview(dist) for dist in matched[:limit_per_dep]],
        })

    return suggestions
