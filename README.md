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
3. Converts each missing composite: Lambert azimuthal equal-area grid -> Web Mercator
   (nearest neighbour, no smoothing, 2048 px wide), reflectivity in dBZ -> NOAA's reflectivity
   colour scale (`noaa_palette.json`, the same table the SkyRightNow map uses), "no data" and
   "undetect" (no echo) transparent. One palette PNG per frame (typically 100-600 KB).
4. Uploads the PNGs and a new `opera/frames.json`, and deletes frames older than 2 hours.

Runs never overlap (concurrency group), and every step is idempotent: a failed run is repaired by
the next one.

### Output

```
opera/frames.json
opera/YYYYMMDDTHHMMZ.png
```

`frames.json`:

```json
{
  "source": "EUMETNET OPERA",
  "product": "OPERA maximum reflectivity composite (DBZH)",
  "credit": "EUMETNET OPERA, CC BY 4.0",
  "license": "https://creativecommons.org/licenses/by/4.0/",
  "changes": "Reprojected to Web Mercator (nearest neighbour), coloured on NOAA's reflectivity scale; ...",
  "bounds": [-39.54, 31.74, 57.81, 73.93],
  "size": [2048, 1655],
  "updated": "2026-12-06T17:43:41Z",
  "frames": [{ "time": "2026-12-06T17:30:00Z", "file": "20261206T1730Z.png" }]
}
```

`bounds` is `[west, south, east, north]` in degrees of the whole image (Web Mercator).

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
| R2 writes (Class A: put, list) | about 26,000 (8,640 frames x 2 puts + 8,640 lists, at most) | 1,000,000 |
| R2 reads by this job (Class B) | about 8,600 manifest reads | 10,000,000 |
| R2 storage | under 20 MB (24 frames) | 10 GB |
| R2 deletes, egress | free | - |

Reads by the website count as Class B operations too (one per manifest or image request that
reaches R2), shared with the 10 million free per month.

## Run locally

```
pip install -r requirements.txt
python test_convert.py                          # offline check on a synthetic composite
python opera_to_r2.py --out-dir out             # real download, writes to ./out instead of R2
python opera_to_r2.py --out-dir out --file x.h5 # convert a local ODIM file
```
