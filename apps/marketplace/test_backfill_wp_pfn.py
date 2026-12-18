import io
import zipfile
from unittest.mock import patch

import jwt
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.marketplace.models import Application, Distribution, Platform
from apps.marketplace.services.wp_manifest import (
    ManifestParseError,
    compute_publisher_id,
    extract_manifest_from_cdn,
    extract_manifest_from_seekable,
)
from apps.user.models import User

MS_PUBLISHER = "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"


def _build_zip_bytes(entries: dict[str, bytes], *, compress_type: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compress_type) as zf:
        for name, content in entries.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _appx_manifest_xml(name: str, publisher: str, deps: list[str] | None = None, *, with_bom: bool = False) -> bytes:
    deps_xml = ""
    if deps:
        items = "".join(
            f'<PackageDependency Name="{dep}" MinVersion="1.0.0.0" Publisher="{publisher}"/>'
            for dep in deps
        )
        deps_xml = f"<Dependencies>{items}</Dependencies>"
    xml_text = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10">'
        f'<Identity Name="{name}" Publisher="{publisher}" Version="1.0.0.0"/>'
        f"{deps_xml}"
        "</Package>"
    )
    raw = xml_text.encode("utf-8")
    return (b"\xef\xbb\xbf" + raw) if with_bom else raw


def _bundle_manifest_xml(name: str, publisher: str) -> bytes:
    xml_text = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<Bundle xmlns="http://schemas.microsoft.com/appx/2013/bundle">'
        f'<Identity Name="{name}" Publisher="{publisher}" Version="2.0.0.0"/>'
        "</Bundle>"
    )
    return xml_text.encode("utf-8")


