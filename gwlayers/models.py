from dataclasses import dataclass


SOURCE = "https://openmeteo.s3.amazonaws.com/data_spatial"
GFS_ATTRIBUTION = {
    "short": "NOAA GFS via Open-Meteo open-data, processed by GustWise",
    "text": (
        "NOAA Global Forecast System (GFS) data via Open-Meteo open-data, processed by "
        "GustWise. Regridded, quantised and encoded as tile atlases. Published under "
        "CC BY 4.0. Use of NOAA data does not imply NOAA endorsement."
    ),
    "license": "CC BY 4.0",
    "license_url": "https://creativecommons.org/licenses/by/4.0/",
}


@dataclass(frozen=True)
class SourceGrid:
    name: str
    latitude_min: float
    latitude_max: float
    fields: dict[str, str]


@dataclass(frozen=True)
class Model:
    step_hours: int
    grids: tuple[SourceGrid, ...] = ()
    attribution: dict[str, str] | None = None
    enabled: bool = True
    first_offset_hours: int = 0


MODELS = {
    "gfs": Model(
        step_hours=1,
        first_offset_hours=1,
        attribution=GFS_ATTRIBUTION,
        grids=(
            SourceGrid(
                "ncep_gfs013", -89.912125, 89.912125,
                {
                    "u": "wind_u_component_10m",
                    "v": "wind_v_component_10m",
                    "temp": "temperature_2m",
                    "rain": "precipitation",
                    "cloud": "cloud_cover",
                },
            ),
            SourceGrid("ncep_gfs025", -90, 90, {"gust": "wind_gusts_10m"}),
        ),
    ),
    # TODO: Verify IFS variable names, units, grid geometry and metadata cadence before enabling.
    # TODO: Add ECMWF attribution for IFS and verify DWD inputs and attribution for ICON.
    "ecmwf_ifs025": Model(step_hours=3, enabled=False),
}
