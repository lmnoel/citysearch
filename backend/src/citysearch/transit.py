from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path

import networkx as nx
import osmnx as ox
import requests
from pyproj import Transformer
from shapely import STRtree
from shapely.geometry import LineString

from citysearch.config import CityConfig

logger = logging.getLogger(__name__)

WALK_SPEED_MPS = 4.8 * 1000.0 / 3600.0  # 1.3333 m/s (80 m/min)
BOARD_PENALTY_S = 4.0 * 60.0  # 4 min assumed wait/boarding/transfer penalty

# Fallback speeds by route type (when no faster right-of-way way is matched).
ROUTE_SPEED_MPS: dict[str, float] = {
    "bus": 14.0 * 1000.0 / 3600.0,
    "trolleybus": 14.0 * 1000.0 / 3600.0,
    "tram": 12.0 * 1000.0 / 3600.0,
    "light_rail": 16.0 * 1000.0 / 3600.0,  # surface / shared street default
    "subway": 50.0 * 1000.0 / 3600.0,
    "train": 55.0 * 1000.0 / 3600.0,
}

# Upgraded speeds when a leg runs along a dedicated or grade-separated OSM way.
LIGHT_RAIL_TUNNEL_MPS = 38.0 * 1000.0 / 3600.0
BUS_DEDICATED_MPS = 24.0 * 1000.0 / 3600.0
BUS_EXPRESSWAY_MPS = 55.0 * 1000.0 / 3600.0

STOP_ROLES = {
    "stop",
    "stop_entry_only",
    "stop_exit_only",
    "platform",
    "platform_entry_only",
    "platform_exit_only",
}

OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]


class TransitFetchError(RuntimeError):
    """Raised when downloading OSM transit routes fails."""


def _overpass_post(query: str) -> dict:
    user_agent = os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")
    last_err: Exception | None = None
    for url in OVERPASS_MIRRORS:
        try:
            logger.info("Querying Overpass transit data from %s", url)
            response = requests.post(
                url,
                data={"data": query},
                headers={"User-Agent": user_agent},
                timeout=25,
            )
            response.raise_for_status()
            return response.json()
        except (requests.exceptions.RequestException, ValueError) as exc:
            logger.warning("Overpass mirror %s failed: %s", url, exc)
            last_err = exc
    raise TransitFetchError(f"Failed to download OSM transit data: {last_err}")


def _way_coords_proj(
    way_el: dict,
    node_coords: dict[int, tuple[float, float]],
    transformer: Transformer,
) -> list[tuple[float, float]]:
    coords: list[tuple[float, float]] = []
    for nid in way_el.get("nodes", []):
        ll = node_coords.get(int(nid))
        if ll is not None:
            x, y = transformer.transform(ll[0], ll[1])
            coords.append((float(x), float(y)))
    return coords


