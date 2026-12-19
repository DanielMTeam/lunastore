from django.core.management.base import BaseCommand
from django.apps import apps
from django.utils import timezone
from datetime import timedelta
from safedelete.models import SafeDeleteModel, HARD_DELETE


class Command(BaseCommand):
    help = 'Finds all deleted objects across the entire project and removes them permanently'

    def add_arguments(self, parser):
        parser.add_argument(
            '--days',
            type=int,
            default=30,
            help='Delete objects that have been in the trash longer than X days (default: 30)'
        )
        parser.add_argument(
            '--all',
            action='store_true',
            help='Delete ABSOLUTELY EVERYTHING from the trash right now (ignoring time)'
        )

    def handle(self, *args, **options):
        days = options['days']
        delete_all = options['all']
        threshold_date = timezone.now() - timedelta(days=days)

        total_deleted = 0
        total_errors = 0

        self.stdout.write("Starting database scan for trashed objects...\n")

        for model in apps.get_models():
            if issubclass(model, SafeDeleteModel) and not model._meta.proxy:
                if delete_all:
                    trash_qs = model.objects.deleted_only()
                else:
                    trash_qs = model.objects.deleted_only().filter(deleted__lt=threshold_date)

                count = trash_qs.count()
                if count > 0:
                    self.stdout.write(f"Cleaning table {model.__name__}... Found objects: {count}")
                    for obj in trash_qs.iterator(chunk_size=1000):
                        try:
                            obj.delete(force_policy=HARD_DELETE)
                            total_deleted += 1
                        except Exception as e:
                            total_errors += 1
                            self.stdout.write(
                                self.style.ERROR(f"Failed to delete {model.__name__} (id={getattr(obj, 'pk', None)}): {e}")
                            )

        from apps.user.models import NetworkGateEntry, ScraperGateEvent

        if delete_all:
            gate_deleted, _ = NetworkGateEntry.objects.exclude(
                source=NetworkGateEntry.Source.MANUAL,
            ).filter(expires_at__isnull=False, expires_at__lt=timezone.now()).delete()
            events_deleted, _ = ScraperGateEvent.objects.all().delete()
        else:
            gate_cutoff = timezone.now() - timedelta(days=7)
            gate_deleted, _ = NetworkGateEntry.objects.exclude(
                source=NetworkGateEntry.Source.MANUAL,
            ).filter(expires_at__isnull=False, expires_at__lt=gate_cutoff).delete()
            events_deleted, _ = ScraperGateEvent.objects.filter(
                created_at__lt=threshold_date,
            ).delete()
        total_deleted += gate_deleted + events_deleted

        if total_deleted > 0:
            self.stdout.write(
                self.style.SUCCESS(
                    f"\nSuccess! Permanently deleted objects: {total_deleted}"
                    + (f" (Errors: {total_errors})" if total_errors else "")
                )
            )
        else:
            self.stdout.write(self.style.WARNING("\nTrash is empty, no objects to permanently delete."))
