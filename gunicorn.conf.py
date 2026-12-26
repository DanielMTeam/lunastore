"""Fork-safe Gunicorn configuration tuned for Copy-on-Write memory sharing."""

import gc
import os

# Signal lunastore.wsgi to warm up URLConf pre-fork and defer Sentry to post_fork.
os.environ["_LUNASTORE_GUNICORN_PRELOAD"] = "1"

preload_app = True
max_requests = int(os.getenv("GUNICORN_MAX_REQUESTS", "1000"))
max_requests_jitter = int(os.getenv("GUNICORN_MAX_REQUESTS_JITTER", "100"))


def when_ready(server):
    # Freeze pre-fork objects so cyclic GC does not dirty shared CoW pages.
    gc.collect()
    gc.freeze()


def post_fork(server, worker):
    from django.core.cache import caches
    from django.db import connections

    from lunastore.sentry import init_sentry

    connections.close_all()
    caches.close_all()
    init_sentry()
