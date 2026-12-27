from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from citysearch.canopy import CanopyFetchError
from citysearch.config import DEFAULT_CACHE_DIR, SAN_FRANCISCO, CityConfig
from citysearch.elevation import ElevationFetchError
from citysearch.fog import FogFetchError
from citysearch.geocoder import GeocodeFetchError, NominatimClient
from citysearch.hazards import HazardFetchError
from citysearch.osm import OverpassFetchError, OverpassTimeoutError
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

_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob: https://tiles.openfreemap.org; "
    "font-src 'self' data: https://tiles.openfreemap.org; "
    "connect-src 'self' https://tiles.openfreemap.org; "
    "worker-src 'self' blob:; "
    "child-src 'self' blob:; "
    "frame-ancestors 'none'; "
    "base-uri 'self';"
)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def create_app(
    city: CityConfig = SAN_FRANCISCO,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    service: CitySearchService | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.taginfo = TaginfoClient(cache_dir)
        if service is not None:
            app.state.service = service
        else:
            app.state.service = CitySearchService(city=city, cache_dir=cache_dir)
            app.state.service.warm_in_background()
        app.state.geocoder = NominatimClient(cache_dir, app.state.service.bounds_wgs84)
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

    if serving_static:
        @app.middleware("http")
        async def add_security_headers(request: Request, call_next) -> Response:
            response = await call_next(request)
            response.headers.setdefault("X-Content-Type-Options", "nosniff")
            response.headers.setdefault("X-Frame-Options", "DENY")
            response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
            response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
            response.headers.setdefault("Content-Security-Policy", _CSP)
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
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except OverpassFetchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/layers", response_model=LayerResponse)
    def create_layer(payload: LayerRequest, request: Request) -> LayerResponse:
        svc = get_service(request)
        try:
            return svc.create_layer(payload)
        except QueryTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except OverpassTimeoutError as exc:
            raise HTTPException(status_code=504, detail=str(exc)) from exc
        except (
            OverpassFetchError,
            ElevationFetchError,
            HazardFetchError,
            FogFetchError,
            CanopyFetchError,
        ) as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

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
            client = TaginfoClient(cache_dir)
            request.app.state.taginfo = client
        return client

    @app.get("/api/osm/keys", response_model=OsmSuggestionsResponse)
    def search_osm_keys(
        request: Request,
        q: str = Query(default="", max_length=100, description="Substring/prefix filter for OSM keys"),
        limit: int = Query(default=15, ge=1, le=50),
    ) -> OsmSuggestionsResponse:
        try:
            return get_taginfo(request).search_keys(query=q, limit=limit)
        except TaginfoFetchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/osm/values", response_model=OsmSuggestionsResponse)
    def search_osm_values(
        request: Request,
        key: str = Query(..., min_length=1, max_length=100, description="OSM key to look up values for"),
        q: str = Query(default="", max_length=100, description="Substring/prefix filter for OSM values"),
        limit: int = Query(default=15, ge=1, le=50),
    ) -> OsmSuggestionsResponse:
        try:
            return get_taginfo(request).search_values(osm_key=key, query=q, limit=limit)
        except TaginfoFetchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.get("/api/geocode", response_model=GeocodeResponse)
    def geocode(
        request: Request,
        q: str = Query(..., min_length=2, max_length=200, description="Street address or place name in San Francisco"),
        limit: int = Query(default=5, ge=1, le=10),
    ) -> GeocodeResponse:
        geocoder: NominatimClient | None = getattr(request.app.state, "geocoder", None)
        if geocoder is None:
            svc = get_service(request)
            geocoder = NominatimClient(cache_dir, svc.bounds_wgs84)
            request.app.state.geocoder = geocoder
        try:
            return geocoder.search(query=q, limit=limit)
        except GeocodeFetchError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    if serving_static and static_path is not None:
        app.mount("/", StaticFiles(directory=static_path, html=True), name="frontend")

    return app
