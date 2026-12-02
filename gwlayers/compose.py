"""Stage and validate a complete local assets directory for publication."""

import json
import logging
import shutil
from fcntl import LOCK_EX, flock
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import requests
from PIL import Image
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .encoding import product_metadata
from .grid import GRID, atlas_layout
from .models import MODELS
from .radar import CHANNELS, RETENTION, SCALE, SCHEMA, US_SPEC, _previous_snapshots, _retained_index
from .retention import RETENTION as GFS_RETENTION, SCHEMA_VERSION as GFS_SCHEMA
from .retention import TIMEOUT, _asset_url, _download_tile, _utc_time, _valid_id, _validate_index, run_directory, run_revision
from .scales import SCALES
from .source import BuildError


LOG = logging.getLogger(__name__)
TREES = ("gfs", "radar-us", "radar-eu")
GFS_MARKERS = ("v1/gfs", "v1/manifest.json", "v1/scales.json")


def _session():
    """HTTP session that retries transient connection, read and 5xx failures with backoff."""
    session = requests.Session()
    retry = Retry(total=5, connect=5, read=5, status=5, backoff_factor=2, status_forcelist=(429, 500, 502, 503, 504),
                  allowed_methods=("GET", "HEAD"))
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.mount("http://", HTTPAdapter(max_retries=retry))
    return session


def add_compose_parser(commands):
    command = commands.add_parser("compose", help="Validate and combine all three weather-layer trees locally")
    command.add_argument("--out", type=Path, default=Path("public"))
    command.add_argument("--live-base", help="HTTP(S) origin for trees absent from all local inputs")
    command.add_argument("--from-dir", type=Path, action="append", default=[],
                         help="Assets root containing v1/. Repeat to overlay later directories over earlier ones.")
    command.set_defaults(compose_handler=compose)


def _has_local_tree(directory, model):
    markers = GFS_MARKERS if model == "gfs" else (f"v1/{model}",)
    return any((directory / path).exists() for path in markers)


def _stage_json(source, relative, staging, http):
    if isinstance(source, Path):
        raw = (source / relative).read_bytes()
    else:
        with http.get(_asset_url(source, relative), timeout=TIMEOUT, headers={"Cache-Control": "no-cache"}) as response:
            response.raise_for_status()
            raw = response.content
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError(f"{relative} must be a JSON object")
    target = staging / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return value


def _stage_tiles(source, directory, files, layout, staging, http):
    atlas_size = layout["cols"] * layout["cell"], layout["rows"] * layout["cell"]
    for product, tiles in files.items():
        (staging / directory / product).mkdir()
        for key, size in tiles.items():
            relative = f"{directory}/{product}/{key}.webp"
            target = staging / relative
            if isinstance(source, Path):
                shutil.copyfile(source / relative, target)
            else:
                _download_tile(http, _asset_url(source, relative), target, size)
            if target.stat().st_size != size:
                raise ValueError(f"{relative} has an unexpected byte count")
            with target.open("rb") as stream:
                header = stream.read(16)
            with Image.open(target, formats=("WEBP",)) as image:
                if header[12:16] != b"VP8L" or image.mode != "RGB" or image.size != atlas_size:
                    raise ValueError(f"{relative} does not match its lossless RGB atlas layout")
                image.load()


