# cli command to test telegram logger config and output

from django.core.management.base import BaseCommand, CommandError

from apps.core.logger import TelegramLogger
from apps.core.logger.config import (
    get_admin_base_url,
    get_chat_id,
    get_logger_language,
    get_topic_id,
    is_logger_enabled,
)
from apps.core.tasks import send_telegram_notification_task


class Command(BaseCommand):
    help = "Send a test message to verify Telegram logger configuration, language, and admin link."

    def add_arguments(self, parser):
        parser.add_argument(
            "--lang",
            choices=["ru", "en"],
            default=None,
            help="Override message language (ru or en). Defaults to TELEGRAM_LOG_LANGUAGE.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the formatted Telegram message without sending it.",
        )

    def handle(self, *args, **options):
        lang = options["lang"] or get_logger_language()
        message = TelegramLogger.build_test_message(lang=lang)

        self.stdout.write(
            f"Telegram logger enabled: {is_logger_enabled()} | "
            f"lang={lang} | chat_id={get_chat_id() or '(empty)'} | "
            f"topic_id={get_topic_id() or '(none)'} | admin_base={get_admin_base_url()}"
        )

        if options["dry_run"]:
            self.stdout.write("\n" + message)
            return

        ok = send_telegram_notification_task.call(message)
        if not ok:
            raise CommandError(
                "Failed to send test Telegram message. Check TELEGRAM_BOT_TOKEN, "
                "TELEGRAM_LOG_CHAT_ID, and logs for details."
            )

        self.stdout.write(self.style.SUCCESS("Test Telegram message sent successfully."))
