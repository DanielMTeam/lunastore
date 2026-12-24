from django.db.models import Prefetch, Q
from rest_framework.pagination import LimitOffsetPagination

from apps.api.media import public_api_url

from apps.core.search import SearchService
from apps.marketplace.models import Application, CollectionItem, Distribution
from apps.marketplace.serializers import annotate_app_last_version
from apps.marketplace.services.access import accessible_app_ids, is_staff_or_moderator
from apps.marketplace.services.distribution_metadata import eligible_dependency_distributions_qs
from apps.marketplace.services.visibility import parent_app_visible_filter


class APILimitOffsetPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 100

    def get_next_link(self):
        return public_api_url(super().get_next_link())

    def get_previous_link(self):
        return public_api_url(super().get_previous_link())


def application_queryset(user, *, include_private=False, include_addons=False):
    queryset = Application.objects.filter(is_under_dmca=False)
    if include_addons:
        queryset = queryset.filter(parent_app_visible_filter(user, include_private=include_private))
    else:
        queryset = queryset.filter(parent_app__isnull=True)
    if include_private:
        if is_staff_or_moderator(user):
            return queryset
        return queryset.filter(Q(is_private=False) | Q(pk__in=accessible_app_ids(user)))
    return queryset.filter(is_private=False)


def distribution_queryset(user, *, include_private=True):
    queryset = Distribution.objects.select_related("app", "platform").prefetch_related(
        "platforms",
        Prefetch(
            "dependencies",
            queryset=eligible_dependency_distributions_qs().order_by("id"),
            to_attr="visible_dependencies",
        ),
    ).filter(
        parent_app_visible_filter(user, include_private=include_private, prefix="app__"),
        app__deleted__isnull=True,
        app__is_under_dmca=False,
    )
    if include_private:
        if is_staff_or_moderator(user):
            return queryset
        if user.is_authenticated:
            return queryset.filter(Q(app__is_private=False) | Q(app_id__in=accessible_app_ids(user)))
    return queryset.filter(app__is_private=False)


def paginated_search(view, request, queryset, search):
    paginator = view.paginator
    paginator.limit = paginator.get_limit(request)
    paginator.offset = paginator.get_offset(request)
    ids, paginator.count = search(limit=paginator.limit, offset=paginator.offset)
    results = SearchService.order_queryset_by_ids(queryset, ids)
    paginator.request = request
    return paginator.get_paginated_response(view.get_serializer(results, many=True).data)


def with_application_cards(queryset, user=None):
    qs = annotate_app_last_version(
        queryset.select_related("user").prefetch_related("platforms", "categories", "badges")
    )
    if user is not None and user.is_authenticated:
        user_items = (
            CollectionItem.objects.filter(
                collection__owner=user,
                collection__deleted__isnull=True,
            )
            .select_related("collection")
            .only("id", "application_id", "collection_id", "collection__is_system")
            .order_by("collection_id")
        )
        qs = qs.prefetch_related(
            Prefetch("collection_items", queryset=user_items, to_attr="user_collection_items")
        )
    return qs
