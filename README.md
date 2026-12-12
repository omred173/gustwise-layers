# GustWise weather layers

This public repository contains the weather-layer processing pipeline, its CI workflow, and an assets-only Cloudflare Worker configuration. GustWise publishes the generated forecast assets separately from the source code.

The build starts when the `ncep_gfs013` and `ncep_gfs025` metadata from Open-Meteo both report the same completed run. It downloads each selected forecast frame, bilinearly regrids the six fields, quantises them to two 8-bit RGB products, and packs the time series into lossless WebP tile atlases. The default GFS build covers forecast hours 1 through 48, yielding 48 hourly frames in a 7 × 7 atlas. Accumulated precipitation is unavailable at the run reference time. The model registry includes a disabled ECMWF IFS 0.25 entry. ICON is planned.

## Asset URLs

Paths are relative to the published assets origin. Run IDs use `YYYYMMDDHH` in UTC.

| Path | Contents |
| --- | --- |
| `/v1/manifest.json` | Published runs, newest first, with links to their indexes |
| `/v1/scales.json` | Layer decoders, display units, palettes, opacity, and legend ticks |
| `/v1/gfs/<runId>/<revision>/index.json` | Valid times, atlas dimensions, grid definition, channel encodings, and tile sizes |
| `/v1/gfs/<runId>/<revision>/<product>/<tx>_<ty>.webp` | One atlas for all frames at the given tile and product |

Each tile spans 45° by 45° and contains 181 × 181 nodes at 0.25° spacing, including both edges. Tile `tx` runs east from 0 to 7 and `ty` runs south from 0 to 3. The northwest node is at latitude `90 - 45 × ty` and longitude `-180 + 45 × tx`. Adjacent tiles carry identical shared-edge nodes, including across ±180° longitude.

## Reading the atlases

1. Fetch the schema-1 manifest and choose a run. Its `index` field is always `v1/gfs/<runId>/index.json`. When the run has a `revision`, insert that 16-character lowercase hexadecimal token before `index.json` and require the same revision in the index. Fetch the original path for runs without a revision.
2. Choose the forecast time in `frames` and a product using `scales.json`. Fetch the corresponding tile atlas.
3. For a zero-based frame index `i`, the cell starts at pixel `x = (i % cols) × cell`, `y = floor(i / cols) × cell`. Cells are stored row-major without gaps, with `cols = ceil(sqrt(frame_count))` and `rows = ceil(frame_count / cols)`. When sampling a texture, use the original RGB byte values and keep filtering within the selected cell.
4. Decode the channel bytes, then apply the layer's display palette and opacity rule. Decode the wind vector components before calculating wind speed.

For an encoded channel byte `b`, define `f = b / 255`.

| Product | Channel | Quantity | Decode |
| --- | --- | --- | --- |
| `wind` | R | Eastward wind at 10 m in m/s | `80 × f − 40` |
| `wind` | G | Northward wind at 10 m in m/s | `80 × f − 40` |
| `wind` | B | Wind gust at 10 m in m/s | `51 × f` |
| `wx` | R | Temperature at 2 m in °C | `102 × f − 50` |
| `wx` | G | Precipitation in mm/h | `65^f − 1` |
| `wx` | B | Cloud cover in % | `100 × f` |

Values outside the channel ranges saturate. In `index.json`, channel `min` and `max` describe the range after applying `transform`, so rain uses 0 to 1. `files[product]["tx_ty"]` gives the atlas size in bytes.

The `decode` formulas in `scales.json` take channel bytes `r`, `g`, and `b` and return values in the layer's `unit`. Wind speed and gusts are in knots for display. Palette stops and legend ticks use the same display unit, and `log` marks a logarithmic colour scale. For a suggested unit conversion, calculate `value × factor + offset`.

Opacity uses the ordered `[value, opacity]` pairs in `alpha.points`. Transform the decoded value and each point's value with `alpha.axis`, then interpolate linearly on that axis. `linear` uses the values directly. Rain uses the `log2(1+v)` axis. Clamp below and above the endpoints to the corresponding endpoint opacity. When `alpha.below_first` is present, use that opacity for values strictly below the first point.

Fetch atlases relative to the index's directory. Tile atlases and run indexes are cached as immutable for one year. The manifest and scales have a five-minute cache lifetime. Clients need revision support to load tiles for newly built runs.

## US observed rain radar

