import math
from functools import lru_cache

import numpy as np


RES = 0.25
TILE_DEG = 45
TILES_X = 8
TILES_Y = 4
INTERVALS = int(TILE_DEG / RES)
CELL = INTERVALS + 1
WIDTH = TILES_X * INTERVALS + 1
HEIGHT = TILES_Y * INTERVALS + 1
MAX_ATLAS_SIDE = 4096
GRID = {"res": RES, "tile_deg": TILE_DEG, "node_inclusive": True, "origin": "NW"}


@lru_cache(maxsize=8)
def _regrid_coordinates(shape, latitude_min, latitude_max):
    ny, nx = shape
    latitudes = 90 - np.arange(HEIGHT) * RES
    longitudes = -180 + np.arange(WIDTH) * RES
    # Match the prototype's linear approximation of the Gaussian latitude grid.
    source_latitudes = np.linspace(latitude_min, latitude_max, ny)
    fy = np.interp(latitudes, source_latitudes, np.arange(ny))
    fx = (longitudes + 180) / 360 * nx
    y0 = np.floor(fy).astype(int)
    y1 = np.minimum(y0 + 1, ny - 1)
    x0 = np.floor(fx).astype(int) % nx
    x1 = (x0 + 1) % nx
    return y0, y1, (fy - y0)[:, None], x0, x1, fx - np.floor(fx)


def regrid(values, latitude_min, latitude_max):
    """Interpolate south-to-north source rows onto inclusive northwest-origin nodes."""
    if not np.isfinite(values).all():
        raise ValueError("source grid contains missing or non-finite values")
    y0, y1, wy, x0, x1, wx = _regrid_coordinates(values.shape, latitude_min, latitude_max)
    south = values[y0[:, None], x0] * (1 - wx) + values[y0[:, None], x1] * wx
    north = values[y1[:, None], x0] * (1 - wx) + values[y1[:, None], x1] * wx
    return south * (1 - wy) + north * wy


def tile_nodes(tx, ty):
    x = tx * INTERVALS
    y = ty * INTERVALS
    return slice(y, y + CELL), slice(x, x + CELL)


def atlas_layout(frame_count):
    if frame_count < 1:
        raise ValueError("An atlas needs at least one frame")
    cols = math.isqrt(frame_count - 1) + 1
    rows = (frame_count + cols - 1) // cols
    assert max(cols, rows) * CELL <= MAX_ATLAS_SIDE, "Atlas exceeds 4096 pixels per side"
    return {"cols": cols, "rows": rows, "cell": CELL}


def pack_atlas(frames, layout):
    cols, rows, cell = layout["cols"], layout["rows"], layout["cell"]
    atlas = np.zeros((rows * cell, cols * cell, 3), dtype=np.uint8)
    for i, frame in enumerate(frames):
        y, x = divmod(i, cols)
        atlas[y * cell:(y + 1) * cell, x * cell:(x + 1) * cell] = frame
    return atlas
