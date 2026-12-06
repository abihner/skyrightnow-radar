#!/usr/bin/env python3
"""Offline check of the conversion (no network, no credentials): builds a small synthetic ODIM
composite on OPERA's own projection with known values at known places, converts it, and checks
position, colour and transparency in the PNG. Run: python test_convert.py"""
import io
import math
import os
import sys
import tempfile

import h5py  # noqa: E402
import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
from pyproj import Transformer  # noqa: E402

import opera_to_r2 as m  # noqa: E402

PROJ = "+proj=laea +lat_0=55.0 +lon_0=10.0 +x_0=1950000.0 +y_0=-2100000.0 +units=m +ellps=WGS84"
XS, YS, SCALE = 380, 440, 10000.0  # OPERA's 3800 x 4400 km area at 10 km
NODATA, UNDETECT = -9999000.0, -8888000.0
# Known echoes: (lon, lat, dBZ)
ECHOES = [(2.35, 48.85, 40.0), (18.07, 59.33, 12.5), (-3.70, 40.42, -30.0), (10.0, 55.0, 70.0)]
EMPTY = (5.0, 45.0)  # undetect: must be transparent
NODATA_AT = (25.0, 35.0)  # no data: must be transparent


def build() -> bytes:
    to_xy = Transformer.from_crs("EPSG:4326", PROJ, always_xy=True)
    to_ll = Transformer.from_crs(PROJ, "EPSG:4326", always_xy=True)
    data = np.full((YS, XS), UNDETECT)
    def cell(lon, lat):
        x, y = to_xy.transform(lon, lat)
        return int(math.floor(-y / SCALE)), int(math.floor(x / SCALE))
    for lon, lat, v in ECHOES:
        r, c = cell(lon, lat)
        data[r - 2 : r + 3, c - 2 : c + 3] = v
    r, c = cell(*NODATA_AT)
    data[r - 3 : r + 4, c - 3 : c + 4] = NODATA
    buf = io.BytesIO()
    with h5py.File(buf, "w") as f:
        f.create_group("what").attrs.update({"date": b"20261206", "time": b"173000", "object": b"COMP"})
        w = f.create_group("where")
        corners = {"UL": (0, 0), "UR": (XS * SCALE, 0), "LL": (0, -YS * SCALE), "LR": (XS * SCALE, -YS * SCALE)}
        for k, (x, y) in corners.items():
            lon, lat = to_ll.transform(x, y)
            w.attrs[f"{k}_lon"], w.attrs[f"{k}_lat"] = lon, lat
        w.attrs.update({"projdef": PROJ.encode(), "xsize": np.uint64(XS), "ysize": np.uint64(YS), "xscale": SCALE, "yscale": SCALE})
        d = f.create_group("dataset1/data1")
        d.create_dataset("data", data=data)
        d.create_group("what").attrs.update({"quantity": b"DBZH", "gain": 1.0, "offset": 0.0, "nodata": NODATA, "undetect": UNDETECT})
    return buf.getvalue()


def tile_pixel(lon, lat, z):
    n = 2**z
    x = (lon + 180) / 360 * n * m.TILE
    y = (1 - math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) / math.pi) / 2 * n * m.TILE
    return (z, int(x // m.TILE), int(y // m.TILE)), (int(x % m.TILE), int(y % m.TILE))


def covered(cov, lon, lat):
    w, s, e, n = cov["bounds"]
    merc = lambda la: math.log(math.tan(math.pi / 4 + math.radians(la) / 2))  # noqa: E731
    x = int((lon - w) / (e - w) * cov["width"])
    y = int((merc(n) - merc(lat)) / (merc(n) - merc(s)) * cov["height"])
    if not (0 <= x < cov["width"] and 0 <= y < cov["height"]):
        return False
    target, pos, bit = y * cov["width"] + x, 0, 0
    for run in cov["runs"]:
        if target < pos + run:
            return bit == 1
        pos += run
        bit ^= 1
    return False


def main() -> int:
    data, info = m.convert(build())
    tiles = m.read_bundle(data)
    assert m.iso(info["time"]) == "2026-12-06T17:30:00Z", info["time"]
    fails = 0
    pal = m.PALETTE

    def check(ok, text):
        nonlocal fails
        fails += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {text}")

    for z in (m.MIN_ZOOM, 5, m.MAX_ZOOM):
        for lon, lat, v in ECHOES:
            i = int(np.clip(math.floor((v - pal[0, 0]) * 2 + 0.5), 0, len(pal) - 1))
            want = tuple(int(c) for c in pal[i, 1:4]) + (255,)
            key, px = tile_pixel(lon, lat, z)
            got = Image.open(io.BytesIO(tiles[key])).convert("RGBA").getpixel(px) if key in tiles else None
            check(got == want, f"z{z} echo {v:6.1f} dBZ at {lon},{lat} tile {key}: {got} (want {want})")
    for name, (lon, lat) in (("undetect", EMPTY), ("no data", NODATA_AT)):
        key, px = tile_pixel(lon, lat, m.MAX_ZOOM)
        got = Image.open(io.BytesIO(tiles[key])).convert("RGBA").getpixel(px) if key in tiles else (0, 0, 0, 0)
        check(got[3] == 0, f"{name} at {lon},{lat} transparent: {got}")
    # Tiles without echo are left out: at z7 only the 4 echo spots (5x5 cells of 10 km) have tiles.
    z7 = [k for k in tiles if k[0] == m.MAX_ZOOM]
    check(0 < len(z7) <= 4 * 4, f"z{m.MAX_ZOOM}: only tiles with echo ({len(z7)})")
    cov = info["coverage"]
    check(covered(cov, 2.35, 48.85) and covered(cov, 5.0, 45.0), "coverage: echo and undetect areas are covered")
    check(not covered(cov, 25.0, 35.0), "coverage: the no-data area is not covered")
    check(not covered(cov, -38.0, 33.0), "coverage: outside the composite is not covered")
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "sample.h5")
        with open(src, "wb") as fh:
            fh.write(build())
        out = os.path.join(tmp, "out")
        assert m.run(m.DirStore(out), [src]) == 0
        man = m.DirStore(out).get_json(m.MANIFEST)
        ok = (
            [f["time"] for f in man["frames"]] == ["2026-12-06T17:30:00Z"]
            and man["frames"][0]["file"] == "20261206T1730Z.tiles"
            and man["credit"] == m.CREDIT
            and man["format"] == m.FORMAT
            and (man["minzoom"], man["maxzoom"]) == (m.MIN_ZOOM, m.MAX_ZOOM)
        )
        check(ok, f"manifest: {man['frames']}, bounds {man['bounds']}")
    print("PASS" if not fails else f"{fails} FAILED")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
