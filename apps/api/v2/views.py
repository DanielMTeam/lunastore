from apps.marketplace.services.visibility import can_access_private_app, public_app_filter
import json

from django.conf import settings
from django.db.models import Count, Prefetch, Q
from apps.core.objects import get_integer_object_or_404
from django.utils import timezone
from rest_framework import serializers, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.exceptions import NotFound
from django.shortcuts import get_object_or_404

from drf_spectacular.utils import (
    OpenApiParameter,
    OpenApiResponse,
    OpenApiTypes,
    extend_schema,
    extend_schema_field,
    extend_schema_view,
    inline_serializer,
)
from apps.marketplace.models import Application, Category, Collection, CollectionItem, Distribution, Platform
from apps.api.upload_tokens import can_upload_distribution, issue_private_upload_token, issue_public_upload_token
from apps.api.catalog import APILimitOffsetPagination, application_queryset, distribution_queryset, paginated_search
from apps.marketplace.serializers import ApplicationSerializer as LegacyApplicationSerializer, CategorySerializer, CollectionSerializer, DistributionSerializer as LegacyDistributionSerializer, annotate_app_last_version
from apps.user.models import User
from apps.user.serializers import UserSerializer
from apps.core.notifications.services import NotificationService
from apps.core.search import (
    SearchService,
    SearchUnavailableError,
    is_query_too_short,
    normalize_query,
    parse_is_free,
)

from apps.api.constants import ErrorCodes, PUB_UPLOAD_POLICIES
from apps.api.exceptions import LunaException

from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from .serializers import CustomTokenObtainPairSerializer, CustomTokenRefreshSerializer, TokenPairSerializer


class PlatformSerializer(serializers.ModelSerializer):
    class Meta:
        model = Platform
        fields = ("code", "name")


class ApplicationSerializer(LegacyApplicationSerializer):
    platforms = PlatformSerializer(many=True, read_only=True)

    class Meta(LegacyApplicationSerializer.Meta):
        fields = LegacyApplicationSerializer.Meta.fields + ["platforms"]
        ref_name = "V2Application"


class DistributionSerializer(LegacyDistributionSerializer):
    platform = PlatformSerializer(read_only=True)
    platforms = serializers.SerializerMethodField()

    @extend_schema_field(PlatformSerializer(many=True))
    def get_platforms(self, obj):
        return PlatformSerializer(obj.display_platforms, many=True).data

    class Meta(LegacyDistributionSerializer.Meta):
        fields = LegacyDistributionSerializer.Meta.fields + ["platform", "platforms"]
        ref_name = "V2Distribution"


class PlatformViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Platform.objects.all()
    serializer_class = PlatformSerializer
    lookup_field = "code"


@extend_schema_view(
    post=extend_schema(summary="get JWT access and refresh tokens (supports 2FA)", responses=TokenPairSerializer),
)
class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = CustomTokenObtainPairSerializer


@extend_schema_view(
    post=extend_schema(summary="rotate JWT refresh token", responses=TokenPairSerializer),
)
class CustomTokenRefreshView(TokenRefreshView):
    serializer_class = CustomTokenRefreshSerializer


V2Pagination = APILimitOffsetPagination


def _paginated_search_response_schema(item_serializer, name):
    return inline_serializer(
        name=name,
        fields={
            "count": serializers.IntegerField(),
            "next": serializers.URLField(allow_null=True),
            "previous": serializers.URLField(allow_null=True),
            "results": item_serializer,
        },
    )


_SEARCH_ERROR_400 = OpenApiResponse(
    response=inline_serializer(
        name="SearchQueryRequired",
        fields={"error": serializers.CharField()},
    ),
    description="missing query",
)
_SEARCH_ERROR_503 = OpenApiResponse(
    response=inline_serializer(
        name="SearchUnavailable",
        fields={"error": serializers.CharField()},
    ),
    description="search unavailable after database fallback",
)


class UploadTokenSerializer(serializers.Serializer):
    upload_token = serializers.CharField()
    guard = serializers.CharField()


class NotificationTokenSerializer(serializers.Serializer):
    token = serializers.CharField()
    ws_url = serializers.CharField()