def _download_transit_routes(city: CityConfig, bounds_wgs84: list[float]) -> dict:
    """Fetch ordered stop sequences and right-of-way speed hints for SF transit routes."""
    min_lon, min_lat, max_lon, max_lat = bounds_wgs84
    bbox = f"{min_lat},{min_lon},{max_lat},{max_lon}"
    route_regex = "^(" + "|".join(ROUTE_SPEED_MPS.keys()) + ")$"

    # Fetch route relations, their member nodes, and grade-separated / bus-priority ways.
    routes_query = (
        f"[out:json][timeout:60];"
        f'relation["route"~"{route_regex}"]({bbox})->.routes;'
        f"(.routes;node(r.routes););"
        f"out body;"
    )
    row_query = (
        f"[out:json][timeout:60];"
        f"("
        f'way["railway"="light_rail"]["tunnel"="yes"]({bbox});'
        f'way["railway"="light_rail"]["railway:atc"="yes"]({bbox});'
        f'way["highway"="busway"]({bbox});'
        f'way["busway"~"^(lane|track|opposite_lane|opposite_track)$"]({bbox});'
        f'way["lanes:bus"]({bbox});'
        f'way["highway"~"^(motorway|motorway_link|trunk|trunk_link)$"]({bbox});'
        f")->.ways;"
        f"(.ways;node(w.ways););"
        f"out body;"
    )

    routes_data = _overpass_post(routes_query)
    row_data = _overpass_post(row_query)

    transformer = Transformer.from_crs("EPSG:4326", city.crs, always_xy=True)

    row_nodes: dict[int, tuple[float, float]] = {}
    row_ways: list[dict] = []
    for el in row_data.get("elements", []):
        if el.get("type") == "node" and "lon" in el and "lat" in el:
            row_nodes[int(el["id"])] = (float(el["lon"]), float(el["lat"]))
        elif el.get("type") == "way":
            row_ways.append(el)

    rail_fast_lines: list[LineString] = []
    bus_ded_lines: list[LineString] = []
    bus_exp_lines: list[LineString] = []

    for w in row_ways:
        coords = _way_coords_proj(w, row_nodes, transformer)
        if len(coords) < 2:
            continue
        line = LineString(coords)
        if line.length <= 0:
            continue
        t = w.get("tags", {})
        if t.get("railway") == "light_rail" and (
            t.get("tunnel") == "yes" or t.get("railway:atc") == "yes"
        ):
            rail_fast_lines.append(line)
        elif t.get("highway") in ("motorway", "motorway_link", "trunk", "trunk_link"):
            bus_exp_lines.append(line)
        elif (
            t.get("highway") == "busway"
            or t.get("busway") in ("lane", "track", "opposite_lane", "opposite_track")
            or "lanes:bus" in t
        ):
            bus_ded_lines.append(line)

    rail_fast_tree = STRtree(rail_fast_lines) if rail_fast_lines else None
    bus_ded_tree = STRtree(bus_ded_lines) if bus_ded_lines else None
    bus_exp_tree = STRtree(bus_exp_lines) if bus_exp_lines else None

    def classify_leg_speed(route_type: str, p1: tuple[float, float], p2: tuple[float, float]) -> tuple[float, str]:
        base = ROUTE_SPEED_MPS[route_type]
        leg = LineString([p1, p2])
        if leg.length <= 0:
            return base, "default"
        # Sample midpoint against 25m-buffered right-of-way ways.
        mid = leg.interpolate(0.5, normalized=True)
        probe = mid.buffer(25.0)
        if route_type == "light_rail" and rail_fast_tree is not None:
            if len(rail_fast_tree.query(probe, predicate="intersects")) > 0:
                return LIGHT_RAIL_TUNNEL_MPS, "tunnel"
        elif route_type in ("bus", "trolleybus"):
            if bus_exp_tree is not None and len(bus_exp_tree.query(probe, predicate="intersects")) > 0:
                # Only treat as expressway when stop spacing is highway-scale (>500m).
                if leg.length >= 500.0:
                    return BUS_EXPRESSWAY_MPS, "expressway"
            if bus_ded_tree is not None and len(bus_ded_tree.query(probe, predicate="intersects")) > 0:
                return BUS_DEDICATED_MPS, "busway"
        return base, "street"

    elements = routes_data.get("elements", [])
    node_coords: dict[int, tuple[float, float]] = {}
    for el in elements:
        if el.get("type") == "node" and "lon" in el and "lat" in el:
            node_coords[int(el["id"])] = (float(el["lon"]), float(el["lat"]))

    routes: list[dict] = []
    leg_counts: dict[str, int] = {}

    for el in elements:
        if el.get("type") != "relation":
            continue
        tags = el.get("tags", {})
        route_type = str(tags.get("route", ""))
        if route_type not in ROUTE_SPEED_MPS:
            continue

        stops: list[list[float]] = []
        seen_prev: int | None = None
        for member in el.get("members", []):
            if member.get("type") != "node":
                continue
            if str(member.get("role", "")) not in STOP_ROLES:
                continue
            nid = int(member["ref"])
            if nid == seen_prev or nid not in node_coords:
                continue
            lon, lat = node_coords[nid]
            if not (min_lon - 0.01 <= lon <= max_lon + 0.01 and min_lat - 0.01 <= lat <= max_lat + 0.01):
                continue
            x, y = transformer.transform(lon, lat)
            stops.append([nid, round(float(x), 1), round(float(y), 1)])
            seen_prev = nid

        if len(stops) < 2:
            continue

        leg_speeds: list[float] = []
        for idx in range(len(stops) - 1):
            p1 = (stops[idx][1], stops[idx][2])
            p2 = (stops[idx + 1][1], stops[idx + 1][2])
            speed_mps, kind = classify_leg_speed(route_type, p1, p2)
            leg_speeds.append(round(speed_mps, 3))
            label = f"{route_type}:{kind}"
            leg_counts[label] = leg_counts.get(label, 0) + 1

        routes.append({
            "id": int(el["id"]),
            "routeType": route_type,
            "ref": str(tags.get("ref", "")),
            "stops": stops,
            "legSpeedsMps": leg_speeds,
        })

    logger.info(
        "Extracted %d transit routes (%d tunnel/atc rail ways, %d busway ways, %d expressway ways); legs=%s",
        len(routes),
        len(rail_fast_lines),
        len(bus_ded_lines),
        len(bus_exp_lines),
        leg_counts,
    )
    return {"routes": routes, "legCounts": leg_counts}


