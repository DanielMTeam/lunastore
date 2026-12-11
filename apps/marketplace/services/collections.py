"""Shared collection membership operations for web and API views."""

from django.db import IntegrityError, transaction

from apps.analytics.services import (
    track_app_collection_add,
    track_app_collection_remove,
    track_collection_item_change,
)
from apps.marketplace.models import (
    Application,
    Collection,
    CollectionItem,
    get_or_create_likes_collection,
)


def add_app_to_collection(
    collection: Collection,
    application: Application,
    *,
    request=None,
) -> tuple[CollectionItem, bool]:
    try:
        with transaction.atomic():
            item, created = CollectionItem.objects.get_or_create(
                collection=collection,
                application=application,
            )
            if created:
                collection.save(update_fields=["updated_at"])
    except IntegrityError:
        item = CollectionItem.objects.get(collection=collection, application=application)
        created = False

    if created and request is not None:
        track_collection_item_change(
            request,
            collection_id=collection.pk,
            app_id=application.pk,
            is_added=True,
            owner_id=collection.owner_id,
        )
        track_app_collection_add(
            request,
            app_id=application.pk,
            collection_id=collection.pk,
        )
    return item, created


def remove_app_from_collection(
    collection: Collection,
    application_id: int,
    *,
    request=None,
) -> bool:
    with transaction.atomic():
        deleted_count, _deleted_by_model = CollectionItem.objects.filter(
            collection=collection,
            application_id=application_id,
        ).delete()
        if deleted_count:
            collection.save(update_fields=["updated_at"])

    if deleted_count and request is not None:
        track_collection_item_change(
            request,
            collection_id=collection.pk,
            app_id=application_id,
            is_added=False,
            owner_id=collection.owner_id,
        )
        track_app_collection_remove(
            request,
            app_id=application_id,
            collection_id=collection.pk,
        )
    return bool(deleted_count)


def like_app(user, application: Application, *, request=None) -> tuple[Collection, bool]:
    likes = get_or_create_likes_collection(user)
    _item, created = add_app_to_collection(likes, application, request=request)
    return likes, created


def unlike_app(user, application_id: int, *, request=None) -> tuple[Collection | None, bool]:
    likes = Collection.objects.filter(owner=user, is_system=True).first()
    if likes is None:
        return None, False
    removed = remove_app_from_collection(likes, application_id, request=request)
    return likes, removed


def user_app_collection_membership(user, app_id: int) -> dict:
    if user is None or not user.is_authenticated:
        return {"in_collection": False, "is_liked": False, "collection_ids": []}
    rows = list(
        CollectionItem.objects.filter(
            application_id=app_id,
            collection__owner=user,
            collection__deleted__isnull=True,
        )
        .values_list("collection_id", "collection__is_system")
        .order_by("collection_id")
    )
    collection_ids = [collection_id for collection_id, _is_system in rows]
    is_liked = any(is_system for _collection_id, is_system in rows)
    return {
        "in_collection": bool(collection_ids),
        "is_liked": is_liked,
        "collection_ids": collection_ids,
    }
