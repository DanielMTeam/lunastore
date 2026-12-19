from datetime import timedelta
from sentry_sdk.integrations.logging import LoggingIntegration
import sentry_sdk
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from django.utils.translation import gettext_lazy as _

BASE_DIR = Path(__file__).resolve().parent.parent
dotenv_path = BASE_DIR / ".env"
load_dotenv(dotenv_path)

EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
EMAIL_HOST = os.getenv("EMAIL_HOST", "")
EMAIL_PORT = int(os.getenv("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.getenv("EMAIL_USE_TLS", "True") == "True"
EMAIL_USE_SSL = os.getenv("EMAIL_USE_SSL", "False") == "True"
EMAIL_HOST_USER = os.getenv("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.getenv("EMAIL_HOST_PASSWORD", "")
DEFAULT_FROM_EMAIL = os.getenv("DEFAULT_FROM_EMAIL", EMAIL_HOST_USER)

# sentry/glitchtip error tracking

SENTRY_ENABLED = os.getenv("SENTRY_ENABLED", "False") == "True"
SENTRY_DSN = os.getenv("SENTRY_DSN", "")
# optional PEM CA bundle for a self-signed GlitchTip/Sentry endpoint
SENTRY_CA_BUNDLE = os.getenv("SENTRY_CA_BUNDLE", "")
SENTRY_TRACES_SAMPLE_RATE = float(
    os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.2"))
SENTRY_PROFILES_SAMPLE_RATE = float(
    os.getenv("SENTRY_PROFILES_SAMPLE_RATE", "0.1"))
SENTRY_ENVIRONMENT = os.getenv("SENTRY_ENVIRONMENT", "production")

# optional clickhouse analytics (disabled by default)
ANALYTICS_ENABLED = os.getenv("ANALYTICS_ENABLED", "False") == "True"
CLICKHOUSE_HOST = os.getenv(
    "CLICKHOUSE_HOST",
    "clickhouse" if (os.path.exists("/.dockerenv") or os.getenv("DOCKER_CONTAINER")) else "127.0.0.1",
)
CLICKHOUSE_PORT = int(os.getenv("CLICKHOUSE_PORT", "8123"))
CLICKHOUSE_USER = os.getenv("CLICKHOUSE_USER", "analytics")
CLICKHOUSE_PASSWORD = os.getenv("CLICKHOUSE_PASSWORD", "")
CLICKHOUSE_DATABASE = os.getenv(
    "CLICKHOUSE_DATABASE",
    "lunastore_analytics",
)
CLICKHOUSE_SECURE = os.getenv("CLICKHOUSE_SECURE", "False") == "True"
CLICKHOUSE_CONNECT_TIMEOUT = float(os.getenv("CLICKHOUSE_CONNECT_TIMEOUT", "2.0"))
CLICKHOUSE_TIMEOUT = float(os.getenv("CLICKHOUSE_TIMEOUT", "5.0"))
ANALYTICS_CIRCUIT_BREAKER_TIMEOUT = int(os.getenv("ANALYTICS_CIRCUIT_BREAKER_TIMEOUT", "30"))
ANALYTICS_FLUSH_THRESHOLD = int(os.getenv("ANALYTICS_FLUSH_THRESHOLD", "500"))
ANALYTICS_BUFFER_MAX_SIZE = int(os.getenv("ANALYTICS_BUFFER_MAX_SIZE", "100000"))
ANALYTICS_FLUSH_BATCH_SIZE = int(os.getenv("ANALYTICS_FLUSH_BATCH_SIZE", "1000"))
ANALYTICS_FLUSH_INTERVAL = float(os.getenv("ANALYTICS_FLUSH_INTERVAL", "60.0"))

# meilisearch full-text search
MEILISEARCH_URL = os.getenv(
    "MEILISEARCH_URL",
    "http://meilisearch:7700"
    if (os.path.exists("/.dockerenv") or os.getenv("DOCKER_CONTAINER"))
    else "http://127.0.0.1:7700",
)
MEILISEARCH_MASTER_KEY = os.getenv("MEILI_MASTER_KEY", "")
MEILISEARCH_ENABLED = os.getenv("MEILISEARCH_ENABLED", "True") == "True"
MEILISEARCH_TIMEOUT = int(os.getenv("MEILISEARCH_TIMEOUT", "5"))
MEILISEARCH_TASK_TIMEOUT_MS = int(os.getenv("MEILISEARCH_TASK_TIMEOUT_MS", "300000"))

if SENTRY_ENABLED and SENTRY_DSN:
    _sentry_logging = LoggingIntegration(
        level=logging.INFO,
        event_level=logging.ERROR,
    )
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        ca_certs=SENTRY_CA_BUNDLE or None,
        traces_sample_rate=SENTRY_TRACES_SAMPLE_RATE,
        profiles_sample_rate=SENTRY_PROFILES_SAMPLE_RATE,
        send_default_pii=True,
        environment=SENTRY_ENVIRONMENT,
        release=os.getenv("VERSION", "2.1"),
        integrations=[_sentry_logging],
    )

# PLEASE, do not change this, if you don't understand what you do
VERSION = os.getenv("VERSION", "2.7")

LOCALE_PATHS = [
    BASE_DIR / "locale",
]

GEOIP_PATH = BASE_DIR / 'apps' / 'core' / 'geolocation'
GEOIP_CITY = 'geo.mmdb'
GEOIP_COUNTRY = 'geo.mmdb'
GEOIP_ASN = os.getenv("GEOIP_ASN", "asn.mmdb")
ABUSEIPDB_API_KEY = os.getenv("ABUSEIPDB_API_KEY", "")

ADMIN_URL = os.getenv("ADMIN_URL", "http://127.0.0.1:8000")

LOGIN_URL = "login.php"

# global rate limit settings
RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "False") == "True"
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "50"))
RATE_LIMIT = int(os.getenv("RATE_LIMIT", "35"))

# drf api throttle defaults (overridable live via constance)
API_THROTTLE_ENABLED = os.getenv("API_THROTTLE_ENABLED", "True") == "True"
API_THROTTLE_ANON_RATE = os.getenv("API_THROTTLE_ANON_RATE", "1000/hour")
API_THROTTLE_USER_RATE = os.getenv("API_THROTTLE_USER_RATE", "5000/hour")

# redis configuration
REDIS_HOST = os.getenv(
    "REDIS_HOST",
    "redis" if (os.path.exists("/.dockerenv") or os.getenv("DOCKER_CONTAINER")) else "127.0.0.1",
)
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_DB = int(os.getenv("REDIS_DB", "1"))
REDIS_URL = os.getenv("REDIS_URL", f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}")

# django-smart-ratelimit (ratelimit for functions)
RATELIMIT_BACKEND = os.getenv("RATELIMIT_BACKEND", "redis")
RATELIMIT_REDIS = {
    'host': REDIS_HOST,
    'port': REDIS_PORT,
    'db': REDIS_DB,
}

ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "")

LOGIN_REDIRECT_URL = "/index.php"

LOGOUT_REDIRECT_URL = "/login.php"

DEBUG = os.getenv("DEBUG", "False") == "True"

TELEGRAM_LOGGER_ENABLED = os.getenv(
    "TELEGRAM_LOGGER_ENABLED",
    "False") == "True"
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_LOG_CHAT_ID = os.getenv("TELEGRAM_LOG_CHAT_ID", "")
TELEGRAM_LOG_TOPIC_ID = os.getenv("TELEGRAM_LOG_TOPIC_ID", "")
TELEGRAM_LOG_LANGUAGE = os.getenv("TELEGRAM_LOG_LANGUAGE", "ru")
TELEGRAM_ADMIN_BASE_URL = os.getenv(
    "TELEGRAM_ADMIN_BASE_URL",
    os.getenv("SITE_URL", "https://lunastore.app"),
)
TELEGRAM_SITE_BASE_URL = os.getenv(
    "TELEGRAM_SITE_BASE_URL",
    os.getenv("SITE_URL", "https://lunastore.app"),
)

