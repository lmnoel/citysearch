#!/usr/bin/env bash
set -euo pipefail

# Build and upload the compact base cache snapshot from local data/cache/ to GCS.
# Required: CACHE_BUCKET or GCP_PROJECT (defaults bucket to <GCP_PROJECT>-citysearch-cache)
# Optional: CACHE_DIR (default: <repo>/data/cache), DRY_RUN=1 (build locally without uploading)

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CACHE_DIR="${CACHE_DIR:-${REPO_ROOT}/data/cache}"
DRY_RUN="${DRY_RUN:-0}"

if [[ -z "${CACHE_BUCKET:-}" ]]; then
  : "${GCP_PROJECT:?Set CACHE_BUCKET or GCP_PROJECT}"
  CACHE_BUCKET="${GCP_PROJECT}-citysearch-cache"
fi

if [[ ! -d "${CACHE_DIR}" ]]; then
  echo "Error: cache directory not found: ${CACHE_DIR}" >&2
  exit 1
fi

if [[ "${DRY_RUN}" != "1" ]]; then
  command -v gcloud >/dev/null 2>&1 || {
    echo "Error: gcloud CLI is not installed." >&2
    exit 1
  }
fi

ARCHIVE="$(mktemp -t citysearch_base_XXXXXX.tar.gz)"
trap 'rm -f "${ARCHIVE}"' EXIT

echo "Building base cache snapshot from '${CACHE_DIR}'..."
OBJECT_NAME="$(
  uv --directory "${REPO_ROOT}/backend" run python - "${CACHE_DIR}" "${ARCHIVE}" <<'PY'
import sys
from pathlib import Path

from citysearch.gcs_cache import BASE_SNAPSHOT_OBJECT, build_base_snapshot

cache_dir = Path(sys.argv[1])
archive_path = Path(sys.argv[2])
count = build_base_snapshot(cache_dir, archive_path)
if count == 0:
    print("Error: no base cache files found to archive.", file=sys.stderr)
    sys.exit(1)

processed = cache_dir / "processed"
has_boundary = processed.is_dir() and any("_boundary_" in p.name for p in processed.iterdir() if p.is_file())
has_land = processed.is_dir() and any("_land_boundary_" in p.name for p in processed.iterdir() if p.is_file())
has_walk = processed.is_dir() and any(
    p.name.endswith(".gpickle") and "_walk_" in p.name for p in processed.iterdir() if p.is_file()
)
osm_dir = cache_dir / "osm"
has_osm_store = osm_dir.is_dir() and any(p.name.endswith(".sqlite") for p in osm_dir.iterdir() if p.is_file())
missing = [name for name, ok in (("boundary", has_boundary), ("land_boundary", has_land), ("walk .gpickle", has_walk), ("osm .sqlite", has_osm_store)) if not ok]
if missing:
    print(f"Warning: missing recommended base files: {', '.join(missing)}", file=sys.stderr)

size_mb = archive_path.stat().st_size / 1024 / 1024
print(f"Archived {count} files ({size_mb:.1f} MB)", file=sys.stderr)
print(BASE_SNAPSHOT_OBJECT)
PY
)"

if [[ "${DRY_RUN}" == "1" ]]; then
  echo "DRY_RUN=1: skipping upload to gs://${CACHE_BUCKET}/${OBJECT_NAME}"
  exit 0
fi

echo "Uploading to gs://${CACHE_BUCKET}/${OBJECT_NAME}..."
gcloud storage cp "${ARCHIVE}" "gs://${CACHE_BUCKET}/${OBJECT_NAME}" \
  --content-type="application/gzip"
echo "Done. Verify with: gcloud storage ls -lh gs://${CACHE_BUCKET}/${OBJECT_NAME}"
