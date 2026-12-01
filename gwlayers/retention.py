"""Copy a complete live run into the next deployment."""

import json
import logging
import re
from datetime import datetime, timezone
from hashlib import file_digest, sha256
from pathlib import Path
from tempfile import TemporaryDirectory

import requests

from .encoding import PRODUCTS
from .grid import TILES_X, TILES_Y
from .models import MODELS

LOG = logging.getLogger(__name__)
TIMEOUT = (5, 30)
SCHEMA_VERSION = 1
RETENTION = 2
REVISION = re.compile(r"[0-9a-f]{16}")


def run_record(model: str, run_id: str, run: str, frames: list[str], revision: str | None = None) -> dict:
    record = {
        "id": run_id,
        "run": run,
        "frames_first": frames[0],
        "frames_last": frames[-1],
        "frame_count": len(frames),
        "index": f"v1/{model}/{run_id}/index.json",
    }
    if revision is not None:
        record["revision"] = revision
        _revision(record)
    return record


def _revision(record: dict) -> str | None:
    if "revision" not in record:
        return None
    value = record["revision"]
    if not isinstance(value, str) or REVISION.fullmatch(value) is None:
        raise ValueError("Invalid GFS run revision")
    return value


def run_directory(model: str, record: dict) -> str:
    """Resolve the asset directory for a schema-1 run record."""
    run_id = record.get("id")
    if not _valid_id(run_id):
        raise ValueError("Invalid GFS run ID")
    directory = f"v1/{model}/{run_id}"
    if record.get("index") != f"{directory}/index.json":
        raise ValueError("Invalid GFS index path")
    revision = _revision(record)
    return f"{directory}/{revision}" if revision is not None else directory


def run_revision(directory: Path, index: dict) -> str:
    """Hash canonical index metadata followed by fixed-length tile digests in path order."""
    payload = {key: value for key, value in index.items() if key != "revision"}
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"))
    for product, tiles in sorted(payload["files"].items()):
        for coordinate in sorted(tiles):
            with (directory / product / f"{coordinate}.webp").open("rb") as tile:
                digest.update(file_digest(tile, "sha256").digest())
    return digest.hexdigest()[:16]


def build_manifest(
    model: str, new_run: dict, previous_run: dict | None, *, updated: str
) -> dict:
    runs = {new_run["id"]: new_run}
    if previous_run is not None and previous_run["id"] != new_run["id"]:
        runs[previous_run["id"]] = previous_run
    return {
        "schema": SCHEMA_VERSION,
        "updated": updated,
        "models": {model: {"runs": [runs[run_id] for run_id in sorted(runs, reverse=True)]}},
        "attribution": MODELS[model].attribution,
        "retention": RETENTION,
    }


def _asset_url(base_url: str, relative: str) -> str:
    return f"{base_url.rstrip('/')}/{relative}"


def fetch_live_manifest(base_url: str | None) -> dict | None:
    if not base_url:
        return None
    try:
        with requests.Session() as http:
            response = http.get(
                _asset_url(base_url, "v1/manifest.json"), timeout=TIMEOUT, headers={"Cache-Control": "no-cache"},
            )
            response.raise_for_status()
            manifest = response.json()
        if isinstance(manifest, dict) and manifest.get("schema") == SCHEMA_VERSION:
            return manifest
        LOG.warning("Live manifest uses an invalid schema")
    except (requests.RequestException, ValueError) as error:
        LOG.warning("Live manifest unavailable (%s)", type(error).__name__)
    return None


def _valid_id(run_id: object) -> bool:
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9]{10}", run_id):
        return False
    try:
        return datetime.strptime(run_id, "%Y%m%d%H").strftime("%Y%m%d%H") == run_id
    except ValueError:
        return False


def _live_runs(manifest: dict | None, model: str) -> list[dict]:
    if not manifest:
        return []
    models = manifest.get("models")
    model_entry = models.get(model) if isinstance(models, dict) else None
    runs = model_entry.get("runs") if isinstance(model_entry, dict) else None
    if not isinstance(runs, list):
        return []
    valid = [entry for entry in runs if isinstance(entry, dict) and _valid_id(entry.get("id"))]
    return sorted(valid, key=lambda entry: entry["id"], reverse=True)


