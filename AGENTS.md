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
- **Stateless backend:** Never persist user state on the server — all user state stays in browser `localStorage`. Backend disk caches are strictly transparent and disposable.

## Code & UX Rules

- **Never add comments on imports.**
- **No secrets or PII:** Never hardcode API keys, tokens, credentials, personal emails, or local home paths (`/Users/...`) in tracked files, `User-Agent` headers, screenshots, or commits. Keep all external integrations zero-auth or read from environment variables.
- **No magic presets:** Every preset field must map 1:1 to a visible, editable control in the layer builder.
- **Optional filters live in Advanced filters** and auto-expand when populated by a preset or `Edit`.
- **Presets:** Each preset's `name` must match its chip `label` verbatim. Prefix hazard presets with `Hazard:`. Hide featured quick-preset chips while the expanded drawer is open so presets aren't duplicated.
- **Layer roles & styling:**
  - Clicking the **Hazards** tab defaults Role to `Exclude`; all other tabs default to `Include`.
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
- Reuse cached `undir` graph, polygon `STRtree` node index, exported GeoJSON dicts, source GeoJSON dicts, and composites — never call `ox.convert.to_undirected()` per request.
- Use tight-bbox `scipy` EDT + `contourpy` (`_raster_buffer_segments`) for large walk-edge buffers rather than mass Shapely `union_all`.
- Keep existing disk cache keys stable (`layer_v4`, `custom_features`) unless intentionally invalidating cached layers.

## Verification & Dev Servers

- **Frontend check:** `npm --prefix frontend run build` (`tsc --noEmit && vite build`).
- **Verify new data sources empirically** (check real SF feature counts, null rates, CRS, and filters — e.g., ArcGIS layers sometimes include outside-area polygons).
- **Visually inspect screenshots** when changing map styling or README media.
- **Dev servers:** The user runs `cd backend && uv run citysearch serve` and `cd frontend && npm run dev` in their own terminals. **Remind them to restart the backend** whenever backend code changes (Vite auto-reloads the frontend).
