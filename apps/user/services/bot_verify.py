from __future__ import annotations

import ipaddress
import logging
import time

import dns.resolver
import dns.reversename
from django.core.cache import cache

logger = logging.getLogger("user")

BOT_UA_SUFFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("googlebot", (".googlebot.com", ".google.com")),
    ("yandex", (".yandex.ru", ".yandex.net", ".yandex.com")),
    ("bingbot", (".search.msn.com",)),
    ("duckduckbot", (".duckduckgo.com",)),
    ("applebot", (".applebot.apple.com",)),
)

_L1_MAX_SIZE = 4096
_L1_TTL_SECONDS = 300
_l1_bot_cache: dict[str, tuple[float, bool, str]] = {}


def reset_bot_verify_cache() -> None:
    _l1_bot_cache.clear()


def _detect_claimed_bot(user_agent: str) -> tuple[str, tuple[str, ...]] | None:
    if not user_agent:
        return None
    ua_lower = user_agent.lower()
    for bot_name, suffixes in BOT_UA_SUFFIXES:
        if bot_name in ua_lower:
            return bot_name, suffixes
    return None


def _build_resolver() -> dns.resolver.Resolver:
    resolver = dns.resolver.Resolver()
    resolver.timeout = 1.0
    resolver.lifetime = 1.0
    return resolver


def _verify_rdns_fdns(ip: str, suffixes: tuple[str, ...]) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip)
    except ValueError:
        return False

    resolver = _build_resolver()
    try:
        rev_name = dns.reversename.from_address(str(ip_obj))
        ptr_answers = resolver.resolve(rev_name, "PTR")
    except Exception:
        return False

    hostnames = [str(rdata.target).rstrip(".").lower() for rdata in ptr_answers]
    matched_host = next(
        (host for host in hostnames if any(host.endswith(suffix) for suffix in suffixes)),
        None,
    )
    if not matched_host:
        return False

    record_type = "AAAA" if ip_obj.version == 6 else "A"
    try:
        fwd_answers = resolver.resolve(matched_host, record_type)
    except Exception:
        return False

    for rdata in fwd_answers:
        try:
            if ipaddress.ip_address(str(rdata)) == ip_obj:
                return True
        except ValueError:
            continue
    return False


def is_verified_search_bot(ip: str, user_agent: str) -> tuple[bool, str]:
    claimed = _detect_claimed_bot(user_agent)
    if claimed is None or not ip:
        return False, ""
    bot_name, suffixes = claimed

    now = time.monotonic()
    l1_key = f"{ip}:{bot_name}"
    cached_l1 = _l1_bot_cache.get(l1_key)
    if cached_l1 is not None and cached_l1[0] > now:
        return cached_l1[1], cached_l1[2]

    redis_key = f"sg:vbot:{ip}:{bot_name}"
    try:
        cached_val = cache.get(redis_key)
    except Exception:
        cached_val = None

    if cached_val is not None:
        verified = cached_val == "1"
        label = bot_name if verified else ""
        if len(_l1_bot_cache) >= _L1_MAX_SIZE:
            _l1_bot_cache.clear()
        _l1_bot_cache[l1_key] = (now + _L1_TTL_SECONDS, verified, label)
        return verified, label

    verified = _verify_rdns_fdns(ip, suffixes)
    label = bot_name if verified else ""
    try:
        cache.set(redis_key, "1" if verified else "0", timeout=86400 if verified else 3600)
    except Exception:
        pass

    if len(_l1_bot_cache) >= _L1_MAX_SIZE:
        _l1_bot_cache.clear()
    _l1_bot_cache[l1_key] = (now + _L1_TTL_SECONDS, verified, label)
    return verified, label
