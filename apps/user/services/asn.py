from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import maxminddb
from django.conf import settings

logger = logging.getLogger("user")

_DATA_FILE = Path(__file__).resolve().parent.parent / "data" / "hosting_asns.json"

_reader_lock = threading.Lock()
_asn_reader: Any | None = None
_asn_reader_unavailable = False
_asn_db_path: Path | None = None
_hosting_data_cache: tuple[frozenset[int], tuple[str, ...], tuple[str, ...]] | None = None


@dataclass(frozen=True)
class AsnInfo:
    asn: int
    org: str


def _resolve_asn_db_path() -> Path:
    geoip_dir = Path(getattr(settings, "GEOIP_PATH", Path(settings.BASE_DIR) / "apps" / "core" / "geolocation"))
    asn_filename = str(getattr(settings, "GEOIP_ASN", "asn.mmdb") or "asn.mmdb").strip()
    candidate = Path(asn_filename)
    if candidate.is_absolute():
        return candidate
    return geoip_dir / candidate


def reset_asn_reader() -> None:
    global _asn_reader, _asn_reader_unavailable, _asn_db_path
    with _reader_lock:
        if _asn_reader is not None:
            try:
                _asn_reader.close()
            except Exception:
                pass
        _asn_reader = None
        _asn_reader_unavailable = False
        _asn_db_path = None
    lookup_asn.cache_clear()


def _get_asn_reader():
    global _asn_reader, _asn_reader_unavailable, _asn_db_path
    path = _resolve_asn_db_path()
    with _reader_lock:
        if _asn_db_path != path:
            if _asn_reader is not None:
                try:
                    _asn_reader.close()
                except Exception:
                    pass
            _asn_reader = None
            _asn_reader_unavailable = False
            _asn_db_path = path

        if _asn_reader_unavailable:
            return None
        if _asn_reader is not None:
            return _asn_reader
        if not path.is_file():
            _asn_reader_unavailable = True
            return None
        try:
            _asn_reader = maxminddb.open_database(str(path), mode=maxminddb.MODE_AUTO)
            return _asn_reader
        except Exception as exc:
            _asn_reader_unavailable = True
            logger.warning("ASN MMDB database unavailable at %s: %s", path, exc)
            return None


def get_asn_db_status() -> dict[str, Any]:
    path = _resolve_asn_db_path()
    reader = _get_asn_reader()
    return {
        "path": str(path),
        "exists": path.is_file(),
        "loaded": reader is not None,
    }


def _parse_asn_record(record: Any) -> AsnInfo | None:
    if not isinstance(record, dict):
        return None
    raw_asn = record.get("autonomous_system_number") or record.get("asn")
    if raw_asn is None:
        return None
    if isinstance(raw_asn, str):
        cleaned = re.sub(r"^AS", "", raw_asn.strip(), flags=re.IGNORECASE)
        if not cleaned.isdigit():
            return None
        asn_num = int(cleaned)
    else:
        try:
            asn_num = int(raw_asn)
        except (TypeError, ValueError):
            return None
    if asn_num <= 0:
        return None
    org = str(
        record.get("autonomous_system_organization")
        or record.get("as_name")
        or record.get("org")
        or record.get("name")
        or ""
    ).strip()
    return AsnInfo(asn=asn_num, org=org)


@lru_cache(maxsize=8192)
def lookup_asn(ip: str) -> AsnInfo | None:
    if not ip:
        return None
    reader = _get_asn_reader()
    if reader is None:
        return None
    try:
        record = reader.get(ip)
    except Exception as exc:
        logger.debug("ASN lookup failed for %s: %s", ip, exc)
        return None
    return _parse_asn_record(record)


def reset_hosting_asn_cache() -> None:
    global _hosting_data_cache
    _hosting_data_cache = None


def load_hosting_asn_data() -> tuple[frozenset[int], tuple[str, ...], tuple[str, ...]]:
    global _hosting_data_cache
    if _hosting_data_cache is not None:
        return _hosting_data_cache
    try:
        raw = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
        asns = frozenset(int(item) for item in raw.get("asns", []) if int(item) > 0)
        hosting_kw = tuple(str(k).strip().lower() for k in raw.get("hosting_keywords", []) if str(k).strip())
        isp_kw = tuple(str(k).strip().lower() for k in raw.get("isp_exclude_keywords", []) if str(k).strip())
    except Exception as exc:
        logger.warning("Failed to load hosting_asns.json: %s", exc)
        asns = frozenset()
        hosting_kw = ()
        isp_kw = ()
    _hosting_data_cache = (asns, hosting_kw, isp_kw)
    return _hosting_data_cache


def parse_asn_list(raw: str) -> frozenset[int]:
    if not raw:
        return frozenset()
    parsed: set[int] = set()
    for token in re.split(r"[\s,;]+", str(raw).strip()):
        if not token:
            continue
        cleaned = re.sub(r"^AS", "", token.strip(), flags=re.IGNORECASE)
        if cleaned.isdigit() and int(cleaned) > 0:
            parsed.add(int(cleaned))
    return frozenset(parsed)


def is_hosting_asn(
    asn_info: AsnInfo | None,
    *,
    custom_hosting_asns: frozenset[int] = frozenset(),
    allowed_asns: frozenset[int] = frozenset(),
    use_keyword_heuristic: bool = True,
) -> tuple[bool, str]:
    if asn_info is None:
        return False, ""
    if asn_info.asn in allowed_asns:
        return False, ""

    curated_asns, hosting_keywords, isp_exclude_keywords = load_hosting_asn_data()
    if asn_info.asn in custom_hosting_asns or asn_info.asn in curated_asns:
        return True, f"hosting_asn:AS{asn_info.asn}"

    if use_keyword_heuristic and asn_info.org:
        org_lower = asn_info.org.lower()
        if any(kw in org_lower for kw in isp_exclude_keywords):
            return False, ""
        if any(kw in org_lower for kw in hosting_keywords):
            return True, f"hosting_org:{asn_info.org[:64]}"

    return False, ""
