from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from poputka.adapters.vk.setup import Dialog
from poputka.application.order_service import NewOrder
from poputka.domain.geo import Coordinates
from poputka.domain.phone import normalize_phone

PROMPTS = [
    "Точка подачи: укажите адрес или отправьте геопозицию VK.\n\nПример: Москва, Тверская улица, 1",
    "Точка назначения: укажите адрес или отправьте геопозицию VK.\n\nПример: Москва, Арбат, 10",
    "Телефон пассажира (для журнала заказов).\n\nПример: +7 999 123-45-67\n8 999 123-45-67",
    "Дополнительные требования к перевозке (дети, кресла, доступность) или «Нет».\n\n"
    "Укажите только необходимое для поездки.\n\nПример: Детское кресло для ребёнка 5 лет.",
    "Время предзаказа: ГГГГ-ММ-ДД ЧЧ:ММ (местное время перевозчика).\n\nПример: 2027-01-15 14:30",
]


def parse_local_datetime(text: str, timezone: str) -> datetime:
    try:
        local = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=ZoneInfo(timezone))
    except ValueError:
        raise ValueError("Формат времени: ГГГГ-ММ-ДД ЧЧ:ММ.") from None
    if local.astimezone(UTC).astimezone(ZoneInfo(timezone)).replace(tzinfo=None) != local.replace(
        tzinfo=None
    ):
        raise ValueError("Это местное время не существует из-за смены часового пояса.")
    if local.replace(fold=0).utcoffset() != local.replace(fold=1).utcoffset():
        raise ValueError(
            "Это местное время неоднозначно из-за перевода часов. Выберите другое время."
        )
    return local.astimezone(UTC)


def price_to_kopecks(text: str) -> int:
    try:
        value = Decimal(text.replace(",", "."))
        if not value.is_finite() or not 0 < value <= 1_000_000 or value * 100 != int(value * 100):
            raise ValueError("Укажите цену в рублях, не более двух знаков после запятой.")
        return int(value * 100)
    except InvalidOperation:
        raise ValueError("Укажите цену числом в рублях.") from None


def collect_order(dialog: Dialog, text: str, geo: Coordinates | None, timezone: str) -> bool:
    if dialog.step < 2:
        name = "pickup" if dialog.step == 0 else "destination"
        value = dialog.data.setdefault(name, {})
        if geo is not None:
            value["coordinates"] = geo
            value["needs_address"] = True
            return False
        if not text.strip() or len(text) > 500:
            raise ValueError("Укажите адрес до 500 символов.")
        if value.get("address") and value["address"] != text.strip():
            value.pop("coordinates", None)
        value["address"] = text.strip()
        value["needs_address"] = False
    elif dialog.step == 2:
        dialog.data["phone"] = normalize_phone(text)
    elif dialog.step == 3:
        if not text.strip() or len(text) > 1000:
            raise ValueError("Требования: до 1000 символов, либо «Нет».")
        dialog.data["requirements"] = text.strip()
    else:
        dialog.data["scheduled_at"] = parse_local_datetime(text, timezone)
    dialog.step += 1
    return dialog.step >= (5 if dialog.data.get("preorder") else 4)


def order_prompt(dialog: Dialog) -> str:
    if dialog.step < 2:
        name = "pickup" if dialog.step == 0 else "destination"
        if dialog.data.get(name, {}).get("needs_address"):
            return "Геопозиция получена. Укажите адрес этой точки для обязательного журнала."
    return PROMPTS[dialog.step]


def new_order(dialog: Dialog) -> NewOrder:
    data = dialog.data
    return NewOrder(
        pickup_address=data["pickup"]["address"],
        destination_address=data["destination"]["address"],
        phone=data["phone"],
        requirements=data["requirements"],
        pickup=data["pickup"].get("coordinates"),
        destination=data["destination"].get("coordinates"),
        scheduled_at=data.get("scheduled_at"),
    )
