"""Discover and decode the anonymous NOAA NODD CONUS reflectivity feed."""

import gzip
import re
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from xml.etree import ElementTree

import requests

from .source import BuildError, TIMEOUT, _retry, iso_time


PRODUCT = "MergedReflectivityQCComposite"
DATASET = f"{PRODUCT}_00.50"
BUCKET = "https://noaa-mrms-pds.s3.amazonaws.com"
FILENAME = re.compile(rf"MRMS_{re.escape(DATASET)}_([0-9]{{8}}-[0-9]{{6}})\.grib2\.gz")
STEP_MINUTES = 10
FRAME_COUNT = 12
NO_ECHO = -99
NO_COVERAGE = -999


@dataclass(frozen=True)
class Observation:
    time: datetime
    path: str | Path


def bin_start(time):
    return time.replace(minute=time.minute // STEP_MINUTES * STEP_MINUTES, second=0, microsecond=0)


def observation_time(path):
    match = FILENAME.fullmatch(Path(path).name)
    if match is None:
        return None
    try:
        return datetime.strptime(match[1], "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _get(url):
    with requests.get(url, timeout=TIMEOUT) as response:
        response.raise_for_status()
        return response.content


def _list_objects(start, end):
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day.date() <= end.date():
        prefix = f"CONUS/{DATASET}/{day:%Y%m%d}/MRMS_{DATASET}_"
        params = {"list-type": 2, "prefix": prefix, "start-after": f"{prefix}{max(start, day):%Y%m%d-%H%M%S}"}
        while True:
            data = _retry(_get, f"{BUCKET}/?{urlencode(params)}")
            try:
                listing = ElementTree.fromstring(data)
            except ElementTree.ParseError as error:
                raise BuildError("Invalid MRMS object listing") from error
            if not listing.tag.endswith("ListBucketResult"):
                raise BuildError("Invalid MRMS object listing")
            for entry in listing.findall("./{*}Contents/{*}Key"):
                if entry.text and entry.text.startswith(prefix):
                    yield entry.text
            if listing.findtext("./{*}IsTruncated") != "true":
                break
            token = listing.findtext("./{*}NextContinuationToken")
            if not token or token == params.get("continuation-token"):
                raise BuildError("Incomplete MRMS object listing")
            params.pop("start-after", None)
            params["continuation-token"] = token
        day += timedelta(days=1)


def select_observations(now, source_root):
    """Select the earliest file in each of the last twelve UTC bins, preserving gaps."""
    start = window_start(now)
    paths = _list_objects(start, now) if source_root is None else source_root.rglob("*.grib2.gz")
    return select_bins(paths, now, observation_time)


def window_start(now):
    return bin_start(now) - timedelta(minutes=STEP_MINUTES * (FRAME_COUNT - 1))


def select_bins(paths, now, get_time):
    start = window_start(now)
    bins = {}
    for path in paths:
        stamp = get_time(path)
        if stamp is not None and start <= stamp <= now:
            key = bin_start(stamp)
            if key not in bins or (stamp, str(path)) < (bins[key].time, str(bins[key].path)):
                bins[key] = Observation(stamp, path)
    return [bins[key] for key in sorted(bins)]


def read_reflectivity(observation):
    """Return values in NW scan order and the GRIB pixel-centre grid geometry."""
    try:
        import eccodes as ec
    except (ImportError, RuntimeError) as error:
        raise BuildError("Install requirements-radar.txt for the ecCodes GRIB2 decoder") from error

    try:
        path = observation.path
        data = path.read_bytes() if isinstance(path, Path) else _retry(_get, f"{BUCKET}/{path}")
        message = gzip.decompress(data)
        if not (
            message.startswith(b"GRIB") and message.endswith(b"7777")
            and int.from_bytes(message[8:16], "big") == len(message)
        ):
            raise ValueError("expected one complete GRIB message")
        handle = ec.codes_new_from_message(message)
        try:
            def number(key):
                return ec.codes_get_long(handle, key)

            parameter = tuple(number(key) for key in ("edition", "discipline", "parameterCategory", "parameterNumber"))
            if parameter != (2, 209, 10, 0):
                raise ValueError(f"expected MRMS {PRODUCT} GRIB2")
            timestamp = datetime(*(number(key) for key in ("year", "month", "day", "hour", "minute", "second")), tzinfo=UTC)
            if timestamp != observation.time or number("forecastTime") != 0:
                raise ValueError("expected an observed GRIB timestamp matching its object name")
            if ec.codes_get_string(handle, "gridType") != "regular_ll" or number("jPointsAreConsecutive") or number("alternativeRowScanning"):
                raise ValueError("unsupported GRIB scan layout")

            nx, ny = number("Ni"), number("Nj")
            dx = ec.codes_get_double(handle, "iDirectionIncrementInDegrees")
            dy = ec.codes_get_double(handle, "jDirectionIncrementInDegrees")
            west = (ec.codes_get_double(handle, "longitudeOfFirstGridPointInDegrees") + 180) % 360 - 180
            north = ec.codes_get_double(handle, "latitudeOfFirstGridPointInDegrees")
            if nx < 2 or ny < 2 or not (dx > 0 and dy > 0):
                raise ValueError("invalid GRIB grid geometry")
            # Map a GRIB bitmap's missing value to the same mask as explicit no-coverage pixels.
            ec.codes_set(handle, "missingValue", NO_COVERAGE)
            # The float32 API does not support all packing types, including JPEG2000.
            values = ec.codes_get_values(handle).reshape(ny, nx)
            if number("iScansNegatively"):
                west -= (nx - 1) * dx
                values = values[:, ::-1]
            if number("jScansPositively"):
                north += (ny - 1) * dy
                values = values[::-1, :]
            return values, west, north, dx, dy
        finally:
            ec.codes_release(handle)
    except (BuildError, OSError, EOFError, ValueError, zlib.error, ec.CodesInternalError) as error:
        raise BuildError(f"Cannot read MRMS frame {iso_time(observation.time)}: {error}") from error
