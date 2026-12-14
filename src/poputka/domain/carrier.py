import re
from dataclasses import dataclass
from datetime import datetime, time
from enum import StrEnum
from zoneinfo import ZoneInfo


class Availability(StrEnum):
    OFFLINE = "OFFLINE"
    AVAILABLE = "AVAILABLE"
    BUSY = "BUSY"


@dataclass(frozen=True)
class Carrier:
    name: str
    legal_status: str
    phone: str
    driver_name: str
    schedule_start: str = "00:00"
    schedule_end: str = "00:00"

    def __post_init__(self) -> None:
        required = (self.name, self.phone, self.driver_name)
        if any(not value.strip() or len(value) > 1000 for value in required):
            raise ValueError("Заполните обязательные сведения перевозчика.")
        if self.legal_status not in {"physical", "ip", "organization"}:
            raise ValueError("Статус перевозчика: физлицо, ИП или организация.")
        if not re.fullmatch(r"\+?\d{10,15}", self.phone):
            raise ValueError("Укажите телефон с кодом страны.")
        for value in (self.schedule_start, self.schedule_end):
            if not re.fullmatch(r"\d{2}:\d{2}", value):
                raise ValueError("График: формат ЧЧ:ММ")
            time.fromisoformat(value)

    def working_at(self, instant: datetime, timezone: str) -> bool:
        value = instant.astimezone(ZoneInfo(timezone)).strftime("%H:%M")
        if self.schedule_start == self.schedule_end:
            return True
        if self.schedule_start < self.schedule_end:
            return self.schedule_start <= value < self.schedule_end
        return value >= self.schedule_start or value < self.schedule_end
