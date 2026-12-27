import type { Preset, PresetCategory } from "./types";

export const PRESET_CATEGORIES: Array<{ id: PresetCategory; label: string }> = [
  { id: "amenities", label: "Amenities" },
  { id: "transportation", label: "Transportation" },
  { id: "elevation", label: "Elevation" },
  { id: "environmental", label: "Environmental" },
  { id: "negatives", label: "Negatives" },
];

const BUSY_ROADS = [
  "motorway",
  "motorway_link",
  "trunk",
  "trunk_link",
  "primary",
  "primary_link",
  "secondary",
  "secondary_link",
];

export const INCLUDE_PALETTE = [
  "#2563eb",
  "#16a34a",
  "#d97706",
  "#db2777",
  "#0284c7",
  "#4f46e5",
  "#0d9488",
];

export const EXCLUDE_COLOR = "#dc2626";
export const COMPOSITE_COLOR = "#7c3aed";

export const SF_PRESETS: Preset[] = [
  // Amenities
  {
    id: "parks",
    label: "Parks",
    name: "Parks",
    category: "amenities",
    kind: "osm",
    role: "include",
    color: "#16a34a",
    spec: {
      tags: { leisure: ["park", "nature_reserve"] },
      distanceMode: "network",
      timeMinutes: 5,
      networkEdgeBufferM: 30,
      minAreaSqM: 10000,
    },
  },
  {
    id: "cafes",
    label: "Cafes",
    name: "Cafes",
    category: "amenities",
    kind: "osm",
    role: "include",
    color: "#d97706",
    spec: {
      tags: { amenity: ["cafe"] },
      distanceMode: "network",
      timeMinutes: 6,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
    },
  },
  {
    id: "groceries",
    label: "Groceries",
    name: "Groceries",
    category: "amenities",
    kind: "osm",
    role: "include",
    color: "#db2777",
    spec: {
      tags: { shop: ["supermarket", "grocery"] },
      distanceMode: "network",
      timeMinutes: 6,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
    },
  },
  {
    id: "beach_access",
    label: "Beach access",
    name: "Beach access",
    category: "amenities",
    kind: "osm",
    role: "include",
    color: "#0284c7",
    spec: {
      tags: { natural: ["beach"] },
      distanceMode: "network",
      timeMinutes: 10,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
    },
  },

  // Transportation
  {
    id: "high_quality_transit",
    label: "High quality transit",
    name: "High quality transit",
    category: "transportation",
    kind: "osm",
    role: "include",
    color: "#2563eb",
    spec: {
      tags: { railway: ["station"] },
      distanceMode: "network",
      timeMinutes: 10,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
      routeStops: {
        routeTypes: ["bus", "trolleybus"],
        refRegex: "(R|X)$",
        network: "Muni",
      },
    },
  },
  {
    id: "muni_metro",
    label: "Muni Metro",
    name: "Muni Metro",
    category: "transportation",
    kind: "osm",
    role: "include",
    color: "#4f46e5",
    spec: {
      tags: {},
      distanceMode: "network",
      timeMinutes: 10,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
      routeStops: {
        routeTypes: ["light_rail"],
        refRegex: null,
        network: "Muni",
      },
    },
  },
  {
    id: "bike_lanes",
    label: "Bike lanes",
    name: "Bike lanes",
    category: "transportation",
    kind: "osm",
    role: "include",
    color: "#0d9488",
    spec: {
      tags: {
        highway: ["cycleway"],
        cycleway: ["track", "lane"],
        "cycleway:left": ["track", "lane"],
        "cycleway:right": ["track", "lane"],
        "cycleway:both": ["track", "lane"],
      },
      distanceMode: "radius",
      distanceM: 100,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
    },
  },

  // Elevation
  {
    id: "avoid_hills",
    label: "Avoid hills",
    name: "Avoid hills",
    category: "elevation",
    kind: "elevation",
    role: "include",
    color: "#65a30d",
    elevationSpec: {
      minElevationM: null,
      maxElevationM: 30,
    },
  },
  {
    id: "prefer_hills",
    label: "Prefer hills",
    name: "Prefer hills",
    category: "elevation",
    kind: "elevation",
    role: "include",
    color: "#ea580c",
    elevationSpec: {
      minElevationM: 100,
      maxElevationM: null,
    },
  },

  // Environmental
  {
    id: "avoid_fog",
    label: "Avoid fog",
    name: "Avoid fog",
    category: "environmental",
    kind: "fog",
    role: "include",
    color: "#f59e0b",
    fogSpec: {
      bands: ["low"],
    },
  },
  {
    id: "prefer_fog",
    label: "Prefer fog",
    name: "Prefer fog",
    category: "environmental",
    kind: "fog",
    role: "include",
    color: "#64748b",
    fogSpec: {
      bands: ["high"],
    },
  },
  {
    id: "high_tree_canopy",
    label: "High tree canopy",
    name: "High tree canopy",
    category: "environmental",
    kind: "canopy",
    role: "include",
    color: "#15803d",
    canopySpec: {
      minCanopyPct: 15,
      maxCanopyPct: null,
    },
  },

  // Negatives
  {
    id: "avoid_highways",
    label: "Avoid highways",
    name: "Avoid highways",
    category: "negatives",
    kind: "osm",
    role: "exclude",
    color: EXCLUDE_COLOR,
    spec: {
      tags: { highway: ["motorway", "motorway_link"] },
      distanceMode: "radius",
      distanceM: 500,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
    },
  },
  {
    id: "busy_roads",
    label: "Avoid busy roads",
    name: "Avoid busy roads",
    category: "negatives",
    kind: "osm",
    role: "exclude",
    color: EXCLUDE_COLOR,
    spec: {
      tags: { highway: BUSY_ROADS },
      distanceMode: "radius",
      distanceM: 30,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
    },
  },
  {
    id: "emergency_vehicles",
    label: "Avoid emergency vehicles",
    name: "Avoid emergency vehicles",
    category: "negatives",
    kind: "osm",
    role: "exclude",
    color: EXCLUDE_COLOR,
    spec: {
      tags: { amenity: ["hospital", "fire_station", "police"] },
      distanceMode: "radius",
      distanceM: 30,
      networkEdgeBufferM: 30,
      minAreaSqM: null,
    },
  },
  {
    id: "hazard_liquefaction",
    label: "Hazard: Liquefaction",
    name: "Hazard: Liquefaction",
    category: "negatives",
    kind: "hazard",
    role: "exclude",
    color: EXCLUDE_COLOR,
    hazardSpec: {
      hazardType: "liquefaction",
    },
  },
  {
    id: "hazard_flood",
    label: "Hazard: Flood zones",
    name: "Hazard: Flood zones",
    category: "negatives",
    kind: "hazard",
    role: "exclude",
    color: EXCLUDE_COLOR,
    hazardSpec: {
      hazardType: "flood",
    },
  },
];
