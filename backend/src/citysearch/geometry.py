from __future__ import annotations

import logging

import geopandas as gpd
import networkx as nx
import numpy as np
import osmnx as ox
from contourpy import FillType, contour_generator
from PIL import Image, ImageDraw
from scipy import ndimage
from shapely import STRtree
from shapely import buffer as shapely_buffer
from shapely import make_valid, union_all
from shapely.geometry import GeometryCollection, LineString, MultiPolygon, Point, Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import substring

logger = logging.getLogger(__name__)


def extract_polygonal(geom: BaseGeometry | None) -> BaseGeometry:
    """Normalize geometry to a valid Polygon or MultiPolygon (empty MultiPolygon if none)."""
    if geom is None or geom.is_empty:
        return MultiPolygon()
    if not geom.is_valid:
        geom = make_valid(geom)
    if isinstance(geom, (Polygon, MultiPolygon)):
        return geom
    if isinstance(geom, GeometryCollection):
        polys: list[Polygon] = []
        for part in geom.geoms:
            if isinstance(part, Polygon) and not part.is_empty:
                polys.append(part)
            elif isinstance(part, MultiPolygon):
                polys.extend(p for p in part.geoms if not p.is_empty)
        if not polys:
            return MultiPolygon()
        return union_all(polys)
    return MultiPolygon()


def clip_to_boundary(
    geom: BaseGeometry,
    boundary: BaseGeometry,
    *,
    boundary_valid: bool = False,
) -> BaseGeometry:
    if geom.is_empty or boundary.is_empty:
        return MultiPolygon()
    clean_boundary = boundary if boundary_valid else extract_polygonal(boundary)
    return extract_polygonal(extract_polygonal(geom).intersection(clean_boundary))


def _edge_linestring(graph: nx.MultiGraph, u: int, v: int, data: dict) -> LineString:
    geom = data.get("geometry")
    if isinstance(geom, LineString):
        return geom
    return LineString([
        (graph.nodes[u]["x"], graph.nodes[u]["y"]),
        (graph.nodes[v]["x"], graph.nodes[v]["y"]),
    ])


def _orient_from_node(line: LineString, node_x: float, node_y: float) -> LineString:
    node_pt = Point(node_x, node_y)
    start_dist = node_pt.distance(Point(line.coords[0]))
    end_dist = node_pt.distance(Point(line.coords[-1]))
    if end_dist < start_dist:
        return LineString(list(line.coords)[::-1])
    return line


def compute_radius_buffer(features_proj: gpd.GeoDataFrame, distance_m: float) -> BaseGeometry:
    """Compute dissolved Euclidean buffer in projected meters."""
    if features_proj.empty:
        return MultiPolygon()
    valid_geoms = [make_valid(g) if not g.is_valid else g for g in features_proj.geometry if g and not g.is_empty]
    if not valid_geoms:
        return MultiPolygon()
    buffered = shapely_buffer(valid_geoms, distance_m, quad_segs=6)
    return extract_polygonal(union_all(buffered, grid_size=0.25))


def build_walk_node_index(graph_proj: nx.MultiDiGraph) -> tuple[list[int], STRtree]:
    """Build reusable STRtree index over projected walk-graph nodes."""
    node_ids = list(graph_proj.nodes)
    node_pts = [Point(graph_proj.nodes[nid]["x"], graph_proj.nodes[nid]["y"]) for nid in node_ids]
    return node_ids, STRtree(node_pts)


