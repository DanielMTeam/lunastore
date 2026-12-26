from __future__ import annotations

import base64
import hashlib
import io
import logging
import math
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from xml.sax.saxutils import escape as xml_escape

import requests
from django.conf import settings
from django.core.cache import cache

if TYPE_CHECKING:
    from PIL import Image, ImageFont

logger = logging.getLogger(__name__)


def normalize_spire_url(raw_url: str | None = None) -> str:
    url = (raw_url or getattr(settings, "LUNASPIRE_URL", "") or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = f"https:{url}"
    elif not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url.rstrip("/")


RENDERER_VERSION = "v2"
BADGE_HEIGHT = 80
MIN_WIDTH = 240
MAX_WIDTH = 440
BORDER_WIDTH = 2
BORDER_RADIUS = 10
BG_COLOR = "#000000"
BORDER_COLOR = "#A6A6A6"
TEXT_COLOR = "#FFFFFF"

APP_ICON_SIZE = 50
APP_ICON_X = 16
APP_ICON_Y = 15
APP_ICON_RADIUS = 8

LOGO_ICON_SIZE = 52
LOGO_ICON_X = 15
LOGO_ICON_Y = 14

TEXT_X = 80
RIGHT_PADDING = 22
TOP_FONT_SIZES = (14, 13, 12, 11)
BRAND_FONT_SIZE = 31
BRAND_TEXT = "LunaStore"
TOP_BASELINE_Y = 30
BRAND_BASELINE_Y = 63
TEXT_WIDTH_CUSHION = 1.04

SVG_FONT_FAMILY = "'DejaVu Sans', 'Segoe UI', 'Liberation Sans', Arial, Helvetica, sans-serif"

SUPPORTED_LANGS = ("en", "ru", "uk", "be", "kk")
DEFAULT_LANG = "en"
LABEL_TEMPLATES = {
    "en": ("GET {title} ON", "GET IT ON"),
    "ru": ("СКАЧАТЬ {title} В", "СКАЧАТЬ В"),
    "uk": ("ЗАВАНТАЖИТИ {title} У", "ЗАВАНТАЖИТИ У"),
    "be": ("СПАМПАВАЦЬ {title} У", "СПАМПАВАЦЬ У"),
    "kk": ("{title} ЖҮКТЕУ", "ЖҮКТЕП АЛУ"),
}

ICON_ALIASES = {
    "app": "app",
    "lunastore": "lunastore",
    "store": "lunastore",
    "logo": "lunastore",
}
LABEL_ALIASES = {
    "app": "app",
    "generic": "generic",
    "short": "generic",
    "default": "generic",
}
VALID_SCALES = (1, 2, 3)

MAX_ICON_BYTES = 2 * 1024 * 1024
MAX_ICON_DIMENSION = 2048
ICON_FETCH_TIMEOUT = (2, 3)
ICON_MAX_TOTAL_SECONDS = 5.0
ICON_CACHE_TTL = 3600
ICON_NEGATIVE_CACHE_TTL = 60
BADGE_CACHE_TTL = 3600
STANDALONE_CACHE_TTL = 86400
_ICON_MISS_SENTINEL = b"__MISS__"

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]+")
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
_XML_ESCAPE_ENTITIES = {'"': "&quot;", "'": "&apos;"}
_LEADING_TRAILING_PUNCT = " ,.;:-–—/\\"

_REGULAR_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)
_BOLD_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
)


@dataclass(frozen=True)
class BadgeOptions:
    icon: str
    lang: str
    label: str
    scale: int


@dataclass(frozen=True)
class BadgeLayout:
    width: int
    top_text: str
    top_font_size: int
    brand_text: str = BRAND_TEXT
    height: int = BADGE_HEIGHT


def _icon_rect(is_app_icon: bool) -> tuple[int, int, int]:
    if is_app_icon:
        return APP_ICON_X, APP_ICON_Y, APP_ICON_SIZE
    return LOGO_ICON_X, LOGO_ICON_Y, LOGO_ICON_SIZE


def _effective_render_scale(ext: str, scale: int) -> int:
    return 2 if (ext == "svg" or scale == 1) else scale


def _compute_width(top_w: float, brand_w: float) -> int:
    return max(MIN_WIDTH, min(MAX_WIDTH, math.ceil(TEXT_X + max(top_w, brand_w) + RIGHT_PADDING)))


