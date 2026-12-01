import json
import logging
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
from omfiles import OmFileReader
from PIL import Image

from .encoding import FIELD_POSITIONS, PRODUCTS, encode, product_metadata
from .grid import GRID, HEIGHT, TILES_X, TILES_Y, WIDTH, atlas_layout, pack_atlas, regrid, tile_nodes
from .models import MODELS, SOURCE
from .retention import already_published, build_manifest, fetch_live_manifest, fetch_previous, run_record, run_revision
from .scales import SCALES
from .source import BuildError, completed_run, get_frame_path, iso_time, read_metadata, select_frames


LOG = logging.getLogger(__name__)
FRAME_SHAPE = (len(PRODUCTS), HEIGHT, WIDTH, 3)


def _prepare_frame(model_name, model, run, frame, source_root, workspace, frame_path):
    started = time.perf_counter()
    with TemporaryDirectory(prefix="om-", dir=workspace) as temporary:
        with ThreadPoolExecutor(max_workers=len(model.grids)) as pool:
            inputs = [
                pool.submit(get_frame_path, grid.name, run, frame, source_root, Path(temporary))
                for grid in model.grids
            ]
        # Each worker writes a separate frame file. Atlas workers later map only the slices they need.
        output = np.lib.format.open_memmap(frame_path, mode="w+", dtype=np.uint8, shape=FRAME_SHAPE)
        for grid, path in zip(model.grids, inputs, strict=True):
            with closing(OmFileReader.from_path(str(path.result()))) as reader:
                for field, variable in grid.fields.items():
                    product, channel = FIELD_POSITIONS[field]
                    try:
                        child = reader.get_child_by_name(variable)
                    except ValueError as error:
                        raise BuildError(
                            f"Cannot read required variable {variable} for {model_name}/{grid.name} "
                            f"frame {iso_time(frame)}: {error}"
                        ) from error
                    with closing(child):
                        values = child.read_array((slice(None), slice(None))).astype(np.float32, copy=False)
                    try:
                        values = regrid(values, grid.latitude_min, grid.latitude_max)
                    except ValueError as error:
                        raise BuildError(
                            f"Cannot regrid required variable {variable} for {model_name}/{grid.name} "
                            f"frame {iso_time(frame)}: {error}"
                        ) from error
                    output[product, :, :, channel] = encode(field, values)
        del output
    return time.perf_counter() - started


def _tile_frames(frame_paths, product_index, tx, ty):
    y, x = tile_nodes(tx, ty)
    for path in frame_paths:
        yield np.load(path, mmap_mode="r")[product_index, y, x]


def _write_atlas(frame_paths, product_index, tx, ty, layout, path, method):
    atlas = pack_atlas(_tile_frames(frame_paths, product_index, tx, ty), layout)
    Image.fromarray(atlas).save(path, format="WEBP", lossless=True, method=method)
    return path.stat().st_size


def _write_json(path, data, *, sort_keys=False):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=sort_keys) + "\n", encoding="utf-8")


def _write_run(workspace, run_dir, model_name, model, run, frames, layout, workers, method, source_root):
    frame_paths = [workspace / f"{i}.npy" for i in range(len(frames))]
    timings = {}
    files = {}
    with ProcessPoolExecutor(max_workers=workers) as pool:
        started = time.perf_counter()
        jobs = {
            pool.submit(_prepare_frame, model_name, model, run, frame, source_root, workspace, path): iso_time(frame)
            for frame, path in zip(frames, frame_paths, strict=True)
        }
        try:
            for job in as_completed(jobs):
                frame = jobs[job]
                timings[frame] = job.result()
                LOG.info("Processed %s in %.2f s", frame, timings[frame])
        except Exception:
            for job in jobs:
                job.cancel()
            raise
        frames_wall = time.perf_counter() - started

        started = time.perf_counter()
        jobs = {}
        for product_index, product in enumerate(PRODUCTS):
            directory = run_dir / product
            directory.mkdir(parents=True)
            files[product] = {}
            for ty in range(TILES_Y):
                for tx in range(TILES_X):
                    key = f"{tx}_{ty}"
                    job = pool.submit(
                        _write_atlas, frame_paths, product_index, tx, ty, layout, directory / f"{key}.webp", method,
                    )
                    jobs[job] = (product, key)
        for job in as_completed(jobs):
            product, key = jobs[job]
            files[product][key] = job.result()
        atlases_wall = time.perf_counter() - started

    return {product: dict(sorted(tiles.items())) for product, tiles in files.items()}, {
        "frames": dict(sorted(timings.items())), "frames_wall": frames_wall, "atlases_wall": atlases_wall,
    }


