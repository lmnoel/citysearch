from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Generic, TypeVar

import geopandas as gpd
import networkx as nx
import osmnx as ox
import pandas as pd
from shapely import STRtree, difference, from_wkb, intersection, to_wkb, union_all
from shapely.geometry import MultiPolygon, Point
from shapely.geometry.base import BaseGeometry

from citysearch.cache import DiskCache, stable_key
from citysearch.canopy import fetch_canopy_geometry
from citysearch.config import CityConfig
from citysearch.elevation import CityElevationDEM, ElevationFetchError, load_city_dem
from citysearch.export import features_to_geojson_dict, geom_to_geojson_dict
from citysearch.fog import fetch_fog_geometry
from citysearch.gcs_cache import GCSCacheStore
from citysearch.hazards import fetch_hazard_geometry
from citysearch.geometry import (
    build_walk_node_index,
    clip_to_boundary,
    compute_network_isochrone,
    compute_radius_buffer,
    compute_transit_isochrone,
    extract_polygonal,
)
from citysearch.transit import (
    WALK_SPEED_MPS,
    build_combined_transit_graph,
    load_or_build_transit_routes,
)
from citysearch.osm import (
    fetch_boundary,
    fetch_land_boundary,
    fetch_walk_graph,
)
from citysearch.osm_store import LocalOsmStore, OsmExtractError, ensure_osm_store
from citysearch.schemas import (
    CanopyLayerRequest,
    CompositeRequest,
    CompositeResponse,
    ElevationLayerRequest,
    FogLayerRequest,
    FunnelStep,
    GeoJSONFeatureCollection,
    HazardLayerRequest,
    HealthResponse,
    LayerRequest,
    LayerResponse,
    LayerSourceRequest,
    LayerSourceResponse,
    LayerStats,
    OsmLayerRequest,
    PointLayerRequest,
)

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


class _LRUCache(Generic[_T]):
    """Small thread-safe bounded LRU cache for memory-capped single-instance deployments."""

    def __init__(self, max_items: int) -> None:
        self._max_items = max(1, max_items)
        self._items: OrderedDict[str, _T] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> _T | None:
        with self._lock:
            val = self._items.get(key)
            if val is not None:
                self._items.move_to_end(key)
            return val

    def set(self, key: str, value: _T) -> None:
        with self._lock:
            if key in self._items:
                self._items.move_to_end(key)
            self._items[key] = value
            while len(self._items) > self._max_items:
                self._items.popitem(last=False)

    def __contains__(self, key: str) -> bool:
        with self._lock:
            return key in self._items

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(1, int(raw))
    except ValueError:
        return default


class LayerNotFoundError(LookupError):
    """Raised when a composite references a layer ID not present in memory or disk cache."""


class QueryTooLargeError(ValueError):
    """Raised when an OSM query exceeds the configured source feature safety limit."""