LUNASPIRE_SECRET_KEY = os.getenv("LUNASPIRE_SECRET_KEY")
LUNASPIRE_URL = os.getenv("LUNASPIRE_URL", "spire.lunastore.app")
API_URL = os.getenv("API_URL", "api.lunastore.app")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip().strip('\'"')

ADMIN_URL = os.getenv("ADMIN_URL", "admin")

CORS_ALLOW_CREDENTIALS = True

# empty cookie domain in debug/ci so localhost/testserver work
_default_cookie_domain = "" if DEBUG else ".lunastore.app"
SESSION_COOKIE_DOMAIN = os.getenv(
    "SESSION_COOKIE_DOMAIN",
    _default_cookie_domain) or None
CSRF_COOKIE_DOMAIN = os.getenv(
    "CSRF_COOKIE_DOMAIN",
    _default_cookie_domain) or None

LUNASPIRE_URL_WITHOUT_PROTO = os.getenv(
    "LUNASPIRE_URL_WITHOUT_PROTO", "spire.lunastore.app"
)

# semicolon-separated lists: drop empty segments (corsheaders rejects "")
CORS_ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(";")
    if o.strip()
]

if not DEBUG:
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False
    CORS_ALLOW_ALL_ORIGINS = False
    SESSION_COOKIE_SAMESITE = None
    SESSION_COOKIE_HTTPONLY = True
    CSRF_COOKIE_HTTPONLY = True
else:
    CORS_ALLOW_ALL_ORIGINS = False

SECRET_KEY = os.getenv("SECRET_KEY")

ALLOWED_HOSTS = [host.strip() for host in os.getenv(
    "ALLOWED_HOSTS", "").split(";") if host.strip()]

# cidr/ip list of reverse proxies allowed to set client ip headers
TRUSTED_PROXIES = [
    p.strip() for p in os.getenv("TRUSTED_PROXIES", "").split(";") if p.strip()
]

CSRF_TRUSTED_ORIGINS = [
    c.strip() for c in os.getenv(
        "CSRF_TRUSTED_ORIGINS",
        "").split(";") if c.strip()]

# MOTD List of site (you can see that in the header)
MOTD_LIST = [
    msg.strip() for msg in os.getenv("MOTD_LIST", "").split(";") if msg.strip()
]

STATIC_ROOT = BASE_DIR / "static"

ENABLE_DRM = os.getenv("ENABLE_DRM", "False")

# Application definition

FORM_RENDERER = 'django.forms.renderers.TemplatesSetting'

INSTALLED_APPS = [
    "django.forms",
    "modeltranslation",
    "django.contrib.auth",
    "mozilla_django_oidc",  # openid
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.sitemaps",
    "apps.marketplace.apps.MarketplaceConfig",
    "apps.user.apps.UserConfig",
    "apps.core.apps.CoreConfig",
    "apps.terms.apps.TermsConfig",
    "apps.analytics.apps.AnalyticsConfig",
    "captcha",
    "constance",
    "lunastore.admin_config.LunaAdminConfig",
    "django_cleanup.apps.CleanupConfig",
    "django.contrib.postgres",
    "rest_framework",
    "apps.api.apps.APIConfig",
    "drf_spectacular",
    "corsheaders",
    "django_extensions",
    'django_user_agents',
    'django_tasks_redis',
    'rest_framework_simplejwt',
    'rest_framework_simplejwt.token_blacklist',
]

REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "apps.api.handlers.luna_exception_handler",
    "DEFAULT_RENDERER_CLASSES": (
        "rest_framework.renderers.JSONRenderer",
        # 'rest_framework.renderers.BrowsableAPIRenderer',
    ),
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.api.authentication.CustomJWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "apps.api.throttling.ScraperGateAPIThrottle",
        "apps.api.throttling.RealIPAnonRateThrottle",
        "apps.api.throttling.RealIPUserRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": API_THROTTLE_ANON_RATE,
        "user": API_THROTTLE_USER_RATE,
        "review_write_user": "60/hour",
        "review_write_ip": "120/hour",
    },
}


SIMPLE_JWT = {
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=24),
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),
    'ROTATE_REFRESH_TOKENS': True,
    'BLACKLIST_AFTER_ROTATION': True,
    'AUTH_HEADER_TYPES': ('Bearer', 'Token'),
}

SPECTACULAR_SETTINGS = {
    "TITLE": "LunaStore API",
    "DESCRIPTION": "API Documentation for LunaStore",
    "VERSION": VERSION,
    "SERVE_INCLUDE_SCHEMA": False,
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "apps.api.schema.document_v3_problems",
    ],
}


# tasks configuration
TASKS_BACKEND = os.getenv(
    "TASKS_BACKEND",
    "immediate" if ("test" in sys.argv) else "redis",
)

if TASKS_BACKEND == "immediate" or "test" in sys.argv:
    TASKS = {
        "default": {
            "BACKEND": "django.tasks.backends.immediate.ImmediateBackend",
        }
    }
else:
    TASKS = {
        "default": {
            "BACKEND": "django_tasks_redis.RedisTaskBackend",
            "OPTIONS": {
                "REDIS_URL": REDIS_URL,
                "REDIS_KEY_PREFIX": "lunastore_tasks",
                "REDIS_CONSUMER_GROUP": "lunastore_workers",
            },
        }
    }

if 'test' in sys.argv:
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'unique-snowflake',
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": REDIS_URL,
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
                "IGNORE_EXCEPTIONS": True,
            }
        }
    }


# django-constance configuration
# backend: Redis (same instance as cache)
CONSTANCE_BACKEND = "constance.backends.redisd.RedisBackend"
CONSTANCE_REDIS_CONNECTION = REDIS_URL

CONSTANCE_ADDITIONAL_FIELDS = {
    "textarea": [
        "django.forms.CharField",
        {
            "widget": "django.forms.Textarea",
            "required": False,
        },
    ],
    "telegram_log_language": [
        "django.forms.ChoiceField",
        {
            "widget": "django.forms.Select",
            "choices": (
                ("ru", "Русский (ru)"),
                ("en", "English (en)"),
            ),
        },
    ],
    "scraper_gate_mode": [
        "django.forms.ChoiceField",
        {
            "widget": "django.forms.Select",
            "choices": (
                ("off", "Выключено (off)"),
                ("shadow", "Только наблюдение (shadow)"),
                ("enforce", "Активная защита (enforce)"),
            ),
        },
    ],
}

