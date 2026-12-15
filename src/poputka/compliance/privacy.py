import json
from dataclasses import asdict

from poputka.application.ports import WorkFactory
from poputka.domain.users import Actor, Role


class PrivacyService:
    def __init__(self, work: WorkFactory) -> None:
        self.work = work

    async def export(self, actor: Actor) -> bytes:
        actor.require_private()
        async with self.work() as work:
            orders = await work.orders(actor.user_id)
            data = {
                "user_id": actor.user_id,
                "saved_phone": await work.saved_phone(actor.user_id),
                "orders": [asdict(item) for item in orders],
                "events": {item.id: await work.events(item.id) for item in orders},
                "reviews": [
                    row for row in await work.reviews() if row["passenger_id"] == actor.user_id
                ],
            }
        return json.dumps(data, ensure_ascii=False, default=str, indent=2).encode()

    async def erase_optional_data(self, actor: Actor, key: str) -> None:
        actor.require_private()
        async with self.work() as work:
            if await work.seen(key):
                return
            await work.save_phone(actor.user_id, None)
            await work.event(key, "SAVED_PHONE_CLEARED", actor.user_id, None, {})
            for order in await work.orders(actor.user_id):
                await work.delete_review(order.id)
                await work.event(
                    f"{key}:review:{order.id}",
                    "REVIEW_ERASED",
                    actor.user_id,
                    order.id,
                    {"reason": "Удаление моих данных"},
                )

    async def remove_review(self, actor: Actor, order_id: str, reason: str, key: str) -> None:
        actor.require_private()
        if actor.role != Role.PASSENGER:
            raise ValueError("Удалить отзыв может только его автор.")
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Укажите основание удаления отзыва (до 500 символов).")
        async with self.work() as work:
            order = await work.get_order(order_id)
            if order.passenger_id != actor.user_id:
                raise ValueError("Удалить отзыв может только его автор.")
            if await work.seen(key):
                return
            await work.delete_review(order_id)
            await work.event(key, "REVIEW_ERASED", actor.user_id, order_id, {"reason": reason})