def already_published(manifest: dict | None, model: str, run_id: str) -> bool:
    for entry in _live_runs(manifest, model):
        if entry["id"] != run_id:
            continue
        try:
            run_directory(model, entry)
        except ValueError:
            continue
        return True
    return False


def _utc_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("run and frame times must be ISO timestamps")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() != timezone.utc.utcoffset(None):
        raise ValueError("run and frame times must be UTC")
    return parsed


def _validate_index(index: object, model: str, run_id: str) -> tuple[dict, dict]:
    if not isinstance(index, dict) or index.get("model") != model:
        raise ValueError("run index model does not match")
    run = index.get("run")
    run_time = _utc_time(run)
    if run_time != datetime.strptime(run_id, "%Y%m%d%H").replace(tzinfo=timezone.utc):
        raise ValueError("run index reference time does not match")
    frames = index.get("frames")
    if not isinstance(frames, list) or not frames:
        raise ValueError("run index must list frames")
    frame_times = [_utc_time(frame) for frame in frames]
    if frame_times[0] < run_time or any(a >= b for a, b in zip(frame_times, frame_times[1:])):
        raise ValueError("run index frames are out of order")

    files = index.get("files")
    products = index.get("products")
    if (
        not isinstance(files, dict)
        or set(files) != set(PRODUCTS)
        or not isinstance(products, dict)
        or set(products) != set(files)
    ):
        raise ValueError("run index must list every product")
    expected_tiles = {f"{x}_{y}" for x in range(TILES_X) for y in range(TILES_Y)}
    for tiles in files.values():
        if not isinstance(tiles, dict) or set(tiles) != expected_tiles:
            raise ValueError("run index must list every tile")
        if any(type(size) is not int or size <= 0 for size in tiles.values()):
            raise ValueError("run index must supply positive byte counts")

    return run_record(model, run_id, run, frames, _revision(index)), files


def _download_tile(http: requests.Session, url: str, target: Path, expected: int) -> None:
    received = 0
    with http.get(
        url, timeout=TIMEOUT, stream=True, headers={"Accept-Encoding": "identity"}
    ) as response:
        response.raise_for_status()
        with target.open("wb") as output:
            for chunk in response.iter_content(chunk_size=256 * 1024):
                received += len(chunk)
                if received > expected:
                    break
                output.write(chunk)
    if received != expected:
        raise ValueError(f"{target.parent.name}/{target.name} has an unexpected byte count")


def fetch_previous(
    base_url: str | None,
    manifest: dict | None,
    model: str,
    run_id: str,
    target_version_dir: Path,
) -> dict | None:
    if not base_url:
        return None
    previous = next((entry for entry in _live_runs(manifest, model) if entry["id"] != run_id), None)
    if previous is None:
        return None
    previous_id = previous["id"]
    model_dir = target_version_dir / model
    try:
        relative = run_directory(model, previous)
        index_path = f"{relative}/index.json"
        revision = previous.get("revision")
        model_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".previous-", dir=model_dir) as temporary:
            staged_run = Path(temporary) / previous_id
            staged = staged_run / revision if revision is not None else staged_run
            staged.mkdir(parents=True)
            with requests.Session() as http:
                response = http.get(_asset_url(base_url, index_path), timeout=TIMEOUT)
                response.raise_for_status()
                index = response.json()
                record, files = _validate_index(index, model, previous_id)
                if record.get("revision") != revision:
                    raise ValueError("Run index revision does not match the manifest")
                (staged / "index.json").write_bytes(response.content)
                for product, tiles in files.items():
                    (staged / product).mkdir()
                    for coordinate, size in tiles.items():
                        tile = f"{product}/{coordinate}.webp"
                        _download_tile(http, _asset_url(base_url, f"{relative}/{tile}"), staged / tile, size)
            if revision is not None and run_revision(staged, index) != revision:
                raise ValueError("Retained assets do not match the GFS run revision")
            staged_run.rename(model_dir / previous_id)
        return record
    except (requests.RequestException, ValueError, OSError) as error:
        detail = str(error) if type(error) is ValueError else type(error).__name__
        LOG.warning("Dropping previous %s run %s (%s)", model, previous_id, detail)
        return None
