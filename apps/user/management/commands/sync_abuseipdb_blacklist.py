from django.core.management.base import BaseCommand, CommandError

from apps.user.services.abuseipdb import sync_abuseipdb_blacklist


class Command(BaseCommand):
    help = "Downloads AbuseIPDB blacklist into Redis cache for zero-latency scraper scoring"

    def add_arguments(self, parser):
        parser.add_argument(
            "--confidence-min",
            type=int,
            default=90,
            help="Minimum AbuseIPDB confidence score (25-100, default: 90)",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=10000,
            help="Maximum IPs to pull from AbuseIPDB blacklist (default: 10000)",
        )

    def handle(self, *args, **options):
        try:
            count = sync_abuseipdb_blacklist(
                confidence_min=options["confidence_min"],
                limit=options["limit"],
            )
        except Exception as exc:
            raise CommandError(f"Failed to sync AbuseIPDB blacklist: {exc}") from exc

        self.stdout.write(self.style.SUCCESS(f"Synced {count} IPs from AbuseIPDB blacklist."))
