#!/usr/bin/env python3
"""Convert the EUMETNET OPERA maximum-reflectivity composite into Web Mercator map tiles.

Every run:
  1. finds the OPERA DBZH composites of the last KEEP_MINUTES (ORD API, then the public S3 caches),
  2. reads the frames.json manifest already published and stops if the newest frame is in it,
  3. converts each missing frame: ODIM HDF5 (Lambert azimuthal equal-area) -> 256 px Web Mercator
     tiles for zooms MIN_ZOOM..MAX_ZOOM (nearest pixel, no smoothing) -> NOAA reflectivity colours
     (noaa_palette.json) with "no data" and "undetect" transparent -> palette PNGs; tiles without
     echo are left out. All tiles of a frame go into one bundle object (one R2 write per frame),
  4. uploads the bundles and a new frames.json, and deletes frames older than KEEP_MINUTES.

Output (bucket prefix "opera/"):
  opera/frames.json            manifest: times, bundle names, bounds, zooms, coverage, credit
  opera/YYYYMMDDTHHMMZ.tiles   one tile bundle per frame (format: see bundle())

Storage is Cloudflare R2 through its S3 API (secrets R2_ACCOUNT_ID, R2_ACCESS_KEY_ID,
R2_SECRET_ACCESS_KEY; bucket R2_BUCKET, default "skyrightnow-radar"), or a local folder with
--out-dir (dry run, no credentials needed).

Data: EUMETNET OPERA, CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Changes made here:
reprojected to Web Mercator tiles, coloured with NOAA's scale.
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import math
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

import h5py
import numpy as np
from PIL import Image
from pyproj import Transformer

UA = "SkyRightNow/1.0 (+https://skyrightnow.com)"
API = "https://api.meteogate.eu/eu-eumetnet-weather-radar"
OPERA_LOCATION = "0-20010-0-OPERA"
# Public 24-hour caches of the ORD service, tried in this order (ORD overview page, 2026-12-06:
# new primary from 2026-12-08, the backup, and the previous primary).
S3_ENDPOINTS = [
    "https://s3.r1.cloud.eumetsat.int/openradar-24h",
    "https://object-store.os-api.cci1.ecmwf.int/openradar-24h-backup",
    "https://s3.waw3-1.cloudferro.com/openradar-24h",
]
# Hosts a composite may be downloaded from (links from the API are checked against this).
ALLOWED_HOSTS = {urllib.parse.urlsplit(u).hostname for u in S3_ENDPOINTS} | {"api.meteogate.eu"}
KEY_RE = re.compile(r"OPERA@(\d{8}T\d{4})@0@DBZH\.h5$")

KEEP_MINUTES = int(os.environ.get("KEEP_MINUTES", "120"))
MIN_ZOOM = int(os.environ.get("MIN_ZOOM", "2"))
MAX_ZOOM = int(os.environ.get("MAX_ZOOM", "7"))  # z7: 1.2 km Mercator pixels, about OPERA's 1 km
TILE = 256
STRIP_TILES = 8  # tiles converted together (memory: 256 x 2048 px per step)
COVERAGE_WIDTH = 1024  # coverage bitmap width (about 9.5 km Mercator pixels)
FORMAT = "opera-tiles-1"
PREFIX = "opera/"
MANIFEST = PREFIX + "frames.json"
CREDIT = "EUMETNET OPERA, CC BY 4.0"
TIMEOUT = 60

HERE = Path(__file__).resolve().parent



def _account_id(raw):
    """Accept the bare account ID or a pasted S3 endpoint URL; return the 32-hex account ID."""
    m = re.search(r"[0-9a-f]{32}", raw.strip().lower())
    if not m:
        raise SystemExit("R2_ACCOUNT_ID must be the 32-character Cloudflare account ID")
    return m.group(0)

def log(*parts):
    print(*parts, flush=True)


def http_get(url: str, headers: dict | None = None) -> tuple[int, bytes]:
    host = urllib.parse.urlsplit(url).hostname
    if host not in ALLOWED_HOSTS:
        raise ValueError(f"host not allowed: {host}")
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def stamp_to_dt(stamp: str) -> dt.datetime:
    return dt.datetime.strptime(stamp, "%Y%m%dT%H%M").replace(tzinfo=dt.timezone.utc)


def iso(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:00Z")


def bundle_name(t: dt.datetime) -> str:
    return t.strftime("%Y%m%dT%H%MZ.tiles")


# ---------------------------------------------------------------- discovery


def from_api(since: dt.datetime, until: dt.datetime) -> dict[dt.datetime, str]:
    """Download links of DBZH composites from the ORD API (anonymous, or with OPERA_API_KEY)."""
    # The API indexes a composite by its data start time, about 10 minutes before the nominal time
    # in the file name, so the query starts earlier and the names are filtered below.
    start = since - dt.timedelta(minutes=15)
    q = urllib.parse.urlencode(
        {
            "datetime": f"{start:%Y-%m-%dT%H:%MZ}/{until:%Y-%m-%dT%H:%MZ}",
            "standard_name": "DBZH",
            "format": "ODIM",
            "f": "CoverageJSON",
        }
    )
    headers = {}
    key = os.environ.get("OPERA_API_KEY", "").strip()
    if key:
        headers["apikey"] = key  # MeteoGate gateway key (raises the anonymous rate limit)
    status, body = http_get(f"{API}/collections/observations/locations/{OPERA_LOCATION}?{q}", headers)
    if status == 204:
        return {}
    if status != 200:
        raise RuntimeError(f"ORD API status {status}")
    out = {}
    for link in json.loads(body).get("links", []):
        href = link.get("href", "")
        m = KEY_RE.search(href)
        if link.get("type") == "application/x-odim" and m and urllib.parse.urlsplit(href).hostname in ALLOWED_HOSTS:
            t = stamp_to_dt(m.group(1))
            if since <= t <= until:
                out[t] = href
    return out


def from_s3(endpoint: str, since: dt.datetime, until: dt.datetime) -> dict[dt.datetime, str]:
    """DBZH composites in one public S3 cache (anonymous ListObjectsV2)."""
    out = {}
    day = since.date()
    while day <= until.date():
        prefix = f"{day:%Y/%m/%d}/OPERA/COMP/"
        first = max(since, dt.datetime.combine(day, dt.time(), dt.timezone.utc)) - dt.timedelta(minutes=1)
        start_after = prefix + f"OPERA@{first:%Y%m%dT%H%M}"  # exclusive
        token = None
        while True:
            params = {"list-type": "2", "prefix": prefix, "max-keys": "1000"}
            params["continuation-token" if token else "start-after"] = token or start_after
            status, body = http_get(f"{endpoint}/?{urllib.parse.urlencode(params)}")
            if status != 200:
                raise RuntimeError(f"S3 list status {status}")
            root = ET.fromstring(body)
            ns = {"s3": root.tag.split("}")[0].strip("{")} if root.tag.startswith("{") else {}
            find = (lambda e, p: e.findall(f"s3:{p}", ns)) if ns else (lambda e, p: e.findall(p))
            for c in find(root, "Contents"):
                key = (find(c, "Key") or [None])[0]
                m = KEY_RE.search(key.text if key is not None else "")
                if m:
                    t = stamp_to_dt(m.group(1))
                    if since <= t <= until:
                        out[t] = f"{endpoint}/{key.text}"
            trunc = (find(root, "IsTruncated") or [None])[0]
            nxt = (find(root, "NextContinuationToken") or [None])[0]
            if trunc is None or trunc.text != "true" or nxt is None:
                break
            token = nxt.text
        day += dt.timedelta(days=1)
    return out


def discover(now: dt.datetime) -> dict[dt.datetime, str]:
    since = now - dt.timedelta(minutes=KEEP_MINUTES)
    try:
        found = from_api(since, now)
        if found:
            log(f"ORD API: {len(found)} frames")
            return found
        log("ORD API: no frames")
    except Exception as e:  # noqa: BLE001 - fall back to the S3 caches
        log(f"ORD API failed: {e}")
    best: dict[dt.datetime, str] = {}
    for endpoint in S3_ENDPOINTS:
        try:
            found = from_s3(endpoint, since, now)
        except Exception as e:  # noqa: BLE001
            log(f"{endpoint}: {e}")
            continue
        log(f"{endpoint}: {len(found)} frames")
        if found and (not best or max(found) > max(best)):
            best = found
    return best


# ---------------------------------------------------------------- conversion


def load_palette() -> np.ndarray:
    rows = json.loads((HERE / "noaa_palette.json").read_text())["noaa"]
    return np.array(rows, dtype=np.float64)  # [dBZ, r, g, b], every 0.5 dBZ


PALETTE = load_palette()
PNG_PALETTE = ([0, 0, 0] + PALETTE[:, 1:4].astype(int).flatten().tolist() + [0] * 768)[:768]
MERC = 20037508.342789244  # half the Web Mercator world width, metres
COARSE = 8  # exact projection every 8 px, bilinear in between (0.2% of pixels move to a neighbouring source pixel)
_geoms: dict = {}


def attr(group, name):
    v = group.attrs[name]
    return v.decode() if isinstance(v, bytes) else v.item() if hasattr(v, "item") else v


class SourceGrid:
    """OPERA's Lambert grid (from the ODIM where/ group) and the output tile ranges over it."""

    def __init__(self, where):
        self.projdef = attr(where, "projdef")
        self.xsize, self.ysize = int(attr(where, "xsize")), int(attr(where, "ysize"))
        self.xscale, self.yscale = float(attr(where, "xscale")), float(attr(where, "yscale"))
        ul = (float(attr(where, "UL_lon")), float(attr(where, "UL_lat")))
        self.key = (self.projdef, self.xsize, self.ysize, self.xscale, self.yscale, ul)
        to_src = Transformer.from_crs("EPSG:4326", self.projdef, always_xy=True)
        self.merc_to_src = Transformer.from_crs("EPSG:3857", self.projdef, always_xy=True)
        src_to_merc = Transformer.from_crs(self.projdef, "EPSG:3857", always_xy=True)
        merc_to_ll = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)
        # ODIM UL_lon/UL_lat: outer corner of the upper-left pixel.
        self.x0, self.y0 = to_src.transform(*ul)
        # Footprint outline in Web Mercator -> its bounding box.
        t = np.linspace(0, 1, 400)
        w, h = self.xsize * self.xscale, self.ysize * self.yscale
        ex = np.concatenate([self.x0 + t * w, np.full_like(t, self.x0 + w), self.x0 + t * w, np.full_like(t, self.x0)])
        ey = np.concatenate([np.full_like(t, self.y0), self.y0 - t * h, np.full_like(t, self.y0 - h), self.y0 - t * h])
        mx, my = src_to_merc.transform(ex, ey)
        self.mbox = (float(np.min(mx)), float(np.min(my)), float(np.max(mx)), float(np.max(my)))
        west, south = merc_to_ll.transform(self.mbox[0], self.mbox[1])
        east, north = merc_to_ll.transform(self.mbox[2], self.mbox[3])
        self.bounds = [round(west, 6), round(south, 6), round(east, 6), round(north, 6)]

    def tile_range(self, z):
        """Tiles [x0, x1] x [y0, y1] (inclusive) that meet the footprint's bounding box at zoom z."""
        n = 2**z
        size = 2 * MERC / n
        xa = int(math.floor((self.mbox[0] + MERC) / size))
        xb = int(math.floor((self.mbox[2] + MERC) / size))
        ya = int(math.floor((MERC - self.mbox[3]) / size))
        yb = int(math.floor((MERC - self.mbox[1]) / size))
        clamp = lambda v: max(0, min(n - 1, v))  # noqa: E731
        return clamp(xa), clamp(xb), clamp(ya), clamp(yb)

    def index_for(self, mx: np.ndarray, my: np.ndarray) -> np.ndarray:
        """Flat source index under each Web Mercator point (nearest pixel), -1 outside the grid."""
        sx, sy = self.merc_to_src.transform(mx, my)
        return self._index(np.asarray(sx), np.asarray(sy))

    def _index(self, sx, sy):
        col = np.floor((sx - self.x0) / self.xscale)
        row = np.floor((self.y0 - sy) / self.yscale)
        inside = np.isfinite(col) & np.isfinite(row) & (col >= 0) & (col < self.xsize) & (row >= 0) & (row < self.ysize)
        return np.where(inside, row * self.xsize + col, -1).astype(np.int64)

    def strip_index(self, z, ty, xa, xb) -> np.ndarray:
        """Source index for every pixel of tiles xa..xb in tile row ty at zoom z: shape (256, W).
        The projection is evaluated exactly every COARSE pixels and interpolated bilinearly between
        (the source coordinates vary smoothly; the error is a tiny fraction of a source pixel)."""
        res = 2 * MERC / (2**z * TILE)
        width = (xb - xa + 1) * TILE
        ci = np.unique(np.append(np.arange(0, width, COARSE), width - 1)).astype(np.float64)
        cj = np.unique(np.append(np.arange(0, TILE, COARSE), TILE - 1)).astype(np.float64)
        gx = -MERC + (xa * TILE + ci + 0.5) * res
        gy = MERC - (ty * TILE + cj + 0.5) * res
        mx, my = np.meshgrid(gx, gy)
        sx, sy = self.merc_to_src.transform(mx, my)
        sx, sy = np.asarray(sx), np.asarray(sy)
        full_i = np.arange(width, dtype=np.float64)
        full_j = np.arange(TILE, dtype=np.float64)

        def up(g):
            rows = np.stack([np.interp(full_i, ci, g[k]) for k in range(len(cj))])  # (len(cj), W)
            k = np.clip(np.searchsorted(cj, full_j, side="right") - 1, 0, len(cj) - 2)
            t = ((full_j - cj[k]) / (cj[k + 1] - cj[k]))[:, None]
            return rows[k] * (1 - t) + rows[k + 1] * t

        return self._index(up(sx), up(sy))


