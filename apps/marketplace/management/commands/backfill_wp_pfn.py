import requests
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q

from apps.marketplace.models import Distribution
from apps.marketplace.services.distribution_metadata import WINDOWS_PHONE_PLATFORM_CODES
from apps.marketplace.services.wp_manifest import (
    ManifestParseError,
    extract_manifest_from_cdn,
)


def _format_platforms(dist: Distribution) -> str:
    codes = list(dist.platforms.values_list("code", flat=True))
    if not codes and dist.platform_id:
        codes = [dist.platform.code]
    return ", ".join(codes) if codes else "-"


class Command(BaseCommand):
    help = "Backfill PackageFamilyName for existing Windows Phone CDN distributions from package manifests"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview target distributions and parsed PackageFamilyName without writing to DB",
        )
        parser.add_argument(
            "-y",
            "--yes",
            action="store_true",
            help="Apply updates without interactive confirmation prompt",
        )
        parser.add_argument(
            "--id",
            nargs="+",
            type=int,
            help="Only inspect specific distribution IDs",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Maximum number of missing-PFN distributions to inspect",
        )
        parser.add_argument(
            "--timeout",
            type=int,
            default=15,
            help="HTTP timeout in seconds per CDN request (default: 15)",
        )
        parser.add_argument(
            "--max-download-mb",
            type=int,
            default=100,
            help="Max fallback full package download in MiB when Range 206 is unavailable (default: 100)",
        )
        parser.add_argument(
            "--spire-url",
            type=str,
            default=None,
            help="Override LUNASPIRE_URL for direct CDN requests",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        auto_yes = options["yes"]
        ids = options["id"]
        limit = options["limit"]
        timeout = options["timeout"]
        max_download_mb = options["max_download_mb"]
        spire_url = options["spire_url"]

        if limit is not None and limit < 1:
            raise CommandError("--limit must be a positive integer")
        if timeout < 1:
            raise CommandError("--timeout must be a positive integer")
        if max_download_mb < 1:
            raise CommandError("--max-download-mb must be a positive integer")

        max_download_bytes = max_download_mb * 1024 * 1024

        base_qs = (
            Distribution.objects.filter(
                Q(platform__code__in=WINDOWS_PHONE_PLATFORM_CODES)
                | Q(platforms__code__in=WINDOWS_PHONE_PLATFORM_CODES),
                app__deleted__isnull=True,
            )
            .distinct()
        )
        if ids:
            base_qs = base_qs.filter(pk__in=ids)

        already_filled_count = base_qs.exclude(package_family_name="").count()

        candidates_qs = (
            base_qs.filter(package_family_name="")
            .select_related("app", "platform")
            .prefetch_related("platforms")
            .order_by("id")
        )
        if limit is not None:
            candidates_qs = candidates_qs[:limit]

        candidates = list(candidates_qs)

        self.stdout.write(
            f"Windows Phone distributions missing PackageFamilyName: {len(candidates)} "
            f"(skipped {already_filled_count} already filled)"
        )
        if not candidates:
            self.stdout.write(self.style.SUCCESS("Nothing to backfill."))
            return

        cdn_count = 0
        external_count = 0
        self.stdout.write("Target distributions:")
        for dist in candidates:
            app_title = dist.app.title if dist.app_id else "-"
            platforms_label = _format_platforms(dist)
            if dist.cdn_file_id:
                cdn_count += 1
                source_label = f"CDN #{dist.cdn_file_id}"
            else:
                external_count += 1
                source_label = "external URL (will skip)"
            self.stdout.write(
                f"  - #{dist.pk} | {app_title} v{dist.version} [{platforms_label}] | {source_label}"
            )

        if cdn_count == 0:
            self.stdout.write(
                f"Done: updated=0, skipped_already_filled={already_filled_count}, "
                f"skipped_xap=0, skipped_external={external_count}, failed=0"
            )
            return

        if not dry_run and not auto_yes:
            try:
                answer = input(f"Proceed with scanning {cdn_count} CDN distribution(s)? [y/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                answer = ""
            if answer not in ("y", "yes"):
                self.stdout.write("Aborted without changes.")
                return

        updated = 0
        skipped_filled = already_filled_count
        skipped_xap = 0
        skipped_external = 0
        failed = 0

        with requests.Session() as session:
            for dist in candidates:
                if not dist.cdn_file_id:
                    skipped_external += 1
                    continue

                try:
                    pfn, deps = extract_manifest_from_cdn(
                        dist,
                        session=session,
                        spire_url=spire_url,
                        timeout=timeout,
                        max_full_download_bytes=max_download_bytes,
                    )
                except ManifestParseError as exc:
                    if exc.code == "xap_no_pfn":
                        skipped_xap += 1
                        self.stdout.write(f"[SKIP XAP] #{dist.pk}: {exc}")
                    else:
                        failed += 1
                        self.stderr.write(f"[FAIL] #{dist.pk} ({exc.code}): {exc}")
                    continue

                if dry_run:
                    updated += 1
                    self.stdout.write(f"[DRY-RUN] #{dist.pk} -> {pfn}")
                else:
                    # update directly without Model.save() so Distribution.published (auto_now=True) stays untouched
                    rows = Distribution.objects.filter(pk=dist.pk, package_family_name="").update(
                        package_family_name=pfn
                    )
                    if rows:
                        updated += 1
                        self.stdout.write(self.style.SUCCESS(f"[UPDATED] #{dist.pk} -> {pfn}"))
                    else:
                        skipped_filled += 1
                        self.stdout.write(f"[SKIP] #{dist.pk} already filled")

                if deps:
                    self.stdout.write(f"  dependencies in manifest: {', '.join(deps)}")

        prefix = "Done (dry-run)" if dry_run else "Done"
        label = "would_update" if dry_run else "updated"
        self.stdout.write(
            f"{prefix}: {label}={updated}, skipped_already_filled={skipped_filled}, "
            f"skipped_xap={skipped_xap}, skipped_external={skipped_external}, failed={failed}"
        )
