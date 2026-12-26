"""Shared test bases, settings presets, and lightweight factories for LunaStore."""
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase, override_settings
from django_smart_ratelimit.backends.memory import MemoryBackend

from apps.marketplace.models import Application, Category, Distribution, Platform
from apps.user.models import User

BASE_TEST_MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

LOCALE_TEST_MIDDLEWARE = [
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
]

MARKETPLACE_TEST_SETTINGS = {
    "ROOT_URLCONF": "lunastore.urls",
    "TELEGRAM_LOGGER_ENABLED": False,
    "MEILISEARCH_ENABLED": False,
    "LANGUAGE_CODE": "ru",
    "ALLOWED_HOSTS": ["testserver", "lunastore.app", ".lunastore.app"],
    "API_URL": "api.lunastore.app",
    "MIDDLEWARE": BASE_TEST_MIDDLEWARE,
}


class RateLimitTestMixin:
    """Isolate django-smart-ratelimit with a fresh in-memory backend per test."""

    def setUp(self):
        super().setUp()
        cache.clear()
        backend = MemoryBackend()
        self.addCleanup(backend.shutdown)
        patcher = patch("django_smart_ratelimit.decorator.get_backend", return_value=backend)
        patcher.start()
        self.addCleanup(patcher.stop)


@override_settings(**MARKETPLACE_TEST_SETTINGS)
class MarketplaceTestCase(RateLimitTestMixin, TestCase):
    """Standard DB-backed TestCase for marketplace web/service tests."""


def make_user(username, email=None, password=None, *, developer=False, **extra):
    email = email or f"{username}@example.test"
    if password is not None:
        user = User.objects.create_user(username, email, password, **extra)
    else:
        user = User.objects.create(username=username, email=email, **extra)
    if developer:
        group, _ = Group.objects.get_or_create(name="Разработчики")
        user.groups.add(group)
    return user


def make_platform(code="windows_xp", name="Windows XP"):
    platform, _ = Platform.objects.get_or_create(code=code, defaults={"name": name})
    return platform


def make_category(name="Tools", description="", **extra):
    return Category.objects.create(name=name, description=description, **extra)


def make_app(user, title="Test app", description="Description", *, platforms=(), categories=(), **extra):
    app = Application.objects.create(user=user, title=title, description=description, **extra)
    if platforms:
        app.platforms.add(*platforms)
    if categories:
        app.categories.add(*categories)
    return app


def make_distribution(app, platform, version="1.0", url="https://example.test/app.zip", *, add_m2m=False, **extra):
    dist = Distribution.objects.create(app=app, platform=platform, version=version, url=url, **extra)
    if add_m2m:
        dist.platforms.add(platform)
    return dist


@contextmanager
def mock_constance_config(**values):
    """Patch constance.config with a MagicMock carrying the provided attributes."""
    mock_cfg = MagicMock()
    for key, value in values.items():
        setattr(mock_cfg, key, value)
    with patch("constance.config", mock_cfg):
        yield mock_cfg
