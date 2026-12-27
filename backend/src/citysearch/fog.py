from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path
from typing import Literal

import geopandas as gpd
import requests
from shapely import union_all
from shapely.geometry import MultiPolygon
from shapely.geometry.base import BaseGeometry

from citysearch.config import CityConfig
from citysearch.geometry import clip_to_boundary, extract_polygonal

logger = logging.getLogger(__name__)

FogBand = Literal["low", "moderate", "high"]

FOG_BAND_CLASS_CODES: dict[FogBand, int] = {
    "low": 2,       # 5 to 7.5 hours a day
    "moderate": 3,  # 7.5 to 10 hours a day
    "high": 4,      # 10 or more hours a day
}

FOG_SERVICE_URL = (
    "https://services8.arcgis.com/1KPhtIUf7Se5uLao/arcgis/rest/services/"
    "Summer_fog_and_redwood_stands_2026_12/FeatureServer/1/query"
)


class FogFetchError(RuntimeError):
    """Raised when downloading summertime fog data fails."""


def _write_gpkg_atomic(gdf: gpd.GeoDataFrame, cache_path: Path) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=cache_path.parent, suffix=".gpkg", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        gdf.to_file(tmp_path, driver="GPKG")
        os.replace(tmp_path, cache_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _load_fog_gdf(
    city: CityConfig,
    land_boundary_proj: BaseGeometry,
    cache_root: Path,
) -> gpd.GeoDataFrame:
    fog_dir = cache_root / "fog"
    fog_dir.mkdir(parents=True, exist_ok=True)
    cache_path = fog_dir / f"{city.id}_summer_fog_v1.gpkg"

    if cache_path.exists():
        return gpd.read_file(cache_path)

    bounds_4326 = gpd.GeoSeries([land_boundary_proj], crs=city.crs).to_crs("EPSG:4326").total_bounds
    min_lon, min_lat, max_lon, max_lat = (round(float(v), 5) for v in bounds_4326)
    params = {
        "where": "1=1",
        "geometry": f"{min_lon},{min_lat},{max_lon},{max_lat}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "Class_code,Class",
        "f": "geojson",
    }

    logger.info("Fetching summertime fog classes for %s", city.name)
    try:
        response = requests.get(
            FOG_SERVICE_URL,
            params=params,
            headers={"User-Agent": os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        raise FogFetchError(f"Failed to download summertime fog data: {exc}") from exc

    features = payload.get("features") or []
    if not features:
        empty = gpd.GeoDataFrame({"class_code": [], "geometry": []}, geometry="geometry", crs=city.crs)
        _write_gpkg_atomic(empty, cache_path)
        return empty

    gdf_4326 = gpd.GeoDataFrame.from_features(features, crs="EPSG:4326")
    gdf_4326 = gdf_4326[gdf_4326.geometry.notna() & ~gdf_4326.geometry.is_empty]
    gdf_proj = gpd.GeoDataFrame(
        {"class_code": gdf_4326["Class_code"].astype(int), "geometry": gdf_4326.geometry},
        geometry="geometry",
        crs="EPSG:4326",
    ).to_crs(city.crs)
    gdf_proj["geometry"] = gdf_proj.geometry.apply(lambda g: clip_to_boundary(g, land_boundary_proj))
    gdf_proj = gdf_proj[~gdf_proj.geometry.is_empty]
    _write_gpkg_atomic(gdf_proj, cache_path)
    return gdf_proj


def fetch_fog_geometry(
    bands: list[FogBand],
    city: CityConfig,
    land_boundary_proj: BaseGeometry,
    cache_root: Path,
) -> tuple[BaseGeometry, int]:
    """Return clipped union polygon for the selected summertime fog hour bands."""
    gdf = _load_fog_gdf(city, land_boundary_proj, cache_root)
    if gdf.empty:
        return MultiPolygon(), 0
    codes = {FOG_BAND_CLASS_CODES[b] for b in bands}
    selected = gdf[gdf["class_code"].isin(codes)]
    if selected.empty:
        return MultiPolygon(), 0
    merged = extract_polygonal(union_all(selected.geometry.to_list(), grid_size=0.5))
    return clip_to_boundary(merged, land_boundary_proj), len(selected)
