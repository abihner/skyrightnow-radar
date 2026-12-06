#!/usr/bin/env python3
"""Convert the EUMETNET OPERA maximum-reflectivity composite into Web Mercator PNG frames.

Every run:
  1. finds the OPERA DBZH composites of the last KEEP_MINUTES (ORD API, then the public S3 caches),
  2. reads the frames.json manifest already published and stops if the newest frame is in it,
  3. converts each missing frame: ODIM HDF5 (Lambert azimuthal equal-area) -> Web Mercator grid
     (nearest neighbour, no smoothing) -> NOAA reflectivity colours (noaa_palette.json) with
     "no data" and "undetect" transparent -> palette PNG,
  4. uploads the PNGs and a new frames.json, and deletes frames older than KEEP_MINUTES.

Output (bucket prefix "opera/"):
  opera/frames.json            manifest: times, file names, bounds [west, south, east, north], credit
  opera/YYYYMMDDTHHMMZ.png     one image per frame

Storage is Cloudflare R2 through its S3 API (secrets R2_ACCOUNT_ID, R2_ACCESS_KEY_ID,
R2_SECRET_ACCESS_KEY; bucket R2_BUCKET, default "skyrightnow-radar"), or a local folder with
--out-dir (dry run, no credentials needed).

Data: EUMETNET OPERA, CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Changes made here:
reprojected to Web Mercator, resampled to OUT_WIDTH pixels wide, coloured with NOAA's scale.
"""
from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import os
import re
import sys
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
OUT_WIDTH = int(os.environ.get("OUT_WIDTH", "2048"))
PREFIX = "opera/"
MANIFEST = PREFIX + "frames.json"
CREDIT = "EUMETNET OPERA, CC BY 4.0"
TIMEOUT = 60

HERE = Path(__file__).resolve().parent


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


def file_name(t: dt.datetime) -> str:
    return t.strftime("%Y%m%dT%H%MZ.png")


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
_grids: dict = {}


def attr(group, name):
    v = group.attrs[name]
    return v.decode() if isinstance(v, bytes) else v.item() if hasattr(v, "item") else v


def output_grid(where) -> dict:
    """Web Mercator grid over the composite's footprint and, for every output pixel, the index of
    the source pixel under its centre (or -1 outside the composite). Cached per source grid."""
    projdef = attr(where, "projdef")
    xsize, ysize = int(attr(where, "xsize")), int(attr(where, "ysize"))
    xscale, yscale = float(attr(where, "xscale")), float(attr(where, "yscale"))
    ul = (float(attr(where, "UL_lon")), float(attr(where, "UL_lat")))
    key = (projdef, xsize, ysize, xscale, yscale, ul, OUT_WIDTH)
    if key in _grids:
        return _grids[key]

    to_src = Transformer.from_crs("EPSG:4326", projdef, always_xy=True)
    src_to_merc = Transformer.from_crs(projdef, "EPSG:3857", always_xy=True)
    merc_to_src = Transformer.from_crs("EPSG:3857", projdef, always_xy=True)
    merc_to_ll = Transformer.from_crs("EPSG:3857", "EPSG:4326", always_xy=True)

    # ODIM UL_lon/UL_lat: outer corner of the upper-left pixel.
    x0, y0 = to_src.transform(*ul)
    # Footprint outline in Web Mercator -> bounding box of the output image.
    t = np.linspace(0, 1, 400)
    ex = np.concatenate([x0 + t * xsize * xscale, np.full_like(t, x0 + xsize * xscale), x0 + t * xsize * xscale, np.full_like(t, x0)])
    ey = np.concatenate([np.full_like(t, y0), y0 - t * ysize * yscale, np.full_like(t, y0 - ysize * yscale), y0 - t * ysize * yscale])
    mx, my = src_to_merc.transform(ex, ey)
    xmin, xmax, ymin, ymax = float(np.min(mx)), float(np.max(mx)), float(np.min(my)), float(np.max(my))
    width = OUT_WIDTH
    px = (xmax - xmin) / width
    height = int(round((ymax - ymin) / px))
    ymin = ymax - height * px  # square pixels

    cx = xmin + (np.arange(width) + 0.5) * px
    cy = ymax - (np.arange(height) + 0.5) * px
    gx, gy = np.meshgrid(cx, cy)
    sx, sy = merc_to_src.transform(gx, gy)
    col = np.floor((sx - x0) / xscale)
    row = np.floor((y0 - sy) / yscale)
    inside = np.isfinite(col) & np.isfinite(row) & (col >= 0) & (col < xsize) & (row >= 0) & (row < ysize)
    index = np.where(inside, row * xsize + col, -1).astype(np.int64)

    west, north = merc_to_ll.transform(xmin, ymax)
    east, south = merc_to_ll.transform(xmax, ymin)
    grid = {
        "index": index,
        "width": width,
        "height": height,
        "bounds": [round(west, 6), round(south, 6), round(east, 6), round(north, 6)],
        "shape": (ysize, xsize),
    }
    _grids[key] = grid
    return grid


