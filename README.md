# CitySearch

Smart, specific, spatial search for exploring how urban features relate spatially (San Francisco).

## Project Layout

- `backend/` — Python 3.13 (`uv`) FastAPI server + spatial computation pipeline (`EPSG:26910` math, `EPSG:4326` GeoJSON export)
- `api/` — OpenAPI 3.1 spec (`openapi.json`) exported from FastAPI + generated TypeScript types (`src/schema.d.ts`)
- `frontend/` — Vanilla TypeScript + Vite + MapLibre GL JS viewer with collapsible presets, OSM / Location / Elevation / Environmental / Hazards layers, `AND`/`OR` compositing, hatched excludes, focus mode, and map inspector
- `data/cache/` — Local disk cache for Overpass/ArcGIS/DEM/transit/Taginfo/geocode data and computed layers (gitignored)

## Running Locally

### 1. Start the backend API

```bash
cd backend
uv sync
uv run citysearch serve
```

Interactive API docs are available at `http://127.0.0.1:8000/docs`.

### 2. Start the frontend

```bash
cd frontend
npm install
npm run dev
```

Vite runs at `http://localhost:5173` and proxies `/api/*` to `http://127.0.0.1:8000`.

### 3. Regenerate the API contract (after backend schema changes)

```bash
cd backend && uv run citysearch export-openapi
cd ../api && npm install && npm run generate
```
