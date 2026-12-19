from django.tasks import task
from django.core.cache import cache
from .models import UserBan, User
import logging
from apps.core.utils import get_client_ip, get_location_geoip
from user_agents import parse
from django.contrib.gis.geoip2 import GeoIP2
from django.utils.translation import gettext_lazy as _
from apps.core.notifications.services import NotificationService

logger = logging.getLogger('user')


CACHE_KEY = 'banned_ips_list'
CACHE_TIMEOUT = 60 * 1  # 5 minutes


@task
def refresh_banned_ips_cache():
    from .services.bans import active_bans

    banned_ips = set(active_bans().filter(ban_by_ip=True, ip__isnull=False).values_list('ip', flat=True))
    cache.set(CACHE_KEY, banned_ips, timeout=CACHE_TIMEOUT)
    logging.info(
        f"[User APP; Tasks] Refreshed banned IPs cache with {
            len(banned_ips)} entries.")


@task()
def process_login_notification(user_id, ip, user_agent):
    try:
        user = User.objects.get(id=user_id)
    except User.DoesNotExist:
        return

    # parse user agent
    ua = parse(user_agent)
    browser = ua.browser.family if ua.browser.family != "Other" else "Unknown"
    os_name = ua.os.family if ua.os.family != "Other" else "Unknown OS"

    # find location by IP
    try:
        city_data = GeoIP2().city(ip)
        location = f"{city_data['city']}, {city_data['country_name']}"
    except Exception:
        location = "Неизвестная локация"

    # form context
    context = {
        'browser': browser,
        'os': os_name,
        'ip': ip,
        'location': location,
    }

    # send notification
    NotificationService.send_notification(
        user_id=user.id,
        title=str(_("NOTIF_LOGIN_TITLE")),
        content=str(_("NOTIF_LOGIN_DESCRIPTION")) % context,
        meta={
            "type": "warning",
            "device_info": context
        }
    )


@task()
def check_abuseipdb_ip_task(ip: str):
    from .services.abuseipdb import fetch_abuseipdb_confidence

    fetch_abuseipdb_confidence(ip)


@task()
def record_scraper_gate_auto_entry_task(
    target_type: str,
    target_value: str,
    action: str,
    source: str,
    ttl_minutes: int,
    reason: str,
    meta: dict,
):
    from datetime import timedelta
    from django.utils import timezone
    from .models import NetworkGateEntry
    from .services.scraper_gate import ScraperGateService

    now = timezone.now()
    norm_val = NetworkGateEntry.normalize_target(target_type, target_value)
    existing = NetworkGateEntry.objects.filter(
        target_type=target_type,
        target_value=norm_val,
        action=action,
    ).first()

    if existing is None:
        expires_at = now + timedelta(minutes=max(1, int(ttl_minutes))) if ttl_minutes > 0 else None
        NetworkGateEntry.objects.create(
            target_type=target_type,
            target_value=norm_val,
            action=action,
            source=source,
            is_active=True,
            expires_at=expires_at,
            hit_count=1,
            escalation_level=1,
            reason=reason[:255],
            meta=meta or {},
        )
        escalation = 1
        effective_ttl = ttl_minutes
    else:
        was_expired = existing.expires_at is not None and existing.expires_at <= now
        escalation = existing.escalation_level + 1 if was_expired else existing.escalation_level
        effective_ttl = max(1, int(ttl_minutes)) * min(escalation, 4) if ttl_minutes > 0 else 0
        existing.is_active = True
        existing.source = source
        existing.escalation_level = escalation
        existing.hit_count = existing.hit_count + 1
        existing.reason = reason[:255]
        existing.meta = meta or existing.meta
        if effective_ttl > 0:
            existing.expires_at = now + timedelta(minutes=effective_ttl)
        existing.save(update_fields=[
            "is_active",
            "source",
            "escalation_level",
            "hit_count",
            "reason",
            "meta",
            "expires_at",
            "updated_at",
        ])

    ScraperGateService.invalidate_rules_cache()

    try:
        from apps.core.logger import TelegramLogger

        TelegramLogger.scraper_gate_triggered(
            target_type=target_type,
            target_value=norm_val,
            source=source,
            score=int((meta or {}).get("score", 0)),
            reason=reason,
            ttl_minutes=effective_ttl,
        )
    except Exception as exc:
        logger.warning("Failed to send Telegram scraper gate alert: %s", exc)


@task()
def record_scraper_gate_event_task(payload: dict):
    from .models import ScraperGateEvent

    try:
        ScraperGateEvent.objects.create(
            ip=payload.get("ip", ""),
            subnet=payload.get("subnet", "")[:64],
            asn=payload.get("asn"),
            asn_org=str(payload.get("asn_org", ""))[:255],
            country_code=str(payload.get("country_code", ""))[:8],
            score=int(payload.get("score", 0)),
            decision=payload.get("decision", ScraperGateEvent.Decision.ALLOW),
            trigger_type=str(payload.get("trigger_type", ""))[:64],
            mode=str(payload.get("mode", "shadow"))[:16],
            path=str(payload.get("path", ""))[:255],
            user_agent=str(payload.get("user_agent", ""))[:255],
            entry_id=payload.get("entry_id"),
            details=payload.get("details") or {},
        )
    except Exception as exc:
        logger.warning("Failed to persist ScraperGateEvent: %s", exc)
