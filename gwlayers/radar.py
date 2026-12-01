"""Build observed radar sibling trees without modifying forecast assets."""

import json
import logging
import math
import shutil
import time
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from fcntl import LOCK_EX, flock
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import requests
from PIL import Image

from .encoding import quantise
from .grid import MAX_ATLAS_SIDE, pack_atlas
from .radar_source import (
    FRAME_COUNT, NO_COVERAGE, NO_ECHO, PRODUCT, STEP_MINUTES, bin_start,
    read_reflectivity, select_observations, window_start,
)
from .retention import TIMEOUT, _asset_url, _download_tile
from .source import BuildError, iso_time, parse_time


LOG = logging.getLogger(__name__)
MODEL = "radar-us"
KIND = "observed"
SCHEMA = 1
RETENTION = 2
COVERAGE = {"west": -130, "south": 20, "east": -60, "north": 55}
RES = .02
TILE_DEG = 10
INTERVALS = round(TILE_DEG / RES)
CELL = INTERVALS + 1
MIN_DBZ, MAX_DBZ = -30, 80
CHANNELS = {
    "r": {"unit": "dBZ", "min": MIN_DBZ, "max": MAX_DBZ, "transform": "linear", "no_echo": 0},
    "g": {"covered": 255, "no_coverage": 0},
    "b": {"unused": True},
}
ATTRIBUTION = {
    "short": "NOAA MRMS",
    "text": "NOAA Multi-Radar/Multi-Sensor (MRMS) data via NODD, processed by GustWise. Use of NOAA data does not imply NOAA endorsement.",
    "license": "NOAA Open Data Dissemination (NODD)",
    "license_url": "https://registry.opendata.aws/noaa-mrms-pds/",
}
SCALE = {
    "unit": "dBZ",
    "stops": [[10, "#5696d5"], [20, "#259c51"], [30, "#77c943"], [40, "#f1db40"],
              [50, "#f48a31"], [60, "#e23933"], [70, "#c930b0"], [80, "#f5e5ff"]],
    "ticks": [10, 30, 50, 70],
    "alpha": {"below_first": 0, "opacity": .75},
}


@dataclass(frozen=True)
class RadarSpec:
    model: str
    product: str
    coverage: dict
    attribution: dict

    @property
    def relative(self):
        return f"v1/{self.model}"

    @cached_property
    def grid(self):
        return {
            "res": RES, "tile_deg": TILE_DEG, "origin": "NW", "node_inclusive": True,
            "west": self.coverage["west"], "north": self.coverage["north"],
        }

    @property
    def tiles_x(self):
        return math.ceil((self.coverage["east"] - self.coverage["west"]) / TILE_DEG)

    @property
    def tiles_y(self):
        return math.ceil((self.coverage["north"] - self.coverage["south"]) / TILE_DEG)

    @cached_property
    def tiles(self):
        return {f"{tx}_{ty}": (tx, ty) for ty in range(self.tiles_y) for tx in range(self.tiles_x)}


US_SPEC = RadarSpec(MODEL, PRODUCT, COVERAGE, ATTRIBUTION)
GRID = US_SPEC.grid
TILES_X, TILES_Y = US_SPEC.tiles_x, US_SPEC.tiles_y
TILES = US_SPEC.tiles


def encode_reflectivity(values):
    covered = np.isfinite(values) & (values >= NO_ECHO)
    echo = covered & (values != NO_ECHO)
    rgb = np.zeros((*values.shape, 3), dtype=np.uint8)
    rgb[..., 0][echo] = np.maximum(1, quantise(values[echo], MIN_DBZ, MAX_DBZ))
    rgb[..., 1][covered] = 255
    return rgb


def regrid_reflectivity(values, west, north, dx, dy):
    """Sample nearest source pixel centres so sentinel values never blend into dBZ."""
    ny, nx = values.shape
    if (
        (ny, nx) != (3500, 7000) or not math.isclose(dx, .01) or not math.isclose(dy, .01)
        or abs(west - (COVERAGE["west"] + .005)) > .005001
        or abs(north - (COVERAGE["north"] - .005)) > .005001
    ):
        raise BuildError("Unexpected MRMS CONUS grid")

    lon = GRID["west"] + np.arange(TILES_X * INTERVALS + 1) * GRID["res"]
    lat = GRID["north"] - np.arange(TILES_Y * INTERVALS + 1) * GRID["res"]
    x = (lon - west) / dx
    y = (north - lat) / dy
    ix = np.clip(np.floor(x + .5000001).astype(int), 0, nx - 1)
    iy = np.clip(np.floor(y + .5000001).astype(int), 0, ny - 1)
    sampled = values[iy[:, None], ix]
    sampled[(y < -.500001) | (y > ny - .499999), :] = NO_COVERAGE
    sampled[:, (x < -.500001) | (x > nx - .499999)] = NO_COVERAGE
    sampled[lat < COVERAGE["south"], :] = NO_COVERAGE
    return sampled


