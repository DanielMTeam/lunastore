import hashlib
import io
import re
import tempfile
import time
import zipfile
from uuid import uuid4
from xml.etree import ElementTree as ET

import jwt
import requests
from django.conf import settings
from django.core.exceptions import ValidationError

from apps.marketplace.services.distribution_metadata import validate_package_family_name

CROCKFORD_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
MAX_MANIFEST_COMPRESSED_BYTES = 256 * 1024
MAX_MANIFEST_UNCOMPRESSED_BYTES = 1024 * 1024
DEFAULT_MAX_FULL_DOWNLOAD_BYTES = 100 * 1024 * 1024
MAX_RANGE_READ_BYTES = 8 * 1024 * 1024
RANGE_TAIL_CACHE_BYTES = 64 * 1024

_UNSAFE_XML_RE = re.compile(rb"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_XML_DECL_STR_RE = re.compile(r"^\s*<\?xml[^?]*\?>\s*", re.IGNORECASE)
_CONTENT_RANGE_TOTAL_RE = re.compile(r"^bytes\s+\d+-\d+/(\d+)$", re.IGNORECASE)


class ManifestParseError(Exception):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def compute_publisher_id(publisher: str) -> str:
    # appx PublisherId is Crockford base32 over the first 8 SHA-256 bytes of UTF-16LE Publisher padded to 65 bits
    digest = hashlib.sha256(publisher.encode("utf-16-le")).digest()[:8]
    padded = int.from_bytes(digest, "big") << 1
    return "".join(CROCKFORD_ALPHABET[(padded >> shift) & 0x1F] for shift in range(60, -1, -5))


def _normalize_xml_bytes(xml_bytes: bytes) -> bytes:
    if not xml_bytes:
        raise ManifestParseError("empty_manifest", "manifest xml is empty")

    if xml_bytes.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = xml_bytes.decode("utf-16")
        except UnicodeDecodeError as exc:
            raise ManifestParseError("invalid_xml", f"failed to decode utf-16 manifest xml: {exc}") from exc
        # strip utf-16 xml declaration so elementtree accepts re-encoded utf-8 bytes
        text = _XML_DECL_STR_RE.sub("", text, count=1)
        normalized = text.encode("utf-8")
    elif xml_bytes.startswith(b"\xef\xbb\xbf"):
        normalized = xml_bytes[3:]
    else:
        normalized = xml_bytes

    if _UNSAFE_XML_RE.search(normalized):
        raise ManifestParseError("unsafe_xml", "xml contains disallowed DOCTYPE or ENTITY declaration")

    return normalized


def parse_manifest_xml(xml_bytes: bytes) -> tuple[str, list[str]]:
    xml_bytes = _normalize_xml_bytes(xml_bytes)

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ManifestParseError("invalid_xml", f"failed to parse manifest xml: {exc}") from exc

    identity = None
    dependencies: list[str] = []
    seen_deps: set[str] = set()

    for elem in root.iter():
        tag_name = _local_tag(elem.tag)
        if tag_name == "Identity" and identity is None:
            identity = elem
        elif tag_name == "PackageDependency":
            dep_name = (elem.attrib.get("Name") or "").strip()
            if dep_name and dep_name not in seen_deps:
                seen_deps.add(dep_name)
                dependencies.append(dep_name)

    if identity is None:
        raise ManifestParseError("missing_identity", "manifest does not contain an Identity element")

    pkg_name = (identity.attrib.get("Name") or "").strip()
    publisher = (identity.attrib.get("Publisher") or "").strip()
    if not pkg_name or not publisher:
        raise ManifestParseError("missing_identity", "manifest Identity is missing Name or Publisher")

    raw_pfn = f"{pkg_name}_{compute_publisher_id(publisher)}"
    try:
        pfn = validate_package_family_name(raw_pfn)
    except ValidationError as exc:
        raise ManifestParseError("invalid_pfn", f"derived invalid PackageFamilyName: {raw_pfn}") from exc

    return pfn, dependencies


def parse_wmapp_manifest_xml(xml_bytes: bytes) -> tuple[str, list[str]]:
    xml_bytes = _normalize_xml_bytes(xml_bytes)

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ManifestParseError("invalid_xml", f"failed to parse WMAppManifest xml: {exc}") from exc

    app_elem = next((elem for elem in root.iter() if _local_tag(elem.tag) == "App"), None)
    if app_elem is None:
        raise ManifestParseError("missing_product_id", "WMAppManifest does not contain an App element")

    raw_product_id = ""
    for attr_name, attr_value in app_elem.attrib.items():
        if attr_name.lower() == "productid":
            raw_product_id = (attr_value or "").strip()
            break

    if not raw_product_id:
        raise ManifestParseError("missing_product_id", "WMAppManifest App element is missing ProductID")

    try:
        product_id = validate_package_family_name(raw_product_id)
    except ValidationError as exc:
        raise ManifestParseError("invalid_pfn", f"invalid XAP ProductID: {raw_product_id}") from exc

    return product_id, []


def extract_manifest_from_seekable(file_obj) -> tuple[str, list[str]]:
    try:
        with zipfile.ZipFile(file_obj, "r") as zf:
            entries: dict[str, zipfile.ZipInfo] = {}
            for info in zf.infolist():
                norm_name = info.filename.replace("\\", "/").lstrip("./").lower()
                entries.setdefault(norm_name, info)

            target_name = None
            target_info = None
            for candidate_name in (
                "appxmetadata/appxbundlemanifest.xml",
                "appxmanifest.xml",
                "wmappmanifest.xml",
            ):
                if candidate_name in entries:
                    target_name = candidate_name
                    target_info = entries[candidate_name]
                    break

            if target_info is None:
                raise ManifestParseError(
                    "manifest_not_found",
                    "AppxManifest.xml / AppxBundleManifest.xml / WMAppManifest.xml not found in archive",
                )

            if target_info.flag_bits & 0x1:
                raise ManifestParseError("encrypted_zip", "manifest entry in archive is encrypted")

            if (
                target_info.compress_size > MAX_MANIFEST_COMPRESSED_BYTES
                or target_info.file_size > MAX_MANIFEST_UNCOMPRESSED_BYTES
            ):
                raise ManifestParseError("bomb_limit", "manifest entry exceeds maximum allowed zip header size")

            try:
                with zf.open(target_info, "r") as member:
                    raw = member.read(MAX_MANIFEST_UNCOMPRESSED_BYTES + 1)
            except (zipfile.BadZipFile, RuntimeError, EOFError, ValueError) as exc:
                raise ManifestParseError("not_a_zip", f"failed to read manifest from archive: {exc}") from exc

            if len(raw) > MAX_MANIFEST_UNCOMPRESSED_BYTES:
                raise ManifestParseError("bomb_limit", "manifest uncompressed payload exceeds 1 MiB limit")

            if target_name == "wmappmanifest.xml":
                return parse_wmapp_manifest_xml(raw)
            return parse_manifest_xml(raw)
    except ManifestParseError:
        raise
    except (zipfile.BadZipFile, OSError, EOFError, ValueError) as exc:
        raise ManifestParseError("not_a_zip", f"package is not a valid zip/appx archive: {exc}") from exc


class HttpRangeFile(io.RawIOBase):
    def __init__(
        self,
        session: requests.Session,
        url: str,
        size: int,
        *,
        timeout: int = 15,
        initial_tail_start: int = 0,
        initial_tail_data: bytes = b"",
        max_read_bytes: int = MAX_RANGE_READ_BYTES,
    ):
        super().__init__()
        self._session = session
        self._url = url
        self._size = size
        self._timeout = timeout
        self._pos = 0
        self._tail_start = initial_tail_start
        self._tail_data = initial_tail_data
        self._tail_end = initial_tail_start + len(initial_tail_data)
        self._max_read_bytes = max_read_bytes
        self._bytes_downloaded = len(initial_tail_data)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            new_pos = offset
        elif whence == io.SEEK_CUR:
            new_pos = self._pos + offset
        elif whence == io.SEEK_END:
            new_pos = self._size + offset
        else:
            raise ValueError(f"unsupported whence: {whence}")

        if new_pos < 0:
            raise ValueError("negative seek position")

        self._pos = new_pos
        return self._pos

    def read(self, size: int = -1) -> bytes:
        if size == 0 or self._pos >= self._size:
            return b""

        start = self._pos
        end = self._size - 1 if size is None or size < 0 else min(self._size - 1, start + size - 1)
        length = end - start + 1

        if self._tail_data and start >= self._tail_start and (end + 1) <= self._tail_end:
            rel_start = start - self._tail_start
            self._pos = end + 1
            return self._tail_data[rel_start:rel_start + length]

        if self._bytes_downloaded + length > self._max_read_bytes:
            raise ManifestParseError("range_limit", "http range reads exceeded maximum allowed manifest budget")

        try:
            resp = self._session.get(
                self._url,
                headers={"Range": f"bytes={start}-{end}"},
                timeout=self._timeout,
            )
        except requests.RequestException as exc:
            raise ManifestParseError("http_error", f"cdn range request failed: {exc}") from exc

        if resp.status_code == 206:
            chunk = resp.content[:length]
        elif resp.status_code == 200:
            chunk = resp.content[start:start + length]
        else:
            raise ManifestParseError("http_error", f"cdn range request returned HTTP {resp.status_code}")

        self._bytes_downloaded += len(resp.content)
        self._pos = start + len(chunk)
        return chunk

    def readinto(self, buffer) -> int:
        data = self.read(len(buffer))
        n = len(data)
        buffer[:n] = data
        return n


def normalize_spire_url(raw_url: str | None = None) -> str:
    url = (raw_url or getattr(settings, "LUNASPIRE_URL", "") or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = f"https:{url}"
    elif not url.startswith(("http://", "https://")):
        url = f"https://{url}"
    return url.rstrip("/")


def build_cdn_download_url(dist, *, spire_url: str | None = None) -> str | None:
    cdn_file_id = getattr(dist, "cdn_file_id", None)
    if not cdn_file_id:
        return None

    secret = (getattr(settings, "LUNASPIRE_SECRET_KEY", "") or "").strip()
    base_url = normalize_spire_url(spire_url)
    if not secret or not base_url:
        raise ManifestParseError("cdn_not_configured", "LUNASPIRE_URL or LUNASPIRE_SECRET_KEY is not configured")

    payload = {
        "type": "cdn-download",
        "file_id": int(cdn_file_id),
        "exp": int(time.time()) + 600,
        "jti": uuid4().hex,
    }
    if getattr(dist, "app_id", None):
        payload["app_id"] = int(dist.app_id)

    token = jwt.encode(payload, secret, algorithm="HS256")
    return f"{base_url}/cdn/download?token={token}"


def _parse_content_range_total(header_value: str | None) -> int | None:
    if not header_value:
        return None
    match = _CONTENT_RANGE_TOTAL_RE.match(header_value.strip())
    if not match:
        return None
    return int(match.group(1))


def _stream_full_response_and_extract(resp: requests.Response, max_full_download_bytes: int) -> tuple[str, list[str]]:
    raw_len = resp.headers.get("Content-Length")
    if raw_len:
        try:
            content_length = int(raw_len)
        except ValueError:
            content_length = None
        if content_length is not None and content_length > max_full_download_bytes:
            raise ManifestParseError(
                "download_too_large",
                f"package size ({content_length} bytes) exceeds --max-download-mb limit",
            )

    downloaded = 0
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as tmp:
        for chunk in resp.iter_content(chunk_size=64 * 1024):
            if not chunk:
                continue
            downloaded += len(chunk)
            if downloaded > max_full_download_bytes:
                raise ManifestParseError(
                    "download_too_large",
                    "package stream exceeded --max-download-mb limit",
                )
            tmp.write(chunk)
        tmp.seek(0)
        return extract_manifest_from_seekable(tmp)


def _fetch_full_and_extract(
    http: requests.Session,
    url: str,
    *,
    timeout: int,
    max_full_download_bytes: int,
) -> tuple[str, list[str]]:
    try:
        with http.get(url, stream=True, timeout=timeout) as full_resp:
            if full_resp.status_code != 200:
                raise ManifestParseError("http_error", f"cdn returned HTTP {full_resp.status_code}")
            return _stream_full_response_and_extract(full_resp, max_full_download_bytes)
    except requests.RequestException as exc:
        raise ManifestParseError("http_error", f"cdn request failed: {exc}") from exc


def extract_manifest_from_cdn(
    dist,
    *,
    session: requests.Session | None = None,
    spire_url: str | None = None,
    timeout: int = 15,
    max_full_download_bytes: int = DEFAULT_MAX_FULL_DOWNLOAD_BYTES,
) -> tuple[str, list[str]]:
    url = build_cdn_download_url(dist, spire_url=spire_url)
    if url is None:
        raise ManifestParseError("no_cdn_file", "distribution has no cdn_file_id")

    owns_session = session is None
    http = session or requests.Session()
    try:
        try:
            resp = http.get(
                url,
                headers={"Range": f"bytes=-{RANGE_TAIL_CACHE_BYTES}"},
                stream=True,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise ManifestParseError("http_error", f"cdn request failed: {exc}") from exc

        with resp:
            if resp.status_code == 206:
                total_size = _parse_content_range_total(resp.headers.get("Content-Range"))
                tail_chunks = []
                tail_bytes = 0
                tail_cap = RANGE_TAIL_CACHE_BYTES * 2
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    tail_bytes += len(chunk)
                    if tail_bytes > tail_cap:
                        raise ManifestParseError("range_limit", "cdn returned oversized 206 tail chunk")
                    tail_chunks.append(chunk)
                tail_data = b"".join(tail_chunks)
                if total_size and tail_data:
                    range_file = HttpRangeFile(
                        http,
                        url,
                        total_size,
                        timeout=timeout,
                        initial_tail_start=max(0, total_size - len(tail_data)),
                        initial_tail_data=tail_data,
                    )
                    return extract_manifest_from_seekable(range_file)
                return _fetch_full_and_extract(
                    http,
                    url,
                    timeout=timeout,
                    max_full_download_bytes=max_full_download_bytes,
                )

            if resp.status_code == 200:
                return _stream_full_response_and_extract(resp, max_full_download_bytes)

            if resp.status_code == 416:
                return _fetch_full_and_extract(
                    http,
                    url,
                    timeout=timeout,
                    max_full_download_bytes=max_full_download_bytes,
                )

            raise ManifestParseError("http_error", f"cdn returned HTTP {resp.status_code}")
    finally:
        if owns_session:
            http.close()
