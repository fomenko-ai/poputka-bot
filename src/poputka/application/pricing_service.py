from dataclasses import replace

from poputka.domain.geo import haversine
from poputka.domain.orders import Order
from poputka.domain.tariffs import Tariff


def estimate(order: Order, tariff: Tariff) -> int | None:
    if order.pickup is None or order.destination is None:
        return None
    return tariff.estimate(haversine(order.pickup, order.destination))


def money(kopecks: int | None) -> str:
    return "не согласована" if kopecks is None else f"{kopecks // 100}.{kopecks % 100:02d} ₽"


def estimates(order: Order, tariff: Tariff) -> tuple[int, int] | None:
    if order.pickup is None or order.destination is None:
        return None
    distance = haversine(order.pickup, order.destination)
    return replace(tariff, route_factor="1").estimate(distance), tariff.estimate(distance)


def amount(kopecks: int) -> str:
    return str(kopecks // 100) if kopecks % 100 == 0 else f"{kopecks // 100}.{kopecks % 100:02d}"


def estimate_text(prices: tuple[int, int] | None) -> str:
    if prices is None:
        return "Расчетная стоимость недоступна"
    return f"Расчетная стоимость: {amount(prices[0])} - {amount(prices[1])} ₽"