def source_grid(where) -> SourceGrid:
    g = SourceGrid(where)
    return _geoms.setdefault(g.key, g)


def colour_index(values: np.ndarray, valid: np.ndarray, gain: float, offset: float) -> np.ndarray:
    """Palette index per pixel: 0 transparent, else 1 + NOAA row. Same rule as the site's
    noaaPacked: nearest 0.5 dBZ row, clamped to the table (JavaScript Math.round)."""
    dbz = values * gain + offset
    row = np.clip(np.floor((dbz - PALETTE[0, 0]) * 2 + 0.5), 0, len(PALETTE) - 1)
    return np.where(valid, row + 1, 0).astype(np.uint8)


def png_bytes(pal_index: np.ndarray) -> bytes:
    img = Image.fromarray(pal_index, mode="P")
    img.putpalette(PNG_PALETTE)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True, transparency=0)
    return buf.getvalue()


def coverage_grid(grid: SourceGrid, flat: np.ndarray, nodata: float) -> dict:
    """Where the composite has radar coverage (any value but "no data"), as a coarse Web Mercator
    bitmap over the footprint's bounding box, run-length encoded (row-major, runs alternate
    starting with "not covered"). The map uses it for the "no radar here" notice."""
    w = COVERAGE_WIDTH
    x0, y0, x1, y1 = grid.mbox
    px = (x1 - x0) / w
    h = int(math.ceil((y1 - y0) / px))
    cx = x0 + (np.arange(w) + 0.5) * px
    cy = y1 - (np.arange(h) + 0.5) * px
    mx, my = np.meshgrid(cx, cy)
    idx = grid.index_for(mx, my)
    covered = (idx >= 0) & (flat[np.clip(idx, 0, None)] != nodata)
    bits = covered.reshape(-1).astype(np.int8)
    change = np.flatnonzero(np.diff(bits)) + 1
    edges = np.concatenate([[0], change, [bits.size]])
    runs = np.diff(edges).tolist()
    if bits[0] == 1:
        runs = [0] + runs
    return {"width": w, "height": h, "bounds": grid.bounds, "runs": runs}


