import threading

_thread_locals = threading.local()


def set_current_request(request):
    _thread_locals.request = request


def get_current_request():
    return getattr(_thread_locals, 'request', None)


def get_geo_spire_url(default):
    req = get_current_request()
    if req:
        from apps.core.utils import get_geo_domains
        return get_geo_domains(req).get('SPIRE_URL', default)
    return default


def spire_origin_host_path(request=None) -> str:
    from django.conf import settings

    if request is not None:
        from apps.core.utils import get_geo_domains

        raw = get_geo_domains(request).get("SPIRE_URL", settings.LUNASPIRE_URL)
    else:
        raw = get_geo_spire_url(settings.LUNASPIRE_URL)
    origin = str(raw).strip().rstrip("/")
    return origin.removeprefix("https://").removeprefix("http://").lstrip("/")


def spire_media_url(path):
    return f"//{spire_origin_host_path()}/{path.lstrip('/')}"
