from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

import geopandas as gpd
import requests
from shapely import union_all
from shapely.geometry import MultiPolygon
from shapely.geometry.base import BaseGeometry

from citysearch.config import CityConfig
from citysearch.geometry import clip_to_boundary, extract_polygonal

logger = logging.getLogger(__name__)

CANOPY_SERVICE_URL = (
    "https://jUJYIo9tSA7EHvfZ.svcs1.arcgis.com/jUJYIo9tSA7EHvfZ/arcgis/rest/services/"
    "Urban_Tree_Canopy_By_Census_Tract/FeatureServer/0/query"
)


class CanopyFetchError(RuntimeError):
    """Raised when downloading urban tree canopy data fails."""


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


def _load_canopy_gdf(
    city: CityConfig,
    land_boundary_proj: BaseGeometry,
    cache_root: Path,
) -> gpd.GeoDataFrame:
    canopy_dir = cache_root / "canopy"
    canopy_dir.mkdir(parents=True, exist_ok=True)
    cache_path = canopy_dir / f"{city.id}_tree_canopy_2022_v1.gpkg"

    if cache_path.exists():
        return gpd.read_file(cache_path)

    params = {
        "where": "STCOFIPS = '06075'",
        "outFields": "FIPS,PctCan22",
        "f": "geojson",
        "resultRecordCount": 1000,
    }

    logger.info("Fetching 2022 urban tree canopy census tracts for %s", city.name)
    try:
        response = requests.get(
            CANOPY_SERVICE_URL,
            params=params,
            headers={"User-Agent": os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")},
            timeout=30,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.exceptions.RequestException, ValueError) as exc:
        raise CanopyFetchError(f"Failed to download tree canopy data: {exc}") from exc

    features = payload.get("features") or []
    if not features:
        empty = gpd.GeoDataFrame(
            {"fips": [], "pct_canopy_22": [], "geometry": []},
            geometry="geometry",
            crs=city.crs,
        )
        _write_gpkg_atomic(empty, cache_path)
        return empty

    gdf_4326 = gpd.GeoDataFrame.from_features(features, crs="EPSG:4326")
    gdf_4326 = gdf_4326[gdf_4326.geometry.notna() & ~gdf_4326.geometry.is_empty]
    gdf_4326 = gdf_4326[gdf_4326["PctCan22"].notna()]
    gdf_proj = gpd.GeoDataFrame(
        {
            "fips": gdf_4326["FIPS"].astype(str),
            "pct_canopy_22": gdf_4326["PctCan22"].astype(float),
            "geometry": gdf_4326.geometry,
        },
        geometry="geometry",
        crs="EPSG:4326",
    ).to_crs(city.crs)
    gdf_proj["geometry"] = gdf_proj.geometry.apply(lambda g: clip_to_boundary(g, land_boundary_proj))
    gdf_proj = gdf_proj[~gdf_proj.geometry.is_empty]
    _write_gpkg_atomic(gdf_proj, cache_path)
    return gdf_proj


def fetch_canopy_geometry(
    min_canopy_pct: float | None,
    max_canopy_pct: float | None,
    city: CityConfig,
    land_boundary_proj: BaseGeometry,
    cache_root: Path,
) -> tuple[BaseGeometry, int]:
    """Return clipped union polygon for census tracts within the requested tree canopy % range."""
    gdf = _load_canopy_gdf(city, land_boundary_proj, cache_root)
    if gdf.empty:
        return MultiPolygon(), 0
    selected = gdf
    if min_canopy_pct is not None:
        selected = selected[selected["pct_canopy_22"] >= min_canopy_pct]
    if max_canopy_pct is not None:
        selected = selected[selected["pct_canopy_22"] <= max_canopy_pct]
    if selected.empty:
        return MultiPolygon(), 0
    merged = extract_polygonal(union_all(selected.geometry.to_list(), grid_size=0.5))
    return clip_to_boundary(merged, land_boundary_proj), len(selected)
