from django.db.models import Q


def parent_app_visible_filter(user=None, *, include_private=False, prefix=""):
    parent_prefix = f"{prefix}parent_app__"
    visible_parent = Q(**{
        f"{parent_prefix}deleted__isnull": True,
        f"{parent_prefix}is_under_dmca": False,
    })
    if include_private:
        from .access import accessible_app_ids, is_staff_or_moderator

        if not is_staff_or_moderator(user):
            if user is not None and user.is_authenticated:
                visible_parent &= (
                    Q(**{f"{parent_prefix}is_private": False})
                    | Q(**{f"{prefix}parent_app_id__in": accessible_app_ids(user)})
                )
            else:
                visible_parent &= Q(**{f"{parent_prefix}is_private": False})
    else:
        visible_parent &= Q(**{f"{parent_prefix}is_private": False})
    return Q(**{f"{prefix}parent_app__isnull": True}) | visible_parent


def public_app_filter(prefix="", *, check_parent=True):
    base = Q(**{
        f"{prefix}deleted__isnull": True,
        f"{prefix}is_private": False,
        f"{prefix}is_under_dmca": False,
    })
    if check_parent:
        return base & parent_app_visible_filter(include_private=False, prefix=prefix)
    return base


def can_access_private_app(app, user):
    from .access import can_manage_app, is_staff_or_moderator

    return not app.deleted and (
        can_manage_app(app, user, "view") or is_staff_or_moderator(user)
    )


def ensure_app_view_access(app, user, *, allow_self_dmca=False):
    from django.core.exceptions import PermissionDenied
    from django.http import Http404
    from django.utils.translation import gettext_lazy as _

    if app.deleted or (not allow_self_dmca and app.is_under_dmca):
        raise Http404
    if app.parent_app_id:
        from apps.marketplace.models import Application

        parent = Application.objects.all_with_deleted().filter(pk=app.parent_app_id).first()
        if parent is None or parent.deleted or parent.is_under_dmca:
            raise Http404
        if parent.is_private and not can_access_private_app(parent, user):
            raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))
    if app.is_private and not can_access_private_app(app, user):
        raise PermissionDenied(_("ERROR_YOURE_NOT_OWNER_OF_APP"))


def can_view_app(app, user):
    if app.deleted or app.is_under_dmca:
        return False
    if app.is_private and not can_access_private_app(app, user):
        return False
    if app.parent_app_id:
        from apps.marketplace.models import Application

        parent = Application.objects.all_with_deleted().filter(pk=app.parent_app_id).first()
        if parent is None or not can_view_app(parent, user):
            return False
    return True
