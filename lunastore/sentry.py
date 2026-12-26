"""Lazy, fork-safe Sentry/GlitchTip initialization."""

import logging
import os

from django.conf import settings

_initialized = False


def init_sentry() -> bool:
    """Initialize Sentry SDK lazily when enabled and configured.

    Returns True when initialized during this call or previously initialized.
    """
    global _initialized
    if _initialized:
        return True
    if not getattr(settings, "SENTRY_ENABLED", False):
        return False
    dsn = getattr(settings, "SENTRY_DSN", "")
    if not dsn:
        return False

    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration

    sentry_logging = LoggingIntegration(
        level=logging.INFO,
        event_level=logging.ERROR,
    )
    sentry_sdk.init(
        dsn=dsn,
        ca_certs=getattr(settings, "SENTRY_CA_BUNDLE", "") or None,
        traces_sample_rate=getattr(settings, "SENTRY_TRACES_SAMPLE_RATE", 0.2),
        profiles_sample_rate=getattr(settings, "SENTRY_PROFILES_SAMPLE_RATE", 0.1),
        send_default_pii=True,
        environment=getattr(settings, "SENTRY_ENVIRONMENT", "production"),
        release=os.getenv("VERSION", "2.1"),
        integrations=[sentry_logging],
    )
    _initialized = True
    return True
