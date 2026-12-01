import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest
import requests
from PIL import Image

from gwlayers import radar, radar_eu
from gwlayers.radar_source import NO_COVERAGE, NO_ECHO
from gwlayers.source import BuildError, iso_time, parse_time


BASE = parse_time("2024-12-01T00:00:00Z")


def name(stamp):
    return f"OPERA@{stamp:%Y%m%dT%H%M}@0@DBZH.h5"


def object_key(stamp):
    return f"{stamp:%Y/%m/%d}/OPERA/COMP/{name(stamp)}"


def response(status, body=b"", *, payload=None):
    reply = requests.Response()
    reply.status_code = status
    reply._content = json.dumps(payload).encode() if payload is not None else body
    reply._content_consumed = True
    return reply


def listing(entries=(), token=None):
    keys = "".join(f"<Contents><Key>{key}</Key></Contents>" for key in entries)
    if token:
        continuation = f"<IsTruncated>true</IsTruncated><NextContinuationToken>{token}</NextContinuationToken>"
    else:
        continuation = "<IsTruncated>false</IsTruncated>"
    return response(200, f"<ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'>{keys}{continuation}</ListBucketResult>".encode())


def test_earliest_cirrus_frame_in_twelve_utc_bins_with_gaps(tmp_path):
    at = BASE + timedelta(minutes=36)
    for index in range(-9, 5):
        if index == -3:
            continue
        for offset in (5, 0):
            (tmp_path / name(BASE + timedelta(minutes=index * 10 + offset))).touch()
    (tmp_path / name(BASE - timedelta(minutes=30)).replace("DBZH", "RATE")).touch()
    (tmp_path / name(BASE - timedelta(minutes=30)).replace(".h5", ".tiff")).touch()
    (tmp_path / name(BASE - timedelta(minutes=31))).touch()
    selected = radar_eu.select_observations(at, tmp_path)
    assert [frame.time for frame in selected] == [
        BASE + timedelta(minutes=index * 10) for index in range(-8, 4) if index != -3
    ]


@pytest.mark.parametrize("primary", [listing(), requests.Timeout(), response(200, b"<invalid>")])
def test_primary_listing_falls_back_to_backup_s3_without_a_key(monkeypatch, primary):
    monkeypatch.delenv("METEOGATE_API_KEY", raising=False)
    get = Mock(side_effect=[primary, listing([object_key(BASE)], token="next"), listing([object_key(BASE + timedelta(minutes=10))])])
    monkeypatch.setattr(radar_eu.requests, "get", get)

    discovered = radar_eu._discover(BASE, BASE + timedelta(minutes=10))
    assert discovered == [
        f"{radar_eu.BACKUP_S3}/{object_key(BASE)}",
        f"{radar_eu.BACKUP_S3}/{object_key(BASE + timedelta(minutes=10))}",
    ]
    assert [call.args[0] for call in get.call_args_list] == [radar_eu.PRIMARY_S3, radar_eu.BACKUP_S3, radar_eu.BACKUP_S3]
    assert get.call_args.kwargs["params"]["continuation-token"] == "next"


def test_primary_object_404_falls_back_to_backup_s3(monkeypatch):
    get = Mock(side_effect=[response(404), response(200, b"odim")])
    monkeypatch.setattr(radar_eu.requests, "get", get)
    assert radar_eu._fetch_object(f"{radar_eu.PRIMARY_S3}/{object_key(BASE)}") == b"odim"
    assert [call.args[0] for call in get.call_args_list] == [
        f"{base}/{object_key(BASE)}" for base in (radar_eu.PRIMARY_S3, radar_eu.BACKUP_S3)
    ]


def test_uses_api_discovery_and_only_sends_key_to_gateway(monkeypatch, caplog):
    key = "synthetic-key-for-test"
    monkeypatch.setenv("METEOGATE_API_KEY", key)
    href = f"{radar_eu.BACKUP_S3}/{object_key(BASE)}"
    get = Mock(side_effect=[
        listing(), listing(), requests.Timeout(key),
        response(200, payload={"links": [{"href": href}, {"href": f"https://other.test/{name(BASE)}"}]}),
        response(200, b"odim"),
    ])
    monkeypatch.setattr(radar_eu.requests, "get", get)
    with caplog.at_level("INFO"):
        assert radar_eu._discover(BASE, BASE + timedelta(minutes=5)) == [href]
        assert radar_eu._fetch_object(href) == b"odim"
    assert key not in caplog.text
    primary, backup = get.call_args_list[2:4]
    assert primary.args[0] == radar_eu.API_BASES[0] + radar_eu.API_PATH
    assert backup.args[0] == radar_eu.API_BASES[1] + radar_eu.API_PATH
    assert primary.kwargs["headers"] == {"Authorization": key}
    assert primary.kwargs["allow_redirects"] is False
    assert primary.kwargs["params"]["standard_name"] == "DBZH"
    assert primary.kwargs["params"]["format"] == "ODIM"
    assert backup.kwargs["headers"] == {}
    assert sum(backup.kwargs["timeout"]) <= 10
    assert "headers" not in get.call_args.kwargs


