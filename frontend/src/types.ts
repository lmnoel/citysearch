import type { components } from "../../api/src/schema.d.ts";

export type HealthResponse = components["schemas"]["HealthResponse"];
export type OsmLayerRequest = Omit<
  components["schemas"]["OsmLayerRequest"],
  "kind" | "includeSourceGeometry"
> & {
  kind?: "osm";
  includeSourceGeometry?: boolean;
};
export type LayerRequest = OsmLayerRequest;
export type LayerSourceRequest = components["schemas"]["LayerSourceRequest"];
export type LayerSourceResponse = components["schemas"]["LayerSourceResponse"];
export type ElevationLayerRequest = Omit<components["schemas"]["ElevationLayerRequest"], "kind"> & {
  kind?: "elevation";
};
export type FogLayerRequest = Omit<components["schemas"]["FogLayerRequest"], "kind"> & {
  kind?: "fog";
};
export type CanopyLayerRequest = Omit<components["schemas"]["CanopyLayerRequest"], "kind"> & {
  kind?: "canopy";
};
export type HazardLayerRequest = Omit<components["schemas"]["HazardLayerRequest"], "kind"> & {
  kind?: "hazard";
};
export type PointLayerRequest = Omit<components["schemas"]["PointLayerRequest"], "kind"> & {
  kind?: "point";
};
export type AnyLayerRequest =
  | (OsmLayerRequest & { kind: "osm" })
  | (PointLayerRequest & { kind: "point" })
  | (ElevationLayerRequest & { kind: "elevation" })
  | (FogLayerRequest & { kind: "fog" })
  | (CanopyLayerRequest & { kind: "canopy" })
  | (HazardLayerRequest & { kind: "hazard" });
export type FogBand = FogLayerRequest["bands"][number];
export type HazardType = HazardLayerRequest["hazardType"];
export type LayerResponse = components["schemas"]["LayerResponse"];
export type LayerStats = components["schemas"]["LayerStats"];
export type CompositeRequest = components["schemas"]["CompositeRequest"];
export type CompositeResponse = components["schemas"]["CompositeResponse"];
export type FunnelStep = components["schemas"]["FunnelStep"];
export type OsmKeySuggestion = components["schemas"]["OsmKeySuggestion"];
export type OsmValueSuggestion = components["schemas"]["OsmValueSuggestion"];
export type OsmSuggestionsResponse = components["schemas"]["OsmSuggestionsResponse"];
export type GeocodeResult = components["schemas"]["GeocodeResult"];
export type GeocodeResponse = components["schemas"]["GeocodeResponse"];
export type GeoJSONFeatureCollection = components["schemas"]["GeoJSONFeatureCollection"];
export type DistanceMode = LayerRequest["distanceMode"];
export type IncludeMode = CompositeRequest["includeMode"];
export type RouteStopsFilter = components["schemas"]["RouteStopsFilter"];
export type TagMap = LayerRequest["tags"];

export type LayerRole = "include" | "exclude";
export type LayerKind = "osm" | "elevation" | "fog" | "canopy" | "hazard" | "point";
export type PresetCategory = "amenities" | "transportation" | "elevation" | "environmental" | "negatives";

export interface Preset {
  id: string;
  label: string;
  name: string;
  category: PresetCategory;
  kind: LayerKind;
  role: LayerRole;
  color: string;
  spec?: LayerRequest;
  elevationSpec?: ElevationLayerRequest;
  fogSpec?: FogLayerRequest;
  canopySpec?: CanopyLayerRequest;
  hazardSpec?: HazardLayerRequest;
  pointSpec?: PointLayerRequest;
}

export interface PersistedLayer {
  clientId: string;
  layerId: string;
  name: string;
  kind?: LayerKind;
  role: LayerRole;
  color: string;
  visible: boolean;
  showBuffer?: boolean;
  opacity: number;
  spec?: LayerRequest;
  elevationSpec?: ElevationLayerRequest;
  fogSpec?: FogLayerRequest;
  canopySpec?: CanopyLayerRequest;
  hazardSpec?: HazardLayerRequest;
  pointSpec?: PointLayerRequest;
}

export interface PersistedState {
  version: 1;
  includeMode: IncludeMode;
  compositeVisible: boolean;
  compositeOpacity: number;
  layers: PersistedLayer[];
}

export interface ActiveLayer extends PersistedLayer {
  sourceFeatureCount: number;
  cached: boolean;
  computeMs: number;
  stats: LayerStats;
  geometry: GeoJSONFeatureCollection;
  sourceGeometry?: GeoJSONFeatureCollection | null;
  pending?: boolean;
}
