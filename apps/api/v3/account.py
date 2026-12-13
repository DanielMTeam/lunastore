from datetime import UTC, datetime

from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils.cache import add_never_cache_headers
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_serializer
from rest_framework import exceptions, serializers
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView

from apps.api.auth_serializers import (
    CustomTokenObtainPairSerializer, CustomTokenRefreshSerializer, TokenPairSerializer,
)
from apps.api.authentication import CustomJWTAuthentication
from apps.api.catalog import application_queryset
from apps.api.media import public_api_url
from apps.api.throttling import RealIPUserRateThrottle, ReviewWriteIPRateThrottle, ReviewWriteUserRateThrottle
from apps.api.token_sessions import revoke_tokens
from apps.core.notifications.services import NotificationService, NotificationsThrottled, NotificationsUnavailable
from apps.marketplace.models import Application, Collection, Review
from apps.marketplace.services.collections import (
    add_app_to_collection,
    like_app,
    remove_app_from_collection,
    unlike_app,
    user_app_collection_membership,
)
from apps.marketplace.services.reviews import ReviewsDisabledError, delete_user_review, submit_review
from apps.marketplace.services.visibility import public_app_filter

from .catalog import validated_query
from .contract import V3ContractMixin
from .serializers import CollectionMembershipSerializer, ReviewSerializer, ReviewWriteSerializer, UserSerializer

MAX_BIGINT = 9223372036854775807
COLLECTION_ID_PARAM = OpenApiParameter("id", OpenApiTypes.INT64, OpenApiParameter.PATH)
APP_ID_PARAM = OpenApiParameter("app_id", OpenApiTypes.INT64, OpenApiParameter.PATH)


class PrivateResponseMixin:
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        add_never_cache_headers(response)
        return response


class AccountView(PrivateResponseMixin, V3ContractMixin, APIView):
    authentication_classes = (CustomJWTAuthentication,)
    permission_classes = (IsAuthenticated,)


@extend_schema_serializer(component_name="V3Me")
class MeSerializer(UserSerializer):
    is_developer = serializers.SerializerMethodField()

    class Meta(UserSerializer.Meta):
        fields = ("id", "username", "description", "avatar_url", "is_developer")

    def get_is_developer(self, user) -> bool:
        return user.groups.filter(name="Разработчики").exists()


class MeView(AccountView):
    @extend_schema(responses=MeSerializer)
    def get(self, request):
        return Response(MeSerializer(request.user).data)


class NotificationParams(serializers.Serializer):
    page = serializers.IntegerField(min_value=1, max_value=2147483647, default=1)
    limit = serializers.IntegerField(min_value=1, max_value=100, default=20)


class NotificationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    content = serializers.CharField()
    type = serializers.CharField()
    created_at = serializers.DateTimeField(default_timezone=UTC)
    read_at = serializers.DateTimeField(allow_null=True, default_timezone=UTC)


class NotificationPageSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    next = serializers.URLField(allow_null=True)
    previous = serializers.URLField(allow_null=True)
    results = NotificationSerializer(many=True)
    unread_count = serializers.IntegerField()


class NotificationServiceUnavailable(exceptions.APIException):
    status_code = 503
    default_detail = "Notifications are temporarily unavailable."
    default_code = "notifications_unavailable"


def notification_error(exc):
    if isinstance(exc, NotificationsThrottled):
        return exceptions.Throttled(wait=exc.retry_after)
    return NotificationServiceUnavailable()


class NotificationsView(AccountView):
    @extend_schema(parameters=[NotificationParams], responses=NotificationPageSerializer)
    def get(self, request):
        params = validated_query(NotificationParams, request)
        page, limit = params["page"], params["limit"]
        try:
            data = NotificationService.list_notifications(request.user.pk, page=page, limit=limit)
        except NotificationsUnavailable as exc:
            raise notification_error(exc) from exc
        try:
            total = data["total"]
            unread = data["total_unread"]
            if type(total) is not int or type(unread) is not int or not 0 <= unread <= total:
                raise ValueError("Invalid notification counts")
            results = [
                {
                    "id": item["ID"],
                    "title": item["Title"],
                    "content": item["Content"],
                    "type": (item.get("Meta") or {}).get("type", "normal"),
                    "created_at": datetime.fromtimestamp(item["CreatedAt"], UTC),
                    "read_at": datetime.fromtimestamp(item["ViewedAt"], UTC) if item.get("ViewedAt") else None,
                }
                for item in (data["data"] if data["data"] is not None else [])
            ]
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError) as exc:
            raise NotificationServiceUnavailable() from exc

        def link(number):
            return public_api_url(request.build_absolute_uri(f"?page={number}&limit={limit}"))

        return Response(NotificationPageSerializer({
            "count": total,
            "next": link(page + 1) if page * limit < total else None,
            "previous": link(page - 1) if page > 1 else None,
            "results": results,
            "unread_count": unread,
        }).data)


class MarkNotificationsReadView(AccountView):
    @extend_schema(request=None, responses={204: None})
    def post(self, request):
        try:
            NotificationService.mark_all_read(request.user.pk)
        except NotificationsUnavailable as exc:
            raise notification_error(exc) from exc
        return Response(status=204)


def parse_positive_int64(raw_value) -> int:
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise Http404 from exc
    if not 1 <= value <= MAX_BIGINT:
        raise Http404
    return value