def _resolve_source_nodes(
    graph_proj: nx.MultiDiGraph,
    features_proj: gpd.GeoDataFrame,
    polygon_margin_m: float = 25.0,
    node_index: tuple[list[int], STRtree] | None = None,
) -> set[int]:
    """Resolve walk-network seed nodes for features.

    Points/lines snap their centroid to the nearest walk node.
    Polygons seed every walk node inside or within polygon_margin_m of the polygon
    (falling back to the nearest node if none fall within range).
    """
    source_nodes: set[int] = set()
    is_poly = features_proj.geom_type.isin(["Polygon", "MultiPolygon"])
    point_like = features_proj[~is_poly]
    poly_like = features_proj[is_poly]

    if not point_like.empty:
        centroids = point_like.geometry.centroid
        nearest = ox.distance.nearest_nodes(
            graph_proj,
            X=centroids.x.to_list(),
            Y=centroids.y.to_list(),
        )
        source_nodes.update(nearest if hasattr(nearest, "__iter__") else [nearest])

    if not poly_like.empty:
        node_ids, tree = node_index if node_index is not None else build_walk_node_index(graph_proj)
        fallback_geoms: list[BaseGeometry] = []

        for geom in poly_like.geometry:
            if geom is None or geom.is_empty:
                continue
            search_area = geom.buffer(polygon_margin_m)
            hit_indices = tree.query(search_area, predicate="intersects")
            if len(hit_indices) > 0:
                for idx in hit_indices:
                    source_nodes.add(node_ids[int(idx)])
            else:
                fallback_geoms.append(geom.centroid)

        if fallback_geoms:
            nearest = ox.distance.nearest_nodes(
                graph_proj,
                X=[g.x for g in fallback_geoms],
                Y=[g.y for g in fallback_geoms],
            )
            source_nodes.update(nearest if hasattr(nearest, "__iter__") else [nearest])

    return source_nodes


MAX_RASTER_PIXELS = 4_000_000


def _raster_buffer_segments(segments: list[BaseGeometry], edge_buffer_m: float, cell_m: float = 6.0) -> BaseGeometry:
    """Fast Euclidean buffer union over line segments using tight-bbox EDT + contourpy."""
    minx = min(s.bounds[0] for s in segments)
    miny = min(s.bounds[1] for s in segments)
    maxx = max(s.bounds[2] for s in segments)
    maxy = max(s.bounds[3] for s in segments)
    pad = edge_buffer_m + cell_m * 2.0
    minx -= pad
    miny -= pad
    maxx += pad
    maxy += pad

    span_x = max(1.0, maxx - minx)
    span_y = max(1.0, maxy - miny)
    # Dynamically coarsen cell_m if the grid would exceed our pixel/RAM budget.
    min_cell_for_budget = float(np.sqrt((span_x * span_y) / MAX_RASTER_PIXELS))
    cell_m = max(cell_m, min_cell_for_budget)

    width = max(4, int(np.ceil(span_x / cell_m)))
    height = max(4, int(np.ceil(span_y / cell_m)))

    img = Image.new("1", (width, height), 0)
    draw = ImageDraw.Draw(img)
    inv = 1.0 / cell_m
    for seg in segments:
        coords = seg.coords
        pts = [((x - minx) * inv, (maxy - y) * inv) for x, y in coords]
        if len(pts) >= 2:
            draw.line(pts, fill=1, width=1)
        elif len(pts) == 1:
            draw.point(pts, fill=1)

    mask = np.asarray(img, dtype=bool)
    if not mask.any():
        return MultiPolygon()

    dist_m = ndimage.distance_transform_edt(~mask).astype(np.float32) * np.float32(cell_m)
    # Slight sub-cell adjustment offsets the 1-px rasterized centerline width.
    threshold_m = max(0.5, edge_buffer_m - 0.15 * cell_m)
    z_south_up = np.flipud(dist_m)
    xs = minx + (np.arange(width) + 0.5) * cell_m
    ys = miny + (np.arange(height) + 0.5) * cell_m

    cg = contour_generator(x=xs, y=ys, z=z_south_up, fill_type=FillType.OuterOffset)
    coords_list, offsets_list = cg.filled(-1.0, threshold_m)
    if not coords_list:
        return MultiPolygon()

    polys: list[Polygon] = []
    for coords, offsets in zip(coords_list, offsets_list, strict=True):
        if len(offsets) < 2:
            continue
        ext = coords[offsets[0] : offsets[1]]
        if len(ext) < 4:
            continue
        holes = [
            coords[offsets[k] : offsets[k + 1]]
            for k in range(1, len(offsets) - 1)
            if offsets[k + 1] - offsets[k] >= 4
        ]
        poly = Polygon(ext, holes)
        if not poly.is_empty and poly.area > 0:
            polys.append(poly)

    if not polys:
        return MultiPolygon()
    merged = polys[0] if len(polys) == 1 else MultiPolygon(polys)
    return extract_polygonal(merged)


