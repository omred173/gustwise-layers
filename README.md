# GustWise weather layers

This public repository contains the weather-layer processing pipeline, its CI workflow, and an assets-only Cloudflare Worker configuration. GustWise publishes the generated forecast assets separately from the source code.

The build starts when the `ncep_gfs013` and `ncep_gfs025` metadata from Open-Meteo both report the same completed run. It downloads each selected forecast frame, bilinearly regrids the six fields, quantises them to two 8-bit RGB products, and packs the time series into lossless WebP tile atlases. The default GFS build covers forecast hours 1 through 48, yielding 48 hourly frames in a 7 × 7 atlas. Accumulated precipitation is unavailable at the run reference time. The model registry includes a disabled ECMWF IFS 0.25 entry. ICON is planned.

## Asset URLs

Paths are relative to the published assets origin. Run IDs use `YYYYMMDDHH` in UTC.

| Path | Contents |
| --- | --- |
| `/v1/manifest.json` | Published runs, newest first, with links to their indexes |
| `/v1/scales.json` | Layer decoders, display units, palettes, opacity, and legend ticks |
| `/v1/gfs/<runId>/index.json` | Valid times, atlas dimensions, grid definition, channel encodings, and tile sizes |
| `/v1/gfs/<runId>/<product>/<tx>_<ty>.webp` | One atlas for all frames at the given tile and product |

Each tile spans 45° by 45° and contains 181 × 181 nodes at 0.25° spacing, including both edges. Tile `tx` runs east from 0 to 7 and `ty` runs south from 0 to 3. The northwest node is at latitude `90 - 45 × ty` and longitude `-180 + 45 × tx`. Adjacent tiles carry identical shared-edge nodes, including across ±180° longitude.

## Reading the atlases

1. Fetch `manifest.json` and choose a run. Fetch the run's `index` path against the assets origin.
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

Tile atlases and run indexes are cached as immutable for one year. The manifest and scales have a five-minute cache lifetime.

## Builds and deployment

Cloudflare Cron triggers `gustwise-layers-cron` every 30 minutes (`20,50 * * * *` UTC). The Worker checks Open-Meteo and the live manifest at `https://gustwise-layers.omerd173.workers.dev`. When both GFS grids report the same completed run and the manifest does not list it, the Worker dispatches the `Weather layers` workflow. Probe failures skip dispatch. A GitHub HTTP 422 response is recorded as a non-fatal skip.

GitHub Actions builds and publishes the layers. Use `workflow_dispatch` for manual runs. The GitHub schedule at 05:50, 11:50, 17:50, and 23:50 UTC is a backup. The build skips a run already listed in the live manifest by default. Use `--rebuild` or the workflow's `rebuild` input to build and republish it under the same run ID. Use `--force` to allow a run more than 18 hours old.

Each deployment replaces the full assets directory. The build carries forward the newest other live run after verifying every file against its index. If verification or download fails, the build publishes the new run alone. The manifest retains up to two runs. `LAYERS_BASE_URL` or `--previous-base` selects the live origin used for this check. `--no-previous` disables live lookups.

The intended deployment uses free GitHub Actions on a public repository and Cloudflare Workers Static Assets on `workers.dev`. It uses no R2 or KV. The workflow deploys when enabled and configured with Cloudflare credentials. If the deployment token is absent, it uploads the built assets as a two-day artifact.

### Deploy the cron Worker

With Cloudflare credentials in the environment, run these commands from the repository root. For `GITHUB_DISPATCH_TOKEN`, use a fine-grained GitHub personal access token limited to `omred173/gustwise-layers` with only **Actions: write**.

```sh
npx wrangler@4.168.0 deploy --config cron/wrangler.jsonc
npx wrangler@4.168.0 secret put GITHUB_DISPATCH_TOKEN --config cron/wrangler.jsonc
```

**Warning:** Running `npx wrangler deploy` from the repository root without `--config` would publish the empty local `public/` tree to the `gustwise-layers` assets Worker and wipe the live tiles.

To roll back the trigger, set `"crons": []` under `triggers` in `cron/wrangler.jsonc` and redeploy the **cron** Worker (`gustwise-layers-cron`) using the deploy command above. Omitting `triggers.crons` leaves the existing schedule in place.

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

Run the tests with `python -m pytest -q` after installing `requirements-dev.txt`. Set `GWL_FIXTURES` to use fixtures outside the repository's `fixtures/` directory. Tests that require these fixtures skip when the directory is absent.

## Attribution / licences

- NOAA Global Forecast System (GFS) is a U.S. government data product with no use restrictions. Use of the data does not imply NOAA endorsement.
- The GFS inputs are provided by Open-Meteo open-data under CC BY 4.0. GustWise modifies them by regridding, quantising, and encoding them into tile atlases. [CC BY 4.0 licence](https://creativecommons.org/licenses/by/4.0/)
- ECMWF IFS data will be attributed to ECMWF under CC BY 4.0 when enabled. DWD ICON data will be attributed to Deutscher Wetterdienst when enabled.

Generated data is published under CC BY 4.0 with the attribution “NOAA GFS via Open-Meteo open-data, processed by GustWise.” The processing code is GPL-2.0-only because it links against `omfiles`. [Code licence](LICENSE)

Forecasts are model guidance, not an official aviation briefing.