def _get_owned_collection(request, raw_id) -> Collection:
    collection_id = parse_positive_int64(raw_id)
    collection = get_object_or_404(Collection, pk=collection_id)
    if not collection.is_public and collection.owner_id != request.user.pk:
        raise Http404
    if collection.owner_id != request.user.pk:
        raise exceptions.PermissionDenied("You do not own this collection.")
    return collection


def _get_public_application(raw_app_id) -> Application:
    app_id = parse_positive_int64(raw_app_id)
    return get_object_or_404(Application.objects.filter(public_app_filter()), pk=app_id)


def _membership_response(user, *, collection_id: int | None, app_id: int) -> Response:
    membership = user_app_collection_membership(user, app_id)
    return Response(CollectionMembershipSerializer({
        "collection_id": collection_id,
        "app_id": app_id,
        **membership,
    }).data)


class CollectionAppItemView(AccountView):
    @extend_schema(
        operation_id="v3_collections_apps_add",
        parameters=[COLLECTION_ID_PARAM, APP_ID_PARAM],
        request=None,
        responses=CollectionMembershipSerializer,
    )
    def put(self, request, id, app_id):
        collection = _get_owned_collection(request, id)
        application = _get_public_application(app_id)
        add_app_to_collection(collection, application, request=request)
        return _membership_response(request.user, collection_id=collection.pk, app_id=application.pk)

    @extend_schema(
        operation_id="v3_collections_apps_remove",
        parameters=[COLLECTION_ID_PARAM, APP_ID_PARAM],
        request=None,
        responses=CollectionMembershipSerializer,
    )
    def delete(self, request, id, app_id):
        collection = _get_owned_collection(request, id)
        parsed_app_id = parse_positive_int64(app_id)
        remove_app_from_collection(collection, parsed_app_id, request=request)
        return _membership_response(request.user, collection_id=collection.pk, app_id=parsed_app_id)


class MeLikeItemView(AccountView):
    @extend_schema(
        operation_id="v3_me_likes_add",
        parameters=[APP_ID_PARAM],
        request=None,
        responses=CollectionMembershipSerializer,
    )
    def put(self, request, app_id):
        application = _get_public_application(app_id)
        likes, _created = like_app(request.user, application, request=request)
        return _membership_response(request.user, collection_id=likes.pk, app_id=application.pk)

    @extend_schema(
        operation_id="v3_me_likes_remove",
        parameters=[APP_ID_PARAM],
        request=None,
        responses=CollectionMembershipSerializer,
    )
    def delete(self, request, app_id):
        parsed_app_id = parse_positive_int64(app_id)
        likes, _removed = unlike_app(request.user, parsed_app_id, request=request)
        return _membership_response(
            request.user,
            collection_id=likes.pk if likes is not None else None,
            app_id=parsed_app_id,
        )


class ReviewsDisabled(exceptions.APIException):
    status_code = 403
    default_detail = "Reviews are disabled for this application."
    default_code = "reviews_disabled"


class ReviewRejected(exceptions.APIException):
    status_code = 422
    default_detail = "Review did not pass content moderation."
    default_code = "review_rejected"


class AppReviewMeView(AccountView):
    throttle_classes = (RealIPUserRateThrottle, ReviewWriteUserRateThrottle, ReviewWriteIPRateThrottle)

    @extend_schema(
        operation_id="v3_apps_reviews_me_upsert",
        parameters=[APP_ID_PARAM],
        request=ReviewWriteSerializer,
        responses={200: ReviewSerializer, 201: ReviewSerializer},
    )
    def put(self, request, app_id):
        parsed_app_id = parse_positive_int64(app_id)
        application = get_object_or_404(
            application_queryset(request.user, include_private=True),
            pk=parsed_app_id,
        )
        serializer = ReviewWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = submit_review(
                request.user,
                application,
                rating=serializer.validated_data["rating"],
                text=serializer.validated_data["text"],
                request=request,
            )
        except ReviewsDisabledError as exc:
            raise ReviewsDisabled() from exc

        if result.status == Review.STATUS_REJECTED or result.review is None:
            raise ReviewRejected()

        review = Review.objects.select_related("user", "developer_reply_by").get(pk=result.review.pk)
        return Response(ReviewSerializer(review).data, status=201 if result.created else 200)

    @extend_schema(
        operation_id="v3_apps_reviews_me_delete",
        parameters=[APP_ID_PARAM],
        request=None,
        responses={204: None},
    )
    def delete(self, request, app_id):
        parsed_app_id = parse_positive_int64(app_id)
        if not delete_user_review(request.user, parsed_app_id):
            raise Http404
        return Response(status=204)


class TokenObtainView(PrivateResponseMixin, V3ContractMixin, TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer

    @extend_schema(responses=TokenPairSerializer)
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class TokenRotateView(PrivateResponseMixin, V3ContractMixin, TokenRefreshView):
    serializer_class = CustomTokenRefreshSerializer

    @extend_schema(responses=TokenPairSerializer)
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)


class RevokeSerializer(serializers.Serializer):
    refresh = serializers.CharField(trim_whitespace=False, write_only=True)


class TokenRevokeView(PrivateResponseMixin, V3ContractMixin, APIView):
    authentication_classes = ()

    @extend_schema(request=RevokeSerializer, responses={204: None})
    def post(self, request):
        serializer = RevokeSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            revoke_tokens(serializer.validated_data["refresh"])
        except TokenError as exc:
            raise InvalidToken("Invalid refresh token.") from exc
        return Response(status=204)

    def get_authenticate_header(self, request):
        return 'Bearer realm="api"'
