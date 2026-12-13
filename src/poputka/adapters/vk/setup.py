import re
from dataclasses import dataclass, field
from decimal import Decimal
from time import monotonic

from poputka.domain.geo import Coordinates
from poputka.domain.phone import normalize_phone


def rubles_to_kopecks(text: str) -> int:
    if not re.fullmatch(r"[0-9]+(?:[.,][0-9]{1,2})?", text):
        raise ValueError("Укажите сумму в рублях, например 150 или 150,50")
    rubles = Decimal(text.replace(",", "."))
    if rubles > 1_000_000:
        raise ValueError("Сумма не должна превышать 1000000 рублей")
    return int(rubles * 100)


@dataclass
class Dialog:
    kind: str
    step: int = 0
    data: dict = field(default_factory=dict)
    touched: float = field(default_factory=monotonic)


def legal_status(text: str) -> str:
    aliases = {
        "физлицо": "physical",
        "физическое лицо": "physical",
        "ип": "ip",
        "организация": "organization",
    }
    value = aliases.get(text.lower(), text.lower())
    if value not in {"physical", "ip", "organization"}:
        raise ValueError("Выберите: физлицо, ИП или организация")
    return value


SETUP_FIELDS = [
    ("carrier", "legal_status", "Статус перевозчика: физлицо, ИП или организация:", legal_status),
    ("carrier", "name", "Наименование перевозчика / ФИО (для ИП — ФИО без префикса ИП):", str),
    (
        "carrier",
        "driver_name",
        "ФИО водителя. Если вы же водитель, отправьте «Я водитель»:",
        str,
    ),
    ("carrier", "phone", "Телефон перевозчика:", normalize_phone),
    ("vehicle", "brand", "Марка автомобиля:", str),
    ("vehicle", "model", "Модель автомобиля:", str),
    ("vehicle", "plate", "Государственный регистрационный номер:", str),
    ("vehicle", "color", "Цвет автомобиля:", str),
    ("carrier", "schedule_start", "Начало рабочего дня ЧЧ:ММ (местное время):", str),
    ("carrier", "schedule_end", "Конец рабочего дня ЧЧ:ММ (равные значения — круглосуточно):", str),
    ("area", "center", "Отправьте геопозицию центра зоны обслуживания:", str),
    ("area", "radius_km", "Радиус зоны обслуживания в километрах:", float),
    (
        "tariff",
        "base_fare",
        "Стоимость подачи в рублях (например 150 или 150,50):",
        rubles_to_kopecks,
    ),
    ("tariff", "price_per_km", "Стоимость километра в рублях:", rubles_to_kopecks),
    ("tariff", "minimum_fare", "Минимальная стоимость в рублях:", rubles_to_kopecks),
    ("tariff", "route_factor", "Коэффициент непрямолинейности маршрута (например 1.3):", str),
]


def setup_fields(section: str | None = None, field_name: str | None = None) -> list:
    return [
        item
        for item in SETUP_FIELDS
        if (section is None or item[0] == section) and (field_name is None or item[1] == field_name)
    ]


def collect_setup(dialog: Dialog, text: str, geo: Coordinates | None = None) -> bool:
    fields = setup_fields(dialog.data.get("section"), dialog.data.get("field"))
    section, name, _, convert = fields[dialog.step]
    if section == "area" and name == "center":
        if geo is None:
            raise ValueError("Отправьте геопозицию VK кнопкой или через вложения сообщения")
        area = dialog.data.setdefault("profile", {}).setdefault("area", {})
        area.update(latitude=geo.latitude, longitude=geo.longitude)
    else:
        if not text.strip() or len(text) > 1000:
            raise ValueError("Укажите значение до 1000 символов")
        try:
            value = convert(text.strip())
        except ValueError:
            raise ValueError("Некорректное значение; повторите ввод") from None
        carrier = dialog.data.setdefault("profile", {}).setdefault("carrier", {})
        if (
            section == "carrier"
            and name == "driver_name"
            and value.lower() in {"я водитель", "я же водитель"}
        ):
            if carrier.get("legal_status") == "organization":
                raise ValueError("Для организации укажите ФИО водителя")
            value = carrier["name"]
        dialog.data["profile"].setdefault(section, {})[name] = value
    dialog.step += 1
    return dialog.step == len(fields)


FIELD_LABELS = {
    "legal_status": "Статус перевозчика",
    "name": "ФИО / наименование",
    "driver_name": "ФИО водителя",
    "phone": "Телефон",
    "brand": "Марка",
    "model": "Модель",
    "plate": "Номер автомобиля",
    "color": "Цвет",
    "schedule_start": "Начало рабочего дня",
    "schedule_end": "Конец рабочего дня",
    "center": "Центр зоны",
    "radius_km": "Радиус зоны",
    "base_fare": "Подача",
    "price_per_km": "Цена километра",
    "minimum_fare": "Минимальная стоимость",
    "route_factor": "Коэффициент маршрута",
}

SAMPLES = {
    "legal_status": "ИП",
    "name": "Иванов Иван Иванович",
    "driver_name": "Иванов Иван Иванович",
    "phone": "+7 999 123-45-67\n8 999 123-45-67",
    "brand": "Лада",
    "model": "Веста",
    "plate": "А123АА77",
    "color": "Белый",
    "schedule_start": "08:00",
    "schedule_end": "22:00",
    "radius_km": "50",
    "base_fare": "150,50",
    "price_per_km": "30",
    "minimum_fare": "200",
    "route_factor": "1.3",
}