The radar build uses NOAA MRMS `MergedReflectivityQCComposite` GRIB2 observations from the anonymous [NOAA NODD bucket](https://registry.opendata.aws/noaa-mrms-pds/). The object prefix is `CONUS/MergedReflectivityQCComposite_00.50/YYYYMMDD/`. NOAA also lists the product on its [MRMS HTTP feed](https://mrms.ncep.noaa.gov/2D/MergedReflectivityQCComposite/).

| Path | Contents |
| --- | --- |
| `/v1/radar-us/manifest.json` | Up to two snapshots, newest first, with index paths and exact latest observation times |
| `/v1/radar-us/scales.json` | dBZ stops, display alpha, and channel encoding |
| `/v1/radar-us/<id>/index.json` | `observed` snapshot with `noForecast: true`, timestamps, layout, grid, coverage, encoding, attribution, scale, and atlas byte sizes |
| `/v1/radar-us/<id>/radar/<tx>_<ty>.webp` | Lossless RGB radar atlas for that tile |

The UTC snapshot ID is the latest observation's `YYYYMMDDHHMM`. Its seconds are retained in the index and manifest. Each snapshot samples the earliest available observation within each of the last twelve ten-minute UTC bins, including the current partial bin. Empty bins and unreadable historical frames are omitted from the index and have no atlas cell. Use the actual timestamps to place cells on a timeline. An unreadable latest selected frame aborts the build before publication. A newer source file in the same previously published bin does not create another snapshot.

The coverage bbox is 130°W–60°W and 20°N–55°N, aligned to the NOAA CONUS grid. The seven-by-four matrix is indexed east and south from 130°W, 55°N. Each 10° tile has 501 × 501 inclusive nodes at 0.02°. Padding south of 20° has no coverage. Nearest-neighbour sampling from the native 0.01° grid preserves the coverage boundary and avoids mixing sentinel values with valid echoes. This trades spatial detail for smaller build and download costs. A full twelve-frame atlas has four columns and three rows, or 2004 × 1503 pixels.

Check G before decoding R. G=0 means no coverage and G=255 means coverage. Inside coverage, R=0 is no echo or a return removed by quality control. A measured echo uses R=1–255 and decodes as `110 × R / 255 − 30` dBZ with saturation at the ends. B is unused. The product-specific NOAA flags are −999 for no coverage and −99 for missing return inside coverage. Rendering keeps both conditions transparent, plus reflectivity below the first dBZ stop. The scales give the palette and display opacity. [NOAA operational GRIB2 tables](https://www.nssl.noaa.gov/projects/mrms/operational/tables.php), [MRMS observation guide](https://vlab.noaa.gov/documents/96675/0/MRMS_ALL.pdf/e410f6ce-7833-b434-e342-fec3a577c35f?t=1696004704287#page=13)

Radar metadata at the two unversioned URLs uses a three-minute cache lifetime. The existing immutable index and WebP header rules match the radar URLs because [Workers `_headers` placeholders](https://developers.cloudflare.com/workers/static-assets/headers/#placeholders) consume one slash-delimited segment per name.

```sh
python -m pip install -r requirements-dev.txt -r requirements-radar.txt
python -m gwlayers build-radar-us --out public
python -m pytest -q tests/test_radar_us.py
```

The command writes only `public/v1/radar-us/` and checks the published radar manifest for retention. Use `--previous-base` to override the origin or `--no-previous` to skip that network lookup. For an offline replay, use `--source-root ./fixtures/radar --at 2024-12-01T00:01:00Z` with timestamped MRMS `.grib2.gz` files anywhere under that directory. A local replay retains the prior local snapshot automatically and uses HTTP only if `--previous-base` is supplied.

## Europe observed rain radar

`build-radar-eu` uses EUMETNET OPERA CIRRUS maximum reflectivity (`DBZH`, dBZ). It samples the earliest available five-minute observation in each of the last twelve ten-minute UTC bins. It uses ODIM HDF5, `h5py` for reading, and `pyproj` to sample the native 1 km Lambert azimuthal equal-area grid onto the same 10° tiles and 0.02° inclusive nodes as US radar. The OPERA composite polygon defines the domain. `G=0` denotes no coverage, including outside the polygon. Covered `undetect` samples have `G=255, R=0`.

The sibling `/v1/radar-eu/` tree uses the same manifest, scales, 12-digit snapshot IDs, and tile atlas layout as `/v1/radar-us/`. Its index identifies `radar-eu` and `OPERA-CIRRUS-DBZH`, includes the OPERA coverage polygon, and carries the EUMETNET attribution. Europe unversioned metadata has a three-minute cache lifetime.

The builder looks for official `DBZH.h5` objects on the anonymous primary CloudFerro bucket, then uses the ECMWF backup bucket when the primary listing fails, is empty, or a frame is missing. It can discover links through the primary Open Radar Data (ORD) API and its backup as a further fallback. Use the optional environment variable and GitHub Actions secret **`METEOGATE_API_KEY`** only with a free key from the official MeteoGate Developer Portal. The key is used for API discovery. The S3 path is anonymous. [ORD discovery and backup endpoints](https://eumetnet.github.io/openradardata-documentation/2-ORD-API-discovering-and-accessing-data/), [MeteoGate access documentation](https://eumetnet.github.io/meteogate-documentation/2-discovering-and-accessing-data/), [MeteoGate FAQ](https://meteogate.eu/faq/)

```sh
python -m pip install -r requirements-dev.txt -r requirements-radar-eu.txt
python -m gwlayers build-radar-eu --out public
python -m pytest -q tests/test_radar_eu.py
```

For a local replay, use `--source-root ./fixtures/radar-eu --at 2026-12-01T07:35:00Z --no-previous` with timestamped `OPERA@YYYYMMDDTHHMM@0@DBZH.h5` files. The CLI also supports `--previous-base`, `--workers`, and `--webp-method` as for US radar.

### Radar workflows and cadence

`radar-us.yml` and `radar-eu.yml` run by manual dispatch in separate concurrency groups. They produce artifacts for their own published tree. A later-approved trigger should publish both regions incrementally on a **20-minute grid**. Each snapshot keeps the twelve ten-minute slots, reusing frames found in the prior snapshot where possible and re-encoding atlases for the new slots. The probe can check more often outside Actions. Compare the newest source bin against the first `snapshots` entry for each region and dispatch at most once per 20-minute slot when a new bin exists. Deduplicate while a dispatch is pending. At most 2,160 publish slots occur in a 30-day month. The existing GFS probe and its `20,50 * * * *` schedule remain independent.

### Compose a complete local assets directory

The assets Worker replaces the complete `public/` directory on deployment. Once radar publishes alongside GFS, the **only intended publish input** is the validated output of `compose`. Keep each build in a separate output directory and finish all builds before composing. The GFS builder replaces its output's whole `v1/` directory.

For a first radar publication, read GFS from the live assets origin and overlay both radar build outputs. Run from the checkout with the tracked `public/_headers` and `public/index.html` in place.

```sh
python -m gwlayers build-radar-us --out /tmp/gwl-radar-us
python -m gwlayers build-radar-eu --out /tmp/gwl-radar-eu
python -m gwlayers compose --out public \
  --live-base https://gustwise-layers.omerd173.workers.dev \
  --from-dir /tmp/gwl-radar-us --from-dir /tmp/gwl-radar-eu
```

For offline composition, supply complete build outputs or downloaded artifacts as assets roots containing `v1/`.

```sh
python -m gwlayers compose --out public \
  --from-dir /tmp/gwl-gfs --from-dir /tmp/gwl-radar-us --from-dir /tmp/gwl-radar-eu
```

Each locally supplied tree overlays the matching live tree as a unit. When inputs overlap, the last `--from-dir` wins for the whole tree. For trees absent from all local inputs, `--live-base` supplies the manifest and scales, retained indexes, and every atlas they reference. GFS uses `v1/manifest.json` and `v1/scales.json` alongside `v1/gfs/`. Composition validates all three trees, verifies atlas sizes and lossless WebP layout, and replaces `public/v1` only after every check succeeds. Existing files outside `v1/` stay in place. The command runs locally and performs no publication or cron changes.

## Builds and deployment

`layers.yml` ("Weather layers") is the only publisher. Every run builds whatever is new (GFS, US radar, Europe radar), then runs `gwlayers compose --live-base` so trees that were not rebuilt are carried over from the live origin, and deploys the complete assets directory. A GFS-only run therefore keeps radar and a radar-only run keeps GFS. A build that fails does not block the others; the run still ends red so the failure is visible. `scripts/verify_deploy.py` checks the live manifests, indexes and tile sizes after each deploy.

The Cloudflare Worker `gustwise-layers-cron` is the primary trigger. Worker observability is enabled at full sampling. Each scheduled GFS tick logs its action, reason, run ID, and manifest age and status.

- The GFS probe runs at `20,50 * * * *` UTC. It dispatches for a completed run shared by both grids and absent from the live manifest. If the publisher is queued or running, the probe skips and checks again on the next tick.
- The radar tick runs at `5,25,45 * * * *` UTC. It skips when both radar manifests were published within 12 minutes or a publisher run is queued or running, otherwise it dispatches with `gfs=false radar=true`. The build steps themselves skip a bin that is already live.
- `POST /run` and `POST /run-radar` (Bearer `GITHUB_DISPATCH_TOKEN`) run the two probes on demand.
- Public `GET /gfs-status` returns uncached JSON with HTTP 200. `manifestUpdated`, `ageHours`, and `newestRun` describe the live manifest. `source` reports the shared reference and run ID when available, the completion flag and reference for each Open-Meteo grid, and the source state (`complete`, `incomplete`, `mismatch`, or `error`). `reason` gives the machine-readable diagnosis, and `thresholds` lists the age limits. Read `status` and `ok` for alerting. The manifest is `fresh` below 7.5 hours, `aging` from 7.5 through 10 hours, `stale` above 10 hours, and `unknown` when unreadable. `ok` is false for `stale` and `unknown`. The displayed age is rounded to one decimal.

`upstream-incomplete` means at least one grid has yet to report a completed run with a usable reference. Check `source.grids` to see which grid is behind. An upstream Open-Meteo stall that prevents `ncep_gfs013` and `ncep_gfs025` from completing the same run cannot be healed by re-dispatching. The previous run stays live until a matching completed run can be published. The probe logs an error if the grids lack a matching completed run and the manifest is at least 7.5 hours old.

GitHub Actions runs a best-effort backup every hour at `:35` UTC. GitHub can delay or drop these runs. Manual `workflow_dispatch` accepts `gfs`, `radar`, `force`, `rebuild`, and `deploy`. Use `rebuild` (or `--rebuild`) to republish a GFS run already listed in the live manifest. The revision is derived from the index metadata and WebP bytes, so a repair with different content gets a new immutable path. Use `force` to allow a run more than 18 hours old.

The GFS build carries forward the newest other live run after verifying every file against its index; if verification or download fails, the build publishes the new run alone. The manifest retains up to two runs. `LAYERS_BASE_URL` or `--previous-base` selects the live origin used for this check. `--no-previous` disables live lookups.

Hosting is GitHub Actions on a public repository and Cloudflare Workers Static Assets on `workers.dev`. It uses no R2 or KV. Without Cloudflare credentials the composed assets are uploaded as a two-day artifact.

## Local build

Use Python 3.13 to match the workflow.

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python -m gwlayers build --model gfs --out public
```

Use `--hours` to change the horizon, `--workers` to control parallelism, or `--webp-method` to change the encoder effort. The default encoder method is 6. `--run YYYYMMDDHH` requires that both `latest.json` files advertise that completed run, including when reading a local mirror.

For an offline build, point `--source-root` at a mirror containing `data_spatial/`. `--frames` takes explicit ISO valid times with UTC offsets, separated by commas or spaces. All selected times must appear in both metadata files and fall at least one hour after the GFS run reference time. With `--frames`, the inclusive `--hours` window starts at the earliest selected time. This example selects the two fixture frames and writes generated assets outside the repository.

```sh
python -m gwlayers build \
  --model gfs --out /tmp/gwl-out --hours 1 \
  --source-root ./fixtures --no-previous --force \
  --frames 2026-11-25T12:00:00Z,2026-11-25T13:00:00Z
```

For the full suite, install `requirements-dev.txt`, `requirements-radar.txt`, and `requirements-radar-eu.txt`, then run `python -m pytest -q`. Set `GWL_FIXTURES` to use fixtures outside the repository's `fixtures/` directory. Tests that require these fixtures skip when the directory is absent.

## Attribution / licences

- NOAA Global Forecast System (GFS) is a U.S. government data product with no use restrictions. Use of the data does not imply NOAA endorsement.
- The GFS inputs are provided by Open-Meteo open-data under CC BY 4.0. GustWise modifies them by regridding, quantising, and encoding them into tile atlases. [CC BY 4.0 licence](https://creativecommons.org/licenses/by/4.0/)
- ECMWF IFS data will be attributed to ECMWF under CC BY 4.0 when enabled. DWD ICON data will be attributed to Deutscher Wetterdienst when enabled.
- NOAA Multi-Radar/Multi-Sensor (MRMS) data via NODD, processed by GustWise. Use of NOAA data does not imply NOAA endorsement. [NOAA NODD terms](https://registry.opendata.aws/noaa-mrms-pds/)
- EUMETNET OPERA maximum-reflectivity composite (CIRRUS) via the Open Radar Data API / MeteoGate, regridded and encoded by GustWise under CC BY 4.0. Data reuse does not imply EUMETNET or MeteoGate endorsement. [ORD data policy](https://eumetnet.github.io/openradardata-documentation/1-ORD-API-overview/#data-policy), [CC BY 4.0 licence](https://creativecommons.org/licenses/by/4.0/)

Generated GFS data is published under CC BY 4.0 with the attribution “NOAA GFS via Open-Meteo open-data, processed by GustWise.” The processing code is GPL-2.0-only because it links against `omfiles`. [Code licence](LICENSE)

Forecasts are model guidance, not an official aviation briefing.
