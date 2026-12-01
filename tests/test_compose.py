import io
import json
import sys
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import numpy as np
import pytest
from omfiles import OmFileWriter
from PIL import Image

from gwlayers.__main__ import main
from gwlayers import compose, radar, retention
from gwlayers.encoding import product_metadata
from gwlayers.grid import GRID, TILES_X, TILES_Y, atlas_layout
from gwlayers.models import MODELS
from gwlayers.radar_eu import SPEC as EU_SPEC
from gwlayers.scales import SCALES
from gwlayers.source import frame_relative_path, iso_time
from test_retention import BASE, FakeHTTP


@lru_cache
def blank_atlas(cols, rows, cell):
    stream = io.BytesIO()
    Image.new("RGB", (cols * cell, rows * cell)).save(stream, format="WEBP", lossless=True)
    return stream.getvalue()


def metadata(value):
    return json.dumps(value).encode() + b"\n"


def snapshot_assets(index, record, tile):
    directory = record["index"].removesuffix("/index.json")
    return {
        record["index"]: metadata(index),
        **{f"{directory}/{product}/{coordinate}.webp": tile
           for product, tiles in index["files"].items() for coordinate in tiles},
    }


def gfs_assets():
    run = "2026-12-01T00:00:00Z"
    frames = ["2026-12-01T01:00:00Z"]
    record = retention.run_record("gfs", "2026120100", run, frames)
    layout = atlas_layout(len(frames))
    tile = blank_atlas(**layout)
    products = product_metadata(MODELS["gfs"])
    index = {
        "model": "gfs", "run": run, "frames": frames, "atlas": layout, "grid": GRID, "products": products,
        "files": {product: {f"{x}_{y}": len(tile) for x in range(TILES_X) for y in range(TILES_Y)} for product in products},
    }
    return {
        "v1/manifest.json": metadata(retention.build_manifest("gfs", record, None, updated=run)),
        "v1/scales.json": metadata(SCALES),
        **snapshot_assets(index, record, tile),
    }


def radar_assets(spec, minute=10, previous=False):
    updated = f"2026-12-01T00:{minute:02d}:00Z"
    records, assets = [], {}
    for frame_minute in [minute, minute - 10] if previous else [minute]:
        frame = datetime(2026, 12, 1, 0, frame_minute, tzinfo=UTC)
        frame_iso = f"2026-12-01T00:{frame_minute:02d}:00Z"
        record = radar._snapshot_record([frame], spec)
        records.append(record)
        layout = radar.radar_atlas_layout(1)
        tile = blank_atlas(**layout)
        index = {
            "model": spec.model, "kind": "observed", "noForecast": True, "product": spec.product,
            "frames": [frame_iso], "atlas": layout, "grid": spec.grid, "coverage": spec.coverage,
            "attribution": spec.attribution, "created": updated, "channels": radar.CHANNELS, "scale": radar.SCALE,
            "files": {"radar": dict.fromkeys(spec.tiles, len(tile))},
        }
        assets.update(snapshot_assets(index, record, tile))
    return {
        f"{spec.relative}/manifest.json": metadata({
            "schema": 1, "kind": "observed", "model": spec.model,
            "updated": updated, "attribution": spec.attribution, "retention": 2, "snapshots": records,
        }),
        f"{spec.relative}/scales.json": metadata({
            **radar.SCALE, "channels": radar.CHANNELS, "decode": "110 * r / 255 - 30", "coverage": "G=0 is transparent",
        }),
        **assets,
    }


def write_assets(base, assets):
    for relative, content in assets.items():
        path = base / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)


def composed_assets(base):
    return {path.relative_to(base).as_posix(): path.read_bytes() for path in (base / "v1").rglob("*") if path.is_file()}


def invoke(monkeypatch, out, *options, command="compose"):
    monkeypatch.setattr(sys, "argv", ["gwlayers", command, "--out", str(out), *map(str, options)])
    return main()


def build_gfs(monkeypatch, out, source):
    run = datetime(2026, 12, 1, tzinfo=UTC)
    frame = run + timedelta(hours=1)
    for grid in MODELS["gfs"].grids:
        root = source / "data_spatial"
        path = root / frame_relative_path(grid.name, run, frame)
        path.parent.mkdir(parents=True)
        (root / grid.name / "latest.json").write_bytes(metadata({
            "completed": True, "reference_time": iso_time(run), "valid_times": [iso_time(frame)],
            "variables": list(grid.fields.values()),
        }))
        writer = OmFileWriter(str(path))
        children = [writer.write_array(np.zeros((2, 2), dtype=np.float32), (2, 2), name=name) for name in grid.fields.values()]
        writer.close(writer.write_group("", children))
    assert invoke(monkeypatch, out, "--source-root", source, "--no-previous", "--force", "--hours", "1", "--workers", "1",
                  "--webp-method", "1", command="build") == 0


