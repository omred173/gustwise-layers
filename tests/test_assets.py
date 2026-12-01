import ast
import json
import math
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

import numpy as np
import pytest
from omfiles import OmFileReader
from PIL import Image

from gwlayers.retention import run_directory
from gwlayers.scales import SCALES


ROOT = Path(__file__).resolve().parents[1]
FRAMES = ["2026-11-25T12:00:00Z", "2026-11-25T13:00:00Z"]
RUN_DIR = "2026/11/25/0600Z"


def test_static_headers():
    rules = {}
    for block in (ROOT / "public/_headers").read_text().strip().split("\n\n"):
        path, *headers = [line.strip() for line in block.splitlines() if not line.startswith("#")]
        rules[path] = dict(line.split(": ", 1) for line in headers)
    assert rules["/*"] == {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "X-Content-Type-Options": "nosniff",
    }
    for path in (
        "/v1/:model/:run/:product/:tile.webp", "/v1/:model/:run/index.json",
        "/v1/gfs/:run/:revision/:product/:tile.webp", "/v1/gfs/:run/:revision/index.json",
    ):
        assert rules[path]["Cache-Control"] == "public, max-age=31536000, immutable"
    for path in ("/v1/manifest.json", "/v1/scales.json"):
        assert rules[path]["Cache-Control"] == "public, max-age=300"
    assert all(path.count("*") <= 1 for path in rules)


def test_scales_match_approved_palettes(fixtures_path):
    approved = (fixtures_path / "palettes.js.txt").read_text()
    assert set(SCALES) == {"wind", "gust", "rain", "temp", "cloud"}
    for layer in ("wind", "rain", "temp", "cloud"):
        line = re.search(rf"^  {layer}:.*$", approved, re.MULTILINE).group()
        for key in ("unit", "min", "max", "stops", "ticks", "lim"):
            value = re.search(rf"\b{key}: (.*?)(?=, \w+:| \}},?$)", line).group(1)
            assert SCALES[layer][key] == ast.literal_eval(value)
        assert SCALES[layer]["log"] is ("log: true" in line)
    for key in ("unit", "min", "max", "stops", "ticks", "lim", "alpha"):
        assert SCALES["gust"][key] == SCALES["wind"][key]


def _raw_at(raw, lat, lon, latitude_limit):
    """Scalar reference calculation at a target grid node."""
    rows, cols = raw.shape
    fy = (lat + latitude_limit) / (2 * latitude_limit) * (rows - 1)
    fy = min(rows - 1, max(0, fy))
    fx = (lon + 180) / 360 * cols
    y, x = math.floor(fy), math.floor(fx)
    dy, dx = fy - y, fx - x
    return sum(
        float(raw[row, col]) * weight_y * weight_x
        for row, weight_y in ((y, 1 - dy), (min(rows - 1, y + 1), dy))
        for col, weight_x in ((x % cols, 1 - dx), ((x + 1) % cols, dx))
    )


def _assert_decoded(field, byte, raw):
    limits = {
        "wind_u_component_10m": (-40, 40), "wind_v_component_10m": (-40, 40),
        "wind_gusts_10m": (0, 51), "temperature_2m": (-50, 52), "cloud_cover": (0, 100),
    }
    if field == "precipitation":
        decoded = 65 ** (byte / 255) - 1
        step_above = 65 ** ((byte + 1) / 255) - 1 - decoded
        assert decoded == pytest.approx(np.clip(raw, 0, 64), abs=step_above + 1e-7)
    else:
        lo, hi = limits[field]
        step = (hi - lo) / 255
        assert lo + step * byte == pytest.approx(np.clip(raw, lo, hi), abs=step + 1e-7)