# all values from .env with os.getenv() defaults
CONSTANCE_CONFIG = {
    # -- django core --
    "VERSION": (
        os.getenv("VERSION", "2.1"),
        "Версия приложения",
        str,
    ),
    "DEBUG": (
        os.getenv("DEBUG", "False") == "True",
        "Режим отладки (требует перезагрузки)",
        bool,
    ),
    "ADMIN_URL": (
        os.getenv("ADMIN_URL", "admin"),
        "URL-префикс админ-панели (требует перезагрузки)",
        str,
    ),
    "ADMIN_EMAIL": (
        os.getenv("ADMIN_EMAIL", ""),
        "Email администратора",
        str,
    ),
    # -- hosts and origins (require restart) --
    "ALLOWED_HOSTS": (
        os.getenv("ALLOWED_HOSTS", ""),
        "Разрешённые хосты через ; (требует перезагрузки)",
        "textarea",
    ),
    "CORS_ALLOWED_ORIGINS": (
        os.getenv("CORS_ALLOWED_ORIGINS", ""),
        "CORS-источники через ; (требует перезагрузки)",
        "textarea",
    ),
    "CSRF_TRUSTED_ORIGINS": (
        os.getenv("CSRF_TRUSTED_ORIGINS", ""),
        "CSRF trusted origins через ; (требует перезагрузки)",
        "textarea",
    ),
    "SESSION_COOKIE_DOMAIN": (
        os.getenv("SESSION_COOKIE_DOMAIN", ".lunastore.app"),
        "Домен session cookie (требует перезагрузки)",
        str,
    ),
    "CSRF_COOKIE_DOMAIN": (
        os.getenv("CSRF_COOKIE_DOMAIN", ".lunastore.app"),
        "Домен CSRF cookie (требует перезагрузки)",
        str,
    ),
    # -- database (require restart) --
    "DB_NAME": (
        os.getenv("DB_NAME", ""),
        "Имя базы данных (требует перезагрузки)",
        str,
    ),
    "DB_USER": (
        os.getenv("DB_USER", "postgres"),
        "Пользователь БД (требует перезагрузки)",
        str,
    ),
    "DB_HOST": (
        os.getenv("DB_HOST", "db"),
        "Хост БД (требует перезагрузки)",
        str,
    ),
    "DB_PORT": (
        os.getenv("DB_PORT", "5432"),
        "Порт БД (требует перезагрузки)",
        str,
    ),
    # -- openid (require restart) --
    "OIDC_CLIENT_ID": (
        os.getenv("OIDC_CLIENT_ID", ""),
        "OpenID Client ID (требует перезагрузки)",
        str,
    ),
    "OIDC_ENDPOINT": (
        os.getenv("OIDC_ENDPOINT", ""),
        "OpenID Authorization Endpoint (требует перезагрузки)",
        str,
    ),
    "OIDC_TOKEN_ENDPOINT": (
        os.getenv("OIDC_TOKEN_ENDPOINT", ""),
        "OpenID Token Endpoint (требует перезагрузки)",
        str,
    ),
    "OIDC_USER_ENDPOINT": (
        os.getenv("OIDC_USER_ENDPOINT", ""),
        "OpenID User Endpoint (требует перезагрузки)",
        str,
    ),
    "LOGIN_REDIRECT_URL": (
        os.getenv("LOGIN_REDIRECT_URL", "/index.php"),
        "URL редиректа после логина (требует перезагрузки)",
        str,
    ),
    "LOGOUT_REDIRECT_URL": (
        os.getenv("LOGOUT_REDIRECT_URL", "/login.php"),
        "URL редиректа после выхода (требует перезагрузки)",
        str,
    ),
    "OIDC_SIGN_ALGO": (
        os.getenv("OIDC_SIGN_ALGO", "RS256"),
        "OpenID алгоритм подписи (требует перезагрузки)",
        str,
    ),
    "OIDC_JWKS_ENDPOINT": (
        os.getenv("OIDC_JWKS_ENDPOINT", ""),
        "OpenID JWKS Endpoint (требует перезагрузки)",
        str,
    ),
    "OIDC_VERIFY_SSL": (
        os.getenv("OIDC_VERIFY_SSL", "True"),
        "Проверка TLS-сертификата OpenID-провайдера: True/False или путь к PEM CA bundle (требует перезагрузки)",
        str,
    ),
    # -- media --
    "EXTERNAL_MEDIA_URL": (
        os.getenv("EXTERNAL_MEDIA_URL", "/media/"),
        "Внешний URL для медиа (требует перезагрузки)",
        str,
    ),
    # -- lunaspire --
    "LUNASPIRE_URL": (
        os.getenv("LUNASPIRE_URL", "spire.lunastore.app"),
        "URL LunaSpire (требует перезагрузки)",
        str,
    ),
    "LUNASPIRE_URL_WITHOUT_PROTO": (
        os.getenv("LUNASPIRE_URL_WITHOUT_PROTO", "spire.lunastore.app"),
        "URL LunaSpire без протокола (требует перезагрузки)",
        str,
    ),
    "API_URL": (
        os.getenv("API_URL", "api.lunastore.app"),
        "URL API (требует перезагрузки)",
        str,
    ),
    # -- bcrypt --
    "BCRYPT_ROUNDS": (
        int(os.getenv("BCRYPT_ROUNDS", "12")),
        "Кол-во раундов bcrypt",
        int,
    ),
    # -- registration --
    "REGISTRATION_IS_ENABLED": (
        os.getenv("REGISTRATION_IS_ENABLED", "True") == "True",
        "Включить/выключить регистрацию пользователей",
        bool,
    ),
    "DEVELOPER_REGISTRATION_IS_ENABLED": (
        os.getenv("DEVELOPER_REGISTRATION_IS_ENABLED", "True") == "True",
        "Включить/выключить заявки на статус разработчика",
        bool,
    ),
    # -- invites --
    "INVITES_ON_REGISTER": (
        os.getenv("INVITES_ON_REGISTER", "False") == "True",
        "Регистрация только по инвайтам",
        bool,
    ),
    "MAX_INVITE_USES_COUNT": (
        int(os.getenv("MAX_INVITE_USES_COUNT", "3")),
        "Макс. кол-во использований инвайта за период",
        int,
    ),
    "MAX_INVITE_DAYS_LIMIT": (
        int(os.getenv("MAX_INVITE_DAYS_LIMIT", "7")),
        "Период ограничения инвайтов (дней)",
        int,
    ),
    # -- content --
    "ENABLE_DRM": (
        os.getenv("ENABLE_DRM", "False") == "True",
        "Включить DRM-защиту",
        bool,
    ),
    "MOTD_LIST": (
        os.getenv("MOTD_LIST", "Windows XP Professional"),
        "Список MOTD для шапки сайта (через ;)",
        "textarea",
    ),
    "SCREENSHOT_COUNT": (
        int(os.getenv("SCREENSHOT_COUNT", "5")),
        "Кол-во скриншотов на приложение",
        int,
    ),
    "HOME_EDITOR_CHOICE_CATEGORY_ID": (
        int(os.getenv("HOME_EDITOR_CHOICE_CATEGORY_ID", "0")),
        "ID категории для блока «Выбор редакции» на главной (0 = скрыть)",
        int,
    ),
    "HOME_APP_OF_THE_DAY_ID": (
        int(os.getenv("HOME_APP_OF_THE_DAY_ID", "0")),
        "ID приложения дня (0 = автоматически по аналитике)",
        int,
    ),
    # -- rate limiting --
    "RATE_LIMIT_ENABLED": (
        os.getenv("RATE_LIMIT_ENABLED", "False") == "True",
        "Включить глобальный rate-limit",
        bool,
    ),
    "RATE_LIMIT_WINDOW": (
        int(os.getenv("RATE_LIMIT_WINDOW", "50")),
        "Кол-во запросов в окне rate-limit",
        int,
    ),
    "RATE_LIMIT": (
        int(os.getenv("RATE_LIMIT", "35")),
        "Время окна rate-limit (секунды)",
        int,
    ),
    "NOSPAM_ENABLED": (
        os.getenv("NOSPAM_ENABLED", "False") == "True",
        "Включить noSpam слой",
        bool,
    ),
    "NOSPAM_FAIL_MODE": (
        os.getenv("NOSPAM_FAIL_MODE", "allow"),
        "Поведение при ошибке noSpam: allow|deny|log",
        str,
    ),
    "NOSPAM_CACHE_TTL": (
        int(os.getenv("NOSPAM_CACHE_TTL", "300")),
        "TTL кэша правил noSpam (сек)",
        int,
    ),
    "NOSPAM_SHIELD_ENABLED": (
        os.getenv("NOSPAM_SHIELD_ENABLED", "True") == "True",
        "Включить anti-raider shield mode",
        bool,
    ),
    "NOSPAM_SHIELD_REG_PER_MIN": (
        int(os.getenv("NOSPAM_SHIELD_REG_PER_MIN", "20")),
        "Порог shield: действий с одного IP в минуту",
        int,
    ),
    "NOSPAM_SHIELD_DOMAIN_PER_MIN": (
        int(os.getenv("NOSPAM_SHIELD_DOMAIN_PER_MIN", "30")),
        "Порог shield: действий по домену email в минуту",
        int,
    ),
    "NOSPAM_SHIELD_UA_PER_MIN": (
        int(os.getenv("NOSPAM_SHIELD_UA_PER_MIN", "40")),
        "Порог shield: повторяемость user-agent в минуту",
        int,
    ),
    "NOSPAM_SHIELD_BLOCK_MINUTES": (
        int(os.getenv("NOSPAM_SHIELD_BLOCK_MINUTES", "15")),
        "Длительность shield-блокировки (мин)",
        int,
    ),
    "API_THROTTLE_ENABLED": (
        os.getenv("API_THROTTLE_ENABLED", "True") == "True",
        "Включить DRF throttle для API",
        bool,
    ),
    "API_THROTTLE_ANON_RATE": (
        os.getenv("API_THROTTLE_ANON_RATE", "1000/hour"),
        "Лимит анонимных API-запросов (формат: 1000/hour)",
        str,
    ),
    "API_THROTTLE_USER_RATE": (
        os.getenv("API_THROTTLE_USER_RATE", "5000/hour"),
        "Лимит авторизованных API-запросов (формат: 5000/hour)",
        str,
    ),
    # -- gdpr --
    "RETENTION_ACTIVITY_LOG_DAYS": (
        int(os.getenv("RETENTION_ACTIVITY_LOG_DAYS", "0")),
        "Хранение лога активности (дней, 0 = бессрочно)",
        int,
    ),
    # -- telegram logger --
    "TELEGRAM_LOGGER_ENABLED": (
        os.getenv("TELEGRAM_LOGGER_ENABLED", "False") == "True",
        "Включить Telegram-логгер",
        bool,
    ),
    "TELEGRAM_LOG_LANGUAGE": (
        os.getenv("TELEGRAM_LOG_LANGUAGE", "ru"),
        "Язык сообщений Telegram-логгера (ru / en)",
        "telegram_log_language",
    ),
    "TELEGRAM_ADMIN_BASE_URL": (
        os.getenv(
            "TELEGRAM_ADMIN_BASE_URL",
            os.getenv("SITE_URL", "https://lunastore.app"),
        ),
        "Базовый URL сайта/админки для ссылок в Telegram (например, https://lunastore.app)",
        str,
    ),
    "TELEGRAM_LOG_CHAT_ID": (
        os.getenv("TELEGRAM_LOG_CHAT_ID", ""),
        "Chat ID для логов",
        str,
    ),
    "TELEGRAM_LOG_TOPIC_ID": (
        os.getenv("TELEGRAM_LOG_TOPIC_ID", ""),
        "Topic ID для логов (для супергрупп с топиками)",
        str,
    ),
    "LOG_MODERATOR_LOGINS": (
        os.getenv("LOG_MODERATOR_LOGINS", "True") == "True",
        "Логировать вход модераторов/админов в журнал админки",
        bool,
    ),
    "TELEGRAM_NOTIFY_MODERATOR_LOGINS": (
        os.getenv("TELEGRAM_NOTIFY_MODERATOR_LOGINS", "False") == "True",
        "Отправлять в Telegram входы и неудачные попытки входа персонала",
        bool,
    ),
    "TELEGRAM_NOTIFY_MODERATION": (
        os.getenv("TELEGRAM_NOTIFY_MODERATION", "True") == "True",
        "Отправлять в Telegram заявки на модерацию, одобрения и отклонения",
        bool,
    ),
    "TELEGRAM_NOTIFY_REPORTS": (
        os.getenv("TELEGRAM_NOTIFY_REPORTS", "True") == "True",
        "Отправлять в Telegram жалобы на приложения и сообщения о проблемах",
        bool,
    ),
    "TELEGRAM_NOTIFY_REVIEWS": (
        os.getenv("TELEGRAM_NOTIFY_REVIEWS", "True") == "True",
        "Отправлять в Telegram события по отзывам и ИИ-модерации",
        bool,
    ),
    "TELEGRAM_NOTIFY_SECURITY": (
        os.getenv("TELEGRAM_NOTIFY_SECURITY", "True") == "True",
        "Отправлять в Telegram события безопасности (баны, 2FA, вход под аккаунтом, noSpam, права доступа)",
        bool,
    ),
    "TELEGRAM_NOTIFY_ADMIN_ACTIONS": (
        os.getenv("TELEGRAM_NOTIFY_ADMIN_ACTIONS", "True") == "True",
        "Отправлять в Telegram прочие действия в админке и операции с корзиной",
        bool,
    ),
    "TELEGRAM_NOTIFY_SYSTEM": (
        os.getenv("TELEGRAM_NOTIFY_SYSTEM", "True") == "True",
        "Отправлять в Telegram системные события (изменения настроек, рассылки)",
        bool,
    ),
    "TELEGRAM_NOTIFY_REGISTRATIONS": (
        os.getenv("TELEGRAM_NOTIFY_REGISTRATIONS", "False") == "True",
        "Отправлять в Telegram уведомления о новых регистрациях пользователей",
        bool,
    ),
    # -- sentry/glitchtip --
    "SENTRY_ENABLED": (
        os.getenv("SENTRY_ENABLED", "False") == "True",
        "Включить Sentry/GlitchTip (требует перезагрузки)",
        bool,
    ),
    "SENTRY_CA_BUNDLE": (
        os.getenv("SENTRY_CA_BUNDLE", ""),
        "Путь к PEM-сертификату GlitchTip/Sentry при самоподписанном сертификате (требует перезагрузки)",
        str,
    ),
    "SENTRY_TRACES_SAMPLE_RATE": (
        float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0.2")),
        "Sentry traces sample rate (требует перезагрузки)",
        float,
    ),
    "SENTRY_PROFILES_SAMPLE_RATE": (
        float(os.getenv("SENTRY_PROFILES_SAMPLE_RATE", "0.1")),
        "Sentry profiles sample rate (требует перезагрузки)",
        float,
    ),
    "SENTRY_ENVIRONMENT": (
        os.getenv("SENTRY_ENVIRONMENT", "production"),
        "Sentry environment tag (требует перезагрузки)",
        str,
    ),
    # -- clickhouse analytics --
    "ANALYTICS_ENABLED": (
        os.getenv("ANALYTICS_ENABLED", "False") == "True",
        "Включить ClickHouse-аналитику",
        bool,
    ),
    "ANALYTICS_CIRCUIT_BREAKER_TIMEOUT": (
        int(os.getenv("ANALYTICS_CIRCUIT_BREAKER_TIMEOUT", "30")),
        "Таймаут размыкания Circuit Breaker для ClickHouse в сек (при сбоях)",
        int,
    ),
    "ANALYTICS_FLUSH_THRESHOLD": (
        int(os.getenv("ANALYTICS_FLUSH_THRESHOLD", "500")),
        "Порог размера буфера в Redis для немедленного вызова сброса",
        int,
    ),
    "ANALYTICS_BUFFER_MAX_SIZE": (
        int(os.getenv("ANALYTICS_BUFFER_MAX_SIZE", "100000")),
        "Максимальный размер буфера в Redis перед удалением старых записей",
        int,
    ),
    "ANALYTICS_FLUSH_BATCH_SIZE": (
        int(os.getenv("ANALYTICS_FLUSH_BATCH_SIZE", "1000")),
        "Размер пачки при сбросе буфера в ClickHouse",
        int,
    ),
    "ANALYTICS_FLUSH_INTERVAL": (
        float(os.getenv("ANALYTICS_FLUSH_INTERVAL", "60.0")),
        "Интервал периодического сброса аналитики в воркере (сек)",
        float,
    ),
    # -- email (require restart) --
    "EMAIL_HOST": (
        os.getenv("EMAIL_HOST", ""),
        "SMTP хост (требует перезагрузки)",
        str,
    ),
    "EMAIL_PORT": (
        int(os.getenv("EMAIL_PORT", "587")),
        "SMTP порт (требует перезагрузки)",
        int,
    ),
    "EMAIL_USE_TLS": (
        os.getenv("EMAIL_USE_TLS", "True") == "True",
        "Использовать TLS для SMTP (требует перезагрузки)",
        bool,
    ),
    "EMAIL_USE_SSL": (
        os.getenv("EMAIL_USE_SSL", "False") == "True",
        "Использовать SSL для SMTP (требует перезагрузки)",
        bool,
    ),
    "EMAIL_HOST_USER": (
        os.getenv("EMAIL_HOST_USER", ""),
        "SMTP пользователь (требует перезагрузки)",
        str,
    ),
    "DEFAULT_FROM_EMAIL": (
        os.getenv("DEFAULT_FROM_EMAIL", ""),
        "Email отправителя по умолчанию (требует перезагрузки)",
        str,
    ),
    "GEO_DOMAIN_PROXY_ENABLED": (
        os.getenv("GEO_DOMAIN_PROXY_ENABLED", "True") == "True",
        "Включить переопределения доменов (Geo Proxy)",
        bool,
    ),
    "GEO_DOMAIN_OVERRIDES": (
        '{\n  "RU": {\n    "BASE_URL": "ru.lunastore.app",\n    "API_URL": "api.ru.lunastore.app",\n    "SPIRE_URL": "spire.ru.lunastore.app"\n  }\n}',
        "Переопределения доменов по странам (JSON)",
        "textarea",
    ),
    "GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS": (
        os.getenv("GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS", "False") == "True",
        "Выполнять редиректы в Python (только для standalone/self-host без Nginx/Cloudflare)",
        bool,
    ),
    "ENABLE_DISTRIBUTION_PROXY": (
        os.getenv("ENABLE_DISTRIBUTION_PROXY", "False") == "True",
        "Проксировать внешние ссылки скачивания (дистрибуции) через Nginx (X-Accel-Redirect)",
        bool,
    ),
    "ALLOW_MODERATOR_LOGIN_AS_USER": (
        os.getenv("ALLOW_MODERATOR_LOGIN_AS_USER", "False") == "True",
        "Разрешить модераторам входить от имени пользователей без статуса сотрудника или суперпользователя",
        bool,
    ),
    # -- LunaPassport OAuth (runtime) --
    "LUNAPASSPORT_ENABLED": (
        os.getenv("LUNAPASSPORT_ENABLED", "False") == "True",
        "Включить вход и привязку через LunaPassport OAuth2",
        bool,
    ),
    "LUNAPASSPORT_BASE_URL": (
        os.getenv("LUNAPASSPORT_BASE_URL", ""),
        "Базовый URL LunaPassport (только http/https, без userinfo; env перекрывает Constance)",
        str,
    ),
    "LUNAPASSPORT_CLIENT_ID": (
        os.getenv("LUNAPASSPORT_CLIENT_ID", ""),
        "OAuth client_id приложения LunaPassport (env перекрывает Constance)",
        str,
    ),
    "LUNAPASSPORT_REDIRECT_URI": (
        os.getenv("LUNAPASSPORT_REDIRECT_URI", ""),
        "Точный redirect_uri (байт в байт), зарегистрированный в /partners",
        str,
    ),
    "LUNAPASSPORT_AUTO_REGISTER": (
        os.getenv("LUNAPASSPORT_AUTO_REGISTER", "False") == "True",
        "Создавать аккаунт LunaStore при первом входе через Passport (если регистрация включена)",
        bool,
    ),
    "LUNAPASSPORT_VERIFY_SSL": (
        os.getenv("LUNAPASSPORT_VERIFY_SSL", "True") == "True",
        "Проверять TLS-сертификат LunaPassport (False — только для доверенного самоподписанного)",
        bool,
    ),
    "LUNAPASSPORT_CA_BUNDLE": (
        os.getenv("LUNAPASSPORT_CA_BUNDLE", ""),
        "Путь к PEM-сертификату/CA LunaPassport (приоритетнее VERIFY_SSL; от корня проекта или абсолютный)",
        str,
    ),
    "STATIC_HASHING": (
        os.getenv("STATIC_HASHING", str(not DEBUG)) == "True",
        "Использовать хеширование для статики (требует перезагрузки)",
        bool,
    ),
    # -- AI Moderation (OpenRouter) --
    "AI_MODERATION_ENABLED": (
        os.getenv("AI_MODERATION_ENABLED", "True") == "True",
        "Включить автоматическую ИИ-модерацию отзывов",
        bool,
    ),
    "AI_MODERATION_MODEL": (
        os.getenv("AI_MODERATION_MODEL", "typesafe/jev-router"),
        "Основная модель ИИ в OpenRouter (по умолчанию Jev Router)",
        str,
    ),
    "AI_MODERATION_FALLBACK_MODEL": (
        os.getenv("AI_MODERATION_FALLBACK_MODEL", "deepseek/deepseek-v4.1-flash"),
        "Резервная модель ИИ в OpenRouter",
        str,
    ),
    "AI_MODERATION_REJECT_THRESHOLD": (
        float(os.getenv("AI_MODERATION_REJECT_THRESHOLD", "0.80")),
        "Порог автоотклонения (индекс >= X)",
        float,
    ),
    "AI_MODERATION_APPROVE_THRESHOLD": (
        float(os.getenv("AI_MODERATION_APPROVE_THRESHOLD", "0.30")),
        "Порог автоодобрения (индекс <= X)",
        float,
    ),
    "AI_MODERATION_TIMEOUT": (
        float(os.getenv("AI_MODERATION_TIMEOUT", "3.5")),
        "Таймаут синхронного fast-path (в секундах)",
        float,
    ),
    "AI_MODERATION_FAST_PATH": (
        os.getenv("AI_MODERATION_FAST_PATH", "True") == "True",
        "Синхронный быстрый ответ (fast-path до таймаута)",
        bool,
    ),
    "AI_MODERATION_STOP_WORDS": (
        os.getenv("AI_MODERATION_STOP_WORDS", ""),
        "Запрещённые фразы и стоп-слова (по одной на строку или через запятую; мгновенный отказ без расхода токенов)",
        "textarea",
    ),
    "AI_MODERATION_CUSTOM_INSTRUCTIONS": (
        os.getenv("AI_MODERATION_CUSTOM_INSTRUCTIONS", ""),
        "Дополнительные инструкции для ИИ (политика, экстремистские кричалки, контекст модерации)",
        "textarea",
    ),
    # -- anti-scraper scoring & auth-wall --
    "SCRAPER_GATE_MODE": (
        os.getenv("SCRAPER_GATE_MODE", "off"),
        "Режим защиты от скрапинга: off / shadow (наблюдение) / enforce (блокировка)",
        "scraper_gate_mode",
    ),
    "SCRAPER_GATE_CAPTCHA_THRESHOLD": (
        int(os.getenv("SCRAPER_GATE_CAPTCHA_THRESHOLD", "50")),
        "Порог подозрительности (%) для показа капчи анонимам",
        int,
    ),
    "SCRAPER_GATE_AUTH_THRESHOLD": (
        int(os.getenv("SCRAPER_GATE_AUTH_THRESHOLD", "70")),
        "Порог подозрительности (%) для обязательной авторизации без капчи",
        int,
    ),
    "SCRAPER_GATE_CAPTCHA_PASS_MINUTES": (
        int(os.getenv("SCRAPER_GATE_CAPTCHA_PASS_MINUTES", "10")),
        "Срок действия пройденной капчи в минутах (0 = требовать на каждый запрос)",
        int,
    ),
    "SCRAPER_GATE_ASN_HOSTING_ENABLED": (
        os.getenv("SCRAPER_GATE_ASN_HOSTING_ENABLED", "True") == "True",
        "Начислять баллы подозрительности за Hosting/Datacenter ASN",
        bool,
    ),
    "SCRAPER_GATE_ASN_HOSTING_SCORE": (
        int(os.getenv("SCRAPER_GATE_ASN_HOSTING_SCORE", "30")),
        "Баллы подозрительности за Hosting/Datacenter ASN",
        int,
    ),
    "SCRAPER_GATE_ASN_KEYWORD_HEURISTIC": (
        os.getenv("SCRAPER_GATE_ASN_KEYWORD_HEURISTIC", "True") == "True",
        "Определять хостинг-ASN также по ключевым словам в названии организации",
        bool,
    ),
    "SCRAPER_GATE_BEHAVIORAL_ENABLED": (
        os.getenv("SCRAPER_GATE_BEHAVIORAL_ENABLED", "True") == "True",
        "Включить поведенческий скоринг по IP и подсетям (/24, /48)",
        bool,
    ),
    "SCRAPER_GATE_VERIFY_SEARCH_BOTS": (
        os.getenv("SCRAPER_GATE_VERIFY_SEARCH_BOTS", "True") == "True",
        "Пропускать верифицированных поисковых ботов (Google/Yandex/Bing по rDNS+fDNS)",
        bool,
    ),
    "SCRAPER_GATE_API_ENABLED": (
        os.getenv("SCRAPER_GATE_API_ENABLED", "False") == "True",
        "Применять скоринг-гейт к анонимным API-запросам (/v2/, /v3/)",
        bool,
    ),
    "SCRAPER_GATE_ABUSEIPDB_ENABLED": (
        os.getenv("SCRAPER_GATE_ABUSEIPDB_ENABLED", "False") == "True",
        "Включить асинхронную проверку подозрительных IP через AbuseIPDB",
        bool,
    ),
    "ABUSEIPDB_API_KEY": (
        os.getenv("ABUSEIPDB_API_KEY", ""),
        "API-ключ AbuseIPDB v2",
        str,
    ),
    "SCRAPER_GATE_ABUSEIPDB_DAILY_LIMIT": (
        int(os.getenv("SCRAPER_GATE_ABUSEIPDB_DAILY_LIMIT", "800")),
        "Дневной лимит запросов к AbuseIPDB API",
        int,
    ),
    "SCRAPER_GATE_IP_WINDOW_SEC": (
        int(os.getenv("SCRAPER_GATE_IP_WINDOW_SEC", "300")),
        "Окно подсчёта уникальных URL с одного IP (сек)",
        int,
    ),
    "SCRAPER_GATE_IP_BURST_WINDOW_SEC": (
        int(os.getenv("SCRAPER_GATE_IP_BURST_WINDOW_SEC", "30")),
        "Короткое окно всплеска запросов с одного IP (сек)",
        int,
    ),
    "SCRAPER_GATE_IP_BURST_WARN": (
        int(os.getenv("SCRAPER_GATE_IP_BURST_WARN", "20")),
        "Порог всплеска запросов (+25 к подозрительности)",
        int,
    ),
    "SCRAPER_GATE_IP_BURST_HIGH": (
        int(os.getenv("SCRAPER_GATE_IP_BURST_HIGH", "40")),
        "Высокий порог всплеска запросов (+45 к подозрительности)",
        int,
    ),
    "SCRAPER_GATE_SEARCH_WINDOW_SEC": (
        int(os.getenv("SCRAPER_GATE_SEARCH_WINDOW_SEC", "120")),
        "Окно подсчёта поисковых запросов (сек)",
        int,
    ),
    "SCRAPER_GATE_SEARCH_WARN": (
        int(os.getenv("SCRAPER_GATE_SEARCH_WARN", "12")),
        "Порог частых поисковых запросов (+25 к подозрительности)",
        int,
    ),
    "SCRAPER_GATE_SEARCH_HIGH": (
        int(os.getenv("SCRAPER_GATE_SEARCH_HIGH", "25")),
        "Высокий порог поисковых запросов (+45 к подозрительности)",
        int,
    ),
    "SCRAPER_GATE_IP_UNIQUE_URLS_WARN": (
        int(os.getenv("SCRAPER_GATE_IP_UNIQUE_URLS_WARN", "25")),
        "Порог уникальных URL каталога с одного IP (+25 к подозрительности)",
        int,
    ),
    "SCRAPER_GATE_IP_UNIQUE_URLS_HIGH": (
        int(os.getenv("SCRAPER_GATE_IP_UNIQUE_URLS_HIGH", "45")),
        "Высокий порог уникальных URL каталога с одного IP (+45 к подозрительности)",
        int,
    ),
    "SCRAPER_GATE_IP_TTL_MINUTES": (
        int(os.getenv("SCRAPER_GATE_IP_TTL_MINUTES", "360")),
        "TTL авто-гейта для отдельного IP (мин)",
        int,
    ),
    "SCRAPER_GATE_SUBNET_WINDOW_SEC": (
        int(os.getenv("SCRAPER_GATE_SUBNET_WINDOW_SEC", "600")),
        "Окно агрегации подсети /24 (/48) (сек)",
        int,
    ),
    "SCRAPER_GATE_SUBNET_MIN_IPS": (
        int(os.getenv("SCRAPER_GATE_SUBNET_MIN_IPS", "4")),
        "Мин. число разных анонимных IP в подсети для эскалации",
        int,
    ),
    "SCRAPER_GATE_SUBNET_MAX_UNIQUE_URLS": (
        int(os.getenv("SCRAPER_GATE_SUBNET_MAX_UNIQUE_URLS", "40")),
        "Порог уникальных URL по подсети",
        int,
    ),
    "SCRAPER_GATE_SUBNET_MAX_REQS": (
        int(os.getenv("SCRAPER_GATE_SUBNET_MAX_REQS", "80")),
        "Порог общего числа запросов по подсети",
        int,
    ),
    "SCRAPER_GATE_SUBNET_CGNAT_AUTH_USERS": (
        int(os.getenv("SCRAPER_GATE_SUBNET_CGNAT_AUTH_USERS", "3")),
        "CGNAT-демпфер: не автоблокировать подсеть, если в ней за час было >= N авторизованных юзеров",
        int,
    ),
    "SCRAPER_GATE_SUBNET_SCORE": (
        int(os.getenv("SCRAPER_GATE_SUBNET_SCORE", "40")),
        "Баллы подозрительности за аномальную подсеть",
        int,
    ),
    "SCRAPER_GATE_SUBNET_TTL_MINUTES": (
        int(os.getenv("SCRAPER_GATE_SUBNET_TTL_MINUTES", "720")),
        "TTL авто-гейта для подсети /24 (/48) (мин)",
        int,
    ),
    "SCRAPER_GATE_CUSTOM_HOSTING_ASNS": (
        os.getenv("SCRAPER_GATE_CUSTOM_HOSTING_ASNS", ""),
        "Дополнительные Hosting ASN (через запятую или с новой строки, например AS45102)",
        "textarea",
    ),
    "SCRAPER_GATE_ALLOWED_ASNS": (
        os.getenv("SCRAPER_GATE_ALLOWED_ASNS", ""),
        "Белый список ASN (не считать хостингом, через запятую или с новой строки)",
        "textarea",
    ),
}

