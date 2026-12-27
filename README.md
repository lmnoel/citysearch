# CitySearch

Smart, specific, spatial search for exploring how urban features relate spatially (San Francisco).

![CitySearch interactive walkthrough](docs/media/demo.gif)

## Key UX Flows

### 1. Combine Include & Exclude layers with an area funnel
Stack **Include** layers (parks, high quality transit, cafes, tree canopy, etc.) with red hatched **Exclude** layers (busy roads, highways, emergency vehicles, liquefaction, flood zones) to compute exact **Matching areas** (`AND` / `OR`) in `EPSG:26910` with a step-by-step area funnel.

![Matching areas with Parks, High quality transit, Avoid busy roads, and Hazard: Liquefaction](docs/media/01-matching-areas.png)

### 2. Browse categorized presets & toggle Focus mode
Quick-access presets sit in a compact bottom row (`Parks`, `High quality transit`, `Avoid busy roads`) with an expandable **All (17)** drawer grouped into **Amenities**, **Transportation**, **Elevation**, **Environmental**, and **Negatives**. Every preset maps 1:1 to editable builder controls. Toggle **Focus** on **Matching areas** to dim individual layers while inspecting streets underneath.

![Expanded categorized presets drawer with Focus mode enabled](docs/media/02-presets-and-focus.png)

### 3. Click anywhere to inspect matches
Click any spot on the map to see a breakdown of which active layers match or exclude that exact location.

![Map inspector popup showing matching and excluding layers for a clicked location](docs/media/05-map-inspector.png)

### 4. Filter by San Francisco microclimate & greenery
Under **Environmental**, combine **Summertime fog hours** (Torregrosa et al., 2016) with **Tree canopy cover** (CAL FIRE / USFS 2022, 60 cm NAIP by census tract) — for example, sunny and leafy neighborhoods (`5.6 km²`, 4.7% of SF).

![Environmental tab showing Avoid fog intersected with High tree canopy](docs/media/03-environmental.png)

### 5. Explore walk & transit travel-time reach
Drop a pin or search an address under **Location**, then switch between **Radius**, **Walk**, and right-of-way-aware **Transit** travel times (e.g., 20 minutes from Civic Center).

![Civic Center 20-minute transit isochrone across San Francisco](docs/media/04-transit-isochrone.png)

## Project Layout

- `backend/` — Python 3.13 (`uv`) FastAPI server + spatial computation pipeline (`EPSG:26910` math, `EPSG:4326` GeoJSON export)
- `api/` — OpenAPI 3.1 spec (`openapi.json`) exported from FastAPI + generated TypeScript types (`src/schema.d.ts`)
- `frontend/` — Vanilla TypeScript + Vite + MapLibre GL JS viewer with collapsible presets, OSM / Location / Elevation / Environmental / Hazards layers, `AND`/`OR` compositing, hatched excludes, focus mode, and map inspector
- `docs/media/` — README walkthrough GIF and screenshots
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
