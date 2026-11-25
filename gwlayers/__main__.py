import argparse
import logging
import os
from pathlib import Path

from .build import build
from .models import MODELS
from .source import BuildError, parse_time


PREVIOUS_BASE = "https://gustwise-layers.omerd-7cf.workers.dev"


def _options():
    parser = argparse.ArgumentParser(description="Build GustWise weather-layer assets")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("build", help="Build tile atlases and publishable metadata")
    command.add_argument("--model", choices=MODELS, default="gfs")
    command.add_argument("--out", type=Path, default=Path("public"))
    command.add_argument("--hours", type=int, default=48, help="Inclusive forecast horizon in hours")
    command.add_argument("--source-root", type=Path, help="Local mirror containing data_spatial/")
    command.add_argument("--frames", nargs="+", help="Explicit ISO valid times, separated by spaces or commas")
    previous = command.add_mutually_exclusive_group()
    previous.add_argument("--previous-base", default=os.getenv("LAYERS_BASE_URL") or PREVIOUS_BASE)
    previous.add_argument("--no-previous", action="store_true")
    command.add_argument("--force", action="store_true", help="Allow builds for runs older than 18 hours")
    command.add_argument("--rebuild", action="store_true", help="Rebuild a run already listed in the live manifest")
    command.add_argument("--run", metavar="YYYYMMDDHH", help="Require this run in both latest metadata files")
    cpu_count = getattr(os, "process_cpu_count", os.cpu_count)
    command.add_argument("--workers", type=int, default=cpu_count() or 1)
    command.add_argument("--webp-method", type=int, choices=range(7), default=6)
    args = parser.parse_args()
    if args.workers < 1 or args.hours < 0:
        parser.error("--workers must be positive and --hours must be nonnegative")
    if args.frames:
        try:
            args.frames = [parse_time(frame) for group in args.frames for frame in group.split(",")]
        except ValueError as error:
            parser.error(str(error))
    return args


def _report(run_id, timings):
    if output := os.getenv("GITHUB_OUTPUT"):
        with open(output, "a", encoding="utf-8") as stream:
            print(f"skip={str(timings is None).lower()}", file=stream)
            if run_id is not None:
                print(f"run_id={run_id}", file=stream)
            if timings is not None:
                print(f"wall_time_seconds={timings['total_wall']:.2f}", file=stream)
    if timings is None:
        return
    frames = timings["frames"]
    lines = [
        f"### Processing timings for `{run_id}`",
        "",
        f"- Frame stage wall time: {timings['frames_wall']:.2f} s for {len(frames)} frames",
        f"- Atlas stage wall time: {timings['atlases_wall']:.2f} s",
        f"- Total build wall time: {timings['total_wall']:.2f} s",
        "",
        "| Valid time | Frame wall time (s) |",
        "| --- | ---: |",
        *(f"| {frame} | {seconds:.2f} |" for frame, seconds in frames.items()),
        "",
    ]
    print("\n".join(lines))
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as stream:
            print("\n".join(lines), file=stream)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    args = _options()
    try:
        run_id, timings = build(args)
    except (BuildError, OSError, ValueError, KeyError, OverflowError, AssertionError) as error:
        logging.error("%s", error)
        return 1
    _report(run_id, timings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