def normalize_badge_params(
    *,
    icon: str | None = None,
    lang: str | None = None,
    label: str | None = None,
    scale: str | int | None = None,
    ext: str = "svg",
    is_standalone: bool = False,
) -> BadgeOptions:
    raw_lang = (lang or "").strip().lower()
    norm_lang = raw_lang if raw_lang in SUPPORTED_LANGS else DEFAULT_LANG

    if is_standalone:
        norm_icon = "lunastore"
        norm_label = "generic"
    else:
        raw_icon = (icon or "").strip().lower()
        norm_icon = ICON_ALIASES.get(raw_icon, "app")
        raw_label = (label or "").strip().lower()
        norm_label = LABEL_ALIASES.get(raw_label, "app")

    norm_scale = 1
    if ext == "png" and scale is not None:
        try:
            parsed_scale = int(str(scale).strip())
            if parsed_scale in VALID_SCALES:
                norm_scale = parsed_scale
        except (TypeError, ValueError):
            norm_scale = 1

    return BadgeOptions(
        icon=norm_icon,
        lang=norm_lang,
        label=norm_label,
        scale=norm_scale,
    )


def _clean_text(value: str | None) -> str:
    if not value:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(value))
    return " ".join(cleaned.split())


def resolve_app_title(app, lang: str) -> str:
    """Resolve app title deterministically without depending on active thread language."""
    preferred_order = [lang, "en", "ru", *SUPPORTED_LANGS]
    seen: set[str] = set()
    for code in preferred_order:
        if code in seen:
            continue
        seen.add(code)
        val = _clean_text(getattr(app, f"title_{code}", None))
        if val:
            return val
    return _clean_text(getattr(app, "title", None))


def _find_font_path(bold: bool) -> str | None:
    setting_name = "BADGE_FONT_BOLD" if bold else "BADGE_FONT_REGULAR"
    custom = (getattr(settings, setting_name, "") or "").strip()
    if custom and os.path.isfile(custom):
        return custom
    candidates = _BOLD_FONT_CANDIDATES if bold else _REGULAR_FONT_CANDIDATES
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


