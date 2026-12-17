"""grib2io I/O boundary. Decode one field once for all configured stations."""

from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kwb.parse.ndfd import (
    GridSpec,
    MaxTPeriod,
    NativeFahrenheitReconstructionError,
    ObjectInfo,
    PointForecast,
    Station,
    containing_cell,
    native_fahrenheit,
    validate_lag,
)


def grid_spec(message) -> GridSpec:
    return GridSpec(
        dict(message.projParameters),
        message.latitudeFirstGridpoint,
        message.longitudeFirstGridpoint,
        message.gridlengthXDirection,
        message.gridlengthYDirection,
        int(message.nx),
        int(message.ny),
        tuple(message.scanModeFlags),
        int(message.gdtn),
    )


def message_period(message) -> MaxTPeriod:
    if (
        message.shortName != "TMAX"
        or message.units != "K"
        or int(message.pdtn) != 8
        or int(message.statisticalProcess) != 2
    ):
        raise ValueError("Expected Kelvin MaxT PDT 4.8 maximum")
    end = datetime(
        message.yearOfEndOfTimePeriod,
        message.monthOfEndOfTimePeriod,
        message.dayOfEndOfTimePeriod,
        message.hourOfEndOfTimePeriod,
        message.minuteOfEndOfTimePeriod,
        message.secondOfEndOfTimePeriod,
        tzinfo=UTC,
    )
    return MaxTPeriod(end - message.duration, end)


def inspect_periods(path: Path) -> tuple[MaxTPeriod, ...]:
    import grib2io

    with grib2io.open(str(path), save_index=False, use_index=False) as messages:
        return tuple(message_period(message) for message in messages)


def validate_station_cell(grid, station, cell):
    from pyproj import Proj

    proj = Proj(grid.projection)
    x0, y0 = proj(grid.first_longitude, grid.first_latitude)
    x, y = proj(station.longitude, station.latitude)
    fx, fy = (x - x0) / grid.dx, (y - y0) / grid.dy
    if not (cell.column - 0.5 <= fx < cell.column + 0.5 and cell.row - 0.5 <= fy < cell.row + 0.5):
        raise ValueError("Grid cell does not contain the requested station")
    lon, lat = proj(x0 + cell.column * grid.dx, y0 + cell.row * grid.dy, inverse=True)
    if (cell.centre_latitude, cell.centre_longitude) != (lat, lon):
        raise ValueError("Grid cell centre differs from its GRIB location")


def extract_points(
    message, obj: ObjectInfo, stations: Sequence[Station], *, lag: timedelta, native_failures=None
):
    import numpy as np

    validate_lag(lag)
    period, grid = message_period(message), grid_spec(message)
    if int(message.drtn) not in (2, 3):
        raise ValueError("Unsupported MaxT packing; toolchain supports complex packing only")
    cells = [containing_cell(grid, s.latitude, s.longitude) for s in stations]
    field = message.data
    if field.shape != (grid.ny, grid.nx):
        raise ValueError("Decoded field shape differs from grid")
    quantum = 2.0**message.binScaleFactor * 10.0 ** (-message.decScaleFactor)
    try:
        for station, cell in zip(stations, cells, strict=True):
            validate_station_cell(grid, station, cell)
            value = field[cell.row, cell.column]
            masked = bool(np.ma.is_masked(value))
            # grib2io applies bitmaps and complex-packing missing values to NaN.
            if message.bitmap is not None and not message.bitmap[cell.row, cell.column]:
                masked = True
            kelvin = float(value) if not masked else float("nan")
            try:
                native = native_fahrenheit(kelvin, quantum, masked=masked)
            except NativeFahrenheitReconstructionError as error:
                if native_failures is None:
                    raise
                native_failures.append(
                    dict(
                        station=station.station,
                        key=obj.key,
                        period_start=period.start.isoformat(),
                        period_end=period.end.isoformat(),
                        kelvin=kelvin,
                        packing_quantum_k=quantum,
                        reason=str(error),
                    )
                )
                continue
            yield PointForecast(
                station,
                obj,
                period,
                cell,
                kelvin,
                (kelvin - 273.15) * 1.8 + 32,
                native,
                quantum,
                obj.filename_time + lag,
            )
    finally:
        message.flush_data()


def decode_grib(
    path: Path,
    obj: ObjectInfo,
    stations: Sequence[Station],
    *,
    lag: timedelta,
    periods: Sequence[MaxTPeriod] | None = None,
    native_failures=None,
) -> Iterator[PointForecast]:
    import grib2io

    validate_lag(lag)
    with grib2io.open(str(path), save_index=False, use_index=False) as messages:
        for message in messages:
            period = message_period(message)
            if periods is None or period in periods:
                yield from extract_points(
                    message, obj, stations, lag=lag, native_failures=native_failures
                )
