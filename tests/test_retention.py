import json
import sys
from datetime import UTC, datetime

import pytest
import requests

from gwlayers import retention
from gwlayers.__main__ import main
from gwlayers.models import MODELS

BASE = "https://layers.example"
MODEL = "gfs"
NEW = retention.run_record(MODEL, "2026112506", "2026-11-25T06:00:00Z", ["2026-11-25T06:00:00Z"])
PREVIOUS = retention.run_record(
    MODEL, "2026112500", "2026-11-25T00:00:00Z", ["2026-11-25T00:00:00Z"]
)
OLDER = retention.run_record(MODEL, "2026112418", "2026-11-24T18:00:00Z", ["2026-11-24T18:00:00Z"])


class FakeResponse:
    def __init__(self, content, url):
        self.content = content
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *exception_info):
        return False

    def raise_for_status(self):
        if self.content is None:
            raise requests.HTTPError(f"404 for {self.url}")

    def json(self):
        return json.loads(self.content)

    def iter_content(self, chunk_size):
        yield self.content[:2]
        yield self.content[2:]


class FakeHTTP:
    def __init__(self, assets):
        self.assets = assets
        self.urls = []

    def __enter__(self):
        return self

    def __exit__(self, *exception_info):
        return False

    def get(self, url, **kwargs):
        self.urls.append(url)
        assert url.startswith(f"{BASE}/")
        return FakeResponse(self.assets.get(url.removeprefix(f"{BASE}/")), url)


def live_assets(*runs):
    manifest = {"schema": 1, "models": {MODEL: {"runs": list(runs)}}}
    assets = {"v1/manifest.json": json.dumps(manifest).encode()}
    for run in runs:
        tiles = {f"{x}_{y}": 4 for x in range(8) for y in range(4)}
        products = {"wind": {}, "wx": {}}
        files = {product: tiles for product in products}
        index = {
            "model": MODEL,
            "run": run["run"],
            "frames": [run["frames_first"]],
            "files": files,
            "products": products,
        }
        if "revision" in run:
            index["revision"] = run["revision"]
        index_dir = retention.run_directory(MODEL, run)
        assets[f"{index_dir}/index.json"] = json.dumps(index).encode()
        for product in products:
            for coordinate in tiles:
                assets[f"{index_dir}/{product}/{coordinate}.webp"] = b"tile"
    return assets


def test_manifest_order_and_idempotence(monkeypatch):
    http = FakeHTTP(live_assets(PREVIOUS, NEW))
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    live = retention.fetch_live_manifest(f"{BASE}/")
    assert http.urls == [f"{BASE}/v1/manifest.json"]
    assert retention.already_published(live, MODEL, NEW["id"])
    assert retention.already_published(live, MODEL, PREVIOUS["id"])
    assert not retention.already_published(live, MODEL, OLDER["id"])
    assert not retention.already_published(live, "other", NEW["id"])

    # An older build must leave the newer live run first.
    manifest = retention.build_manifest(MODEL, PREVIOUS, NEW, updated=NEW["run"])
    assert manifest["schema"] == 1
    assert manifest["updated"] == NEW["run"]
    assert manifest["retention"] == 2
    assert manifest["attribution"]["license"] == "CC BY 4.0"
    assert "processed by GustWise" in manifest["attribution"]["short"]
    assert manifest["models"][MODEL]["runs"] == [NEW, PREVIOUS]
    only_one = retention.build_manifest(MODEL, NEW, NEW, updated=NEW["run"])
    assert only_one["models"][MODEL]["runs"] == [NEW]


@pytest.mark.parametrize("revised", [False, True])
def test_carry_forward_only_newest_other_run(monkeypatch, tmp_path, revised):
    expected = PREVIOUS
    if revised:
        inputs = tmp_path / "inputs"
        legacy = live_assets(PREVIOUS)
        prefix = f"v1/{MODEL}/{PREVIOUS['id']}/"
        for relative, content in legacy.items():
            if relative.startswith(prefix):
                path = inputs / relative.removeprefix(prefix)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
        index = json.loads(legacy[PREVIOUS["index"]])
        expected = {**PREVIOUS, "revision": retention.run_revision(inputs, index)}
    assets = live_assets(NEW, OLDER, expected)
    http = FakeHTTP(assets)
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    live = retention.fetch_live_manifest(BASE)
    assert retention.already_published(live, MODEL, expected["id"])
    staged = tmp_path / "staged"
    previous = retention.fetch_previous(BASE, live, MODEL, NEW["id"], staged)
    assert previous == expected
    local_files = [path for path in staged.rglob("*") if path.is_file()]
    assert len(local_files) == 65
    for path in local_files:
        assert path.read_bytes() == assets[f"v1/{path.relative_to(staged).as_posix()}"]
    assert len(http.urls) == 66
    assert not any(NEW["id"] in url or OLDER["id"] in url for url in http.urls)


