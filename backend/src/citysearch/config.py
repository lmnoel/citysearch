from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

FilterRole = Literal["positive", "negative", "composite"]


@dataclass(frozen=True)
class CityConfig:
    id: str
    name: str
    place_query: str
    crs: str
    export_crs: str = "EPSG:4326"
    clip_to_largest_polygon: bool = True
    simplify_tolerance_m: float = 1.5
    overpass_endpoint: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)


REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_CACHE_DIR = REPO_ROOT / "data" / "cache"

SAN_FRANCISCO = CityConfig(
    id="san_francisco",
    name="San Francisco",
    place_query="San Francisco, California, USA",
    crs="EPSG:26910",
)