@extend_schema_view(
    list=extend_schema(summary="get paginated list of users"),
    retrieve=extend_schema(summary="get detailed user profile"),
)
class UserViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = User.objects.filter(is_active=True)
    serializer_class = UserSerializer
    pagination_class = V2Pagination

    @extend_schema(
        summary="get public upload token",
        description="Returns public upload token",
        responses=UploadTokenSerializer,
        parameters=[
            OpenApiParameter(name="target", description="Target object (avatar, icon, screenshot)", required=True, type=str, location=OpenApiParameter.QUERY)
        ],
    )
    @action(detail=False, methods=["get"], url_path="getPublicUploadToken", permission_classes=[IsAuthenticated])
    def get_public_upload_token(self, request):
        target = request.query_params.get("target")

        if not target or target not in PUB_UPLOAD_POLICIES:
            return Response({"error": "Invalid target"}, status=400)
        if target in ("theme_preview", "theme_asset") and not request.user.is_staff:
            return Response({"error": "Forbidden"}, status=403)

        return Response(issue_public_upload_token(request.user, target))

    @extend_schema(
        summary="get private upload token",
        description="Returns private upload token",
        responses=UploadTokenSerializer,
        parameters=[
            OpenApiParameter(name="target", description="Target", required=False, type=str, location=OpenApiParameter.QUERY),
            OpenApiParameter(name="app_id", description="Application ID", required=True, type=int, location=OpenApiParameter.QUERY)
        ],
    )
    @action(detail=False, methods=["get"], url_path="getPrivateUploadToken", permission_classes=[IsAuthenticated])
    def get_private_upload_token(self, request):
        app_id = request.query_params.get("app_id")

        if not app_id or not app_id.isdigit():
            return Response({"error": "app_id is required and must be an integer"}, status=400)

        app_obj = get_integer_object_or_404(Application, id=app_id)
        if not can_upload_distribution(request.user, app_obj):
            return Response({"error": "Not your app"}, status=403)
        return Response(issue_private_upload_token(request.user, app_obj))

    @extend_schema(responses=NotificationTokenSerializer)
    @action(detail=False, methods=["get"], url_path="getNotificationToken", permission_classes=[IsAuthenticated])
    def get_notification_token(self, request):
        token = NotificationService.get_receive_token(request.user.id)
        return Response({
            "token": token,
            "ws_url": getattr(request, 'geo_domains', {}).get('SPIRE_URL', settings.LUNASPIRE_URL)
        })

    @extend_schema(
        summary="search users",
        description="paginated user search with database fallback ({count, next, previous, results})",
        parameters=[
            OpenApiParameter(
                name="query",
                description="search query",
                required=True,
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="limit",
                description="page size (default 20, max 100)",
                required=False,
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="offset",
                description="result offset",
                required=False,
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
            ),
        ],
        responses={
            200: _paginated_search_response_schema(
                UserSerializer(many=True), "UserSearchPaginated"
            ),
            400: _SEARCH_ERROR_400,
            503: _SEARCH_ERROR_503,
        },
    )
    @action(detail=False, methods=["get"], url_path="search")
    def search(self, request):
        query = request.query_params.get("query")
        if not query:
            return Response({"error": "Query parameter is required"}, status=400)

        def _search(*, limit, offset):
            return SearchService.search_user_ids(
                normalize_query(query),
                limit=limit,
                offset=offset,
            )

        try:
            return paginated_search(
                self, request, self.get_queryset(), _search
            )
        except SearchUnavailableError:
            return Response({"error": "Search service unavailable"}, status=503)