def test_build_real_frames(tmp_path, fixtures_path):
    out = tmp_path / "public"
    out.mkdir()
    (out / "index.html").write_text("Landing page")
    old = out / "v1/stale.json"
    old.parent.mkdir()
    old.write_text("{}")
    result = subprocess.run([
        sys.executable, "-m", "gwlayers", "build", "--model", "gfs", "--out", str(out),
        "--hours", "1", "--source-root", str(fixtures_path), "--no-previous", "--force", "--workers", "2",
        "--run", "2026112506", "--frames", ",".join(FRAMES),
    ], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (out / "index.html").read_text() == "Landing page"
    assert not old.exists()

    manifest = json.loads((out / "v1/manifest.json").read_text())
    runs = manifest["models"]["gfs"]["runs"]
    assert manifest["schema"] == 1 and manifest["retention"] == 2
    revision = runs[0]["revision"]
    assert re.fullmatch(r"[a-f0-9]{16}", revision)
    assert runs == [{
        "id": "2026112506", "run": "2026-11-25T06:00:00Z", "frames_first": FRAMES[0],
        "frames_last": FRAMES[1], "frame_count": 2, "index": "v1/gfs/2026112506/index.json", "revision": revision,
    }]
    run_dir = out / run_directory("gfs", runs[0])
    index = json.loads((run_dir / "index.json").read_text())
    assert index["revision"] == revision
    assert index["frames"] == FRAMES
    assert index["atlas"] == {"cols": 2, "rows": 1, "cell": 181}
    assert index["grid"] == {"res": 0.25, "tile_deg": 45, "node_inclusive": True, "origin": "NW"}
    assert manifest["attribution"] == index["attribution"]
    assert json.loads((out / "v1/scales.json").read_text()) == SCALES
    assert len(list(run_dir.parent.rglob("*.webp"))) == 64
    for product in ("wind", "wx"):
        assert set(index["files"][product]) == {f"{x}_{y}" for x in range(8) for y in range(4)}
        for tile, size in index["files"][product].items():
            assert (run_dir / product / f"{tile}.webp").stat().st_size == size > 0
        for x, y in ((4, 1), (1, 0), (2, 0), (1, 1), (2, 1)):
            assert f"{x}_{y}" in index["files"][product]

    @lru_cache
    def pixels(product, tx, ty):
        path = run_dir / product / f"{tx}_{ty}.webp"
        with path.open("rb") as stream:
            assert stream.read(16)[12:16] == b"VP8L"
        with Image.open(path) as image:
            assert (image.format, image.mode, image.size) == ("WEBP", "RGB", (362, 181))
            return np.asarray(image)

    points = [(32.08, 34.78, (4, 1)), (39.74, -104.99, (1, 1)), (20.1, -180, (0, 1))]
    for frame_index, hhmm in enumerate(("1200", "1300")):
        cell_x = 181 * frame_index
        for product in ("wind", "wx"):
            np.testing.assert_array_equal(pixels(product, 1, 1)[:, cell_x + 180], pixels(product, 2, 1)[:, cell_x])
            np.testing.assert_array_equal(
                pixels(product, 1, 0)[-1, cell_x:cell_x + 181], pixels(product, 1, 1)[0, cell_x:cell_x + 181],
            )
            np.testing.assert_array_equal(pixels(product, 7, 1)[:, cell_x + 180], pixels(product, 0, 1)[:, cell_x])
            for ch, rgb in enumerate("rgb"):
                name = index["products"][product]["channels"][rgb]["var"]
                grid, limit = ("ncep_gfs025", 90) if name == "wind_gusts_10m" else ("ncep_gfs013", 89.912125)
                source = fixtures_path / "data_spatial" / grid / RUN_DIR / f"2026-11-25T{hhmm}.om"
                reader = OmFileReader.from_path(str(source))
                raw = reader.get_child_by_name(name).read_array((slice(None), slice(None)))
                reader.close()
                for lat, lon, (tx, ty) in points:
                    node_lat, node_lon = round(lat * 4) / 4, round(lon * 4) / 4
                    assert tx == math.floor((node_lon + 180) / 45)
                    assert ty == math.floor((90 - node_lat) / 45)
                    y = round((90 - ty * 45 - node_lat) * 4)
                    x = round((node_lon - (-180 + tx * 45)) * 4)
                    byte = int(pixels(product, tx, ty)[y, cell_x + x, ch])
                    _assert_decoded(name, byte, _raw_at(raw, node_lat, node_lon, limit))
