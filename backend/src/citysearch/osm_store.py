from __future__ import annotations

import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

import geopandas as gpd
import requests
from pyproj import Transformer
from shapely import from_wkb, prepare, to_wkb
from shapely.geometry import Point
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform as shapely_transform

from citysearch.config import CityConfig

logger = logging.getLogger(__name__)

DEFAULT_SF_PBF_URL = "https://download.bbbike.org/osm/bbbike/SanFrancisco/SanFrancisco.osm.pbf"
OSM_STORE_VERSION = "v1"
STOP_ROLES = frozenset({
    "stop",
    "stop_entry_only",
    "stop_exit_only",
    "platform",
    "platform_entry_only",
    "platform_exit_only",
})
MAX_PBF_BYTES = 150 * 1024 * 1024  # 150 MB safety cap


class OsmExtractError(RuntimeError):
    """Raised when downloading or building the local OSM extract fails."""


def osm_pbf_path(cache_root: Path, city: CityConfig) -> Path:
    return cache_root / "osm" / f"{city.id}.osm.pbf"


def osm_store_path(cache_root: Path, city: CityConfig) -> Path:
    return cache_root / "osm" / f"{city.id}_osm_{OSM_STORE_VERSION}.sqlite"


def download_osm_pbf(url: str, dest: Path) -> Path:
    """Download an OSM PBF extract atomically with a byte cap."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    user_agent = os.environ.get("CITYSEARCH_USER_AGENT", "citysearch-local-dev")
    tmp_path: Path | None = None
    logger.info("Downloading OSM extract from %s", url)
    try:
        with requests.get(url, headers={"User-Agent": user_agent}, stream=True, timeout=(10, 120)) as resp:
            resp.raise_for_status()
            with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=".pbf.tmp", delete=False) as tmp:
                tmp_path = Path(tmp.name)
                total = 0
                for chunk in resp.iter_content(chunk_size=262_144):
                    total += len(chunk)
                    if total > MAX_PBF_BYTES:
                        raise OsmExtractError(f"OSM PBF exceeded {MAX_PBF_BYTES} bytes cap")
                    tmp.write(chunk)
        os.replace(tmp_path, dest)
        logger.info("Downloaded OSM extract to %s (%.1f MB)", dest, dest.stat().st_size / 1024 / 1024)
        return dest
    except requests.exceptions.RequestException as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise OsmExtractError(f"Failed to download OSM extract: {exc}") from exc
    except Exception:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        PRAGMA journal_mode = OFF;
        PRAGMA synchronous = OFF;
        PRAGMA temp_store = MEMORY;
        CREATE TABLE meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE features (
            id INTEGER PRIMARY KEY,
            geom BLOB NOT NULL
        );
        CREATE TABLE feature_tags (
            feature_id INTEGER NOT NULL,
            k TEXT NOT NULL,
            v TEXT NOT NULL
        );
        CREATE TABLE route_relations (
            rel_id INTEGER PRIMARY KEY,
            route TEXT NOT NULL,
            ref TEXT,
            network TEXT
        );
        CREATE TABLE route_stops (
            rel_id INTEGER NOT NULL,
            node_id INTEGER NOT NULL
        );
        CREATE TABLE route_stop_nodes (
            node_id INTEGER PRIMARY KEY,
            geom BLOB NOT NULL
        );
        """
    )


