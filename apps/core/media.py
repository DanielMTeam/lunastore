import re

from apps.core.local import spire_media_url, spire_origin_host_path

# preset -> (width, height, forced_ext); height=0 keeps aspect ratio in lunaspire
THUMBNAIL_PRESETS: dict[str, tuple[int, int, str | None]] = {
    "icon_sm": (64, 0, None),
    "icon": (96, 0, None),
    "icon_lg": (128, 0, None),
    "avatar_sm": (64, 0, None),
    "avatar": (96, 0, None),
    "avatar_lg": (128, 0, None),
    "screenshot": (240, 0, "jpg"),
    "theme_preview": (360, 0, "jpg"),
}

_CAS_PUBLIC_RE = re.compile(
    r"^/?public/([0-9a-fA-F]{2})/([0-9a-fA-F]{2})/([0-9a-fA-F]{64})(?:\.([A-Za-z0-9]{1,8}))?$"
)


def extract_spire_public_hash(rel_path: str) -> tuple[str, str] | None:
    if not rel_path or "?" in rel_path or "#" in rel_path:
        return None
    match = _CAS_PUBLIC_RE.match(rel_path)
    if not match:
        return None
    shard1, shard2, filehash, orig_ext = match.groups()
    filehash_lower = filehash.lower()
    if shard1.lower() != filehash_lower[:2] or shard2.lower() != filehash_lower[2:4]:
        return None
    return filehash_lower, (orig_ext or "").lower()


def _resolve_output_ext(orig_ext: str, ext: str | None, forced_ext: str | None) -> str:
    if ext:
        return ext.lower().lstrip(".")
    if forced_ext:
        return forced_ext.lower().lstrip(".")
    # keep .png for png sources so alpha and ie6 png fix keep working
    return "png" if orig_ext == "png" else "jpg"


def spire_thumb_url(
    path_or_url: str | None,
    preset: str = "icon",
    *,
    width: int | None = None,
    height: int | None = None,
    ext: str | None = None,
    request=None,
) -> str:
    if not path_or_url:
        return ""

    if width is None and height is None:
        if preset not in THUMBNAIL_PRESETS:
            raise ValueError(f"Unknown thumbnail preset: {preset!r}")
        w, h, forced_ext = THUMBNAIL_PRESETS[preset]
    else:
        w = int(width or 0)
        h = int(height or 0)
        forced_ext = None

    raw = str(path_or_url)
    if raw.startswith(("/staticfiles/", "/media/")):
        return raw

    scheme_prefix = None
    rest = None
    if raw.startswith("//"):
        scheme_prefix = "//"
        rest = raw[2:]
    elif raw.startswith("https://"):
        scheme_prefix = "https://"
        rest = raw[8:]
    elif raw.startswith("http://"):
        scheme_prefix = "http://"
        rest = raw[7:]

    if scheme_prefix is not None and rest is not None:
        origin = spire_origin_host_path(request=request)
        if origin and rest.lower().startswith(origin.lower() + "/"):
            host_prefix = rest[:len(origin)]
            rel_path = rest[len(origin) + 1:]
            parsed = extract_spire_public_hash(rel_path)
            if parsed is not None:
                filehash, orig_ext = parsed
                out_ext = _resolve_output_ext(orig_ext, ext, forced_ext)
                return f"{scheme_prefix}{host_prefix}/img/{filehash}@{w}x{h}.{out_ext}"
        return raw

    parsed = extract_spire_public_hash(raw)
    if parsed is not None:
        filehash, orig_ext = parsed
        out_ext = _resolve_output_ext(orig_ext, ext, forced_ext)
        origin = spire_origin_host_path(request=request)
        return f"//{origin}/img/{filehash}@{w}x{h}.{out_ext}"

    return spire_media_url(raw)