def test_compose_from_local_trees_overlays_whole_tree(tmp_path, monkeypatch):
    out, us, eu = (tmp_path / name for name in ("public", "us", "eu"))
    build_gfs(monkeypatch, out, tmp_path / "gfs-fixture")
    gfs = composed_assets(out)
    old_us = radar_assets(radar.US_SPEC)
    new_us = radar_assets(radar.US_SPEC, minute=30, previous=True)
    europe = radar_assets(EU_SPEC, previous=True)
    write_assets(out, {**old_us, "v1/unlisted.json": b"old", "_headers": b"keep"})
    write_assets(us, new_us)
    write_assets(eu, europe)

    assert invoke(monkeypatch, out, "--from-dir", out, "--from-dir", us, "--from-dir", eu) == 0
    assert composed_assets(out) == {**gfs, **new_us, **europe}
    assert (out / "_headers").read_bytes() == b"keep"
    assert invoke(monkeypatch, out, "--from-dir", out) == 0
    assert composed_assets(out) == {**gfs, **new_us, **europe}


def test_compose_uses_live_for_missing_local_trees(tmp_path, monkeypatch):
    out, radar_dir = tmp_path / "public", tmp_path / "radar"
    live = {**gfs_assets(), **radar_assets(radar.US_SPEC, previous=True)}
    europe = radar_assets(EU_SPEC)
    write_assets(radar_dir, europe)
    http = FakeHTTP(live)
    monkeypatch.setattr(compose.requests, "Session", lambda: http)

    assert invoke(monkeypatch, out, "--live-base", BASE, "--from-dir", radar_dir) == 0
    assert composed_assets(out) == {**live, **europe}
    assert set(http.urls) == {f"{BASE}/{relative}" for relative in live}


def test_compose_rejects_gfs_bytes_at_the_wrong_revision(tmp_path, monkeypatch, caplog):
    gfs, radar_dir, out = (tmp_path / name for name in ("gfs", "radar", "public"))
    build_gfs(monkeypatch, gfs, tmp_path / "gfs-fixture")
    write_assets(radar_dir, {**radar_assets(radar.US_SPEC), **radar_assets(EU_SPEC)})
    manifest = json.loads((gfs / "v1/manifest.json").read_bytes())
    run = manifest["models"]["gfs"]["runs"][0]
    index_path = gfs / retention.run_directory("gfs", run) / "index.json"
    index = json.loads(index_path.read_bytes())
    index["created"] = "2026-12-01T12:00:00Z"
    index_path.write_bytes(metadata(index))

    assert invoke(monkeypatch, out, "--from-dir", gfs, "--from-dir", radar_dir) == 1
    assert "GFS assets do not match the revision" in caplog.text
    assert not (out / "v1").exists()


@pytest.mark.parametrize("problem", ["missing tree", "partial overlay", "missing tile", "invalid webp", "bad byte count", "index path"])
def test_compose_fails_closed(tmp_path, monkeypatch, caplog, problem):
    out, inputs, partial = (tmp_path / name for name in ("public", "inputs", "partial"))
    original = {"v1/manifest.json": b"old", "v1/radar-us/prior": b"prior"}
    write_assets(out, original)
    assets = {**gfs_assets(), **radar_assets(radar.US_SPEC), **radar_assets(EU_SPEC)}
    tile = f"{EU_SPEC.relative}/202612010010/radar/0_0.webp"
    options = ["--from-dir", inputs]
    if problem == "missing tree":
        assets = {path: data for path, data in assets.items() if not path.startswith(EU_SPEC.relative)}
    elif problem == "partial overlay":
        write_assets(partial, {f"{EU_SPEC.relative}/manifest.json": b"{}"})
        options.extend(["--from-dir", partial])
    elif problem == "missing tile":
        del assets[tile]
    elif problem == "invalid webp":
        assets[tile] = bytes(len(assets[tile]))
    elif problem == "bad byte count":
        assets[tile] += b"bad"
    else:
        name = f"{EU_SPEC.relative}/manifest.json"
        manifest = json.loads(assets[name])
        manifest["snapshots"][0]["index"] = "../index.json"
        assets[name] = metadata(manifest)
    write_assets(inputs, assets)

    assert invoke(monkeypatch, out, *options) == 1
    assert "radar-eu tree" in caplog.text
    assert composed_assets(out) == original
    assert not list(tmp_path.glob(".gwlayers-compose-*"))
