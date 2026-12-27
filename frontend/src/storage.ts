import type { PersistedState } from "./types";

const STORAGE_KEY = "citysearch:sf:v1";

export function defaultPersistedState(): PersistedState {
  return {
    version: 1,
    includeMode: "and",
    compositeVisible: true,
    compositeOpacity: 0.52,
    layers: [],
  };
}

export function loadPersistedState(): PersistedState {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return defaultPersistedState();
    const parsed = JSON.parse(raw) as Partial<PersistedState>;
    if (parsed.version !== 1 || !Array.isArray(parsed.layers)) {
      return defaultPersistedState();
    }
    return {
      version: 1,
      includeMode: parsed.includeMode === "or" ? "or" : "and",
      compositeVisible: parsed.compositeVisible ?? true,
      compositeOpacity:
        typeof parsed.compositeOpacity === "number" ? parsed.compositeOpacity : 0.52,
      layers: parsed.layers.slice(0, 20),
    };
  } catch {
    return defaultPersistedState();
  }
}

export function savePersistedState(state: PersistedState): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Ignore storage quota or privacy mode failures.
  }
}
