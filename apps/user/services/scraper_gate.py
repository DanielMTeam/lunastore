from __future__ import annotations

import hashlib
import ipaddress
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from constance import config
from django.core import signing
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from apps.core.utils import get_country_from_request
from apps.user.models import NetworkGateEntry, ScraperGateEvent
from apps.user.services.abuseipdb import (
    ABUSEIPDB_BLACKLIST_KEY,
    maybe_enqueue_abuseipdb_check,
    score_for_abuse_confidence,
)
from apps.user.services.asn import AsnInfo, is_hosting_asn, lookup_asn, parse_asn_list
from apps.user.services.bot_verify import is_verified_search_bot

logger = logging.getLogger("user")

CAPTCHA_PASS_COOKIE_NAME = "sg_cap_pass"
_CAPTCHA_PASS_SIGNER = signing.TimestampSigner(salt="scraper-gate-captcha-pass")
_RULES_VERSION_KEY = "sg:rules:ver"

_CATALOG_PATHS = frozenset({
    "/index.php",
    "/store.php",
    "/category.php",
    "/app.php",
    "/download.php",
    "/profile.php",
    "/collections.php",
})

_L1_MAX_SIZE = 10000
_L1_GATE_TTL_SEC = 30.0
_L1_AUTH_TOUCH_TTL_SEC = 600.0
_CONFIG_TTL_SEC = 5.0
_RULES_TTL_SEC = 15.0

_config_cache: tuple[float, ScraperGateConfig] | None = None
_rules_cache: tuple[float, Any, RulesSnapshot] | None = None
_l1_gate_cache: dict[str, tuple[float, GateDecision]] = {}
_l1_auth_touch: dict[tuple[str, int], float] = {}


@dataclass(frozen=True)
class ScraperGateConfig:
    mode: str
    captcha_threshold: int
    auth_threshold: int
    captcha_pass_minutes: int
    asn_hosting_enabled: bool
    asn_hosting_score: int
    asn_keyword_heuristic: bool
    behavioral_enabled: bool
    verify_search_bots: bool
    api_enabled: bool
    abuseipdb_enabled: bool
    abuseipdb_daily_limit: int
    ip_window_sec: int
    ip_burst_window_sec: int
    ip_burst_warn: int
    ip_burst_high: int
    search_window_sec: int
    search_warn: int
    search_high: int
    ip_unique_urls_warn: int
    ip_unique_urls_high: int
    ip_ttl_minutes: int
    subnet_window_sec: int
    subnet_min_ips: int
    subnet_max_unique_urls: int
    subnet_max_reqs: int
    subnet_cgnat_auth_users: int
    subnet_score: int
    subnet_ttl_minutes: int
    custom_hosting_asns: frozenset[int]
    allowed_asns: frozenset[int]


@dataclass(frozen=True)
class EntryRule:
    id: int
    action: str
    source: str
    reason: str


@dataclass(frozen=True)
class RulesSnapshot:
    ip_rules: dict[str, EntryRule]
    subnet_rules: dict[str, EntryRule]
    asn_rules: dict[int, EntryRule]
    country_rules: dict[str, EntryRule]
    cidr_rules: tuple[tuple[ipaddress._BaseNetwork, EntryRule], ...]


@dataclass
class GateDecision:
    decision: str = ScraperGateEvent.Decision.ALLOW
    score: int = 0
    ip: str = ""
    subnet: str = ""
    asn: int | None = None
    asn_org: str = ""
    country_code: str = ""
    trigger_type: str = ""
    reasons: list[str] = field(default_factory=list)
    entry_id: int | None = None
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def should_block_or_gate(self) -> bool:
        return self.decision != ScraperGateEvent.Decision.ALLOW


@dataclass
class _SignalsSnapshot:
    auto_ip_active: bool = False
    auto_subnet_active: bool = False
    abuse_confidence: int | None = None
    abuse_blacklisted: bool = False
    burst_hits: int = 0
    search_hits: int = 0
    ip_reqs: int = 0
    ip_unique_urls: int = 0
    trap_hits: int = 0
    subnet_ips: int = 0
    subnet_unique_urls: int = 0
    subnet_reqs: int = 0
    subnet_auth_users: int = 0


def is_non_routable_ip(ip: str | None) -> bool:
    if not ip:
        return True
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
    )


def get_subnet_cidr(ip: str) -> str:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    prefix = 24 if addr.version == 4 else 48
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


def _ua_digest(request) -> str:
    ua = request.META.get("HTTP_USER_AGENT", "") if request is not None else ""
    return hashlib.sha256(ua.encode("utf-8", errors="ignore")).hexdigest()[:16]


def build_captcha_pass_token(request, ip: str) -> str:
    return _CAPTCHA_PASS_SIGNER.sign(f"{ip}:{_ua_digest(request)}")


