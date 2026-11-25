from dataclasses import dataclass

import numpy as np


RAIN_TRANSFORM = "log2(1+v)/log2(65)"


@dataclass(frozen=True)
class Channel:
    unit: str
    minimum: int
    maximum: int
    transform: str = "linear"


CHANNELS = {
    "u": Channel("m/s", -40, 40),
    "v": Channel("m/s", -40, 40),
    "gust": Channel("m/s", 0, 51),
    "temp": Channel("°C", -50, 52),
    "rain": Channel("mm/h", 0, 1, RAIN_TRANSFORM),
    "cloud": Channel("%", 0, 100),
}
PRODUCTS = {"wind": ("u", "v", "gust"), "wx": ("temp", "rain", "cloud")}
FIELD_POSITIONS = {
    field: (product_index, channel_index)
    for product_index, fields in enumerate(PRODUCTS.values())
    for channel_index, field in enumerate(fields)
}


def quantise(values, minimum, maximum):
    return np.clip(np.round((values - minimum) / (maximum - minimum) * 255), 0, 255).astype(np.uint8)


def encode(field, values):
    channel = CHANNELS[field]
    if channel.transform == RAIN_TRANSFORM:
        values = np.log2(1 + np.maximum(values, 0)) / np.log2(65)
    return quantise(values, channel.minimum, channel.maximum)


def product_metadata(model):
    variables = {field: name for grid in model.grids for field, name in grid.fields.items()}
    return {
        product: {
            "channels": {
                rgb: {
                    "var": variables[field],
                    "unit": CHANNELS[field].unit,
                    "min": CHANNELS[field].minimum,
                    "max": CHANNELS[field].maximum,
                    "transform": CHANNELS[field].transform,
                }
                for rgb, field in zip("rgb", fields, strict=True)
            },
        }
        for product, fields in PRODUCTS.items()
    }
