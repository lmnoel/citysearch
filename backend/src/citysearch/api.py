from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from citysearch.canopy import CanopyFetchError
from citysearch.config import DEFAULT_CACHE_DIR, SAN_FRANCISCO, CityConfig
from citysearch.elevation import ElevationFetchError
from citysearch.fog import FogFetchError
from citysearch.geocoder import GeocodeFetchError, GeocodeRateLimitError, NominatimClient
from citysearch.hazards import HazardFetchError
from citysearch.osm import OverpassFetchError, OverpassTimeoutError
from citysearch.osm_store import OsmExtractError
from citysearch.schemas import (
    CompositeRequest,
    CompositeResponse,
    GeocodeResponse,
    HealthResponse,
    LayerRequest,
    LayerResponse,
    LayerSourceRequest,
    LayerSourceResponse,
    OsmSuggestionsResponse,
)
from citysearch.service import CitySearchService, LayerNotFoundError, QueryTooLargeError
from citysearch.taginfo import TaginfoClient, TaginfoFetchError
from citysearch.transit import TransitFetchError

logger = logging.getLogger(__name__)

_MAX_BODY_BYTES = 1_048_576  # 1 MiB
_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https://tiles.openfreemap.org; "
    "font-src 'self' data: https://tiles.openfreemap.org; "
    "connect-src 'self' https://tiles.openfreemap.org; "
    "worker-src 'self' blob:; "
    "child-src 'self' blob:; "
    "object-src 'none'; "
    "form-action 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self';"
)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


class _IPRateLimiter:
    """Bounded per-IP sliding-window limiter (zero external deps)."""

    def __init__(self, max_per_minute: int, max_ips: int = 2048) -> None:
        self.max_per_minute = max_per_minute
        self.max_ips = max_ips
        self._lock = threading.Lock()
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def allow(self, ip: str) -> bool:
        if self.max_per_minute <= 0:
            return True
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            dq = self._hits.get(ip)
            if dq is None:
                dq = deque()
                self._hits[ip] = dq
                while len(self._hits) > self.max_ips:
                    self._hits.popitem(last=False)
            else:
                self._hits.move_to_end(ip)
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_per_minute:
                return False
            dq.append(now)
            return True