@lru_cache(maxsize=32)
def _load_font_file(font_path: str | None, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    from PIL import ImageFont

    if font_path:
        try:
            return ImageFont.truetype(font_path, size=size)
        except OSError as exc:
            logger.warning("Failed to load badge font %s: %s", font_path, exc)
    return ImageFont.load_default(size=size)


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return _load_font_file(_find_font_path(bold), size)


def _measure_text_width(text: str, font_size: int, *, bold: bool = False) -> float:
    font = _load_font(font_size, bold=bold)
    if hasattr(font, "getlength"):
        return float(font.getlength(text))
    bbox = font.getbbox(text)
    return float(bbox[2] - bbox[0])


def _truncate_title_to_fit(
    upper_title: str,
    app_template: str,
    generic_template: str,
    font_size: int,
    max_text_width: float,
) -> str:
    # Binary search for the longest prefix that fits with an ellipsis inside the template.
    lo = 1
    hi = len(upper_title)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        prefix = upper_title[:mid].rstrip(_LEADING_TRAILING_PUNCT)
        if not prefix:
            # Empty prefix has zero width; advance lo so leading punctuation doesn't collapse the search.
            lo = mid + 1
            continue
        candidate = app_template.format(title=f"{prefix}…")
        if _measure_text_width(candidate, font_size, bold=False) * TEXT_WIDTH_CUSHION <= max_text_width:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1

    if best == 0:
        return generic_template

    prefix = upper_title[:best]
    # Prefer breaking at a word boundary if it retains at least 60% of the fitting prefix.
    if best < len(upper_title) and not upper_title[best].isspace():
        last_space = prefix.rfind(" ")
        if last_space >= max(1, int(best * 0.6)):
            prefix = prefix[:last_space]

    prefix = prefix.rstrip(_LEADING_TRAILING_PUNCT)
    if not prefix:
        return generic_template
    return app_template.format(title=f"{prefix}…")


def compute_badge_layout(
    title: str,
    lang: str,
    label_mode: str,
    brand: str = BRAND_TEXT,
) -> BadgeLayout:
    app_template, generic_template = LABEL_TEMPLATES.get(lang, LABEL_TEMPLATES[DEFAULT_LANG])
    max_text_width = MAX_WIDTH - TEXT_X - RIGHT_PADDING
    brand_w = _measure_text_width(brand, BRAND_FONT_SIZE, bold=True) * TEXT_WIDTH_CUSHION

    if label_mode == "generic" or not title:
        top_text = generic_template
        top_font_size = TOP_FONT_SIZES[0]
        top_w = _measure_text_width(top_text, top_font_size, bold=False) * TEXT_WIDTH_CUSHION
        return BadgeLayout(width=_compute_width(top_w, brand_w), top_text=top_text, top_font_size=top_font_size,
                           brand_text=brand)

    upper_title = title.upper()

    # Step 1 & 2: expand width up to MAX_WIDTH, then step down top-line font size.
    for font_size in TOP_FONT_SIZES:
        candidate = app_template.format(title=upper_title)
        top_w = _measure_text_width(candidate, font_size, bold=False) * TEXT_WIDTH_CUSHION
        if top_w <= max_text_width:
            return BadgeLayout(width=_compute_width(top_w, brand_w), top_text=candidate, top_font_size=font_size,
                               brand_text=brand)

    # Step 3 (Variant A): truncate cleanly with ellipsis inside template at smallest readable size.
    smallest_size = TOP_FONT_SIZES[-1]
    top_text = _truncate_title_to_fit(upper_title, app_template, generic_template, smallest_size, max_text_width)
    return BadgeLayout(width=MAX_WIDTH, top_text=top_text, top_font_size=smallest_size, brand_text=brand)


@lru_cache(maxsize=4)
def _load_raw_logo_bytes() -> bytes:
    candidates = [
        Path(settings.BASE_DIR) / "staticfiles" / "img" / "logo.png",
        Path(settings.STATIC_ROOT) / "img" / "logo.png",
    ]
    for path in candidates:
        if path.is_file():
            return path.read_bytes()
    raise FileNotFoundError("LunaStore logo.png not found in staticfiles or STATIC_ROOT")


@lru_cache(maxsize=16)
def load_lunastore_logo_png(size: int) -> bytes:
    from PIL import Image

    raw = _load_raw_logo_bytes()
    with Image.open(io.BytesIO(raw)) as img:
        rgba = img.convert("RGBA")
        resized = rgba.resize((size, size), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        resized.save(out, format="PNG", optimize=True)
        return out.getvalue()


def _build_safe_icon_url(icon_path: str | None) -> tuple[str, str] | None:
    if not isinstance(icon_path, str):
        return None
    raw = icon_path.strip()
    if not raw:
        return None
    # Reject percent-encoding (%) to block %2e%2e / %2f / %00 traversal variants before Go router decoding.
    if any(ch in raw for ch in ("\\", "@", "?", "#", "%")):
        return None
    if raw.startswith("//") or _SCHEME_RE.match(raw):
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        return None

    rel = raw.lstrip("/")
    if not rel:
        return None
    segments = rel.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None

    base_url = normalize_spire_url(getattr(settings, "LUNASPIRE_INTERNAL_URL", "") or settings.LUNASPIRE_URL)
    if not base_url:
        return None

    full_url = f"{base_url}/{rel}"
    parsed_base = urlsplit(base_url)
    parsed_full = urlsplit(full_url)
    if parsed_full.scheme not in ("http", "https") or parsed_full.netloc != parsed_base.netloc:
        return None
    return full_url, rel


def _make_rounded_mask(size: int, radius: int) -> Image.Image:
    from PIL import Image, ImageDraw

    ss = 4
    mask_hi = Image.new("L", (size * ss, size * ss), 0)
    draw = ImageDraw.Draw(mask_hi)
    draw.rounded_rectangle(
        (0, 0, size * ss - 1, size * ss - 1),
        radius=max(0, radius * ss),
        fill=255,
    )
    return mask_hi.resize((size, size), Image.Resampling.LANCZOS)


def _process_icon_bytes(raw_bytes: bytes, size: int, radius: int) -> bytes | None:
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            if img.width <= 0 or img.height <= 0:
                return None
            if img.width > MAX_ICON_DIMENSION or img.height > MAX_ICON_DIMENSION:
                return None
            rgba = img.convert("RGBA")
            contained = ImageOps.contain(rgba, (size, size), Image.Resampling.LANCZOS)
            canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))
            offset_x = (size - contained.width) // 2
            offset_y = (size - contained.height) // 2
            canvas.alpha_composite(contained, (offset_x, offset_y))

            if radius > 0:
                rounded_mask = _make_rounded_mask(size, radius)
                alpha = canvas.getchannel("A")
                # Multiply existing alpha with the rounded corner mask so transparent icons stay transparent.
                combined = Image.new("L", (size, size), 0)
                combined.paste(alpha, (0, 0), mask=rounded_mask)
                canvas.putalpha(combined)

            out = io.BytesIO()
            canvas.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as exc:
        logger.warning("Invalid app icon image data for badge: %s", exc)
        return None