def _publish_version(staged, target, backup):
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if target.exists():
            target.rename(backup)
        staged.rename(target)
    except BaseException:
        if backup.exists() and not target.exists():
            backup.rename(target)
        raise


def _check_freshness(run, now, force):
    if not force and now - run > timedelta(hours=18):
        raise BuildError(f"Run {run:%Y%m%d%H} is more than 18 hours old. Use --force to build it.")


def build(args):
    started = time.perf_counter()
    model = MODELS[args.model]
    if not model.enabled:
        raise BuildError(f"Model {args.model} is disabled")
    with ThreadPoolExecutor(max_workers=len(model.grids)) as pool:
        metadata = list(pool.map(read_metadata, model.grids, [args.source_root] * len(model.grids)))
    run = completed_run(metadata)
    if run is None:
        if args.run:
            raise BuildError("The requested run is not confirmed complete by all sources")
        LOG.info("Waiting for matching completed run metadata from all sources")
        return None, None
    run_id = run.strftime("%Y%m%d%H")
    if args.run and args.run != run_id:
        raise BuildError(f"Requested {args.run}, but the sources advertise completed run {run_id}")

    previous_base = None if args.no_previous else args.previous_base
    live_manifest = fetch_live_manifest(previous_base)
    if not args.rebuild and already_published(live_manifest, args.model, run_id):
        LOG.info("Run %s is already live", run_id)
        return run_id, None
    _check_freshness(run, datetime.now(UTC), args.force)

    frames = select_frames(model, metadata, run, args.hours, args.frames)
    layout = atlas_layout(len(frames))
    frame_times = [iso_time(frame) for frame in frames]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".gwlayers-", dir=args.out.parent) as temporary:
        workspace = Path(temporary)
        staged = workspace / "v1"
        atlas_dir = workspace / "atlases"
        files, timings = _write_run(
            workspace, atlas_dir, args.model, model, run, frames, layout, args.workers, args.webp_method, args.source_root,
        )
        previous_run = fetch_previous(previous_base, live_manifest, args.model, run_id, staged)
        now = datetime.now(UTC)
        _check_freshness(run, now, args.force)
        created = iso_time(now)
        index = {
            "model": args.model,
            "run": iso_time(run),
            "frames": frame_times,
            "atlas": layout,
            "grid": GRID,
            "products": product_metadata(model),
            "files": files,
            "source": {"url": SOURCE, "models": [grid.name for grid in model.grids]},
            "attribution": model.attribution,
            "created": created,
        }
        revision = run_revision(atlas_dir, index)
        _write_json(atlas_dir / "index.json", {**index, "revision": revision}, sort_keys=True)
        new_run = run_record(args.model, run_id, iso_time(run), frame_times, revision)
        run_dir = staged / args.model / run_id
        run_dir.mkdir(parents=True)
        atlas_dir.rename(run_dir / revision)
        _write_json(staged / "scales.json", SCALES)
        _write_json(staged / "manifest.json", build_manifest(args.model, new_run, previous_run, updated=created))
        _publish_version(staged, args.out / "v1", workspace / "previous-v1")

    timings["total_wall"] = time.perf_counter() - started
    return run_id, timings
