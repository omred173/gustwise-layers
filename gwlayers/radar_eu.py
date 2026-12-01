"""Discover and regrid EUMETNET OPERA CIRRUS observed reflectivity."""

import io
import logging
import math
import os
import re
import time
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

import numpy as np
import requests

from .radar import INTERVALS, MIN_DBZ, RadarSpec, _build_radar, encode_reflectivity
from .radar_source import NO_COVERAGE, NO_ECHO, select_bins, window_start
from .source import BuildError, iso_time


LOG = logging.getLogger(__name__)
PRODUCT = "OPERA-CIRRUS-DBZH"
PRIMARY_S3 = "https://s3.waw3-1.cloudferro.com/openradar-24h"
BACKUP_S3 = "https://object-store.os-api.cci1.ecmwf.int/openradar-24h-backup"
API_BASES = ("https://api.meteogate.eu/eu-eumetnet-weather-radar", "https://radar-backup.meteogate.eu/api")
API_PATH = "/collections/observations/locations/0-20010-0-OPERA"
LIST_TIMEOUT = (3, 8)
OBJECT_TIMEOUT = (4, 15)
API_TIMEOUT = (3, 5)
FILENAME = re.compile(r"OPERA@([0-9]{8}T[0-9]{4})@0@DBZH\.h5")
PROJDEF = "+proj=laea +lat_0=55.0 +lon_0=10.0 +x_0=1950000.0 +y_0=-2100000.0 +units=m +ellps=WGS84"
POLYGON = [[-10.4346, 31.7462], [-39.5358, 67.0228], [57.812, 67.621], [29.421, 31.9877]]
COVERAGE = {"west": -39.5358, "south": 31.7462, "east": 57.812, "north": 67.621, "polygon": POLYGON}
LICENSE_URL = "https://creativecommons.org/licenses/by/4.0/"
ATTRIBUTION = {
    "short": "EUMETNET OPERA / MeteoGate",
    "text": "EUMETNET OPERA maximum-reflectivity composite (CIRRUS) via the Open Radar Data API / MeteoGate, "
            "processed by GustWise, CC BY 4.0. Data reuse does not imply EUMETNET or MeteoGate endorsement.",
    "license": "CC BY 4.0",
    "license_url": LICENSE_URL,
}
SPEC = RadarSpec("radar-eu", PRODUCT, COVERAGE, ATTRIBUTION)
SHAPE = (4400, 3800)
METRES_PER_PIXEL = 1000


def observation_time(path):
    name = path.name if isinstance(path, Path) else unquote(urlsplit(path).path.rsplit("/", 1)[-1])
    match = FILENAME.fullmatch(name)
    if match is None:
        return None
    try:
        stamp = datetime.strptime(match[1], "%Y%m%dT%H%M").replace(tzinfo=UTC)
    except ValueError:
        return None
    return stamp if stamp.minute % 5 == 0 else None


def _list_bucket(base, start, end):
    prefix = f"{start:%Y/%m/%d}/OPERA/COMP/OPERA@{start:%Y%m%dT}"
    params = {"list-type": "2", "prefix": prefix, "start-after": f"{prefix}{start:%H%M}"}
    seen_tokens = set()
    while True:
        with requests.get(base, params=params, timeout=LIST_TIMEOUT) as response:
            response.raise_for_status()
            listing = ElementTree.fromstring(response.content)
        if listing.tag.rsplit("}", 1)[-1] != "ListBucketResult":
            raise ValueError("invalid S3 listing")
        for key in listing.findall("./{*}Contents/{*}Key"):
            if key.text and key.text.startswith(prefix):
                stamp = observation_time(key.text)
                if stamp is not None and start <= stamp <= end:
                    yield f"{base}/{quote(key.text, safe='/@')}"
        if listing.findtext("./{*}IsTruncated") != "true":
            return
        token = listing.findtext("./{*}NextContinuationToken")
        if not token or token in seen_tokens:
            raise ValueError("invalid S3 pagination")
        seen_tokens.add(token)
        params.pop("start-after", None)
        params["continuation-token"] = token


def _object_location(url):
    """Accept only direct CIRRUS download links from the two official S3 buckets."""
    if not isinstance(url, str):
        return None
    for base in (PRIMARY_S3, BACKUP_S3):
        if not url.startswith(f"{base}/"):
            continue
        parsed = urlsplit(url)
        if parsed.query or parsed.fragment:
            return None
        stamp = observation_time(url)
        if stamp is None:
            return None
        key = f"{stamp:%Y/%m/%d}/OPERA/COMP/OPERA@{stamp:%Y%m%dT%H%M}@0@DBZH.h5"
        if unquote(url[len(base) + 1:]) == key:
            return base, key
    return None


