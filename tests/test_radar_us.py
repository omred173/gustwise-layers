import gzip
import json
import tempfile
import unittest
from datetime import timedelta
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import numpy as np
from PIL import Image

from gwlayers import radar, radar_source
from gwlayers.source import BuildError, iso_time, parse_time


BASE = parse_time("2024-12-01T00:00:39Z")


def radar_file(root, time):
    day = root / f"{time:%Y%m%d}"
    day.mkdir(exist_ok=True)
    return day / f"MRMS_{radar_source.DATASET}_{time:%Y%m%d-%H%M%S}.grib2.gz"


class RadarSourceTest(unittest.TestCase):
    def test_twelve_bins_multiple_files_gap_future_and_midnight(self):
        now = BASE + timedelta(minutes=36)
        with tempfile.TemporaryDirectory() as workspace:
            root = Path(workspace)
            for step in range(-9, 5):
                if step != -3:
                    for offset in (0, 2, 4):
                        radar_file(root, BASE + timedelta(minutes=step * 10 + offset)).touch()
            (root / "MRMS_MergedReflectivityQCComposite.latest.grib2.gz").touch()
            selected = radar_source.select_observations(now, root)
            self.assertEqual([item.time for item in selected], [
                BASE + timedelta(minutes=step * 10) for step in range(-8, 4) if step != -3
            ])
            radar_file(root, BASE - timedelta(minutes=30)).touch()
            self.assertEqual(len(radar_source.select_observations(now, root)), 12)

    def test_nodd_listing_uses_dated_prefix_and_pagination(self):
        start = parse_time("2024-11-30T22:20:00Z")
        end = BASE
        keys = [f"CONUS/{radar_source.DATASET}/{stamp:%Y%m%d}/"
                f"MRMS_{radar_source.DATASET}_{stamp:%Y%m%d-%H%M%S}.grib2.gz"
                for stamp in (start, start + timedelta(minutes=2), end)]
        replies = [
            f"<ListBucketResult xmlns='http://s3.amazonaws.com/doc/2006-03-01/'>"
            f"<Contents><Key>{key}</Key></Contents>"
            + ("<IsTruncated>true</IsTruncated><NextContinuationToken>page</NextContinuationToken>"
               if index == 0 else "<IsTruncated>false</IsTruncated>")
            + "</ListBucketResult>"
            for index, key in enumerate(keys)
        ]
        with patch.object(radar_source, "_get", side_effect=replies) as get:
            self.assertEqual(list(radar_source._list_objects(start, end)), keys)
        queries = [parse_qs(urlparse(call.args[0]).query) for call in get.call_args_list]
        self.assertEqual(queries[0]["start-after"], [keys[0].removesuffix(".grib2.gz")])
        self.assertEqual(queries[1]["continuation-token"], ["page"])
        self.assertNotIn("start-after", queries[1])
        self.assertIn("20241201", queries[2]["prefix"][0])

    @unittest.skipUnless(find_spec("eccodes"), "ecCodes is optional for the GFS-only environment")
    def test_real_gzipped_grib_decoder_preserves_product_specific_sentinels(self):
        import eccodes as ec

        with tempfile.TemporaryDirectory() as workspace:
            file = radar_file(Path(workspace), BASE)
            handle = ec.codes_grib_new_from_samples("regular_ll_sfc_grib2")
            try:
                for key, value in {
                    "Ni": 3, "Nj": 2, "discipline": 209, "parameterCategory": 10, "parameterNumber": 0,
                    "dataDate": 20241201, "dataTime": 0, "second": 39, "forecastTime": 0,
                    "latitudeOfFirstGridPointInDegrees": 54.995, "latitudeOfLastGridPointInDegrees": 54.985,
                    "longitudeOfFirstGridPointInDegrees": 230.005, "longitudeOfLastGridPointInDegrees": 230.025,
                    "iDirectionIncrementInDegrees": .01, "jDirectionIncrementInDegrees": .01,
                    "iScansNegatively": 0, "jScansPositively": 0,
                }.items():
                    ec.codes_set(handle, key, value)
                expected = [[-999, -99, -3], [12, 42, 78]]
                ec.codes_set_values(handle, np.array(expected).ravel())
                file.write_bytes(gzip.compress(ec.codes_get_message(handle)))
            finally:
                ec.codes_release(handle)
            values, west, north, dx, dy = radar_source.read_reflectivity(radar_source.Observation(BASE, file))
            np.testing.assert_allclose(values, expected, atol=.001)
            np.testing.assert_allclose([west, north, dx, dy], [-129.995, 54.995, .01, .01])


