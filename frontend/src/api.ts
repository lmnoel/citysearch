import type {
  AnyLayerRequest,
  CompositeRequest,
  CompositeResponse,
  GeocodeResponse,
  HealthResponse,
  LayerResponse,
  LayerSourceRequest,
  LayerSourceResponse,
  OsmSuggestionsResponse,
} from "./types";

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function parseErrorDetail(response: Response): Promise<string> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (typeof body.detail === "string") {
      return body.detail;
    }
    if (Array.isArray(body.detail)) {
      const messages = body.detail
        .map((item) => {
          if (item && typeof item === "object" && "msg" in item) {
            return String((item as { msg: unknown }).msg);
          }
          return null;
        })
        .filter((msg): msg is string => Boolean(msg));
      if (messages.length > 0) {
        return messages.join("; ");
      }
    }
  } catch {
    // Fall back to HTTP status text.
  }
  return `Request failed (${response.status}${response.statusText ? ` ${response.statusText}` : ""})`;
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url, init);
  } catch {
    throw new ApiError(
      "Could not reach the backend API. Start it with: cd backend && uv run citysearch serve",
      0,
    );
  }
  if (!response.ok) {
    throw new ApiError(await parseErrorDetail(response), response.status);
  }
  return (await response.json()) as T;
}

export function fetchHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/api/health", { cache: "no-store" });
}

export function fetchLayerSource(
  payload: LayerSourceRequest,
  signal?: AbortSignal,
): Promise<LayerSourceResponse> {
  return requestJson<LayerSourceResponse>("/api/layers/source", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
}

export function createLayer(payload: AnyLayerRequest, signal?: AbortSignal): Promise<LayerResponse> {
  return requestJson<LayerResponse>("/api/layers", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
}

export function fetchOsmKeys(
  query: string,
  signal?: AbortSignal,
  limit = 12,
): Promise<OsmSuggestionsResponse> {
  const params = new URLSearchParams({ q: query, limit: String(limit) });
  return requestJson<OsmSuggestionsResponse>(`/api/osm/keys?${params.toString()}`, { signal });
}

export function fetchOsmValues(
  key: string,
  query: string,
  signal?: AbortSignal,
  limit = 12,
): Promise<OsmSuggestionsResponse> {
  const params = new URLSearchParams({ key, q: query, limit: String(limit) });
  return requestJson<OsmSuggestionsResponse>(`/api/osm/values?${params.toString()}`, { signal });
}

export function fetchGeocode(
  query: string,
  signal?: AbortSignal,
  limit = 5,
): Promise<GeocodeResponse> {
  const params = new URLSearchParams({ q: query, limit: String(limit) });
  return requestJson<GeocodeResponse>(`/api/geocode?${params.toString()}`, { signal });
}

export function createComposite(
  payload: CompositeRequest,
  signal?: AbortSignal,
): Promise<CompositeResponse> {
  return requestJson<CompositeResponse>("/api/composites", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
    signal,
  });
}