def radar_atlas_layout(count):
    if not 1 <= count <= FRAME_COUNT:
        raise ValueError("An observed radar atlas needs 1 to 12 frames")
    cols = math.isqrt(count - 1) + 1
    rows = math.ceil(count / cols)
    assert max(cols, rows) * CELL <= MAX_ATLAS_SIDE, "Radar atlas exceeds 4096 pixels per side"
    return {"cols": cols, "rows": rows, "cell": CELL}


def _prepare_frame(observation, target):
    start = time.perf_counter()
    rgb = encode_reflectivity(regrid_reflectivity(*read_reflectivity(observation)))
    np.save(target, rgb)
    return time.perf_counter() - start


def _write_atlas(inputs, tx, ty, layout, target, method, previous_path, previous_layout):
    x, y = tx * INTERVALS, ty * INTERVALS

    if previous_path is not None:
        with Image.open(previous_path) as image:
            previous_cols = previous_layout["cols"]
            if image.format != "WEBP" or image.mode != "RGB" or image.size != (
                previous_cols * CELL, previous_layout["rows"] * CELL,
            ):
                raise BuildError(f"Invalid retained radar atlas {previous_path.name}")
            previous = np.asarray(image)

    def frames():
        for item in inputs:
            if isinstance(item, Path):
                yield np.load(item, mmap_mode="r")[y:y + CELL, x:x + CELL]
            else:
                row, col = divmod(item, previous_cols)
                top, left = row * CELL, col * CELL
                yield previous[top:top + CELL, left:left + CELL]

    Image.fromarray(pack_atlas(frames(), layout)).save(target, format="WEBP", lossless=True, method=method)
    return target.stat().st_size


def _build_frames(observations, workspace, workers, prepare_frame):
    paths = {item: workspace / f"{item.time:%Y%m%d%H%M}.npy" for item in observations}
    timings = {}
    # Some ecCodes builds have no thread-safety support. Isolate parallel decoders.
    pool_type = ProcessPoolExecutor if workers > 1 else ThreadPoolExecutor
    with pool_type(max_workers=workers) as pool:
        jobs = {pool.submit(prepare_frame, item, path): item for item, path in paths.items()}
        for job in as_completed(jobs):
            item = jobs[job]
            try:
                timings[iso_time(item.time)] = job.result()
            except BuildError as error:
                if item == observations[-1]:
                    for pending in jobs:
                        pending.cancel()
                    raise BuildError(f"Latest radar frame is unreadable ({iso_time(item.time)}). {error}") from error
                LOG.warning("Leaving a radar gap at %s (%s)", iso_time(item.time), error)
                del paths[item]
    return {item.time: path for item, path in paths.items()}, dict(sorted(timings.items()))


def _write_atlases(spec, inputs, layout, snapshot, workers, method, previous, previous_layout):
    directory = snapshot / "radar"
    directory.mkdir(parents=True)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = {
            key: pool.submit(
                _write_atlas, inputs, tx, ty, layout, directory / f"{key}.webp", method,
                previous / "radar" / f"{key}.webp" if previous is not None else None, previous_layout,
            )
            for key, (tx, ty) in spec.tiles.items()
        }
        return {key: job.result() for key, job in jobs.items()}


def _json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _snapshot_record(frames, spec=US_SPEC):
    snapshot_id = frames[-1].strftime("%Y%m%d%H%M")
    return {
        "id": snapshot_id, "latest": iso_time(frames[-1]), "frames_first": iso_time(frames[0]),
        "frame_count": len(frames), "index": f"{spec.relative}/{snapshot_id}/index.json",
    }


