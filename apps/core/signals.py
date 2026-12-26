import logging

from constance.signals import config_updated
from django.conf import settings
from django.contrib.admin.models import ADDITION, LogEntry
from django.core.cache import cache
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from apps.core.context_processors import ACTIVE_BANNERS_CACHE_KEY
from apps.core.models import Banner

from apps.core.logger.config import (
    is_category_enabled,
    is_logger_enabled,
    skip_constance_reads,
)
from apps.core.logger.events import TelegramLogger, is_log_entry_telegram_suppressed
from apps.core.logger.services import (
    IMPERSONATION_MESSAGES,
    LoggerService,
    is_login_log_entry,
)
from .tasks import send_telegram_notification

logger = logging.getLogger(__name__)


def _category_for_log_entry(instance: LogEntry) -> str:
    if is_login_log_entry(instance):
        return "moderator_logins"

    msg = str(instance.change_message or "").strip()
    if msg in IMPERSONATION_MESSAGES or msg.startswith("Application access:"):
        return "security"

    if (
        instance.content_type
        and instance.content_type.model.lower() == "userban"
        and instance.action_flag == ADDITION
    ):
        return "security"

    if "status" in msg.lower() and "approved" in msg.lower():
        return "moderation"

    return "admin_actions"


@receiver(post_save, sender=LogEntry)
def notify_on_admin_action(sender, instance, created, **kwargs):
    if not created or is_log_entry_telegram_suppressed():
        return

    if not is_logger_enabled():
        return

    category = _category_for_log_entry(instance)
    if not is_category_enabled(category):
        return

    try:
        message = LoggerService.format_log_message(instance)

        # send_telegram_notification enqueues the task after the DB transaction commits
        send_telegram_notification(message)
    except Exception:
        logger.exception("Failed to send admin action Telegram notification")


@receiver(config_updated)
def notify_on_constance_update(sender, key, old_value, new_value, **kwargs):
    # skip cold-start lazy default init (old_value is None)
    if old_value is None or old_value == new_value:
        return
    # MemoryBackend holds a non-reentrant lock during config_updated
    if str(getattr(settings, "CONSTANCE_BACKEND", "")).endswith(".MemoryBackend"):
        with skip_constance_reads():
            TelegramLogger.setting_changed(
                key=key,
                old_value=old_value,
                new_value=new_value,
            )
        return

    TelegramLogger.setting_changed(
        key=key,
        old_value=old_value,
        new_value=new_value,
    )


@receiver([post_save, post_delete], sender=Banner)
def invalidate_active_banners_cache(sender, **kwargs):
    cache.delete(ACTIVE_BANNERS_CACHE_KEY)
