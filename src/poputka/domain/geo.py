"""Geographic calculations without external services."""

from dataclasses import dataclass
from math import asin, cos, isfinite, radians, sin, sqrt


@dataclass(frozen=True)
class Coordinates:
    latitude: float
    longitude: float

    def __post_init__(self) -> None:
        if not isfinite(self.latitude) or not -90 <= self.latitude <= 90:
            raise ValueError("Широта должна быть от -90 до 90.")
        if not isfinite(self.longitude) or not -180 <= self.longitude <= 180:
            raise ValueError("Долгота должна быть от -180 до 180.")


def haversine(a: Coordinates, b: Coordinates) -> float:
    """Straight-line distance in kilometers, not driving route length."""
    lat1, lat2 = radians(a.latitude), radians(b.latitude)
    dlat = lat2 - lat1
    dlon = radians(b.longitude - a.longitude)
    h = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return 6371.0088 * 2 * asin(sqrt(min(1.0, max(0.0, h))))


def in_service_area(point: Coordinates, center: Coordinates, radius_km: float) -> bool:
    if not isfinite(radius_km) or radius_km <= 0:
        raise ValueError("Радиус должен быть положительным.")
    return haversine(point, center) <= radius_km