def _previous_snapshots(manifest, spec=US_SPEC):
    if (
        not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA
        or manifest.get("model") != spec.model or manifest.get("kind") != KIND
        or not isinstance(manifest.get("snapshots"), list)
        or not 1 <= len(manifest["snapshots"]) <= RETENTION
    ):
        raise BuildError("Invalid previous radar manifest")
    records = manifest["snapshots"]
    for record in records:
        try:
            first, latest = (parse_time(record[key]) for key in ("frames_first", "latest"))
            snapshot_id = latest.strftime("%Y%m%d%H%M")
            if not (
                record["id"] == snapshot_id and record["index"] == f"{spec.relative}/{snapshot_id}/index.json"
                and type(record["frame_count"]) is int and 1 <= record["frame_count"] <= FRAME_COUNT
                and timedelta(0) <= bin_start(latest) - bin_start(first) < timedelta(minutes=STEP_MINUTES * FRAME_COUNT)
            ):
                raise ValueError("Invalid snapshot record")
        except (KeyError, TypeError, ValueError) as error:
            raise BuildError("Invalid previous radar snapshot record") from error
    return records


def _download_previous_manifest(base, spec):
    if base is None:
        return []
    try:
        response = requests.get(_asset_url(base, f"{spec.relative}/manifest.json"), timeout=TIMEOUT,
                                params={"build": time.time_ns()})
        if response.status_code == 404:
            return []
        response.raise_for_status()
        return _previous_snapshots(response.json(), spec)
    except (requests.RequestException, ValueError) as error:
        raise BuildError(f"Cannot load previous radar manifest ({error})") from error


def _retained_index(index, record, spec=US_SPEC):
    try:
        frames = [parse_time(frame) for frame in index["frames"]]
        tiles = index["files"]["radar"]
        bins = [bin_start(frame) for frame in frames]
        if not (
            index["model"] == spec.model and index["kind"] == KIND and index["noForecast"] is True
            and index["product"] == spec.product and index["grid"] == spec.grid and index["coverage"] == spec.coverage
            and index["channels"] == CHANNELS
            and index["atlas"] == radar_atlas_layout(len(frames))
            and _snapshot_record(frames, spec) == record and sorted(set(bins)) == bins
            and isinstance(tiles, dict) and tiles.keys() == spec.tiles.keys()
            and all(type(size) is int and size > 0 for size in tiles.values())
        ):
            raise ValueError("Mismatched index")
        return tiles
    except (KeyError, TypeError, ValueError) as error:
        raise BuildError(f"Invalid retained radar index {record['id']}") from error


def _retain_previous(record, local, remote, staging, spec):
    snapshot_id = record["id"]
    existing = local / snapshot_id
    try:
        if existing.is_dir():
            index = json.loads((existing / "index.json").read_bytes())
            tiles = _retained_index(index, record, spec)
            if not all((existing / "radar" / f"{key}.webp").stat().st_size == size for key, size in tiles.items()):
                raise ValueError("Unexpected local atlas size")
            return existing, index

        if remote is None:
            raise ValueError("Local snapshot assets are missing")
        with requests.Session() as http:
            index_url = _asset_url(remote, record["index"])
            response = http.get(index_url, timeout=TIMEOUT)
            response.raise_for_status()
            index = response.json()
            tiles = _retained_index(index, record, spec)
            snapshot = staging / snapshot_id
            (snapshot / "radar").mkdir(parents=True)
            (snapshot / "index.json").write_bytes(response.content)
            for key, size in tiles.items():
                path = f"radar/{key}.webp"
                _download_tile(http, _asset_url(remote, f"{spec.relative}/{snapshot_id}/{path}"), snapshot / path, size)
            return snapshot, index
    except (OSError, ValueError, requests.RequestException) as error:
        raise BuildError(f"Cannot retain radar snapshot {snapshot_id} ({error})") from error


def _publish(staging, target, records):
    target.mkdir(parents=True, exist_ok=True)
    for record in records:
        snapshot_id = record["id"]
        source = staging / snapshot_id
        if source.exists():
            destination = target / snapshot_id
            # A previous interrupted build may have installed this unlisted snapshot.
            if destination.exists():
                shutil.rmtree(destination)
            source.rename(destination)
    (staging / "scales.json").replace(target / "scales.json")
    (staging / "manifest.json").replace(target / "manifest.json")
    retained = {record["id"] for record in records}
    for path in target.iterdir():
        if path.is_dir() and len(path.name) == 12 and path.name.isascii() and path.name.isdecimal() and path.name not in retained:
            shutil.rmtree(path, ignore_errors=True)


