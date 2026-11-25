import math


WIND = {
    "product": "wind",
    "unit": "kt",
    "min": 0,
    "max": 55,
    "stops": [
        [0, "#3b4cc0"], [5, "#3d7fd9"], [10, "#39b5d4"], [15, "#4cc9a0"],
        [20, "#d9e05a"], [25, "#f5b041"], [30, "#e0533a"], [35, "#b8264f"],
        [40, "#7a1f8a"], [50, "#f3e8ff"],
    ],
    "log": False,
    "alpha": {"axis": "linear", "points": [[0, 0.55], [30, 0.8]]},
    "ticks": [0, 10, 20, 25, 30, 40, 50],
    "lim": [20, 25],
    "conversions": {
        "kt": {"factor": 1, "offset": 0},
        "mph": {"factor": 1852 / 1609.344, "offset": 0},
        "m·s⁻¹": {"factor": 1852 / 3600, "offset": 0},
    },
}

SCALES = {
    "wind": {
        **WIND,
        "channels": ["r", "g"],
        "decode": "sqrt((80*r/255-40)^2+(80*g/255-40)^2)*3600/1852",
    },
    "gust": {**WIND, "channels": ["b"], "decode": "(51*b/255)*3600/1852"},
    "rain": {
        "product": "wx",
        "channels": ["g"],
        "decode": "65^(g/255)-1",
        "unit": "mm/h",
        "min": 0,
        "max": 64,
        "stops": [
            [0.1, "#9fd8ff"], [0.5, "#4aa8ff"], [1, "#2563eb"], [2, "#22b8a0"],
            [4, "#f2d43a"], [8, "#f59530"], [16, "#e5383b"], [32, "#c026d3"],
            [50, "#ffffff"],
        ],
        "log": True,
        "alpha": {
            "axis": "log2(1+v)",
            "points": [[0.1, 0.55 + 0.3 * math.log2(1.1) / 5], [31, 0.85]],
            "below_first": 0,
        },
        "ticks": [0.1, 0.5, 1, 2, 4, 8, 16, 32],
        "lim": [0.5],
        "conversions": {"mm/h": {"factor": 1, "offset": 0}, "in/h": {"factor": 1 / 25.4, "offset": 0}},
    },
    "temp": {
        "product": "wx",
        "channels": ["r"],
        "decode": "102*r/255-50",
        "unit": "°C",
        "min": -40,
        "max": 50,
        "stops": [
            [-30, "#8e7cc3"], [-20, "#5b5fc7"], [-10, "#3a8fd9"], [0, "#9ed4ec"],
            [10, "#dfe9c4"], [20, "#f6d37a"], [30, "#f08c3e"], [40, "#d6403a"],
            [50, "#8b1d3f"],
        ],
        "log": False,
        "alpha": {"axis": "linear", "points": [[-40, 0.62], [50, 0.62]]},
        "ticks": [-30, -20, -10, 0, 10, 20, 30, 40, 50],
        "lim": [0, 40],
        "conversions": {"°C": {"factor": 1, "offset": 0}, "°F": {"factor": 9 / 5, "offset": 32}},
    },
    "cloud": {
        "product": "wx",
        "channels": ["b"],
        "decode": "100*b/255",
        "unit": "%",
        "min": 0,
        "max": 100,
        "stops": [[0, "#ffffff"], [100, "#ffffff"]],
        "log": False,
        "alpha": {"axis": "linear", "points": [[0, 0], [30, 0.25], [50, 0.42], [75, 0.62], [100, 0.82]]},
        "ticks": [0, 25, 50, 75, 100],
        "lim": [],
        "conversions": {},
    },
}