@extend_schema_view(
    list=extend_schema(summary="get paginated list of applications"),
    retrieve=extend_schema(summary="get detailed application info"),
)
class MarketplaceViewSet(viewsets.ReadOnlyModelViewSet):
    def get_queryset(self):
        qs = application_queryset(
            self.request.user,
            include_private=self.action == "retrieve",
            include_addons=self.action == "retrieve",
        )
        return annotate_app_last_version(qs.prefetch_related("platforms"))
    serializer_class = ApplicationSerializer
    pagination_class = V2Pagination

    def get_object(self):
        obj = super().get_object()
        if obj.is_private and not can_access_private_app(obj, self.request.user):
            raise LunaException(
                code=ErrorCodes.APPLICATION_PRIVATE,
                message=f"Application (id: {obj.id}) unavailable because it is private",
                status_code=403,
            )
        return obj

    @extend_schema(
        summary="search applications",
        description="paginated app search with database fallback; optional category/author/is_free",
        parameters=[
            OpenApiParameter(
                name="query",
                description="search query",
                required=True,
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(name="platform", description="Platform code", required=False, type=OpenApiTypes.STR),
            OpenApiParameter(
                name="category",
                description="category id filter",
                required=False,
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="author",
                description="author user id filter",
                required=False,
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="is_free",
                description="only free apps (on/1/true)",
                required=False,
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="limit",
                description="page size (default 20, max 100)",
                required=False,
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="offset",
                description="result offset",
                required=False,
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
            ),
        ],
        responses={
            200: _paginated_search_response_schema(
                ApplicationSerializer(many=True), "ApplicationSearchPaginated"
            ),
            400: _SEARCH_ERROR_400,
            503: _SEARCH_ERROR_503,
        },
    )
    @action(detail=False, methods=["get"], url_path="search")
    def search(self, request):
        query = request.query_params.get("query")
        if not query:
            return Response({"error": "Query parameter is required"}, status=400)

        platform_code = request.query_params.get("platform")
        platform = get_object_or_404(Platform, code=platform_code) if platform_code else None
        category_id = request.query_params.get("category")
        author_id = request.query_params.get("author")
        is_free = parse_is_free(request.query_params.get("is_free"))

        def _search(*, limit, offset):
            return SearchService.search_application_ids(
                normalize_query(query),
                limit=limit,
                offset=offset,
                category_id=category_id,
                platform_id=platform.pk if platform else None,
                author_id=author_id,
                is_free=is_free,
            )

        try:
            return paginated_search(
                self, request, self.get_queryset(), _search
            )
        except SearchUnavailableError:
            return Response({"error": "Search service unavailable"}, status=503)


class SearchSuggestView(APIView):
    @extend_schema(
        summary="search suggest",
        description="typeahead suggestions with database fallback ({apps, users}); minimum query length 2 chars",
        parameters=[
            OpenApiParameter(
                name="query",
                description="search query",
                required=True,
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="limit",
                description="max results (default 8, max 20)",
                required=False,
                type=OpenApiTypes.INT,
                location=OpenApiParameter.QUERY,
            ),
            OpenApiParameter(
                name="type",
                description="all, apps, or users",
                required=False,
                type=OpenApiTypes.STR,
                location=OpenApiParameter.QUERY,
            ),
        ],
        responses={
            200: inline_serializer(
                name="SearchSuggestResponse",
                fields={
                    "apps": inline_serializer(
                        name="SearchSuggestApp",
                        fields={
                            "id": serializers.IntegerField(),
                            "title": serializers.CharField(),
                            "icon_url": serializers.CharField(),
                            "url": serializers.CharField(),
                        },
                        many=True,
                    ),
                    "users": inline_serializer(
                        name="SearchSuggestUser",
                        fields={
                            "id": serializers.IntegerField(),
                            "username": serializers.CharField(),
                            "avatar_url": serializers.CharField(),
                            "url": serializers.CharField(),
                        },
                        many=True,
                    ),
                },
            ),
            503: _SEARCH_ERROR_503,
        },
    )
    def get(self, request):
        query = normalize_query(request.query_params.get("query"))
        if is_query_too_short(query):
            return Response({"apps": [], "users": []})
        try:
            limit = int(request.query_params.get("limit", "8"))
        except (TypeError, ValueError):
            limit = 8
        limit = max(1, min(limit, 20))
        search_type = request.query_params.get("type", "all")
        if search_type not in ("all", "apps", "users"):
            search_type = "all"
        try:
            data = SearchService.suggest(query, limit=limit, search_type=search_type)
        except SearchUnavailableError:
            return Response({"error": "Search service unavailable"}, status=503)
        return Response(data)


@extend_schema_view(
    list=extend_schema(summary="get all application categories"),
    retrieve=extend_schema(summary="get detailed category info"),
)
class CategoryViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Category.objects.filter()
    serializer_class = CategorySerializer
    pagination_class = V2Pagination

    @extend_schema(
        summary="get apps by category",
        description="Returns paginated apps in a given category",
        responses=ApplicationSerializer(many=True),
        parameters=[OpenApiParameter(name="platform", description="Platform code", required=False,
                                     type=OpenApiTypes.STR)],
    )
    @action(detail=True, methods=["get"], url_path="apps")
    def apps(self, request, pk=None):
        category = self.get_object()
        apps = annotate_app_last_version(
            Application.objects.filter(
                public_app_filter(), parent_app__isnull=True, categories=category
            ).prefetch_related("platforms")
        ).order_by("-published")
        platform_code = request.query_params.get("platform")
        if platform_code:
            platform = get_object_or_404(Platform, code=platform_code)
            apps = apps.filter(platforms=platform)
        page = self.paginate_queryset(apps)
        if page is not None:
            serializer = ApplicationSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = ApplicationSerializer(apps, many=True)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(summary="get all distributions/builds"),
    retrieve=extend_schema(summary="get detailed distribution info"),
)
class DistributionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = DistributionSerializer
    pagination_class = V2Pagination

    def get_queryset(self):
        return distribution_queryset(self.request.user, include_private=self.action in ("retrieve", "by_app"))

    @extend_schema(
        summary="get distributions by application",
        responses=DistributionSerializer(many=True),
        parameters=[
            OpenApiParameter(name="app_id", description="Application ID", required=True, type=int, location=OpenApiParameter.QUERY)
        ],
    )
    @action(detail=False, methods=["get"], url_path="by_app")
    def by_app(self, request):
        app_id = request.query_params.get("app_id")
        if not app_id:
            return Response({"error": "app_id is required"}, status=400)

        app = get_integer_object_or_404(Application.objects.filter(is_under_dmca=False), pk=app_id)
        if app.parent_app_id:
            parent = Application.objects.all_with_deleted().filter(pk=app.parent_app_id).first()
            if parent is None or parent.deleted or parent.is_under_dmca:
                from django.http import Http404
                raise Http404
            if parent.is_private and not can_access_private_app(parent, request.user):
                raise LunaException(
                    code=ErrorCodes.APPLICATION_PRIVATE,
                    message=f"Application (id: {app.id}) unavailable because it is private",
                    status_code=403,
                )
        if app.is_private and not can_access_private_app(app, request.user):
            raise LunaException(
                code=ErrorCodes.APPLICATION_PRIVATE,
                message=f"Application (id: {app.id}) unavailable because it is private",
                status_code=403,
            )

        distributions = self.get_queryset().filter(app=app)
        page = self.paginate_queryset(distributions)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(distributions, many=True)
        return Response(serializer.data)