class _DummyResponse:
    def __init__(self, status_code: int, content: bytes, headers: dict[str, str] | None = None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}

    def iter_content(self, chunk_size: int = 65536):
        for offset in range(0, len(self.content), chunk_size):
            yield self.content[offset:offset + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _RangeMockSession:
    def __init__(self, payload: bytes, *, force_200: bool = False):
        self.payload = payload
        self.force_200 = force_200
        self.calls: list[dict] = []
        self.bytes_served = 0

    def get(self, url, headers=None, stream=False, timeout=15):
        headers = headers or {}
        self.calls.append({"url": url, "range": headers.get("Range")})
        total = len(self.payload)

        if self.force_200 or "Range" not in headers:
            self.bytes_served += total
            return _DummyResponse(
                200,
                self.payload,
                headers={"Content-Length": str(total)},
            )

        spec = headers["Range"].replace("bytes=", "", 1)
        if spec.startswith("-"):
            tail_len = int(spec[1:])
            start = max(0, total - tail_len)
            end = total - 1
        else:
            start_s, end_s = spec.split("-", 1)
            start = int(start_s)
            end = min(total - 1, int(end_s))

        chunk = self.payload[start:end + 1]
        self.bytes_served += len(chunk)
        return _DummyResponse(
            206,
            chunk,
            headers={"Content-Range": f"bytes {start}-{end}/{total}"},
        )

    def close(self):
        return None


class WpManifestExtractionTests(TestCase):
    def test_compute_publisher_id_matches_microsoft_vector(self):
        self.assertEqual(compute_publisher_id(MS_PUBLISHER), "8wekyb3d8bbwe")

    def test_extract_appx_with_bom_and_dependencies(self):
        archive = _build_zip_bytes(
            {
                "AppxManifest.xml": _appx_manifest_xml(
                    "Microsoft.WindowsCalculator",
                    MS_PUBLISHER,
                    deps=["Microsoft.VCLibs.140.00", "Microsoft.UI.Xaml.2.4", "Microsoft.VCLibs.140.00"],
                    with_bom=True,
                ),
            }
        )
        pfn, deps = extract_manifest_from_seekable(io.BytesIO(archive))
        self.assertEqual(pfn, "Microsoft.WindowsCalculator_8wekyb3d8bbwe")
        self.assertEqual(deps, ["Microsoft.VCLibs.140.00", "Microsoft.UI.Xaml.2.4"])

    def test_extract_appxbundle_prefers_bundle_manifest(self):
        archive = _build_zip_bytes(
            {
                "AppxManifest.xml": _appx_manifest_xml("Inner.Pkg", MS_PUBLISHER),
                "AppxMetadata/AppxBundleManifest.xml": _bundle_manifest_xml(
                    "Microsoft.BundleApp",
                    MS_PUBLISHER,
                ),
            }
        )
        pfn, deps = extract_manifest_from_seekable(io.BytesIO(archive))
        self.assertEqual(pfn, "Microsoft.BundleApp_8wekyb3d8bbwe")
        self.assertEqual(deps, [])

    def test_extract_xap_product_id(self):
        wm_xml = (
            b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?>'
            b'<Deployment xmlns="http://schemas.microsoft.com/windowsphone/2012/deployment" AppPlatformVersion="8.0">'
            b'<App ProductID="{4B30D148-CD43-4F42-B9DD-4450B049FFCB}" Title="GIF" Version="1.1.0.0" '
            b'Publisher="Pub" PublisherID="{bf3bd6ad-d131-49bc-ad47-045ed885e382}" '
            b'PublisherId="{d6898cf0-160e-433a-afd6-430ebcd57f04}"/>'
            b"</Deployment>"
        )
        archive = _build_zip_bytes({"WMAppManifest.xml": wm_xml})
        pfn, deps = extract_manifest_from_seekable(io.BytesIO(archive))
        self.assertEqual(pfn, "4b30d148-cd43-4f42-b9dd-4450b049ffcb")
        self.assertEqual(deps, [])

    def test_extract_xap_utf16le_bom_and_doctype_rejection(self):
        wm_utf16 = (
            '<?xml version="1.0" encoding="utf-16"?>'
            '<Deployment xmlns="http://schemas.microsoft.com/windowsphone/2012/deployment">'
            '<App ProductID="{12345678-1234-1234-1234-1234567890AB}" Title="Xap"/>'
            "</Deployment>"
        ).encode("utf-16")
        archive = _build_zip_bytes({"WMAppManifest.xml": wm_utf16})
        pfn, deps = extract_manifest_from_seekable(io.BytesIO(archive))
        self.assertEqual(pfn, "12345678-1234-1234-1234-1234567890ab")
        self.assertEqual(deps, [])

        evil_utf16 = (
            '<?xml version="1.0" encoding="utf-16"?>'
            '<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            '<Deployment><App ProductID="{12345678-1234-1234-1234-1234567890AB}"/></Deployment>'
        ).encode("utf-16")
        evil_archive = _build_zip_bytes({"WMAppManifest.xml": evil_utf16})
        with self.assertRaises(ManifestParseError) as ctx:
            extract_manifest_from_seekable(io.BytesIO(evil_archive))
        self.assertEqual(ctx.exception.code, "unsafe_xml")

    def test_extract_prefers_appx_over_wmapp_manifest(self):
        archive = _build_zip_bytes(
            {
                "WMAppManifest.xml": b'<Deployment><App ProductID="{12345678-1234-1234-1234-1234567890AB}"/></Deployment>',
                "AppxManifest.xml": _appx_manifest_xml("Preferred.Appx", MS_PUBLISHER),
            }
        )
        pfn, deps = extract_manifest_from_seekable(io.BytesIO(archive))
        self.assertEqual(pfn, "Preferred.Appx_8wekyb3d8bbwe")
        self.assertEqual(deps, [])

    def test_extract_rejects_zip_bomb(self):
        oversized = b"A" * (1024 * 1024 + 32)
        archive = _build_zip_bytes({"AppxManifest.xml": oversized})
        with self.assertRaises(ManifestParseError) as ctx:
            extract_manifest_from_seekable(io.BytesIO(archive))
        self.assertEqual(ctx.exception.code, "bomb_limit")

    def test_extract_rejects_doctype_entity_xml(self):
        evil_xml = (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b'<Package><Identity Name="Bad.App" Publisher="CN=Test" Version="1.0.0.0"/></Package>'
        )
        archive = _build_zip_bytes({"AppxManifest.xml": evil_xml})
        with self.assertRaises(ManifestParseError) as ctx:
            extract_manifest_from_seekable(io.BytesIO(archive))
        self.assertEqual(ctx.exception.code, "unsafe_xml")

    @override_settings(
        LUNASPIRE_URL="https://spire.example.test",
        LUNASPIRE_SECRET_KEY="test-lunaspire-secret-key",
    )
    def test_extract_from_cdn_uses_range_without_full_download(self):
        archive = _build_zip_bytes(
            {
                "AppxManifest.xml": _appx_manifest_xml("Example.RangeApp", MS_PUBLISHER),
                "assets/padding.bin": b"\x01\x02\x03\x04" * 80000,
            },
            compress_type=zipfile.ZIP_STORED,
        )
        dist = type("DummyDist", (), {"pk": 11, "app_id": 7, "cdn_file_id": 555})()
        mock_session = _RangeMockSession(archive)

        pfn, deps = extract_manifest_from_cdn(dist, session=mock_session)
        self.assertEqual(pfn, "Example.RangeApp_8wekyb3d8bbwe")
        self.assertEqual(deps, [])
        self.assertLess(mock_session.bytes_served, len(archive) // 2)

        token_part = mock_session.calls[0]["url"].split("token=", 1)[1]
        claims = jwt.decode(token_part, "test-lunaspire-secret-key", algorithms=["HS256"])
        self.assertEqual(claims["type"], "cdn-download")
        self.assertEqual(claims["file_id"], 555)
        self.assertEqual(claims["app_id"], 7)

    @override_settings(
        LUNASPIRE_URL="//spire.example.test",
        LUNASPIRE_SECRET_KEY="test-lunaspire-secret-key",
    )
    def test_extract_from_cdn_200_fallback(self):
        archive = _build_zip_bytes(
            {"AppxManifest.xml": _appx_manifest_xml("Example.FullFallback", MS_PUBLISHER)}
        )
        dist = type("DummyDist", (), {"pk": 12, "app_id": 9, "cdn_file_id": 777})()
        mock_session = _RangeMockSession(archive, force_200=True)

        pfn, _ = extract_manifest_from_cdn(dist, session=mock_session)
        self.assertEqual(pfn, "Example.FullFallback_8wekyb3d8bbwe")
        self.assertTrue(mock_session.calls[0]["url"].startswith("https://spire.example.test/cdn/download?token="))


@override_settings(
    MEILISEARCH_ENABLED=False,
    LUNASPIRE_URL="https://spire.example.test",
    LUNASPIRE_SECRET_KEY="test-lunaspire-secret-key",
)
class BackfillWpPfnCommandTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create(username="backfill_owner", email="backfill@example.test")
        cls.wp10, _ = Platform.objects.get_or_create(
            code="windows_10_mobile", defaults={"name": "Windows 10 Mobile"}
        )
        cls.wp81, _ = Platform.objects.get_or_create(
            code="windows_phone_8_1", defaults={"name": "Windows Phone 8.1"}
        )
        cls.xp, _ = Platform.objects.get_or_create(
            code="windows_xp", defaults={"name": "Windows XP"}
        )

        cls.app = Application.objects.create(
            user=cls.user,
            title="Test Phone App",
            description="WP app for backfill test",
        )
        cls.app.platforms.add(cls.wp10, cls.wp81, cls.xp)

    def setUp(self):
        self.dist_target = Distribution.objects.create(
            app=self.app,
            platform=self.wp10,
            version="1.0.0",
            cdn_file_id=101,
        )
        self.dist_target.platforms.add(self.wp10)

        self.dist_m2m = Distribution.objects.create(
            app=self.app,
            platform=self.xp,
            version="1.1.0",
            cdn_file_id=102,
        )
        self.dist_m2m.platforms.add(self.wp81)

        self.dist_filled = Distribution.objects.create(
            app=self.app,
            platform=self.wp10,
            version="0.9.0",
            cdn_file_id=103,
            package_family_name="Existing.Package_8wekyb3d8bbwe",
        )
        self.dist_filled.platforms.add(self.wp10)

        self.dist_external = Distribution.objects.create(
            app=self.app,
            platform=self.wp10,
            version="0.8.0",
            url="https://external.example.test/pkg.appx",
        )
        self.dist_external.platforms.add(self.wp10)

        self.dist_xp = Distribution.objects.create(
            app=self.app,
            platform=self.xp,
            version="2.0.0",
            cdn_file_id=104,
        )
        self.dist_xp.platforms.add(self.xp)

    def test_dry_run_previews_targets_and_skips_filled_without_writing(self):
        out = io.StringIO()

        def fake_extract(dist, **kwargs):
            return f"App.File{dist.cdn_file_id}_8wekyb3d8bbwe", ["Microsoft.VCLibs.140.00"]

        with patch("apps.marketplace.management.commands.backfill_wp_pfn.extract_manifest_from_cdn", side_effect=fake_extract):
            call_command("backfill_wp_pfn", dry_run=True, stdout=out)

        text = out.getvalue()
        self.assertIn("missing PackageFamilyName: 3 (skipped 1 already filled)", text)
        self.assertIn(f"#{self.dist_target.pk}", text)
        self.assertIn(f"#{self.dist_m2m.pk}", text)
        self.assertIn(f"#{self.dist_external.pk}", text)
        self.assertNotIn(f"#{self.dist_filled.pk}", text)
        self.assertNotIn(f"#{self.dist_xp.pk}", text)
        self.assertIn("[DRY-RUN]", text)
        self.assertIn("would_update=2", text)
        self.assertIn("skipped_external=1", text)

        self.dist_target.refresh_from_db()
        self.dist_m2m.refresh_from_db()
        self.assertEqual(self.dist_target.package_family_name, "")
        self.assertEqual(self.dist_m2m.package_family_name, "")

    def test_prompt_abort_makes_no_changes(self):
        out = io.StringIO()
        with patch("builtins.input", return_value="n"):
            with patch("apps.marketplace.management.commands.backfill_wp_pfn.extract_manifest_from_cdn") as mock_extract:
                call_command("backfill_wp_pfn", stdout=out)

        mock_extract.assert_not_called()
        self.assertIn("Aborted without changes.", out.getvalue())
        self.dist_target.refresh_from_db()
        self.assertEqual(self.dist_target.package_family_name, "")

    def test_yes_updates_only_empty_cdn_wp_and_preserves_published(self):
        old_published = timezone.now() - timezone.timedelta(days=30)
        Distribution.objects.filter(pk=self.dist_target.pk).update(published=old_published)
        self.dist_target.refresh_from_db()

        def fake_extract(dist, **kwargs):
            if dist.pk == self.dist_m2m.pk:
                raise ManifestParseError("manifest_not_found", "manifest missing")
            return "Updated.App_8wekyb3d8bbwe", []

        out = io.StringIO()
        err = io.StringIO()
        with patch("apps.marketplace.management.commands.backfill_wp_pfn.extract_manifest_from_cdn", side_effect=fake_extract):
            call_command("backfill_wp_pfn", yes=True, stdout=out, stderr=err)

        text = out.getvalue()
        err_text = err.getvalue()
        self.assertIn("[UPDATED]", text)
        self.assertIn("[FAIL]", err_text)
        self.assertIn("updated=1, skipped_already_filled=1, skipped_external=1, failed=1", text)

        self.dist_target.refresh_from_db()
        self.dist_m2m.refresh_from_db()
        self.dist_filled.refresh_from_db()
        self.assertEqual(self.dist_target.package_family_name, "Updated.App_8wekyb3d8bbwe")
        self.assertEqual(self.dist_target.published, old_published)
        self.assertEqual(self.dist_m2m.package_family_name, "")
        self.assertEqual(self.dist_filled.package_family_name, "Existing.Package_8wekyb3d8bbwe")

    def test_invalid_limit_raises_command_error(self):
        with self.assertRaises(CommandError):
            call_command("backfill_wp_pfn", limit=0)