def _discover_api(start, end):
    # ORD indexes by the start of the CIRRUS observation interval. Select bins
    # by the observed end time from each download filename, as in the buckets.
    params = {
        "datetime": f"{iso_time(start - timedelta(minutes=10))}/{iso_time(end)}",
        "f": "CoverageJSON", "standard_name": "DBZH", "format": "ODIM", "method": "comp",
    }
    api_key = os.getenv("METEOGATE_API_KEY")
    for index, base in enumerate(API_BASES):
        # The Developer Portal key is for the gateway. Its value never travels
        # in a URL, redirect, bucket request or diagnostic.
        headers = {"Authorization": api_key} if api_key and index == 0 else {}
        try:
            with requests.get(f"{base}{API_PATH}", params=params, headers=headers,
                              timeout=API_TIMEOUT, allow_redirects=False) as response:
                if response.status_code != 200:
                    LOG.info("ORD API returned HTTP %s", response.status_code)
                    continue
                payload = response.json()
            links = payload.get("links") if isinstance(payload, dict) else None
            if not isinstance(links, list):
                continue
            available = [
                link["href"] for link in links
                if isinstance(link, dict) and _object_location(link.get("href")) is not None
                and start <= observation_time(link["href"]) <= end
            ]
            if available:
                return available
        except (requests.RequestException, ValueError) as error:
            LOG.info("ORD API unavailable (%s)", type(error).__name__)
    return []


def _discover(start, end):
    paths = []
    day = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while day.date() <= end.date():
        day_start = max(start, day)
        day_end = min(end, day + timedelta(days=1) - timedelta(microseconds=1))
        for bucket in (PRIMARY_S3, BACKUP_S3):
            try:
                matches = list(_list_bucket(bucket, day_start, day_end))
            except (requests.RequestException, ValueError, ElementTree.ParseError) as error:
                LOG.info("CIRRUS bucket listing unavailable (%s)", type(error).__name__)
                continue
            if matches:
                paths.extend(matches)
                break
        else:
            paths.extend(_discover_api(day_start, day_end))
        day += timedelta(days=1)
    return paths


def select_observations(now, source_root):
    paths = _discover(window_start(now), now) if source_root is None else source_root.rglob("*.h5")
    return select_bins(paths, now, observation_time)


def _fetch_object(url):
    location = _object_location(url)
    if location is None:
        raise BuildError("CIRRUS object is outside the official buckets")
    base, key = location
    bases = (PRIMARY_S3, BACKUP_S3) if base == PRIMARY_S3 else (BACKUP_S3,)
    for bucket in bases:
        try:
            with requests.get(f"{bucket}/{quote(key, safe='/@')}", timeout=OBJECT_TIMEOUT, allow_redirects=False) as response:
                if response.status_code == 200:
                    return response.content
                LOG.info("CIRRUS object returned HTTP %s", response.status_code)
        except requests.RequestException as error:
            LOG.info("CIRRUS object unavailable (%s)", type(error).__name__)
    raise BuildError("Unable to download the CIRRUS reflectivity object")


def _text(attrs, key):
    value = attrs[key]
    return value.decode("ascii") if isinstance(value, bytes) else str(value)


@lru_cache(maxsize=4)
def _validate_grid(projdef, corners, width, height, xscale, yscale):
    from pyproj import CRS

    if (
        (height, width) != SHAPE
        or (xscale, yscale) != (METRES_PER_PIXEL, METRES_PER_PIXEL)
        or not np.allclose(corners, POLYGON, rtol=0, atol=.0001)
        or not CRS.from_proj4(projdef).equals(CRS.from_proj4(PROJDEF))
    ):
        raise BuildError("Unexpected CIRRUS composite grid")