def test_cli_rebuild_replaces_live_run_and_keeps_previous(monkeypatch, tmp_path):
    assets = live_assets(NEW, PREVIOUS)
    http = FakeHTTP(assets)
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    frame = "2026-11-25T07:00:00Z"
    for grid in MODELS[MODEL].grids:
        metadata_path = tmp_path / "data_spatial" / grid.name / "latest.json"
        metadata_path.parent.mkdir(parents=True)
        metadata_path.write_text(json.dumps({
            "completed": True, "reference_time": NEW["run"],
            "valid_times": [frame], "variables": list(grid.fields.values()),
        }))

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 25, 9, tzinfo=UTC).astimezone(tz)

    payload = b"initial"

    def write_run(_workspace, run_dir, *_args):
        tile = run_dir / "wind/0_0.webp"
        tile.parent.mkdir(parents=True)
        size = tile.write_bytes(payload)
        return {"wind": {"0_0": size}}, {"frames": {frame: 0}, "frames_wall": 0, "atlases_wall": 0}

    monkeypatch.setattr("gwlayers.build._write_run", write_run)
    monkeypatch.setattr("gwlayers.build.datetime", FixedClock)
    out = tmp_path / "public"
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(sys, "argv", [
        "gwlayers", "build", "--source-root", str(tmp_path), "--out", str(out),
        "--previous-base", BASE, "--hours", "1", "--force", "--rebuild",
    ])

    assert main() == 0
    assert {"skip=false", f"run_id={NEW['id']}"} <= set(output.read_text().splitlines())
    manifest_path = out / "v1/manifest.json"
    initial_manifest = json.loads(manifest_path.read_text())
    initial = initial_manifest["models"][MODEL]["runs"][0]
    initial_path = retention.run_directory(MODEL, initial)
    assert (out / initial_path / "wind/0_0.webp").read_bytes() == b"initial"
    assert initial["index"] == NEW["index"]
    assert not (out / initial["index"]).exists()

    assets["v1/manifest.json"] = manifest_path.read_bytes()
    http.urls.clear()
    payload = b"rebuilt"  # Same byte count and index metadata, different bytes.
    assert main() == 0
    manifest = json.loads(manifest_path.read_text())
    rebuilt = manifest["models"][MODEL]["runs"][0]
    assert manifest["updated"] == initial_manifest["updated"]
    assert rebuilt == retention.run_record(MODEL, NEW["id"], NEW["run"], [frame], rebuilt["revision"])
    rebuilt_path = retention.run_directory(MODEL, rebuilt)
    assert rebuilt_path != initial_path
    assert manifest["models"][MODEL]["runs"] == [rebuilt, PREVIOUS]
    rebuilt_index = out / rebuilt_path / "index.json"
    assert json.loads(rebuilt_index.read_text())["revision"] == rebuilt["revision"]
    assert json.loads(rebuilt_index.read_text())["frames"] == [frame]
    assert (rebuilt_index.parent / "wind/0_0.webp").read_bytes() == b"rebuilt"
    assert (out / PREVIOUS["index"]).read_bytes() == assets[PREVIOUS["index"]]
    assert not any(NEW["id"] in url for url in http.urls)

    assert main() == 0
    assert json.loads(manifest_path.read_text()) == manifest
    assets["v1/manifest.json"] = manifest_path.read_bytes()
    http.urls.clear()
    monkeypatch.setattr(sys, "argv", sys.argv[:-1])
    assert main() == 0
    assert "skip=true" in output.read_text()
    assert http.urls == [f"{BASE}/v1/manifest.json"]


def test_invalid_revision_is_not_fetched(monkeypatch, tmp_path):
    assets = live_assets(PREVIOUS)
    manifest = json.loads(assets["v1/manifest.json"])
    manifest["models"][MODEL]["runs"][0]["revision"] = "../index.json"
    http = FakeHTTP(assets)
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    assert not retention.already_published(manifest, MODEL, PREVIOUS["id"])
    assert retention.fetch_previous(BASE, manifest, MODEL, NEW["id"], tmp_path) is None
    assert http.urls == []


@pytest.mark.parametrize("asset", [None, b"bad", b"too long"])
def test_failed_asset_discards_whole_previous_run(monkeypatch, tmp_path, asset):
    assets = live_assets(PREVIOUS, OLDER)
    assets[f"v1/{MODEL}/{PREVIOUS['id']}/wx/7_3.webp"] = asset
    http = FakeHTTP(assets)
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    live = retention.fetch_live_manifest(BASE)
    previous = retention.fetch_previous(BASE, live, MODEL, NEW["id"], tmp_path)
    assert previous is None
    assert list((tmp_path / MODEL).iterdir()) == []
    assert not any(OLDER["id"] in url for url in http.urls)


def test_incomplete_index_discards_whole_previous_run(monkeypatch, tmp_path):
    assets = live_assets(PREVIOUS)
    index = json.loads(assets[PREVIOUS["index"]])
    del index["files"]["wind"]["0_0"]
    assets[PREVIOUS["index"]] = json.dumps(index).encode()
    http = FakeHTTP(assets)
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    live = retention.fetch_live_manifest(BASE)
    assert retention.fetch_previous(BASE, live, MODEL, NEW["id"], tmp_path) is None
    assert list((tmp_path / MODEL).iterdir()) == []
    assert http.urls == [f"{BASE}/v1/manifest.json", f"{BASE}/{PREVIOUS['index']}"]


def test_unexpected_index_path_is_not_fetched(monkeypatch, tmp_path):
    assets = live_assets(PREVIOUS)
    manifest = json.loads(assets["v1/manifest.json"])
    manifest["models"][MODEL]["runs"][0]["index"] = "../../index.json"
    assets["v1/manifest.json"] = json.dumps(manifest).encode()
    http = FakeHTTP(assets)
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    live = retention.fetch_live_manifest(BASE)
    assert not retention.already_published(live, MODEL, PREVIOUS["id"])
    assert retention.fetch_previous(BASE, live, MODEL, NEW["id"], tmp_path) is None
    assert http.urls == [f"{BASE}/v1/manifest.json"]


def test_missing_live_manifest_is_optional(monkeypatch, tmp_path):
    http = FakeHTTP({})
    monkeypatch.setattr(retention.requests, "Session", lambda: http)
    assert retention.fetch_live_manifest(None) is None
    assert http.urls == []
    assert retention.fetch_live_manifest(BASE) is None
    assert retention.fetch_previous(BASE, None, MODEL, NEW["id"], tmp_path) is None
    assert http.urls == [f"{BASE}/v1/manifest.json"]
