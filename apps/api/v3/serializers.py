from datetime import UTC

from drf_spectacular.utils import extend_schema_field, extend_schema_serializer
from rest_framework import serializers
from rest_framework.reverse import reverse

from apps.api.media import absolute_media_url, public_api_url
from apps.marketplace.models import Application, Badge, CollectionItem, Distribution, Platform, Review
from apps.marketplace.services.distribution_metadata import eligible_dependency_distributions_qs
from apps.marketplace.serializers import (
    ApplicationSerializer as BaseApplicationSerializer,
    CategorySerializer as BaseCategorySerializer,
    CollectionSerializer as BaseCollectionSerializer,
    DistributionSerializer as BaseDistributionSerializer,
)
from apps.user.serializers import UserSerializer as BaseUserSerializer


@extend_schema_serializer(component_name="V3Platform")
class PlatformSerializer(serializers.ModelSerializer):
    class Meta:
        model = Platform
        fields = ("id", "code", "name")


@extend_schema_serializer(component_name="V3Badge")
class BadgeSerializer(serializers.ModelSerializer):
    class Meta:
        model = Badge
        fields = (
            "id",
            "name",
            "predefined_style",
            "icon_class",
            "icon_text",
            "bg_color",
            "text_color",
            "border_color",
        )


@extend_schema_serializer(component_name="V3User")
class UserSerializer(BaseUserSerializer):
    avatar_url = serializers.SerializerMethodField()

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_avatar_url(self, obj):
        return absolute_media_url(obj.avatar_url)


@extend_schema_serializer(component_name="V3Category")
class CategorySerializer(BaseCategorySerializer):
    banner_url = serializers.SerializerMethodField()

    class Meta(BaseCategorySerializer.Meta):
        fields = ("id", "name", "description", "icon_url", "banner_url")

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_banner_url(self, obj):
        return absolute_media_url(obj.banner_url)


@extend_schema_serializer(component_name="V3Application")
class ApplicationSerializer(BaseApplicationSerializer):
    user = UserSerializer(read_only=True)
    platforms = PlatformSerializer(many=True, read_only=True)
    categories = CategorySerializer(many=True, read_only=True)
    badges = BadgeSerializer(many=True, read_only=True)
    icon_url = serializers.SerializerMethodField()
    screenshot_urls = serializers.SerializerMethodField()
    in_collection = serializers.SerializerMethodField()
    is_liked = serializers.SerializerMethodField()
    collection_ids = serializers.SerializerMethodField()
    rating = serializers.FloatField(source="rating_cache", read_only=True)

    class Meta(BaseApplicationSerializer.Meta):
        model = Application
        fields = (
            *BaseApplicationSerializer.Meta.fields,
            "platforms",
            "categories",
            "badges",
            "rating",
            "reviews_count",
            "allow_reviews",
            "in_collection",
            "is_liked",
            "collection_ids",
        )

    def _user_collection_items(self, obj):
        if hasattr(obj, "user_collection_items"):
            return obj.user_collection_items
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or not user.is_authenticated:
            return ()
        items = list(
            CollectionItem.objects.filter(
                application_id=obj.pk,
                collection__owner=user,
                collection__deleted__isnull=True,
            )
            .select_related("collection")
            .only("id", "application_id", "collection_id", "collection__is_system")
            .order_by("collection_id")
        )
        obj.user_collection_items = items
        return items

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_icon_url(self, obj):
        return absolute_media_url(obj.icon_url)

    @extend_schema_field(serializers.ListField(child=serializers.URLField()))
    def get_screenshot_urls(self, obj):
        return [absolute_media_url(url) for url in obj.screenshot_urls if url]

    def get_in_collection(self, obj) -> bool:
        return bool(self._user_collection_items(obj))

    def get_is_liked(self, obj) -> bool:
        return any(item.collection.is_system for item in self._user_collection_items(obj))

    @extend_schema_field(serializers.ListField(child=serializers.IntegerField()))
    def get_collection_ids(self, obj) -> list[int]:
        return [item.collection_id for item in self._user_collection_items(obj)]


@extend_schema_serializer(component_name="V3DistributionDependency")
class DistributionDependencySerializer(serializers.ModelSerializer):
    app_title = serializers.CharField(source="app.title", read_only=True)
    package_family_name = serializers.SerializerMethodField()
    download_url = serializers.SerializerMethodField()
    platforms = PlatformSerializer(source="display_platforms", many=True, read_only=True)

    class Meta:
        model = Distribution
        fields = (
            "id",
            "app",
            "app_title",
            "version",
            "package_family_name",
            "download_url",
            "has_download",
            "platforms",
        )

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_package_family_name(self, obj):
        return obj.package_family_name or None

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_download_url(self, obj):
        if obj.has_download:
            return public_api_url(reverse(
                "v3-distribution-download", kwargs={"pk": obj.pk}, request=self.context["request"],
            ))
        return None