CONSTANCE_CONFIG_FIELDSETS = {
    "Регистрация": {
        "fields": [
            "REGISTRATION_IS_ENABLED",
            "DEVELOPER_REGISTRATION_IS_ENABLED",
        ],
        "collapse": True,
    },
    "LunaPassport OAuth": {
        "fields": [
            "LUNAPASSPORT_ENABLED",
            "LUNAPASSPORT_BASE_URL",
            "LUNAPASSPORT_CLIENT_ID",
            "LUNAPASSPORT_REDIRECT_URI",
            "LUNAPASSPORT_AUTO_REGISTER",
            "LUNAPASSPORT_VERIFY_SSL",
            "LUNAPASSPORT_CA_BUNDLE",
        ],
        "collapse": True,
    },
    "Инвайты": {
        "fields": [
            "INVITES_ON_REGISTER",
            "MAX_INVITE_USES_COUNT",
            "MAX_INVITE_DAYS_LIMIT",
        ],
        "collapse": True,
    },
    "Контент и внешний вид": {
        "fields": [
            "MOTD_LIST",
            "SCREENSHOT_COUNT",
            "ENABLE_DRM",
            "ENABLE_DISTRIBUTION_PROXY",
            "HOME_EDITOR_CHOICE_CATEGORY_ID",
            "HOME_APP_OF_THE_DAY_ID",
        ],
        "collapse": True,
    },
    "Rate Limiting": {
        "fields": [
            "RATE_LIMIT_ENABLED",
            "RATE_LIMIT_WINDOW",
            "RATE_LIMIT",
            "API_THROTTLE_ENABLED",
            "API_THROTTLE_ANON_RATE",
            "API_THROTTLE_USER_RATE",
        ],
        "collapse": True,
    },
    "NoSpam и anti-raider": {
        "fields": [
            "NOSPAM_ENABLED",
            "NOSPAM_FAIL_MODE",
            "NOSPAM_CACHE_TTL",
            "NOSPAM_SHIELD_ENABLED",
            "NOSPAM_SHIELD_REG_PER_MIN",
            "NOSPAM_SHIELD_DOMAIN_PER_MIN",
            "NOSPAM_SHIELD_UA_PER_MIN",
            "NOSPAM_SHIELD_BLOCK_MINUTES",
        ],
        "collapse": True,
    },
    "GDPR и безопасность": {
        "fields": ["RETENTION_ACTIVITY_LOG_DAYS", "BCRYPT_ROUNDS", "ALLOW_MODERATOR_LOGIN_AS_USER"],
        "collapse": True,
    },
    "LunaStore Core (требует перезагрузки)": {
        "fields": [
            "VERSION",
            "DEBUG",
            "ADMIN_URL",
            "ADMIN_EMAIL",
            "STATIC_HASHING",
        ],
        "collapse": True,
    },
    "Хосты и домены (требует перезагрузки)": {
        "fields": [
            "ALLOWED_HOSTS",
            "CORS_ALLOWED_ORIGINS",
            "CSRF_TRUSTED_ORIGINS",
            "SESSION_COOKIE_DOMAIN",
            "CSRF_COOKIE_DOMAIN",
        ],
        "collapse": True,
    },
    "База данных (требует перезагрузки)": {
        "fields": ["DB_NAME", "DB_USER", "DB_HOST", "DB_PORT"],
        "collapse": True,
    },
    "OpenID (требует перезагрузки)": {
        "fields": [
            "OIDC_CLIENT_ID",
            "OIDC_ENDPOINT",
            "OIDC_TOKEN_ENDPOINT",
            "OIDC_USER_ENDPOINT",
            "LOGIN_REDIRECT_URL",
            "LOGOUT_REDIRECT_URL",
            "OIDC_SIGN_ALGO",
            "OIDC_JWKS_ENDPOINT",
            "OIDC_VERIFY_SSL",
        ],
        "collapse": True,
    },
    "Медиа (требует перезагрузки)": {
        "fields": ["EXTERNAL_MEDIA_URL"],
        "collapse": True,
    },
    "LunaSpire (требует перезагрузки)": {
        "fields": [
            "LUNASPIRE_URL",
            "LUNASPIRE_URL_WITHOUT_PROTO",
            "API_URL",
        ],
        "collapse": True,
    },
    "Telegram-логгер": {
        "fields": [
            "TELEGRAM_LOGGER_ENABLED",
            "TELEGRAM_LOG_LANGUAGE",
            "TELEGRAM_ADMIN_BASE_URL",
            "TELEGRAM_LOG_CHAT_ID",
            "TELEGRAM_LOG_TOPIC_ID",
            "LOG_MODERATOR_LOGINS",
            "TELEGRAM_NOTIFY_MODERATOR_LOGINS",
            "TELEGRAM_NOTIFY_MODERATION",
            "TELEGRAM_NOTIFY_REPORTS",
            "TELEGRAM_NOTIFY_REVIEWS",
            "TELEGRAM_NOTIFY_SECURITY",
            "TELEGRAM_NOTIFY_ADMIN_ACTIONS",
            "TELEGRAM_NOTIFY_SYSTEM",
            "TELEGRAM_NOTIFY_REGISTRATIONS",
        ],
        "collapse": True,
    },
    "Sentry / GlitchTip (требует перезагрузки)": {
        "fields": [
            "SENTRY_ENABLED",
            "SENTRY_CA_BUNDLE",
            "SENTRY_TRACES_SAMPLE_RATE",
            "SENTRY_PROFILES_SAMPLE_RATE",
            "SENTRY_ENVIRONMENT",
        ],
        "collapse": True,
    },
    "Analytics / ClickHouse": {
        "fields": [
            "ANALYTICS_ENABLED",
            "ANALYTICS_CIRCUIT_BREAKER_TIMEOUT",
            "ANALYTICS_FLUSH_THRESHOLD",
            "ANALYTICS_BUFFER_MAX_SIZE",
            "ANALYTICS_FLUSH_BATCH_SIZE",
            "ANALYTICS_FLUSH_INTERVAL",
        ],
        "collapse": True,
    },
    "Email и SMTP (требует перезагрузки)": {
        "fields": [
            "EMAIL_HOST",
            "EMAIL_PORT",
            "EMAIL_USE_TLS",
            "EMAIL_USE_SSL",
            "EMAIL_HOST_USER",
            "DEFAULT_FROM_EMAIL",
        ],
        "collapse": True,
    },
    "Geo Реверс-прокси": {
        "fields": [
            "GEO_DOMAIN_PROXY_ENABLED",
            "GEO_DOMAIN_OVERRIDES",
            "GEO_DOMAIN_PYTHON_FALLBACK_REDIRECTS",
        ],
        "collapse": True,
    },
    "ИИ-модерация отзывов (OpenRouter)": {
        "fields": [
            "AI_MODERATION_ENABLED",
            "AI_MODERATION_MODEL",
            "AI_MODERATION_FALLBACK_MODEL",
            "AI_MODERATION_REJECT_THRESHOLD",
            "AI_MODERATION_APPROVE_THRESHOLD",
            "AI_MODERATION_TIMEOUT",
            "AI_MODERATION_FAST_PATH",
            "AI_MODERATION_STOP_WORDS",
            "AI_MODERATION_CUSTOM_INSTRUCTIONS",
        ],
        "collapse": True,
    },
    "Защита от скрапинга (Scoring & Auth-Wall)": {
        "fields": [
            "SCRAPER_GATE_MODE",
            "SCRAPER_GATE_CAPTCHA_THRESHOLD",
            "SCRAPER_GATE_AUTH_THRESHOLD",
            "SCRAPER_GATE_CAPTCHA_PASS_MINUTES",
            "SCRAPER_GATE_ASN_HOSTING_ENABLED",
            "SCRAPER_GATE_ASN_HOSTING_SCORE",
            "SCRAPER_GATE_ASN_KEYWORD_HEURISTIC",
            "SCRAPER_GATE_BEHAVIORAL_ENABLED",
            "SCRAPER_GATE_VERIFY_SEARCH_BOTS",
            "SCRAPER_GATE_API_ENABLED",
            "SCRAPER_GATE_ABUSEIPDB_ENABLED",
            "ABUSEIPDB_API_KEY",
            "SCRAPER_GATE_ABUSEIPDB_DAILY_LIMIT",
            "SCRAPER_GATE_IP_WINDOW_SEC",
            "SCRAPER_GATE_IP_BURST_WINDOW_SEC",
            "SCRAPER_GATE_IP_BURST_WARN",
            "SCRAPER_GATE_IP_BURST_HIGH",
            "SCRAPER_GATE_SEARCH_WINDOW_SEC",
            "SCRAPER_GATE_SEARCH_WARN",
            "SCRAPER_GATE_SEARCH_HIGH",
            "SCRAPER_GATE_IP_UNIQUE_URLS_WARN",
            "SCRAPER_GATE_IP_UNIQUE_URLS_HIGH",
            "SCRAPER_GATE_IP_TTL_MINUTES",
            "SCRAPER_GATE_SUBNET_WINDOW_SEC",
            "SCRAPER_GATE_SUBNET_MIN_IPS",
            "SCRAPER_GATE_SUBNET_MAX_UNIQUE_URLS",
            "SCRAPER_GATE_SUBNET_MAX_REQS",
            "SCRAPER_GATE_SUBNET_CGNAT_AUTH_USERS",
            "SCRAPER_GATE_SUBNET_SCORE",
            "SCRAPER_GATE_SUBNET_TTL_MINUTES",
            "SCRAPER_GATE_CUSTOM_HOSTING_ASNS",
            "SCRAPER_GATE_ALLOWED_ASNS",
        ],
        "collapse": True,
    },
}

