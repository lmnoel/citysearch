from __future__ import annotations

import json
import logging
from typing import Any

import geopandas as gpd
from shapely import set_precision
from shapely.geometry import MultiPolygon, Polygon
from shapely.geometry.base import BaseGeometry

from citysearch.config import CityConfig, FilterRole
from citysearch.geometry import extract_polygonal

logger = logging.getLogger(__name__)


def _explode_polygons(geom: BaseGeometry) -> list[Polygon]:
    clean = extract_polygonal(geom)
    if clean.is_empty:
        return []
    if isinstance(clean, Polygon):
        return [clean]
    if isinstance(clean, MultiPolygon):
        return [p for p in clean.geoms if not p.is_empty]
    return []


def _to_export_gdf(
    geom_proj: BaseGeometry,
    city: CityConfig,
    layer_id: str,
    role: FilterRole,
) -> gpd.GeoDataFrame:
    if city.simplify_tolerance_m > 0:
        geom_proj = extract_polygonal(
            geom_proj.simplify(city.simplify_tolerance_m, preserve_topology=True)
        )
    polygons = _explode_polygons(geom_proj)
    if not polygons:
        return gpd.GeoDataFrame(
            {"layer_id": [], "role": [], "area_sqm": [], "geometry": []},
            geometry="geometry",
            crs=city.crs,
        ).to_crs(city.export_crs)

    gdf = gpd.GeoDataFrame(
        {
            "layer_id": [layer_id] * len(polygons),
            "role": [role] * len(polygons),
            "area_sqm": [round(p.area, 1) for p in polygons],
            "geometry": polygons,
        },
        geometry="geometry",
        crs=city.crs,
    )
    return gdf.to_crs(city.export_crs)


def _round_wgs84_coords(gdf: gpd.GeoDataFrame, decimals: int = 5) -> gpd.GeoDataFrame:
    if gdf.empty:
        return gdf
    grid = 10.0 ** (-decimals)
    out = gdf.copy()
    out["geometry"] = set_precision(out.geometry.to_numpy(), grid_size=grid)
    return out


def geom_to_geojson_dict(
    geom_proj: BaseGeometry,
    city: CityConfig,
    layer_id: str,
    role: FilterRole,
) -> tuple[dict[str, Any], int]:
    """Simplify in city.crs, explode to polygons, reproject to export_crs, return (FeatureCollection, count)."""
    export_gdf = _round_wgs84_coords(_to_export_gdf(geom_proj, city, layer_id, role), decimals=5)
    if export_gdf.empty:
        return {"type": "FeatureCollection", "features": []}, 0
    return json.loads(export_gdf.to_json(drop_id=True)), len(export_gdf)


def features_to_geojson_dict(
    features_proj: gpd.GeoDataFrame,
    city: CityConfig,
) -> dict[str, Any]:
    """Convert raw projected OSM source features (points/lines/polygons) to EPSG:4326 GeoJSON."""
    if features_proj.empty:
        return {"type": "FeatureCollection", "features": []}
    clean = features_proj[["geometry"]].copy()
    clean = clean[clean.geometry.notna() & ~clean.geometry.is_empty]
    if clean.empty:
        return {"type": "FeatureCollection", "features": []}
    if city.simplify_tolerance_m > 0:
        clean["geometry"] = clean.geometry.simplify(city.simplify_tolerance_m, preserve_topology=True)
        clean = clean[clean.geometry.notna() & ~clean.geometry.is_empty]
    export_gdf = _round_wgs84_coords(clean.to_crs(city.export_crs), decimals=5)
    return json.loads(export_gdf.to_json(drop_id=True))