def _buffer_reachable_walk_edges(
    undir: nx.MultiGraph,
    distances_m: dict[int, float],
    cutoff_m: float,
    edge_buffer_m: float,
) -> BaseGeometry:
    segments: list[BaseGeometry] = []
    seen_full_edges: set[tuple[int, int, int]] = set()

    for u, dist_u in distances_m.items():
        if u not in undir:
            continue
        remaining_u = cutoff_m - dist_u
        u_data = undir.nodes[u]
        for v, edge_dict in undir[u].items():
            for key, data in edge_dict.items():
                edge_id = (min(u, v), max(u, v), key)
                if edge_id in seen_full_edges:
                    continue
                edge_len = float(data.get("length", 0.0))
                line = _edge_linestring(undir, u, v, data)
                dist_v = distances_m.get(v)
                if dist_v is not None and (dist_u + edge_len <= cutoff_m or dist_v + edge_len <= cutoff_m):
                    segments.append(line)
                    seen_full_edges.add(edge_id)
                elif remaining_u > 0.0 and line.length > 0.0:
                    oriented = _orient_from_node(line, u_data["x"], u_data["y"])
                    cut_dist = min(oriented.length, remaining_u)
                    if cut_dist > 0.0:
                        part = substring(oriented, 0.0, cut_dist)
                        if not part.is_empty:
                            segments.append(part)

    if not segments:
        return MultiPolygon()

    logger.info("Buffering %d reachable walk-network segments by %.0fm...", len(segments), edge_buffer_m)
    if len(segments) <= 600:
        buffered = shapely_buffer(segments, edge_buffer_m, quad_segs=3)
        return extract_polygonal(union_all(buffered, grid_size=0.5))
    cell_m = 6.0 if edge_buffer_m >= 18.0 else max(2.0, edge_buffer_m / 3.0)
    return _raster_buffer_segments(segments, edge_buffer_m, cell_m=cell_m)


def compute_network_isochrone(
    graph_proj: nx.MultiDiGraph,
    features_proj: gpd.GeoDataFrame,
    distance_m: float,
    edge_buffer_m: float,
    *,
    undir: nx.MultiGraph | None = None,
    node_index: tuple[list[int], STRtree] | None = None,
) -> BaseGeometry:
    """Compute walk-network isochrone by buffering reachable edges (including partial edges)."""
    if features_proj.empty or len(graph_proj.nodes) == 0:
        return MultiPolygon()

    source_nodes = _resolve_source_nodes(graph_proj, features_proj, node_index=node_index)
    logger.info("Snapped %d features to %d unique walk-network nodes", len(features_proj), len(source_nodes))

    graph_undir: nx.MultiGraph = undir if undir is not None else ox.convert.to_undirected(graph_proj)
    distances: dict[int, float] = nx.multi_source_dijkstra_path_length(
        graph_undir,
        source_nodes,
        cutoff=distance_m,
        weight="length",
    )
    logger.info("Reached %d walk-network nodes within %.0fm", len(distances), distance_m)
    return _buffer_reachable_walk_edges(graph_undir, distances, distance_m, edge_buffer_m)


def compute_transit_isochrone(
    walk_graph_proj: nx.MultiDiGraph,
    combined_graph: nx.DiGraph,
    walk_nodes: set[int],
    features_proj: gpd.GeoDataFrame,
    time_minutes: float,
    walk_speed_mps: float,
    edge_buffer_m: float,
    *,
    undir: nx.MultiGraph | None = None,
    node_index: tuple[list[int], STRtree] | None = None,
) -> BaseGeometry:
    """Compute walk+transit travel-time isochrone using static OSM transit routes."""
    if features_proj.empty or len(walk_graph_proj.nodes) == 0:
        return MultiPolygon()

    source_nodes = _resolve_source_nodes(walk_graph_proj, features_proj, node_index=node_index)
    max_time_s = time_minutes * 60.0
    elapsed_s = nx.multi_source_dijkstra_path_length(
        combined_graph,
        source_nodes,
        cutoff=max_time_s,
        weight="weight",
    )
    walk_distances_m = {
        node: t_s * walk_speed_mps
        for node, t_s in elapsed_s.items()
        if node in walk_nodes
    }
    cutoff_m = max_time_s * walk_speed_mps
    logger.info(
        "Reached %d walk nodes within %.1f min transit (cutoff_m=%.0f)",
        len(walk_distances_m),
        time_minutes,
        cutoff_m,
    )
    graph_undir: nx.MultiGraph = undir if undir is not None else ox.convert.to_undirected(walk_graph_proj)
    return _buffer_reachable_walk_edges(graph_undir, walk_distances_m, cutoff_m, edge_buffer_m)
