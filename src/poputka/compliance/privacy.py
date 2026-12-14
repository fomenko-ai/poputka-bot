import json
from dataclasses import asdict

from poputka.application.ports import WorkFactory
from poputka.domain.users import Actor


class PrivacyService:
    def __init__(self, work: WorkFactory, owner_id: int) -> None:
        self.work, self.owner_id = work, owner_id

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

    async def request(self, actor: Actor, kind: str, key: str) -> str:
        actor.require_private()
        if kind not in {"delete", "correct", "access"}:
            raise ValueError("Тип обращения: delete, correct или access.")
        async with self.work() as work:
            if await work.seen(key):
                return "Обращение уже зарегистрировано"
            request_id = await work.privacy_request(actor.user_id, kind)
            await work.event(
                key,
                "PRIVACY_REQUESTED",
                actor.user_id,
                None,
                {"request_id": request_id, "kind": kind},
            )
            await work.notify(
                key + ":owner",
                self.owner_id,
                f"Обращение о персональных данных {request_id}: {kind}. "
                "Откройте «Обращения о данных».",
            )
            return request_id

    async def list_requests(self, actor: Actor) -> list[dict]:
        actor.require_owner()
        async with self.work() as work:
            return await work.privacy_requests()

    async def resolve(self, actor: Actor, request_id: str, outcome: str, key: str) -> None:
        actor.require_owner()
        if not outcome.strip() or len(outcome) > 1000:
            raise ValueError("Укажите результат и правовое основание обработки обращения.")
        async with self.work() as work:
            if await work.seen(key):
                return
            requests = await work.privacy_requests()
            request = next((item for item in requests if item["id"] == request_id), None)
            if request is None:
                raise ValueError("Обращение не найдено")
            await work.resolve_request(request_id, outcome)
            await work.event(
                key,
                "PRIVACY_RESOLVED",
                actor.user_id,
                None,
                {"request_id": request_id, "outcome": outcome},
            )
            await work.notify(
                key + ":passenger",
                await work.platform_id(request["user_id"]),
                f"Обращение {request_id}: {outcome}",
            )

    async def remove_review(self, actor: Actor, order_id: str, reason: str, key: str) -> None:
        actor.require_private()
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Укажите основание удаления отзыва (до 500 символов).")
        async with self.work() as work:
            order = await work.get_order(order_id)
            order.authorize(actor)
            if await work.seen(key):
                return
            await work.delete_review(order_id)
            await work.event(key, "REVIEW_ERASED", actor.user_id, order_id, {"reason": reason})
