from decimal import ROUND_CEILING, Decimal

from poputka.domain.geo import haversine
from poputka.domain.orders import Order


def estimate_duration(order: Order, route_factor: str, speed_kmh: int) -> int | None:
    if order.pickup is None or order.destination is None:
        return None
    distance = Decimal(str(haversine(order.pickup, order.destination)))
    minutes = distance * Decimal(route_factor) / Decimal(speed_kmh) * 60
    return max(1, int(minutes.to_integral_value(rounding=ROUND_CEILING)))
