import logging
import os

from django.conf import settings

_initialized = False


def preload_sentry() -> bool:
    if not getattr(settings, "SENTRY_ENABLED", False) or not getattr(settings, "SENTRY_DSN", ""):
        return False

    # load sentry modules pre-fork so worker processes share them via cow
    import sentry_sdk  # noqa: F401
    import sentry_sdk.integrations.django  # noqa: F401
    import sentry_sdk.integrations.logging  # noqa: F401
    return True


def init_sentry() -> bool:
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
    profiles_rate = float(getattr(settings, "SENTRY_PROFILES_SAMPLE_RATE", 0.0) or 0.0)
    sentry_sdk.init(
        dsn=dsn,
        ca_certs=getattr(settings, "SENTRY_CA_BUNDLE", "") or None,
        traces_sample_rate=getattr(settings, "SENTRY_TRACES_SAMPLE_RATE", 0.2),
        profiles_sample_rate=profiles_rate if profiles_rate > 0.0 else None,
        send_default_pii=True,
        environment=getattr(settings, "SENTRY_ENVIRONMENT", "production"),
        release=os.getenv("VERSION", "2.1"),
        integrations=[sentry_logging],
    )
    _initialized = True
    return True
