import json
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import numpy as np
import pytest
from omfiles import OmFileWriter

from gwlayers.__main__ import _options
from gwlayers.build import build
from gwlayers.grid import atlas_layout
from gwlayers.models import MODELS
from gwlayers.source import BuildError, frame_relative_path, iso_time, parse_time, select_frames


MODEL = MODELS["gfs"]
RUN = parse_time("2026-11-25T06:00:00Z")


def _metadata(grid, offsets):
    return {
        "completed": True,
        "reference_time": iso_time(RUN),
        "valid_times": [iso_time(RUN + timedelta(hours=offset)) for offset in offsets],
        "variables": list(grid.fields.values()),
    }


def test_default_gfs_frames_skip_analysis():
    metadata = [_metadata(grid, range(50)) for grid in MODEL.grids]
    frames = select_frames(MODEL, metadata, RUN, 48, None)
    assert frames == [RUN + timedelta(hours=offset) for offset in range(1, 49)]
    assert atlas_layout(len(frames)) == {"cols": 7, "rows": 7, "cell": 181}


def test_explicit_gfs_frames_reject_analysis():
    metadata = [_metadata(grid, range(2)) for grid in MODEL.grids]
    forecast = RUN + timedelta(hours=1)
    with pytest.raises(BuildError, match=iso_time(forecast)):
        select_frames(MODEL, metadata, RUN, 48, [RUN, forecast])
    assert select_frames(MODEL, metadata, RUN, 48, [forecast]) == [forecast]


def test_missing_forecast_variable_reports_context(monkeypatch, tmp_path):
    frame = RUN + timedelta(hours=1)
    for grid in MODEL.grids:
        root = tmp_path / "data_spatial"
        path = root / frame_relative_path(grid.name, RUN, frame)
        path.parent.mkdir(parents=True)
        (root / grid.name / "latest.json").write_text(json.dumps(_metadata(grid, range(2))), encoding="utf-8")
        writer = OmFileWriter(str(path))
        children = [
            writer.write_array(np.zeros((2, 2), dtype=np.float32), (2, 2), name=variable)
            for variable in grid.fields.values() if variable != "precipitation"
        ]
        writer.close(writer.write_group("", children))

    command = [
        "build", "--source-root", str(tmp_path), "--out", str(tmp_path / "out"), "--hours", "1",
        "--no-previous", "--force", "--workers", "1",
    ]
    monkeypatch.setattr(sys, "argv", ["gwlayers", *command])
    with pytest.raises(BuildError, match=r"\bgfs\b") as error:
        build(_options())
    for detail in ("ncep_gfs013", iso_time(frame), "precipitation"):
        assert detail in str(error.value)

    result = subprocess.run(
        [sys.executable, "-m", "gwlayers", *command],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert f"ERROR: {error.value}" in result.stderr
    assert "Traceback" not in result.stderr
