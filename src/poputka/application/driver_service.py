from poputka.application.ports import WorkFactory
from poputka.application.settings_service import require_setup
from poputka.domain.carrier import Availability
from poputka.domain.documents import DocumentLinks
from poputka.domain.orders import CONFIRMED, State
from poputka.domain.users import Actor


class DriverService:
    def __init__(self, work: WorkFactory, documents: DocumentLinks) -> None:
        self.work, self.documents = work, documents

    async def availability(self, actor: Actor, available: bool, key: str) -> None:
        actor.require_owner()
        async with self.work() as work:
            if available:
                await require_setup(work, self.documents)
            if await work.seen(key):
                return
            orders = await work.orders()
            if any(
                item.state in {State.EN_ROUTE, State.ARRIVED, State.IN_PROGRESS}
                or (item.state == State.ACCEPTED and not item.preorder)
                for item in orders
            ):
                raise ValueError("Сначала завершите или отмените текущую поездку.")
            await work.set_setting(
                "availability",
                {
                    "value": Availability.AVAILABLE if available else Availability.OFFLINE,
                },
            )
            await work.event(
                key, "AVAILABILITY_CHANGED", actor.user_id, None, {"available": available}
            )

    async def statistics(self, actor: Actor) -> dict:
        actor.require_owner()
        async with self.work() as work:
            orders = await work.orders()
            completed = [item for item in orders if item.state == State.COMPLETED]
            return {
                "orders": len(orders),
                "completed": len(completed),
                "active": sum(item.state in CONFIRMED for item in orders),
                "revenue": sum(item.agreed_price or 0 for item in completed),
            }
