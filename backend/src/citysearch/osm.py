from __future__ import annotations

import json
import logging
import os
import re

import geopandas as gpd
import networkx as nx
import osmnx as ox
import requests
from osmnx._errors import InsufficientResponseError
from shapely import STRtree, union_all
from shapely.geometry import MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import polygonize

from citysearch.cache import DiskCache, stable_key
from citysearch.config import CityConfig

logger = logging.getLogger(__name__)


MAX_OVERPASS_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MB raw JSON safety cap
OVERPASS_MAXSIZE_BYTES = 33_554_432  # 32 MB server-side Overpass memory cap
OVERPASS_TIMEOUT_S = 25

ox.settings.http_user_agent = os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")


class OverpassFetchError(RuntimeError):
    """Raised when querying Overpass fails."""


class OverpassTimeoutError(OverpassFetchError):
    """Raised when querying Overpass times out."""


def _largest_polygon(geom: BaseGeometry) -> BaseGeometry:
    if isinstance(geom, Polygon):
        return geom
    if isinstance(geom, MultiPolygon):
        return max(geom.geoms, key=lambda p: p.area)
    return geom


def fetch_boundary(city: CityConfig, cache: DiskCache) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Fetch city boundary and return (wgs84_gdf, projected_gdf)."""
    key = stable_key("boundary", city.place_query, city.crs, city.clip_to_largest_polygon)
    cached_proj = cache.load_gdf(f"{city.id}_boundary", key)
    cached_wgs84 = cache.load_gdf(f"{city.id}_boundary_wgs84", key)
    if cached_proj is not None:
        logger.info("Loaded boundary for %s from cache", city.name)
        wgs84 = cached_wgs84 if cached_wgs84 is not None else cached_proj.to_crs(city.export_crs)
        if cached_wgs84 is None:
            cache.save_gdf(f"{city.id}_boundary_wgs84", key, wgs84)
        return wgs84, cached_proj

    logger.info("Fetching boundary for %s (%s)", city.name, city.place_query)
    raw = ox.geocode_to_gdf(city.place_query)
    geom = raw.geometry.union_all()
    if city.clip_to_largest_polygon:
        geom = _largest_polygon(geom)

    boundary_wgs84 = gpd.GeoDataFrame({"geometry": [geom]}, geometry="geometry", crs="EPSG:4326")
    boundary_proj = boundary_wgs84.to_crs(city.crs)
    cache.save_gdf(f"{city.id}_boundary_wgs84", key, boundary_wgs84, persist_in_ephemeral=True)
    cache.save_gdf(f"{city.id}_boundary", key, boundary_proj, persist_in_ephemeral=True)
    return boundary_wgs84, boundary_proj


def fetch_walk_graph(
    city: CityConfig,
    boundary_wgs84: gpd.GeoDataFrame,
    cache: DiskCache,
) -> nx.MultiDiGraph:
    """Fetch the city walk network and cache it projected in city.crs."""
    polygon_wgs84 = boundary_wgs84.geometry.union_all()
    key = stable_key("walk_graph", city.place_query, city.crs)
    cached = cache.load_graph(f"{city.id}_walk", key)
    if cached is not None:
        logger.info("Loaded walk graph for %s from cache (%d nodes, %d edges)", city.name, len(cached.nodes), len(cached.edges))
        return cached

    logger.info("Fetching walk network for %s from OSMnx/Overpass...", city.name)
    prev_mem = ox.settings.overpass_memory
    prev_timeout = ox.settings.requests_timeout
    try:
        # Cold-start walk network can exceed the 32 MB per-query cap used for user OSM queries.
        ox.settings.overpass_memory = None
        ox.settings.requests_timeout = 120
        graph = ox.graph_from_polygon(polygon_wgs84, network_type="walk", simplify=True)
    finally:
        ox.settings.overpass_memory = prev_mem
        ox.settings.requests_timeout = prev_timeout
    graph_proj = ox.project_graph(graph, to_crs=city.crs)
    cache.save_graph(f"{city.id}_walk", key, graph_proj)
    logger.info("Fetched walk graph (%d nodes, %d edges)", len(graph_proj.nodes), len(graph_proj.edges))
    return graph_proj


def _escape_overpass_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def fetch_route_stop_features(
    city: CityConfig,
    route_types: list[str],
    ref_regex: str | None,
    network: str | None,
    boundary_wgs84: gpd.GeoDataFrame,
    cache: DiskCache,
) -> gpd.GeoDataFrame:
    """Fetch stop/platform nodes belonging to matching OSM transit route relations."""
    key = stable_key("route_stops", city.place_query, city.crs, route_types, ref_regex, network)
    cached = cache.load_gdf(f"{city.id}_routestops", key)
    if cached is not None:
        logger.info("Loaded %d cached route stops for %s", len(cached), key)
        return cached

    polygon_wgs84 = boundary_wgs84.geometry.union_all()
    min_lon, min_lat, max_lon, max_lat = polygon_wgs84.bounds
    bbox = f"{min_lat},{min_lon},{max_lat},{max_lon}"

    route_regex = "^(" + "|".join(re.escape(rt) for rt in route_types) + ")$"
    clauses = [f'["route"~"{_escape_overpass_str(route_regex)}"]']
    if ref_regex:
        clauses.append(f'["ref"~"{_escape_overpass_str(ref_regex)}"]')
    if network:
        clauses.append(f'["network"="{_escape_overpass_str(network)}"]')
    selector = "".join(clauses)

    query = (
        f"[out:json][timeout:{OVERPASS_TIMEOUT_S}][maxsize:{OVERPASS_MAXSIZE_BYTES}];"
        f"relation{selector}({bbox})->.routes;"
        f"("
        f'node(r.routes:"stop");'
        f'node(r.routes:"stop_entry_only");'
        f'node(r.routes:"stop_exit_only");'
        f'node(r.routes:"platform");'
        f'node(r.routes:"platform_entry_only");'
        f'node(r.routes:"platform_exit_only");'
        f");"
        f"out body;"
    )

    logger.info("Fetching route stop nodes (types=%s, refRegex=%s, network=%s)", route_types, ref_regex, network)
    try:
        with requests.post(
            "https://overpass-api.de/api/interpreter",
            data={"data": query},
            headers={"User-Agent": os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")},
            timeout=OVERPASS_TIMEOUT_S,
            stream=True,
        ) as response:
            response.raise_for_status()
            buf = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                buf.extend(chunk)
                if len(buf) > MAX_OVERPASS_RESPONSE_BYTES:
                    raise OverpassFetchError(
                        f"Overpass route-stops response exceeded {MAX_OVERPASS_RESPONSE_BYTES} bytes cap"
                    )
        elements = json.loads(bytes(buf).decode("utf-8")).get("elements", [])
    except requests.exceptions.Timeout as exc:
        raise OverpassTimeoutError(f"Overpass route-stops query timed out: {exc}") from exc
    except OverpassFetchError:
        raise
    except (requests.exceptions.RequestException, ValueError) as exc:
        raise OverpassFetchError(f"Overpass route-stops query failed: {exc}") from exc

    seen_ids: set[int] = set()
    points: list[Point] = []
    for el in elements:
        if el.get("type") != "node":
            continue
        node_id = el.get("id")
        if node_id in seen_ids:
            continue
        lon = el.get("lon")
        lat = el.get("lat")
        if lon is None or lat is None:
            continue
        pt = Point(float(lon), float(lat))
        if polygon_wgs84.contains(pt):
            seen_ids.add(node_id)
            points.append(pt)

    if not points:
        empty = gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=city.crs)
        cache.save_gdf(f"{city.id}_routestops", key, empty)
        return empty

    projected = gpd.GeoDataFrame({"geometry": points}, geometry="geometry", crs="EPSG:4326").to_crs(city.crs)
    cache.save_gdf(f"{city.id}_routestops", key, projected)
    logger.info("Fetched %d route stop nodes for %s", len(projected), key)
    return projected


def fetch_tags_features(
    city: CityConfig,
    tags: dict[str, bool | str | list[str]],
    boundary_wgs84: gpd.GeoDataFrame,
    cache: DiskCache,
) -> gpd.GeoDataFrame:
    """Fetch OSM features by canonical tag query (shared cache across layer distances/names)."""
    key = stable_key(
        "custom_features",
        city.place_query,
        city.crs,
        tags,
        None,
    )
    cached = cache.load_gdf(f"{city.id}_src", key)
    if cached is not None:
        logger.info("Loaded %d cached features for query %s", len(cached), key)
        return cached

    polygon_wgs84 = boundary_wgs84.geometry.union_all()
    logger.info("Fetching OSM features for tags=%s", tags)
    try:
        ox.settings.overpass_memory = OVERPASS_MAXSIZE_BYTES
        ox.settings.requests_timeout = OVERPASS_TIMEOUT_S
        features = ox.features_from_polygon(polygon_wgs84, tags=tags)
    except InsufficientResponseError:
        logger.info("No OSM features returned for tags=%s", tags)
        empty = gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=city.crs)
        cache.save_gdf(f"{city.id}_src", key, empty)
        return empty
    except requests.exceptions.Timeout as exc:
        raise OverpassTimeoutError(f"Overpass query timed out: {exc}") from exc
    except requests.exceptions.RequestException as exc:
        raise OverpassFetchError(f"Overpass query failed: {exc}") from exc

    features = features.reset_index(drop=True)[["geometry"]].copy()
    features = features[features.geometry.notna() & ~features.geometry.is_empty]

    projected = features.to_crs(city.crs)
    cache.save_gdf(f"{city.id}_src", key, projected)
    logger.info("Fetched %d features for query %s", len(projected), key)
    return projected


def fetch_land_boundary(
    city: CityConfig,
    boundary_wgs84: gpd.GeoDataFrame,
    boundary_proj: BaseGeometry,
    walk_graph: nx.MultiDiGraph | None,
    cache: DiskCache,
    min_node_density_per_sqkm: float = 10.0,
) -> BaseGeometry:
    """Clip a coastal city's admin boundary to land using OSM natural=coastline.

    Inland cities with no coastline features keep their original boundary.
    """
    key = stable_key("land_boundary", city.place_query, city.crs, min_node_density_per_sqkm)
    cached = cache.load_gdf(f"{city.id}_land_boundary", key)
    if cached is not None:
        logger.info("Loaded land boundary for %s from cache", city.name)
        return cached.geometry.union_all()

    polygon_wgs84 = boundary_wgs84.geometry.union_all()
    try:
        coastline = ox.features_from_polygon(polygon_wgs84, tags={"natural": "coastline"})
    except InsufficientResponseError:
        logger.info("No coastline features found for %s; keeping admin boundary", city.name)
        result_gdf = gpd.GeoDataFrame({"geometry": [boundary_proj]}, geometry="geometry", crs=city.crs)
        cache.save_gdf(f"{city.id}_land_boundary", key, result_gdf, persist_in_ephemeral=True)
        return boundary_proj

    coastline_proj = coastline.to_crs(city.crs)
    split_lines = [boundary_proj.boundary]
    island_polys: list[Polygon] = []

    for geom in coastline_proj.geometry:
        if geom is None or geom.is_empty:
            continue
        if isinstance(geom, Polygon):
            split_lines.append(geom.boundary)
            island_polys.append(geom)
        elif isinstance(geom, MultiPolygon):
            for part in geom.geoms:
                split_lines.append(part.boundary)
                island_polys.append(part)
        else:
            split_lines.append(geom)

    candidates = list(polygonize(union_all(split_lines)))
    if not candidates:
        return boundary_proj

    node_tree: STRtree | None = None
    if walk_graph is not None and len(walk_graph.nodes) > 0:
        node_pts = [Point(data["x"], data["y"]) for _, data in walk_graph.nodes(data=True)]
        node_tree = STRtree(node_pts)

    island_union = union_all(island_polys) if island_polys else MultiPolygon()
    land_polys: list[Polygon] = []

    for poly in candidates:
        area_sqkm = poly.area / 1_000_000.0
        if area_sqkm <= 0:
            continue
        if node_tree is not None:
            node_count = len(node_tree.query(poly, predicate="contains"))
            if (node_count / area_sqkm) >= min_node_density_per_sqkm:
                land_polys.append(poly)
                continue
        if not island_union.is_empty and poly.representative_point().within(island_union):
            land_polys.append(poly)

    if not land_polys:
        logger.warning("Coastline split yielded no land polygons for %s; keeping admin boundary", city.name)
        return boundary_proj

    land_geom = union_all(land_polys).intersection(boundary_proj)
    logger.info(
        "Clipped %s boundary from %.2f km² to %.2f km² land (%d polygons)",
        city.name,
        boundary_proj.area / 1_000_000.0,
        land_geom.area / 1_000_000.0,
        len(land_polys),
    )
    result_gdf = gpd.GeoDataFrame({"geometry": [land_geom]}, geometry="geometry", crs=city.crs)
    cache.save_gdf(f"{city.id}_land_boundary", key, result_gdf, persist_in_ephemeral=True)
    return land_geom
