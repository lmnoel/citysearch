from __future__ import annotations

import logging
import math
import os
import tempfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import geopandas as gpd
import numpy as np
import requests
from contourpy import FillType, contour_generator
from PIL import Image, ImageDraw
from shapely import union_all
from shapely.geometry import MultiPolygon, Polygon
from shapely.geometry.base import BaseGeometry

from citysearch.config import CityConfig
from citysearch.geometry import clip_to_boundary, extract_polygonal

logger = logging.getLogger(__name__)

TERRARIUM_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
DEFAULT_DEM_ZOOM = 13
TILE_SIZE = 256
WEB_MERCATOR_HALF_CIRCUMFERENCE = 20037508.342789244


class ElevationFetchError(RuntimeError):
    """Raised when downloading elevation tiles fails."""


def _lonlat_to_tile(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    lat_rad = math.radians(max(min(lat, 85.05112878), -85.05112878))
    n = 2 ** zoom
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def _tile_bounds_3857(x: int, y: int, zoom: int) -> tuple[float, float, float, float]:
    n = 2 ** zoom
    tile_span = (2.0 * WEB_MERCATOR_HALF_CIRCUMFERENCE) / n
    min_x = -WEB_MERCATOR_HALF_CIRCUMFERENCE + x * tile_span
    max_x = min_x + tile_span
    max_y = WEB_MERCATOR_HALF_CIRCUMFERENCE - y * tile_span
    min_y = max_y - tile_span
    return min_x, min_y, max_x, max_y


def _decode_terrarium(img: Image.Image) -> np.ndarray:
    rgb = np.asarray(img.convert("RGB"), dtype=np.float32)
    return (rgb[:, :, 0] * 256.0 + rgb[:, :, 1] + rgb[:, :, 2] / 256.0) - 32768.0


@dataclass
class CityElevationDEM:
    """Cached Terrarium DEM mosaic for a city in EPSG:3857 with contourpy polygonization."""

    elevation_m: np.ndarray
    min_x_3857: float
    min_y_3857: float
    max_x_3857: float
    max_y_3857: float
    tile_count: int
    zoom: int
    land_min_m: float
    land_max_m: float

    def _pixel_centers(self) -> tuple[np.ndarray, np.ndarray]:
        height, width = self.elevation_m.shape
        dx = (self.max_x_3857 - self.min_x_3857) / width
        dy = (self.max_y_3857 - self.min_y_3857) / height
        xs = self.min_x_3857 + (np.arange(width) + 0.5) * dx
        # Flip vertical axis so ys ascends south -> north for contourpy.
        ys = self.min_y_3857 + (np.arange(height) + 0.5) * dy
        return xs, ys

    def range_polygon(
        self,
        city: CityConfig,
        land_boundary_proj: BaseGeometry,
        min_elevation_m: float | None,
        max_elevation_m: float | None,
    ) -> BaseGeometry:
        z_south_up = np.flipud(self.elevation_m)
        data_min = float(np.nanmin(z_south_up))
        data_max = float(np.nanmax(z_south_up))

        lower = float(min_elevation_m) if min_elevation_m is not None else data_min - 1.0
        upper = float(max_elevation_m) if max_elevation_m is not None else data_max + 1.0
        if lower > data_max or upper < data_min or lower >= upper:
            return MultiPolygon()

        xs, ys = self._pixel_centers()
        cg = contour_generator(x=xs, y=ys, z=z_south_up, fill_type=FillType.OuterOffset)
        all_coords, all_offsets = cg.filled(lower, upper)
        if not all_coords:
            return MultiPolygon()

        polys_3857: list[Polygon] = []
        for coords, offsets in zip(all_coords, all_offsets, strict=True):
            if len(offsets) < 2:
                continue
            exterior = coords[offsets[0] : offsets[1]]
            if len(exterior) < 4:
                continue
            holes = [
                coords[offsets[k] : offsets[k + 1]]
                for k in range(1, len(offsets) - 1)
                if offsets[k + 1] - offsets[k] >= 4
            ]
            poly = Polygon(exterior, holes)
            if not poly.is_empty and poly.area > 0:
                polys_3857.append(poly)

        if not polys_3857:
            return MultiPolygon()

        gdf_3857 = gpd.GeoDataFrame({"geometry": polys_3857}, geometry="geometry", crs="EPSG:3857")
        gdf_proj = gdf_3857.to_crs(city.crs)
        merged = extract_polygonal(union_all(gdf_proj.geometry.to_list(), grid_size=0.5))
        return clip_to_boundary(merged, land_boundary_proj)


def _fetch_tile(cache_dir: Path, zoom: int, x: int, y: int) -> Image.Image:
    tile_path = cache_dir / f"{zoom}_{x}_{y}.png"
    if tile_path.exists():
        with Image.open(tile_path) as img:
            return img.copy()

    url = TERRARIUM_URL.format(z=zoom, x=x, y=y)
    try:
        response = requests.get(
            url,
            headers={"User-Agent": os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")},
            timeout=30,
        )
        response.raise_for_status()
    except requests.exceptions.RequestException as exc:
        raise ElevationFetchError(f"Failed to download elevation tile {zoom}/{x}/{y}: {exc}") from exc

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=cache_dir, suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(response.content)
        os.replace(tmp_path, tile_path)
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise
    with Image.open(BytesIO(response.content)) as img:
        return img.copy()


def _compute_land_elevation_range(
    dem: CityElevationDEM,
    city: CityConfig,
    land_boundary_proj: BaseGeometry,
) -> tuple[float, float]:
    height, width = dem.elevation_m.shape
    span_x = dem.max_x_3857 - dem.min_x_3857
    span_y = dem.max_y_3857 - dem.min_y_3857

    def to_px(coords) -> list[tuple[float, float]]:
        return [
            ((x - dem.min_x_3857) / span_x * width, (dem.max_y_3857 - y) / span_y * height)
            for x, y in coords
        ]

    land_3857 = gpd.GeoSeries([land_boundary_proj], crs=city.crs).to_crs("EPSG:3857").iloc[0]
    mask_img = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask_img)

    geoms = [land_3857] if isinstance(land_3857, Polygon) else list(getattr(land_3857, "geoms", []))
    for poly in geoms:
        if not isinstance(poly, Polygon):
            continue
        draw.polygon(to_px(poly.exterior.coords), fill=1)
        for interior in poly.interiors:
            draw.polygon(to_px(interior.coords), fill=0)

    mask = np.asarray(mask_img, dtype=bool)
    land_vals = dem.elevation_m[mask]
    if land_vals.size == 0:
        return 0.0, 0.0
    return round(float(np.min(land_vals)), 1), round(float(np.max(land_vals)), 1)


def load_city_dem(
    city: CityConfig,
    land_boundary_proj: BaseGeometry,
    cache_root: Path,
    zoom: int = DEFAULT_DEM_ZOOM,
) -> CityElevationDEM:
    """Download/load and stitch cached Terrarium DEM tiles covering the city land boundary."""
    dem_cache_dir = cache_root / "elevation"
    dem_cache_dir.mkdir(parents=True, exist_ok=True)

    bounds_4326 = gpd.GeoSeries([land_boundary_proj], crs=city.crs).to_crs("EPSG:4326").total_bounds
    min_lon, min_lat, max_lon, max_lat = (float(v) for v in bounds_4326)

    x_min, y_min = _lonlat_to_tile(min_lon, max_lat, zoom)
    x_max, y_max = _lonlat_to_tile(max_lon, min_lat, zoom)
    cols = x_max - x_min + 1
    rows = y_max - y_min + 1
    mosaic = np.empty((rows * TILE_SIZE, cols * TILE_SIZE), dtype=np.float32)

    tile_count = 0
    for row_idx, ty in enumerate(range(y_min, y_max + 1)):
        for col_idx, tx in enumerate(range(x_min, x_max + 1)):
            img = _fetch_tile(dem_cache_dir, zoom, tx, ty)
            elev = _decode_terrarium(img)
            r0 = row_idx * TILE_SIZE
            c0 = col_idx * TILE_SIZE
            mosaic[r0 : r0 + TILE_SIZE, c0 : c0 + TILE_SIZE] = elev
            tile_count += 1

    min_x, _, _, max_y = _tile_bounds_3857(x_min, y_min, zoom)
    _, min_y, max_x, _ = _tile_bounds_3857(x_max, y_max, zoom)

    dem = CityElevationDEM(
        elevation_m=mosaic,
        min_x_3857=min_x,
        min_y_3857=min_y,
        max_x_3857=max_x,
        max_y_3857=max_y,
        tile_count=tile_count,
        zoom=zoom,
        land_min_m=0.0,
        land_max_m=0.0,
    )
    land_min, land_max = _compute_land_elevation_range(dem, city, land_boundary_proj)
    dem.land_min_m = land_min
    dem.land_max_m = land_max
    logger.info(
        "Loaded %d Terrarium DEM tiles (z=%d) for %s; land elevation %.1f–%.1f m",
        tile_count,
        zoom,
        city.name,
        land_min,
        land_max,
    )
    return dem
