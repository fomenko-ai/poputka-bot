from poputka.domain.geo import haversine
from poputka.domain.orders import Order
from poputka.domain.tariffs import Tariff


def estimate(order: Order, tariff: Tariff) -> int | None:
    if order.pickup is None or order.destination is None:
        return None
    return tariff.estimate(haversine(order.pickup, order.destination))


def money(kopecks: int | None) -> str:
    return "не согласована" if kopecks is None else f"{kopecks // 100}.{kopecks % 100:02d} ₽"
