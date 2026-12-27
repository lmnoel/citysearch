from __future__ import annotations

import gzip
import io
import json
import logging
import os
import shutil
import tarfile
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote

import requests

logger = logging.getLogger(__name__)

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
GCS_JSON_API = "https://storage.googleapis.com"
BASE_SNAPSHOT_OBJECT = "base/san_francisco_base_v1.tar.gz"
MAX_TAR_BYTES = 400 * 1024 * 1024  # 400 MB extracted safety cap (incl. SF OSM SQLite store)
MAX_SOURCE_OBJ_BYTES = 16 * 1024 * 1024  # 16 MB gzipped safety cap
MAX_SOURCE_DECOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MB decompressed safety cap


def build_base_snapshot(cache_root: Path, out_path: Path) -> int:
    """Write compact base cache artifacts (excluding .graphml, .osm.pbf, overpass/, and computed layers) to out_path."""
    included = 0
    with out_path.open("wb") as raw_fh, tarfile.open(fileobj=raw_fh, mode="w:gz") as tf:
        processed = cache_root / "processed"
        if processed.is_dir():
            for path in sorted(processed.iterdir()):
                if not path.is_file() or path.name.startswith("."):
                    continue
                name = path.name
                if (
                    "_boundary_" in name
                    or "_land_boundary_" in name
                    or (name.endswith(".gpickle") and "_walk_" in name)
                ):
                    tf.add(path, arcname=f"processed/{name}")
                    included += 1
        osm_dir = cache_root / "osm"
        if osm_dir.is_dir():
            for path in sorted(osm_dir.iterdir()):
                if path.is_file() and path.name.endswith(".sqlite") and not path.name.startswith("."):
                    tf.add(path, arcname=f"osm/{path.name}")
                    included += 1
        for subdir in ("elevation", "transit", "hazards", "fog", "canopy"):
            sub = cache_root / subdir
            if sub.is_dir():
                for path in sorted(sub.iterdir()):
                    if path.is_file() and not path.name.startswith("."):
                        tf.add(path, arcname=f"{subdir}/{path.name}")
                        included += 1
    return included