class ServiceViewSet(viewsets.ViewSet):
    def get_throttles(self) -> list:
        # uptime monitors hit this every minute; do not burn anon daily quota
        if self.action == "heartbeat":
            return []
        return super().get_throttles()

    @extend_schema(summary="check API status", responses=inline_serializer(
        name="V2Heartbeat",
        fields={"status": serializers.CharField(), "timestamp": serializers.DateTimeField(),
                "version": serializers.CharField()},
    ))
    @action(detail=False, methods=["get"], url_path="heartbeat")
    def heartbeat(self, request):
        return Response({"status": "ok", "timestamp": timezone.now(), "version": settings.VERSION})

    @extend_schema(summary="returns list of LunaStore developers", responses=OpenApiTypes.OBJECT)
    @action(detail=False, methods=["get"], url_path="developersList")
    def developers(self, request):
        return Response({
            "creator": "Daniel Myslivets",
            "backend": "fayzetwin, notsecret808, zazios, synzr, filldor",
            "frontend": "Daniel Myslivets, fayzetwin",
            "system-administration": "eversiege, thefoxmilya, rotama",
            "design": "chelka0, Daniel Myslivets",
            "special_thanks": "MondySpartan (logo), nocha3 (native client of LunaStore for Windows XP)",
        })

    @extend_schema(summary="returns one cool thing", responses=inline_serializer(
        name="V2ServiceAnswer", fields={"answer": serializers.CharField()},
    ))
    @action(detail=False, methods=["get"], url_path="kunyakin")
    def kunyakin(self, request):
        return Response({"answer": "влад кунякин пробудил шаринган"})


