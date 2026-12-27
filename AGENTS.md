# CitySearch — Project Guide

San Francisco spatial filter explorer (`backend/`, `api/`, `frontend/`, `data/cache/`).

## Architecture & Invariants

- **CRS & accuracy:** Do all area, buffer, intersection, and minimum-area math in `EPSG:26910`. Simplify (`1.5 m`) and reproject to `EPSG:4326` (5 decimal places) **only** on export — never before computing stats or composites. Clip results to the coastline + walk-node-density land boundary (`119.059 km²`).
- **Source of truth for the API:** FastAPI/Pydantic models in `backend/src/citysearch/schemas.py`. After any backend schema or route change, regenerate the contract:
  ```bash
  uv --directory backend run citysearch export-openapi
  npm --prefix api run generate
  ```
- **API shape:** Keep the 7 unified endpoints (`/api/health`, `POST /api/layers` discriminated on `kind`: `osm | point | elevation | fog | canopy | hazard`, `POST /api/layers/source`, `POST /api/composites`, `GET /api/osm/keys`, `GET /api/osm/values`, `GET /api/geocode`).
- **Two-phase OSM loading:** Render raw features immediately via `POST /api/layers/source` while `POST /api/layers` (`includeSourceGeometry: false`) computes the shaded area.
- **No bimodal behaviors:** Keep local dev and production on the same code and data paths (e.g., both query the local SF OSM store rather than calling Overpass in one environment), and apply caching rules uniformly across all layers — do not introduce preset-only paths or unapproved thresholds (like skipping fast layers) unless explicitly asked.
- **Local OSM store:** Query all OSM tags and `routeStops` from `osm_store.py` (`data/cache/osm/san_francisco_osm_v1.sqlite`), not runtime Overpass. Keep `osmium` lazy-imported inside `build_osm_store()` so querying never loads it, and keep `libexpat1` installed in Docker images (`Dockerfile.cloudrun`, `backend/Dockerfile`).
- **Stateless backend:** Never persist user state on the server — all user state stays in browser `localStorage`. Backend disk caches are strictly transparent and disposable.

## Code & UX Rules

- **Never add comments on imports.**
- **No secrets or PII:** Never hardcode API keys, tokens, credentials, personal emails, or local home paths (`/Users/...`) in tracked files, `User-Agent` headers, screenshots, or commits. Keep all external integrations zero-auth or read from environment variables.
- **No magic presets:** Every preset field must map 1:1 to a visible, editable control in the layer builder.
- **Optional filters live in Advanced filters** and auto-expand when populated by a preset or `Edit`.
- **Presets:** Each preset's `name` must match its chip `label` verbatim. Prefix hazard presets with `Hazard:`. Hide featured quick-preset chips while the expanded drawer is open so presets aren't duplicated.
- **Layer roles & styling:**
  - Selecting **Hazards** under **Environmental** defaults Role to `Exclude`; all other selections default to `Include`.
  - Every `Exclude` layer always uses red (`#dc2626`) and the diagonal hatch pattern (`exclude-hatch` / `swatch-exclude`), whether preset or custom.
  - Display active layers with `Include` first, followed by `Exclude`.
  - Newly added layers default `visible: true` and `showBuffer: true`.
  - Distance mode options are ordered `Radius | Walk | Transit` (defaulting to `Radius`).
  - Reset `compositeFocus = false` on **Clear all** and whenever fewer than 2 ready layers or no `Include` layers remain.
- **Progressive UX:** Restore saved layers individually as each finishes (never block fast layers on the slowest one), defer hidden composite recomputes until re-enabled, and cancel stale composite requests with `AbortController`.

## Writing, UI Copy & README

- Use **plain, everyday English** in UI labels, tooltips, and `README.md`. Avoid internal/engineering/analytics jargon (`funnel`, `EPSG`, `Overpass`, `compositing`, `1D`, `regex`, `Key UX Flows`, clever slogans like `"stack what you want"`).
- Say **"features"** rather than **"things"** when describing map layers.
- Avoid putting **highly volatile UI details** (colors, exact preset counts, button placement, specific example stats) in `README.md` body prose.
- **Verify external links** before adding them (HTTP status or Crossref metadata — never guess URLs).
- **Respect user edits:** Re-read docs/files before editing if the user may have modified them directly.

## Performance & Caching

- Keep `walk_graph` (`.gpickle` + GraphML) and `DEM` lazy-loaded with background warmup (`warm_in_background()`) so `/api/health` responds immediately.
- Persist and reuse the cached `undir` graph (`_walk_undir_<key>.gpickle` via `save_graph_pickle_only`), `STRtree` node index, exported GeoJSON dicts, source GeoJSON dicts, and composites — avoid `ox.convert.to_undirected()` on the request path.
- **Cloud Run & GCS cache:** `base/` is read-only to the runtime SA (seeded from local cache via `scripts/seed_gcs_base.sh`, protecting the `.gpickle` trust boundary). Computed layers cache uniformly in `layers/{layer_id}.json.gz` as exact `EPSG:26910` WKB hex (no pickle), bounded by `200` writes/hour, `4 MB` compressed / `32 MB` decompressed, 7-day lifecycle TTL, and write-once IAM (`objectViewer` + `objectCreator` on `layers/` only).
- Use tight-bbox `scipy` EDT + `contourpy` (`_raster_buffer_segments`) for large walk-edge buffers rather than mass Shapely `union_all`.
- Keep existing disk cache keys stable (`layer_v4`, `custom_features`) unless intentionally invalidating cached layers.

## Verification & Dev Servers

- **Frontend check:** `npm --prefix frontend run build` (`tsc --noEmit && vite build`).
- **Verify new data sources empirically** (check real SF feature counts, null rates, CRS, and filters — e.g., ArcGIS layers sometimes include outside-area polygons).
- **Visually inspect screenshots** when changing map styling or README media.
- **Docker smoke test:** Keep the build-time `RUN` smoke test (executed as `USER citysearch`) in `Dockerfile.cloudrun` and `backend/Dockerfile` importing `osmium` and `citysearch.api:create_app` so missing native libs (like `libexpat.so.1`) fail the build before deploy.
- **Cloud Run cost cap:** Keep both revision-level (`--max-instances=1`) and service-level (`gcloud beta run services update --max=1`) caps set to `1` in `scripts/deploy_cloudrun.sh`.
- **Dev servers:** The user runs `cd backend && uv run citysearch serve` and `cd frontend && npm run dev` in their own terminals. **Remind them to restart the backend** whenever backend code changes (Vite auto-reloads the frontend).