@extend_schema_serializer(component_name="V3Distribution")
class DistributionSerializer(BaseDistributionSerializer):
    platform = PlatformSerializer(read_only=True)
    platforms = PlatformSerializer(source="display_platforms", many=True, read_only=True)
    release_description = serializers.CharField(
        source="changelog", read_only=True, allow_blank=True, allow_null=True,
    )
    download_url = serializers.SerializerMethodField()
    published = serializers.DateTimeField(read_only=True, default_timezone=UTC)
    package_family_name = serializers.SerializerMethodField()
    dependencies = serializers.SerializerMethodField()

    class Meta(BaseDistributionSerializer.Meta):
        fields = (
            "id", "app", "version", "release_description", "download_url", "has_download", "published",
            "lunabox_manifest", "package_family_name", "dependencies", "platform", "platforms",
        )

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_download_url(self, obj):
        if obj.has_download:
            return public_api_url(reverse(
                "v3-distribution-download", kwargs={"pk": obj.pk}, request=self.context["request"],
            ))
        return None

    @extend_schema_field(serializers.CharField(allow_null=True))
    def get_package_family_name(self, obj):
        return obj.package_family_name or None

    @extend_schema_field(DistributionDependencySerializer(many=True))
    def get_dependencies(self, obj):
        deps = getattr(obj, "visible_dependencies", None)
        if deps is None:
            deps = eligible_dependency_distributions_qs().filter(
                pk__in=obj.dependencies.values("pk"),
            ).order_by("id")
        return DistributionDependencySerializer(deps, many=True, context=self.context).data


@extend_schema_serializer(component_name="V3Collection")
class CollectionSerializer(BaseCollectionSerializer):
    owner = UserSerializer(read_only=True)
    created_at = serializers.DateTimeField(read_only=True, default_timezone=UTC)
    updated_at = serializers.DateTimeField(read_only=True, default_timezone=UTC)

    @extend_schema_field(serializers.ListField(child=serializers.URLField()))
    def get_mosaic_icons(self, obj):
        return [absolute_media_url(item.application.icon_url) for item in obj.visible_icon_items]


@extend_schema_serializer(component_name="V3CollectionMembership")
class CollectionMembershipSerializer(serializers.Serializer):
    collection_id = serializers.IntegerField(allow_null=True)
    app_id = serializers.IntegerField()
    in_collection = serializers.BooleanField()
    is_liked = serializers.BooleanField()
    collection_ids = serializers.ListField(child=serializers.IntegerField())


@extend_schema_serializer(component_name="V3Review")
class ReviewSerializer(serializers.ModelSerializer):
    app_id = serializers.IntegerField(source="application_id", read_only=True)
    user = UserSerializer(read_only=True)
    status = serializers.ChoiceField(
        choices=(Review.STATUS_APPROVED, Review.STATUS_PENDING),
        read_only=True,
    )
    developer_reply_at = serializers.DateTimeField(read_only=True, allow_null=True, default_timezone=UTC)
    developer_reply_by = UserSerializer(read_only=True, allow_null=True)
    created_at = serializers.DateTimeField(read_only=True, default_timezone=UTC)
    updated_at = serializers.DateTimeField(read_only=True, default_timezone=UTC)

    class Meta:
        model = Review
        fields = (
            "id",
            "app_id",
            "user",
            "rating",
            "text",
            "status",
            "developer_reply",
            "developer_reply_at",
            "developer_reply_by",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


@extend_schema_serializer(component_name="V3ReviewWrite")
class ReviewWriteSerializer(serializers.Serializer):
    rating = serializers.IntegerField(min_value=1, max_value=5)
    text = serializers.CharField(
        required=False,
        allow_blank=True,
        default="",
        max_length=2000,
        trim_whitespace=True,
    )


class PageParams(serializers.Serializer):
    limit = serializers.IntegerField(required=False, min_value=1, max_value=100)
    offset = serializers.IntegerField(required=False, min_value=0)


class ReviewParams(PageParams):
    rating = serializers.IntegerField(required=False, min_value=1, max_value=5)
    ordering = serializers.ChoiceField(
        required=False,
        choices=("-created_at", "created_at", "-rating", "rating"),
        default="-created_at",
    )


class UserParams(PageParams):
    q = serializers.CharField(required=False, max_length=200)


class ApplicationParams(UserParams):
    category = serializers.IntegerField(required=False, min_value=1, max_value=9223372036854775807)
    author = serializers.IntegerField(required=False, min_value=1, max_value=9223372036854775807)
    is_free = serializers.BooleanField(default=False)
    platform = serializers.SlugField(required=False, max_length=64)


class CollectionParams(PageParams):
    user_id = serializers.IntegerField(required=False, min_value=1, max_value=9223372036854775807)


class SuggestionParams(serializers.Serializer):
    q = serializers.CharField(max_length=200, allow_blank=True)
    limit = serializers.IntegerField(required=False, min_value=1, max_value=20, default=8)
    type = serializers.ChoiceField(choices=("all", "apps", "users"), default="all")


class AppSuggestionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    title = serializers.CharField()
    icon_url = serializers.URLField(allow_null=True)


class UserSuggestionSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    username = serializers.CharField()
    avatar_url = serializers.URLField(allow_null=True)


class SuggestionSerializer(serializers.Serializer):
    apps = AppSuggestionSerializer(many=True)
    users = UserSuggestionSerializer(many=True)


class HealthSerializer(serializers.Serializer):
    status = serializers.CharField()