# media path

MEDIA_URL = os.getenv("EXTERNAL_MEDIA_URL", "http://192.168.1.10:9088/media/")
MEDIA_ROOT = BASE_DIR / "media"

# openid AP configuration

AUTHENTICATION_BACKENDS = [
    "apps.user.auth.OIDCModel",
    "django.contrib.auth.backends.ModelBackend",
]

OIDC_CALLBACK_CLASS = "apps.user.auth.BoundOIDCCallbackView"
OIDC_EXPECTED_ISSUER = os.getenv("OIDC_EXPECTED_ISSUER", "")
OIDC_REQUIRED_ROLE = os.getenv("OIDC_REQUIRED_ROLE", "")
OIDC_RP_CLIENT_ID = os.getenv("OIDC_CLIENT_ID", "")
OIDC_RP_CLIENT_SECRET = os.getenv("OIDC_CLIENT_SECRET", "")
OIDC_OP_AUTHORIZATION_ENDPOINT = os.getenv("OIDC_ENDPOINT", "")
OIDC_OP_TOKEN_ENDPOINT = os.getenv("OIDC_TOKEN_ENDPOINT", "")
OIDC_OP_USER_ENDPOINT = os.getenv("OIDC_USER_ENDPOINT", "")
LOGIN_REDIRECT_URL = os.getenv("LOGIN_REDIRECT_URL", "/")
LOGOUT_REDIRECT_URL = os.getenv("LOGOUT_REDIRECT_URL", "/login.php")
OIDC_OP_JWKS_ENDPOINT = os.getenv("OIDC_JWKS_ENDPOINT", "")


