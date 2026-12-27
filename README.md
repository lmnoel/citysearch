# CitySearch

**Where in San Francisco is a 5-minute walk from a park, near high quality transit, but not on a busy road?**

Most map apps help you get from A to B. Full GIS tools can answer questions like this, but they come with a steep learning curve and don't have all of the relevant data in one place. CitySearch lets you combine the features you care about — and the ones you want to avoid — directly on a map, and see how each filter narrows down the city.

Try it live at **[sf.logannoel.com](https://sf.logannoel.com)**.

![CitySearch walkthrough](docs/media/demo.gif)

## What you can do

### Include what you want, exclude what you don't
Pick features you want to be near (**Include**) and features you want to avoid (**Exclude**). CitySearch highlights the overlapping **Matching areas** and shows how much of San Francisco each filter keeps or cuts out.

![Matching areas with parks, high quality transit, busy roads, and liquefaction zones](docs/media/01-matching-areas.png)

### Start presets
Use the quick presets or expand the full menu to browse by category. Clicking any preset fills in the form so you can tweak it before adding.

Toggle **Focus** on **Matching areas** to fade individual layers out of the way and read the streets underneath.

![Expanded presets menu with Focus mode turned on](docs/media/02-presets-and-focus.png)

### Click anywhere to see why it matches
Click any spot on the map to get a quick breakdown of which layers cover that location and which ones rule it out.

![Click popup showing which layers match or exclude a location](docs/media/05-map-inspector.png)

## Layer types

### OSM
Create a filter layer based on any OpenStreetMap search for features like parks, cafes, groceries, bike lanes, roads, or transit stops — with live tag autocomplete. Filter by straight-line **Radius**, **Walk** time, or **Transit** time.

![OSM layers showing parks and cafes within walking distance](docs/media/layer-osm.png)

#### Advanced filters
Optionally narrow or expand OSM queries by:
- **Min area** — skip tiny polygons (e.g. skip traffic medians and micro parks from a park filter)
- **Walk edge buffer** — adjust how far around each reachable street is shaded for walk and transit times.
- **Transit route stops** — include stop and platform nodes from matching transit route relations, filtered by transit type, network, or route number pattern.

### Location
Search an address or drop a pin on the map, then explore how far you can reach from that spot by straight-line **Radius**, **Walk** time, or **Transit** time.

![Civic Center 20-minute transit reach across San Francisco](docs/media/04-transit-isochrone.png)

### Elevation
Filter by elevation above sea level to focus on flat streets or seek out hilltop views.

![Elevation layers showing low-lying areas and hilltops in San Francisco](docs/media/layer-elevation.png)

### Environmental
Combine **Summertime fog hours** ([Torregrosa et al., 2016](https://doi.org/10.1002/2015EA000119)) with **Tree canopy cover** ([CAL FIRE / USFS, 2022](https://www.arcgis.com/home/item.html?id=838ff3c888494bc3b823e1d21ebc2c25)) to find sunny, leafy neighborhoods.

![Environmental tab showing sunny and leafy neighborhoods](docs/media/03-environmental.png)

### Hazards
Include or exclude official natural hazard zones: earthquake liquefaction, earthquake landslides, tsunami evacuation areas, and 100-year flood zones.

![Natural hazard layers showing liquefaction and flood zones](docs/media/layer-hazards.png)

## Limitations

Transit and walk travel times are rough estimates meant for comparing neighborhoods, not exact trip planning:

- **No schedules or live data:** routes come from static OpenStreetMap data, so time-of-day frequencies, delays, and real-time traffic aren't modeled.
- **Fixed wait time:** every boarding or transfer assumes a flat **4-minute** wait, regardless of whether a line runs every 5 minutes or every 30.
- **Assumed average speeds:** travel between stops uses approximate speeds rather than timetables — walk `4.8 km/h` (doesn't slow down for hills or stairs), streetcar/cable car `12 km/h`, bus/trolleybus `14 km/h` (`24 km/h` in bus lanes, `55 km/h` on freeways for stop spacing ≥ 500 m), light rail `16 km/h` on streets (`38 km/h` in tunnels), subway `50 km/h`, and train `55 km/h`.
- **Straight-line legs:** distances between consecutive stops are measured straight-line, which slightly underestimates travel time on winding routes.

## Data sources

- **[OpenStreetMap](https://www.openstreetmap.org/)** — parks, cafes, groceries, bike lanes, roads, transit stops, and the walking/transit network (indexed locally from the [BBBike San Francisco extract](https://download.bbbike.org/osm/bbbike/SanFrancisco/SanFrancisco.osm.pbf) so searches stay fast and don't depend on live public servers)
- **[Terrarium terrain tiles](https://github.com/tilezen/joerd/blob/master/docs/formats.md#terrarium)** — elevation data (via AWS Open Data)
- **[Summertime fog (Torregrosa et al., 2016)](https://doi.org/10.1002/2015EA000119)** — June–September average daily fog hours (1999–2009)
- **[CAL FIRE / USFS Urban Tree Canopy (2022)](https://www.arcgis.com/home/item.html?id=838ff3c888494bc3b823e1d21ebc2c25)** — census-tract tree canopy cover
- **Hazards** — [CGS Seismic Hazard Zones](https://www.conservation.ca.gov/cgs/shzp) (liquefaction, landslide), [CGS Tsunami Maps](https://www.conservation.ca.gov/cgs/tsunami/maps), and [FEMA Flood Map Service Center](https://msc.fema.gov/portal/home) (100-year flood zones)
- **Autocomplete & geocoding** — [Taginfo](https://taginfo.openstreetmap.org/) and [Nominatim](https://nominatim.openstreetmap.org/)

## Running locally

### 1. Start the backend

```bash
cd backend
uv sync
uv run citysearch serve
```

API docs are available at `http://127.0.0.1:8000/docs`.

### 2. Start the frontend

```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`. Downloaded map data is cached locally in `data/cache/` so repeat searches stay fast.

### Option 2: Run with Docker

Build and run separate **frontend** (`nginx`, non-root, read-only) and **backend** (FastAPI, internal network only with a persistent cache volume) containers:

```bash
docker compose up --build
```

Open `http://localhost:8080`. The backend container is not exposed directly on the host — `nginx` serves the static app and proxies `/api/*` requests to it over the internal Docker network.

### Option 3: Deploy to Cloud Run (scale to zero, custom domain)

Run the deployment script with your GCP project ID (optional `CUSTOM_DOMAIN` maps a domain with free managed HTTPS):

```bash
GCP_PROJECT=your-project-id ./scripts/deploy_cloudrun.sh
# Or with a custom domain:
GCP_PROJECT=your-project-id CUSTOM_DOMAIN=your-domain.com ./scripts/deploy_cloudrun.sh

# Pre-seed the base San Francisco map cache once from your local data/cache/
GCP_PROJECT=your-project-id ./scripts/seed_gcs_base.sh
```

This builds `Dockerfile.cloudrun` (via `cloudbuild.yaml`, including a build-time smoke test) and deploys a single Cloud Run service capped at **1 instance** (both revision-level `--max-instances=1` and service-level `--max=1`), with `--min-instances=0 --concurrency=4 --cpu=1 --memory=2Gi --timeout=60`. It honors `$PORT`, serves the built frontend with security headers, disables `/docs` / `/openapi.json`, caps in-memory caches, and limits overly broad OSM queries.

A private Google Cloud Storage bucket stores:
- **`base/`** (read-only to Cloud Run) — the base San Francisco snapshot (walk network, elevation, transit, hazards, fog, tree canopy, and local OpenStreetMap search index) uploaded via `scripts/seed_gcs_base.sh`.
- **`layers/`** (write-once, 7-day auto-delete) — computed filter layers cached across restarts, capped by size and hourly write limits so costs stay bounded.

Set a Google Cloud Billing Budget alert to monitor usage, and add a short lifecycle rule on the Cloud Build staging bucket.

Local development and `docker compose up` have zero cloud dependencies — no GCP account, keys, or remote services are required.

## Repo layout

- `backend/` — Python (FastAPI) server and spatial calculations
- `frontend/` — TypeScript, Vite, and MapLibre map UI
- `api/` — Generated API types shared between backend and frontend
- `docs/media/` — Demo GIF and screenshots
