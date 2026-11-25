import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import requests

from .models import SOURCE


LOG = logging.getLogger(__name__)
TIMEOUT = (10, 60)


class BuildError(Exception):
    """Data or options that prevent publishing a run."""


def parse_time(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"Time needs a UTC offset: {value}")
    return parsed.astimezone(UTC)


def iso_time(value):
    return value.isoformat(timespec="seconds").replace("+00:00", "Z")


def _retry(operation, url):
    for attempt in range(4):
        try:
            return operation(url)
        except (requests.RequestException, BuildError) as error:
            permanent = False
            if isinstance(error, requests.HTTPError) and error.response is not None:
                status = error.response.status_code
                permanent = 400 <= status < 500 and status not in (408, 429)
            if attempt == 3 or permanent:
                raise BuildError(f"Cannot download {url}: {error}") from error
            delay = 2**attempt
            LOG.warning("Retrying %s in %ss (%s)", url, delay, error)
            time.sleep(delay)


def _fetch_json(url):
    with requests.get(url, timeout=TIMEOUT) as response:
        response.raise_for_status()
        return response.json()


def read_metadata(grid, source_root):
    relative = f"{grid.name}/latest.json"
    if source_root is None:
        metadata = _retry(_fetch_json, f"{SOURCE}/{relative}")
    else:
        metadata = json.loads((source_root / "data_spatial" / relative).read_text(encoding="utf-8"))
    if not isinstance(metadata, dict):
        raise BuildError(f"Invalid metadata for {grid.name}")
    return metadata


def completed_run(metadata):
    if any(entry.get("completed") is not True for entry in metadata):
        return None
    runs = {parse_time(entry["reference_time"]) for entry in metadata}
    if len(runs) != 1:
        return None
    run = runs.pop()
    if run.minute or run.second or run.microsecond:
        raise BuildError("The reference time must be on a UTC hour")
    return run


def select_frames(model, metadata, run, hours, requested):
    first_offset = model.first_offset_hours
    start = run + timedelta(hours=first_offset)
    available = []
    for grid, entry in zip(model.grids, metadata, strict=True):
        missing = set(grid.fields.values()).difference(entry["variables"])
        if missing:
            raise BuildError(f"{grid.name} metadata is missing variables: {', '.join(sorted(missing))}")
        available.append({parse_time(value) for value in entry["valid_times"]})

    if requested:
        frames = sorted(set(requested))
        if frames[0] < start:
            raise BuildError(f"Explicit frames must be on or after {iso_time(start)}")
        if frames[-1] > frames[0] + timedelta(hours=hours):
            raise BuildError("Explicit frames must fit within --hours")
        for grid, times in zip(model.grids, available, strict=True):
            if not set(frames) <= times:
                raise BuildError(f"An explicit frame is absent from {grid.name} metadata")
        return frames

    end = run + timedelta(hours=hours)
    if end < start:
        raise BuildError(f"--hours must be at least {first_offset} for this model's default frame selection")
    windows = [{time for time in times if start <= time <= end} for times in available]
    if any(window != windows[0] for window in windows[1:]):
        raise BuildError("Source metadata disagree on valid times in the selected horizon")
    # Require all nominal frame times in the default range. Extended forecasts may use a coarser cadence.
    expected = {
        run + timedelta(hours=i) for i in range(first_offset, min(hours, 48) + 1, model.step_hours)
    }
    if not windows[0] or not expected <= windows[0]:
        raise BuildError("The source is missing forecast times in the selected horizon")
    return sorted(windows[0])


def frame_relative_path(grid_name, run, frame):
    return Path(grid_name) / run.strftime("%Y/%m/%d/%H00Z") / frame.strftime("%Y-%m-%dT%H%M.om")


def get_frame_path(grid_name, run, frame, source_root, download_dir):
    relative = frame_relative_path(grid_name, run, frame)
    if source_root is not None:
        path = source_root / "data_spatial" / relative
        if not path.is_file():
            raise BuildError(f"Frame file is absent from the local mirror: {path}")
        return path

    def download(url):
        with requests.get(url, stream=True, timeout=TIMEOUT, headers={"Accept-Encoding": "identity"}) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise BuildError(f"Expected a full-file response, received HTTP {response.status_code}")
            length = response.headers.get("Content-Length", "")
            if not length.isdecimal() or int(length) == 0:
                raise BuildError("Missing or invalid Content-Length")
            expected = int(length)
            size = 0
            with path.open("wb") as output:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    size += len(chunk)
                    if size > expected:
                        raise BuildError("Response is larger than Content-Length")
                    output.write(chunk)
            if size != expected:
                raise BuildError(f"Expected {expected} bytes from Content-Length, received {size}")

    path = download_dir / f"{grid_name}.om"
    _retry(download, f"{SOURCE}/{relative.as_posix()}")
    return path