def _env_bool_or_path(name: str, default: bool = True) -> bool | str:
    # requests-style TLS verify: True/False or path to a PEM CA bundle
    raw = str(os.getenv(name, "") or "").strip()
    if not raw:
        return default
    if raw.lower() in ("0", "false", "no", "off"):
        return False
    if raw.lower() in ("1", "true", "yes", "on"):
        return True
    return raw


# self-signed / private-CA OpenID provider support
OIDC_VERIFY_SSL = _env_bool_or_path("OIDC_VERIFY_SSL")
# mozilla-django-oidc calls .startswith on this in __init__; never leave as None
OIDC_RP_SIGN_ALGO = os.getenv("OIDC_SIGN_ALGO", "RS256")


def custom_environment_callback(request):
    return ["Production", "info"] if not DEBUG else ["Development", "success"]


MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.core.middleware.ScraperGateMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    'django_user_agents.middleware.UserAgentMiddleware',
    "apps.user.middleware.UserSessionMiddleware",
    "apps.core.middleware.FallbackGeoRedirectMiddleware",
    *([] if not RATE_LIMIT_ENABLED else ["apps.core.middleware.RateLimitMiddleware"]),
]

ROOT_URLCONF = os.environ.get("DJANGO_ROOT_URLCONF", "lunastore.urls")

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "django.template.context_processors.media",
                "apps.core.context_processors.motd_processor",
                "django.template.context_processors.i18n",
                "apps.core.context_processors.random_banner",
                "apps.core.context_processors.drm_settings",
                "apps.core.context_processors.lunapassport_settings",
                "apps.core.context_processors.geo_domains_processor",
                "apps.core.context_processors.notification_context",
                "apps.core.themes.theme_context",
            ],
        },
    },
]