@extend_schema_view(
    list=extend_schema(summary="get public collections"),
    retrieve=extend_schema(summary="get detailed collection info"),
)
class CollectionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = CollectionSerializer
    pagination_class = V2Pagination

    def get_queryset(self):
        qs = (
            Collection.objects.select_related("owner")
            .annotate(items_count=Count("items", filter=public_app_filter("items__application__"), distinct=True))
            .prefetch_related(
                Prefetch(
                    "items",
                    queryset=CollectionItem.objects.filter(public_app_filter("application__"))
                    .select_related("application").order_by("-added_at"),
                )
            )
            .order_by("-updated_at")
        )
        if getattr(self, "action", None) in ("list", "by_user"):
            user = self.request.user
            if user.is_authenticated and getattr(self, "action", None) == "list":
                return qs.filter(Q(is_public=True) | Q(owner=user))
            if getattr(self, "action", None) == "list":
                return qs.filter(is_public=True)
        return qs

    def get_object(self):
        obj = super().get_object()
        user = self.request.user
        if not obj.is_public and (not user.is_authenticated or user.id != obj.owner_id):
            raise LunaException(
                code=ErrorCodes.COLLECTION_PRIVATE,
                message=f"Collection (id: {obj.id}) is private",
                status_code=403,
            )
        return obj

    @extend_schema(
        summary="get apps in collection",
        description="Returns paginated apps in a given collection",
        responses=ApplicationSerializer(many=True),
    )
    @action(detail=True, methods=["get"], url_path="apps")
    def apps(self, request, pk=None):
        collection = self.get_object()
        app_ids = collection.items.order_by("-added_at").values_list(
            "application_id", flat=True
        )
        apps = annotate_app_last_version(
            Application.objects.filter(public_app_filter(), id__in=app_ids)
        )
        # preserve collection order
        app_map = {app.id: app for app in apps}
        ordered = [app_map[i] for i in app_ids if i in app_map]
        page = self.paginate_queryset(ordered)
        if page is not None:
            serializer = ApplicationSerializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = ApplicationSerializer(ordered, many=True)
        return Response(serializer.data)

    @extend_schema(
        summary="get collections by user",
        description="Returns public collections owned by user_id",
        responses=CollectionSerializer(many=True),
        parameters=[
            OpenApiParameter(
                name="user_id",
                description="Owner user id",
                required=True,
                type=int,
                location=OpenApiParameter.QUERY,
            )
        ],
    )
    @action(detail=False, methods=["get"], url_path="by_user")
    def by_user(self, request):
        user_id = request.query_params.get("user_id")
        if not user_id:
            return Response({"error": "user_id parameter is required"}, status=400)
        try:
            user_id = int(user_id)
            if user_id <= 0 or user_id > 2147483647:
                raise ValueError
        except (ValueError, TypeError):
            return Response({"error": "user_id must be a valid positive integer"}, status=400)
        qs = self.get_queryset().filter(owner_id=user_id)
        requester = request.user
        if not (requester.is_authenticated and requester.id == user_id):
            qs = qs.filter(is_public=True)
        page = self.paginate_queryset(qs)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data)


class ExecuteCallSerializer(serializers.Serializer):
    method = serializers.CharField()
    params = serializers.DictField(required=False)


class ExecuteRequestSerializer(serializers.Serializer):
    code = ExecuteCallSerializer(many=True, max_length=25, required=False)


class ExecuteResponseSerializer(serializers.Serializer):
    responses = serializers.ListField(child=serializers.JSONField())


