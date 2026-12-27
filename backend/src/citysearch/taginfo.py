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
from citysearch.schemas import OsmKeySuggestion, OsmSuggestionsResponse, OsmValueSuggestion

logger = logging.getLogger(__name__)

TAGINFO_BASE_URL = "https://taginfo.openstreetmap.org/api/4"
TAGINFO_CACHE_TTL_S = 7 * 24 * 60 * 60
MAX_MEM_ENTRIES = 256


class TaginfoFetchError(RuntimeError):
    """Raised when querying the Taginfo API fails."""


class TaginfoClient:
    """TTL-cached proxy for OpenStreetMap Taginfo API v4 (bounded in-memory LRU when ephemeral)."""

    def __init__(
        self,
        cache_root: Path,
        ttl_seconds: int = TAGINFO_CACHE_TTL_S,
        ephemeral: bool = False,
    ) -> None:
        self.ephemeral = ephemeral
        self.cache_dir = cache_root / "taginfo"
        if not self.ephemeral:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_seconds
        self.user_agent = os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")
        self._lock = threading.Lock()
        self._mem_cache: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def _read_cache(self, name: str, key: str) -> tuple[dict, bool]:
        mem_key = f"{name}:{key}"
        with self._lock:
            entry = self._mem_cache.get(mem_key)
            if entry is not None:
                ts, payload = entry
                if (time.time() - ts) <= self.ttl_seconds:
                    self._mem_cache.move_to_end(mem_key)
                    return payload, True
                del self._mem_cache[mem_key]
        if self.ephemeral:
            return {}, False
        path = self.cache_dir / f"{name}_{key}.json"
        if not path.exists():
            return {}, False
        age = time.time() - path.stat().st_mtime
        if age > self.ttl_seconds:
            return {}, False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            self._set_mem(mem_key, payload)
            return payload, True
        except (OSError, json.JSONDecodeError):
            return {}, False

    def _set_mem(self, mem_key: str, payload: dict) -> None:
        with self._lock:
            if mem_key in self._mem_cache:
                self._mem_cache.move_to_end(mem_key)
            self._mem_cache[mem_key] = (time.time(), payload)
            while len(self._mem_cache) > MAX_MEM_ENTRIES:
                self._mem_cache.popitem(last=False)

    def _write_cache(self, name: str, key: str, payload: dict) -> None:
        self._set_mem(f"{name}:{key}", payload)
        if self.ephemeral:
            return
        path = self.cache_dir / f"{name}_{key}.json"
        path.write_text(json.dumps(payload), encoding="utf-8")

    def _fetch(self, cache_name: str, endpoint: str, params: dict[str, str | int]) -> tuple[dict, bool]:
        key_params = {k: v.lower() if isinstance(v, str) else v for k, v in params.items()}
        key = stable_key(endpoint, key_params)
        cached_payload, hit = self._read_cache(cache_name, key)
        if hit:
            return cached_payload, True

        url = f"{TAGINFO_BASE_URL}/{endpoint}"
        try:
            response = requests.get(
                url,
                params=params,
                headers={"User-Agent": self.user_agent},
                timeout=10,
            )
            response.raise_for_status()
            payload = response.json()
        except (requests.exceptions.RequestException, ValueError) as exc:
            if not self.ephemeral:
                stale_path = self.cache_dir / f"{cache_name}_{key}.json"
                if stale_path.exists():
                    logger.warning("Taginfo request failed; serving stale cache (%s): %s", stale_path.name, exc)
                    return json.loads(stale_path.read_text(encoding="utf-8")), True
            raise TaginfoFetchError(f"Taginfo request failed: {exc}") from exc

        self._write_cache(cache_name, key, payload)
        return payload, False

    def search_keys(self, query: str, limit: int = 15) -> OsmSuggestionsResponse:
        q = query.strip()
        params: dict[str, str | int] = {
            "sortname": "count_all",
            "sortorder": "desc",
            "page": 1,
            "rp": limit,
        }
        if q:
            params["query"] = q
        payload, cached = self._fetch("keys", "keys/all", params)
        items = [
            OsmKeySuggestion(
                key=str(item.get("key", "")),
                count=int(item.get("count_all", 0)),
                inWiki=bool(item.get("in_wiki", False)),
            )
            for item in payload.get("data", [])
            if item.get("key")
        ]
        return OsmSuggestionsResponse(
            dataUntil=payload.get("data_until"),
            cached=cached,
            keys=items,
        )

    def search_values(self, osm_key: str, query: str, limit: int = 15) -> OsmSuggestionsResponse:
        key_clean = osm_key.strip()
        q = query.strip()
        params: dict[str, str | int] = {
            "key": key_clean,
            "sortname": "count",
            "sortorder": "desc",
            "page": 1,
            "rp": limit,
        }
        if q:
            params["query"] = q
        payload, cached = self._fetch("values", "key/values", params)
        items = [
            OsmValueSuggestion(
                value=str(item.get("value", "")),
                count=int(item.get("count", 0)),
                inWiki=bool(item.get("in_wiki", False)),
                description=str(item.get("description", "") or ""),
            )
            for item in payload.get("data", [])
            if item.get("value")
        ]
        return OsmSuggestionsResponse(
            dataUntil=payload.get("data_until"),
            cached=cached,
            values=items,
        )