def convert(h5_bytes: bytes) -> tuple[bytes, dict, dt.datetime]:
    """ODIM HDF5 composite -> (PNG bytes, grid, nominal time)."""
    with h5py.File(io.BytesIO(h5_bytes), "r") as f:
        what = f["what"]
        when = dt.datetime.strptime(attr(what, "date") + attr(what, "time")[:4], "%Y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
        dwhat = f["dataset1/data1/what"]
        if attr(dwhat, "quantity") != "DBZH":
            raise ValueError("not a DBZH composite")
        gain, offset = float(attr(dwhat, "gain")), float(attr(dwhat, "offset"))
        nodata, undetect = float(attr(dwhat, "nodata")), float(attr(dwhat, "undetect"))
        grid = output_grid(f["where"])
        raw = f["dataset1/data1/data"][()]
    if raw.shape != grid["shape"]:
        raise ValueError(f"data shape {raw.shape} does not match where/ {grid['shape']}")

    flat = raw.reshape(-1)
    index = grid["index"]
    picked = np.where(index >= 0, flat[np.clip(index, 0, None)], nodata)
    valid = (index >= 0) & (picked != nodata) & (picked != undetect) & np.isfinite(picked)
    dbz = picked * gain + offset
    # Same rule as the site's noaaPacked: nearest 0.5 dBZ row, clamped to the table (Math.round).
    row = np.clip(np.floor((dbz - PALETTE[0, 0]) * 2 + 0.5), 0, len(PALETTE) - 1)
    pal_index = np.where(valid, row + 1, 0).astype(np.uint8)  # 0 = transparent

    img = Image.fromarray(pal_index, mode="P")
    colours = [0, 0, 0] + PALETTE[:, 1:4].astype(int).flatten().tolist()
    img.putpalette(colours + [0] * (768 - len(colours)))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True, transparency=0)
    return buf.getvalue(), grid, when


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
            endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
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


def run(store, source_files: list[str] | None = None, now: dt.datetime | None = None) -> int:
    now = now or dt.datetime.now(dt.timezone.utc)
    manifest = store.get_json(MANIFEST) or {}
    have = {f["time"]: f for f in manifest.get("frames", []) if isinstance(f, dict) and "time" in f}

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

    bounds = manifest.get("bounds")
    size = manifest.get("size")
    written = 0
    for t, src in todo:
        if t is None:
            body = Path(src).read_bytes()
        else:
            status, body = http_get(src)
            if status != 200 or not body:
                log(f"{iso(t)}: download status {status}; skipped")
                continue
        try:
            png, grid, when = convert(body)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the others
            log(f"{src}: conversion failed: {e}")
            continue
        if t is not None and when != t:
            log(f"{src}: file time {iso(when)} differs from its name; skipped")
            continue
        if bounds and (grid["bounds"] != bounds or [grid["width"], grid["height"]] != size):
            log("composite grid changed: dropping frames drawn on the old grid")
            have = {}
        bounds, size = grid["bounds"], [grid["width"], grid["height"]]
        name = file_name(when)
        store.put(PREFIX + name, png, "image/png", "public, max-age=86400, immutable")
        have[iso(when)] = {"time": iso(when), "file": name}
        written += 1
        log(f"{iso(when)}: {name} {len(png) / 1024:.0f} KB")

    if not written and not source_files:
        log("no new frame could be converted")
        return 1

    newest = max(dt.datetime.strptime(k, "%Y-%m-%dT%H:%M:00Z").replace(tzinfo=dt.timezone.utc) for k in have)
    cutoff = newest - dt.timedelta(minutes=KEEP_MINUTES)
    frames = sorted((f for k, f in have.items() if dt.datetime.strptime(k, "%Y-%m-%dT%H:%M:00Z").replace(tzinfo=dt.timezone.utc) > cutoff), key=lambda f: f["time"])
    out = {
        "source": "EUMETNET OPERA",
        "product": "OPERA maximum reflectivity composite (DBZH)",
        "credit": CREDIT,
        "license": "https://creativecommons.org/licenses/by/4.0/",
        "changes": "Reprojected to Web Mercator (nearest neighbour), coloured on NOAA's reflectivity scale; no data and no echo are transparent.",
        "bounds": bounds,
        "size": size,
        "updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "frames": frames,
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