def load_or_build_transit_routes(
    city: CityConfig,
    bounds_wgs84: list[float],
    cache_root: Path,
) -> list[dict]:
    transit_dir = cache_root / "transit"
    transit_dir.mkdir(parents=True, exist_ok=True)
    cache_path = transit_dir / f"{city.id}_routes_v2.json"

    if cache_path.exists():
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
        routes = payload["routes"] if isinstance(payload, dict) else payload
        logger.info("Loaded %d cached transit routes from %s", len(routes), cache_path.name)
        return routes

    payload = _download_transit_routes(city, bounds_wgs84)
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    return payload["routes"]


def build_combined_transit_graph(
    walk_graph_proj: nx.MultiDiGraph,
    routes: list[dict],
    *,
    undir: nx.MultiGraph | None = None,
) -> tuple[nx.DiGraph, set[int]]:
    """Build a directed travel-time graph (seconds) combining walk + right-of-way-aware OSM transit."""
    graph_undir = undir if undir is not None else ox.convert.to_undirected(walk_graph_proj)
    walk_nodes = set(graph_undir.nodes)

    combined = nx.DiGraph()
    for u, v, data in graph_undir.edges(data=True):
        length_m = float(data.get("length", 0.0))
        cost_s = length_m / WALK_SPEED_MPS
        prev = combined.get_edge_data(u, v)
        if prev is None or cost_s < prev["weight"]:
            combined.add_edge(u, v, weight=cost_s)
            combined.add_edge(v, u, weight=cost_s)

    stop_coords: dict[int, tuple[float, float]] = {}
    for route in routes:
        for osm_id, x, y in route["stops"]:
            if osm_id not in stop_coords:
                stop_coords[osm_id] = (x, y)

    if not stop_coords:
        return combined, walk_nodes

    stop_ids = list(stop_coords.keys())
    xs = [stop_coords[sid][0] for sid in stop_ids]
    ys = [stop_coords[sid][1] for sid in stop_ids]
    nearest_walk = ox.distance.nearest_nodes(walk_graph_proj, X=xs, Y=ys)
    stop_to_walk: dict[int, int] = {
        sid: int(wn) for sid, wn in zip(stop_ids, nearest_walk, strict=True)
    }

    transit_edges = 0
    transit_nodes = 0
    for route in routes:
        rel_id = route["id"]
        default_speed = ROUTE_SPEED_MPS[route["routeType"]]
        leg_speeds: list[float] = route.get("legSpeedsMps") or []
        stops = route["stops"]
        prev_rnode: tuple[str, int, int] | None = None
        prev_xy: tuple[float, float] | None = None

        for idx, (osm_id, x, y) in enumerate(stops):
            rnode = ("t", rel_id, idx)
            wnode = stop_to_walk[osm_id]
            combined.add_edge(wnode, rnode, weight=BOARD_PENALTY_S)
            combined.add_edge(rnode, wnode, weight=0.0)
            transit_nodes += 1

            if prev_rnode is not None and prev_xy is not None:
                dist_m = math.hypot(x - prev_xy[0], y - prev_xy[1])
                speed_mps = leg_speeds[idx - 1] if (idx - 1) < len(leg_speeds) else default_speed
                combined.add_edge(prev_rnode, rnode, weight=dist_m / speed_mps)
                transit_edges += 1

            prev_rnode = rnode
            prev_xy = (x, y)

    logger.info(
        "Built combined transit graph: %d walk nodes, %d route-stop nodes, %d transit legs",
        len(walk_nodes),
        transit_nodes,
        transit_edges,
    )
    return combined, walk_nodes
