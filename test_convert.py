#!/usr/bin/env python3
"""Offline check of the conversion (no network, no credentials): builds a small synthetic ODIM
composite on OPERA's own projection with known values at known places, converts it, and checks
position, colour and transparency in the PNG. Run: python test_convert.py"""
import io
import math
import os
import sys
import tempfile

os.environ.setdefault("OUT_WIDTH", "1024")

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


def pixel_of(lon, lat, bounds, size):
    w, s, e, n = bounds
    merc = lambda la: math.log(math.tan(math.pi / 4 + math.radians(la) / 2))  # noqa: E731
    x = (lon - w) / (e - w) * size[0]
    y = (merc(n) - merc(lat)) / (merc(n) - merc(s)) * size[1]
    return int(x), int(y)


def main() -> int:
    png, grid, when = m.convert(build())
    img = Image.open(io.BytesIO(png)).convert("RGBA")
    size = (grid["width"], grid["height"])
    assert img.size == size, (img.size, size)
    assert m.iso(when) == "2026-12-06T17:30:00Z", when
    fails = 0
    pal = m.PALETTE
    for lon, lat, v in ECHOES:
        i = int(np.clip(math.floor((v - pal[0, 0]) * 2 + 0.5), 0, len(pal) - 1))
        want = tuple(int(c) for c in pal[i, 1:4]) + (255,)
        got = img.getpixel(pixel_of(lon, lat, grid["bounds"], size))
        ok = got == want
        fails += not ok
        print(f"{'ok  ' if ok else 'FAIL'} echo {v:6.1f} dBZ at {lon},{lat}: {got} (want {want})")
    for name, (lon, lat) in (("undetect", EMPTY), ("no data", NODATA_AT)):
        got = img.getpixel(pixel_of(lon, lat, grid["bounds"], size))
        ok = got[3] == 0
        fails += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {name} at {lon},{lat} transparent: {got}")
    # Outside the composite's footprint (mid-Atlantic, south-west corner of the image) is transparent.
    got = img.getpixel((2, size[1] - 3))
    fails += got[3] != 0
    print(f"{'ok  ' if got[3] == 0 else 'FAIL'} outside the composite transparent: {got}")
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "sample.h5")
        with open(src, "wb") as fh:
            fh.write(build())
        out = os.path.join(tmp, "out")
        assert m.run(m.DirStore(out), [src]) == 0
        man = m.DirStore(out).get_json(m.MANIFEST)
        ok = man["frames"] == [{"time": "2026-12-06T17:30:00Z", "file": "20261206T1730Z.png"}] and man["credit"] == m.CREDIT
        fails += not ok
        print(f"{'ok  ' if ok else 'FAIL'} manifest: {man['frames']}, bounds {man['bounds']}")
    print("PASS" if not fails else f"{fails} FAILED")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