def read_reflectivity(observation):
    """Validate the ODIM metadata and return stored samples with their encoding."""
    try:
        import h5py
        from pyproj.exceptions import ProjError
    except ImportError as error:
        raise BuildError("Install requirements-radar-eu.txt for the CIRRUS ODIM decoder") from error

    path = observation.path
    try:
        source = path if isinstance(path, Path) else io.BytesIO(_fetch_object(path))
        with h5py.File(source, "r") as radar:
            root = radar["what"].attrs
            product = radar["dataset1/what"].attrs
            encoding = radar["dataset1/data1/what"].attrs
            where = radar["where"].attrs
            end = datetime.strptime(_text(product, "enddate") + _text(product, "endtime"), "%Y%m%d%H%M%S")
            start = datetime.strptime(_text(product, "startdate") + _text(product, "starttime"), "%Y%m%d%H%M%S")
            if (
                _text(root, "object") != "COMP" or _text(product, "product") != "MAX"
                or "CIRRUS" not in _text(product, "prodname").upper()
                or _text(encoding, "quantity") != "DBZH"
                or end.replace(tzinfo=UTC) != observation.time
                or not timedelta(0) < end - start <= timedelta(minutes=10)
            ):
                raise BuildError("Unexpected CIRRUS DBZH observation metadata")
            how = radar.get("how")
            if how is not None and "license" in how.attrs and LICENSE_URL not in _text(how.attrs, "license"):
                raise BuildError("Unexpected CIRRUS data licence")
            corners = tuple((float(where[key + "_lon"]), float(where[key + "_lat"])) for key in ("LL", "UL", "UR", "LR"))
            _validate_grid(_text(where, "projdef"), corners, where["xsize"], where["ysize"], where["xscale"], where["yscale"])
            samples = radar["dataset1/data1/data"]
            if samples.shape != SHAPE or samples.dtype.kind not in "uif":
                raise BuildError("Unexpected CIRRUS DBZH sample layout")
            gain, offset, no_data, undetect = (float(encoding[key]) for key in ("gain", "offset", "nodata", "undetect"))
            if not all(map(math.isfinite, (gain, offset, no_data, undetect))) or gain <= 0 or no_data == undetect:
                raise BuildError("Unexpected CIRRUS DBZH sample encoding")
            return samples[:], gain, offset, no_data, undetect
    except (OSError, KeyError, TypeError, ValueError, ProjError) as error:
        raise BuildError(f"Invalid CIRRUS ODIM frame ({type(error).__name__})") from error


@lru_cache(maxsize=1)
def _source_coordinates():
    from pyproj import Transformer

    grid = SPEC.grid
    lon = grid["west"] + np.arange(SPEC.tiles_x * INTERVALS + 1) * grid["res"]
    lat = grid["north"] - np.arange(SPEC.tiles_y * INTERVALS + 1) * grid["res"]
    xx, yy = np.broadcast_arrays(lon, lat[:, None])
    polygon = np.ones(xx.shape, dtype=bool)
    for (x1, y1), (x2, y2) in zip(POLYGON, POLYGON[1:] + POLYGON[:1], strict=True):
        # The corners run clockwise. Assign polygon-edge nodes to the coverage.
        polygon &= (x2 - x1) * (yy - y1) - (y2 - y1) * (xx - x1) <= 1e-8
    transformer = Transformer.from_crs("EPSG:4326", PROJDEF, always_xy=True)
    x, y = transformer.transform(xx[polygon], yy[polygon])
    # The ODIM NW corner transforms to (0, 0) metres. The x/y scales and
    # dimensions describe outer edges. Flooring picks the nearest pixel centre.
    ix = np.floor(x / METRES_PER_PIXEL).astype(np.int32)
    iy = np.floor(-y / METRES_PER_PIXEL).astype(np.int32)
    ny, nx = SHAPE
    inside = (ix >= 0) & (ix < nx) & (iy >= 0) & (iy < ny)
    polygon[polygon] = inside
    return polygon, iy[inside], ix[inside]


def regrid_reflectivity(samples, gain, offset, no_data, undetect):
    covered, rows, cols = _source_coordinates()
    stored = samples[rows, cols]
    dbz = np.maximum(stored * gain + offset, MIN_DBZ)
    dbz[stored == undetect] = NO_ECHO
    dbz[(stored == no_data) | ~np.isfinite(stored)] = NO_COVERAGE
    result = np.full(covered.shape, NO_COVERAGE, dtype=np.float32)
    result[covered] = dbz
    return result


def prepare_frame(observation, target):
    start = time.perf_counter()
    rgb = encode_reflectivity(regrid_reflectivity(*read_reflectivity(observation)))
    np.save(target, rgb)
    return time.perf_counter() - start


def build_radar_eu(args):
    return _build_radar(args, SPEC, select_observations, prepare_frame)