WSGI_APPLICATION = "lunastore.wsgi.application"

MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME"),
        "USER": os.getenv("DB_USER"),
        "PASSWORD": os.getenv("DB_PASSWORD"),
        "HOST": os.getenv("DB_HOST"),
        "PORT": os.getenv("DB_PORT"),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# bcrypt2a hash in auth model in django
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.BCryptSHA256PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2SHA1PasswordHasher",
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.ScryptPasswordHasher",
]

# default number of rounds in bcrypt ¯\_(ツ)_/¯; if you want, you can
# change this number
BCRYPT_ROUNDS = os.getenv("BCRYPT_ROUNDS", 12)

# name of custom user model; please do not change this unless you know
# what you are doing
AUTH_USER_MODEL = "user.User"

# business settings moved to django-constance (CONSTANCE_CONFIG)
# access them at runtime via: from constance import config; config.SETTING_NAME

WHITENOISE_MANIFEST_STRICT = False

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "level": "INFO",
            "class": "logging.StreamHandler",
            "formatter": "simple",
        },
        "file": {
            "level": "DEBUG",
            "class": "logging.handlers.RotatingFileHandler",
            "filename": "debug.log",
            "maxBytes": 15 * 1024 * 1024,  # 15 MB
            "backupCount": 5,
            "formatter": "verbose",
        },
    },
    "loggers": {
        "django": {
            "handlers": ["console", "file"],
            "level": "INFO",
            "propagate": True,
        },
        "user": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
        "marketplace": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
        "core": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
        "analytics": {
            "handlers": ["console", "file"],
            "level": "DEBUG",
            "propagate": False,
        },
    },
}

