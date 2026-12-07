"""Location lane input, GPS validation and distance calculation."""

import math

from ear_contracts.sequential import SequentialRecord

LOCATION_LANE = "location"
LOCATION_KIND = "gps_point"


class InvalidLocationInput(ValueError):
    """A bounded location input error."""


def coordinates(record: SequentialRecord) -> tuple[float, float]:
    lat, lon = record.payload.get("latitude"), record.payload.get("longitude")
    if (
        not isinstance(lat, int | float)
        or isinstance(lat, bool)
        or not isinstance(lon, int | float)
        or isinstance(lon, bool)
        or not -90 <= lat <= 90
        or not -180 <= lon <= 180
    ):
        raise InvalidLocationInput("invalid_coordinates")
    return float(lat), float(lon)


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Haversine approximation on WGS84 coordinates, mean Earth radius in metres."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2
    h += math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371008.8 * 2 * math.asin(math.sqrt(max(0.0, min(1.0, h))))
