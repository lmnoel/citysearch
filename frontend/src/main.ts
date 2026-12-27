import "maplibre-gl/dist/maplibre-gl.css";
import "./style.css";

import maplibregl from "maplibre-gl";

import {
  ApiError,
  createComposite,
  createLayer,
  fetchGeocode,
  fetchHealth,
  fetchLayerSource,
  fetchOsmKeys,
  fetchOsmValues,
} from "./api";
import { attachAutocomplete } from "./autocomplete";
import {
  COMPOSITE_COLOR,
  EXCLUDE_COLOR,
  INCLUDE_PALETTE,
  PRESET_CATEGORIES,
  SF_PRESETS,
} from "./presets";
import { loadPersistedState, savePersistedState } from "./storage";
import type {
  ActiveLayer,
  CanopyLayerRequest,
  CompositeResponse,
  DistanceMode,
  ElevationLayerRequest,
  FogBand,
  FogLayerRequest,
  GeocodeResult,
  GeoJSONFeatureCollection,
  HazardLayerRequest,
  HazardType,
  HealthResponse,
  IncludeMode,
  LayerKind,
  LayerRequest,
  LayerResponse,
  LayerRole,
  PersistedLayer,
  PointLayerRequest,
  Preset,
  RouteStopsFilter,
  TagMap,
} from "./types";

const BASEMAP_STYLE = "https://tiles.openfreemap.org/styles/positron";
const COMPOSITE_SRC_ID = "src-composite";
const COMPOSITE_FILL_ID = "fill-composite";
const COMPOSITE_LINE_ID = "line-composite";
const EXCLUDE_HATCH_ID = "exclude-hatch";

function registerExcludeHatch(map: maplibregl.Map): void {
  if (map.hasImage(EXCLUDE_HATCH_ID)) return;
  const size = 16;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  // Subtle translucent red wash so street labels stay readable beneath the stripes.
  ctx.fillStyle = "rgba(220, 38, 38, 0.22)";
  ctx.fillRect(0, 0, size, size);
  ctx.strokeStyle = "rgba(185, 28, 28, 0.85)";
  ctx.lineWidth = 2.5;
  ctx.beginPath();
  ctx.moveTo(-4, 12);
  ctx.lineTo(12, -4);
  ctx.moveTo(0, 16);
  ctx.lineTo(16, 0);
  ctx.moveTo(4, 20);
  ctx.lineTo(20, 4);
  ctx.stroke();
  const data = ctx.getImageData(0, 0, size, size);
  map.addImage(EXCLUDE_HATCH_ID, data, { pixelRatio: 2 });
}

interface TagRowDraft {
  key: string;
  values: string;
  anyValue: boolean;
}

type MapGeoJSONData = Parameters<maplibregl.GeoJSONSource["setData"]>[0];

function asMapGeoJSON(fc: GeoJSONFeatureCollection): MapGeoJSONData {
  return fc as unknown as MapGeoJSONData;
}

function formatArea(sqKm: number): string {
  return `${sqKm.toFixed(sqKm < 1 ? 2 : 1)} km²`;
}

function formatDelta(delta: number): string {
  const sign = delta >= 0 ? "+" : "";
  return `${sign}${delta.toFixed(delta !== 0 && Math.abs(delta) < 0.1 ? 2 : 1)}`;
}

function summarizeTags(tags: TagMap): string {
  return Object.entries(tags ?? {})
    .map(([key, val]) => (val === true ? `${key}=*` : `${key}=${val.join(", ")}`))
    .join(" OR ");
}

function summarizeElevation(spec: ElevationLayerRequest): string {
  const min = spec.minElevationM;
  const max = spec.maxElevationM;
  if (min != null && max != null) return `${min}–${max}m`;
  if (min != null) return `≥ ${min}m`;
  if (max != null) return `≤ ${max}m`;
  return "all elevations";
}

const FOG_BAND_ORDER: FogBand[] = ["low", "moderate", "high"];
const FOG_SOURCE_LABEL = "Torregrosa et al. (2016)";
const FOG_SOURCE_URL = "https://doi.org/10.1002/2015EA000119";

const FOG_META: Record<FogBand, { range: string; desc: string }> = {
  low: { range: "5–7.5 hrs/day", desc: "sunniest" },
  moderate: { range: "7.5–10 hrs/day", desc: "moderate" },
  high: { range: "10+ hrs/day", desc: "foggiest" },
};

function summarizeFogBands(bands: FogBand[]): string {
  const ordered = FOG_BAND_ORDER.filter((b) => bands.includes(b));
  return ordered.map((b) => FOG_META[b]?.range ?? b).join(", ");
}

function deriveFogName(bands: FogBand[]): string {
  return `Fog (${summarizeFogBands(bands)})`;
}

const CANOPY_SOURCE_LABEL = "CAL FIRE / USFS (2022)";
const CANOPY_SOURCE_URL = "https://www.arcgis.com/home/item.html?id=838ff3c888494bc3b823e1d21ebc2c25";

function summarizeCanopy(spec: CanopyLayerRequest): string {
  const min = spec.minCanopyPct;
  const max = spec.maxCanopyPct;
  if (min != null && max != null) return `${min}–${max}%`;
  if (min != null) return `≥ ${min}%`;
  if (max != null) return `≤ ${max}%`;
  return "all canopy levels";
}

function deriveCanopyName(spec: CanopyLayerRequest): string {
  return `Tree canopy ${summarizeCanopy(spec)}`;
}

const HAZARD_META: Record<
  HazardType,
  { label: string; description: string; sourceLabel: string; sourceUrl: string }
> = {
  liquefaction: {
    label: "Hazard: Liquefaction",
    description: "Areas where wet soils can soften and lose strength during earthquakes.",
    sourceLabel: "CGS Seismic Hazards Program",
    sourceUrl: "https://www.conservation.ca.gov/cgs/shzp",
  },
  landslide: {
    label: "Hazard: Landslide",
    description: "Steep or unstable slopes prone to earthquake-triggered landslides.",
    sourceLabel: "CGS Seismic Hazards Program",
    sourceUrl: "https://www.conservation.ca.gov/cgs/shzp",
  },
  tsunami: {
    label: "Hazard: Tsunami",
    description: "Coastal areas recommended for tsunami evacuation.",
    sourceLabel: "CGS Tsunami Maps",
    sourceUrl: "https://www.conservation.ca.gov/cgs/tsunami/maps",
  },
  flood: {
    label: "Hazard: Flood zones",
    description: "High-risk 100-year flood areas (1% annual chance, including coastal surge).",
    sourceLabel: "FEMA Flood Map Service Center",
    sourceUrl: "https://msc.fema.gov/portal/home",
  },
};

function createSourceLink(label: string, url: string): HTMLAnchorElement {
  const link = document.createElement("a");
  link.className = "source-link";
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.textContent = label;
  return link;
}

const WALK_METERS_PER_MIN = 80; // 4.8 km/h

function toWalkMinutes(timeMinutes?: number | null, distanceM?: number | null): number {
  if (timeMinutes != null && Number.isFinite(timeMinutes)) return timeMinutes;
  if (distanceM != null && Number.isFinite(distanceM)) {
    return Math.max(1, Math.round(distanceM / WALK_METERS_PER_MIN));
  }
  return 10;
}

function formatBudget(
  mode: DistanceMode,
  timeMinutes?: number | null,
  distanceM?: number | null,
): string {
  if (mode === "radius") {
    return `${Math.round(distanceM ?? 400)}m radius`;
  }
  const mins = toWalkMinutes(timeMinutes, distanceM);
  return `${mins} min ${mode === "transit" ? "transit" : "walk"}`;
}

function summarizeLayer(layer: ActiveLayer): string {
  if (layer.kind === "elevation" && layer.elevationSpec) {
    return `Elevation · ${summarizeElevation(layer.elevationSpec)} above sea level`;
  }
  if (layer.kind === "fog" && layer.fogSpec) {
    return `Summertime fog · ${summarizeFogBands(layer.fogSpec.bands)}`;
  }
  if (layer.kind === "canopy" && layer.canopySpec) {
    return `Tree canopy · ${summarizeCanopy(layer.canopySpec)} of census tract`;
  }
  if (layer.kind === "hazard" && layer.hazardSpec) {
    return HAZARD_META[layer.hazardSpec.hazardType]?.description ?? `Hazard · ${layer.hazardSpec.hazardType}`;
  }
  if (layer.kind === "point" && layer.pointSpec) {
    const budget = formatBudget(
      layer.pointSpec.distanceMode,
      layer.pointSpec.timeMinutes,
      layer.pointSpec.distanceM,
    );
    return `${budget} from (${layer.pointSpec.lat.toFixed(4)}, ${layer.pointSpec.lon.toFixed(4)})`;
  }
  if (layer.spec) {
    const areaText =
      layer.spec.minAreaSqM != null && layer.spec.minAreaSqM > 0
        ? ` · ≥ ${layer.spec.minAreaSqM.toLocaleString()} m²`
        : "";
    const tagText = summarizeTags(layer.spec.tags ?? {});
    const routeText = layer.spec.routeStops
      ? `${layer.spec.routeStops.network ? `${layer.spec.routeStops.network} ` : ""}${layer.spec.routeStops.routeTypes?.join("/") || "transit"} stops${layer.spec.routeStops.refRegex ? ` (${layer.spec.routeStops.refRegex})` : ""}`
      : "";
    const queryText = [tagText, routeText].filter(Boolean).join(" + ");
    const budget = formatBudget(
      layer.spec.distanceMode,
      layer.spec.timeMinutes,
      layer.spec.distanceM,
    );
    return `${budget}${areaText} · ${queryText}`;
  }
  return "Custom layer";
}

function layerSourceLabel(layer: ActiveLayer): string {
  if (layer.kind === "elevation") {
    return `${layer.sourceFeatureCount} DEM tiles`;
  }
  if (layer.kind === "fog" || layer.kind === "hazard") {
    return `${layer.sourceFeatureCount.toLocaleString()} zones`;
  }
  if (layer.kind === "canopy") {
    return `${layer.sourceFeatureCount.toLocaleString()} tracts`;
  }
  if (layer.kind === "point") {
    return "1 location";
  }
  return `${layer.sourceFeatureCount.toLocaleString()} OSM`;
}

function deriveElevationName(spec: ElevationLayerRequest): string {
  return `Elevation ${summarizeElevation(spec)}`;
}

function deriveLayerName(
  tags: TagMap,
  routeStops: RouteStopsFilter | null,
  mode: DistanceMode,
  budget: number,
): string {
  const entries = Object.entries(tags ?? {});
  const first = entries[0];
  let base: string;
  if (first) {
    base = (first[1] === true ? first[0] : first[1][0]).replace(/_/g, " ");
  } else if (routeStops) {
    base = `${routeStops.network ? `${routeStops.network} ` : ""}transit stops`;
  } else {
    base = "Custom";
  }
  const budgetText =
    mode === "radius"
      ? `${Math.round(budget)}m radius`
      : `${budget} min ${mode === "transit" ? "transit" : "walk"}`;
  return `${base.charAt(0).toUpperCase()}${base.slice(1)} (${budgetText})`;
}