class GCSCacheStore:
    """Zero-dependency GCS REST cache using Cloud Run's instance metadata token.

    Only activated when CITYSEARCH_GCS_BUCKET is set. The bucket must be private and
    accessible exclusively to the Cloud Run service account (trust boundary for .gpickle).
    """

    def __init__(self, bucket: str) -> None:
        self.bucket = bucket.strip()
        self._token_lock = threading.Lock()
        self._token: str | None = None
        self._token_expiry = 0.0

    def _get_token(self) -> str | None:
        now = time.monotonic()
        with self._token_lock:
            if self._token and now < self._token_expiry:
                return self._token
            try:
                resp = requests.get(
                    METADATA_TOKEN_URL,
                    headers={"Metadata-Flavor": "Google"},
                    timeout=3,
                )
                resp.raise_for_status()
                data = resp.json()
                token = str(data["access_token"])
                expires_in = int(data.get("expires_in", 300))
                self._token = token
                self._token_expiry = now + max(30, expires_in - 60)
                return token
            except (requests.exceptions.RequestException, KeyError, ValueError) as exc:
                logger.warning("GCS metadata token unavailable: %s", exc)
                return None

    def _headers(self, content_type: str | None = None) -> dict[str, str] | None:
        token = self._get_token()
        if not token:
            return None
        headers = {"Authorization": f"Bearer {token}"}
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def download_object(self, object_name: str, max_bytes: int) -> bytes | None:
        headers = self._headers()
        if headers is None:
            return None
        url = f"{GCS_JSON_API}/storage/v1/b/{quote(self.bucket, safe='')}/o/{quote(object_name, safe='')}"
        try:
            with requests.get(url, params={"alt": "media"}, headers=headers, stream=True, timeout=15) as resp:
                if resp.status_code == 404:
                    return None
                resp.raise_for_status()
                buf = bytearray()
                for chunk in resp.iter_content(chunk_size=65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        logger.warning("GCS object %s exceeded %d bytes cap; ignoring", object_name, max_bytes)
                        return None
                return bytes(buf)
        except requests.exceptions.RequestException as exc:
            logger.warning("GCS download failed for %s: %s", object_name, exc)
            return None

    def upload_object(self, object_name: str, data: bytes | io.BufferedReader, content_type: str = "application/octet-stream") -> bool:
        headers = self._headers(content_type=content_type)
        if headers is None:
            return False
        url = f"{GCS_JSON_API}/upload/storage/v1/b/{quote(self.bucket, safe='')}/o"
        try:
            resp = requests.post(
                url,
                params={"uploadType": "media", "name": object_name},
                headers=headers,
                data=data,
                timeout=30,
            )
            resp.raise_for_status()
            return True
        except requests.exceptions.RequestException as exc:
            logger.warning("GCS upload failed for %s: %s", object_name, exc)
            return False

    def pull_base_snapshot(self, cache_root: Path) -> bool:
        raw = self.download_object(BASE_SNAPSHOT_OBJECT, max_bytes=160 * 1024 * 1024)
        if raw is None:
            return False
        resolved_root = cache_root.resolve()
        resolved_root.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix=".base_tmp_", dir=resolved_root))
        staged_files: list[tuple[Path, Path]] = []
        total_bytes = 0
        try:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    rel_path = Path(member.name)
                    if rel_path.is_absolute() or ".." in rel_path.parts:
                        logger.warning("Skipping unsafe tar member path: %s", member.name)
                        continue
                    target = (resolved_root / rel_path).resolve()
                    if not str(target).startswith(str(resolved_root) + "/"):
                        logger.warning("Skipping unsafe tar member path: %s", member.name)
                        continue
                    total_bytes += member.size
                    if total_bytes > MAX_TAR_BYTES:
                        logger.warning("Base snapshot exceeded %d bytes extracted cap", MAX_TAR_BYTES)
                        return False
                    src = tf.extractfile(member)
                    if src is None:
                        continue
                    staged = (staging_dir / rel_path).resolve()
                    if not str(staged).startswith(str(staging_dir.resolve()) + "/"):
                        logger.warning("Skipping unsafe staged path: %s", member.name)
                        continue
                    staged.parent.mkdir(parents=True, exist_ok=True)
                    with staged.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    staged_files.append((staged, target))
            for staged, target in staged_files:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged, target)
            logger.info("Restored base snapshot from gs://%s/%s (%d bytes extracted)", self.bucket, BASE_SNAPSHOT_OBJECT, total_bytes)
            return True
        except (tarfile.TarError, OSError) as exc:
            logger.warning("Failed to unpack GCS base snapshot: %s", exc)
            return False
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    def push_base_snapshot(self, cache_root: Path) -> bool:
        """Archive compact base artifacts (excluding .graphml, overpass/, and computed layers)."""
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tmp:
                tmp_path = Path(tmp.name)
            included = build_base_snapshot(cache_root, tmp_path)
            if included == 0:
                return False
            size_mb = tmp_path.stat().st_size / 1024 / 1024
            with tmp_path.open("rb") as fh:
                ok = self.upload_object(BASE_SNAPSHOT_OBJECT, fh, content_type="application/gzip")
            if ok:
                logger.info("Uploaded base snapshot to gs://%s/%s (%d files, %.1f MB)", self.bucket, BASE_SNAPSHOT_OBJECT, included, size_mb)
            return ok
        except (tarfile.TarError, OSError) as exc:
            logger.warning("Failed to create GCS base snapshot: %s", exc)
            return False
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def get_source_geojson(self, src_key: str) -> dict | None:
        raw = self.download_object(f"sources/{src_key}.json.gz", max_bytes=MAX_SOURCE_OBJ_BYTES)
        if raw is None:
            return None
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
                decompressed = gz.read(MAX_SOURCE_DECOMPRESSED_BYTES + 1)
            if len(decompressed) > MAX_SOURCE_DECOMPRESSED_BYTES:
                logger.warning(
                    "GCS source cache %s exceeded %d bytes decompressed cap; ignoring",
                    src_key,
                    MAX_SOURCE_DECOMPRESSED_BYTES,
                )
                return None
            return json.loads(decompressed.decode("utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Failed to decode GCS source cache %s: %s", src_key, exc)
            return None

    def put_source_geojson_bytes(self, src_key: str, raw_bytes: bytes) -> None:
        payload = gzip.compress(raw_bytes, compresslevel=5)
        if len(payload) > MAX_SOURCE_OBJ_BYTES:
            logger.info("Skipping GCS upload for oversized source %s (%.1f MB)", src_key, len(payload) / 1024 / 1024)
            return
        self.upload_object(f"sources/{src_key}.json.gz", payload, content_type="application/gzip")

    def put_source_geojson(self, src_key: str, geojson_dict: dict) -> None:
        self.put_source_geojson_bytes(src_key, json.dumps(geojson_dict).encode("utf-8"))
