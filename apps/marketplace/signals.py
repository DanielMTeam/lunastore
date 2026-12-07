from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.core.logger import TelegramLogger
from apps.marketplace.models import (
    AppCreateRequests,
    AppEditRequests,
    AppReportRequests,
    DistributionCreateRequests,
    DistributionEditRequests,
    ProblemReportRequests,
)
from apps.marketplace.services.moderation import is_eligible_for_auto_approval


@receiver(post_save, sender=AppReportRequests)
def notify_app_report_request(sender, instance, created, **kwargs):
    if created:
        TelegramLogger.app_report_created(instance)


@receiver(post_save, sender=ProblemReportRequests)
def notify_about_user_problem_report_in_tg(sender, instance, created, **kwargs):
    if created:
        TelegramLogger.problem_report_created(instance)


@receiver(post_save, sender=AppCreateRequests)
def notify_app_create_request(sender, instance, created, **kwargs):
    if created and not is_eligible_for_auto_approval(instance):
        TelegramLogger.app_create_request(instance)


@receiver(post_save, sender=AppEditRequests)
def notify_app_edit_request(sender, instance, created, **kwargs):
    if created and not is_eligible_for_auto_approval(instance):
        TelegramLogger.app_edit_request(instance)


@receiver(post_save, sender=DistributionCreateRequests)
def notify_dist_create_request(sender, instance, created, **kwargs):
    if created and not is_eligible_for_auto_approval(instance):
        TelegramLogger.dist_create_request(instance)


@receiver(post_save, sender=DistributionEditRequests)
def notify_dist_edit_request(sender, instance, created, **kwargs):
    if created and not is_eligible_for_auto_approval(instance):
        TelegramLogger.dist_edit_request(instance)
