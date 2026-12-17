from django.contrib import admin, messages
from django.contrib.admin.models import CHANGE, DELETION
from django.core.exceptions import PermissionDenied
from django.db.models import ProtectedError
from safedelete.models import HARD_DELETE

from apps.core.logger import TelegramLogger, record_admin_logs
from lunastore.admin_site import LunaModelAdmin, action


class TrashFilter(admin.SimpleListFilter):
    title = 'Состояние'
    parameter_name = 'trash'

    def lookups(self, request, model_admin):
        return (
            ('active', 'Активные'),
            ('deleted', 'В корзине'),
            ('all', 'Все (включая корзину)'),
        )

    def queryset(self, request, queryset):
        if not hasattr(queryset.model, 'deleted'):
            return queryset
        if self.value() == 'deleted':
            return queryset.filter(deleted__isnull=False)
        elif self.value() == 'all':
            return queryset
        return queryset.filter(deleted__isnull=True)


class SafeDeleteAdmin(LunaModelAdmin):
    list_filter = [TrashFilter]
    actions = ['restore_objects', 'hard_delete_objects']

    def get_queryset(self, request):
        if hasattr(self.model, 'all_objects'):
            return self.model.all_objects.all()
        elif hasattr(self.model.objects, 'all_with_deleted'):
            return self.model.objects.all_with_deleted()
        return super().get_queryset(request)

    @admin.display(description="В корзине", boolean=True)
    def is_in_trash(self, obj):
        return hasattr(obj, 'deleted') and bool(obj.deleted)

    def delete_model(self, request, obj):
        # Если объект уже помечен удаленным (в корзине) — удаляем окончательно
        if getattr(obj, 'deleted', None) is not None:
            obj.delete(force_policy=HARD_DELETE)
        else:
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        # Если массовое удаление выполняется в корзине, очищаем навсегда
        try:
            if request.GET.get('trash') == 'deleted':
                if not self.has_delete_permission(request):
                    raise PermissionDenied
                for obj in queryset:
                    if self.has_delete_permission(request, obj):
                        obj.delete(force_policy=HARD_DELETE)
            else:
                super().delete_queryset(request, queryset)
        except ProtectedError as exc:
            self.message_user(
                request,
                f"Не удалось удалить защищённые объекты: {exc}",
                messages.ERROR,
            )

    @action(description="Восстановить выбранные из корзины", permissions=["change"])
    def restore_objects(self, request, queryset):
        if not self.has_change_permission(request):
            raise PermissionDenied
        restored = []
        for obj in queryset:
            if hasattr(obj, "undelete") and self.has_change_permission(request, obj):
                obj.undelete()
                restored.append(obj)
        if restored:
            record_admin_logs(request.user, restored, "restored from trash", action_flag=CHANGE)
            TelegramLogger.trash_action(
                restored=True,
                actor=request.user,
                model=self.model,
                items=[str(o) for o in restored],
            )
        self.message_user(request, f"Восстановлено объектов: {len(restored)}.")

    @action(description="Удалить навсегда (Очистить из БД)", permissions=["delete"])
    def hard_delete_objects(self, request, queryset):
        if not self.has_delete_permission(request):
            raise PermissionDenied
        to_delete = [obj for obj in queryset if self.has_delete_permission(request, obj)]
        deleted_objs = []
        deleted_labels = []
        protected_labels = []
        for obj in to_delete:
            label = str(obj)
            try:
                obj.delete(force_policy=HARD_DELETE)
                deleted_objs.append(obj)
                deleted_labels.append(label)
            except ProtectedError:
                protected_labels.append(label)
        if deleted_objs:
            record_admin_logs(request.user, deleted_objs, "permanently deleted", action_flag=DELETION)
            TelegramLogger.trash_action(
                restored=False,
                actor=request.user,
                model=self.model,
                items=deleted_labels,
            )
        if deleted_objs:
            self.message_user(
                request,
                f"Окончательно удалено из БД объектов: {len(deleted_objs)}.",
                messages.SUCCESS,
            )
        if protected_labels:
            self.message_user(
                request,
                "Защищённые объекты нельзя удалить: " + ", ".join(protected_labels),
                messages.ERROR,
            )