def convert(h5_bytes: bytes) -> tuple[bytes, dict]:
    """ODIM HDF5 composite -> (tile bundle, info). info: time, bounds, tile count, coverage."""
    with h5py.File(io.BytesIO(h5_bytes), "r") as f:
        what = f["what"]
        when = dt.datetime.strptime(attr(what, "date") + attr(what, "time")[:4], "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
        dwhat = f["dataset1/data1/what"]
        if attr(dwhat, "quantity") != "DBZH":
            raise ValueError("not a DBZH composite")
        gain, offset = float(attr(dwhat, "gain")), float(attr(dwhat, "offset"))
        nodata, undetect = float(attr(dwhat, "nodata")), float(attr(dwhat, "undetect"))
        grid = source_grid(f["where"])
        raw = f["dataset1/data1/data"][()]
    if raw.shape != (grid.ysize, grid.xsize):
        raise ValueError(f"data shape {raw.shape} does not match where/ ({grid.ysize}, {grid.xsize})")
    flat = raw.reshape(-1)
    echo = (flat != nodata) & (flat != undetect) & np.isfinite(flat)

    tiles: list[tuple[int, int, int, bytes]] = []
    for z in range(MIN_ZOOM, MAX_ZOOM + 1):
        xa, xb, ya, yb = grid.tile_range(z)
        for ty in range(ya, yb + 1):
            for sa in range(xa, xb + 1, STRIP_TILES):
                sb = min(sa + STRIP_TILES - 1, xb)
                idx = grid.strip_index(z, ty, sa, sb)
                safe = np.clip(idx, 0, None)
                valid = (idx >= 0) & echo[safe]
                if not valid.any():
                    continue
                pal = colour_index(flat[safe], valid, gain, offset)
                for k, tx in enumerate(range(sa, sb + 1)):
                    part = pal[:, k * TILE : (k + 1) * TILE]
                    if part.any():
                        tiles.append((z, tx, ty, png_bytes(np.ascontiguousarray(part))))
    info = {"time": when, "bounds": grid.bounds, "tiles": len(tiles), "coverage": coverage_grid(grid, flat, nodata)}
    return bundle(tiles), info


def tile_key(z: int, x: int, y: int) -> int:
    return (z << 28) | (x << 14) | y


def bundle(tiles: list[tuple[int, int, int, bytes]]) -> bytes:
    """One object per frame holding all its tiles, so a frame costs one R2 write:
      b"OPT1", u32 n, then n index entries (u32 key, u32 offset, u32 length; little-endian,
      sorted by key; key = z << 28 | x << 14 | y; offset from the start of the bundle), then the PNGs.
    The site reads the index once per frame and each tile with a ranged read."""
    tiles = sorted(tiles, key=lambda t: tile_key(*t[:3]))
    head = 8 + 12 * len(tiles)
    index, body, pos = bytearray(), bytearray(), head
    for z, x, y, png in tiles:
        index += struct.pack("<III", tile_key(z, x, y), pos, len(png))
        body += png
        pos += len(png)
    return b"OPT1" + struct.pack("<I", len(tiles)) + bytes(index) + bytes(body)


def read_bundle(data: bytes) -> dict[tuple[int, int, int], bytes]:
    """Inverse of bundle() (tests and checks)."""
    if data[:4] != b"OPT1":
        raise ValueError("not a tile bundle")
    (n,) = struct.unpack_from("<I", data, 4)
    out = {}
    for i in range(n):
        key, off, length = struct.unpack_from("<III", data, 8 + 12 * i)
        out[(key >> 28, (key >> 14) & 0x3FFF, key & 0x3FFF)] = data[off : off + length]
    return out


# ---------------------------------------------------------------- storage


class DirStore:
    """Local folder with the same layout as the bucket (dry run)."""

    def __init__(self, root: str):
        self.root = Path(root)
        (self.root / PREFIX).mkdir(parents=True, exist_ok=True)

    def get_json(self, key):
        p = self.root / key
        return json.loads(p.read_text()) if p.exists() else None

    def put(self, key, body, content_type, cache_control):
        (self.root / key).write_bytes(body)

    def list(self, prefix):
        return [f"{prefix}{p.name}" for p in (self.root / prefix).iterdir() if p.is_file()]

    def delete(self, keys):
        for k in keys:
            (self.root / k).unlink(missing_ok=True)


class R2Store:
    """Cloudflare R2 through its S3 API."""

    def __init__(self):
        import boto3  # only needed for real uploads
        from botocore.config import Config

        missing = [k for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY") if not os.environ.get(k)]
        if missing:
            raise SystemExit(f"missing secrets: {', '.join(missing)} (or use --out-dir for a dry run)")
        self.bucket = os.environ.get("R2_BUCKET", "skyrightnow-radar")
        self.s3 = boto3.client(
            "s3",
            endpoint_url=f"https://{_account_id(os.environ['R2_ACCOUNT_ID'])}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"].strip(),
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"].strip(),
            region_name="auto",
            config=Config(retries={"max_attempts": 3}, connect_timeout=20, read_timeout=60),
        )

    def get_json(self, key):
        try:
            return json.loads(self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read())
        except self.s3.exceptions.NoSuchKey:
            return None

    def put(self, key, body, content_type, cache_control):
        self.s3.put_object(Bucket=self.bucket, Key=key, Body=body, ContentType=content_type, CacheControl=cache_control)

    def list(self, prefix):
        keys, token = [], None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix, **({"ContinuationToken": token} if token else {})}
            res = self.s3.list_objects_v2(**kw)
            keys += [o["Key"] for o in res.get("Contents", [])]
            if not res.get("IsTruncated"):
                return keys
            token = res["NextContinuationToken"]

    def delete(self, keys):
        for i in range(0, len(keys), 1000):
            chunk = keys[i : i + 1000]
            self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True})