LANGUAGE_CODE = "ru"

LANGUAGES = [
    ("ru", "рус"),
    ("en", "eng"),
    ("uk", "укр"),
    ("be", "бел"),
    ("kk", "қаз"),
]

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True

STATIC_URL = "/staticfiles/"
API_MEDIA_BASE_URL = os.getenv("API_MEDIA_BASE_URL", "https://lunastore.app").rstrip("/") + "/"
API_PUBLIC_SCHEME = os.getenv("API_PUBLIC_SCHEME", "")
STATICFILES_DIRS = [BASE_DIR / "staticfiles"]

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

STATIC_HASHING = os.getenv("STATIC_HASHING", str(not DEBUG)) == "True"
WHITENOISE_MANIFEST_STRICT = False

STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": "apps.core.staticfiles.StaticFilesStorage"
        if STATIC_HASHING
        else "whitenoise.storage.StaticFilesStorage"
    },
}

if "test" in sys.argv:
    STORAGES["staticfiles"] = {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    }
    CONSTANCE_BACKEND = "constance.backends.memory.MemoryBackend"
    TELEGRAM_LOGGER_ENABLED = False
    TELEGRAM_BOT_TOKEN = ""
    CONSTANCE_CONFIG["TELEGRAM_LOGGER_ENABLED"] = (
        False,
        CONSTANCE_CONFIG["TELEGRAM_LOGGER_ENABLED"][1],
        bool,
    )

PASSWORD_RESET_TIMEOUT = 3600

# Silence auth.W004 since User.username uniqueness is enforced via partial UniqueConstraint for SafeDeleteModel
SILENCED_SYSTEM_CHECKS = ["auth.W004"]
