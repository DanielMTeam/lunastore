from __future__ import annotations

import logging
from datetime import datetime, timezone

import requests
from constance import config
from django.conf import settings
from django.core.cache import cache

logger = logging.getLogger("user")

ABUSEIPDB_CHECK_URL = "https://api.abuseipdb.com/api/v2/check"
ABUSEIPDB_BLACKLIST_URL = "https://api.abuseipdb.com/api/v2/blacklist"
ABUSEIPDB_BLACKLIST_KEY = "sg:abuse:blacklist"


def get_abuseipdb_api_key() -> str:
    val = str(getattr(config, "ABUSEIPDB_API_KEY", "") or "").strip()
    if val:
        return val
    return str(getattr(settings, "ABUSEIPDB_API_KEY", "") or "").strip()


def _quota_key() -> str:
    day_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"sg:abuse:quota:{day_str}"


def get_daily_quota_usage() -> int:
    try:
        return int(cache.get(_quota_key()) or 0)
    except Exception:
        return 0


def _increment_daily_quota() -> int:
    key = _quota_key()
    try:
        if cache.add(key, 1, timeout=172800):
            return 1
        return int(cache.incr(key))
    except Exception:
        return 0


def score_for_abuse_confidence(confidence: int | None, in_blacklist: bool = False) -> tuple[int, str]:
    if in_blacklist:
        return 45, "abuseipdb_blacklist"
    if confidence is None:
        return 0, ""
    if confidence >= 85:
        return 45, f"abuseipdb:{confidence}"
    if confidence >= 60:
        return 30, f"abuseipdb:{confidence}"
    if confidence >= 25:
        return 20, f"abuseipdb:{confidence}"
    return 0, ""


def maybe_enqueue_abuseipdb_check(ip: str, daily_limit: int) -> bool:
    if not ip or daily_limit <= 0:
        return False
    if not get_abuseipdb_api_key():
        return False
    if get_daily_quota_usage() >= daily_limit:
        return False
    try:
        if not cache.add(f"sg:abuse:pending:{ip}", 1, timeout=300):
            return False
    except Exception:
        return False

    try:
        from apps.user.tasks import check_abuseipdb_ip_task

        check_abuseipdb_ip_task.enqueue(ip=ip)
        return True
    except Exception as exc:
        logger.debug("Failed to enqueue AbuseIPDB check for %s: %s", ip, exc)
        return False


def fetch_abuseipdb_confidence(ip: str) -> int | None:
    api_key = get_abuseipdb_api_key()
    if not api_key or not ip:
        return None
    _increment_daily_quota()
    try:
        resp = requests.get(
            ABUSEIPDB_CHECK_URL,
            headers={"Key": api_key, "Accept": "application/json"},
            params={"ipAddress": ip, "maxAgeInDays": "90"},
            timeout=3.0,
        )
        if resp.status_code != 200:
            logger.warning("AbuseIPDB check returned HTTP %s for %s", resp.status_code, ip)
            return None
        payload = resp.json()
        score = int((payload.get("data") or {}).get("abuseConfidenceScore", 0))
        ttl = 172800 if score >= 25 else 86400
        cache.set(f"sg:abuse:{ip}", score, timeout=ttl)
        return score
    except Exception as exc:
        logger.warning("AbuseIPDB check failed for %s: %s", ip, exc)
        return None


def sync_abuseipdb_blacklist(*, confidence_min: int = 90, limit: int = 10000) -> int:
    api_key = get_abuseipdb_api_key()
    if not api_key:
        raise ValueError("ABUSEIPDB_API_KEY is not configured.")

    resp = requests.get(
        ABUSEIPDB_BLACKLIST_URL,
        headers={"Key": api_key, "Accept": "application/json"},
        params={"confidenceMinimum": str(confidence_min), "limit": str(limit)},
        timeout=15.0,
    )
    resp.raise_for_status()
    rows = resp.json().get("data") or []
    ips = [str(row.get("ipAddress")).strip() for row in rows if row.get("ipAddress")]
    if not ips:
        return 0

    try:
        from django_redis import get_redis_connection

        conn = get_redis_connection("default")
        tmp_key = f"{ABUSEIPDB_BLACKLIST_KEY}:tmp"
        pipe = conn.pipeline(transaction=False)
        pipe.delete(tmp_key)
        for idx in range(0, len(ips), 1000):
            pipe.sadd(tmp_key, *ips[idx:idx + 1000])
        pipe.rename(tmp_key, ABUSEIPDB_BLACKLIST_KEY)
        pipe.expire(ABUSEIPDB_BLACKLIST_KEY, 172800)
        pipe.execute()
    except Exception:
        cache.set(ABUSEIPDB_BLACKLIST_KEY, frozenset(ips), timeout=172800)

    return len(ips)
