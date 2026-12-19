from apps.user.services.login_security import increment_window
from constance import config
from django.http import JsonResponse
from django.conf import settings
import json
import logging
from apps.core.utils import get_client_ip
from apps.api.v3.contract import problem_response

logger = logging.getLogger(__name__)


class RateLimitMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if (
            request.path.startswith(('/staticfiles/', '/media/'))
            or request.path.endswith('/heartbeat/')
            or request.path_info == '/v3/health/'
        ):
            return self.get_response(request)

        if request.path.lower().endswith(
            ('.png',
             '.jpg',
             '.jpeg',
             '.gif',
             '.css',
             '.js',
             '.woff',
             '.woff2',
             '.ico',
             '.svg',
             '.map',
             '.ttf',
             '.eot')):
            return self.get_response(request)

        # read rate limit values from constance at request time (live updates)
        # Preserve the established Constance settings contract despite their names.
        rate_limit = int(config.RATE_LIMIT_WINDOW)
        time_window = int(config.RATE_LIMIT)

        ip = get_client_ip(request)
        cache_key = f'ratelimit_{ip}'

        try:
            requests = increment_window(cache_key, time_window)
        except Exception:
            if request.path_info.startswith('/v3/'):
                return problem_response(503, code="rate_limiter_unavailable", detail="Rate limiter unavailable.")
            return JsonResponse({"error": "Rate limiter unavailable."}, status=503)
        if requests > rate_limit:
            if request.path_info.startswith('/v3/'):
                response = problem_response(429, code="throttled", detail="Too many requests.")
                response["Retry-After"] = str(time_window)
                return response
            return JsonResponse({"error": "Too many requests. Please try again later."}, status=429)

        response = self.get_response(request)

        # optionally: add rate limit headers to the response
        response['X-RateLimit-Limit'] = rate_limit
        response['X-RateLimit-Remaining'] = max(0, rate_limit - requests)

        return response


class FallbackGeoRedirectMiddleware:
    # fallback redirects for standalone/self-host when reverse proxy is not doing them
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if getattr(config, 'GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS', False):
            if request.method in ('GET', 'HEAD') and not request.path.startswith(
                ('/media/', '/staticfiles/', '/static/', '/method/', '/v2/', '/v3/', '/uploads/token/')
            ):
                from apps.core.utils import get_geo_domains
                geo_domains = get_geo_domains(request, allow_country_fallback=True)
                base_url = geo_domains.get('BASE_URL')
                if base_url:
                    current_host = request.get_host().split(':')[0].lower()
                    base_url_domain = base_url.split(':')[0].lower()
                    if current_host != base_url_domain:
                        from django.shortcuts import redirect
                        return redirect(f"{request.scheme}://{base_url}{request.get_full_path()}")

        return self.get_response(request)


# backward compatibility alias
GeoDomainMiddleware = FallbackGeoRedirectMiddleware


_EXEMPT_PREFIXES = (
    "/staticfiles/",
    "/static/",
    "/media/",
    "/v2/",
    "/v3/",
    "/method/v2/",
    "/captcha/",
    "/passport/",
    "/oidc/",
    "/set-lang/",
    "/reset.php/",
    "/jsi18n/",
    "/uploads/token/",
    "/sitemap-",
)

_EXEMPT_EXACT = frozenset({
    "/login.php",
    "/logout.php",
    "/register.php",
    "/2fa_attempt.php",
    "/verify_human.php",
    "/password_reset.php",
    "/password_reset_done.php",
    "/password_reset_complete.php",
    "/robots.txt",
    "/sitemap.xml",
    "/502.php",
    "/favicon.ico",
})

_STATIC_EXTENSIONS = (
    ".png", ".jpg", ".jpeg", ".gif", ".css", ".js",
    ".woff", ".woff2", ".ico", ".svg", ".map", ".ttf", ".eot",
)


