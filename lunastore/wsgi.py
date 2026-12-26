"""
WSGI config for lunastore project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/5.2/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'lunastore.settings')

application = get_wsgi_application()

if os.environ.get("_LUNASTORE_GUNICORN_PRELOAD") == "1":
    from django.urls import get_resolver

    from lunastore.sentry import preload_sentry

    # warm up urlconf in master before gc.freeze() and fork()
    _ = get_resolver().url_patterns
    preload_sentry()
else:
    from lunastore.sentry import init_sentry

    init_sentry()