def _download_and_process_icon(url: str, size: int) -> bytes | None:
    started = time.monotonic()
    try:
        with requests.get(
            url,
            timeout=ICON_FETCH_TIMEOUT,
            allow_redirects=False,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                return None

            content_length = resp.headers.get("Content-Length")
            if content_length:
                try:
                    if int(content_length) > MAX_ICON_BYTES:
                        return None
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_content(chunk_size=16384):
                if time.monotonic() - started > ICON_MAX_TOTAL_SECONDS:
                    logger.warning("Badge icon download exceeded total time budget (%s)", url)
                    return None
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_ICON_BYTES:
                    return None
                chunks.append(chunk)
            raw_bytes = b"".join(chunks)
    except requests.RequestException as exc:
        logger.warning("Failed to fetch badge icon from CDN (%s): %s", url, exc)
        return None

    radius = round(size * (APP_ICON_RADIUS / APP_ICON_SIZE))
    return _process_icon_bytes(raw_bytes, size=size, radius=radius)


def fetch_app_icon_png(icon_path: str | None, size: int) -> bytes | None:
    safe_target = _build_safe_icon_url(icon_path)
    if not safe_target:
        return None
    url, rel_path = safe_target

    path_hash = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:16]
    cache_key = f"badge:icon:{RENDERER_VERSION}:{path_hash}:{size}"
    cached = cache.get(cache_key)
    if cached is not None:
        return None if cached == _ICON_MISS_SENTINEL else cached

    processed = _download_and_process_icon(url, size=size)
    if not processed:
        cache.set(cache_key, _ICON_MISS_SENTINEL, timeout=ICON_NEGATIVE_CACHE_TTL)
        return None

    cache.set(cache_key, processed, timeout=ICON_CACHE_TTL)
    return processed


def render_badge_svg(layout: BadgeLayout, icon_png_bytes: bytes, *, is_app_icon: bool) -> bytes:
    icon_b64 = base64.b64encode(icon_png_bytes).decode("ascii")
    ix, iy, isize = _icon_rect(is_app_icon)

    aria_label = xml_escape(f"{layout.top_text} {layout.brand_text}", _XML_ESCAPE_ENTITIES)
    top_text_escaped = xml_escape(layout.top_text, _XML_ESCAPE_ENTITIES)
    brand_escaped = xml_escape(layout.brand_text, _XML_ESCAPE_ENTITIES)
    font_family_attr = xml_escape(SVG_FONT_FAMILY, _XML_ESCAPE_ENTITIES)

    data_uri = f"data:image/png;base64,{icon_b64}"
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{layout.width}" height="{layout.height}" viewBox="0 0 {layout.width} {layout.height}" '
        f'role="img" aria-label="{aria_label}">'
        f"<title>{aria_label}</title>"
        f'<rect x="1" y="1" width="{layout.width - 2}" height="{layout.height - 2}" '
        f'rx="{BORDER_RADIUS}" ry="{BORDER_RADIUS}" fill="{BG_COLOR}" '
        f'stroke="{BORDER_COLOR}" stroke-width="{BORDER_WIDTH}"/>'
        f'<image x="{ix}" y="{iy}" width="{isize}" height="{isize}" '
        f'href="{data_uri}" preserveAspectRatio="xMidYMid meet"/>'
        f'<text x="{TEXT_X}" y="{TOP_BASELINE_Y}" fill="{TEXT_COLOR}" '
        f'font-family="{font_family_attr}" font-size="{layout.top_font_size}" '
        f'font-weight="400" text-rendering="geometricPrecision">'
        f"{top_text_escaped}</text>"
        f'<text x="{TEXT_X}" y="{BRAND_BASELINE_Y}" fill="{TEXT_COLOR}" '
        f'font-family="{font_family_attr}" font-size="{BRAND_FONT_SIZE}" '
        f'font-weight="700" text-rendering="geometricPrecision">'
        f"{brand_escaped}</text>"
        f"</svg>"
    )
    return svg.encode("utf-8")


