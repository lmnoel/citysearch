from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

DistanceMode = Literal["network", "transit", "radius"]
IncludeMode = Literal["and", "or"]
HazardType = Literal["liquefaction", "landslide", "tsunami", "flood"]
FogBand = Literal["low", "moderate", "high"]
TagValue = list[str] | Literal[True]


class GeoJSONFeatureCollection(BaseModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: list[dict[str, Any]] = Field(default_factory=list)


class LayerStats(BaseModel):
    areaSqKm: float
    percentOfCity: float
    featureCount: int


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"
    name: str
    crs: str
    exportCrs: str
    bounds: list[float]
    areaSqKm: float
    elevationRangeM: list[float] | None = None


class RouteStopsFilter(BaseModel):
    routeTypes: list[str] = Field(
        ...,
        min_length=1,
        max_length=10,
        description="OSM route=* relation types whose stop/platform member nodes should be included.",
    )
    refRegex: str | None = Field(
        default=None,
        max_length=64,
        description="Optional regex matched against the route relation's ref tag (e.g. '(R|X)$').",
    )
    network: str | None = Field(
        default=None,
        max_length=64,
        description="Optional exact match against the route relation's network tag (e.g. 'Muni').",
    )

    @field_validator("routeTypes")
    @classmethod
    def validate_route_types(cls, value: list[str]) -> list[str]:
        cleaned = sorted(set(v.strip() for v in value if v and v.strip()))
        if not cleaned:
            raise ValueError("routeTypes must contain at least one value")
        if len(cleaned) > 10 or any(not re.fullmatch(r"[a-z_]{1,32}", v) for v in cleaned):
            raise ValueError("routeTypes must contain at most 10 lowercase alphanumeric/underscore values (≤ 32 chars)")
        return cleaned

    @field_validator("refRegex")
    @classmethod
    def validate_ref_regex(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        # Allow only safe, linear-time route patterns (no nested groups or repeated alternations).
        if not re.fullmatch(r"[A-Za-z0-9|()^$.*+?\[\]\-_ ]+", cleaned):
            raise ValueError("refRegex contains unsupported characters")
        depth = 0
        for ch in cleaned:
            if ch == "(":
                depth += 1
                if depth > 1:
                    raise ValueError("refRegex must not contain nested groups")
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    raise ValueError("refRegex has unmatched parenthesis")
        if depth != 0:
            raise ValueError("refRegex has unmatched parenthesis")
        if re.search(r"\([^)]*[+*|][^)]*\)[+*?]", cleaned) or re.search(r"[+*]{2,}", cleaned):
            raise ValueError("refRegex must not contain ambiguous or nested quantifiers")
        try:
            re.compile(cleaned)
        except re.error as exc:
            raise ValueError(f"invalid refRegex: {exc}") from exc
        return cleaned


class LayerSourceRequest(BaseModel):
    tags: dict[str, TagValue] = Field(
        default_factory=dict,
        description="OSM tag filter map (OR across keys). Values are a list of strings (IN) or true (any value). May be empty when routeStops is provided.",
        examples=[{"highway": ["motorway", "primary", "secondary"]}],
    )
    minAreaSqM: float | None = Field(
        default=None,
        ge=0,
        le=10_000_000,
        description="Optional minimum feature area in square meters (computed in EPSG:26910; when > 0, zero-area points/lines are also excluded).",
    )
    routeStops: RouteStopsFilter | None = Field(
        default=None,
        description="Optional transit route-relation filter whose stop/platform nodes are unioned with tags.",
    )

    @field_validator("tags")
    @classmethod
    def validate_tags(cls, value: dict[str, TagValue]) -> dict[str, TagValue]:
        if len(value) > 10:
            raise ValueError("At most 10 tag keys are allowed per layer")
        cleaned: dict[str, TagValue] = {}
        for raw_key, raw_val in value.items():
            key = raw_key.strip()
            if not key or len(key) > 64:
                raise ValueError("tag keys must be 1–64 characters")
            if raw_val is True:
                cleaned[key] = True
            else:
                items = [v.strip() for v in raw_val if v and v.strip()]
                if not items:
                    raise ValueError(f"tag '{key}' must specify at least one non-empty value or true")
                if len(items) > 20 or any(len(v) > 64 for v in items):
                    raise ValueError(f"tag '{key}' allows at most 20 values (each ≤ 64 characters)")
                cleaned[key] = sorted(set(items))
        return dict(sorted(cleaned.items()))

    @model_validator(mode="after")
    def validate_has_query(self) -> LayerSourceRequest:
        if not self.tags and self.routeStops is None:
            raise ValueError("Provide at least one OSM tag or a routeStops filter")
        return self


class OsmLayerRequest(LayerSourceRequest):
    kind: Literal["osm"] = "osm"
    distanceMode: DistanceMode = Field(
        ...,
        description="Travel mode: 'network' (walk time in minutes), 'transit' (walk+transit time in minutes), or 'radius' (straight-line meters).",
    )
    distanceM: float | None = Field(
        default=None,
        gt=0,
        le=5000,
        description="Straight-line radius in meters when distanceMode='radius'.",
        examples=[400],
    )
    timeMinutes: float | None = Field(
        default=None,
        gt=0,
        le=60,
        description="Travel time budget in minutes when distanceMode='network' or 'transit' (walk speed 4.8 km/h).",
        examples=[10],
    )
    networkEdgeBufferM: float = Field(
        default=30.0,
        ge=5,
        le=100,
        description="Buffer width around reachable walk-network edges for 'network'/'transit' modes.",
    )
    includeSourceGeometry: bool = Field(
        default=False,
        description="Include raw OSM source features in the response. Defaults false (use /api/layers/source for progressive rendering).",
    )

    @model_validator(mode="after")
    def validate_budget(self) -> OsmLayerRequest:
        if self.distanceMode == "radius" and self.distanceM is None:
            raise ValueError("distanceM is required when distanceMode='radius'")
        if self.distanceMode in ("network", "transit") and self.timeMinutes is None:
            raise ValueError(f"timeMinutes is required when distanceMode='{self.distanceMode}'")
        return self


class PointLayerRequest(BaseModel):
    kind: Literal["point"] = "point"
    lon: float = Field(..., ge=-180, le=180, description="Pin longitude in WGS84 (EPSG:4326).")
    lat: float = Field(..., ge=-90, le=90, description="Pin latitude in WGS84 (EPSG:4326).")
    distanceMode: DistanceMode = Field(
        default="radius",
        description="Travel mode: 'radius' (straight-line meters), 'network' (walk time in minutes), or 'transit' (walk+transit time in minutes).",
    )
    distanceM: float | None = Field(
        default=None,
        gt=0,
        le=5000,
        description="Straight-line radius in meters when distanceMode='radius'.",
    )
    timeMinutes: float | None = Field(
        default=None,
        gt=0,
        le=60,
        description="Travel time budget in minutes when distanceMode='network' or 'transit' (walk speed 4.8 km/h).",
    )
    networkEdgeBufferM: float = Field(
        default=30.0,
        ge=5,
        le=100,
        description="Buffer width around reachable walk-network edges for 'network'/'transit' modes.",
    )

    @model_validator(mode="after")
    def validate_budget(self) -> PointLayerRequest:
        if self.distanceMode == "radius" and self.distanceM is None:
            raise ValueError("distanceM is required when distanceMode='radius'")
        if self.distanceMode in ("network", "transit") and self.timeMinutes is None:
            raise ValueError(f"timeMinutes is required when distanceMode='{self.distanceMode}'")
        return self


class ElevationLayerRequest(BaseModel):
    kind: Literal["elevation"] = "elevation"
    minElevationM: float | None = Field(
        default=None,
        ge=-50,
        le=1000,
        description="Minimum elevation in meters above sea level (inclusive).",
    )
    maxElevationM: float | None = Field(
        default=None,
        ge=-50,
        le=1000,
        description="Maximum elevation in meters above sea level (inclusive).",
    )

    @model_validator(mode="after")
    def validate_range(self) -> ElevationLayerRequest:
        if self.minElevationM is None and self.maxElevationM is None:
            raise ValueError("Provide at least one of minElevationM or maxElevationM")
        if (
            self.minElevationM is not None
            and self.maxElevationM is not None
            and self.minElevationM > self.maxElevationM
        ):
            raise ValueError("minElevationM must be less than or equal to maxElevationM")
        return self


class FogLayerRequest(BaseModel):
    kind: Literal["fog"] = "fog"
    bands: list[FogBand] = Field(
        ...,
        description="Summertime fog & low cloud bands to include: 'low' (5–7.5 h/day), 'moderate' (7.5–10 h/day), 'high' (10+ h/day).",
    )

    @field_validator("bands")
    @classmethod
    def validate_bands(cls, value: list[FogBand]) -> list[FogBand]:
        cleaned = sorted(set(value))
        if not cleaned:
            raise ValueError("Select at least one fog band")
        return cleaned


class CanopyLayerRequest(BaseModel):
    kind: Literal["canopy"] = "canopy"
    minCanopyPct: float | None = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Minimum 2022 urban tree canopy percentage (inclusive) for census tracts.",
    )
    maxCanopyPct: float | None = Field(
        default=None,
        ge=0.0,
        le=100.0,
        description="Maximum 2022 urban tree canopy percentage (inclusive) for census tracts.",
    )

    @model_validator(mode="after")
    def validate_range(self) -> CanopyLayerRequest:
        if self.minCanopyPct is None and self.maxCanopyPct is None:
            raise ValueError("Provide minCanopyPct, maxCanopyPct, or both")
        if (
            self.minCanopyPct is not None
            and self.maxCanopyPct is not None
            and self.minCanopyPct > self.maxCanopyPct
        ):
            raise ValueError("minCanopyPct must be less than or equal to maxCanopyPct")
        return self


class HazardLayerRequest(BaseModel):
    kind: Literal["hazard"] = "hazard"
    hazardType: HazardType = Field(
        ...,
        description="Official natural hazard dataset to load (liquefaction, landslide, tsunami, flood).",
    )


LayerRequest = Annotated[
    OsmLayerRequest
    | PointLayerRequest
    | ElevationLayerRequest
    | FogLayerRequest
    | CanopyLayerRequest
    | HazardLayerRequest,
    Field(discriminator="kind"),
]


class LayerResponse(BaseModel):
    layerId: str
    sourceFeatureCount: int
    cached: bool
    computeMs: float
    stats: LayerStats
    geometry: GeoJSONFeatureCollection
    sourceGeometry: GeoJSONFeatureCollection | None = None


class LayerSourceResponse(BaseModel):
    sourceFeatureCount: int
    computeMs: float
    sourceGeometry: GeoJSONFeatureCollection


class CompositeRequest(BaseModel):
    include: list[str] = Field(default_factory=list, max_length=25)
    exclude: list[str] = Field(default_factory=list, max_length=25)
    includeMode: IncludeMode = "and"

    @field_validator("include", "exclude")
    @classmethod
    def validate_ids(cls, value: list[str]) -> list[str]:
        if any(not re.fullmatch(r"[0-9a-f]{16}", v) for v in value):
            raise ValueError("layer IDs must be 16-character lowercase hex strings")
        return value


class FunnelStep(BaseModel):
    step: Literal["include", "exclude"]
    layerId: str
    areaSqKm: float
    percentOfCity: float
    deltaSqKm: float


class CompositeResponse(BaseModel):
    compositeId: str
    includeMode: IncludeMode
    computeMs: float
    stats: LayerStats
    funnel: list[FunnelStep]
    geometry: GeoJSONFeatureCollection


class OsmKeySuggestion(BaseModel):
    key: str
    count: int
    inWiki: bool


class OsmValueSuggestion(BaseModel):
    value: str
    count: int
    inWiki: bool
    description: str = ""


class OsmSuggestionsResponse(BaseModel):
    dataUntil: str | None = None
    cached: bool
    keys: list[OsmKeySuggestion] = Field(default_factory=list)
    values: list[OsmValueSuggestion] = Field(default_factory=list)


class GeocodeResult(BaseModel):
    displayName: str
    lat: float
    lon: float
    type: str = ""


class GeocodeResponse(BaseModel):
    cached: bool
    results: list[GeocodeResult] = Field(default_factory=list)