function generateClientId(): string {
  return `lyr-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
}

function layerSourceId(clientId: string): string {
  return `src-${clientId}`;
}

function layerFillId(clientId: string): string {
  return `fill-${clientId}`;
}

function layerLineId(clientId: string): string {
  return `line-${clientId}`;
}

function rawSourceId(clientId: string): string {
  return `raw-src-${clientId}`;
}

function rawPolyLineId(clientId: string): string {
  return `raw-poly-${clientId}`;
}

function rawLineId(clientId: string): string {
  return `raw-line-${clientId}`;
}

function rawPointId(clientId: string): string {
  return `raw-pt-${clientId}`;
}

function subtleOpacity(base: number, max: number): number {
  return Math.max(0.18, Math.min(max, base * 1.35));
}

function outlineFor(color: string): string {
  return color;
}

function computeGeoJsonBounds(fc: GeoJSONFeatureCollection): [[number, number], [number, number]] | null {
  let minLon = Infinity;
  let minLat = Infinity;
  let maxLon = -Infinity;
  let maxLat = -Infinity;

  const visit = (coords: unknown): void => {
    if (!Array.isArray(coords) || coords.length === 0) return;
    if (typeof coords[0] === "number" && typeof coords[1] === "number") {
      const lon = coords[0];
      const lat = coords[1];
      if (lon < minLon) minLon = lon;
      if (lon > maxLon) maxLon = lon;
      if (lat < minLat) minLat = lat;
      if (lat > maxLat) maxLat = lat;
      return;
    }
    for (const part of coords) {
      visit(part);
    }
  };

  for (const feat of fc.features ?? []) {
    if (feat.geometry && typeof feat.geometry === "object" && "coordinates" in feat.geometry) {
      visit((feat.geometry as { coordinates?: unknown }).coordinates);
    }
  }
  if (!Number.isFinite(minLon)) return null;
  return [
    [minLon, minLat],
    [maxLon, maxLat],
  ];
}

function fitToCity(map: maplibregl.Map, bounds: number[]): void {
  const [minLon, minLat, maxLon, maxLat] = bounds;
  map.fitBounds(
    [
      [minLon, minLat],
      [maxLon, maxLat],
    ],
    {
      padding: { top: 32, right: 48, bottom: 96, left: 408 },
      duration: 450,
    },
  );
}

class CitySearchApp {
  private readonly map: maplibregl.Map;
  private mapLoaded = false;
  private health: HealthResponse | null = null;
  private layers: ActiveLayer[] = [];
  private composite: CompositeResponse | null = null;
  private includeMode: IncludeMode = "and";
  private compositeVisible = true;
  private compositeOpacity = 0.52;
  private compositeFocus = false;
  private colorCursor = 0;
  private renderedClientIds = new Set<string>();
  private compositeSeq = 0;
  private compositeAbort: AbortController | null = null;
  private compositeLoading = false;
  private compositeDirty = false;
  private compositeDebounceTimer: number | null = null;
  private hoveredClientId: string | null = null;
  private inspectorPopup: maplibregl.Popup | null = null;
  private readonly previewCircleSrcId = "src-pin-preview-circle";
  private readonly previewCircleFillId = "fill-pin-preview-circle";
  private readonly previewCircleLineId = "line-pin-preview-circle";

  private formKind: LayerKind = "osm";
  private formRole: LayerRole = "include";
  private formMode: DistanceMode = "radius";
  private formPointMode: DistanceMode = "radius";
  private isPickingPin = false;
  private previewMarker: maplibregl.Marker | null = null;
  private tagRows: TagRowDraft[] = [{ key: "", values: "", anyValue: false }];
  private editingClientId: string | null = null;
  private editingColor: string | null = null;
  private formVisible = true;
  private presetsOpen = false;
  private isSubmitting = false;

  private readonly subtitleEl = document.getElementById("city-subtitle")!;
  private readonly footerEl = document.getElementById("panel-footer")!;
  private readonly globalErrorEl = document.getElementById("global-error")!;
  private readonly panelEl = document.getElementById("panel")!;
  private readonly mobilePanelToggleBtn = document.getElementById("mobile-panel-toggle-btn") as HTMLButtonElement;
  private readonly fitBoundsBtn = document.getElementById("fit-bounds-btn")!;
  private readonly mobileQuery = window.matchMedia("(max-width: 768px)");
  private mobilePanelOpen = false;
  private readonly presetsBarEl = document.getElementById("presets-bar")!;
  private readonly presetFeaturedEl = document.getElementById("preset-featured")!;
  private readonly presetsToggleBtn = document.getElementById("presets-toggle-btn") as HTMLButtonElement;
  private readonly presetsToggleLabelEl = document.getElementById("presets-toggle-label")!;
  private readonly presetsChevronEl = document.getElementById("presets-toggle-chevron")!;
  private readonly presetListEl = document.getElementById("preset-list")!;
  private readonly builderHeadingEl = document.getElementById("builder-heading")!;
  private readonly builderToggleBtn = document.getElementById("builder-toggle-btn")!;
  private readonly layerFormEl = document.getElementById("layer-form") as HTMLFormElement;
  private readonly nameFieldEl = document.getElementById("name-field")!;
  private readonly nameInputEl = document.getElementById("layer-name-input") as HTMLInputElement;
  private readonly osmFieldsEl = document.getElementById("osm-fields")!;
  private readonly elevationFieldsEl = document.getElementById("elevation-fields")!;
  private readonly elevMinInputEl = document.getElementById("elev-min-input") as HTMLInputElement;
  private readonly elevMaxInputEl = document.getElementById("elev-max-input") as HTMLInputElement;
  private readonly elevRangeHintEl = document.getElementById("elev-range-hint")!;
  private readonly environmentalFieldsEl = document.getElementById("environmental-fields")!;
  private readonly envRadioGroupEl = document.getElementById("env-radio-group")!;
  private readonly envFogFieldsEl = document.getElementById("env-fog-fields")!;
  private readonly fogCheckboxGroupEl = document.getElementById("fog-checkbox-group")!;
  private readonly envCanopyFieldsEl = document.getElementById("env-canopy-fields")!;
  private readonly canopyMinInputEl = document.getElementById("canopy-min-input") as HTMLInputElement;
  private readonly canopyMaxInputEl = document.getElementById("canopy-max-input") as HTMLInputElement;
  private readonly hazardFieldsEl = document.getElementById("hazard-fields")!;
  private readonly hazardRadioGroupEl = document.getElementById("hazard-radio-group")!;
  private readonly hazardDescHintEl = document.getElementById("hazard-desc-hint")!;
  private readonly pointFieldsEl = document.getElementById("point-fields")!;
  private readonly pinAddressInputEl = document.getElementById("pin-address-input") as HTMLInputElement;
  private readonly pickPinBtn = document.getElementById("pick-pin-btn") as HTMLButtonElement;
  private readonly pinLatInputEl = document.getElementById("pin-lat-input") as HTMLInputElement;
  private readonly pinLonInputEl = document.getElementById("pin-lon-input") as HTMLInputElement;
  private readonly pinDistanceLabelEl = document.getElementById("pin-distance-label")!;
  private readonly pinDistanceInputEl = document.getElementById("pin-distance-input") as HTMLInputElement;
  private readonly pinEdgeBufferFieldEl = document.getElementById("pin-edge-buffer-field")!;
  private readonly pinEdgeBufferInputEl = document.getElementById("pin-edge-buffer-input") as HTMLInputElement;
  private readonly distanceLabelEl = document.getElementById("distance-label")!;
  private readonly distanceInputEl = document.getElementById("distance-input") as HTMLInputElement;
  private readonly edgeBufferFieldEl = document.getElementById("edge-buffer-field")!;
  private readonly edgeBufferInputEl = document.getElementById("edge-buffer-input") as HTMLInputElement;
  private readonly minAreaInputEl = document.getElementById("min-area-input") as HTMLInputElement;
  private readonly advancedDetailsEl = document.getElementById("advanced-osm-details") as HTMLDetailsElement;
  private readonly advancedSummaryEl = document.getElementById("advanced-osm-summary")!;
  private readonly routeTypesInputEl = document.getElementById("route-types-input") as HTMLInputElement;
  private readonly routeNetworkInputEl = document.getElementById("route-network-input") as HTMLInputElement;
  private readonly routeRefRegexInputEl = document.getElementById("route-ref-regex-input") as HTMLInputElement;
  private readonly tagRowsEl = document.getElementById("tag-rows")!;
  private readonly addTagRowBtn = document.getElementById("add-tag-row-btn")!;
  private readonly formErrorEl = document.getElementById("form-error")!;
  private readonly submitBtn = document.getElementById("submit-layer-btn") as HTMLButtonElement;
  private readonly cancelEditBtn = document.getElementById("cancel-edit-btn")!;
  private readonly compositeCardEl = document.getElementById("composite-card")!;
  private readonly layersHeadingEl = document.getElementById("layers-heading")!;
  private readonly toggleAllLayersBtn = document.getElementById("toggle-all-layers-btn")!;
  private readonly clearLayersBtn = document.getElementById("clear-layers-btn")!;
  private readonly layerListEl = document.getElementById("layer-list")!;

  private autocompleteCleanups: Array<() => void> = [];

  constructor() {
    const persisted = loadPersistedState();
    this.includeMode = persisted.includeMode;
    this.compositeVisible = persisted.compositeVisible;
    this.compositeOpacity = persisted.compositeOpacity;

    this.map = new maplibregl.Map({
      container: "map",
      style: BASEMAP_STYLE,
      center: [-122.435, 37.76],
      zoom: 12,
    });
    this.map.addControl(new maplibregl.NavigationControl(), "top-right");
    this.map.addControl(new maplibregl.ScaleControl({ unit: "metric" }), "bottom-right");

    this.map.once("load", () => {
      this.mapLoaded = true;
      registerExcludeHatch(this.map);
      this.syncMapLayers();
      if (this.health) {
        fitToCity(this.map, this.health.bounds);
      }
    });

    this.bindStaticEvents();
    this.renderPresets();
    this.renderTagRows();
    this.syncFormButtons();
    this.renderComposite();
    this.renderLayerStack();

    void this.bootstrap(persisted.layers);
  }

  private bindStaticEvents(): void {
    this.fitBoundsBtn.addEventListener("click", () => {
      if (this.health) {
        fitToCity(this.map, this.health.bounds);
      }
    });

    this.mobilePanelToggleBtn.addEventListener("click", () => {
      this.setMobilePanelOpen(!this.mobilePanelOpen);
    });
    this.mobileQuery.addEventListener("change", () => {
      this.syncMobilePanelState();
    });
    this.syncMobilePanelState();

    this.builderToggleBtn.addEventListener("click", () => {
      this.formVisible = !this.formVisible;
      this.layerFormEl.hidden = !this.formVisible;
      this.builderToggleBtn.textContent = this.formVisible ? "Hide" : "Show";
    });

    this.presetsToggleBtn.addEventListener("click", () => {
      this.setPresetsOpen(!this.presetsOpen);
    });

    document.addEventListener("click", (event) => {
      if (!this.presetsOpen) return;
      const target = event.target as Node | null;
      if (target && !this.presetsBarEl.contains(target)) {
        this.setPresetsOpen(false);
      }
    });

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") {
        if (this.presetsOpen) this.setPresetsOpen(false);
        if (this.isPickingPin) this.setPickingPin(false);
        if (this.inspectorPopup) {
          this.inspectorPopup.remove();
          this.inspectorPopup = null;
        }
      }
    });

    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-kind]")) {
      btn.addEventListener("click", () => {
        const k = btn.dataset.kind;
        if (k === "environmental") {
          this.formKind = this.getSelectedEnvType();
        } else {
          this.formKind = k === "elevation" ? "elevation" : k === "point" ? "point" : "osm";
        }
        this.formRole = this.formKind === "hazard" ? "exclude" : "include";
        if (this.formKind !== "point") {
          this.setPickingPin(false);
          this.clearPreviewMarker();
        }
        this.syncFormButtons();
        this.showFormError(null);
      });
    }

    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-point-mode]")) {
      btn.addEventListener("click", () => {
        const nextMode = btn.dataset.pointMode as DistanceMode;
        const prevMode = this.formPointMode;
        this.formPointMode = nextMode;
        if (nextMode === "radius" && prevMode !== "radius") {
          this.pinDistanceInputEl.value = "800";
        } else if (nextMode === "transit" && prevMode !== "transit") {
          this.pinDistanceInputEl.value = "20";
        } else if (nextMode === "network" && prevMode !== "network") {
          this.pinDistanceInputEl.value = "10";
        }
        this.syncFormButtons();
      });
    }

    this.pickPinBtn.addEventListener("click", () => {
      const next = !this.isPickingPin;
      this.setPickingPin(next);
      if (next && this.mobileQuery.matches) {
        this.setMobilePanelOpen(false);
      }
    });

    const syncPinFromInputs = (): void => {
      const lat = Number.parseFloat(this.pinLatInputEl.value);
      const lon = Number.parseFloat(this.pinLonInputEl.value);
      if (Number.isFinite(lat) && Number.isFinite(lon) && lat >= -90 && lat <= 90 && lon >= -180 && lon <= 180) {
        this.setPreviewMarker(lon, lat);
      }
    };
    this.pinLatInputEl.addEventListener("input", syncPinFromInputs);
    this.pinLonInputEl.addEventListener("input", syncPinFromInputs);

    this.map.on("click", (event) => {
      if (this.isPickingPin) {
        const { lng, lat } = event.lngLat;
        this.pinLatInputEl.value = lat.toFixed(6);
        this.pinLonInputEl.value = lng.toFixed(6);
        this.setPreviewMarker(lng, lat);
        this.setPickingPin(false);
        return;
      }
      this.openMapInspector(event);
    });

    for (const radio of this.hazardRadioGroupEl.querySelectorAll<HTMLInputElement>("input[type='radio']")) {
      radio.addEventListener("change", () => {
        this.syncHazardHint();
      });
    }

    for (const radio of this.envRadioGroupEl.querySelectorAll<HTMLInputElement>("input[type='radio']")) {
      radio.addEventListener("change", () => {
        this.formKind = this.getSelectedEnvType();
        this.formRole = this.formKind === "hazard" ? "exclude" : "include";
        this.syncFormButtons();
        this.showFormError(null);
      });
    }

    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-role]")) {
      btn.addEventListener("click", () => {
        this.formRole = btn.dataset.role === "exclude" ? "exclude" : "include";
        this.syncFormButtons();
      });
    }

    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-mode]")) {
      btn.addEventListener("click", () => {
        const nextMode = btn.dataset.mode as DistanceMode;
        const prevMode = this.formMode;
        this.formMode = nextMode;
        if (nextMode === "radius" && prevMode !== "radius") {
          this.distanceInputEl.value = "400";
        } else if (nextMode === "transit" && prevMode !== "transit") {
          this.distanceInputEl.value = "20";
        } else if (nextMode === "network" && prevMode !== "network") {
          this.distanceInputEl.value = "10";
        }
        this.syncFormButtons();
      });
    }

    this.addTagRowBtn.addEventListener("click", () => {
      this.tagRows.push({ key: "", values: "", anyValue: false });
      this.renderTagRows();
    });

    this.edgeBufferInputEl.addEventListener("input", () => {
      this.syncAdvancedSummary();
    });

    this.minAreaInputEl.addEventListener("input", () => {
      this.syncAdvancedSummary();
    });

    this.routeNetworkInputEl.addEventListener("input", () => {
      this.syncAdvancedSummary();
    });

    this.routeRefRegexInputEl.addEventListener("input", () => {
      this.syncAdvancedSummary();
    });

    attachAutocomplete({
      input: this.routeTypesInputEl,
      getQuery: (v) => {
        const parts = v.split(",");
        return (parts[parts.length - 1] ?? "").trim();
      },
      fetchItems: async (query, signal) => {
        const res = await fetchOsmValues("route", query, signal);
        return (res.values ?? []).map((item) => ({
          value: item.value,
          count: item.count,
          inWiki: item.inWiki,
          subtitle: item.description || undefined,
        }));
      },
      applyValue: (item) => {
        const parts = this.routeTypesInputEl.value.split(",");
        parts[parts.length - 1] = item.value;
        this.routeTypesInputEl.value = parts
          .map((p) => p.trim())
          .filter(Boolean)
          .join(", ");
      },
      emptyText: "No matching route types",
    });

    attachAutocomplete({
      input: this.routeNetworkInputEl,
      getQuery: (v) => v.trim(),
      fetchItems: async (query, signal) => {
        const res = await fetchOsmValues("network", query, signal);
        return (res.values ?? []).map((item) => ({
          value: item.value,
          count: item.count,
          inWiki: item.inWiki,
          subtitle: item.description || undefined,
        }));
      },
      applyValue: (item) => {
        this.routeNetworkInputEl.value = item.value;
        this.syncAdvancedSummary();
      },
      emptyText: "No matching networks",
    });

    attachAutocomplete({
      input: this.pinAddressInputEl,
      minChars: 3,
      debounceMs: 350,
      loadingText: "Searching SF addresses…",
      emptyText: "No matching SF addresses",
      getQuery: (v) => v.trim(),
      fetchItems: async (query, signal) => {
        const res = await fetchGeocode(query, signal);
        return (res.results ?? []).map((item) => {
          const shortName = item.displayName.split(",").slice(0, 2).join(",").trim();
          const rest = item.displayName.split(",").slice(2, 5).join(",").trim();
          return {
            value: shortName || item.displayName,
            subtitle: rest || undefined,
            meta: item,
          };
        });
      },
      applyValue: (item) => {
        const result = item.meta as GeocodeResult | undefined;
        if (!result) return;
        this.pinAddressInputEl.value = item.value;
        this.pinLatInputEl.value = result.lat.toFixed(6);
        this.pinLonInputEl.value = result.lon.toFixed(6);
        if (!this.nameInputEl.value.trim()) {
          this.nameInputEl.value = item.value;
        }
        this.setPreviewMarker(result.lon, result.lat);
        this.setPickingPin(false);
        this.map.flyTo({ center: [result.lon, result.lat], zoom: Math.max(this.map.getZoom(), 14), duration: 450 });
      },
    });

    this.cancelEditBtn.addEventListener("click", () => {
      this.resetForm();
    });

    this.toggleAllLayersBtn.addEventListener("click", () => {
      const anyVisible = this.layers.some((l) => l.visible);
      const nextVisible = !anyVisible;
      for (const layer of this.layers) {
        layer.visible = nextVisible;
      }
      this.persist();
      this.syncMapLayers();
      this.renderLayerStack();
    });

    this.clearLayersBtn.addEventListener("click", () => {
      this.layers = [];
      this.composite = null;
      this.compositeFocus = false;
      this.resetForm();
      this.persist();
      this.syncMapLayers();
      this.renderComposite();
      this.renderLayerStack();
    });

    this.layerFormEl.addEventListener("submit", (event) => {
      event.preventDefault();
      void this.handleSubmit();
    });
  }

  private async bootstrap(savedLayers: ReturnType<typeof loadPersistedState>["layers"]): Promise<void> {
    try {
      this.health = await fetchHealth();
      this.showGlobalError(null);
      this.subtitleEl.textContent = `${this.health.name} · ${formatArea(this.health.areaSqKm)}`;
      this.footerEl.textContent = `Compute: ${this.health.crs} · Render: ${this.health.exportCrs}`;
      if (this.health.elevationRangeM && this.health.elevationRangeM.length === 2) {
        const [minE, maxE] = this.health.elevationRangeM;
        this.elevRangeHintEl.textContent = `SF land elevation: ${Math.round(minE)}–${Math.round(maxE)} m (Terrarium DEM). Leave either blank for open-ended.`;
      }
      if (this.mapLoaded) {
        fitToCity(this.map, this.health.bounds);
      }
    } catch (err) {
      this.subtitleEl.textContent = "Backend unavailable";
      this.showGlobalError(err instanceof Error ? err.message : "Could not reach backend API.");
      return;
    }

    if (savedLayers.length === 0) {
      return;
    }

    // Progressive restore: render fast layers immediately instead of waiting for the slowest one.
    const emptyFc: GeoJSONFeatureCollection = { type: "FeatureCollection", features: [] };
    this.layers = savedLayers.map((saved) => ({
      ...saved,
      kind: saved.kind ?? "osm",
      sourceFeatureCount: 0,
      cached: false,
      computeMs: 0,
      stats: { areaSqKm: 0, percentOfCity: 0, featureCount: 0 },
      geometry: emptyFc,
      sourceGeometry: null,
      pending: true,
    }));
    this.renderLayerStack();

    let remaining = savedLayers.length;
    const failedNames: string[] = [];
    const updateRestoreSubtitle = (): void => {
      if (!this.health) return;
      this.subtitleEl.textContent =
        remaining > 0
          ? `Loading ${remaining} layer${remaining === 1 ? "" : "s"}…`
          : `${this.health.name} · ${formatArea(this.health.areaSqKm)}`;
    };
    updateRestoreSubtitle();

    const restoreLayer = async (saved: PersistedLayer): Promise<void> => {
        const kind = saved.kind ?? "osm";
        try {
          let res: LayerResponse;
          if (kind === "elevation" && saved.elevationSpec) {
            res = await createLayer({ ...saved.elevationSpec, kind: "elevation" });
          } else if (kind === "fog" && saved.fogSpec) {
            res = await createLayer({ ...saved.fogSpec, kind: "fog" });
          } else if (kind === "canopy" && saved.canopySpec) {
            res = await createLayer({ ...saved.canopySpec, kind: "canopy" });
          } else if (kind === "hazard" && saved.hazardSpec) {
            res = await createLayer({ ...saved.hazardSpec, kind: "hazard" });
          } else if (kind === "point" && saved.pointSpec) {
            res = await createLayer({ ...saved.pointSpec, kind: "point" });
          } else if (saved.spec) {
            // Two-phase: fetch raw OSM geometry fast if layer compute is slow.
            const srcPromise = fetchLayerSource({
              tags: saved.spec.tags ?? {},
              minAreaSqM: saved.spec.minAreaSqM ?? null,
              routeStops: saved.spec.routeStops ?? null,
            })
              .then((srcRes) => {
                const target = this.layers.find((l) => l.clientId === saved.clientId);
                if (target && target.pending) {
                  target.sourceGeometry = srcRes.sourceGeometry;
                  target.sourceFeatureCount = srcRes.sourceFeatureCount;
                  this.syncMapLayers();
                  this.renderLayerStack();
                }
                return srcRes;
              })
              .catch(() => null);
            const fullRes = await createLayer({
              ...saved.spec,
              kind: "osm",
              includeSourceGeometry: false,
            });
            const srcRes = await srcPromise;
            res = srcRes
              ? { ...fullRes, sourceGeometry: srcRes.sourceGeometry }
              : fullRes;
          } else {
            throw new Error("Invalid saved layer spec");
          }

          const idx = this.layers.findIndex((l) => l.clientId === saved.clientId);
          if (idx >= 0) {
            this.layers[idx] = {
              ...saved,
              kind,
              layerId: res.layerId,
              sourceFeatureCount: res.sourceFeatureCount,
              cached: res.cached,
              computeMs: res.computeMs,
              stats: res.stats,
              geometry: res.geometry,
              sourceGeometry: res.sourceGeometry ?? null,
              pending: false,
            };
          }
          this.syncMapLayers();
          this.renderLayerStack();
          this.scheduleCompositeRecompute();
        } catch {
          failedNames.push(saved.name);
          this.layers = this.layers.filter((l) => l.clientId !== saved.clientId);
          this.syncMapLayers();
          this.renderLayerStack();
        } finally {
          remaining -= 1;
          updateRestoreSubtitle();
        }
    };

    // Cap parallel restore requests so reloads don't saturate max-instances=1 concurrency.
    const queue = [...savedLayers];
    const workerCount = Math.min(3, queue.length);
    await Promise.all(
      Array.from({ length: workerCount }, async () => {
        while (queue.length > 0) {
          const next = queue.shift();
          if (next) await restoreLayer(next);
        }
      }),
    );

    if (failedNames.length > 0) {
      this.showGlobalError(`Failed to restore: ${failedNames.join(", ")}.`);
    }
    this.persist();
    await this.recomputeComposite();
  }

  private showGlobalError(message: string | null): void {
    if (!message) {
      this.globalErrorEl.hidden = true;
      this.globalErrorEl.textContent = "";
    } else {
      this.globalErrorEl.hidden = false;
      this.globalErrorEl.textContent = message;
    }
  }

  private showFormError(message: string | null): void {
    if (!message) {
      this.formErrorEl.hidden = true;
      this.formErrorEl.textContent = "";
    } else {
      this.formErrorEl.hidden = false;
      this.formErrorEl.textContent = message;
    }
  }

  private nextIncludeColor(): string {
    const color = INCLUDE_PALETTE[this.colorCursor % INCLUDE_PALETTE.length];
    this.colorCursor += 1;
    return color;
  }

  private persist(): void {
    savePersistedState({
      version: 1,
      includeMode: this.includeMode,
      compositeVisible: this.compositeVisible,
      compositeOpacity: this.compositeOpacity,
      layers: this.layers
        .filter((layer) => !layer.pending)
        .map((layer) => ({
          clientId: layer.clientId,
          layerId: layer.layerId,
          name: layer.name,
          kind: layer.kind ?? "osm",
          role: layer.role,
          color: layer.color,
          visible: layer.visible,
          showBuffer: layer.showBuffer ?? true,
          opacity: layer.opacity,
          spec: layer.spec,
          elevationSpec: layer.elevationSpec,
          fogSpec: layer.fogSpec,
          canopySpec: layer.canopySpec,
          hazardSpec: layer.hazardSpec,
          pointSpec: layer.pointSpec,
        })),
    });
  }

  private isMobileViewport(): boolean {
    return this.mobileQuery.matches;
  }

  private syncMobilePanelState(): void {
    const collapsed = this.isMobileViewport() && !this.mobilePanelOpen;
    this.panelEl.classList.toggle("mobile-collapsed", collapsed);
    this.mobilePanelToggleBtn.setAttribute("aria-expanded", String(!collapsed));
    this.mobilePanelToggleBtn.textContent = collapsed ? "Layers" : "Done";
  }

  private setMobilePanelOpen(open: boolean): void {
    this.mobilePanelOpen = open;
    if (open && this.isMobileViewport() && this.presetsOpen) {
      this.setPresetsOpen(false);
    }
    this.syncMobilePanelState();
  }

  private setPresetsOpen(open: boolean): void {
    if (open && this.isMobileViewport() && this.mobilePanelOpen) {
      this.mobilePanelOpen = false;
      this.syncMobilePanelState();
    }
    this.presetsOpen = open;
    this.presetListEl.hidden = !open;
    this.presetFeaturedEl.hidden = open;
    this.presetsToggleBtn.setAttribute("aria-expanded", String(open));
    this.presetsToggleLabelEl.textContent = open ? "Hide" : `All (${SF_PRESETS.length})`;
    this.presetsChevronEl.textContent = open ? "▾" : "▴";
  }

  private createPresetChip(preset: Preset): HTMLButtonElement {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "preset-chip";
    chip.title =
      preset.kind === "elevation" && preset.elevationSpec
        ? `${preset.role === "exclude" ? "Exclude" : "Include"} · Elevation ${summarizeElevation(preset.elevationSpec)}`
        : preset.kind === "fog" && preset.fogSpec
          ? `${preset.role === "exclude" ? "Exclude" : "Include"} · Fog ${summarizeFogBands(preset.fogSpec.bands)}`
          : preset.kind === "canopy" && preset.canopySpec
            ? `${preset.role === "exclude" ? "Exclude" : "Include"} · Tree canopy ${summarizeCanopy(preset.canopySpec)}`
            : preset.kind === "hazard" && preset.hazardSpec
              ? `${preset.role === "exclude" ? "Exclude" : "Include"} · ${HAZARD_META[preset.hazardSpec.hazardType].label}`
              : preset.spec
                ? `${preset.role === "exclude" ? "Exclude" : "Include"} · ${formatBudget(preset.spec.distanceMode, preset.spec.timeMinutes, preset.spec.distanceM)}`
                : preset.label;

    const dot = document.createElement("span");
    dot.className = "preset-dot";
    dot.style.backgroundColor = preset.color;

    chip.append(dot, preset.label);
    chip.addEventListener("click", () => this.applyPreset(preset));
    return chip;
  }

  private renderPresets(): void {
    const featuredIds = ["parks", "high_quality_transit", "busy_roads"];
    this.presetFeaturedEl.replaceChildren();
    for (const id of featuredIds) {
      const preset = SF_PRESETS.find((p) => p.id === id);
      if (preset) {
        this.presetFeaturedEl.append(this.createPresetChip(preset));
      }
    }
    this.setPresetsOpen(this.presetsOpen);

    this.presetListEl.replaceChildren();
    for (const category of PRESET_CATEGORIES) {
      const presets = SF_PRESETS.filter((p) => p.category === category.id);
      if (presets.length === 0) continue;

      const group = document.createElement("div");
      group.className = "preset-group";

      const heading = document.createElement("span");
      heading.className = "preset-group-label";
      heading.textContent = category.label;

      const chips = document.createElement("div");
      chips.className = "preset-chips";

      for (const preset of presets) {
        chips.append(this.createPresetChip(preset));
      }

      group.append(heading, chips);
      this.presetListEl.append(group);
    }
  }

  private hasRouteStopsInput(): boolean {
    return Boolean(this.routeNetworkInputEl.value.trim() || this.routeRefRegexInputEl.value.trim());
  }

  private populateAdvancedFields(
    routeStops: RouteStopsFilter | null | undefined,
    networkEdgeBufferM?: number | null,
    minAreaSqM?: number | null,
  ): void {
    this.routeTypesInputEl.value = routeStops?.routeTypes?.length
      ? routeStops.routeTypes.join(", ")
      : "";
    this.routeNetworkInputEl.value = routeStops?.network ?? "";
    this.routeRefRegexInputEl.value = routeStops?.refRegex ?? "";

    const customEdgeBuffer =
      (this.formMode === "network" || this.formMode === "transit") &&
      networkEdgeBufferM != null &&
      networkEdgeBufferM !== 30;
    const hasMinArea = minAreaSqM != null && minAreaSqM > 0;
    this.advancedDetailsEl.open = Boolean(routeStops) || customEdgeBuffer || hasMinArea;
    this.syncAdvancedSummary();
  }

  private syncAdvancedSummary(): void {
    const edgeVal = Number.parseFloat(this.edgeBufferInputEl.value);
    const minAreaVal = Number.parseFloat(this.minAreaInputEl.value);
    const parts: string[] = [];
    if (Number.isFinite(minAreaVal) && minAreaVal > 0) {
      parts.push(`≥ ${minAreaVal.toLocaleString()} m²`);
    }
    if (
      (this.formMode === "network" || this.formMode === "transit") &&
      Number.isFinite(edgeVal) &&
      edgeVal !== 30
    ) {
      parts.push(`edge buffer ${edgeVal}m`);
    }
    if (this.hasRouteStopsInput()) parts.push("transit stops");
    this.advancedSummaryEl.textContent =
      parts.length > 0 ? `Advanced filters · ${parts.join(", ")}` : "Advanced filters";
  }

  private applyPreset(preset: Preset): void {
    this.editingClientId = null;
    this.editingColor = preset.color;
    this.formKind = preset.kind;
    this.formVisible = true;
    this.layerFormEl.hidden = false;
    this.builderToggleBtn.textContent = "Hide";
    this.builderHeadingEl.textContent = "Add layer";
    this.cancelEditBtn.hidden = true;
    this.submitBtn.textContent = "Add layer";

    this.nameInputEl.value = preset.name;
    this.formRole = preset.role;
    if (this.isMobileViewport()) {
      this.setMobilePanelOpen(true);
    }

    if (preset.kind === "elevation" && preset.elevationSpec) {
      this.populateAdvancedFields(null);
      this.elevMinInputEl.value =
        preset.elevationSpec.minElevationM != null ? String(preset.elevationSpec.minElevationM) : "";
      this.elevMaxInputEl.value =
        preset.elevationSpec.maxElevationM != null ? String(preset.elevationSpec.maxElevationM) : "";
    } else if (preset.kind === "fog" && preset.fogSpec) {
      this.populateAdvancedFields(null);
      this.setSelectedEnvType("fog");
      this.setSelectedFogBands(preset.fogSpec.bands);
    } else if (preset.kind === "canopy" && preset.canopySpec) {
      this.populateAdvancedFields(null);
      this.setSelectedEnvType("canopy");
      this.canopyMinInputEl.value =
        preset.canopySpec.minCanopyPct != null ? String(preset.canopySpec.minCanopyPct) : "";
      this.canopyMaxInputEl.value =
        preset.canopySpec.maxCanopyPct != null ? String(preset.canopySpec.maxCanopyPct) : "";
    } else if (preset.kind === "hazard" && preset.hazardSpec) {
      this.populateAdvancedFields(null);
      this.setSelectedEnvType("hazard");
      this.setSelectedHazardType(preset.hazardSpec.hazardType);
      this.syncHazardHint();
    } else if (preset.spec) {
      this.formMode = preset.spec.distanceMode;
      this.edgeBufferInputEl.value = String(preset.spec.networkEdgeBufferM ?? 30);
      this.minAreaInputEl.value =
        preset.spec.minAreaSqM != null && preset.spec.minAreaSqM > 0
          ? String(preset.spec.minAreaSqM)
          : "";
      this.populateAdvancedFields(
        preset.spec.routeStops,
        preset.spec.networkEdgeBufferM,
        preset.spec.minAreaSqM,
      );
      this.distanceInputEl.value =
        preset.spec.distanceMode === "radius"
          ? String(preset.spec.distanceM ?? 400)
          : String(toWalkMinutes(preset.spec.timeMinutes, preset.spec.distanceM));
      const entries = Object.entries(preset.spec.tags ?? {});
      this.tagRows =
        entries.length > 0
          ? entries.map(([key, val]) =>
              val === true
                ? { key, values: "", anyValue: true }
                : { key, values: val.join(", "), anyValue: false },
            )
          : [{ key: "", values: "", anyValue: false }];
      this.renderTagRows();
    }

    this.syncFormButtons();
    this.showFormError(null);
    this.setPresetsOpen(false);

    this.layerFormEl.classList.remove("flash");
    void this.layerFormEl.offsetWidth;
    this.layerFormEl.classList.add("flash");
  }

  private loadLayerIntoForm(layer: ActiveLayer): void {
    this.editingClientId = layer.clientId;
    this.editingColor = layer.color;
    this.formKind = layer.kind ?? "osm";
    this.formVisible = true;
    this.layerFormEl.hidden = false;
    this.builderToggleBtn.textContent = "Hide";
    this.builderHeadingEl.textContent = `Edit "${layer.name}"`;
    this.cancelEditBtn.hidden = false;
    this.submitBtn.textContent = "Save changes";

    this.nameInputEl.value = layer.name;
    this.formRole = layer.role;

    if (this.formKind === "elevation" && layer.elevationSpec) {
      this.populateAdvancedFields(null);
      this.elevMinInputEl.value =
        layer.elevationSpec.minElevationM != null ? String(layer.elevationSpec.minElevationM) : "";
      this.elevMaxInputEl.value =
        layer.elevationSpec.maxElevationM != null ? String(layer.elevationSpec.maxElevationM) : "";
    } else if (this.formKind === "fog" && layer.fogSpec) {
      this.populateAdvancedFields(null);
      this.setSelectedEnvType("fog");
      this.setSelectedFogBands(layer.fogSpec.bands);
    } else if (this.formKind === "canopy" && layer.canopySpec) {
      this.populateAdvancedFields(null);
      this.setSelectedEnvType("canopy");
      this.canopyMinInputEl.value =
        layer.canopySpec.minCanopyPct != null ? String(layer.canopySpec.minCanopyPct) : "";
      this.canopyMaxInputEl.value =
        layer.canopySpec.maxCanopyPct != null ? String(layer.canopySpec.maxCanopyPct) : "";
    } else if (this.formKind === "hazard" && layer.hazardSpec) {
      this.populateAdvancedFields(null);
      this.setSelectedEnvType("hazard");
      this.setSelectedHazardType(layer.hazardSpec.hazardType);
      this.syncHazardHint();
    } else if (this.formKind === "point" && layer.pointSpec) {
      this.populateAdvancedFields(null);
      this.formPointMode = layer.pointSpec.distanceMode;
      this.pinLatInputEl.value = String(layer.pointSpec.lat);
      this.pinLonInputEl.value = String(layer.pointSpec.lon);
      this.pinDistanceInputEl.value =
        layer.pointSpec.distanceMode === "radius"
          ? String(layer.pointSpec.distanceM ?? 800)
          : String(toWalkMinutes(layer.pointSpec.timeMinutes, layer.pointSpec.distanceM));
      this.pinEdgeBufferInputEl.value = String(layer.pointSpec.networkEdgeBufferM ?? 30);
      this.setPreviewMarker(layer.pointSpec.lon, layer.pointSpec.lat);
      this.map.flyTo({
        center: [layer.pointSpec.lon, layer.pointSpec.lat],
        zoom: Math.max(this.map.getZoom(), 14),
        duration: 400,
      });
    } else if (layer.spec) {
      this.formMode = layer.spec.distanceMode;
      this.edgeBufferInputEl.value = String(layer.spec.networkEdgeBufferM ?? 30);
      this.minAreaInputEl.value =
        layer.spec.minAreaSqM != null && layer.spec.minAreaSqM > 0
          ? String(layer.spec.minAreaSqM)
          : "";
      this.populateAdvancedFields(
        layer.spec.routeStops,
        layer.spec.networkEdgeBufferM,
        layer.spec.minAreaSqM,
      );
      this.distanceInputEl.value =
        layer.spec.distanceMode === "radius"
          ? String(layer.spec.distanceM ?? 400)
          : String(toWalkMinutes(layer.spec.timeMinutes, layer.spec.distanceM));
      const entries = Object.entries(layer.spec.tags ?? {});
      this.tagRows =
        entries.length > 0
          ? entries.map(([key, val]) =>
              val === true
                ? { key, values: "", anyValue: true }
                : { key, values: val.join(", "), anyValue: false },
            )
          : [{ key: "", values: "", anyValue: false }];
      this.renderTagRows();
    }

    this.syncFormButtons();
    this.showFormError(null);
    this.layerFormEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  private resetForm(): void {
    this.editingClientId = null;
    this.editingColor = null;
    this.builderHeadingEl.textContent = "Add layer";
    this.cancelEditBtn.hidden = true;
    this.submitBtn.textContent = "Add layer";
    this.nameInputEl.value = "";
    this.formKind = "osm";
    this.formRole = "include";
    this.formMode = "radius";
    this.distanceInputEl.value = "400";
    this.edgeBufferInputEl.value = "30";
    this.minAreaInputEl.value = "";
    this.elevMinInputEl.value = "";
    this.elevMaxInputEl.value = "";
    this.setSelectedEnvType("fog");
    this.setSelectedFogBands(["low"]);
    this.canopyMinInputEl.value = "";
    this.canopyMaxInputEl.value = "";
    this.setSelectedHazardType("liquefaction");
    this.syncHazardHint();
    this.formPointMode = "radius";
    this.pinAddressInputEl.value = "";
    this.pinLatInputEl.value = "";
    this.pinLonInputEl.value = "";
    this.pinDistanceInputEl.value = "800";
    this.pinEdgeBufferInputEl.value = "30";
    this.setPickingPin(false);
    this.clearPreviewMarker();
    this.tagRows = [{ key: "", values: "", anyValue: false }];
    this.populateAdvancedFields(null, 30, null);
    this.syncFormButtons();
    this.renderTagRows();
    this.showFormError(null);
  }

  private syncFormButtons(): void {
    const isEnvironmental =
      this.formKind === "fog" || this.formKind === "canopy" || this.formKind === "hazard";
    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-kind]")) {
      const target = btn.dataset.kind;
      const active = target === "environmental" ? isEnvironmental : target === this.formKind;
      btn.classList.toggle("active", active);
    }
    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-role]")) {
      btn.classList.toggle("active", btn.dataset.role === this.formRole);
    }
    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-mode]")) {
      btn.classList.toggle("active", btn.dataset.mode === this.formMode);
    }
    for (const btn of this.layerFormEl.querySelectorAll<HTMLButtonElement>("[data-point-mode]")) {
      btn.classList.toggle("active", btn.dataset.pointMode === this.formPointMode);
    }
    this.nameFieldEl.hidden = this.formKind === "hazard";
    this.osmFieldsEl.hidden = this.formKind !== "osm";
    this.elevationFieldsEl.hidden = this.formKind !== "elevation";
    this.environmentalFieldsEl.hidden = !isEnvironmental;
    this.envFogFieldsEl.hidden = this.formKind !== "fog";
    this.envCanopyFieldsEl.hidden = this.formKind !== "canopy";
    this.hazardFieldsEl.hidden = this.formKind !== "hazard";
    this.pointFieldsEl.hidden = this.formKind !== "point";
    const isOsmTime = this.formMode !== "radius";
    this.distanceLabelEl.textContent = isOsmTime ? "Time (min)" : "Distance (m)";
    this.distanceInputEl.max = isOsmTime ? "60" : "5000";

    const isPointTime = this.formPointMode !== "radius";
    this.pinDistanceLabelEl.textContent = isPointTime ? "Time (min)" : "Distance (m)";
    this.pinDistanceInputEl.max = isPointTime ? "60" : "5000";

    this.edgeBufferFieldEl.hidden = this.formMode === "radius";
    this.pinEdgeBufferFieldEl.hidden = this.formPointMode === "radius";
    this.syncHazardHint();
    this.syncAdvancedSummary();
  }

  private setPickingPin(active: boolean): void {
    this.isPickingPin = active;
    this.pickPinBtn.classList.toggle("active", active);
    this.pickPinBtn.textContent = active ? "Click anywhere on the map…" : "Drop pin on map";
    this.map.getCanvasContainer().classList.toggle("picking-pin", active);
  }

  private updatePreviewCircle(lon: number, lat: number): void {
    if (!this.mapLoaded || this.formKind !== "point") {
      this.clearPreviewCircle();
      return;
    }
    const val = Number.parseFloat(this.pinDistanceInputEl.value);
    const radiusM =
      this.formPointMode === "radius"
        ? Number.isFinite(val) && val > 0 ? val : 800
        : (Number.isFinite(val) && val > 0 ? val : 10) * WALK_METERS_PER_MIN;
    const steps = 48;
    const cosLat = Math.cos((lat * Math.PI) / 180);
    const dLat = radiusM / 111320;
    const dLon = radiusM / (111320 * Math.max(0.1, cosLat));
    const ring: Array<[number, number]> = [];
    for (let i = 0; i <= steps; i++) {
      const a = (i / steps) * Math.PI * 2;
      ring.push([lon + Math.cos(a) * dLon, lat + Math.sin(a) * dLat]);
    }
    const fc: GeoJSONFeatureCollection = {
      type: "FeatureCollection",
      features: [
        {
          type: "Feature",
          geometry: { type: "Polygon", coordinates: [ring] },
          properties: {},
        },
      ],
    };
    const existing = this.map.getSource(this.previewCircleSrcId) as maplibregl.GeoJSONSource | undefined;
    if (existing) {
      existing.setData(asMapGeoJSON(fc));
    } else {
      this.map.addSource(this.previewCircleSrcId, { type: "geojson", data: asMapGeoJSON(fc) });
      this.map.addLayer({
        id: this.previewCircleFillId,
        type: "fill",
        source: this.previewCircleSrcId,
        paint: { "fill-color": "#2563eb", "fill-opacity": 0.08 },
      });
      this.map.addLayer({
        id: this.previewCircleLineId,
        type: "line",
        source: this.previewCircleSrcId,
        paint: { "line-color": "#2563eb", "line-width": 1.25, "line-dasharray": [3, 2], "line-opacity": 0.6 },
      });
    }
  }

  private clearPreviewCircle(): void {
    if (!this.mapLoaded) return;
    if (this.map.getLayer(this.previewCircleLineId)) this.map.removeLayer(this.previewCircleLineId);
    if (this.map.getLayer(this.previewCircleFillId)) this.map.removeLayer(this.previewCircleFillId);
    if (this.map.getSource(this.previewCircleSrcId)) this.map.removeSource(this.previewCircleSrcId);
  }

  private setPreviewMarker(lon: number, lat: number): void {
    if (!this.previewMarker) {
      this.previewMarker = new maplibregl.Marker({ color: "#2563eb", draggable: true })
        .setLngLat([lon, lat])
        .addTo(this.map);
      this.previewMarker.on("drag", () => {
        const ll = this.previewMarker?.getLngLat();
        if (!ll) return;
        this.updatePreviewCircle(ll.lng, ll.lat);
      });
      this.previewMarker.on("dragend", () => {
        const ll = this.previewMarker?.getLngLat();
        if (!ll) return;
        this.pinLatInputEl.value = ll.lat.toFixed(6);
        this.pinLonInputEl.value = ll.lng.toFixed(6);
        this.updatePreviewCircle(ll.lng, ll.lat);
      });
    } else {
      this.previewMarker.setLngLat([lon, lat]);
    }
    this.updatePreviewCircle(lon, lat);
  }

  private clearPreviewMarker(): void {
    if (this.previewMarker) {
      this.previewMarker.remove();
      this.previewMarker = null;
    }
    this.clearPreviewCircle();
  }

  private getSelectedEnvType(): "fog" | "canopy" | "hazard" {
    const checked = this.envRadioGroupEl.querySelector<HTMLInputElement>("input[type='radio']:checked");
    if (checked?.value === "canopy") return "canopy";
    if (checked?.value === "hazard") return "hazard";
    return "fog";
  }

  private setSelectedEnvType(envType: "fog" | "canopy" | "hazard"): void {
    for (const radio of this.envRadioGroupEl.querySelectorAll<HTMLInputElement>("input[type='radio']")) {
      radio.checked = radio.value === envType;
    }
  }

  private getSelectedFogBands(): FogBand[] {
    const selected: FogBand[] = [];
    for (const input of this.fogCheckboxGroupEl.querySelectorAll<HTMLInputElement>("input[type='checkbox']:checked")) {
      selected.push(input.value as FogBand);
    }
    return FOG_BAND_ORDER.filter((b) => selected.includes(b));
  }

  private setSelectedFogBands(bands: FogBand[]): void {
    const bandSet = new Set<FogBand>(bands);
    for (const input of this.fogCheckboxGroupEl.querySelectorAll<HTMLInputElement>("input[type='checkbox']")) {
      input.checked = bandSet.has(input.value as FogBand);
    }
  }

  private getSelectedHazardType(): HazardType {
    const checked = this.hazardRadioGroupEl.querySelector<HTMLInputElement>("input[type='radio']:checked");
    return (checked?.value as HazardType) || "liquefaction";
  }

  private setSelectedHazardType(hazardType: HazardType): void {
    for (const radio of this.hazardRadioGroupEl.querySelectorAll<HTMLInputElement>("input[type='radio']")) {
      radio.checked = radio.value === hazardType;
    }
  }

  private syncHazardHint(): void {
    const hazardType = this.getSelectedHazardType();
    const meta = HAZARD_META[hazardType];
    if (!meta) {
      this.hazardDescHintEl.textContent = "";
      return;
    }
    this.hazardDescHintEl.replaceChildren(
      `${meta.description} Source: `,
      createSourceLink(meta.sourceLabel, meta.sourceUrl),
    );
  }

  private renderTagRows(): void {
    for (const cleanup of this.autocompleteCleanups) {
      cleanup();
    }
    this.autocompleteCleanups = [];
    this.tagRowsEl.replaceChildren();
    this.tagRows.forEach((row, index) => {
      const rowEl = document.createElement("div");
      rowEl.className = "tag-row";

      const keyInput = document.createElement("input");
      keyInput.type = "text";
      keyInput.className = "text-input";
      keyInput.placeholder = "key (amenity)";
      keyInput.autocomplete = "off";
      keyInput.value = row.key;
      keyInput.addEventListener("input", () => {
        row.key = keyInput.value;
      });

      const valInput = document.createElement("input");
      valInput.type = "text";
      valInput.className = "text-input";
      valInput.placeholder = row.anyValue ? "any value (*)" : "val1, val2";
      valInput.autocomplete = "off";
      valInput.value = row.anyValue ? "" : row.values;
      valInput.disabled = row.anyValue;
      valInput.addEventListener("input", () => {
        row.values = valInput.value;
      });

      this.autocompleteCleanups.push(
        attachAutocomplete({
          input: keyInput,
          getQuery: (v) => v.trim(),
          fetchItems: async (query, signal) => {
            const res = await fetchOsmKeys(query, signal);
            return (res.keys ?? []).map((item) => ({
              value: item.key,
              count: item.count,
              inWiki: item.inWiki,
            }));
          },
          applyValue: (item) => {
            row.key = item.value;
            keyInput.value = item.value;
            if (!row.anyValue) {
              valInput.focus();
            }
          },
          emptyText: "No matching OSM keys",
        }),
      );

      this.autocompleteCleanups.push(
        attachAutocomplete({
          input: valInput,
          getQuery: (v) => {
            const parts = v.split(",");
            return (parts[parts.length - 1] ?? "").trim();
          },
          fetchItems: async (query, signal) => {
            const currentKey = row.key.trim();
            if (!currentKey) return [];
            const res = await fetchOsmValues(currentKey, query, signal);
            return (res.values ?? []).map((item) => ({
              value: item.value,
              count: item.count,
              inWiki: item.inWiki,
              subtitle: item.description || undefined,
            }));
          },
          applyValue: (item) => {
            const parts = valInput.value.split(",");
            parts[parts.length - 1] = item.value;
            const nextVal = parts
              .map((p) => p.trim())
              .filter(Boolean)
              .join(", ");
            row.values = nextVal;
            valInput.value = nextVal;
          },
          emptyText: row.key.trim() ? "No matching values" : "Enter an OSM key first",
        }),
      );

      const anyLabel = document.createElement("label");
      anyLabel.className = "any-toggle";
      anyLabel.title = "Match any value for this OSM key";
      const anyCheck = document.createElement("input");
      anyCheck.type = "checkbox";
      anyCheck.checked = row.anyValue;
      anyCheck.addEventListener("change", () => {
        row.anyValue = anyCheck.checked;
        valInput.disabled = row.anyValue;
        valInput.placeholder = row.anyValue ? "any value (*)" : "val1, val2";
        if (row.anyValue) {
          valInput.value = "";
          row.values = "";
        }
      });
      anyLabel.append(anyCheck, "Any");

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "row-remove-btn";
      removeBtn.textContent = "×";
      removeBtn.title = "Remove tag row";
      removeBtn.disabled = this.tagRows.length <= 1;
      removeBtn.addEventListener("click", () => {
        this.tagRows.splice(index, 1);
        this.renderTagRows();
      });

      rowEl.append(keyInput, valInput, anyLabel, removeBtn);
      this.tagRowsEl.append(rowEl);
    });
  }

  private buildRequestFromForm():
    | { name: string; kind: "osm"; spec: LayerRequest }
    | { name: string; kind: "elevation"; elevationSpec: ElevationLayerRequest }
    | { name: string; kind: "fog"; fogSpec: FogLayerRequest }
    | { name: string; kind: "canopy"; canopySpec: CanopyLayerRequest }
    | { name: string; kind: "hazard"; hazardSpec: HazardLayerRequest }
    | { name: string; kind: "point"; pointSpec: PointLayerRequest }
    | { error: string } {
    if (this.formKind === "point") {
      const lat = Number.parseFloat(this.pinLatInputEl.value);
      const lon = Number.parseFloat(this.pinLonInputEl.value);
      if (!Number.isFinite(lat) || !Number.isFinite(lon) || lat < -90 || lat > 90 || lon < -180 || lon > 180) {
        return { error: "Drop a pin on the map or enter valid latitude/longitude coordinates." };
      }
      const budgetVal = Number.parseFloat(this.pinDistanceInputEl.value);
      const isTime = this.formPointMode !== "radius";
      if (isTime && (!Number.isFinite(budgetVal) || budgetVal <= 0 || budgetVal > 60)) {
        return { error: "Time must be between 1 and 60 minutes." };
      }
      if (!isTime && (!Number.isFinite(budgetVal) || budgetVal <= 0 || budgetVal > 5000)) {
        return { error: "Distance must be between 1 and 5000 meters." };
      }
      const edgeBufferM = Number.parseFloat(this.pinEdgeBufferInputEl.value);
      if (isTime && (!Number.isFinite(edgeBufferM) || edgeBufferM < 5 || edgeBufferM > 100)) {
        return { error: "Walk edge buffer must be between 5 and 100 meters." };
      }
      const pointSpec: PointLayerRequest = {
        lon,
        lat,
        distanceMode: this.formPointMode,
        timeMinutes: isTime ? budgetVal : null,
        distanceM: isTime ? null : budgetVal,
        networkEdgeBufferM: isTime ? edgeBufferM : 30,
      };
      const rawName = this.nameInputEl.value.trim();
      return {
        name: rawName || `Location (${formatBudget(this.formPointMode, pointSpec.timeMinutes, pointSpec.distanceM)})`,
        kind: "point",
        pointSpec,
      };
    }

    if (this.formKind === "fog") {
      const bands = this.getSelectedFogBands();
      if (bands.length === 0) {
        return { error: "Select at least one summertime fog band." };
      }
      const fogSpec: FogLayerRequest = { bands };
      const rawName = this.nameInputEl.value.trim();
      return {
        name: rawName || deriveFogName(bands),
        kind: "fog",
        fogSpec,
      };
    }

    if (this.formKind === "canopy") {
      const minRaw = this.canopyMinInputEl.value.trim();
      const maxRaw = this.canopyMaxInputEl.value.trim();
      const minCanopyPct = minRaw === "" ? null : Number.parseFloat(minRaw);
      const maxCanopyPct = maxRaw === "" ? null : Number.parseFloat(maxRaw);

      if (minCanopyPct === null && maxCanopyPct === null) {
        return { error: "Enter a min canopy %, a max canopy %, or both." };
      }
      if (minCanopyPct !== null && (!Number.isFinite(minCanopyPct) || minCanopyPct < 0 || minCanopyPct > 100)) {
        return { error: "Min canopy % must be between 0 and 100." };
      }
      if (maxCanopyPct !== null && (!Number.isFinite(maxCanopyPct) || maxCanopyPct < 0 || maxCanopyPct > 100)) {
        return { error: "Max canopy % must be between 0 and 100." };
      }
      if (minCanopyPct !== null && maxCanopyPct !== null && minCanopyPct > maxCanopyPct) {
        return { error: "Min canopy % must be less than or equal to max canopy %." };
      }

      const canopySpec: CanopyLayerRequest = { minCanopyPct, maxCanopyPct };
      const rawName = this.nameInputEl.value.trim();
      return {
        name: rawName || deriveCanopyName(canopySpec),
        kind: "canopy",
        canopySpec,
      };
    }

    if (this.formKind === "hazard") {
      const hazardType = this.getSelectedHazardType();
      const hazardSpec: HazardLayerRequest = { hazardType };
      return {
        name: HAZARD_META[hazardType]?.label || hazardType,
        kind: "hazard",
        hazardSpec,
      };
    }

    if (this.formKind === "elevation") {
      const minRaw = this.elevMinInputEl.value.trim();
      const maxRaw = this.elevMaxInputEl.value.trim();
      const minElevationM = minRaw === "" ? null : Number.parseFloat(minRaw);
      const maxElevationM = maxRaw === "" ? null : Number.parseFloat(maxRaw);

      if (minElevationM === null && maxElevationM === null) {
        return { error: "Enter a min elevation, a max elevation, or both." };
      }
      if (minElevationM !== null && (!Number.isFinite(minElevationM) || minElevationM < -50 || minElevationM > 1000)) {
        return { error: "Min elevation must be between -50 and 1000 meters." };
      }
      if (maxElevationM !== null && (!Number.isFinite(maxElevationM) || maxElevationM < -50 || maxElevationM > 1000)) {
        return { error: "Max elevation must be between -50 and 1000 meters." };
      }
      if (minElevationM !== null && maxElevationM !== null && minElevationM > maxElevationM) {
        return { error: "Min elevation must be less than or equal to max elevation." };
      }

      const elevationSpec: ElevationLayerRequest = { minElevationM, maxElevationM };
      const rawName = this.nameInputEl.value.trim();
      return {
        name: rawName || deriveElevationName(elevationSpec),
        kind: "elevation",
        elevationSpec,
      };
    }

    const budgetVal = Number.parseFloat(this.distanceInputEl.value);
    const isTime = this.formMode !== "radius";
    if (isTime && (!Number.isFinite(budgetVal) || budgetVal <= 0 || budgetVal > 60)) {
      return { error: "Time must be between 1 and 60 minutes." };
    }
    if (!isTime && (!Number.isFinite(budgetVal) || budgetVal <= 0 || budgetVal > 5000)) {
      return { error: "Distance must be between 1 and 5000 meters." };
    }
    const edgeBufferM = Number.parseFloat(this.edgeBufferInputEl.value);
    if (isTime && (!Number.isFinite(edgeBufferM) || edgeBufferM < 5 || edgeBufferM > 100)) {
      return { error: "Edge buffer must be between 5 and 100 meters." };
    }
    const minAreaRaw = this.minAreaInputEl.value.trim();
    const minAreaSqM = minAreaRaw === "" ? null : Number.parseFloat(minAreaRaw);
    if (minAreaSqM !== null && (!Number.isFinite(minAreaSqM) || minAreaSqM < 0 || minAreaSqM > 10_000_000)) {
      return { error: "Min area must be between 0 and 10,000,000 m²." };
    }

    const tags: TagMap = {};
    for (const row of this.tagRows) {
      const key = row.key.trim();
      const rawVals = row.values.trim();
      if (!key && !rawVals && !row.anyValue) {
        continue;
      }
      if (!key) {
        return { error: "Each tag row needs an OSM key (e.g. amenity, leisure, highway)." };
      }
      if (row.anyValue) {
        tags[key] = true;
      } else {
        const values = row.values
          .split(",")
          .map((v) => v.trim())
          .filter(Boolean);
        if (values.length === 0) {
          return { error: `Enter comma-separated values for "${key}", or check "Any".` };
        }
        tags[key] = values;
      }
    }

    let routeStops: RouteStopsFilter | null = null;
    if (this.hasRouteStopsInput()) {
      const routeTypes = this.routeTypesInputEl.value
        .split(",")
        .map((v) => v.trim())
        .filter(Boolean);
      if (routeTypes.length === 0) {
        return { error: "Transit route stops needs at least one transit type (e.g. bus, trolleybus)." };
      }
      const refRegex = this.routeRefRegexInputEl.value.trim() || null;
      if (refRegex) {
        try {
          new RegExp(refRegex);
        } catch (err) {
          return {
            error: `Invalid route filter pattern: ${err instanceof Error ? err.message : refRegex}`,
          };
        }
      }
      const network = this.routeNetworkInputEl.value.trim() || null;
      routeStops = { routeTypes, refRegex, network };
    }

    if (Object.keys(tags).length === 0 && !routeStops) {
      return { error: "Add at least one OSM tag or fill in transit route stops." };
    }

    const spec: LayerRequest = {
      tags,
      distanceMode: this.formMode,
      timeMinutes: isTime ? budgetVal : null,
      distanceM: isTime ? null : budgetVal,
      networkEdgeBufferM: isTime ? edgeBufferM : 30,
      minAreaSqM: minAreaSqM !== null && minAreaSqM > 0 ? minAreaSqM : null,
      routeStops,
    };
    const rawName = this.nameInputEl.value.trim();
    const name = rawName || deriveLayerName(tags, routeStops, this.formMode, budgetVal);
    return { name, kind: "osm", spec };
  }

  private async handleSubmit(): Promise<void> {
    if (this.isSubmitting) return;
    const built = this.buildRequestFromForm();
    if ("error" in built) {
      this.showFormError(built.error);
      return;
    }

    this.showFormError(null);
    this.isSubmitting = true;
    this.submitBtn.disabled = true;
    const prevLabel = this.submitBtn.textContent ?? "Add layer";
    const loadingText =
      built.kind === "elevation"
        ? "Computing elevation layer…"
        : built.kind === "fog"
          ? "Loading summertime fog…"
          : built.kind === "canopy"
            ? "Loading tree canopy…"
            : built.kind === "hazard"
              ? "Loading hazard zones…"
              : built.kind === "point"
                ? "Computing location distance…"
                : "Querying OSM & computing…";
    this.submitBtn.textContent = loadingText;

    let previewClientId: string | null = null;
    try {
      let res: LayerResponse;
      if (built.kind === "osm") {
        // Two-phase loading: render raw OSM features immediately while isochrone/buffer computes.
        const existingIndex = this.editingClientId
          ? this.layers.findIndex((l) => l.clientId === this.editingClientId)
          : -1;
        const previewColor =
          this.formRole === "exclude"
            ? EXCLUDE_COLOR
            : this.editingColor && this.editingColor !== EXCLUDE_COLOR
              ? this.editingColor
              : this.nextIncludeColor();
        const isNewLayer = existingIndex < 0;
        let fullDone = false;
        const srcPromise = fetchLayerSource({
          tags: built.spec.tags ?? {},
          minAreaSqM: built.spec.minAreaSqM ?? null,
          routeStops: built.spec.routeStops ?? null,
        })
          .then((srcRes) => {
            if (!fullDone && isNewLayer) {
              previewClientId = generateClientId();
              this.layers.push({
                clientId: previewClientId,
                layerId: `pending-${previewClientId}`,
                name: built.name,
                kind: "osm",
                spec: built.spec,
                role: this.formRole,
                color: previewColor,
                visible: true,
                showBuffer: true,
                opacity: this.formRole === "exclude" ? 0.34 : 0.28,
                sourceFeatureCount: srcRes.sourceFeatureCount,
                cached: false,
                computeMs: srcRes.computeMs,
                stats: { areaSqKm: 0, percentOfCity: 0, featureCount: 0 },
                geometry: { type: "FeatureCollection", features: [] },
                sourceGeometry: srcRes.sourceGeometry,
                pending: true,
              });
              this.syncMapLayers();
              this.renderLayerStack();
            }
            return srcRes;
          })
          .catch(() => null);

        const fullRes = await createLayer({
          ...built.spec,
          kind: "osm",
          includeSourceGeometry: false,
        });
        fullDone = true;
        const srcRes = await srcPromise;
        res = srcRes
          ? { ...fullRes, sourceGeometry: srcRes.sourceGeometry }
          : fullRes;
        if (previewClientId) {
          this.editingColor = previewColor;
        }
      } else {
        res =
          built.kind === "elevation"
            ? await createLayer({ ...built.elevationSpec, kind: "elevation" })
            : built.kind === "fog"
              ? await createLayer({ ...built.fogSpec, kind: "fog" })
              : built.kind === "canopy"
                ? await createLayer({ ...built.canopySpec, kind: "canopy" })
                : built.kind === "hazard"
                  ? await createLayer({ ...built.hazardSpec, kind: "hazard" })
                  : await createLayer({ ...built.pointSpec, kind: "point" });
      }

      if (previewClientId) {
        this.layers = this.layers.filter((l) => l.clientId !== previewClientId);
      }

      const existingIndex = this.editingClientId
        ? this.layers.findIndex((l) => l.clientId === this.editingClientId)
        : -1;

      const specFields =
        built.kind === "elevation"
          ? { kind: "elevation" as const, spec: undefined, elevationSpec: built.elevationSpec, fogSpec: undefined, canopySpec: undefined, hazardSpec: undefined, pointSpec: undefined }
          : built.kind === "fog"
            ? { kind: "fog" as const, spec: undefined, elevationSpec: undefined, fogSpec: built.fogSpec, canopySpec: undefined, hazardSpec: undefined, pointSpec: undefined }
            : built.kind === "canopy"
              ? { kind: "canopy" as const, spec: undefined, elevationSpec: undefined, fogSpec: undefined, canopySpec: built.canopySpec, hazardSpec: undefined, pointSpec: undefined }
              : built.kind === "hazard"
                ? { kind: "hazard" as const, spec: undefined, elevationSpec: undefined, fogSpec: undefined, canopySpec: undefined, hazardSpec: built.hazardSpec, pointSpec: undefined }
                : built.kind === "point"
                  ? { kind: "point" as const, spec: undefined, elevationSpec: undefined, fogSpec: undefined, canopySpec: undefined, hazardSpec: undefined, pointSpec: built.pointSpec }
                  : { kind: "osm" as const, spec: built.spec, elevationSpec: undefined, fogSpec: undefined, canopySpec: undefined, hazardSpec: undefined, pointSpec: undefined };

      if (existingIndex >= 0) {
        const prev = this.layers[existingIndex];
        const color =
          this.formRole === "exclude"
            ? EXCLUDE_COLOR
            : prev.role === "exclude"
              ? this.nextIncludeColor()
              : prev.color;
        this.layers[existingIndex] = {
          ...prev,
          ...specFields,
          layerId: res.layerId,
          name: built.name,
          role: this.formRole,
          color,
          sourceFeatureCount: res.sourceFeatureCount,
          cached: res.cached,
          computeMs: res.computeMs,
          stats: res.stats,
          geometry: res.geometry,
          sourceGeometry: res.sourceGeometry ?? null,
          pending: false,
        };
      } else {
        const color =
          this.formRole === "exclude"
            ? EXCLUDE_COLOR
            : this.editingColor && this.editingColor !== EXCLUDE_COLOR
              ? this.editingColor
              : this.nextIncludeColor();
        this.layers.push({
          clientId: previewClientId ?? generateClientId(),
          layerId: res.layerId,
          name: built.name,
          ...specFields,
          role: this.formRole,
          color,
          visible: true,
          showBuffer: true,
          opacity: this.formRole === "exclude" ? 0.34 : 0.28,
          sourceFeatureCount: res.sourceFeatureCount,
          cached: res.cached,
          computeMs: res.computeMs,
          stats: res.stats,
          geometry: res.geometry,
          sourceGeometry: res.sourceGeometry ?? null,
          pending: false,
        });
      }

      this.resetForm();
      this.persist();
      this.syncMapLayers();
      this.renderLayerStack();
      await this.recomputeComposite();
    } catch (err) {
      if (previewClientId) {
        this.layers = this.layers.filter((l) => l.clientId !== previewClientId);
        this.syncMapLayers();
        this.renderLayerStack();
      }
      const msg = err instanceof ApiError ? err.message : "Unexpected error creating layer.";
      this.showFormError(msg);
    } finally {
      this.isSubmitting = false;
      this.submitBtn.disabled = false;
      if (this.submitBtn.textContent === loadingText) {
        this.submitBtn.textContent = prevLabel;
      }
    }
  }

  private scheduleCompositeRecompute(): void {
    if (this.compositeDebounceTimer !== null) {
      window.clearTimeout(this.compositeDebounceTimer);
    }
    this.compositeDebounceTimer = window.setTimeout(() => {
      this.compositeDebounceTimer = null;
      void this.recomputeComposite();
    }, 120);
  }

  private async recomputeComposite(): Promise<void> {
    const readyLayers = this.layers.filter((l) => !l.pending);
    const includeIds = readyLayers.filter((l) => l.role === "include").map((l) => l.layerId);
    const excludeIds = readyLayers.filter((l) => l.role === "exclude").map((l) => l.layerId);

    if (includeIds.length === 0 || readyLayers.length < 2) {
      if (this.compositeAbort) {
        this.compositeAbort.abort();
        this.compositeAbort = null;
      }
      this.composite = null;
      this.compositeFocus = false;
      this.compositeLoading = false;
      this.compositeDirty = false;
      this.syncMapLayers();
      this.renderComposite();
      return;
    }

    if (!this.compositeVisible) {
      this.compositeDirty = true;
      this.compositeLoading = false;
      this.renderComposite();
      return;
    }

    if (this.compositeAbort) {
      this.compositeAbort.abort();
    }
    const controller = new AbortController();
    this.compositeAbort = controller;
    const seq = ++this.compositeSeq;
    this.compositeLoading = true;
    this.compositeDirty = false;
    this.renderComposite();

    try {
      const res = await createComposite(
        {
          include: includeIds,
          exclude: excludeIds,
          includeMode: this.includeMode,
        },
        controller.signal,
      );
      if (seq !== this.compositeSeq) return;
      this.composite = res;
      this.compositeLoading = false;
      this.showGlobalError(null);
      this.syncMapLayers();
      this.renderComposite();
    } catch (err) {
      if (controller.signal.aborted || seq !== this.compositeSeq) return;
      this.compositeLoading = false;
      this.renderComposite();
      this.showGlobalError(err instanceof Error ? err.message : "Failed to compute composite.");
    }
  }

  private zoomToGeoJson(fc: GeoJSONFeatureCollection): void {
    const bounds = computeGeoJsonBounds(fc);
    if (!bounds) return;
    this.map.fitBounds(bounds, {
      padding: { top: 48, right: 48, bottom: 96, left: 416 },
      maxZoom: 16,
      duration: 450,
    });
  }

  private openMapInspector(event: maplibregl.MapMouseEvent): void {
    if (!this.mapLoaded || this.layers.length === 0) return;
    const readyLayers = this.layers.filter((l) => !l.pending && l.visible);
    if (readyLayers.length === 0) return;

    const queryIds = readyLayers
      .map((l) => layerFillId(l.clientId))
      .filter((id) => Boolean(this.map.getLayer(id)));
    if (queryIds.length === 0) return;

    const hits = this.map.queryRenderedFeatures(event.point, { layers: queryIds });
    const hitLayerIds = new Set(hits.map((h) => h.layer.id));

    const container = document.createElement("div");
    container.className = "map-inspector";
    const title = document.createElement("div");
    title.className = "map-inspector-title";
    title.textContent = `${event.lngLat.lat.toFixed(4)}, ${event.lngLat.lng.toFixed(4)}`;
    const list = document.createElement("ul");
    list.className = "map-inspector-list";

    for (const layer of readyLayers) {
      const matched = hitLayerIds.has(layerFillId(layer.clientId));
      const item = document.createElement("li");
      item.className = "map-inspector-item";
      const dot = document.createElement("span");
      dot.className = "map-inspector-dot";
      dot.style.backgroundColor = layer.color;
      const label = document.createElement("span");
      label.textContent = layer.name;
      const status = document.createElement("span");
      status.className = `map-inspector-status${
        matched ? (layer.role === "exclude" ? " is-exclude" : " is-match") : ""
      }`;
      status.textContent = matched
        ? layer.role === "exclude" ? "Excluded" : "Match"
        : "—";
      item.append(dot, label, status);
      list.append(item);
    }

    container.append(title, list);
    if (this.inspectorPopup) this.inspectorPopup.remove();
    this.inspectorPopup = new maplibregl.Popup({ closeButton: true, maxWidth: "280px" })
      .setLngLat(event.lngLat)
      .setDOMContent(container)
      .addTo(this.map);
  }

  private removeMapLayer(clientId: string): void {
    const lineId = layerLineId(clientId);
    const fillId = layerFillId(clientId);
    const srcId = layerSourceId(clientId);
    const rPt = rawPointId(clientId);
    const rLine = rawLineId(clientId);
    const rPoly = rawPolyLineId(clientId);
    const rSrc = rawSourceId(clientId);
    if (this.map.getLayer(rPt)) this.map.removeLayer(rPt);
    if (this.map.getLayer(rLine)) this.map.removeLayer(rLine);
    if (this.map.getLayer(rPoly)) this.map.removeLayer(rPoly);
    if (this.map.getSource(rSrc)) this.map.removeSource(rSrc);
    if (this.map.getLayer(lineId)) this.map.removeLayer(lineId);
    if (this.map.getLayer(fillId)) this.map.removeLayer(fillId);
    if (this.map.getSource(srcId)) this.map.removeSource(srcId);
  }

  private syncMapLayers(): void {
    if (!this.mapLoaded) return;

    const currentIds = new Set(this.layers.map((l) => l.clientId));
    for (const staleId of this.renderedClientIds) {
      if (!currentIds.has(staleId)) {
        this.removeMapLayer(staleId);
        this.renderedClientIds.delete(staleId);
      }
    }

    const ordered = [
      ...this.layers.filter((l) => l.role === "include"),
      ...this.layers.filter((l) => l.role === "exclude"),
    ];
    const emptyFc: GeoJSONFeatureCollection = { type: "FeatureCollection", features: [] };

    for (const layer of ordered) {
      const srcId = layerSourceId(layer.clientId);
      const fillId = layerFillId(layer.clientId);
      const lineId = layerLineId(layer.clientId);
      const rSrc = rawSourceId(layer.clientId);
      const rPoly = rawPolyLineId(layer.clientId);
      const rLine = rawLineId(layer.clientId);
      const rPt = rawPointId(layer.clientId);
      const vis = layer.visible ? "visible" : "none";
      const hasSourceOverlay = (layer.kind ?? "osm") === "osm" || layer.kind === "point";
      const isPolygonOnly = !hasSourceOverlay;
      const bufferVis =
        !layer.pending && layer.visible && (isPolygonOnly || (layer.showBuffer ?? true))
          ? "visible"
          : "none";
      const rawData = layer.sourceGeometry ?? emptyFc;
      const rawOnly = Boolean(layer.pending) || (!isPolygonOnly && !(layer.showBuffer ?? true));
      const hoverFactor =
        this.hoveredClientId !== null
          ? this.hoveredClientId === layer.clientId
            ? 1.25
            : 0.25
          : this.compositeFocus && this.composite && this.compositeVisible
            ? 0.12
            : 1.0;
      const fillOpacity = Math.min(0.95, layer.opacity * hoverFactor);
      const rawLineOp = Math.min(
        0.95,
        (rawOnly
          ? Math.max(0.55, Math.min(0.85, layer.opacity + 0.35))
          : subtleOpacity(layer.opacity, 0.52)) * hoverFactor,
      );
      const rawPolyOp = Math.min(
        0.95,
        (rawOnly
          ? Math.max(0.55, Math.min(0.85, layer.opacity + 0.35))
          : subtleOpacity(layer.opacity, 0.55)) * hoverFactor,
      );
      const rawPtOp = Math.min(
        0.95,
        (rawOnly
          ? Math.max(0.65, Math.min(0.9, layer.opacity + 0.4))
          : subtleOpacity(layer.opacity, 0.62)) * hoverFactor,
      );

      const existing = this.map.getSource(srcId) as maplibregl.GeoJSONSource | undefined;
      if (existing) {
        existing.setData(asMapGeoJSON(layer.geometry));
      } else {
        this.map.addSource(srcId, { type: "geojson", data: asMapGeoJSON(layer.geometry) });
        const fillPaint: maplibregl.FillLayerSpecification["paint"] =
          layer.role === "exclude" && this.map.hasImage(EXCLUDE_HATCH_ID)
            ? { "fill-pattern": EXCLUDE_HATCH_ID, "fill-opacity": fillOpacity }
            : { "fill-color": layer.color, "fill-opacity": fillOpacity };
        this.map.addLayer({
          id: fillId,
          type: "fill",
          source: srcId,
          layout: { visibility: bufferVis },
          paint: fillPaint,
        });
        this.map.addLayer({
          id: lineId,
          type: "line",
          source: srcId,
          layout: { visibility: bufferVis },
          paint: {
            "line-color": outlineFor(layer.color),
            "line-width": 1.0,
            "line-opacity": Math.min(1, layer.opacity + 0.35),
          },
        });
        this.renderedClientIds.add(layer.clientId);
      }

      const existingRaw = this.map.getSource(rSrc) as maplibregl.GeoJSONSource | undefined;
      if (existingRaw) {
        existingRaw.setData(asMapGeoJSON(rawData));
      } else {
        this.map.addSource(rSrc, { type: "geojson", data: asMapGeoJSON(rawData) });
        this.map.addLayer({
          id: rPoly,
          type: "line",
          source: rSrc,
          filter: ["in", ["geometry-type"], ["literal", ["Polygon", "MultiPolygon"]]],
          layout: { visibility: vis },
          paint: {
            "line-color": layer.color,
            "line-width": 1.0,
            "line-dasharray": [2, 1.5],
            "line-opacity": rawPolyOp,
          },
        });
        this.map.addLayer({
          id: rLine,
          type: "line",
          source: rSrc,
          filter: ["in", ["geometry-type"], ["literal", ["LineString", "MultiLineString"]]],
          layout: { visibility: vis },
          paint: {
            "line-color": layer.color,
            "line-width": 1.15,
            "line-opacity": rawLineOp,
          },
        });
        this.map.addLayer({
          id: rPt,
          type: "circle",
          source: rSrc,
          filter: ["in", ["geometry-type"], ["literal", ["Point", "MultiPoint"]]],
          layout: { visibility: vis },
          paint: {
            "circle-radius": 3,
            "circle-color": layer.color,
            "circle-opacity": rawPtOp,
            "circle-stroke-width": 0.75,
            "circle-stroke-color": "#ffffff",
            "circle-stroke-opacity": Math.min(0.75, rawPtOp + 0.1),
          },
        });
      }

      if (this.map.getLayer(fillId)) {
        this.map.setLayoutProperty(fillId, "visibility", bufferVis);
        if (layer.role === "exclude" && this.map.hasImage(EXCLUDE_HATCH_ID)) {
          this.map.setPaintProperty(fillId, "fill-pattern", EXCLUDE_HATCH_ID);
          this.map.setPaintProperty(fillId, "fill-opacity", Math.min(1, fillOpacity * 1.65));
        } else {
          this.map.setPaintProperty(fillId, "fill-pattern", undefined);
          this.map.setPaintProperty(fillId, "fill-color", layer.color);
          this.map.setPaintProperty(fillId, "fill-opacity", fillOpacity);
        }
      }
      if (this.map.getLayer(lineId)) {
        this.map.setLayoutProperty(lineId, "visibility", bufferVis);
        this.map.setPaintProperty(lineId, "line-color", outlineFor(layer.color));
        this.map.setPaintProperty(
          lineId,
          "line-opacity",
          Math.min(1, (layer.opacity + 0.35) * hoverFactor),
        );
      }
      if (this.map.getLayer(rPoly)) {
        this.map.setLayoutProperty(rPoly, "visibility", vis);
        this.map.setPaintProperty(rPoly, "line-color", layer.color);
        this.map.setPaintProperty(rPoly, "line-opacity", rawPolyOp);
      }
      if (this.map.getLayer(rLine)) {
        this.map.setLayoutProperty(rLine, "visibility", vis);
        this.map.setPaintProperty(rLine, "line-color", layer.color);
        this.map.setPaintProperty(rLine, "line-opacity", rawLineOp);
      }
      if (this.map.getLayer(rPt)) {
        this.map.setLayoutProperty(rPt, "visibility", vis);
        this.map.setPaintProperty(rPt, "circle-color", layer.color);
        this.map.setPaintProperty(rPt, "circle-opacity", rawPtOp);
        this.map.setPaintProperty(rPt, "circle-stroke-opacity", Math.min(0.75, rawPtOp + 0.1));
      }
    }

    const compData = this.composite ? this.composite.geometry : emptyFc;
    const compVis = this.composite && this.compositeVisible ? "visible" : "none";
    const compHoverFactor = this.hoveredClientId === null ? 1.0 : 0.3;
    const existingComp = this.map.getSource(COMPOSITE_SRC_ID) as maplibregl.GeoJSONSource | undefined;
    if (existingComp) {
      existingComp.setData(asMapGeoJSON(compData));
    } else {
      this.map.addSource(COMPOSITE_SRC_ID, { type: "geojson", data: asMapGeoJSON(compData) });
      this.map.addLayer({
        id: COMPOSITE_FILL_ID,
        type: "fill",
        source: COMPOSITE_SRC_ID,
        layout: { visibility: compVis },
        paint: { "fill-color": COMPOSITE_COLOR, "fill-opacity": this.compositeOpacity },
      });
      this.map.addLayer({
        id: COMPOSITE_LINE_ID,
        type: "line",
        source: COMPOSITE_SRC_ID,
        layout: { visibility: compVis, "line-join": "round" },
        paint: {
          "line-color": "#4c1d95",
          "line-width": 2.0,
          "line-opacity": Math.min(1, this.compositeOpacity + 0.45),
        },
      });
    }

    if (this.map.getLayer(COMPOSITE_FILL_ID)) {
      this.map.setLayoutProperty(COMPOSITE_FILL_ID, "visibility", compVis);
      this.map.setPaintProperty(COMPOSITE_FILL_ID, "fill-opacity", this.compositeOpacity * compHoverFactor);
    }
    if (this.map.getLayer(COMPOSITE_LINE_ID)) {
      this.map.setLayoutProperty(COMPOSITE_LINE_ID, "visibility", compVis);
      this.map.setPaintProperty(
        COMPOSITE_LINE_ID,
        "line-opacity",
        Math.min(1, (this.compositeOpacity + 0.45) * compHoverFactor),
      );
    }

    for (const layer of ordered) {
      const fillId = layerFillId(layer.clientId);
      const lineId = layerLineId(layer.clientId);
      const rPoly = rawPolyLineId(layer.clientId);
      const rLine = rawLineId(layer.clientId);
      const rPt = rawPointId(layer.clientId);
      if (this.map.getLayer(fillId)) this.map.moveLayer(fillId);
      if (this.map.getLayer(lineId)) this.map.moveLayer(lineId);
      if (this.map.getLayer(rPoly)) this.map.moveLayer(rPoly);
      if (this.map.getLayer(rLine)) this.map.moveLayer(rLine);
      if (this.map.getLayer(rPt)) this.map.moveLayer(rPt);
    }
    if (this.map.getLayer(COMPOSITE_FILL_ID)) this.map.moveLayer(COMPOSITE_FILL_ID);
    if (this.map.getLayer(COMPOSITE_LINE_ID)) this.map.moveLayer(COMPOSITE_LINE_ID);
  }

  private renderComposite(): void {
    this.compositeCardEl.replaceChildren();
    const readyLayers = this.layers.filter((l) => !l.pending);
    const includeCount = readyLayers.filter((l) => l.role === "include").length;

    if (includeCount === 0 || readyLayers.length < 2) {
      const note = document.createElement("p");
      note.className = "empty-note";
      note.textContent =
        includeCount === 0
          ? "Add at least one Include layer to compute matching areas."
          : "Add a second layer (Include or Exclude) to compute combined matching areas.";
      this.compositeCardEl.append(note);
      return;
    }

    const card = document.createElement("div");
    card.className = "layer-card composite-card";

    const row = document.createElement("div");
    row.className = "layer-row";

    const toggleLabel = document.createElement("label");
    toggleLabel.className = "layer-toggle-label";

    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.className = "layer-checkbox";
    checkbox.checked = this.compositeVisible;
    checkbox.addEventListener("change", () => {
      this.compositeVisible = checkbox.checked;
      this.persist();
      this.syncMapLayers();
      if (this.compositeVisible && (this.compositeDirty || !this.composite)) {
        void this.recomputeComposite();
      } else {
        this.renderComposite();
      }
    });

    const swatch = document.createElement("span");
    swatch.className = "swatch";
    swatch.style.backgroundColor = COMPOSITE_COLOR;
    swatch.style.borderColor = "#5b21b6";

    const name = document.createElement("span");
    name.className = "layer-name";
    name.textContent = "Matching areas";

    toggleLabel.append(checkbox, swatch, name);

    if (this.compositeLoading) {
      const badge = document.createElement("span");
      badge.className = "badge badge-loading";
      badge.textContent = "Updating…";
      toggleLabel.append(badge);
    }

    const modeSwitch = document.createElement("div");
    modeSwitch.className = "segmented segmented-sm";
    modeSwitch.title = "How Include layers combine";
    for (const mode of ["and", "or"] as const) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `seg-btn${this.includeMode === mode ? " active" : ""}`;
      btn.textContent = mode.toUpperCase();
      btn.addEventListener("click", () => {
        if (this.includeMode === mode) return;
        this.includeMode = mode;
        this.persist();
        void this.recomputeComposite();
      });
      modeSwitch.append(btn);
    }

    row.append(toggleLabel, modeSwitch);

    const statsRow = document.createElement("div");
    statsRow.className = "layer-stats-row";
    if (!this.compositeVisible && this.compositeDirty) {
      statsRow.textContent = "Hidden — check to compute updated matching areas.";
    } else if (this.composite) {
      statsRow.textContent = `${formatArea(this.composite.stats.areaSqKm)} · ${this.composite.stats.percentOfCity.toFixed(1)}% of SF · ${this.composite.stats.featureCount} polygons · ${Math.round(this.composite.computeMs)}ms`;
    } else {
      statsRow.textContent = "Computing matching areas…";
    }

    const controlsRow = document.createElement("div");
    controlsRow.className = "layer-controls-row";
    const opacityLabel = document.createElement("label");
    opacityLabel.className = "opacity-control";
    const slider = document.createElement("input");
    slider.type = "range";
    slider.className = "opacity-slider";
    slider.min = "0.05";
    slider.max = "0.95";
    slider.step = "0.05";
    slider.value = String(this.compositeOpacity);
    slider.addEventListener("input", () => {
      this.compositeOpacity = Number.parseFloat(slider.value);
      this.persist();
      this.syncMapLayers();
    });
    opacityLabel.append("Opacity", slider);

    const actions = document.createElement("div");
    actions.className = "card-actions";
    if (this.composite && this.composite.stats.featureCount > 0) {
      const focusBtn = document.createElement("button");
      focusBtn.type = "button";
      focusBtn.className = `focus-pill-btn${this.compositeFocus ? " active" : ""}`;
      focusBtn.textContent = "Focus";
      focusBtn.title = "Dim individual layers so matching areas stand out";
      focusBtn.setAttribute("aria-pressed", String(this.compositeFocus));
      focusBtn.addEventListener("click", () => {
        this.compositeFocus = !this.compositeFocus;
        this.syncMapLayers();
        this.renderComposite();
      });
      actions.append(focusBtn);
    }
    controlsRow.append(opacityLabel, actions);

    card.append(row, statsRow, controlsRow);

    if (this.composite && this.composite.funnel.length > 0) {
      const funnelEl = document.createElement("ul");
      funnelEl.className = "funnel-list";
      const nameByLayerId = new Map(this.layers.map((l) => [l.layerId, l.name]));

      this.composite.funnel.forEach((step, idx) => {
        const li = document.createElement("li");
        li.className = "funnel-item";

        const op = document.createElement("span");
        op.className = "funnel-op";
        op.textContent = step.step === "exclude" ? "−" : idx === 0 ? "" : this.includeMode === "and" ? "∩" : "∪";

        const label = document.createElement("span");
        label.className = "funnel-name";
        label.textContent = nameByLayerId.get(step.layerId) ?? step.layerId;

        const delta = document.createElement("span");
        delta.className = "funnel-delta";
        delta.textContent = idx === 0 ? "" : `${formatDelta(step.deltaSqKm)} km²`;

        const area = document.createElement("span");
        area.className = "funnel-area";
        area.textContent = formatArea(step.areaSqKm);

        li.append(op, label, delta, area);
        funnelEl.append(li);
      });

      card.append(funnelEl);
    }

    this.compositeCardEl.append(card);
  }

  private renderLayerStack(): void {
    this.layersHeadingEl.textContent = `Active layers (${this.layers.length})`;
    this.toggleAllLayersBtn.hidden = this.layers.length === 0;
    this.clearLayersBtn.hidden = this.layers.length === 0;
    if (this.layers.length > 0) {
      this.toggleAllLayersBtn.textContent = this.layers.some((l) => l.visible)
        ? "Hide all"
        : "Show all";
    }
    this.layerListEl.replaceChildren();

    if (this.layers.length === 0) {
      const empty = document.createElement("p");
      empty.className = "empty-note";
      empty.textContent = "No layers yet. Pick a preset below or add a layer to get started.";
      this.layerListEl.append(empty);
      return;
    }

    const includes = this.layers.filter((l) => l.role === "include");
    const excludes = this.layers.filter((l) => l.role === "exclude");
    const showGroupLabels = includes.length > 0 && excludes.length > 0;
    const renderItems: Array<{ heading?: string; layer?: ActiveLayer }> = [];
    if (includes.length > 0) {
      if (showGroupLabels) renderItems.push({ heading: `Include (${includes.length})` });
      for (const layer of includes) renderItems.push({ layer });
    }
    if (excludes.length > 0) {
      if (showGroupLabels) renderItems.push({ heading: `Exclude (${excludes.length})` });
      for (const layer of excludes) renderItems.push({ layer });
    }

    for (const item of renderItems) {
      if (item.heading) {
        const heading = document.createElement("div");
        heading.className = "layer-group-label";
        heading.textContent = item.heading;
        this.layerListEl.append(heading);
        continue;
      }
      const layer = item.layer!;
      const card = document.createElement("div");
      card.className = `layer-card${layer.pending ? " pending" : ""}`;
      if (!layer.pending) {
        card.addEventListener("mouseenter", () => {
          this.hoveredClientId = layer.clientId;
          this.syncMapLayers();
        });
        card.addEventListener("mouseleave", () => {
          if (this.hoveredClientId === layer.clientId) {
            this.hoveredClientId = null;
            this.syncMapLayers();
          }
        });
      }

      const row = document.createElement("div");
      row.className = "layer-row";

      const toggleLabel = document.createElement("label");
      toggleLabel.className = "layer-toggle-label";

      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.className = "layer-checkbox";
      checkbox.checked = layer.visible;
      checkbox.addEventListener("change", () => {
        layer.visible = checkbox.checked;
        this.persist();
        this.syncMapLayers();
        this.toggleAllLayersBtn.textContent = this.layers.some((l) => l.visible)
          ? "Hide all"
          : "Show all";
      });

      const swatch = document.createElement("span");
      swatch.className = `swatch${layer.role === "exclude" ? " swatch-exclude" : ""}`;
      if (layer.role !== "exclude") {
        swatch.style.backgroundColor = layer.color;
      }
      swatch.style.borderColor = outlineFor(layer.color);

      const name = document.createElement("span");
      name.className = "layer-name";
      name.textContent = layer.name;

      toggleLabel.append(checkbox, swatch, name);

      const roleBtn = document.createElement("button");
      roleBtn.type = "button";
      roleBtn.className = `badge badge-btn badge-${layer.role}`;
      roleBtn.textContent = layer.role === "include" ? "Include" : "Exclude";
      roleBtn.title = "Click to flip Include / Exclude";
      roleBtn.addEventListener("click", () => {
        layer.role = layer.role === "include" ? "exclude" : "include";
        layer.color = layer.role === "exclude" ? EXCLUDE_COLOR : this.nextIncludeColor();
        this.persist();
        this.syncMapLayers();
        this.renderLayerStack();
        void this.recomputeComposite();
      });

      row.append(toggleLabel, roleBtn);

      const tagsEl = document.createElement("p");
      tagsEl.className = "layer-tags";
      if (layer.kind === "fog" && layer.fogSpec) {
        tagsEl.append(
          `${summarizeLayer(layer)} (Jun–Sep, 1999–2009). Source: `,
          createSourceLink(FOG_SOURCE_LABEL, FOG_SOURCE_URL),
        );
      } else if (layer.kind === "canopy" && layer.canopySpec) {
        tagsEl.append(
          `${summarizeLayer(layer)}. Source: `,
          createSourceLink(CANOPY_SOURCE_LABEL, CANOPY_SOURCE_URL),
        );
      } else if (layer.kind === "hazard" && layer.hazardSpec) {
        const meta = HAZARD_META[layer.hazardSpec.hazardType];
        if (meta) {
          tagsEl.append(
            `${meta.description} Source: `,
            createSourceLink(meta.sourceLabel, meta.sourceUrl),
          );
        } else {
          tagsEl.textContent = summarizeLayer(layer);
        }
      } else {
        tagsEl.textContent = summarizeLayer(layer);
      }

      const statsRow = document.createElement("div");
      statsRow.className = "layer-stats-row";

      const statsText = document.createElement("span");
      if (layer.pending) {
        statsText.textContent =
          layer.sourceFeatureCount > 0
            ? `Showing ${layerSourceLabel(layer)} · computing area…`
            : "Loading…";
      } else {
        statsText.textContent = `${formatArea(layer.stats.areaSqKm)} (${layer.stats.percentOfCity.toFixed(1)}%) · ${layerSourceLabel(layer)}`;
      }
      statsRow.append(statsText);

      if (layer.pending) {
        const badge = document.createElement("span");
        badge.className = "badge badge-loading";
        badge.textContent = "Computing…";
        statsRow.append(badge);
      } else if ((layer.kind ?? "osm") === "osm" && layer.sourceFeatureCount === 0) {
        const warn = document.createElement("span");
        warn.className = "badge badge-warn";
        warn.textContent = "0 matches";
        statsRow.append(warn);
      }

      const controlsRow = document.createElement("div");
      controlsRow.className = "layer-controls-row";

      const opacityLabel = document.createElement("label");
      opacityLabel.className = "opacity-control";
      const slider = document.createElement("input");
      slider.type = "range";
      slider.className = "opacity-slider";
      slider.min = "0.05";
      slider.max = "0.95";
      slider.step = "0.05";
      slider.value = String(layer.opacity);
      slider.addEventListener("input", () => {
        layer.opacity = Number.parseFloat(slider.value);
        this.persist();
        this.syncMapLayers();
      });
      opacityLabel.append("Opacity", slider);

      const actions = document.createElement("div");
      actions.className = "card-actions";

      if ((layer.kind ?? "osm") === "osm" || layer.kind === "point") {
        const bufferLabel = document.createElement("label");
        bufferLabel.className = "any-toggle";
        bufferLabel.title = "Toggle shaded buffer/isochrone (off shows only underlying geometry)";
        const bufferCheck = document.createElement("input");
        bufferCheck.type = "checkbox";
        bufferCheck.checked = layer.showBuffer ?? true;
        bufferCheck.addEventListener("change", () => {
          layer.showBuffer = bufferCheck.checked;
          this.persist();
          this.syncMapLayers();
        });
        const mode = layer.kind === "point" ? layer.pointSpec?.distanceMode : layer.spec?.distanceMode;
        bufferLabel.append(bufferCheck, mode === "radius" ? "Buffer" : "Isochrone");
        actions.append(bufferLabel);
      }

      if (!layer.pending && (layer.stats.featureCount > 0 || (layer.sourceGeometry?.features?.length ?? 0) > 0)) {
        const zoomBtn = document.createElement("button");
        zoomBtn.type = "button";
        zoomBtn.className = "link-btn";
        zoomBtn.textContent = "Zoom";
        zoomBtn.title = "Zoom map to this layer";
        zoomBtn.addEventListener("click", () => {
          const target =
            layer.stats.featureCount > 0 ? layer.geometry : layer.sourceGeometry;
          if (target) this.zoomToGeoJson(target);
        });
        actions.append(zoomBtn);
      }

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "link-btn";
      editBtn.textContent = "Edit";
      editBtn.addEventListener("click", () => this.loadLayerIntoForm(layer));

      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "link-btn danger-link";
      deleteBtn.textContent = "Remove";
      deleteBtn.addEventListener("click", () => {
        this.layers = this.layers.filter((l) => l.clientId !== layer.clientId);
        if (this.editingClientId === layer.clientId) {
          this.resetForm();
        }
        this.persist();
        this.syncMapLayers();
        this.renderLayerStack();
        void this.recomputeComposite();
      });

      actions.append(editBtn, deleteBtn);
      controlsRow.append(opacityLabel, actions);

      card.append(row, tagsEl, statsRow, controlsRow);
      this.layerListEl.append(card);
    }
  }
}

function initTooltips(): void {
  let popover: HTMLDivElement | null = null;

  const hide = (): void => {
    if (popover) {
      popover.remove();
      popover = null;
    }
  };

  const show = (trigger: HTMLElement): void => {
    const text = trigger.dataset.tip;
    if (!text) return;
    hide();
    popover = document.createElement("div");
    popover.className = "tip-popover";
    popover.textContent = text;
    document.body.append(popover);

    const rect = trigger.getBoundingClientRect();
    const popRect = popover.getBoundingClientRect();
    const left = Math.max(8, Math.min(rect.left, window.innerWidth - popRect.width - 8));
    const spaceBelow = window.innerHeight - rect.bottom - 10;
    const top =
      spaceBelow < popRect.height && rect.top > popRect.height + 10
        ? rect.top - popRect.height - 6
        : rect.bottom + 6;
    popover.style.left = `${left}px`;
    popover.style.top = `${Math.max(8, top)}px`;
  };

  for (const btn of document.querySelectorAll<HTMLElement>(".info-tip[data-tip]")) {
    btn.addEventListener("mouseenter", () => show(btn));
    btn.addEventListener("focus", () => show(btn));
    btn.addEventListener("mouseleave", hide);
    btn.addEventListener("blur", hide);
    btn.addEventListener("click", (event) => {
      event.preventDefault();
      if (popover) hide();
      else show(btn);
    });
  }

  window.addEventListener("scroll", hide, true);
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape") hide();
  });
}

initTooltips();
new CitySearchApp();