# ---------------------------------------------------------------- main


def parse_iso(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:00Z").replace(tzinfo=dt.timezone.utc)


def run(store, source_files: list[str] | None = None, now: dt.datetime | None = None) -> int:
    now = now or dt.datetime.now(dt.timezone.utc)
    manifest = store.get_json(MANIFEST) or {}
    fmt_ok = manifest.get("format") == FORMAT
    have = {f["time"]: f for f in manifest.get("frames", []) if fmt_ok and isinstance(f, dict) and "time" in f}

    if source_files:  # dry run on local files: every file is converted
        todo = [(None, p) for p in source_files]
    else:
        available = discover(now)
        if not available:
            log("no OPERA frames found; nothing to do")
            return 0
        newest = max(available)
        if iso(newest) in have:
            log(f"newest frame {iso(newest)} already published; nothing to do")
            return 0
        todo = [(t, available[t]) for t in sorted(available) if iso(t) not in have]

    bounds = manifest.get("bounds") if fmt_ok else None
    coverage = manifest.get("coverage") if fmt_ok else None
    newest_done = None
    written = 0
    for t, src in todo:
        if t is None:
            body = Path(src).read_bytes()
        else:
            status, body = http_get(src)
            if status != 200 or not body:
                log(f"{iso(t)}: download status {status}; skipped")
                continue
        started = time.monotonic()
        try:
            data, info = convert(body)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the others
            log(f"{src}: conversion failed: {e}")
            continue
        when = info["time"]
        if t is not None and when != t:
            log(f"{src}: file time {iso(when)} differs from its name; skipped")
            continue
        if bounds and info["bounds"] != bounds:
            log("composite grid changed: dropping frames drawn on the old grid")
            have = {}
        bounds = info["bounds"]
        if newest_done is None or when > newest_done:
            newest_done, coverage = when, info["coverage"]
        name = bundle_name(when)
        store.put(PREFIX + name, data, "application/octet-stream", "public, max-age=86400, immutable")
        have[iso(when)] = {"time": iso(when), "file": name, "tiles": info["tiles"]}
        written += 1
        log(f"{iso(when)}: {name} {info['tiles']} tiles, {len(data) / 1024:.0f} KB, {time.monotonic() - started:.1f} s")

    if not written and not source_files:
        log("no new frame could be converted")
        return 1

    newest = max(parse_iso(k) for k in have)
    cutoff = newest - dt.timedelta(minutes=KEEP_MINUTES)
    frames = sorted((f for k, f in have.items() if parse_iso(k) > cutoff), key=lambda f: f["time"])
    out = {
        "format": FORMAT,
        "source": "EUMETNET OPERA",
        "product": "OPERA maximum reflectivity composite (DBZH)",
        "credit": CREDIT,
        "license": "https://creativecommons.org/licenses/by/4.0/",
        "changes": "Reprojected to Web Mercator tiles (nearest pixel, no smoothing), coloured on NOAA's reflectivity scale; no data and no echo are transparent.",
        "bounds": bounds,
        "minzoom": MIN_ZOOM,
        "maxzoom": MAX_ZOOM,
        "tileSize": TILE,
        "updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "frames": frames,
        "coverage": coverage,
    }
    store.put(MANIFEST, json.dumps(out, separators=(",", ":")).encode(), "application/json", "public, max-age=60")

    keep = {PREFIX + f["file"] for f in frames} | {MANIFEST}
    stale = [k for k in store.list(PREFIX) if k not in keep]
    if stale:
        store.delete(stale)
    log(f"published {len(frames)} frames ({written} new), deleted {len(stale)}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out-dir", help="write to this folder instead of R2 (dry run)")
    ap.add_argument("--file", action="append", help="convert this local ODIM HDF5 file instead of downloading (with --out-dir)")
    args = ap.parse_args()
    if args.file and not args.out_dir:
        ap.error("--file needs --out-dir")
    store = DirStore(args.out_dir) if args.out_dir else R2Store()
    return run(store, args.file)


if __name__ == "__main__":
    sys.exit(main())
