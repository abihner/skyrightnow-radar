# skyrightnow-radar

Converts the EUMETNET OPERA pan-European radar composite (CC BY 4.0) into Web Mercator map images
for SkyRightNow, and publishes them to a Cloudflare R2 bucket.

## What it does

A GitHub Actions workflow (`.github/workflows/opera.yml`) runs every 5 minutes (and on demand):

1. Finds the OPERA maximum-reflectivity composites (`DBZH`, ODIM HDF5, every 5 minutes) of the last
   2 hours: the Open Radar Data (ORD) API first, then the public 24-hour S3 caches. Both work
   anonymously; see <https://eumetnet.github.io/openradardata-documentation/>.
2. Reads `opera/frames.json` from the bucket. If the newest composite is already there, it stops
   without writing anything.
3. Converts each missing composite into 256 px Web Mercator map tiles for zooms 2-7 (z7 pixels are
   about 1.2 km, OPERA's own 1 km resolution): Lambert azimuthal equal-area grid -> Web Mercator by
   nearest pixel (no smoothing), reflectivity in dBZ -> NOAA's reflectivity colour scale
   (`noaa_palette.json`, the same table the SkyRightNow map uses), "no data" and "undetect" (no
   echo) transparent. Tiles without echo are left out. All tiles of a frame go into one bundle
   object, so a frame costs one write.
4. Uploads the bundles and a new `opera/frames.json` (with a coverage bitmap taken from OPERA's own
   "no data" field, so the map can say where OPERA has no radar), and deletes frames older than
   2 hours.

Runs never overlap (concurrency group), and every step is idempotent: a failed run is repaired by
the next one. A frame takes about 6-9 s to convert.

### Output

```
opera/frames.json
opera/YYYYMMDDTHHMMZ.tiles
```

`frames.json`:

```json
{
  "format": "opera-tiles-1",
  "source": "EUMETNET OPERA",
  "credit": "EUMETNET OPERA, CC BY 4.0",
  "license": "https://creativecommons.org/licenses/by/4.0/",
  "changes": "Reprojected to Web Mercator tiles (nearest pixel, no smoothing), coloured on NOAA's ...",
  "bounds": [-39.54, 31.75, 57.81, 73.93],
  "minzoom": 2, "maxzoom": 7, "tileSize": 256,
  "frames": [{ "time": "2026-12-06T17:30:00Z", "file": "20261206T1730Z.tiles", "tiles": 337 }],
  "coverage": { "width": 1024, "height": 828, "bounds": [...], "runs": [...] }
}
```

- `bounds`: `[west, south, east, north]` of the composite's footprint, in degrees.
- `coverage`: Web Mercator bitmap over `bounds` (row-major, top row first) of where the newest
  composite has radar coverage (anything but "no data"), run-length encoded: runs alternate
  "not covered", "covered", starting with "not covered".
- Tile bundle (`.tiles`): `"OPT1"`, u32 `n`, then `n` index entries of three u32 (`key`, `offset`,
  `length`; little-endian, sorted by key, `key = z << 28 | x << 14 | y`, offsets from the start of
  the object), then the PNG tiles. A reader fetches the index with one ranged read and each tile
  with another. A tile missing from the index has no echo.

Why bundles: per-tile objects would be about 340 writes per frame on a moderately wet day (more on
a stormy one), about 3 million a month at one frame every 5 minutes, over R2's 1 million free
Class A operations. A bundle is one write per frame.

## Licence and credit

- Data: EUMETNET OPERA composites, licensed CC BY 4.0. ORD documentation: "The property rights of
  OPERA composite products are held by EUMETNET, which has decided to distribute these products
  under the CC BY 4.0 license." Credit wherever the images are shown: **"EUMETNET OPERA, CC BY 4.0"**,
  with a note of the changes (reprojected and recoloured; listed in `frames.json`).
- NOAA colour scale: from NOAA's public-domain MRMS legend.
- Code: MIT (`LICENSE`).

## Secrets

Set in the repository's Actions secrets (never in files):

| Secret | Needed | Use |
|---|---|---|
| `R2_ACCOUNT_ID` | yes | Cloudflare account id (R2 S3 endpoint) |
| `R2_ACCESS_KEY_ID` | yes | R2 API token, Object Read & Write on bucket `skyrightnow-radar` |
| `R2_SECRET_ACCESS_KEY` | yes | secret of that token |
| `OPERA_API_KEY` | no | MeteoGate API key; sent as an `apikey` header to raise the ORD API's anonymous rate limit (200 requests/hour; this job uses at most 12) |

## Cost (estimate)

| Item | Per month | Free allowance |
|---|---|---|
| GitHub Actions | about 8,600 short runs | free for public repositories |
| R2 writes (Class A: put, list) | about 26,000 (8,640 bundles + 8,640 manifests + 8,640 lists, at most) | 1,000,000 |
| R2 reads by this job (Class B) | about 8,600 manifest reads | 10,000,000 |
| R2 storage | under 100 MB (24 bundles of about 2-4 MB) | 10 GB |
| R2 deletes, egress | free | - |

Reads by the website count as Class B operations too: one per tile index (once per frame per
Worker instance) and one per tile with echo that is not already in Cloudflare's edge cache; they
share the 10 million free per month.

## Run locally

```
pip install -r requirements.txt
python test_convert.py                          # offline check on a synthetic composite
python opera_to_r2.py --out-dir out             # real download, writes to ./out instead of R2 (MIN_ZOOM/MAX_ZOOM/KEEP_MINUTES env)
python opera_to_r2.py --out-dir out --file x.h5 # convert a local ODIM file
```
