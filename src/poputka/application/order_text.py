from datetime import datetime
from zoneinfo import ZoneInfo

from poputka.application.pricing_service import estimate_text
from poputka.domain.orders import Order

# Short UI labels for Russian time zones; ZoneInfo handles time conversion.
RUSSIAN_TIMEZONE_LABELS = {
    "Europe/Kaliningrad": "КЛН",
    "Europe/Moscow": "МСК",
    "Europe/Kirov": "МСК",
    "Europe/Volgograd": "МСК",
    "Europe/Simferopol": "МСК",
    "Europe/Astrakhan": "САМ",
    "Europe/Saratov": "САМ",
    "Europe/Ulyanovsk": "САМ",
    "Europe/Samara": "САМ",
    "Asia/Yekaterinburg": "ЕКБ",
    "Asia/Omsk": "ОМСК",
    "Asia/Novosibirsk": "КРСК",
    "Asia/Barnaul": "КРСК",
    "Asia/Tomsk": "КРСК",
    "Asia/Novokuznetsk": "КРСК",
    "Asia/Krasnoyarsk": "КРСК",
    "Asia/Irkutsk": "ИРК",
    "Asia/Chita": "ЯКТ",
    "Asia/Yakutsk": "ЯКТ",
    "Asia/Khandyga": "ЯКТ",
    "Asia/Vladivostok": "ВЛД",
    "Asia/Ust-Nera": "ВЛД",
    "Asia/Magadan": "МАГ",
    "Asia/Sakhalin": "МАГ",
    "Asia/Srednekolymsk": "МАГ",
    "Asia/Kamchatka": "КАМЧ",
    "Asia/Anadyr": "КАМЧ",
}


def order_number(order_id: str) -> str:
    return order_id[-8:]


def local_time(value: datetime, timezone: str) -> str:
    local = value.astimezone(ZoneInfo(timezone))
    zone = RUSSIAN_TIMEZONE_LABELS.get(timezone)
    if zone is None:
        offset = local.strftime("%z")
        zone = f"UTC{offset[:3]}:{offset[3:]}"
    return f"{local:%d.%m.%Y в %H:%M} ({zone})"


def route(order: Order) -> str:
    return f"📍 Откуда: {order.pickup_address}\n\n🏁 Куда: {order.destination_address}"


def arrival_text(order: Order, timezone: str) -> str:
    if not order.preorder and order.approach_minutes is None and order.agreed_price is None:
        return "Время подачи уточняется."
    return f"Подача: {local_time(order.planned_start, timezone)}"


def conflict_text(order: Order, conflicts: list[Order], timezone: str) -> str:
    def description(item: Order, heading: str) -> str:
        return (
            f"{heading} {order_number(item.id)}\n\n{route(item)}\n\n"
            f"{arrival_text(item, timezone)}\n\n"
            f"Занятость с: {local_time(item.busy_start, timezone)}\n\n"
            f"Предполагаемая длительность: {item.slot_minutes} мин. — "
            f"до {local_time(item.planned_end, timezone)}"
        )

    parts = [
        "⚠️ Время заказа пересекается с другим заказом.",
        description(order, "Новый заказ"),
    ]
    for other in conflicts:
        start = max(order.busy_start, other.busy_start)
        end = min(order.planned_end, other.planned_end)
        minutes = (end - start).total_seconds() / 60
        parts.extend(
            [
                description(other, "Подтверждённый заказ"),
                f"Пересечение: {local_time(start, timezone)} — "
                f"{local_time(end, timezone)} — {minutes:g} мин.",
            ]
        )
    return "\n\n".join(parts)


CORRECTION_FIELDS = {
    "pickup_address": "Адрес подачи",
    "destination_address": "Адрес назначения",
    "passenger_phone": "Телефон пассажира",
    "other": "Другое",
}


def corrections_text(events: list[dict], timezone: str) -> str:
    parts = []
    for event in events:
        if event["kind"] != "LEGAL_CORRECTION":
            continue
        data = event["data"]
        parts.append(
            f"📝 Исправление — {CORRECTION_FIELDS[data['field']].lower()}\n\n"
            f"{data['value']}\n\nОснование: {data['reason']}\n\n"
            f"Дата исправления: {local_time(datetime.fromisoformat(event['at']), timezone)}"
        )
    return "\n\n".join(parts)


def creation_body(order: Order, timezone: str, prices: tuple[int, int] | None, owner: bool) -> str:
    parts = [route(order), arrival_text(order, timezone)]
    if owner:
        parts.extend(
            [
                f"Требования: {order.requirements}",
                f"Телефон: {order.passenger_phone}",
                f"Предполагаемая длительность: {order.slot_minutes} мин.",
            ]
        )
    parts.extend(
        [
            estimate_text(prices),
            "Предложите пассажиру стоимость поездки." if owner else "Ждем ответа от водителя.",
        ]
    )
    return "\n\n".join(parts)
