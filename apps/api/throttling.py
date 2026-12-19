# drf throttle classes with real client ip and live constance rates

from __future__ import annotations

import logging
from typing import Any, Optional

from constance import config
from django.conf import settings
from rest_framework.throttling import AnonRateThrottle, BaseThrottle, SimpleRateThrottle, UserRateThrottle

from apps.core.utils import get_client_ip

logger = logging.getLogger(__name__)

_VALID_PERIODS = frozenset({"s", "sec", "m", "min", "h", "hour", "d", "day"})


# return default throttle rate from rest framework settings
def _fallback_rate(scope: str) -> str:
    rates = settings.REST_FRAMEWORK.get("DEFAULT_THROTTLE_RATES", {})
    defaults = {"anon": "1000/hour", "user": "5000/hour"}
    return str(rates.get(scope) or defaults[scope])


# validate drf-style rate string like '1000/hour'
def _is_valid_rate(rate: str) -> bool:
    try:
        num, period = rate.split("/")
        int(num)
        return period.strip().lower() in _VALID_PERIODS or period.strip().lower()[0] in {
            "s",
            "m",
            "h",
            "d",
        }
    except (TypeError, ValueError, IndexError, AttributeError):
        return False


# read live rate from constance with validation and settings fallback
def resolve_throttle_rate(constance_key: str, scope: str) -> str:
    fallback = _fallback_rate(scope)
    try:
        raw = getattr(config, constance_key, fallback)
        rate = str(raw or "").strip()
        if _is_valid_rate(rate):
            return rate
        logger.warning(
            "invalid %s value %r, falling back to %s",
            constance_key,
            raw,
            fallback,
        )
    except Exception:
        logger.exception("failed to read %s from constance", constance_key)
    return fallback


# whether drf api throttles are enabled (live via constance)
def is_api_throttle_enabled() -> bool:
    try:
        return bool(getattr(config, "API_THROTTLE_ENABLED", True))
    except Exception:
        logger.exception("failed to read API_THROTTLE_ENABLED")
        return True


# resolve client identity via cloudflare / proxy-aware helpers
class RealIPMixin:
    def get_ident(self, request: Any) -> str:
        ip = get_client_ip(request)
        if ip:
            return ip
        return super().get_ident(request)  # type: ignore[misc]


# anonymous throttle: real ip + constance-configurable rate
class RealIPAnonRateThrottle(RealIPMixin, AnonRateThrottle):
    scope = "anon"

    def get_rate(self) -> Optional[str]:
        return resolve_throttle_rate("API_THROTTLE_ANON_RATE", self.scope)

    def allow_request(self, request: Any, view: Any) -> bool:
        if not is_api_throttle_enabled():
            return True
        # re-bind rate each request so constance edits apply without reload
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)


# user throttle: real ip fallback + constance-configurable rate
class RealIPUserRateThrottle(RealIPMixin, UserRateThrottle):
    scope = "user"

    def get_rate(self) -> Optional[str]:
        return resolve_throttle_rate("API_THROTTLE_USER_RATE", self.scope)

    def allow_request(self, request: Any, view: Any) -> bool:
        if not is_api_throttle_enabled():
            return True
        self.rate = self.get_rate()
        self.num_requests, self.duration = self.parse_rate(self.rate)
        return super().allow_request(request, view)


# per-user review write throttle
class ReviewWriteUserRateThrottle(RealIPMixin, UserRateThrottle):
    scope = "review_write_user"

    def allow_request(self, request: Any, view: Any) -> bool:
        if not is_api_throttle_enabled():
            return True
        return super().allow_request(request, view)


# anti-scraper gate for anonymous API calls (runs after CustomJWTAuthentication)
class ScraperGateAPIThrottle(RealIPMixin, BaseThrottle):
    def allow_request(self, request: Any, view: Any) -> bool:
        user = getattr(request, "user", None)
        ip = get_client_ip(request)
        if not ip:
            return True

        from apps.user.services.scraper_gate import ScraperGateService, is_non_routable_ip

        if is_non_routable_ip(ip):
            return True

        if user is not None and user.is_authenticated:
            ScraperGateService.mark_authenticated_subnet(ip, user.pk)
            return True

        cfg = ScraperGateService.get_config()
        if cfg.mode != "enforce" or not cfg.api_enabled:
            return True

        decision = ScraperGateService.evaluate(request, ip=ip, cfg=cfg)
        return not decision.should_block_or_gate

    def wait(self) -> Optional[float]:
        return 60.0


# per-ip review write throttle
class ReviewWriteIPRateThrottle(RealIPMixin, SimpleRateThrottle):
    scope = "review_write_ip"

    def get_cache_key(self, request: Any, view: Any) -> Optional[str]:
        ident = self.get_ident(request)
        if not ident:
            return None
        return self.cache_format % {"scope": self.scope, "ident": ident}

    def allow_request(self, request: Any, view: Any) -> bool:
        if not is_api_throttle_enabled():
            return True
        return super().allow_request(request, view)


# anti-scraper gate for anonymous API calls (runs after CustomJWTAuthentication)
class ScraperGateAPIThrottle(RealIPMixin, BaseThrottle):
    def allow_request(self, request: Any, view: Any) -> bool:
        user = getattr(request, "user", None)
        ip = get_client_ip(request)
        if not ip:
            return True

        from apps.user.services.scraper_gate import ScraperGateService, is_non_routable_ip

        if is_non_routable_ip(ip):
            return True

        if user is not None and user.is_authenticated:
            ScraperGateService.mark_authenticated_subnet(ip, user.pk)
            return True

        cfg = ScraperGateService.get_config()
        if cfg.mode != "enforce" or not cfg.api_enabled:
            return True

        decision = ScraperGateService.evaluate(request, ip=ip, cfg=cfg)
        return not decision.should_block_or_gate

    def wait(self) -> Optional[float]:
        return 60.0