def _client_ip(request: Request) -> str:
    # On Cloud Run, Google's front-end appends the real client IP on the right.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        parts = [p.strip() for p in forwarded.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def create_app(
    city: CityConfig = SAN_FRANCISCO,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    service: CitySearchService | None = None,
) -> FastAPI:
    ephemeral = _env_flag("CITYSEARCH_EPHEMERAL_CACHE")
    rate_limiter = _IPRateLimiter(_env_int("CITYSEARCH_RATE_LIMIT_PER_MIN", 60))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.taginfo = TaginfoClient(cache_dir, ephemeral=ephemeral)
        if service is not None:
            app.state.service = service
        else:
            app.state.service = CitySearchService(city=city, cache_dir=cache_dir)
            app.state.service.warm_in_background()
        app.state.geocoder = NominatimClient(
            cache_dir,
            app.state.service.bounds_wgs84,
            ephemeral=ephemeral,
        )
        yield

    disable_docs = _env_flag("CITYSEARCH_DISABLE_DOCS")
    app = FastAPI(
        title="CitySearch API",
        version="0.1.0",
        description="Spatial filter layer computation and compositing API (San Francisco).",
        lifespan=lifespan,
        docs_url=None if disable_docs else "/docs",
        redoc_url=None if disable_docs else "/redoc",
        openapi_url=None if disable_docs else "/openapi.json",
    )

    static_dir_env = os.environ.get("CITYSEARCH_STATIC_DIR")
    static_path = Path(static_dir_env) if static_dir_env else None
    serving_static = bool(static_path and static_path.is_dir())

    @app.middleware("http")
    async def security_and_limits_middleware(request: Request, call_next) -> Response:
        if request.method in ("POST", "PUT", "PATCH"):
            content_length = request.headers.get("content-length")
            if content_length is not None:
                try:
                    parsed_len = int(content_length)
                except ValueError:
                    return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
                if parsed_len < 0:
                    return JSONResponse(status_code=400, content={"detail": "Invalid Content-Length header"})
                if parsed_len > _MAX_BODY_BYTES:
                    return JSONResponse(status_code=413, content={"detail": "Request body too large"})
            else:
                # Stream-count chunked requests without Content-Length so oversized bodies abort early.
                buf = bytearray()
                async for chunk in request.stream():
                    buf.extend(chunk)
                    if len(buf) > _MAX_BODY_BYTES:
                        return JSONResponse(status_code=413, content={"detail": "Request body too large"})
                request._body = bytes(buf)

        path = request.url.path
        if path.startswith("/api/") and path != "/api/health":
            if not rate_limiter.allow(_client_ip(request)):
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many requests. Please slow down and try again."},
                )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if serving_static:
            response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
            response.headers.setdefault("Content-Security-Policy", _CSP)
            if path.startswith("/assets/"):
                response.headers.setdefault("Cache-Control", "public, max-age=31536000, immutable")
            elif path in ("/", "/index.html"):
                response.headers.setdefault("Cache-Control", "no-cache")
        return response

    def get_service(request: Request) -> CitySearchService:
        svc: CitySearchService | None = getattr(request.app.state, "service", None)
        if svc is None:
            raise HTTPException(status_code=503, detail="CitySearch service is not initialized")
        return svc

    @app.get("/api/health", response_model=HealthResponse)
    def health(request: Request) -> HealthResponse:
        return get_service(request).health()

    @app.post("/api/layers/source", response_model=LayerSourceResponse)
    def load_layer_source(payload: LayerSourceRequest, request: Request) -> LayerSourceResponse:
        svc = get_service(request)
        try:
            return svc.load_layer_source(payload)
        except QueryTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except OverpassTimeoutError as exc:
            logger.warning("Overpass timeout in /api/layers/source: %s", exc)
            raise HTTPException(status_code=504, detail="Map data query timed out. Try a smaller tag set.") from exc
        except (OverpassFetchError, OsmExtractError) as exc:
            logger.warning("Map data error in /api/layers/source: %s", exc)
            raise HTTPException(status_code=502, detail="Could not load map data right now.") from exc

    @app.post("/api/layers", response_model=LayerResponse)
    def create_layer(payload: LayerRequest, request: Request) -> LayerResponse:
        svc = get_service(request)
        try:
            return svc.create_layer(payload)
        except QueryTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except OverpassTimeoutError as exc:
            logger.warning("Overpass timeout in /api/layers: %s", exc)
            raise HTTPException(status_code=504, detail="Map data query timed out. Try a smaller tag set.") from exc
        except (
            OverpassFetchError,
            OsmExtractError,
            ElevationFetchError,
            HazardFetchError,
            FogFetchError,
            CanopyFetchError,
            TransitFetchError,
        ) as exc:
            logger.warning("Upstream fetch error in /api/layers: %s", exc)
            raise HTTPException(status_code=502, detail="Upstream data source failed. Please try again.") from exc

    @app.post("/api/composites", response_model=CompositeResponse)
    def create_composite(payload: CompositeRequest, request: Request) -> CompositeResponse:
        svc = get_service(request)
        try:
            return svc.compute_composite(payload)
        except LayerNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    def get_taginfo(request: Request) -> TaginfoClient:
        client: TaginfoClient | None = getattr(request.app.state, "taginfo", None)
        if client is None:
            client = TaginfoClient(cache_dir, ephemeral=ephemeral)
            request.app.state.taginfo = client
        return client

    @app.get("/api/osm/keys", response_model=OsmSuggestionsResponse)
    def search_osm_keys(
        request: Request,
        q: str = Query(default="", max_length=64, description="Substring/prefix filter for OSM keys"),
        limit: int = Query(default=15, ge=1, le=50),
    ) -> OsmSuggestionsResponse:
        try:
            return get_taginfo(request).search_keys(query=q, limit=limit)
        except TaginfoFetchError as exc:
            logger.warning("Taginfo error in /api/osm/keys: %s", exc)
            raise HTTPException(status_code=502, detail="Autocomplete is temporarily unavailable.") from exc

    @app.get("/api/osm/values", response_model=OsmSuggestionsResponse)
    def search_osm_values(
        request: Request,
        key: str = Query(..., min_length=1, max_length=64, description="OSM key to look up values for"),
        q: str = Query(default="", max_length=64, description="Substring/prefix filter for OSM values"),
        limit: int = Query(default=15, ge=1, le=50),
    ) -> OsmSuggestionsResponse:
        try:
            return get_taginfo(request).search_values(osm_key=key, query=q, limit=limit)
        except TaginfoFetchError as exc:
            logger.warning("Taginfo error in /api/osm/values: %s", exc)
            raise HTTPException(status_code=502, detail="Autocomplete is temporarily unavailable.") from exc

    @app.get("/api/geocode", response_model=GeocodeResponse)
    def geocode(
        request: Request,
        q: str = Query(..., min_length=2, max_length=160, description="Street address or place name in San Francisco"),
        limit: int = Query(default=5, ge=1, le=10),
    ) -> GeocodeResponse:
        geocoder: NominatimClient | None = getattr(request.app.state, "geocoder", None)
        if geocoder is None:
            svc = get_service(request)
            geocoder = NominatimClient(cache_dir, svc.bounds_wgs84, ephemeral=ephemeral)
            request.app.state.geocoder = geocoder
        try:
            return geocoder.search(query=q, limit=limit)
        except GeocodeRateLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except GeocodeFetchError as exc:
            logger.warning("Geocoder error in /api/geocode: %s", exc)
            raise HTTPException(status_code=502, detail="Address lookup is temporarily unavailable.") from exc

    if serving_static and static_path is not None:
        app.mount("/", StaticFiles(directory=static_path, html=True), name="frontend")

    return app