def _create_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX idx_feature_tags_kv ON feature_tags(k, v, feature_id);
        CREATE INDEX idx_feature_tags_k ON feature_tags(k, feature_id);
        CREATE INDEX idx_route_relations_route ON route_relations(route);
        CREATE INDEX idx_route_stops_rel ON route_stops(rel_id);
        ANALYZE;
        """
    )


def _make_osmium_handlers():
    import osmium
    import osmium.geom

    class _Pass1RelationsAndAreas(osmium.SimpleHandler):
        """Collect polygons (closed ways & multipolygons) and transit route relation metadata."""

        def __init__(
            self,
            conn: sqlite3.Connection,
            boundary_wgs84: BaseGeometry,
            to_proj,
        ) -> None:
            super().__init__()
            self.conn = conn
            self.boundary = boundary_wgs84
            self.to_proj = to_proj
            self.wkbfab = osmium.geom.WKBFactory()
            self.area_way_ids: set[int] = set()
            self.stop_node_ids: set[int] = set()
            self.feature_id = 0
            self.feature_batch: list[tuple[int, bytes]] = []
            self.tag_batch: list[tuple[int, str, str]] = []
            self.rel_batch: list[tuple[int, str, str | None, str | None]] = []
            self.stop_batch: list[tuple[int, int]] = []
            self.area_count = 0

        def _flush(self) -> None:
            if self.feature_batch:
                self.conn.executemany("INSERT INTO features(id, geom) VALUES (?, ?)", self.feature_batch)
                self.feature_batch.clear()
            if self.tag_batch:
                self.conn.executemany("INSERT INTO feature_tags(feature_id, k, v) VALUES (?, ?, ?)", self.tag_batch)
                self.tag_batch.clear()
            if self.rel_batch:
                self.conn.executemany(
                    "INSERT OR REPLACE INTO route_relations(rel_id, route, ref, network) VALUES (?, ?, ?, ?)",
                    self.rel_batch,
                )
                self.rel_batch.clear()
            if self.stop_batch:
                self.conn.executemany("INSERT INTO route_stops(rel_id, node_id) VALUES (?, ?)", self.stop_batch)
                self.stop_batch.clear()

        def area(self, a: osmium.osm.Area) -> None:
            tags = list(a.tags)
            if not tags:
                return
            try:
                wkb_4326 = self.wkbfab.create_multipolygon(a)
            except RuntimeError:
                return
            geom_4326 = from_wkb(wkb_4326)
            if geom_4326.is_empty or not self.boundary.intersects(geom_4326):
                return
            if a.from_way():
                self.area_way_ids.add(a.orig_id())
            geom_proj = shapely_transform(self.to_proj, geom_4326)
            self.feature_id += 1
            self.feature_batch.append((self.feature_id, to_wkb(geom_proj)))
            for tag in tags:
                if tag.k == "type":
                    continue
                self.tag_batch.append((self.feature_id, tag.k, tag.v))
            self.area_count += 1
            if len(self.feature_batch) >= 5000:
                self._flush()

        def relation(self, r: osmium.osm.Relation) -> None:
            route = r.tags.get("route")
            if not route:
                return
            members = [m.ref for m in r.members if m.type == "n" and m.role in STOP_ROLES]
            if not members:
                return
            self.rel_batch.append((r.id, route, r.tags.get("ref"), r.tags.get("network")))
            for node_id in members:
                self.stop_node_ids.add(node_id)
                self.stop_batch.append((r.id, node_id))
            if len(self.stop_batch) >= 10000:
                self._flush()

    class _Pass2NodesAndWays(osmium.SimpleHandler):
        """Collect tagged points, non-area ways, and transit route stop nodes inside the city boundary."""

        def __init__(
            self,
            conn: sqlite3.Connection,
            boundary_wgs84: BaseGeometry,
            to_proj,
            area_way_ids: set[int],
            stop_node_ids: set[int],
            next_feature_id: int,
        ) -> None:
            super().__init__()
            self.conn = conn
            self.boundary = boundary_wgs84
            self.to_proj = to_proj
            self.wkbfab = osmium.geom.WKBFactory()
            self.area_way_ids = area_way_ids
            self.stop_node_ids = stop_node_ids
            self.feature_id = next_feature_id
            self.feature_batch: list[tuple[int, bytes]] = []
            self.tag_batch: list[tuple[int, str, str]] = []
            self.stop_node_batch: list[tuple[int, bytes]] = []
            self.node_count = 0
            self.way_count = 0

        def _flush(self) -> None:
            if self.feature_batch:
                self.conn.executemany("INSERT INTO features(id, geom) VALUES (?, ?)", self.feature_batch)
                self.feature_batch.clear()
            if self.tag_batch:
                self.conn.executemany("INSERT INTO feature_tags(feature_id, k, v) VALUES (?, ?, ?)", self.tag_batch)
                self.tag_batch.clear()
            if self.stop_node_batch:
                self.conn.executemany(
                    "INSERT OR IGNORE INTO route_stop_nodes(node_id, geom) VALUES (?, ?)",
                    self.stop_node_batch,
                )
                self.stop_node_batch.clear()

        def node(self, n: osmium.osm.Node) -> None:
            if not n.location.valid():
                return
            is_stop = n.id in self.stop_node_ids
            has_tags = len(n.tags) > 0
            if not is_stop and not has_tags:
                return
            pt_4326 = Point(n.location.lon, n.location.lat)
            if not self.boundary.intersects(pt_4326):
                return
            wkb_proj = to_wkb(shapely_transform(self.to_proj, pt_4326))
            if is_stop:
                self.stop_node_batch.append((n.id, wkb_proj))
            if has_tags:
                self.feature_id += 1
                self.feature_batch.append((self.feature_id, wkb_proj))
                for tag in n.tags:
                    self.tag_batch.append((self.feature_id, tag.k, tag.v))
                self.node_count += 1
            if len(self.feature_batch) >= 10000:
                self._flush()

        def way(self, w: osmium.osm.Way) -> None:
            if not w.tags or w.id in self.area_way_ids:
                return
            try:
                wkb_4326 = self.wkbfab.create_linestring(w)
            except RuntimeError:
                return
            geom_4326 = from_wkb(wkb_4326)
            if geom_4326.is_empty or not self.boundary.intersects(geom_4326):
                return
            geom_proj = shapely_transform(self.to_proj, geom_4326)
            self.feature_id += 1
            self.feature_batch.append((self.feature_id, to_wkb(geom_proj)))
            for tag in w.tags:
                self.tag_batch.append((self.feature_id, tag.k, tag.v))
            self.way_count += 1
            if len(self.feature_batch) >= 5000:
                self._flush()

    return _Pass1RelationsAndAreas, _Pass2NodesAndWays


def build_osm_store(
    pbf_file: Path,
    city: CityConfig,
    boundary_wgs84: BaseGeometry,
    out_path: Path,
) -> Path:
    """Build an indexed SQLite OSM store projected to city.crs and clipped to boundary_wgs84."""
    t0 = time.perf_counter()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    prepare(boundary_wgs84)
    transformer = Transformer.from_crs("EPSG:4326", city.crs, always_xy=True)
    pass1_cls, pass2_cls = _make_osmium_handlers()

    tmp_path: Path | None = None
    conn: sqlite3.Connection | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=out_path.parent, suffix=".sqlite.tmp", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        conn = sqlite3.connect(tmp_path)
        _init_schema(conn)

        pass1 = pass1_cls(conn, boundary_wgs84, transformer.transform)
        pass1.apply_file(str(pbf_file), locations=True)
        pass1._flush()

        pass2 = pass2_cls(
            conn,
            boundary_wgs84,
            transformer.transform,
            pass1.area_way_ids,
            pass1.stop_node_ids,
            pass1.feature_id,
        )
        pass2.apply_file(str(pbf_file), locations=True)
        pass2._flush()

        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?)",
            [
                ("city_id", city.id),
                ("crs", city.crs),
                ("version", OSM_STORE_VERSION),
                ("source_pbf", pbf_file.name),
                ("built_at_epoch", str(int(time.time()))),
                ("areas", str(pass1.area_count)),
                ("nodes", str(pass2.node_count)),
                ("ways", str(pass2.way_count)),
            ],
        )
        _create_indexes(conn)
        conn.commit()
        conn.close()
        conn = None
        os.replace(tmp_path, out_path)
        logger.info(
            "Built OSM store %s (%.1f MB) in %.1fs: %d areas, %d ways, %d nodes, %d stop nodes",
            out_path.name,
            out_path.stat().st_size / 1024 / 1024,
            time.perf_counter() - t0,
            pass1.area_count,
            pass2.way_count,
            pass2.node_count,
            len(pass1.stop_node_ids),
        )
        return out_path
    except Exception:
        if conn is not None:
            conn.close()
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        raise


class LocalOsmStore:
    """Thread-safe read-only query interface over an indexed SF OSM SQLite store."""

    def __init__(self, db_path: Path, city: CityConfig) -> None:
        self.db_path = db_path
        self.city = city
        self._local = threading.local()

    def _conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            uri = f"file:{self.db_path.resolve().as_posix()}?mode=ro"
            conn = sqlite3.connect(uri, uri=True, check_same_thread=True)
            self._local.conn = conn
        return conn

    def query_tags(
        self,
        tags: dict[str, bool | str | list[str]],
        *,
        max_features: int | None = None,
    ) -> gpd.GeoDataFrame:
        """Return projected geometries matching the union (OR) of OSM tag filters."""
        if not tags:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)

        clauses: list[str] = []
        params: list[str] = []
        for key, raw_val in tags.items():
            if raw_val is True:
                clauses.append("k = ?")
                params.append(key)
            elif isinstance(raw_val, str):
                clauses.append("(k = ? AND v = ?)")
                params.extend([key, raw_val])
            elif raw_val:
                placeholders = ",".join("?" for _ in raw_val)
                clauses.append(f"(k = ? AND v IN ({placeholders}))")
                params.append(key)
                params.extend(raw_val)

        if not clauses:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)

        where_sql = " OR ".join(clauses)
        if max_features is not None:
            count_sql = f"SELECT COUNT(DISTINCT feature_id) FROM feature_tags WHERE {where_sql}"
            count = int(self._conn().execute(count_sql, params).fetchone()[0])
            if count > max_features:
                raise OsmExtractError(f"QUERY_TOO_LARGE:{count}")

        sql = (
            "SELECT f.geom FROM features f "
            "WHERE f.id IN ("
            f"SELECT DISTINCT feature_id FROM feature_tags WHERE {where_sql}"
            ")"
        )
        rows = self._conn().execute(sql, params).fetchall()
        if not rows:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)
        geoms = [from_wkb(blob) for (blob,) in rows]
        return gpd.GeoDataFrame({"geometry": geoms}, geometry="geometry", crs=self.city.crs)

    def query_route_stops(
        self,
        route_types: list[str],
        ref_regex: str | None = None,
        network: str | None = None,
    ) -> gpd.GeoDataFrame:
        """Return projected stop/platform points for matching OSM transit route relations."""
        if not route_types:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)

        placeholders = ",".join("?" for _ in route_types)
        sql = f"SELECT rel_id, ref FROM route_relations WHERE route IN ({placeholders})"
        params: list[str] = list(route_types)
        if network:
            sql += " AND network = ?"
            params.append(network)

        rel_rows = self._conn().execute(sql, params).fetchall()
        if ref_regex:
            pattern = re.compile(ref_regex)
            rel_ids = [rel_id for rel_id, ref in rel_rows if ref is not None and pattern.search(ref)]
        else:
            rel_ids = [rel_id for rel_id, _ in rel_rows]

        if not rel_ids:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)

        id_placeholders = ",".join("?" for _ in rel_ids)
        stop_sql = (
            "SELECT DISTINCT n.geom FROM route_stops s "
            "JOIN route_stop_nodes n ON n.node_id = s.node_id "
            f"WHERE s.rel_id IN ({id_placeholders})"
        )
        rows = self._conn().execute(stop_sql, rel_ids).fetchall()
        if not rows:
            return gpd.GeoDataFrame({"geometry": []}, geometry="geometry", crs=self.city.crs)
        geoms = [from_wkb(blob) for (blob,) in rows]
        return gpd.GeoDataFrame({"geometry": geoms}, geometry="geometry", crs=self.city.crs)


def ensure_osm_store(
    city: CityConfig,
    boundary_wgs84: BaseGeometry,
    cache_root: Path,
) -> LocalOsmStore:
    """Load the indexed local OSM SQLite store, building (and downloading PBF if needed) when missing."""
    db_path = osm_store_path(cache_root, city)
    if db_path.exists():
        return LocalOsmStore(db_path, city)

    pbf = osm_pbf_path(cache_root, city)
    if not pbf.exists():
        url = os.environ.get("CITYSEARCH_OSM_PBF_URL", DEFAULT_SF_PBF_URL).strip()
        download_osm_pbf(url, pbf)
    build_osm_store(pbf, city, boundary_wgs84, db_path)
    return LocalOsmStore(db_path, city)
