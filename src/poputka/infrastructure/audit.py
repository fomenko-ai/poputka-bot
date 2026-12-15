from poputka.application.order_text import local_time, order_number
from poputka.application.ports import WorkFactory
from poputka.domain.orders import State, utcnow


async def warn_conflicts(
    work_factory: WorkFactory, owner_id: int, timezone: str = "Europe/Moscow"
) -> None:
    now = utcnow()
    async with work_factory() as work:
        orders = await work.orders()
        active = [
            item
            for item in orders
            if item.state in {State.EN_ROUTE, State.ARRIVED, State.IN_PROGRESS}
        ]
        for current in active:
            for future in orders:
                if future.id == current.id or not future.preorder or future.state != State.ACCEPTED:
                    continue
                minutes = (future.planned_start - now).total_seconds() / 60
                if now >= current.planned_end and minutes <= 30:
                    key = f"conflict:{current.id}:{future.id}"
                    if not await work.seen(key):
                        await work.event(
                            key, "SLOT_WARNING", None, current.id, {"preorder_id": future.id}
                        )
                        await work.notify(
                            key,
                            owner_id,
                            f"Поездка {order_number(current.id)} затянулась.\n\nВозможен конфликт "
                            f"с предзаказом {order_number(future.id)}: "
                            f"{local_time(future.planned_start, timezone)}",
                            future.id,
                        )