class RadarAssetsTest(unittest.TestCase):
    def test_encoding_and_no_coverage(self):
        values = np.array([-999, -99, np.nan, -50, -3, 10, 40, 80, 100])
        rgb = radar.encode_reflectivity(values)
        self.assertEqual(rgb[:4].tolist(), [[0, 0, 0], [0, 255, 0], [0, 0, 0], [1, 255, 0]])
        self.assertTrue(np.all(rgb[4:, 1] == 255))
        self.assertTrue(np.all(rgb[:, 2] == 0))
        np.testing.assert_allclose(rgb[4:8, 0] * (110 / 255) - 30, values[4:8], atol=.22)
        self.assertEqual(rgb[-1, 0], 255)

    def test_grid_masks_padding_without_blending_no_coverage(self):
        # The broadcast keeps this representative 1 km grid small in memory.
        raw = np.broadcast_to(np.array([radar_source.NO_COVERAGE, 45, *([20] * 6998)], dtype=np.int16), (3500, 7000))
        values = radar.regrid_reflectivity(raw, -129.995, 54.995, .01, .01)
        self.assertEqual(values.shape, (2001, 3501))
        self.assertEqual(values[0, 0], radar_source.NO_COVERAGE)
        self.assertEqual(values[0, 1], 20)
        self.assertEqual(values[1750, -1], 20)
        self.assertTrue(np.all(values[1751:] == radar_source.NO_COVERAGE))
        self.assertEqual(radar.radar_atlas_layout(12), {"cols": 4, "rows": 3, "cell": 501})

    def setUp(self):
        workspace = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = workspace / "source"
        source.mkdir()
        self.args = SimpleNamespace(out=workspace / "public", source_root=source, previous_base=None,
                                    workers=1, webp_method=1, at=BASE + timedelta(seconds=40))
        self.tree = self.args.out / "v1" / "radar-us"

    def _place(self, time, marker=b"observation"):
        radar_file(self.args.source_root, time).write_bytes(marker)

    @staticmethod
    def _prepare_fixture(observation, target):
        if observation.path.read_bytes() != b"observation":
            raise BuildError("Fixture is unreadable")
        frame = np.zeros((2001, 3501, 3), dtype=np.uint8)
        frame[0, :2] = [[0, 255, 0], [200, 255, 0]]
        np.save(target, frame)
        return 0.0

    def _build(self):
        with patch.object(radar, "_prepare_frame", side_effect=self._prepare_fixture):
            return radar.build_radar(self.args)

    def _manifest(self):
        return json.loads((self.tree / "manifest.json").read_bytes())

    def test_manifest_index_lossless_atlases_retention_and_gfs_siblings(self):
        forecast = self.tree.parent / "gfs" / "2024120100" / "wind" / "0_0.webp"
        forecast.parent.mkdir(parents=True)
        forecast.write_bytes(b"gfs atlas")
        manifest_file = self.tree.parent / "manifest.json"
        manifest_file.write_bytes(b"gfs manifest")
        (self.tree.parent / "scales.json").write_bytes(b"gfs scales")
        self._place(BASE - timedelta(minutes=20))
        self._place(BASE - timedelta(minutes=10), b"unreadable historical frame")
        self._place(BASE)

        self.assertEqual(self._build()[0], "202412010000")
        manifest = self._manifest()
        self.assertEqual((manifest["schema"], manifest["model"], manifest["kind"], manifest["retention"]),
                         (1, "radar-us", "observed", 2))
        self.assertEqual(manifest["attribution"]["short"], "NOAA MRMS")
        record = manifest["snapshots"][0]
        self.assertEqual(record, {
            "id": "202412010000", "latest": iso_time(BASE), "frames_first": "2024-11-30T23:40:39Z",
            "frame_count": 2, "index": "v1/radar-us/202412010000/index.json",
        })
        index_path = self.args.out / record["index"]
        index = json.loads(index_path.read_bytes())
        self.assertEqual(index["frames"], [record["frames_first"], record["latest"]])
        self.assertEqual(index["product"], radar_source.PRODUCT)
        self.assertTrue(index["noForecast"])
        self.assertEqual(index["grid"], radar.GRID)
        self.assertEqual(index["coverage"], radar.COVERAGE)
        self.assertEqual(index["atlas"], {"cols": 2, "rows": 1, "cell": 501})
        self.assertEqual(index["channels"]["g"], {"covered": 255, "no_coverage": 0})
        self.assertEqual(index["scale"]["alpha"]["below_first"], 0)
        self.assertEqual(json.loads((self.tree / "scales.json").read_bytes())["unit"], "dBZ")
        tiles = index["files"]["radar"]
        self.assertEqual(set(tiles), set(radar.TILES))
        atlas = index_path.parent / "radar" / "0_0.webp"
        self.assertEqual(tiles["0_0"], atlas.stat().st_size)
        with Image.open(atlas) as image:
            self.assertEqual(image.size, (1002, 501))
            self.assertEqual(image.getpixel((0, 0)), (0, 255, 0))
            self.assertEqual(image.getpixel((1, 0)), (200, 255, 0))
            self.assertEqual(image.getpixel((2, 0)), (0, 0, 0))
            self.assertEqual(image.getpixel((501, 0)), (0, 255, 0))
        self.assertIsNone(self._build()[1])

        for minutes in (10, 20):
            time = BASE + timedelta(minutes=minutes)
            self._place(time)
            self.args.at = time + timedelta(seconds=40)
            _, timings = self._build()
            self.assertEqual(timings["reused_frames"], minutes // 10 + 1)
            self.assertEqual(list(timings["frames"]), [iso_time(time)])
        self.assertEqual([record["id"] for record in self._manifest()["snapshots"]], ["202412010020", "202412010010"])
        self.assertFalse(index_path.exists())
        self.assertEqual(forecast.read_bytes(), b"gfs atlas")
        self.assertEqual(manifest_file.read_bytes(), b"gfs manifest")
        self.assertEqual((self.tree.parent / "scales.json").read_bytes(), b"gfs scales")

    def test_latest_unreadable_preserves_published_manifest(self):
        self._place(BASE)
        self._build()
        original = (self.tree / "manifest.json").read_bytes()
        latest = BASE + timedelta(minutes=10)
        self._place(latest, b"unreadable latest frame")
        self.args.at = latest + timedelta(seconds=40)
        with self.assertRaisesRegex(BuildError, "Latest radar frame is unreadable"):
            self._build()
        self.assertEqual((self.tree / "manifest.json").read_bytes(), original)
        self.assertFalse((self.tree / "202412010010").exists())