def _node(lon, lat):
    grid = radar_eu.SPEC.grid
    return round((grid["north"] - lat) / grid["res"]), round((lon - grid["west"]) / grid["res"])


def _write_fixture(path, stamp):
    h5py = pytest.importorskip("h5py")
    proj = pytest.importorskip("pyproj")
    start = stamp - timedelta(minutes=10) + timedelta(seconds=1)
    with h5py.File(path, "w") as file:
        file.create_group("what").attrs["object"] = "COMP"
        file.create_group("how").attrs["license"] = radar_eu.LICENSE_URL
        file.create_group("dataset1/what").attrs.update({
            "product": "MAX", "prodname": "OPERA CIRRUS maximum reflectivity composite",
            "startdate": start.strftime("%Y%m%d"), "starttime": start.strftime("%H%M%S"),
            "enddate": stamp.strftime("%Y%m%d"), "endtime": stamp.strftime("%H%M%S"),
        })
        attrs = file.create_group("where").attrs
        attrs.update({"xsize": 3800, "ysize": 4400, "xscale": 1000, "yscale": 1000, "projdef": radar_eu.PROJDEF})
        for corner, (lon, lat) in zip(("LL", "UL", "UR", "LR"), radar_eu.POLYGON, strict=True):
            attrs[f"{corner}_lon"], attrs[f"{corner}_lat"] = lon, lat
        group = file.create_group("dataset1/data1")
        group.create_group("what").attrs.update({
            "quantity": "DBZH", "gain": .5, "offset": -10, "nodata": -9999000, "undetect": -8888000,
        })
        samples = group.create_dataset("data", shape=(4400, 3800), dtype="i4", chunks=(128, 128),
                                       fillvalue=-8888000, compression="gzip")
        grid = radar_eu.SPEC.grid
        transformer = proj.Transformer.from_crs("EPSG:4326", radar_eu.PROJDEF, always_xy=True)
        for lon, lat, value in ((13.405, 52.52, 100), (2.35, 48.86, -9999000)):
            row, col = _node(lon, lat)
            x, y = transformer.transform(grid["west"] + col * grid["res"], grid["north"] - row * grid["res"])
            samples[int(-y // 1000), int(x // 1000)] = value


def test_odim_georeferencing_and_polygon_mask(tmp_path):
    path = tmp_path / name(BASE)
    _write_fixture(path, BASE)
    [observation] = radar_eu.select_observations(BASE, tmp_path)
    values = radar_eu.regrid_reflectivity(*radar_eu.read_reflectivity(observation))
    assert values.shape == (2001, 5001)
    assert values[_node(13.405, 52.52)] == 40  # Berlin, gain/offset applied
    assert values[_node(2.35, 48.86)] == NO_COVERAGE  # Paris, ODIM nodata
    assert values[_node(-.1, 51.5)] == NO_ECHO  # London, ODIM undetect
    assert values[_node(34.8, 31.2)] == NO_COVERAGE  # Beersheba
    assert values[_node(50, 40)] == NO_COVERAGE  # Inside bbox, outside the quadrilateral
    encoded = radar.encode_reflectivity(values)
    assert encoded[_node(50, 40)].tolist() == [0, 0, 0]
    assert encoded[_node(-.1, 51.5)].tolist() == [0, 255, 0]


def test_snapshot_schema_incremental_retention_and_untouched_siblings(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    out = tmp_path / "public"
    tree = out / radar_eu.SPEC.relative
    siblings = ["manifest.json", "scales.json", "gfs/2024120100/index.json", "radar-us/manifest.json"]
    for path in (tree.parent / path for path in siblings):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"existing sibling")
    previous = BASE - timedelta(minutes=110)
    _write_fixture(source / name(previous), previous)
    _write_fixture(source / name(BASE), BASE)
    args = SimpleNamespace(out=out, at=BASE, source_root=source, workers=2, webp_method=1, previous_base=None)
    snapshot, timings = radar_eu.build_radar_eu(args)
    assert timings["reused_frames"] == 0
    assert snapshot == "202412010000"
    manifest = json.loads((tree / "manifest.json").read_bytes())
    assert (manifest["schema"], manifest["model"], manifest["kind"], manifest["retention"]) == (1, "radar-eu", "observed", 2)
    assert manifest["attribution"] == radar_eu.ATTRIBUTION
    record = manifest["snapshots"][0]
    assert record["index"] == f"v1/radar-eu/{snapshot}/index.json"
    index = json.loads((out / record["index"]).read_bytes())
    assert index["product"] == "OPERA-CIRRUS-DBZH"
    assert index["noForecast"] is True
    assert index["coverage"] == radar_eu.COVERAGE
    assert index["grid"] == radar_eu.SPEC.grid
    assert index["frames"] == [iso_time(previous), iso_time(BASE)]
    assert json.loads((tree / "scales.json").read_bytes())["unit"] == "dBZ"
    assert radar._retained_index(index, record, radar_eu.SPEC) == index["files"]["radar"]
    for key, size in index["files"]["radar"].items():
        assert (tree / snapshot / "radar" / f"{key}.webp").stat().st_size == size

    # The next build adds an observed bin, discards the oldest, and reads the
    # middle slot from the previous lossless atlas even if its source vanished.
    (source / name(BASE)).unlink()
    latest = BASE + timedelta(minutes=20)
    _write_fixture(source / name(latest), latest)
    args.at = latest
    next_snapshot, timings = radar_eu.build_radar_eu(args)
    assert timings["reused_frames"] == 1
    assert list(timings["frames"]) == [iso_time(latest)]
    next_index = json.loads((tree / next_snapshot / "index.json").read_bytes())
    assert next_index["frames"] == [iso_time(BASE), iso_time(latest)]
    new_manifest = json.loads((tree / "manifest.json").read_bytes())
    assert [record["id"] for record in new_manifest["snapshots"]] == [next_snapshot, snapshot]
    key = "5_1"
    with Image.open(tree / snapshot / "radar" / f"{key}.webp") as before:
        with Image.open(tree / next_snapshot / "radar" / f"{key}.webp") as after:
            assert before.crop((501, 0, 1002, 501)).tobytes() == after.crop((0, 0, 501, 501)).tobytes()
    for path in siblings:
        assert (tree.parent / path).read_bytes() == b"existing sibling"


def test_unreadable_latest_preserves_manifest(tmp_path):
    at = BASE + timedelta(minutes=20)
    source = tmp_path / "source"
    source.mkdir()
    (source / name(at)).write_bytes(b"not ODIM")
    out = tmp_path / "public"
    tree = out / radar_eu.SPEC.relative
    tree.mkdir(parents=True)
    record = radar._snapshot_record([BASE], radar_eu.SPEC)
    old_manifest = json.dumps({"schema": 1, "model": "radar-eu", "kind": "observed", "snapshots": [record]})
    (tree / "manifest.json").write_text(old_manifest)
    existing = tree / record["id"]
    (existing / "radar").mkdir(parents=True)
    files = {key: 1 for key in radar_eu.SPEC.tiles}
    for key in files:
        (existing / "radar" / f"{key}.webp").write_bytes(b"a")
    index = {
        "model": radar_eu.SPEC.model, "kind": "observed", "noForecast": True, "product": radar_eu.PRODUCT,
        "grid": radar_eu.SPEC.grid, "coverage": radar_eu.COVERAGE, "atlas": radar.radar_atlas_layout(1),
        "channels": radar.CHANNELS, "frames": [iso_time(BASE)], "files": {"radar": files},
    }
    (existing / "index.json").write_text(json.dumps(index))
    args = SimpleNamespace(out=out, at=at, source_root=source, workers=1, webp_method=1, previous_base=None)
    with pytest.raises(BuildError, match="Latest radar frame is unreadable"):
        radar_eu.build_radar_eu(args)
    assert (tree / "manifest.json").read_text() == old_manifest
    assert not (tree / at.strftime("%Y%m%d%H%M")).exists()
