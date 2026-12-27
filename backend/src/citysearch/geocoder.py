from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path

import requests

from citysearch.cache import stable_key
from citysearch.schemas import GeocodeResponse, GeocodeResult

logger = logging.getLogger(__name__)

NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
GEOCODE_CACHE_TTL_S = 30 * 24 * 60 * 60
MAX_MEM_ENTRIES = 256


class GeocodeFetchError(RuntimeError):
    """Raised when querying Nominatim fails."""


class GeocodeRateLimitError(RuntimeError):
    """Raised when upstream Nominatim spacing window has not elapsed yet."""


class NominatimClient:
    """Cached, non-blocking rate-limited proxy for OpenStreetMap Nominatim geocoding."""

    def __init__(
        self,
        cache_root: Path,
        bounds_wgs84: list[float],
        ttl_seconds: int = GEOCODE_CACHE_TTL_S,
        ephemeral: bool = False,
    ) -> None:
        self.ephemeral = ephemeral
        self.cache_dir = cache_root / "geocode"
        if not self.ephemeral:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        # bounds_wgs84 = [min_lon, min_lat, max_lon, max_lat]; Nominatim viewbox = left,top,right,bottom
        min_lon, min_lat, max_lon, max_lat = bounds_wgs84
        self.viewbox = f"{min_lon},{max_lat},{max_lon},{min_lat}"
        self.ttl_seconds = ttl_seconds
        self.user_agent = os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")
        self._lock = threading.Lock()
        self._last_request_ts = 0.0
        self._mem_cache: OrderedDict[str, tuple[float, list[dict]]] = OrderedDict()

    def _read_cache(self, key: str) -> list[dict] | None:
        with self._lock:
            entry = self._mem_cache.get(key)
            if entry is not None:
                ts, raw = entry
                if (time.time() - ts) <= self.ttl_seconds:
                    self._mem_cache.move_to_end(key)
                    return raw
                del self._mem_cache[key]
        if self.ephemeral:
            return None
        cache_path = self.cache_dir / f"geo_{key}.json"
        if cache_path.exists() and (time.time() - cache_path.stat().st_mtime) <= self.ttl_seconds:
            try:
                raw = json.loads(cache_path.read_text(encoding="utf-8"))
                self._write_mem(key, raw)
                return raw
            except (OSError, ValueError):
                return None
        return None

    def _write_mem(self, key: str, results: list[dict]) -> None:
        with self._lock:
            if key in self._mem_cache:
                self._mem_cache.move_to_end(key)
            self._mem_cache[key] = (time.time(), results)
            while len(self._mem_cache) > MAX_MEM_ENTRIES:
                self._mem_cache.popitem(last=False)

    def search(self, query: str, limit: int = 5) -> GeocodeResponse:
        q = query.strip()
        if len(q) < 2:
            return GeocodeResponse(cached=True, results=[])

        key = stable_key("nominatim_v1", self.viewbox, q.lower(), limit)
        cached = self._read_cache(key)
        if cached is not None:
            return GeocodeResponse(
                cached=True,
                results=[GeocodeResult.model_validate(item) for item in cached],
            )

        with self._lock:
            elapsed = time.monotonic() - self._last_request_ts
            if elapsed < 1.05:
                raise GeocodeRateLimitError("Geocoding is temporarily rate-limited. Try again in a moment.")
            self._last_request_ts = time.monotonic()

        params: dict[str, str | int] = {
            "q": q,
            "format": "jsonv2",
            "limit": limit,
            "viewbox": self.viewbox,
            "bounded": 1,
            "countrycodes": "us",
        }
        try:
            response = requests.get(
                NOMINATIM_SEARCH_URL,
                params=params,
                headers={"User-Agent": self.user_agent},
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.exceptions.RequestException, ValueError) as exc:
            raise GeocodeFetchError(f"Geocoding request failed: {exc}") from exc

        results: list[dict] = []
        for item in payload:
            try:
                lat = float(item["lat"])
                lon = float(item["lon"])
            except (KeyError, TypeError, ValueError):
                continue
            display_name = str(item.get("display_name", "")).strip()
            if not display_name:
                continue
            results.append({
                "displayName": display_name,
                "lat": lat,
                "lon": lon,
                "type": str(item.get("type", "") or ""),
            })

        self._write_mem(key, results)
        if not self.ephemeral:
            cache_path = self.cache_dir / f"geo_{key}.json"
            cache_path.write_text(json.dumps(results), encoding="utf-8")
        return GeocodeResponse(
            cached=False,
            results=[GeocodeResult.model_validate(item) for item in results],
        )
