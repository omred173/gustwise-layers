"""Verify the deployed origin serves exactly the composed public/v1 trees."""

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

from gwlayers.retention import run_directory

BASE = os.environ["LAYERS_BASE_URL"].rstrip("/")
PUBLIC = Path(os.environ.get("PUBLIC_DIR", "public"))
DEADLINE = 180


def fetch(path, bust=False):
    url = f"{BASE}/{path}" + (f"?verify={time.time_ns()}" if bust else "")
    end, last = time.monotonic() + DEADLINE, "deadline exceeded"
    while time.monotonic() < end:
        try:
            req = urllib.request.Request(url, headers={"Origin": "https://example.invalid", "User-Agent": "gustwise-layers-verify"})
            with urllib.request.urlopen(req, timeout=15) as response:
                if response.status != 200:
                    raise ValueError(f"HTTP {response.status}")
                if response.headers.get("access-control-allow-origin") != "*":
                    raise ValueError("expected wildcard CORS")
                return response.read()
        except Exception as error:  # retry until the deployment propagates
            last = repr(error)
            time.sleep(3)
    raise SystemExit(f"{path}: {last}")


def check_manifest(relative):
    local = (PUBLIC / relative).read_bytes()
    end = time.monotonic() + DEADLINE
    while json.loads(fetch(relative, bust=True)) != json.loads(local):
        if time.monotonic() > end:
            raise SystemExit(f"{relative}: live manifest does not match the deployment")
        time.sleep(3)
    return json.loads(local)


def check_tiles(directory, tiles, product=None, limit=None):
    for i, (key, size) in enumerate(sorted(tiles.items())):
        if limit is not None and i >= limit:
            break
        path = f"{directory}/{product + '/' if product else ''}{key}.webp"
        got = len(fetch(path))
        if got != size:
            raise SystemExit(f"{path}: {got} bytes, expected {size}")


started = time.monotonic()
gfs = check_manifest("v1/manifest.json")
for record in gfs["models"]["gfs"]["runs"][:1]:
    directory = run_directory("gfs", record)
    index = json.loads(fetch(f"{directory}/index.json"))
    for product, tiles in index["files"].items():
        check_tiles(directory, tiles, product, limit=4)
for region in ("radar-us", "radar-eu"):
    manifest = check_manifest(f"v1/{region}/manifest.json")
    snapshot = manifest["snapshots"][0]
    index = json.loads(fetch(snapshot["index"]))
    check_tiles(snapshot["index"].removesuffix("/index.json"), index["files"]["radar"], "radar")
    print(f"{region}: snapshot {snapshot['id']} latest {snapshot['latest']} verified")
print(f"Deployment verification completed in {time.monotonic() - started:.1f}s", file=sys.stderr)
