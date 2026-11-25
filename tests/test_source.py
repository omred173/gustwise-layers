import importlib
import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from gwlayers.build import _publish_version
from gwlayers.models import MODELS
from gwlayers.source import BuildError, completed_run, get_frame_path, parse_time, read_metadata, select_frames


MODEL = MODELS["gfs"]
RUN = parse_time("2026-11-25T06:00:00Z")


def test_frame_selection_requires_completed_matching_metadata(fixtures_path):
    metadata = [read_metadata(grid, fixtures_path) for grid in MODEL.grids]
    assert completed_run(metadata) == RUN
    assert select_frames(MODEL, metadata, RUN, 48, None) == [RUN + timedelta(hours=i) for i in range(1, 49)]

    selected = [RUN + timedelta(hours=6), RUN + timedelta(hours=7)]
    assert select_frames(MODEL, metadata, RUN, 1, selected[::-1]) == selected
    with pytest.raises(BuildError, match="fit within --hours"):
        select_frames(MODEL, metadata, RUN, 0, selected)
    with pytest.raises(BuildError, match="absent"):
        select_frames(MODEL, metadata, RUN, 1, [RUN + timedelta(days=100)])

    metadata[0]["valid_times"].remove("2026-11-25T12:00Z")
    with pytest.raises(BuildError, match="disagree"):
        select_frames(MODEL, metadata, RUN, 48, None)
    metadata[0]["reference_time"] = "2026-11-25T00:00Z"
    assert completed_run(metadata) is None
    metadata[0]["reference_time"] = metadata[1]["reference_time"]
    metadata[0]["completed"] = False
    assert completed_run(metadata) is None


def test_download_retries_short_response_and_checks_length(monkeypatch, tmp_path):
    class Response:
        headers = {"Content-Length": "4"}
        status_code = 200

        def __init__(self, content):
            self.content = content

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield self.content[:1]
            yield self.content[1:]

    responses = iter([Response(b"ab"), Response(b"abcd")])

    def get(url, **options):
        assert options["stream"] is True
        assert options["headers"]["Accept-Encoding"] == "identity"
        assert url.endswith("/ncep_gfs013/2026/11/25/0600Z/2026-11-25T1200.om")
        return next(responses)

    delays = []
    monkeypatch.setattr("gwlayers.source.requests.get", get)
    monkeypatch.setattr("gwlayers.source.time.sleep", delays.append)
    result = get_frame_path("ncep_gfs013", RUN, RUN + timedelta(hours=6), None, tmp_path)
    assert result.read_bytes() == b"abcd"
    assert delays == [1]


def test_stale_and_duplicate_run_do_not_write_assets(monkeypatch, tmp_path):
    builder = importlib.import_module("gwlayers.build")
    cli = importlib.import_module("gwlayers.__main__")
    for grid in MODEL.grids:
        path = tmp_path / "data_spatial" / grid.name / "latest.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"completed": True, "reference_time": "2000-01-01T00:00:00Z"}))
    out = tmp_path / "out"
    output_file = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output_file))
    monkeypatch.setattr(sys, "argv", ["gwlayers", "build", "--source-root", str(tmp_path), "--out", str(out)])
    monkeypatch.setattr(builder, "fetch_live_manifest", lambda _: None)
    assert cli.main() == 1
    assert not out.exists()
    assert not output_file.exists()

    record = {"id": "2000010100", "index": "v1/gfs/2000010100/index.json"}
    manifest = {"schema": 1, "models": {"gfs": {"runs": [record]}}}
    monkeypatch.setattr(builder, "fetch_live_manifest", lambda _: manifest)
    assert cli.main() == 0
    assert not out.exists()
    assert output_file.read_text().splitlines() == ["skip=true", "run_id=2000010100"]


def test_interrupted_publish_restores_existing_version(monkeypatch, tmp_path):
    target = tmp_path / "public/v1"
    target.mkdir(parents=True)
    (target / "manifest.json").write_text("old manifest")
    staged = tmp_path / "staged"
    staged.mkdir()
    backup = tmp_path / "backup"
    rename = Path.rename

    def interrupt(path, dest):
        if path == staged:
            raise KeyboardInterrupt
        return rename(path, dest)

    monkeypatch.setattr(Path, "rename", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _publish_version(staged, target, backup)
    assert (target / "manifest.json").read_text() == "old manifest"