def _stage_gfs(source, staging, http):
    manifest = _stage_json(source, "v1/manifest.json", staging, http)
    if manifest.get("schema") != GFS_SCHEMA or manifest.get("retention") != GFS_RETENTION or set(manifest["models"]) != {"gfs"}:
        raise ValueError("Invalid GFS manifest")
    _utc_time(manifest["updated"])
    attribution = manifest["attribution"]
    if not isinstance(attribution, dict) or not all(
        isinstance(attribution.get(key), str) and attribution[key] for key in ("short", "text", "license", "license_url")
    ) or not attribution["license_url"].startswith("https://"):
        raise ValueError("Invalid GFS attribution")
    records = manifest["models"]["gfs"]["runs"]
    if not isinstance(records, list) or not 1 <= len(records) <= GFS_RETENTION:
        raise ValueError("Invalid GFS manifest retention")
    ids = [record["id"] for record in records]
    if not all(map(_valid_id, ids)) or ids != sorted(set(ids), reverse=True):
        raise ValueError("Invalid GFS manifest run IDs")
    if _stage_json(source, "v1/scales.json", staging, http) != SCALES:
        raise ValueError("GFS scales do not match the v1 producer")

    for record in records:
        directory = run_directory("gfs", record)
        index = _stage_json(source, f"{directory}/index.json", staging, http)
        expected_record, files = _validate_index(index, "gfs", record["id"])
        layout = atlas_layout(expected_record["frame_count"])
        if (
            record != expected_record or index.get("atlas") != layout or index.get("grid") != GRID
            or index.get("products") != product_metadata(MODELS["gfs"])
        ):
            raise ValueError(f"Invalid GFS index for {record['id']}")
        _stage_tiles(source, directory, files, layout, staging, http)
        if "revision" in record and run_revision(staging / directory, index) != record["revision"]:
            raise ValueError(f"GFS assets do not match the revision for {record['id']}")


def _stage_radar(source, spec, staging, http):
    manifest = _stage_json(source, f"{spec.relative}/manifest.json", staging, http)
    if manifest.get("schema") != SCHEMA or manifest.get("retention") != RETENTION or manifest.get("attribution") != spec.attribution:
        raise ValueError("Invalid radar manifest")
    records = _previous_snapshots(manifest, spec)
    ids = [record["id"] for record in records]
    if ids != sorted(set(ids), reverse=True) or _utc_time(manifest["updated"]) < _utc_time(records[0]["latest"]):
        raise ValueError("Invalid radar manifest snapshot times")
    scales = _stage_json(source, f"{spec.relative}/scales.json", staging, http)
    if any(scales.get(key) != value for key, value in SCALE.items()) or scales.get("channels") != CHANNELS:
        raise ValueError("Radar scales do not match the v1 producer")

    for record in records:
        relative = record["index"]
        index = _stage_json(source, relative, staging, http)
        files = _retained_index(index, record, spec)
        if index.get("attribution") != spec.attribution or index.get("scale") != SCALE:
            raise ValueError(f"Invalid radar scale or attribution for {record['id']}")
        if _utc_time(index["created"]) < _utc_time(record["latest"]):
            raise ValueError(f"Invalid radar creation time for {record['id']}")
        _stage_tiles(source, relative.removesuffix("/index.json"), {"radar": files}, index["atlas"], staging, http)


def compose(args):
    from .build import _publish_version
    from .radar_eu import SPEC as eu_spec

    if not args.live_base and not args.from_dir:
        raise BuildError("Use --live-base or one or more --from-dir inputs")
    if args.live_base:
        url = urlsplit(args.live_base)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.query or url.fragment:
            raise BuildError("--live-base must be an HTTP(S) base URL without credentials, query or fragment")
    for directory in args.from_dir:
        if not (directory / "v1").is_dir():
            raise BuildError(f"Local assets input has no v1 directory: {directory}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    lock_path = args.out.parent / f".gwlayers-radar-{args.out.name}.lock"
    with lock_path.open("a") as lock:
        flock(lock, LOCK_EX)
        with TemporaryDirectory(prefix=".gwlayers-compose-", dir=args.out.parent) as temporary, _session() as http:
            staging = Path(temporary)
            for model in TREES:
                source = next((path for path in reversed(args.from_dir) if _has_local_tree(path, model)), args.live_base)
                if source is None:
                    raise BuildError(f"Required {model} tree is missing")
                try:
                    if model == "gfs":
                        _stage_gfs(source, staging, http)
                    else:
                        _stage_radar(source, US_SPEC if model == "radar-us" else eu_spec, staging, http)
                except (AssertionError, BuildError, OSError, KeyError, TypeError, ValueError) as error:
                    raise BuildError(f"Cannot compose required {model} tree: {error}") from error
            _publish_version(staging / "v1", args.out / "v1", staging / "prior-v1")
    LOG.info("Composed GFS, US radar and Europe radar at %s", args.out / "v1")
