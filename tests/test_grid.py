import numpy as np
import pytest

from gwlayers.encoding import encode
from gwlayers.grid import CELL, atlas_layout, pack_atlas, regrid, tile_nodes


@pytest.mark.parametrize(("field", "values", "expected"), [
    ("u", [-45, -40, 0, 40, 45], [0, 0, 128, 255, 255]),
    ("v", [-20, 20], [64, 191]),
    ("gust", [0, 1, 10, 51], [0, 5, 50, 255]),
    ("temp", [-50, -10, 0, 52], [0, 100, 125, 255]),
    ("rain", [-1, 0, 0.1, 1, 4, 64, 90], [0, 0, 6, 42, 98, 255, 255]),
    ("cloud", [0, 10, 50, 100], [0, 26, 128, 255]),
])
def test_quantisation(field, values, expected):
    np.testing.assert_array_equal(encode(field, np.array(values)), expected)


def test_regrid_shared_nodes_and_longitude_wrap():
    source = np.arange(45, dtype=np.float32).reshape(5, 9)
    nodes = regrid(source, -90, 90)
    assert nodes.shape == (721, 1441)
    assert nodes[0, 0] == source[-1, 0]
    assert nodes[-1, 0] == source[0, 0]
    np.testing.assert_array_equal(nodes[:, 0], nodes[:, -1])
    assert nodes[0, -2] == pytest.approx(source[-1, 0] + (source[-1, -1] - source[-1, 0]) * 9 / 1440)
    a, east, south = (nodes[tile_nodes(*tile)] for tile in ((0, 0), (1, 0), (0, 1)))
    assert a.shape == (181, 181)
    np.testing.assert_array_equal(a[:, -1], east[:, 0])
    np.testing.assert_array_equal(a[-1, :], south[0, :])


@pytest.mark.parametrize("missing", [np.nan, np.inf, -np.inf])
def test_regrid_rejects_non_finite_source_cells(missing):
    source = np.zeros((5, 9), dtype=np.float32)
    source[2, 4] = missing
    with pytest.raises(ValueError, match="missing or non-finite"):
        regrid(source, -90, 90)


def test_atlas_layout_and_row_major_order():
    assert atlas_layout(49) == {"cols": 7, "rows": 7, "cell": 181}
    assert atlas_layout(2) == {"cols": 2, "rows": 1, "cell": 181}
    assert atlas_layout(484) == {"cols": 22, "rows": 22, "cell": 181}
    with pytest.raises(AssertionError, match="4096"):
        atlas_layout(485)

    frames = [np.full((CELL, CELL, 3), value, dtype=np.uint8) for value in (1, 2, 3)]
    atlas = pack_atlas(frames, atlas_layout(3))
    assert atlas.shape == (362, 362, 3)
    assert np.all(atlas[:CELL, :CELL] == 1)
    assert np.all(atlas[:CELL, CELL:] == 2)
    assert np.all(atlas[CELL:, :CELL] == 3)
    assert np.all(atlas[CELL:, CELL:] == 0)
