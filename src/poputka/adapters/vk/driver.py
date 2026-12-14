from zoneinfo import ZoneInfo

from poputka.application.pricing_service import money
from poputka.domain.geo import haversine
from poputka.domain.orders import Order, status_label


def describe(order: Order, timezone: str, owner: bool) -> str:
    distance = (
        f"{haversine(order.pickup, order.destination):.2f} км по прямой."
        if order.pickup and order.destination
        else "Нет координат.\n\nМаршрут оценивает водитель."
    )
    text = (
        f"Заказ {order.id}\n\nСтатус: {status_label(order.state)}\n\n"
        f"{order.pickup_address} → {order.destination_address}\n\n"
        f"Подача: {order.planned_start.astimezone(ZoneInfo(timezone)):%Y-%m-%d %H:%M %Z}\n\n"
        f"Слот: {order.slot_minutes} мин.\n\n{distance}\n\n"
        f"Согласованная цена: {money(order.agreed_price)}\n\n"
        f"Текущее предложение: {money(order.proposed_price)}\n\n"
        f"Версия предложения: {order.offer_version}\n\n"
        f"Требования: {order.requirements}"
    )
    if order.offer_reason:
        text += f"\n\nПричина предложения: {order.offer_reason}"
    if owner:
        text += f"\n\nТелефон пассажира: {order.passenger_phone}"
        if order.pickup:
            text += f"\n\nКоординаты подачи: {order.pickup.latitude}, {order.pickup.longitude}"
        if order.destination:
            text += (
                f"\n\nКоординаты назначения: {order.destination.latitude}, "
                f"{order.destination.longitude}"
            )
    return text
