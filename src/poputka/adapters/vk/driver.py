from poputka.application.order_text import local_time, order_number, route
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
        f"Заказ {order_number(order.id)}\n\nСтатус: {status_label(order.state)}\n\n"
        f"{route(order)}\n\n"
        f"Подача: {local_time(order.planned_start, timezone)}\n\n{distance}\n\n"
        f"Согласованная цена: {money(order.agreed_price)}"
    )
    if order.proposed_price is not None:
        text += f"\n\nТекущее предложение: {money(order.proposed_price)}"
    text += f"\n\nТребования: {order.requirements}"
    if order.offer_reason:
        text += f"\n\nПричина предложения: {order.offer_reason}"
    if owner:
        text += f"\n\nТелефон: {order.passenger_phone}"
        text += f"\n\nПредполагаемая длительность: {order.slot_minutes} мин."
    return text
