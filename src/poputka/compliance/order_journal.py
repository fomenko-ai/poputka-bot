import csv
import io
import json
from datetime import datetime
from zoneinfo import ZoneInfo

from poputka.application.ports import WorkFactory
from poputka.domain.users import Actor


def safe_cell(value: object) -> str:
    text = "" if value is None else str(value)
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


async def export_journal(work_factory: WorkFactory, actor: Actor, timezone: str) -> bytes:
    actor.require_owner()
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(
        [
            "Номер",
            "Статус",
            "Регистрация",
            "Принятие",
            "Дата выполнения",
            "Адрес подачи",
            "Адрес назначения",
            "Марка",
            "Модель",
            "Госномер",
            "Водитель",
            "План подачи",
            "Факт подачи",
            "План окончания",
            "Факт окончания",
            "Источник",
            "Телефон пассажира",
            "Дополнительные требования",
            "Стоимость, коп.",
            "События и исправления",
        ]
    )
    tz = ZoneInfo(timezone)

    def stamp(value: datetime | None) -> str:
        return value.astimezone(tz).isoformat() if value else ""

    async with work_factory() as work:
        for order in await work.orders():
            snapshot = json.loads(order.carrier_snapshot)
            carrier, vehicle = snapshot.get("carrier", {}), snapshot.get("vehicle", {})
            row = [
                order.id,
                order.state,
                stamp(order.created_at),
                stamp(order.accepted_at),
                order.completed_at.astimezone(tz).date() if order.completed_at else "",
                order.pickup_address,
                order.destination_address,
                vehicle.get("brand", ""),
                vehicle.get("model", ""),
                vehicle.get("plate", ""),
                carrier.get("driver_name", ""),
                stamp(order.planned_start),
                stamp(order.arrived_at),
                stamp(order.planned_end),
                stamp(order.completed_at),
                "VK",
                order.passenger_phone,
                order.requirements,
                order.agreed_price,
                json.dumps(await work.events(order.id), ensure_ascii=False),
            ]
            writer.writerow([safe_cell(cell) for cell in row])
    return buffer.getvalue().encode("utf-8-sig")
