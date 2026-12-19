import csv
import io
import json
import os
import re
from pathlib import Path

import maxminddb
import requests
from django.core.management.base import BaseCommand, CommandError

from apps.user.services.asn import (
    _DATA_FILE,
    _resolve_asn_db_path,
    reset_asn_reader,
    reset_hosting_asn_cache,
)

DEFAULT_HOSTING_LIST_URL = (
    "https://raw.githubusercontent.com/brianhama/bad-asn-list/master/bad-asn-list.csv"
)


class Command(BaseCommand):
    help = "Updates local hosting ASNs list and optionally downloads an ASN MMDB database"

    def add_arguments(self, parser):
        parser.add_argument(
            "--hosting-list-url",
            default=DEFAULT_HOSTING_LIST_URL,
            help="URL of CSV/JSON/TXT list of hosting/bad ASNs to merge into hosting_asns.json",
        )
        parser.add_argument(
            "--skip-asn-list",
            action="store_true",
            help="Skip updating hosting_asns.json",
        )
        parser.add_argument(
            "--asn-mmdb-url",
            default="",
            help="Optional URL to download asn.mmdb (MaxMind GeoLite2-ASN or IPinfo Lite MMDB)",
        )

    def handle(self, *args, **options):
        if not options["skip_asn_list"]:
            self._update_hosting_list(options["hosting_list_url"])

        mmdb_url = str(options["asn_mmdb_url"] or "").strip()
        if mmdb_url:
            self._download_asn_mmdb(mmdb_url)

    def _update_hosting_list(self, url: str) -> None:
        resp = requests.get(url, timeout=15.0)
        resp.raise_for_status()
        parsed_asns: set[int] = set()
        text = resp.text.strip()

        if text.startswith("{") or text.startswith("["):
            payload = json.loads(text)
            items = payload.get("asns", []) if isinstance(payload, dict) else payload
            for item in items:
                cleaned = re.sub(r"^AS", "", str(item).strip(), flags=re.IGNORECASE)
                if cleaned.isdigit() and int(cleaned) > 0:
                    parsed_asns.add(int(cleaned))
        else:
            reader = csv.reader(io.StringIO(text))
            for row in reader:
                if not row:
                    continue
                first = re.sub(r"^AS", "", row[0].strip(), flags=re.IGNORECASE)
                if first.isdigit() and int(first) > 0:
                    parsed_asns.add(int(first))

        if not parsed_asns:
            raise CommandError("No valid ASN entries parsed from remote list.")

        existing = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
        merged = sorted(set(int(a) for a in existing.get("asns", []) if int(a) > 0) | parsed_asns)
        existing["asns"] = merged

        tmp_path = Path(f"{_DATA_FILE}.tmp")
        tmp_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, _DATA_FILE)
        reset_hosting_asn_cache()
        self.stdout.write(self.style.SUCCESS(f"Updated hosting_asns.json: {len(merged)} ASNs total."))

    def _download_asn_mmdb(self, url: str) -> None:
        target_path = _resolve_asn_db_path()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = Path(f"{target_path}.tmp")

        resp = requests.get(url, timeout=60.0, stream=True)
        resp.raise_for_status()
        with tmp_path.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    fh.write(chunk)

        try:
            with maxminddb.open_database(str(tmp_path), mode=maxminddb.MODE_AUTO) as reader:
                _ = reader.metadata()
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            raise CommandError(f"Downloaded file is not a valid MMDB database: {exc}") from exc

        os.replace(tmp_path, target_path)
        reset_asn_reader()
        self.stdout.write(self.style.SUCCESS(f"Installed valid ASN MMDB at {target_path}."))