def has_valid_captcha_pass(request, ip: str, pass_minutes: int) -> bool:
    if request is None or pass_minutes <= 0 or not ip:
        return False
    token = request.COOKIES.get(CAPTCHA_PASS_COOKIE_NAME)
    if not token:
        return False
    try:
        raw_val = _CAPTCHA_PASS_SIGNER.unsign(token, max_age=int(pass_minutes) * 60)
    except (signing.BadSignature, signing.SignatureExpired):
        return False
    expected = f"{ip}:{_ua_digest(request)}"
    return constant_time_compare(raw_val, expected)


def _get_raw_redis():
    try:
        from django_redis import get_redis_connection

        return get_redis_connection("default")
    except Exception:
        return None


def _url_signature(request) -> str:
    path = getattr(request, "path", "") or "/"
    get_params = getattr(request, "GET", None)
    if get_params is None:
        return hashlib.sha1(path.encode("utf-8", errors="ignore")).hexdigest()[:12]
    parts = [path]
    for param in ("id", "page", "sort", "type", "category", "q"):
        val = get_params.get(param)
        if val:
            parts.append(f"{param}={val[:48]}")
    raw = "&".join(parts)
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _bump_fallback_int(key: str, ttl: int) -> int:
    if cache.add(key, 1, timeout=ttl):
        return 1
    try:
        return int(cache.incr(key))
    except Exception:
        cache.set(key, 1, timeout=ttl)
        return 1


def _add_fallback_set(key: str, value: str, ttl: int) -> int:
    current = cache.get(key)
    if not isinstance(current, set):
        current = set()
    if value not in current:
        current.add(value)
        cache.set(key, current, timeout=ttl)
    return len(current)


def _get_fallback_set_len(key: str) -> int:
    current = cache.get(key)
    return len(current) if isinstance(current, set) else 0