def render_badge_png(
    layout: BadgeLayout,
    icon_png_bytes: bytes,
    *,
    is_app_icon: bool,
    scale: int = 1,
) -> bytes:
    from PIL import Image, ImageDraw

    render_scale = _effective_render_scale("png", scale)
    canvas_w = layout.width * render_scale
    canvas_h = layout.height * render_scale

    canvas = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (render_scale, render_scale, canvas_w - 1 - render_scale, canvas_h - 1 - render_scale),
        radius=BORDER_RADIUS * render_scale,
        fill=BG_COLOR,
        outline=BORDER_COLOR,
        width=BORDER_WIDTH * render_scale,
    )

    ix, iy, isize = _icon_rect(is_app_icon)
    target_icon_size = isize * render_scale
    with Image.open(io.BytesIO(icon_png_bytes)) as icon_raw:
        icon_img = icon_raw.convert("RGBA")
        if icon_img.size != (target_icon_size, target_icon_size):
            icon_img = icon_img.resize((target_icon_size, target_icon_size), Image.Resampling.LANCZOS)
        canvas.alpha_composite(icon_img, (ix * render_scale, iy * render_scale))

    top_font = _load_font(layout.top_font_size * render_scale, bold=False)
    brand_font = _load_font(BRAND_FONT_SIZE * render_scale, bold=True)

    draw.text(
        (TEXT_X * render_scale, TOP_BASELINE_Y * render_scale),
        layout.top_text,
        fill=TEXT_COLOR,
        font=top_font,
        anchor="ls",
    )
    draw.text(
        (TEXT_X * render_scale, BRAND_BASELINE_Y * render_scale),
        layout.brand_text,
        fill=TEXT_COLOR,
        font=brand_font,
        anchor="ls",
    )

    if scale == 1:
        canvas = canvas.resize((layout.width, layout.height), Image.Resampling.LANCZOS)

    out = io.BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _resolve_icon(icon_mode: str, icon_path: str | None, ext: str, scale: int) -> tuple[bytes, bool]:
    render_scale = _effective_render_scale(ext, scale)
    if icon_mode == "app" and icon_path:
        app_icon = fetch_app_icon_png(icon_path, size=APP_ICON_SIZE * render_scale)
        if app_icon is not None:
            return app_icon, True
    return load_lunastore_logo_png(size=LOGO_ICON_SIZE * render_scale), False


def _get_or_render_badge(
    cache_key: str,
    ttl: int,
    *,
    title: str,
    icon_path: str | None,
    ext: str,
    options: BadgeOptions,
) -> tuple[bytes, str, bool]:
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    layout = compute_badge_layout(title=title, lang=options.lang, label_mode=options.label)
    icon_bytes, used_app_icon = _resolve_icon(options.icon, icon_path, ext, options.scale)
    if ext == "svg":
        payload = render_badge_svg(layout, icon_bytes, is_app_icon=used_app_icon)
    else:
        payload = render_badge_png(layout, icon_bytes, is_app_icon=used_app_icon, scale=options.scale)

    is_fallback = options.icon == "app" and bool(icon_path) and not used_app_icon
    etag = hashlib.sha256(payload).hexdigest()[:24]
    result = (payload, etag, is_fallback)
    cache.set(cache_key, result, timeout=ICON_NEGATIVE_CACHE_TTL if is_fallback else ttl)
    return result


def generate_app_badge(app, ext: str, options: BadgeOptions) -> tuple[bytes, str, bool]:
    title = resolve_app_title(app, options.lang)
    effective_title = title if options.label == "app" else ""
    effective_icon_path = (app.icon_path or "") if options.icon == "app" else ""
    fingerprint_raw = f"{RENDERER_VERSION}|{effective_title}|{effective_icon_path}".encode("utf-8")
    fingerprint = hashlib.sha256(fingerprint_raw).hexdigest()[:16]
    cache_key = (
        f"badge:app:{RENDERER_VERSION}:{app.pk}:{ext}:"
        f"{options.icon}:{options.lang}:{options.label}:{options.scale}:{fingerprint}"
    )
    return _get_or_render_badge(
        cache_key,
        BADGE_CACHE_TTL,
        title=effective_title,
        icon_path=effective_icon_path or None,
        ext=ext,
        options=options,
    )


def generate_lunastore_badge(ext: str, options: BadgeOptions) -> tuple[bytes, str, bool]:
    cache_key = f"badge:store:{RENDERER_VERSION}:{ext}:{options.lang}:{options.scale}"
    return _get_or_render_badge(
        cache_key,
        STANDALONE_CACHE_TTL,
        title="",
        icon_path=None,
        ext=ext,
        options=options,
    )