class CitySearchService:
    """Long-lived San Francisco spatial service with in-memory walk graph and 2-tier disk cache."""

    def __init__(self, city: CityConfig, cache_dir: Path) -> None:
        self.city = city
        self._ephemeral_compute = _env_flag("CITYSEARCH_EPHEMERAL_CACHE", False)
        self._max_source_features = _env_int("CITYSEARCH_MAX_SOURCE_FEATURES", 25_000)
        gcs_bucket = os.environ.get("CITYSEARCH_GCS_BUCKET", "").strip()
        writes_per_hr = _env_int("CITYSEARCH_GCS_LAYER_WRITES_PER_HOUR", 200)
        self._gcs: GCSCacheStore | None = (
            GCSCacheStore(gcs_bucket, max_layer_writes_per_hour=writes_per_hr) if gcs_bucket else None
        )
        self.cache = DiskCache(cache_dir, refresh=False, ephemeral=self._ephemeral_compute)

        self._walk_lock = threading.Lock()
        self._dem_lock = threading.Lock()
        self._transit_lock = threading.Lock()
        self._osm_store_lock = threading.Lock()
        self._source_lock_pool = [threading.Lock() for _ in range(64)]

        if self._gcs is not None:
            self._gcs.pull_base_snapshot(self.cache.root)

        self._walk_graph: nx.MultiDiGraph | None = None
        self.boundary_wgs84, boundary_proj_gdf = fetch_boundary(city, self.cache)
        self.boundary_proj: BaseGeometry = extract_polygonal(boundary_proj_gdf.geometry.union_all())
        land_key = stable_key("land_boundary", city.place_query, city.crs, 10.0)
        cached_land = self.cache.load_gdf(f"{city.id}_land_boundary", land_key)
        cold_base = False
        if cached_land is not None:
            self.land_boundary_proj = extract_polygonal(cached_land.geometry.union_all())
        else:
            cold_base = True
            # Cold cache: walk-node density is required to distinguish SF land from ocean/bay polygons.
            wg = fetch_walk_graph(city, self.boundary_wgs84, self.cache)
            self._walk_graph = wg
            self.land_boundary_proj = extract_polygonal(
                fetch_land_boundary(
                    city,
                    self.boundary_wgs84,
                    self.boundary_proj,
                    wg,
                    self.cache,
                )
            )
            if self._gcs is not None:
                # Synchronous so Cloud Run CPU throttling cannot interrupt upload when permitted.
                self._gcs.push_base_snapshot(self.cache.root)
        self.city_area_sqkm: float = self.land_boundary_proj.area / 1_000_000.0
        bounds_series = gpd.GeoSeries([self.land_boundary_proj], crs=city.crs).to_crs(city.export_crs)
        self.bounds_wgs84: list[float] = [round(float(v), 6) for v in bounds_series.total_bounds]

        self._undir_graph: nx.MultiGraph | None = None
        self._walk_node_index: tuple[list[int], STRtree] | None = None
        self._dem: CityElevationDEM | None = None
        self._transit_graph: tuple[nx.DiGraph, set[int]] | None = None
        self._osm_store: LocalOsmStore | None = None

        max_cached = _env_int("CITYSEARCH_MAX_CACHED_LAYERS", 64)
        self._layer_cache: _LRUCache[tuple[BaseGeometry, int]] = _LRUCache(max_cached)
        self._geojson_cache: _LRUCache[tuple[dict, int, LayerStats]] = _LRUCache(max_cached)
        self._source_geojson_cache: _LRUCache[dict] = _LRUCache(min(max_cached, 24))
        self._composite_cache: _LRUCache[CompositeResponse] = _LRUCache(max_cached)

        logger.info(
            "CitySearchService ready for %s (%.2f km²; cold_base=%s, gcs=%s, ephemeral=%s)",
            city.name,
            self.city_area_sqkm,
            cold_base,
            bool(self._gcs),
            self._ephemeral_compute,
        )

    @property
    def walk_graph(self) -> nx.MultiDiGraph:
        return self._ensure_walk_graph()

    def _ensure_walk_graph(self) -> nx.MultiDiGraph:
        if self._walk_graph is not None:
            return self._walk_graph
        with self._walk_lock:
            if self._walk_graph is None:
                self._walk_graph = fetch_walk_graph(self.city, self.boundary_wgs84, self.cache)
        return self._walk_graph

    def _ensure_undir_graph(self) -> nx.MultiGraph:
        if self._undir_graph is not None:
            return self._undir_graph
        undir_name = f"{self.city.id}_walk_undir"
        undir_key = stable_key("walk_undir_v1", self.city.place_query, self.city.crs)
        with self._walk_lock:
            if self._undir_graph is None:
                t0 = time.perf_counter()
                cached = self.cache.load_graph(undir_name, undir_key)
                if cached is not None:
                    self._undir_graph = cached
                    logger.info(
                        "Loaded undirected walk graph cache (%d nodes, %d edges) in %.0fms",
                        len(self._undir_graph.nodes),
                        len(self._undir_graph.edges),
                        (time.perf_counter() - t0) * 1000.0,
                    )
                else:
                    if self._walk_graph is None:
                        self._walk_graph = fetch_walk_graph(self.city, self.boundary_wgs84, self.cache)
                    self._undir_graph = ox.convert.to_undirected(self._walk_graph)
                    if not self._ephemeral_compute:
                        self.cache.save_graph_pickle_only(undir_name, undir_key, self._undir_graph)
                    logger.info(
                        "Built undirected walk graph cache (%d nodes, %d edges) in %.0fms",
                        len(self._undir_graph.nodes),
                        len(self._undir_graph.edges),
                        (time.perf_counter() - t0) * 1000.0,
                    )
        return self._undir_graph

    def _ensure_walk_node_index(self) -> tuple[list[int], STRtree]:
        if self._walk_node_index is not None:
            return self._walk_node_index
        wg = self._ensure_walk_graph()
        with self._walk_lock:
            if self._walk_node_index is None:
                self._walk_node_index = build_walk_node_index(wg)
        return self._walk_node_index

    def _ensure_dem(self) -> CityElevationDEM:
        if self._dem is not None:
            return self._dem
        with self._dem_lock:
            if self._dem is None:
                self._dem = load_city_dem(self.city, self.land_boundary_proj, self.cache.root)
        return self._dem

    def _ensure_transit_graph(self) -> tuple[nx.DiGraph, set[int]]:
        if self._transit_graph is not None:
            return self._transit_graph
        wg = self._ensure_walk_graph()
        undir = self._ensure_undir_graph()
        with self._transit_lock:
            if self._transit_graph is None:
                routes = load_or_build_transit_routes(self.city, self.bounds_wgs84, self.cache.root)
                self._transit_graph = build_combined_transit_graph(wg, routes, undir=undir)
        return self._transit_graph

    def _ensure_osm_store(self) -> LocalOsmStore:
        if self._osm_store is not None:
            return self._osm_store
        with self._osm_store_lock:
            if self._osm_store is None:
                self._osm_store = ensure_osm_store(
                    self.city,
                    self.boundary_wgs84.geometry.union_all(),
                    self.cache.root,
                )
        return self._osm_store

    def warm_in_background(self) -> None:
        """Preload heavy caches after startup so /api/health returns immediately."""
        def _warm() -> None:
            try:
                self._ensure_osm_store()
            except OsmExtractError as exc:
                logger.warning("Background OSM store warmup failed: %s", exc)
            try:
                self._ensure_dem()
            except ElevationFetchError as exc:
                logger.warning("Background DEM warmup failed: %s", exc)
            try:
                self._ensure_undir_graph()
                self._ensure_walk_node_index()
            except Exception as exc:
                logger.warning("Background walk graph warmup failed: %s", exc)

        threading.Thread(target=_warm, name="citysearch-warmup", daemon=True).start()

    @staticmethod
    def _walk_distance_m(time_minutes: float | None, distance_m: float | None) -> float:
        if time_minutes is not None:
            return time_minutes * 60.0 * WALK_SPEED_MPS
        assert distance_m is not None
        return distance_m

    def _layer_meta_path(self, layer_id: str) -> Path:
        return self.cache.processed_dir / f"{self.city.id}_layer_{layer_id}.meta.json"

    def _layer_gpkg_name(self) -> str:
        return f"{self.city.id}_layer"

    def _save_computed_layer(self, layer_id: str, geom_proj: BaseGeometry, source_count: int) -> None:
        self._layer_cache.set(layer_id, (geom_proj, source_count))
        if not self._ephemeral_compute:
            gdf = (
                gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)
                if geom_proj.is_empty
                else gpd.GeoDataFrame({"geometry": [geom_proj]}, geometry="geometry", crs=self.city.crs)
            )
            self.cache.save_gdf(self._layer_gpkg_name(), layer_id, gdf)
            self._layer_meta_path(layer_id).write_text(
                json.dumps({"layerId": layer_id, "sourceFeatureCount": source_count}),
                encoding="utf-8",
            )
        # Uniform rule: cache every computed layer in GCS, bounded by hourly write budget, size cap, and lifecycle TTL.
        if self._gcs is not None:
            self._gcs.put_computed_layer(layer_id, to_wkb(geom_proj), source_count)

    def _load_computed_layer(self, layer_id: str) -> tuple[BaseGeometry, int] | None:
        mem = self._layer_cache.get(layer_id)
        if mem is not None:
            return mem
        if not self._ephemeral_compute:
            meta_path = self._layer_meta_path(layer_id)
            gdf = self.cache.load_gdf(self._layer_gpkg_name(), layer_id)
            if gdf is not None and meta_path.exists():
                geom_proj = MultiPolygon() if gdf.empty else extract_polygonal(gdf.geometry.union_all())
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                source_count = int(meta.get("sourceFeatureCount", 0))
                self._layer_cache.set(layer_id, (geom_proj, source_count))
                return geom_proj, source_count
        if self._gcs is not None:
            hit = self._gcs.get_computed_layer(layer_id)
            if hit is not None:
                wkb_bytes, source_count = hit
                try:
                    geom_proj = extract_polygonal(from_wkb(wkb_bytes))
                    self._layer_cache.set(layer_id, (geom_proj, source_count))
                    return geom_proj, source_count
                except ValueError as exc:
                    logger.warning("Invalid WKB in GCS layer cache %s: %s", layer_id, exc)
        return None

    def _stats(self, geom_proj: BaseGeometry, feature_count: int) -> LayerStats:
        area_sqkm = geom_proj.area / 1_000_000.0
        pct = (area_sqkm / self.city_area_sqkm * 100.0) if self.city_area_sqkm > 0 else 0.0
        return LayerStats(
            areaSqKm=round(area_sqkm, 3),
            percentOfCity=round(pct, 2),
            featureCount=feature_count,
        )

    def _export_layer_cached(
        self,
        layer_id: str,
        geom_proj: BaseGeometry,
        role: str,
    ) -> tuple[dict, LayerStats]:
        hit = self._geojson_cache.get(layer_id)
        if hit is not None:
            return hit[0], hit[2]
        geojson_dict, feature_count = geom_to_geojson_dict(geom_proj, self.city, layer_id, role)
        stats = self._stats(geom_proj, feature_count)
        self._geojson_cache.set(layer_id, (geojson_dict, feature_count, stats))
        return geojson_dict, stats

    def health(self) -> HealthResponse:
        elev_range = [self._dem.land_min_m, self._dem.land_max_m] if self._dem is not None else None
        return HealthResponse(
            name=self.city.name,
            crs=self.city.crs,
            exportCrs=self.city.export_crs,
            bounds=self.bounds_wgs84,
            areaSqKm=round(self.city_area_sqkm, 3),
            elevationRangeM=elev_range,
        )

    def create_layer(self, req: LayerRequest) -> LayerResponse:
        if req.kind == "osm":
            return self.compute_layer(req)
        if req.kind == "point":
            return self.compute_point_layer(req)
        if req.kind == "elevation":
            return self.compute_elevation_layer(req)
        if req.kind == "fog":
            return self.compute_fog_layer(req)
        if req.kind == "canopy":
            return self.compute_canopy_layer(req)
        if req.kind == "hazard":
            return self.compute_hazard_layer(req)
        raise ValueError(f"Unsupported layer kind: {req.kind}")

    def compute_elevation_layer(self, req: ElevationLayerRequest) -> LayerResponse:
        t0 = time.perf_counter()
        min_elev = round(req.minElevationM, 2) if req.minElevationM is not None else None
        max_elev = round(req.maxElevationM, 2) if req.maxElevationM is not None else None
        layer_id = stable_key(
            "elevation_v1",
            self.city.id,
            self.city.crs,
            min_elev,
            max_elev,
        )

        cached_entry = self._load_computed_layer(layer_id)
        if cached_entry is not None:
            geom_proj, source_count = cached_entry
            cached = True
        else:
            dem = self._ensure_dem()
            geom_proj = dem.range_polygon(
                city=self.city,
                land_boundary_proj=self.land_boundary_proj,
                min_elevation_m=min_elev,
                max_elevation_m=max_elev,
            )
            source_count = dem.tile_count
            self._save_computed_layer(layer_id, geom_proj, source_count)
            cached = False

        geojson_dict, stats = self._export_layer_cached(layer_id, geom_proj, "positive")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LayerResponse(
            layerId=layer_id,
            sourceFeatureCount=source_count,
            cached=cached,
            computeMs=round(elapsed_ms, 1),
            stats=stats,
            geometry=GeoJSONFeatureCollection.model_validate(geojson_dict),
        )

    def compute_hazard_layer(self, req: HazardLayerRequest) -> LayerResponse:
        t0 = time.perf_counter()
        layer_id = stable_key(
            "hazard_v2",
            self.city.id,
            self.city.crs,
            req.hazardType,
        )

        cached_entry = self._load_computed_layer(layer_id)
        if cached_entry is not None:
            geom_proj, source_count = cached_entry
            cached = True
        else:
            geom_proj, source_count = fetch_hazard_geometry(
                hazard_type=req.hazardType,
                city=self.city,
                land_boundary_proj=self.land_boundary_proj,
                cache_root=self.cache.root,
            )
            self._save_computed_layer(layer_id, geom_proj, source_count)
            cached = False

        geojson_dict, stats = self._export_layer_cached(layer_id, geom_proj, "negative")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LayerResponse(
            layerId=layer_id,
            sourceFeatureCount=source_count,
            cached=cached,
            computeMs=round(elapsed_ms, 1),
            stats=stats,
            geometry=GeoJSONFeatureCollection.model_validate(geojson_dict),
        )

    def compute_fog_layer(self, req: FogLayerRequest) -> LayerResponse:
        t0 = time.perf_counter()
        bands = sorted(set(req.bands))
        layer_id = stable_key(
            "fog_v1",
            self.city.id,
            self.city.crs,
            bands,
        )

        cached_entry = self._load_computed_layer(layer_id)
        if cached_entry is not None:
            geom_proj, source_count = cached_entry
            cached = True
        else:
            geom_proj, source_count = fetch_fog_geometry(
                bands=bands,
                city=self.city,
                land_boundary_proj=self.land_boundary_proj,
                cache_root=self.cache.root,
            )
            self._save_computed_layer(layer_id, geom_proj, source_count)
            cached = False

        geojson_dict, stats = self._export_layer_cached(layer_id, geom_proj, "positive")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LayerResponse(
            layerId=layer_id,
            sourceFeatureCount=source_count,
            cached=cached,
            computeMs=round(elapsed_ms, 1),
            stats=stats,
            geometry=GeoJSONFeatureCollection.model_validate(geojson_dict),
        )

    def compute_canopy_layer(self, req: CanopyLayerRequest) -> LayerResponse:
        t0 = time.perf_counter()
        min_pct = round(req.minCanopyPct, 2) if req.minCanopyPct is not None else None
        max_pct = round(req.maxCanopyPct, 2) if req.maxCanopyPct is not None else None
        layer_id = stable_key(
            "canopy_v1",
            self.city.id,
            self.city.crs,
            min_pct,
            max_pct,
        )

        cached_entry = self._load_computed_layer(layer_id)
        if cached_entry is not None:
            geom_proj, source_count = cached_entry
            cached = True
        else:
            geom_proj, source_count = fetch_canopy_geometry(
                min_canopy_pct=min_pct,
                max_canopy_pct=max_pct,
                city=self.city,
                land_boundary_proj=self.land_boundary_proj,
                cache_root=self.cache.root,
            )
            self._save_computed_layer(layer_id, geom_proj, source_count)
            cached = False

        geojson_dict, stats = self._export_layer_cached(layer_id, geom_proj, "positive")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LayerResponse(
            layerId=layer_id,
            sourceFeatureCount=source_count,
            cached=cached,
            computeMs=round(elapsed_ms, 1),
            stats=stats,
            geometry=GeoJSONFeatureCollection.model_validate(geojson_dict),
        )

    def compute_point_layer(self, req: PointLayerRequest) -> LayerResponse:
        t0 = time.perf_counter()
        lon = round(req.lon, 6)
        lat = round(req.lat, 6)
        edge_buffer = req.networkEdgeBufferM if req.distanceMode in ("network", "transit") else None
        budget_key = (
            ("min", round(req.timeMinutes, 3))
            if req.distanceMode == "transit"
            else ("m", round(self._walk_distance_m(req.timeMinutes, req.distanceM), 3))
            if req.distanceMode == "network"
            else ("m", round(req.distanceM or 0.0, 3))
        )
        layer_id = stable_key(
            "point_v3",
            self.city.id,
            self.city.crs,
            lon,
            lat,
            req.distanceMode,
            budget_key,
            round(edge_buffer, 3) if edge_buffer is not None else None,
        )

        point_proj = gpd.GeoDataFrame(
            {"geometry": [Point(lon, lat)]},
            geometry="geometry",
            crs="EPSG:4326",
        ).to_crs(self.city.crs)

        cached_entry = self._load_computed_layer(layer_id)
        if cached_entry is not None:
            geom_proj, source_count = cached_entry
            cached = True
        else:
            if req.distanceMode == "transit":
                assert req.timeMinutes is not None
                combined_graph, walk_nodes = self._ensure_transit_graph()
                raw = compute_transit_isochrone(
                    self._ensure_walk_graph(),
                    combined_graph,
                    walk_nodes,
                    point_proj,
                    time_minutes=req.timeMinutes,
                    walk_speed_mps=WALK_SPEED_MPS,
                    edge_buffer_m=req.networkEdgeBufferM,
                    undir=self._ensure_undir_graph(),
                    node_index=self._ensure_walk_node_index(),
                )
            elif req.distanceMode == "network":
                dist_m = self._walk_distance_m(req.timeMinutes, req.distanceM)
                raw = compute_network_isochrone(
                    self._ensure_walk_graph(),
                    point_proj,
                    distance_m=dist_m,
                    edge_buffer_m=req.networkEdgeBufferM,
                    undir=self._ensure_undir_graph(),
                    node_index=self._ensure_walk_node_index(),
                )
            else:
                assert req.distanceM is not None
                raw = compute_radius_buffer(point_proj, distance_m=req.distanceM)
            geom_proj = clip_to_boundary(raw, self.land_boundary_proj, boundary_valid=True)
            source_count = 1
            self._save_computed_layer(layer_id, geom_proj, source_count)
            cached = False

        geojson_dict, stats = self._export_layer_cached(layer_id, geom_proj, "positive")
        source_geojson = self._source_geojson_cache.get(layer_id)
        if source_geojson is None:
            source_geojson = features_to_geojson_dict(point_proj, self.city)
            self._source_geojson_cache.set(layer_id, source_geojson)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LayerResponse(
            layerId=layer_id,
            sourceFeatureCount=source_count,
            cached=cached,
            computeMs=round(elapsed_ms, 1),
            stats=stats,
            geometry=GeoJSONFeatureCollection.model_validate(geojson_dict),
            sourceGeometry=GeoJSONFeatureCollection.model_validate(source_geojson),
        )

    def _get_source_lock(self, key: str) -> threading.Lock:
        idx = int(key[:4], 16) % len(self._source_lock_pool)
        return self._source_lock_pool[idx]

    def _load_osm_source_features(
        self,
        tags: dict,
        min_area: float | None,
        route_stops,
    ) -> gpd.GeoDataFrame:
        # Both local dev and Cloud Run query the exact same local indexed OSM store (no Overpass runtime calls).
        store = self._ensure_osm_store()
        frames: list[gpd.GeoDataFrame] = []
        if tags:
            sql_cap = self._max_source_features if min_area is None else max(self._max_source_features, 200_000)
            try:
                tag_gdf = store.query_tags(tags, max_features=sql_cap)
            except OsmExtractError as exc:
                if str(exc).startswith("QUERY_TOO_LARGE:"):
                    count = int(str(exc).split(":", 1)[1])
                    raise QueryTooLargeError(
                        f"Query matched {count:,} features (limit {sql_cap:,}). Narrow your tags or set a minimum area."
                    ) from exc
                raise
            if not tag_gdf.empty:
                frames.append(tag_gdf[["geometry"]])
        if route_stops is not None:
            stop_gdf = store.query_route_stops(
                route_types=route_stops.routeTypes,
                ref_regex=route_stops.refRegex,
                network=route_stops.network,
            )
            if not stop_gdf.empty:
                frames.append(stop_gdf[["geometry"]])
        if not frames:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)
        combined = gpd.GeoDataFrame(
            pd.concat(frames, ignore_index=True),
            geometry="geometry",
            crs=self.city.crs,
        )
        if min_area is not None:
            combined = combined[combined.geometry.area >= min_area].copy()
        if len(combined) > self._max_source_features:
            raise QueryTooLargeError(
                f"Query matched {len(combined):,} features (limit {self._max_source_features:,}). Narrow your tags or set a minimum area."
            )
        return combined

    def _source_cache_key(
        self,
        tags: dict,
        route_stops,
    ) -> str:
        route_stops_key = (
            {
                "routeTypes": route_stops.routeTypes,
                "refRegex": route_stops.refRegex,
                "network": route_stops.network,
            }
            if route_stops is not None
            else None
        )
        return stable_key(
            "source_v2",
            self.city.id,
            self.city.crs,
            tags,
            None,
            route_stops_key,
        )

    @staticmethod
    def _source_geojson_cache_key(src_key: str, min_area: float | None) -> str:
        return stable_key("source_gj_v1", src_key, min_area)

    def load_layer_source(self, req: LayerSourceRequest) -> LayerSourceResponse:
        t0 = time.perf_counter()
        min_area = round(req.minAreaSqM, 2) if req.minAreaSqM is not None and req.minAreaSqM > 0 else None
        src_key = self._source_cache_key(req.tags, req.routeStops)
        gj_key = self._source_geojson_cache_key(src_key, min_area)
        cached = self._source_geojson_cache.get(gj_key)
        if cached is not None:
            return LayerSourceResponse(
                sourceFeatureCount=len(cached.get("features", [])),
                computeMs=round((time.perf_counter() - t0) * 1000.0, 1),
                sourceGeometry=GeoJSONFeatureCollection.model_validate(cached),
            )
        features_proj = self._load_osm_source_features(req.tags, min_area, req.routeStops)
        source_geojson = features_to_geojson_dict(features_proj, self.city)
        self._source_geojson_cache.set(gj_key, source_geojson)
        return LayerSourceResponse(
            sourceFeatureCount=len(features_proj),
            computeMs=round((time.perf_counter() - t0) * 1000.0, 1),
            sourceGeometry=GeoJSONFeatureCollection.model_validate(source_geojson),
        )

    def compute_layer(self, req: OsmLayerRequest) -> LayerResponse:
        t0 = time.perf_counter()
        edge_buffer = req.networkEdgeBufferM if req.distanceMode in ("network", "transit") else None
        min_area = round(req.minAreaSqM, 2) if req.minAreaSqM is not None and req.minAreaSqM > 0 else None
        budget_key = (
            ("min", round(req.timeMinutes, 3))
            if req.distanceMode == "transit"
            else ("m", round(self._walk_distance_m(req.timeMinutes, None), 3))
            if req.distanceMode == "network"
            else ("m", round(req.distanceM or 0.0, 3))
        )
        route_stops_key = (
            {
                "routeTypes": req.routeStops.routeTypes,
                "refRegex": req.routeStops.refRegex,
                "network": req.routeStops.network,
            }
            if req.routeStops is not None
            else None
        )
        src_key = self._source_cache_key(req.tags, req.routeStops)
        gj_key = self._source_geojson_cache_key(src_key, min_area)
        layer_id = stable_key(
            "layer_v4",
            self.city.id,
            self.city.crs,
            req.tags,
            req.distanceMode,
            budget_key,
            round(edge_buffer, 3) if edge_buffer is not None else None,
            None,
            min_area,
            route_stops_key,
        )

        cached_entry = self._load_computed_layer(layer_id)
        features_proj: gpd.GeoDataFrame | None = None
        if cached_entry is not None:
            geom_proj, source_count = cached_entry
            cached = True
            if req.includeSourceGeometry and source_count > 0 and gj_key not in self._source_geojson_cache:
                features_proj = self._load_osm_source_features(req.tags, min_area, req.routeStops)
        else:
            features_proj = self._load_osm_source_features(req.tags, min_area, req.routeStops)
            source_count = len(features_proj)
            if source_count == 0:
                geom_proj = MultiPolygon()
            elif req.distanceMode == "transit":
                assert req.timeMinutes is not None
                combined_graph, walk_nodes = self._ensure_transit_graph()
                raw = compute_transit_isochrone(
                    self._ensure_walk_graph(),
                    combined_graph,
                    walk_nodes,
                    features_proj,
                    time_minutes=req.timeMinutes,
                    walk_speed_mps=WALK_SPEED_MPS,
                    edge_buffer_m=req.networkEdgeBufferM,
                    undir=self._ensure_undir_graph(),
                    node_index=self._ensure_walk_node_index(),
                )
                geom_proj = clip_to_boundary(raw, self.land_boundary_proj, boundary_valid=True)
            elif req.distanceMode == "network":
                dist_m = self._walk_distance_m(req.timeMinutes, req.distanceM)
                raw = compute_network_isochrone(
                    self._ensure_walk_graph(),
                    features_proj,
                    distance_m=dist_m,
                    edge_buffer_m=req.networkEdgeBufferM,
                    undir=self._ensure_undir_graph(),
                    node_index=self._ensure_walk_node_index(),
                )
                geom_proj = clip_to_boundary(raw, self.land_boundary_proj, boundary_valid=True)
            else:
                assert req.distanceM is not None
                raw = compute_radius_buffer(features_proj, distance_m=req.distanceM)
                geom_proj = clip_to_boundary(raw, self.land_boundary_proj, boundary_valid=True)

            self._save_computed_layer(layer_id, geom_proj, source_count)
            cached = False

        geojson_dict, stats = self._export_layer_cached(layer_id, geom_proj, "positive")
        source_geojson: dict | None = None
        if req.includeSourceGeometry:
            source_geojson = self._source_geojson_cache.get(gj_key)
            if source_geojson is None:
                source_geojson = (
                    features_to_geojson_dict(features_proj, self.city)
                    if features_proj is not None and not features_proj.empty
                    else {"type": "FeatureCollection", "features": []}
                )
                self._source_geojson_cache.set(gj_key, source_geojson)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return LayerResponse(
            layerId=layer_id,
            sourceFeatureCount=source_count,
            cached=cached,
            computeMs=round(elapsed_ms, 1),
            stats=stats,
            geometry=GeoJSONFeatureCollection.model_validate(geojson_dict),
            sourceGeometry=(
                GeoJSONFeatureCollection.model_validate(source_geojson)
                if source_geojson is not None
                else None
            ),
        )

    def compute_composite(self, req: CompositeRequest) -> CompositeResponse:
        t0 = time.perf_counter()
        include_ids = list(dict.fromkeys(req.include))
        exclude_ids = list(dict.fromkeys(req.exclude))
        composite_id = stable_key(
            "composite_v2",
            include_ids,
            exclude_ids,
            req.includeMode,
        )
        cached_comp = self._composite_cache.get(composite_id)
        if cached_comp is not None:
            return cached_comp.model_copy(update={"computeMs": round((time.perf_counter() - t0) * 1000.0, 1)})

        loaded: dict[str, BaseGeometry] = {}
        missing: list[str] = []
        for layer_id in dict.fromkeys([*include_ids, *exclude_ids]):
            entry = self._load_computed_layer(layer_id)
            if entry is None:
                missing.append(layer_id)
            else:
                loaded[layer_id] = entry[0]
        if missing:
            raise LayerNotFoundError(f"Unknown layer ID(s): {', '.join(missing)}")

        funnel: list[FunnelStep] = []
        current: BaseGeometry = MultiPolygon()
        prev_area = 0.0

        for idx, layer_id in enumerate(include_ids):
            geom = loaded[layer_id]
            if idx == 0:
                current = geom
            elif req.includeMode == "and":
                if not current.is_empty:
                    current = extract_polygonal(intersection(current, geom, grid_size=0.5))
            else:
                current = extract_polygonal(union_all([current, geom], grid_size=0.5))

            area_sqkm = current.area / 1_000_000.0
            pct = (area_sqkm / self.city_area_sqkm * 100.0) if self.city_area_sqkm > 0 else 0.0
            funnel.append(FunnelStep(
                step="include",
                layerId=layer_id,
                areaSqKm=round(area_sqkm, 3),
                percentOfCity=round(pct, 2),
                deltaSqKm=round(area_sqkm - prev_area, 3),
            ))
            prev_area = area_sqkm

        for layer_id in exclude_ids:
            geom = loaded[layer_id]
            if not current.is_empty and not geom.is_empty:
                current = extract_polygonal(difference(current, geom, grid_size=0.5))
            area_sqkm = current.area / 1_000_000.0
            pct = (area_sqkm / self.city_area_sqkm * 100.0) if self.city_area_sqkm > 0 else 0.0
            funnel.append(FunnelStep(
                step="exclude",
                layerId=layer_id,
                areaSqKm=round(area_sqkm, 3),
                percentOfCity=round(pct, 2),
                deltaSqKm=round(area_sqkm - prev_area, 3),
            ))
            prev_area = area_sqkm

        geojson_dict, feature_count = geom_to_geojson_dict(current, self.city, composite_id, "composite")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        response = CompositeResponse(
            compositeId=composite_id,
            includeMode=req.includeMode,
            computeMs=round(elapsed_ms, 1),
            stats=self._stats(current, feature_count),
            funnel=funnel,
            geometry=GeoJSONFeatureCollection.model_validate(geojson_dict),
        )
        self._composite_cache.set(composite_id, response)
        return response