class ExecuteView(APIView):
    view_mapping = {
        "user.list": (UserViewSet, "list"),
        "user.retrieve": (UserViewSet, "retrieve"),
        "user.search": (UserViewSet, "search"),
        "marketplace.list": (MarketplaceViewSet, "list"),
        "marketplace.retrieve": (MarketplaceViewSet, "retrieve"),
        "marketplace.search": (MarketplaceViewSet, "search"),
        "category.list": (CategoryViewSet, "list"),
        "category.retrieve": (CategoryViewSet, "retrieve"),
        "category.apps": (CategoryViewSet, "apps"),
        "distribution.list": (DistributionViewSet, "list"),
        "distribution.retrieve": (DistributionViewSet, "retrieve"),
        "distribution.by_app": (DistributionViewSet, "by_app"),
        "collection.list": (CollectionViewSet, "list"),
        "collection.retrieve": (CollectionViewSet, "retrieve"),
        "collection.apps": (CollectionViewSet, "apps"),
        "collection.by_user": (CollectionViewSet, "by_user"),
    }

    @extend_schema(
        summary="Batch API execution",
        request=ExecuteRequestSerializer,
        responses=ExecuteResponseSerializer,
        description="""
        VK-like execute method for batch API requests (～￣▽￣)～

        Доступные методы и их назначение:
        - `user.list`: Получение списка всех пользователей (пагинировано). Зачем: для админки или списков.
        - `user.retrieve`: Получить инфу об одном пользователе (параметр `pk`). Зачем: профиль пользователя.
        - `marketplace.list`: Список всех приложений в магазине. Зачем: главная страница или лента.
        - `marketplace.retrieve`: Детали одного приложения (параметр `pk`). Зачем: страница приложения.
        - `user.search`: Поиск пользователей (параметр `query`). Зачем: строка поиска пользователей.
        - `marketplace.search`: Поиск приложений (параметр `query`). Зачем: строка поиска.
        - `category.list`: Список всех категорий. Зачем: боковое меню или фильтры.
        - `category.retrieve`: Детали категории (параметр `pk`). Зачем: заголовок страницы категории.
        - `category.apps`: Приложения внутри конкретной категории (параметр `pk`). Зачем: просмотр раздела (например, 'Игры').
        - `distribution.list`: Список всех сборок/дистрибутивов вообще. Зачем: техническая статистика.
        - `distribution.retrieve`: Детали одной сборки (параметр `pk`). Зачем: перед скачиванием.
        - `distribution.by_app`: Сборки конкретного приложения (параметр `app_id`). Зачем: вкладка 'Версии' на странице приложения.
        - `collection.list`: Список публичных коллекций. Зачем: каталог коллекций.
        - `collection.retrieve`: Детали коллекции (параметр `pk`). Зачем: страница коллекции.
        - `collection.apps`: Приложения в коллекции (параметр `pk`). Зачем: содержимое коллекции.
        - `collection.by_user`: Коллекции пользователя (параметр `user_id`). Зачем: профиль.
        """
    )
    def post(self, request):
        if not isinstance(request.data, dict):
            return Response({"error": "Request body must be an object"}, status=400)
        code = request.data.get("code", [])
        if not isinstance(code, list):
            return Response({"error": "Invalid format, 'code' must be a list of calls"}, status=400)

        if len(code) > 25:
            return Response({"error": "Batch size limit exceeded. Maximum 25 calls per request."}, status=400)

        import copy

        responses = []

        for call in code:
            if not isinstance(call, dict) or not isinstance(call.get("params", {}), dict):
                responses.append({
                    "status": "error", "message": "Call and params must be objects",
                    "error_code": ErrorCodes.VALIDATION_ERROR,
                })
                continue
            method_name = call.get("method")
            params = call.get("params", {})

            if not isinstance(method_name, str) or not method_name:
                responses.append({
                    "status": "error",
                    "message": "method missing in call",
                    "error_code": ErrorCodes.METHOD_NOT_FOUND
                })
                continue

            if method_name not in self.view_mapping:
                responses.append({
                    "status": "error",
                    "message": f"Method {method_name} not allowed or unknown",
                    "error_code": ErrorCodes.METHOD_NOT_FOUND
                })
                continue

            viewset_class, action_name = self.view_mapping[method_name]

            # Create a mock request for the viewset
            mock_request = copy.copy(request._request)
            mock_request.GET = mock_request.GET.copy()
            mock_request.GET.update(params)

            view = viewset_class.as_view({
                'get': action_name,
                'post': action_name
            })

            # extract kwargs like 'pk'
            kwargs = {}
            if 'pk' in params:
                kwargs['pk'] = params['pk']

            try:
                # Need to wrap mock_request in DRF Request to be safe
                response = view(mock_request, **kwargs)
                response.render()
                responses.append(json.loads(response.content.decode('utf-8')))
            except Exception as e:
                import logging
                logging.error(f"Error in execute method {method_name}: {str(e)}", exc_info=True)
                from apps.api.handlers import luna_exception_handler
                err_response = luna_exception_handler(e, None)
                if err_response is not None:
                    err_response.render()
                    responses.append(json.loads(err_response.content.decode('utf-8')))
                else:
                    responses.append({
                        "status": "error",
                        "message": "Internal server error",
                        "error_code": ErrorCodes.UNKNOWN_ERROR
                    })

        return Response({"responses": responses})