class ScraperGateService:
    @classmethod
    def reset_caches(cls) -> None:
        global _config_cache, _rules_cache
        _config_cache = None
        _rules_cache = None
        _l1_gate_cache.clear()
        _l1_auth_touch.clear()

    @classmethod
    def invalidate_config_cache(cls) -> None:
        global _config_cache
        _config_cache = None

    @classmethod
    def invalidate_rules_cache(cls) -> None:
        global _rules_cache
        _rules_cache = None
        _l1_gate_cache.clear()
        try:
            if cache.add(_RULES_VERSION_KEY, 1, timeout=None):
                return
            cache.incr(_RULES_VERSION_KEY)
        except Exception:
            cache.set(_RULES_VERSION_KEY, int(time.time()), timeout=None)

    @classmethod
    def get_config(cls) -> ScraperGateConfig:
        global _config_cache
        now = time.monotonic()
        if _config_cache is not None and _config_cache[0] > now:
            return _config_cache[1]

        mode = str(getattr(config, "SCRAPER_GATE_MODE", "off") or "off").strip().lower()
        if mode not in {"off", "shadow", "enforce"}:
            mode = "off"

        cfg = ScraperGateConfig(
            mode=mode,
            captcha_threshold=max(1, int(getattr(config, "SCRAPER_GATE_CAPTCHA_THRESHOLD", 50))),
            auth_threshold=max(1, int(getattr(config, "SCRAPER_GATE_AUTH_THRESHOLD", 70))),
            captcha_pass_minutes=max(0, int(getattr(config, "SCRAPER_GATE_CAPTCHA_PASS_MINUTES", 10))),
            asn_hosting_enabled=bool(getattr(config, "SCRAPER_GATE_ASN_HOSTING_ENABLED", True)),
            asn_hosting_score=max(0, int(getattr(config, "SCRAPER_GATE_ASN_HOSTING_SCORE", 30))),
            asn_keyword_heuristic=bool(getattr(config, "SCRAPER_GATE_ASN_KEYWORD_HEURISTIC", True)),
            behavioral_enabled=bool(getattr(config, "SCRAPER_GATE_BEHAVIORAL_ENABLED", True)),
            verify_search_bots=bool(getattr(config, "SCRAPER_GATE_VERIFY_SEARCH_BOTS", True)),
            api_enabled=bool(getattr(config, "SCRAPER_GATE_API_ENABLED", False)),
            abuseipdb_enabled=bool(getattr(config, "SCRAPER_GATE_ABUSEIPDB_ENABLED", False)),
            abuseipdb_daily_limit=max(0, int(getattr(config, "SCRAPER_GATE_ABUSEIPDB_DAILY_LIMIT", 800))),
            ip_window_sec=max(10, int(getattr(config, "SCRAPER_GATE_IP_WINDOW_SEC", 300))),
            ip_burst_window_sec=max(5, int(getattr(config, "SCRAPER_GATE_IP_BURST_WINDOW_SEC", 30))),
            ip_burst_warn=max(1, int(getattr(config, "SCRAPER_GATE_IP_BURST_WARN", 20))),
            ip_burst_high=max(1, int(getattr(config, "SCRAPER_GATE_IP_BURST_HIGH", 40))),
            search_window_sec=max(10, int(getattr(config, "SCRAPER_GATE_SEARCH_WINDOW_SEC", 120))),
            search_warn=max(1, int(getattr(config, "SCRAPER_GATE_SEARCH_WARN", 12))),
            search_high=max(1, int(getattr(config, "SCRAPER_GATE_SEARCH_HIGH", 25))),
            ip_unique_urls_warn=max(1, int(getattr(config, "SCRAPER_GATE_IP_UNIQUE_URLS_WARN", 25))),
            ip_unique_urls_high=max(1, int(getattr(config, "SCRAPER_GATE_IP_UNIQUE_URLS_HIGH", 45))),
            ip_ttl_minutes=max(1, int(getattr(config, "SCRAPER_GATE_IP_TTL_MINUTES", 360))),
            subnet_window_sec=max(30, int(getattr(config, "SCRAPER_GATE_SUBNET_WINDOW_SEC", 600))),
            subnet_min_ips=max(2, int(getattr(config, "SCRAPER_GATE_SUBNET_MIN_IPS", 4))),
            subnet_max_unique_urls=max(1, int(getattr(config, "SCRAPER_GATE_SUBNET_MAX_UNIQUE_URLS", 40))),
            subnet_max_reqs=max(1, int(getattr(config, "SCRAPER_GATE_SUBNET_MAX_REQS", 80))),
            subnet_cgnat_auth_users=max(1, int(getattr(config, "SCRAPER_GATE_SUBNET_CGNAT_AUTH_USERS", 3))),
            subnet_score=max(0, int(getattr(config, "SCRAPER_GATE_SUBNET_SCORE", 40))),
            subnet_ttl_minutes=max(1, int(getattr(config, "SCRAPER_GATE_SUBNET_TTL_MINUTES", 720))),
            custom_hosting_asns=parse_asn_list(getattr(config, "SCRAPER_GATE_CUSTOM_HOSTING_ASNS", "")),
            allowed_asns=parse_asn_list(getattr(config, "SCRAPER_GATE_ALLOWED_ASNS", "")),
        )
        _config_cache = (now + _CONFIG_TTL_SEC, cfg)
        return cfg

    @classmethod
    def get_rules_snapshot(cls) -> RulesSnapshot:
        global _rules_cache
        now = time.monotonic()
        try:
            redis_ver = cache.get(_RULES_VERSION_KEY, 0)
        except Exception:
            redis_ver = 0

        if _rules_cache is not None and _rules_cache[0] > now and _rules_cache[1] == redis_ver:
            return _rules_cache[2]

        ip_rules: dict[str, EntryRule] = {}
        subnet_rules: dict[str, EntryRule] = {}
        asn_rules: dict[int, EntryRule] = {}
        country_rules: dict[str, EntryRule] = {}
        cidr_list: list[tuple[ipaddress._BaseNetwork, EntryRule]] = []

        priority_order = {
            NetworkGateEntry.Action.ALLOW: 4,
            NetworkGateEntry.Action.BLOCK: 3,
            NetworkGateEntry.Action.REQUIRE_AUTH: 2,
            NetworkGateEntry.Action.REQUIRE_CAPTCHA: 1,
        }

        def _prefer(existing: EntryRule | None, new_rule: EntryRule) -> EntryRule:
            if existing is None:
                return new_rule
            if priority_order.get(new_rule.action, 0) >= priority_order.get(existing.action, 0):
                return new_rule
            return existing

        try:
            current_time = timezone.now()
            rows = NetworkGateEntry.objects.filter(is_active=True).filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=current_time)
            ).only("id", "target_type", "target_value", "action", "source", "reason")

            for row in rows:
                rule = EntryRule(
                    id=row.id,
                    action=row.action,
                    source=row.source,
                    reason=row.reason,
                )
                if row.target_type == NetworkGateEntry.TargetType.IP:
                    ip_rules[row.target_value] = _prefer(ip_rules.get(row.target_value), rule)
                elif row.target_type == NetworkGateEntry.TargetType.CIDR:
                    try:
                        net = ipaddress.ip_network(row.target_value, strict=False)
                        if (net.version == 4 and net.prefixlen == 24) or (net.version == 6 and net.prefixlen == 48):
                            subnet_rules[str(net)] = _prefer(subnet_rules.get(str(net)), rule)
                        else:
                            cidr_list.append((net, rule))
                    except ValueError:
                        continue
                elif row.target_type == NetworkGateEntry.TargetType.ASN:
                    try:
                        asn_num = int(row.target_value)
                        asn_rules[asn_num] = _prefer(asn_rules.get(asn_num), rule)
                    except ValueError:
                        continue
                elif row.target_type == NetworkGateEntry.TargetType.COUNTRY:
                    cc = row.target_value.upper()
                    country_rules[cc] = _prefer(country_rules.get(cc), rule)
        except Exception as exc:
            logger.warning("Failed to load NetworkGateEntry rules: %s", exc)

        snapshot = RulesSnapshot(
            ip_rules=ip_rules,
            subnet_rules=subnet_rules,
            asn_rules=asn_rules,
            country_rules=country_rules,
            cidr_rules=tuple(cidr_list),
        )
        _rules_cache = (now + _RULES_TTL_SEC, redis_ver, snapshot)
        return snapshot

    @classmethod
    def mark_authenticated_subnet(cls, ip: str | None, user_id: int | None) -> None:
        if not ip or not user_id or is_non_routable_ip(ip):
            return
        subnet = get_subnet_cidr(ip)
        if not subnet:
            return
        now = time.monotonic()
        touch_key = (subnet, int(user_id))
        expires = _l1_auth_touch.get(touch_key)
        if expires is not None and expires > now:
            return
        if len(_l1_auth_touch) >= _L1_MAX_SIZE:
            _l1_auth_touch.clear()
        _l1_auth_touch[touch_key] = now + _L1_AUTH_TOUCH_TTL_SEC

        conn = _get_raw_redis()
        redis_key = f"sg:sub:auth:{subnet}"
        if conn is not None:
            try:
                pipe = conn.pipeline(transaction=False)
                pipe.pfadd(redis_key, str(user_id))
                pipe.expire(redis_key, 3600, nx=True)
                pipe.execute()
                return
            except Exception:
                pass
        _add_fallback_set(redis_key, str(user_id), 3600)

    @classmethod
    def record_login_redirect_trap(cls, ip: str | None) -> None:
        if not ip or is_non_routable_ip(ip):
            return
        conn = _get_raw_redis()
        key = f"sg:ip:trap:{ip}"
        if conn is not None:
            try:
                pipe = conn.pipeline(transaction=False)
                pipe.incr(key)
                pipe.expire(key, 300, nx=True)
                pipe.execute()
                return
            except Exception:
                pass
        _bump_fallback_int(key, 300)

    @classmethod
    def _match_snapshot_rule(
        cls,
        snapshot: RulesSnapshot,
        *,
        ip: str,
        subnet: str,
        asn_num: int | None,
        country_code: str,
    ) -> EntryRule | None:
        candidates: list[EntryRule] = []
        if ip in snapshot.ip_rules:
            candidates.append(snapshot.ip_rules[ip])
        if subnet and subnet in snapshot.subnet_rules:
            candidates.append(snapshot.subnet_rules[subnet])
        if snapshot.cidr_rules:
            try:
                addr = ipaddress.ip_address(ip)
                for net, rule in snapshot.cidr_rules:
                    if addr in net:
                        candidates.append(rule)
            except ValueError:
                pass
        if asn_num is not None and asn_num in snapshot.asn_rules:
            candidates.append(snapshot.asn_rules[asn_num])
        if country_code and country_code.upper() in snapshot.country_rules:
            candidates.append(snapshot.country_rules[country_code.upper()])

        if not candidates:
            return None
        priority = {
            NetworkGateEntry.Action.ALLOW: 4,
            NetworkGateEntry.Action.BLOCK: 3,
            NetworkGateEntry.Action.REQUIRE_AUTH: 2,
            NetworkGateEntry.Action.REQUIRE_CAPTCHA: 1,
        }
        return max(candidates, key=lambda item: priority.get(item.action, 0))

    @classmethod
    def _collect_signals_redis(
        cls,
        conn,
        *,
        ip: str,
        subnet: str,
        url_sig: str,
        is_catalog: bool,
        is_search: bool,
        is_trap: bool,
        cfg: ScraperGateConfig,
    ) -> _SignalsSnapshot:
        pipe = conn.pipeline(transaction=False)
        idx: dict[str, int] = {}
        op_count = 0

        def _push(name: str, result_index_offset: int = 0):
            nonlocal op_count
            idx[name] = op_count + result_index_offset
            op_count += 1

        pipe.get(f"sg:auto:ip:{ip}")
        _push("auto_ip")

        if subnet:
            pipe.get(f"sg:auto:sub:{subnet}")
            _push("auto_sub")

        if cfg.abuseipdb_enabled:
            pipe.get(f"sg:abuse:{ip}")
            _push("abuse_conf")
            pipe.sismember(ABUSEIPDB_BLACKLIST_KEY, ip)
            _push("abuse_bl")

        if cfg.behavioral_enabled:
            pipe.incr(f"sg:ip:burst:{ip}")
            _push("burst")
            pipe.expire(f"sg:ip:burst:{ip}", cfg.ip_burst_window_sec, nx=True)
            _push("burst_exp")

            if is_search:
                pipe.incr(f"sg:ip:search:{ip}")
                _push("search")
                pipe.expire(f"sg:ip:search:{ip}", cfg.search_window_sec, nx=True)
                _push("search_exp")

            pipe.incr(f"sg:ip:req:{ip}")
            _push("ip_req")
            pipe.expire(f"sg:ip:req:{ip}", cfg.ip_window_sec, nx=True)
            _push("ip_req_exp")

            if is_catalog:
                pipe.pfadd(f"sg:ip:urls:{ip}", url_sig)
                _push("ip_urls_add")
                pipe.expire(f"sg:ip:urls:{ip}", cfg.ip_window_sec, nx=True)
                _push("ip_urls_exp")
                pipe.pfcount(f"sg:ip:urls:{ip}")
                _push("ip_urls")

            if is_trap:
                pipe.incr(f"sg:ip:trap:{ip}")
                _push("trap")
                pipe.expire(f"sg:ip:trap:{ip}", cfg.ip_window_sec, nx=True)
                _push("trap_exp")
            else:
                pipe.get(f"sg:ip:trap:{ip}")
                _push("trap")

            if subnet:
                pipe.pfadd(f"sg:sub:ips:{subnet}", ip)
                _push("sub_ips_add")
                pipe.expire(f"sg:sub:ips:{subnet}", cfg.subnet_window_sec, nx=True)
                _push("sub_ips_exp")
                pipe.pfcount(f"sg:sub:ips:{subnet}")
                _push("sub_ips")

                if is_catalog:
                    pipe.pfadd(f"sg:sub:urls:{subnet}", url_sig)
                    _push("sub_urls_add")
                    pipe.expire(f"sg:sub:urls:{subnet}", cfg.subnet_window_sec, nx=True)
                    _push("sub_urls_exp")
                    pipe.pfcount(f"sg:sub:urls:{subnet}")
                    _push("sub_urls")

                pipe.incr(f"sg:sub:req:{subnet}")
                _push("sub_req")
                pipe.expire(f"sg:sub:req:{subnet}", cfg.subnet_window_sec, nx=True)
                _push("sub_req_exp")

                pipe.pfcount(f"sg:sub:auth:{subnet}")
                _push("sub_auth")

        res = pipe.execute()

        def _int_at(name: str, default: int | None = 0) -> int | None:
            pos = idx.get(name)
            if pos is None:
                return default
            raw = res[pos]
            if raw is None:
                return default
            try:
                return int(raw)
            except (TypeError, ValueError):
                return default

        raw_abuse = res[idx["abuse_conf"]] if "abuse_conf" in idx else None
        abuse_conf: int | None = None
        if raw_abuse is not None:
            try:
                abuse_conf = int(raw_abuse)
            except (TypeError, ValueError):
                abuse_conf = None

        return _SignalsSnapshot(
            auto_ip_active=bool(res[idx["auto_ip"]]),
            auto_subnet_active=bool("auto_sub" in idx and res[idx["auto_sub"]]),
            abuse_confidence=abuse_conf,
            abuse_blacklisted=bool("abuse_bl" in idx and res[idx["abuse_bl"]]),
            burst_hits=_int_at("burst", 0) or 0,
            search_hits=_int_at("search", 0) or 0,
            ip_reqs=_int_at("ip_req", 0) or 0,
            ip_unique_urls=_int_at("ip_urls", 0) or 0,
            trap_hits=_int_at("trap", 0) or 0,
            subnet_ips=_int_at("sub_ips", 0) or 0,
            subnet_unique_urls=_int_at("sub_urls", 0) or 0,
            subnet_reqs=_int_at("sub_req", 0) or 0,
            subnet_auth_users=_int_at("sub_auth", 0) or 0,
        )

    @classmethod
    def _collect_signals_fallback(
        cls,
        *,
        ip: str,
        subnet: str,
        url_sig: str,
        is_catalog: bool,
        is_search: bool,
        is_trap: bool,
        cfg: ScraperGateConfig,
    ) -> _SignalsSnapshot:
        snap = _SignalsSnapshot(
            auto_ip_active=bool(cache.get(f"sg:auto:ip:{ip}")),
            auto_subnet_active=bool(subnet and cache.get(f"sg:auto:sub:{subnet}")),
        )
        if cfg.abuseipdb_enabled:
            raw_conf = cache.get(f"sg:abuse:{ip}")
            if raw_conf is not None:
                try:
                    snap.abuse_confidence = int(raw_conf)
                except (TypeError, ValueError):
                    snap.abuse_confidence = None
            bl_set = cache.get(ABUSEIPDB_BLACKLIST_KEY)
            if isinstance(bl_set, (set, frozenset)) and ip in bl_set:
                snap.abuse_blacklisted = True

        if not cfg.behavioral_enabled:
            return snap

        snap.burst_hits = _bump_fallback_int(f"sg:ip:burst:{ip}", cfg.ip_burst_window_sec)
        if is_search:
            snap.search_hits = _bump_fallback_int(f"sg:ip:search:{ip}", cfg.search_window_sec)
        snap.ip_reqs = _bump_fallback_int(f"sg:ip:req:{ip}", cfg.ip_window_sec)
        if is_catalog:
            snap.ip_unique_urls = _add_fallback_set(f"sg:ip:urls:{ip}", url_sig, cfg.ip_window_sec)
        if is_trap:
            snap.trap_hits = _bump_fallback_int(f"sg:ip:trap:{ip}", cfg.ip_window_sec)
        else:
            snap.trap_hits = int(cache.get(f"sg:ip:trap:{ip}") or 0)

        if subnet:
            snap.subnet_ips = _add_fallback_set(f"sg:sub:ips:{subnet}", ip, cfg.subnet_window_sec)
            if is_catalog:
                snap.subnet_unique_urls = _add_fallback_set(f"sg:sub:urls:{subnet}", url_sig, cfg.subnet_window_sec)
            snap.subnet_reqs = _bump_fallback_int(f"sg:sub:req:{subnet}", cfg.subnet_window_sec)
            snap.subnet_auth_users = _get_fallback_set_len(f"sg:sub:auth:{subnet}")

        return snap

    @classmethod
    def _set_auto_gate_flag(cls, key: str, ttl_minutes: int) -> bool:
        ttl_sec = max(60, int(ttl_minutes) * 60)
        conn = _get_raw_redis()
        if conn is not None:
            try:
                return bool(conn.set(key, "1", ex=ttl_sec, nx=True))
            except Exception:
                pass
        return bool(cache.add(key, "1", timeout=ttl_sec))

    @classmethod
    def _enqueue_auto_entry(
        cls,
        *,
        target_type: str,
        target_value: str,
        source: str,
        ttl_minutes: int,
        reason: str,
        meta: dict[str, Any],
    ) -> None:
        try:
            from apps.user.tasks import record_scraper_gate_auto_entry_task

            record_scraper_gate_auto_entry_task.enqueue(
                target_type=target_type,
                target_value=target_value,
                action=NetworkGateEntry.Action.REQUIRE_AUTH,
                source=source,
                ttl_minutes=ttl_minutes,
                reason=reason,
                meta=meta,
            )
        except Exception as exc:
            logger.debug("Failed to enqueue auto gate entry: %s", exc)

    @classmethod
    def _enqueue_event(cls, request, decision: GateDecision, mode: str) -> None:
        if not decision.should_block_or_gate:
            return
        dedup_key = f"sg:evdedup:{decision.ip}:{decision.decision}:{decision.trigger_type}"
        try:
            if not cache.add(dedup_key, 1, timeout=300):
                return
        except Exception:
            pass
        try:
            from apps.user.tasks import record_scraper_gate_event_task

            record_scraper_gate_event_task.enqueue(payload={
                "ip": decision.ip,
                "subnet": decision.subnet,
                "asn": decision.asn,
                "asn_org": decision.asn_org,
                "country_code": decision.country_code,
                "score": decision.score,
                "decision": decision.decision,
                "trigger_type": decision.trigger_type,
                "mode": mode,
                "path": (getattr(request, "path", "") or "")[:255],
                "user_agent": (request.META.get("HTTP_USER_AGENT", "") if request else "")[:255],
                "entry_id": decision.entry_id,
                "details": decision.details,
            })
        except Exception as exc:
            logger.debug("Failed to enqueue ScraperGateEvent: %s", exc)

    @classmethod
    def evaluate(
        cls,
        request,
        *,
        ip: str,
        cfg: ScraperGateConfig | None = None,
    ) -> GateDecision:
        cfg = cfg or cls.get_config()
        if cfg.mode == "off" or is_non_routable_ip(ip):
            return GateDecision(ip=ip)

        subnet = get_subnet_cidr(ip)
        now = time.monotonic()

        # L1 RAM fast path for already hard-gated IPs
        l1_hit = _l1_gate_cache.get(ip)
        if isinstance(l1_hit, tuple) and l1_hit[0] > now:
            cached_decision = l1_hit[1]
            if cached_decision.decision in (
                ScraperGateEvent.Decision.AUTH_WALL,
                ScraperGateEvent.Decision.BLOCK,
            ):
                return cached_decision

        try:
            return cls._evaluate_inner(request, ip=ip, subnet=subnet, cfg=cfg, now=now)
        except Exception as exc:
            logger.warning("ScraperGateService fail-open due to error for %s: %s", ip, exc)
            return GateDecision(ip=ip, subnet=subnet)

    @classmethod
    def _evaluate_inner(
        cls,
        request,
        *,
        ip: str,
        subnet: str,
        cfg: ScraperGateConfig,
        now: float,
    ) -> GateDecision:
        ua = request.META.get("HTTP_USER_AGENT", "") if request else ""
        if cfg.verify_search_bots:
            is_bot, bot_name = is_verified_search_bot(ip, ua)
            if is_bot:
                return GateDecision(
                    decision=ScraperGateEvent.Decision.ALLOW,
                    ip=ip,
                    subnet=subnet,
                    trigger_type=f"verified_bot:{bot_name}",
                )

        asn_info: AsnInfo | None = lookup_asn(ip)
        asn_num = asn_info.asn if asn_info else None
        asn_org = asn_info.org if asn_info else ""
        country_code = get_country_from_request(request) if request else "Unknown"
        if country_code == "Unknown":
            country_code = ""

        snapshot = cls.get_rules_snapshot()
        manual_rule = cls._match_snapshot_rule(
            snapshot,
            ip=ip,
            subnet=subnet,
            asn_num=asn_num,
            country_code=country_code,
        )
        if manual_rule and manual_rule.action == NetworkGateEntry.Action.ALLOW:
            return GateDecision(
                decision=ScraperGateEvent.Decision.ALLOW,
                ip=ip,
                subnet=subnet,
                asn=asn_num,
                asn_org=asn_org,
                country_code=country_code,
                trigger_type="allowlist_rule",
                entry_id=manual_rule.id,
            )

        path = getattr(request, "path", "") or "/"
        is_search = path == "/search.php"
        is_catalog = path in _CATALOG_PATHS or path.startswith("/get_dist_file/")
        is_trap = path == "/download.php"
        url_sig = _url_signature(request) if is_catalog else ""

        conn = _get_raw_redis()
        if conn is not None:
            try:
                signals = cls._collect_signals_redis(
                    conn,
                    ip=ip,
                    subnet=subnet,
                    url_sig=url_sig,
                    is_catalog=is_catalog,
                    is_search=is_search,
                    is_trap=is_trap,
                    cfg=cfg,
                )
            except Exception as exc:
                logger.debug("Redis pipeline fallback for ScraperGate: %s", exc)
                signals = cls._collect_signals_fallback(
                    ip=ip,
                    subnet=subnet,
                    url_sig=url_sig,
                    is_catalog=is_catalog,
                    is_search=is_search,
                    is_trap=is_trap,
                    cfg=cfg,
                )
        else:
            signals = cls._collect_signals_fallback(
                ip=ip,
                subnet=subnet,
                url_sig=url_sig,
                is_catalog=is_catalog,
                is_search=is_search,
                is_trap=is_trap,
                cfg=cfg,
            )

        score = 0
        behavioral_score = 0
        reasons: list[str] = []
        primary_trigger = ""

        # 1. Hosting / Datacenter ASN signal (+30 by default)
        hosting_match = False
        if cfg.asn_hosting_enabled and asn_info is not None:
            hosting_match, asn_reason = is_hosting_asn(
                asn_info,
                custom_hosting_asns=cfg.custom_hosting_asns,
                allowed_asns=cfg.allowed_asns,
                use_keyword_heuristic=cfg.asn_keyword_heuristic,
            )
            if hosting_match:
                score += cfg.asn_hosting_score
                reasons.append(asn_reason)
                primary_trigger = primary_trigger or "asn_hosting"

        # 2. Behavioral signals (IP + Subnet)
        if cfg.behavioral_enabled:
            if signals.search_hits >= cfg.search_high:
                behavioral_score += 45
                reasons.append(f"search_high:{signals.search_hits}")
                primary_trigger = primary_trigger or "search_velocity"
            elif signals.search_hits >= cfg.search_warn:
                behavioral_score += 25
                reasons.append(f"search_warn:{signals.search_hits}")
                primary_trigger = primary_trigger or "search_velocity"

            if signals.burst_hits >= cfg.ip_burst_high:
                behavioral_score += 45
                reasons.append(f"burst_high:{signals.burst_hits}")
                primary_trigger = primary_trigger or "burst_velocity"
            elif signals.burst_hits >= cfg.ip_burst_warn:
                behavioral_score += 25
                reasons.append(f"burst_warn:{signals.burst_hits}")
                primary_trigger = primary_trigger or "burst_velocity"

            if signals.ip_unique_urls >= cfg.ip_unique_urls_high:
                behavioral_score += 45
                reasons.append(f"urls_high:{signals.ip_unique_urls}")
                primary_trigger = primary_trigger or "url_enumeration"
            elif signals.ip_unique_urls >= cfg.ip_unique_urls_warn:
                behavioral_score += 25
                reasons.append(f"urls_warn:{signals.ip_unique_urls}")
                primary_trigger = primary_trigger or "url_enumeration"

            if signals.trap_hits >= 15:
                behavioral_score += 20
                reasons.append(f"trap_hits:{signals.trap_hits}")
                primary_trigger = primary_trigger or "trap_hits"

            subnet_triggered_now = bool(
                subnet
                and signals.subnet_ips >= cfg.subnet_min_ips
                and (
                    signals.subnet_unique_urls >= cfg.subnet_max_unique_urls
                    or signals.subnet_reqs >= cfg.subnet_max_reqs
                )
                and signals.subnet_auth_users < cfg.subnet_cgnat_auth_users
            )
            if subnet_triggered_now or signals.auto_subnet_active:
                behavioral_score += cfg.subnet_score
                reasons.append(
                    f"subnet_anomaly:{signals.subnet_ips}ips/{signals.subnet_unique_urls}urls"
                )
                primary_trigger = primary_trigger or "subnet_velocity"
                if subnet_triggered_now and not signals.auto_subnet_active:
                    if cls._set_auto_gate_flag(f"sg:auto:sub:{subnet}", cfg.subnet_ttl_minutes):
                        cls._enqueue_auto_entry(
                            target_type=NetworkGateEntry.TargetType.CIDR,
                            target_value=subnet,
                            source=NetworkGateEntry.Source.AUTO_SUBNET,
                            ttl_minutes=cfg.subnet_ttl_minutes,
                            reason=f"Auto subnet gate ({signals.subnet_ips} anon IPs, {signals.subnet_unique_urls} URLs)",
                            meta={
                                "score": min(100, score + behavioral_score),
                                "asn": asn_num,
                                "asn_org": asn_org,
                                "country_code": country_code,
                                "subnet_ips": signals.subnet_ips,
                                "subnet_unique_urls": signals.subnet_unique_urls,
                                "subnet_reqs": signals.subnet_reqs,
                                "subnet_auth_users": signals.subnet_auth_users,
                            },
                        )

            if signals.auto_ip_active:
                behavioral_score = max(behavioral_score, cfg.auth_threshold)
                reasons.append("auto_ip_gate")
                primary_trigger = primary_trigger or "auto_ip"

            score += behavioral_score

        # 3. AbuseIPDB cached score (+ async enrichment on miss for hosting/suspicious IPs)
        if cfg.abuseipdb_enabled:
            abuse_points, abuse_reason = score_for_abuse_confidence(
                signals.abuse_confidence,
                in_blacklist=signals.abuse_blacklisted,
            )
            if abuse_points > 0:
                score += abuse_points
                reasons.append(abuse_reason)
                primary_trigger = primary_trigger or "abuseipdb"
            elif signals.abuse_confidence is None and (hosting_match or behavioral_score >= 20):
                maybe_enqueue_abuseipdb_check(ip, cfg.abuseipdb_daily_limit)

        # Auto-persist /32 IP gate if behavioral threshold strongly crossed
        if cfg.behavioral_enabled and not signals.auto_ip_active and (
            behavioral_score >= 45 or (score >= cfg.auth_threshold and behavioral_score >= 25)
        ):
            if cls._set_auto_gate_flag(f"sg:auto:ip:{ip}", cfg.ip_ttl_minutes):
                cls._enqueue_auto_entry(
                    target_type=NetworkGateEntry.TargetType.IP,
                    target_value=ip,
                    source=NetworkGateEntry.Source.AUTO_IP,
                    ttl_minutes=cfg.ip_ttl_minutes,
                    reason=f"Auto IP gate ({', '.join(reasons[:3])})",
                    meta={
                        "score": min(100, score),
                        "asn": asn_num,
                        "asn_org": asn_org,
                        "country_code": country_code,
                        "burst": signals.burst_hits,
                        "search": signals.search_hits,
                        "unique_urls": signals.ip_unique_urls,
                    },
                )

        # 4. Apply explicit NetworkGateEntry overrides (require_captcha / require_auth / block)
        decision_type = ScraperGateEvent.Decision.ALLOW
        entry_id: int | None = None
        if manual_rule is not None:
            entry_id = manual_rule.id
            if manual_rule.action == NetworkGateEntry.Action.BLOCK:
                score = 100
                decision_type = ScraperGateEvent.Decision.BLOCK
                reasons.append(f"rule_block:{manual_rule.source}")
                primary_trigger = primary_trigger or "manual_rule"
            elif manual_rule.action == NetworkGateEntry.Action.REQUIRE_AUTH:
                score = max(score, cfg.auth_threshold)
                reasons.append(f"rule_auth:{manual_rule.source}")
                primary_trigger = primary_trigger or manual_rule.source
            elif manual_rule.action == NetworkGateEntry.Action.REQUIRE_CAPTCHA:
                score = max(score, cfg.captcha_threshold)
                reasons.append(f"rule_captcha:{manual_rule.source}")
                primary_trigger = primary_trigger or manual_rule.source

        score = min(100, max(0, score))

        if decision_type != ScraperGateEvent.Decision.BLOCK:
            if score >= cfg.auth_threshold:
                decision_type = ScraperGateEvent.Decision.AUTH_WALL
            elif score >= cfg.captcha_threshold:
                if has_valid_captcha_pass(request, ip, cfg.captcha_pass_minutes):
                    decision_type = ScraperGateEvent.Decision.ALLOW
                else:
                    decision_type = ScraperGateEvent.Decision.CAPTCHA

        result = GateDecision(
            decision=decision_type,
            score=score,
            ip=ip,
            subnet=subnet,
            asn=asn_num,
            asn_org=asn_org,
            country_code=country_code,
            trigger_type=primary_trigger or "score_threshold",
            reasons=reasons,
            entry_id=entry_id,
            details={
                "burst": signals.burst_hits,
                "search": signals.search_hits,
                "unique_urls": signals.ip_unique_urls,
                "ip_reqs": signals.ip_reqs,
                "trap_hits": signals.trap_hits,
                "subnet_ips": signals.subnet_ips,
                "subnet_urls": signals.subnet_unique_urls,
                "subnet_auth": signals.subnet_auth_users,
                "abuse_confidence": signals.abuse_confidence,
                "abuse_blacklisted": signals.abuse_blacklisted,
                "reasons": reasons,
            },
        )

        if result.decision in (
            ScraperGateEvent.Decision.AUTH_WALL,
            ScraperGateEvent.Decision.BLOCK,
        ):
            if len(_l1_gate_cache) >= _L1_MAX_SIZE:
                _l1_gate_cache.clear()
            _l1_gate_cache[ip] = (now + _L1_GATE_TTL_SEC, result)

        if result.should_block_or_gate:
            cls._enqueue_event(request, result, cfg.mode)

        return result