def _get_or_create_ip_captcha_key(ip: str) -> str:
    from captcha.models import CaptchaStore
    from django.core.cache import cache
    from django.utils import timezone

    cache_key = f"sg:capkey:{ip}"
    try:
        existing_key = cache.get(cache_key)
    except Exception:
        existing_key = None

    if existing_key and CaptchaStore.objects.filter(
        hashkey=existing_key,
        expiration__gt=timezone.now(),
    ).exists():
        return existing_key

    new_key = CaptchaStore.generate_key()
    try:
        cache.set(cache_key, new_key, timeout=120)
    except Exception:
        pass
    return new_key


def render_gate_template(template_name: str, context_dict: dict, status: int = 403, gate_tag: str = ""):
    from django.http import HttpResponse
    from django.template import Context
    from django.template.loader import get_template

    tpl = get_template(template_name).template
    html = tpl.render(Context(context_dict))
    response = HttpResponse(html, status=status)
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    if gate_tag:
        response["X-Scraper-Gate"] = gate_tag
    return response


class ScraperGateMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        root_urlconf = getattr(settings, "ROOT_URLCONF", "")
        if root_urlconf in ("lunastore.urls_private", "lunastore.urls_api"):
            return self.get_response(request)

        path = request.path_info or "/"
        if (
            path in _EXEMPT_EXACT
            or path.startswith(_EXEMPT_PREFIXES)
            or path.endswith("/heartbeat/")
            or path.lower().endswith(_STATIC_EXTENSIONS)
        ):
            return self.get_response(request)

        from apps.user.services.scraper_gate import ScraperGateService, is_non_routable_ip

        cfg = ScraperGateService.get_config()
        if cfg.mode == "off":
            return self.get_response(request)

        ip = get_client_ip(request)
        if not ip or is_non_routable_ip(ip):
            return self.get_response(request)

        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            ScraperGateService.mark_authenticated_subnet(ip, user.pk)
            return self.get_response(request)

        decision = ScraperGateService.evaluate(request, ip=ip, cfg=cfg)
        if cfg.mode == "enforce" and decision.should_block_or_gate:
            return self._build_gate_response(request, ip=ip, decision=decision)

        response = self.get_response(request)

        # Lightweight trap signal: anonymous user hitting @login_required pages
        if getattr(response, "status_code", 200) in (301, 302):
            location = response.get("Location", "")
            if "/login.php" in location:
                ScraperGateService.record_login_redirect_trap(ip)

        return response

    def _build_gate_response(self, request, *, ip: str, decision):
        from django.middleware.csrf import get_token
        from django.urls import reverse
        from django.utils import translation
        from apps.user.models import ScraperGateEvent
        from apps.user.services import lunapassport as passport_svc

        lang = translation.get_language() or "ru"
        admin_email = getattr(settings, "ADMIN_EMAIL", "")
        next_url = request.get_full_path() or "/index.php"

        if decision.decision == ScraperGateEvent.Decision.BLOCK:
            return render_gate_template(
                "banned_ip.html",
                {
                    "LANGUAGE_CODE": lang,
                    "admin_email": admin_email or "support@example.com",
                },
                status=403,
                gate_tag="block",
            )

        csrf_val = get_token(request)
        passport_on = False
        try:
            passport_on = passport_svc.is_enabled()
        except Exception:
            pass

        if decision.decision == ScraperGateEvent.Decision.CAPTCHA:
            captcha_key = _get_or_create_ip_captcha_key(ip)
            captcha_image_url = reverse("captcha-image", kwargs={"key": captcha_key})
            return render_gate_template(
                "captcha_gate.html",
                {
                    "LANGUAGE_CODE": lang,
                    "csrf_token": csrf_val,
                    "next": next_url,
                    "captcha_key": captcha_key,
                    "captcha_image_url": captcha_image_url,
                    "lunapassport_enabled": passport_on,
                    "admin_email": admin_email,
                },
                status=403,
                gate_tag="captcha",
            )

        return render_gate_template(
            "auth_gate.html",
            {
                "LANGUAGE_CODE": lang,
                "csrf_token": csrf_val,
                "next": next_url,
                "lunapassport_enabled": passport_on,
                "admin_email": admin_email,
                "gate_subnet": decision.subnet,
                "gate_asn": decision.asn,
            },
            status=403,
            gate_tag="auth_wall",
        )
