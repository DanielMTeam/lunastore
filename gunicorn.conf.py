import gc
import os

# tell wsgi to preload urls before fork and init sentry in post_fork
os.environ["_LUNASTORE_GUNICORN_PRELOAD"] = "1"

preload_app = True
worker_class = os.getenv("GUNICORN_WORKER_CLASS", "gthread")
threads = int(os.getenv("GUNICORN_THREADS", "4"))
max_requests = int(os.getenv("GUNICORN_MAX_REQUESTS", "1000"))
max_requests_jitter = int(os.getenv("GUNICORN_MAX_REQUESTS_JITTER", "100"))


def when_ready(server):
    # freeze pre-fork objects so gc doesn't dirty cow pages
    gc.collect()
    gc.freeze()


def post_fork(server, worker):
    from django.core.cache import caches
    from django.db import connections

    from lunastore.sentry import init_sentry

    connections.close_all()
    caches.close_all()
    init_sentry()