def build_radar(args):
    return _build_radar(args, US_SPEC, select_observations, _prepare_frame)


def _reusable_frames(index, observations, at):
    """Reuse lossless cells already encoded in the earliest observed slot candidate."""
    discovered = {bin_start(item.time): item.time for item in observations}
    start = window_start(at)
    latest_bin = bin_start(observations[-1].time)
    reused = {}
    for cell, stamp in enumerate(index["frames"]):
        frame = parse_time(stamp)
        slot = bin_start(frame)
        if start <= slot < latest_bin and frame <= discovered.get(slot, frame):
            reused[frame] = cell
    return reused


def _build_radar(args, spec, select, prepare_frame):
    start = time.perf_counter()
    now = datetime.now(UTC)
    if args.at and args.at > now:
        raise BuildError("The radar selection time must be in the past")
    at = args.at or now
    observations = select(at, args.source_root)
    if not observations:
        raise BuildError(f"No observed {spec.product} frames found in the last 120 minutes")
    latest = observations[-1].time
    snapshot_id = latest.strftime("%Y%m%d%H%M")
    target = args.out / spec.relative
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with (args.out.parent / f".gwlayers-radar-{args.out.name}.lock").open("a") as lock:
        flock(lock, LOCK_EX)
        local_manifest = target / "manifest.json"
        local = _previous_snapshots(json.loads(local_manifest.read_bytes()), spec) if local_manifest.is_file() else []
        remote = _download_previous_manifest(args.previous_base, spec)
        previous = max([*local, *remote], key=lambda record: record["id"], default=None)
        if previous and bin_start(parse_time(previous["latest"])) >= bin_start(latest):
            LOG.info("Radar bin %s is already published", iso_time(bin_start(latest)))
            return snapshot_id, None

        with TemporaryDirectory(prefix=".gwlayers-radar-", dir=args.out.parent) as temporary:
            workspace = Path(temporary)
            staging = workspace / spec.model
            snapshot = staging / snapshot_id
            retained_path, retained_layout, reused = None, None, {}
            if previous:
                retained_path, retained_index = _retain_previous(previous, target, args.previous_base, staging, spec)
                reused = _reusable_frames(retained_index, observations, at)
                retained_layout = retained_index["atlas"]
            reused_bins = {bin_start(frame) for frame in reused}
            new_observations = [item for item in observations if bin_start(item.time) not in reused_bins]
            phase_start = time.perf_counter()
            paths, frame_timings = _build_frames(new_observations, workspace, args.workers, prepare_frame)
            frames_wall = time.perf_counter() - phase_start
            inputs = dict(sorted({**reused, **paths}.items()))
            frames = list(inputs)
            layout = radar_atlas_layout(len(frames))
            phase_start = time.perf_counter()
            files = _write_atlases(
                spec, inputs.values(), layout, snapshot, args.workers, args.webp_method,
                retained_path if reused else None, retained_layout,
            )
            atlases_wall = time.perf_counter() - phase_start
            created = iso_time(datetime.now(UTC))
            _json(snapshot / "index.json", {
                "model": spec.model, "kind": KIND, "product": spec.product, "noForecast": True,
                "frames": [iso_time(frame) for frame in frames], "atlas": layout, "grid": spec.grid,
                "coverage": spec.coverage, "attribution": spec.attribution, "created": created,
                "files": {"radar": files}, "channels": CHANNELS, "scale": SCALE,
            })
            records = [_snapshot_record(frames, spec)]
            if previous:
                records.append(previous)

            _json(staging / "scales.json", {
                **SCALE, "channels": CHANNELS, "decode": "110 * r / 255 - 30",
                "coverage": "Mask G=0 is transparent. Covered no echo (G=255 and R=0) is also transparent.",
            })
            _json(staging / "manifest.json", {
                "schema": SCHEMA, "model": spec.model, "kind": KIND, "updated": created,
                "attribution": spec.attribution, "retention": RETENTION, "snapshots": records,
            })
            _publish(staging, target, records)

    return snapshot_id, {
        "frames": frame_timings, "reused_frames": len(reused), "frames_wall": frames_wall, "atlases_wall": atlases_wall,
        "total_wall": time.perf_counter() - start,
    }
