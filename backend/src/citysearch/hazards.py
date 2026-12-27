from __future__ import annotations

import logging
from dataclasses import dataclass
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

HazardType = Literal["liquefaction", "landslide", "tsunami", "flood"]


class HazardFetchError(RuntimeError):
    """Raised when downloading hazard zone polygons fails."""


@dataclass(frozen=True)
class HazardSourceSpec:
    id: HazardType
    name: str
    url: str
    where: str = "1=1"
    max_allowable_offset: str | None = None
    out_fields: str = "OBJECTID"


HAZARD_SOURCES: dict[HazardType, HazardSourceSpec] = {
    "liquefaction": HazardSourceSpec(
        id="liquefaction",
        name="Earthquake liquefaction zones (CGS)",
        url="https://services2.arcgis.com/zr3KAIbsRSUyARHG/arcgis/rest/services/CGS_Liquefaction_Zones/FeatureServer/0/query",
        max_allowable_offset="0.00002",
    ),
    "landslide": HazardSourceSpec(
        id="landslide",
        name="Earthquake landslide zones (CGS)",
        url="https://services2.arcgis.com/zr3KAIbsRSUyARHG/arcgis/rest/services/CGS_Landslide_Zones/FeatureServer/0/query",
        max_allowable_offset="0.00002",
    ),
    "tsunami": HazardSourceSpec(
        id="tsunami",
        name="Tsunami hazard areas (CGS / Cal OES)",
        url="https://services2.arcgis.com/zr3KAIbsRSUyARHG/arcgis/rest/services/CA_Tsunami_Hazard_Area/FeatureServer/0/query",
        where="Evacuate = 'Yes, Tsunami Hazard Area'",
        out_fields="OBJECTID,Evacuate",
        max_allowable_offset="0.00003",
    ),
    "flood": HazardSourceSpec(
        id="flood",
        name="100-year flood zones (FEMA NFHL)",
        url="https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/28/query",
        where="SFHA_TF = 'T'",
        out_fields="FLD_ZONE,SFHA_TF",
        max_allowable_offset="0.00002",
    ),
}


def fetch_hazard_geometry(
    hazard_type: HazardType,
    city: CityConfig,
    land_boundary_proj: BaseGeometry,
    cache_root: Path,
) -> tuple[BaseGeometry, int]:
    """Fetch, cache, project, and clip official hazard zone polygons for the city."""
    spec = HAZARD_SOURCES[hazard_type]
    hazards_dir = cache_root / "hazards"
    hazards_dir.mkdir(parents=True, exist_ok=True)
    cache_path = hazards_dir / f"{city.id}_{hazard_type}.gpkg"

    if cache_path.exists():
        gdf = gpd.read_file(cache_path)
        if gdf.empty:
            return MultiPolygon(), 0
        return extract_polygonal(gdf.geometry.union_all()), len(gdf)

    bounds_4326 = gpd.GeoSeries([land_boundary_proj], crs=city.crs).to_crs("EPSG:4326").total_bounds
    min_lon, min_lat, max_lon, max_lat = (round(float(v), 5) for v in bounds_4326)
    envelope = f"{min_lon},{min_lat},{max_lon},{max_lat}"

    all_features: list[dict] = []
    offset = 0
    page_size = 1000

    logger.info("Fetching hazard layer '%s' from %s", hazard_type, spec.url)
    while True:
        params: dict[str, str | int] = {
            "where": spec.where,
            "geometry": envelope,
            "geometryType": "esriGeometryEnvelope",
            "inSR": "4326",
            "spatialRel": "esriSpatialRelIntersects",
            "outFields": spec.out_fields,
            "f": "geojson",
            "resultOffset": offset,
            "resultRecordCount": page_size,
        }
        if spec.max_allowable_offset is not None:
            params["maxAllowableOffset"] = spec.max_allowable_offset

        try:
            response = requests.get(spec.url, params=params, timeout=60)
            response.raise_for_status()
            payload = response.json()
        except (requests.exceptions.RequestException, ValueError) as exc:
            raise HazardFetchError(f"Failed to fetch {hazard_type} hazard data: {exc}") from exc

        if "error" in payload:
            raise HazardFetchError(f"Hazard service error for {hazard_type}: {payload['error']}")

        features = payload.get("features") or []
        all_features.extend(features)

        if not payload.get("exceededTransferLimit") or len(features) < page_size:
            break
        offset += len(features)

    if not all_features:
        empty = gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=city.crs)
        empty.to_file(cache_path, driver="GPKG")
        return MultiPolygon(), 0

    gdf_4326 = gpd.GeoDataFrame.from_features(all_features, crs="EPSG:4326")
    gdf_4326 = gdf_4326[gdf_4326.geometry.notna() & ~gdf_4326.geometry.is_empty]
    gdf_proj = gdf_4326[["geometry"]].to_crs(city.crs)
    gdf_proj["geometry"] = gdf_proj.geometry.apply(lambda g: clip_to_boundary(g, land_boundary_proj))
    gdf_proj = gdf_proj[~gdf_proj.geometry.is_empty]

    if gdf_proj.empty:
        empty = gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=city.crs)
        empty.to_file(cache_path, driver="GPKG")
        return MultiPolygon(), 0

    gdf_proj.to_file(cache_path, driver="GPKG")
    merged = extract_polygonal(union_all(gdf_proj.geometry.to_list(), grid_size=0.5))
    clipped = clip_to_boundary(merged, land_boundary_proj)
    logger.info(
        "Fetched and cached %d '%s' features (%.2f km² in %s)",
        len(gdf_proj),
        hazard_type,
        clipped.area / 1_000_000.0,
        city.name,
    )
    return clipped, len(gdf_proj)
