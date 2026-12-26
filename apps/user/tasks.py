from django.tasks import task
from django.core.cache import cache
from .models import UserBan, User
import logging
from apps.core.utils import get_location_geoip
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

    from user_agents import parse

    # parse user agent
    ua = parse(user_agent)
    browser = ua.browser.family if ua.browser.family != "Other" else "Unknown"
    os_name = ua.os.family if ua.os.family != "Other" else "Unknown OS"

    # find location by IP using the shared cached GeoIP2 reader
    location = get_location_geoip(ip)
    if not location or location == "Unknown":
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
