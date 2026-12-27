from __future__ import annotations

import hashlib
import json
import pickle
import shutil
from pathlib import Path
from typing import Any

import geopandas as gpd
import networkx as nx
import osmnx as ox


def stable_key(*parts: Any) -> str:
    payload = json.dumps(parts, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


class DiskCache:
    """Local disk cache for OSM/Overpass responses and projected intermediates."""

    def __init__(self, root: Path, refresh: bool = False) -> None:
        self.root = root
        self.refresh = refresh
        self.overpass_dir = root / "overpass"
        self.processed_dir = root / "processed"
        self.root.mkdir(parents=True, exist_ok=True)
        self.overpass_dir.mkdir(parents=True, exist_ok=True)
        self.processed_dir.mkdir(parents=True, exist_ok=True)

        if self.refresh:
            shutil.rmtree(self.overpass_dir)
            self.overpass_dir.mkdir(parents=True, exist_ok=True)

        ox.settings.use_cache = True
        ox.settings.cache_folder = str(self.overpass_dir)
        ox.settings.log_console = False

    def gdf_path(self, name: str, key: str) -> Path:
        return self.processed_dir / f"{name}_{key}.gpkg"

    def graph_path(self, name: str, key: str) -> Path:
        return self.processed_dir / f"{name}_{key}.graphml"

    def graph_pickle_path(self, name: str, key: str) -> Path:
        return self.processed_dir / f"{name}_{key}.gpickle"

    def load_gdf(self, name: str, key: str) -> gpd.GeoDataFrame | None:
        path = self.gdf_path(name, key)
        if self.refresh or not path.exists():
            return None
        return gpd.read_file(path)

    def save_gdf(self, name: str, key: str, gdf: gpd.GeoDataFrame) -> Path:
        path = self.gdf_path(name, key)
        if path.exists():
            path.unlink()
        if gdf.empty:
            empty = gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=gdf.crs)
            empty.to_file(path, driver="GPKG")
            return path
        clean = gdf[["geometry"]].copy()
        clean.to_file(path, driver="GPKG")
        return path

    def load_graph(self, name: str, key: str) -> nx.MultiDiGraph | None:
        if self.refresh:
            return None
        pickle_path = self.graph_pickle_path(name, key)
        if pickle_path.exists():
            with pickle_path.open("rb") as fh:
                return pickle.load(fh)
        path = self.graph_path(name, key)
        if not path.exists():
            return None
        graph = ox.load_graphml(path)
        with pickle_path.open("wb") as fh:
            pickle.dump(graph, fh, protocol=pickle.HIGHEST_PROTOCOL)
        return graph

    def save_graph(self, name: str, key: str, graph: nx.MultiDiGraph) -> Path:
        path = self.graph_path(name, key)
        ox.save_graphml(graph, filepath=path)
        pickle_path = self.graph_pickle_path(name, key)
        with pickle_path.open("wb") as fh:
            pickle.dump(graph, fh, protocol=pickle.HIGHEST_PROTOCOL)
        return path
