from python_vk_bot import Bot

from poputka.adapters.vk.keyboards import actions, inline
from poputka.application.order_service import OrderService
from poputka.application.pricing_service import estimates
from poputka.application.settings_service import current_tariff
from poputka.domain.orders import State
from poputka.domain.tariffs import Tariff
from poputka.domain.users import Actor, Role


class VKNotification:
    def __init__(self, bot: Bot, orders: OrderService | None = None) -> None:
        self.bot, self.orders = bot, orders

    async def send(
        self, platform_id: int, text: str, random_id: int, order_id: str | None = None
    ) -> None:
        keyboard = inline([("Заказы", "/orders")])
        if order_id is not None and self.orders is not None:
            async with self.orders.work() as work:
                user_id = await work.identity(platform_id)
                owner = platform_id == self.orders.owner_id
                actor = Actor(user_id, platform_id, Role.OWNER if owner else Role.PASSENGER, True)
                order = await work.get_order(order_id)
                order.authorize(actor)
                profile = await work.setting("profile", {})
                prices = estimates(order, Tariff(**current_tariff(profile))) if profile else None
                has_review = (
                    not owner
                    and order.state == State.COMPLETED
                    and await work.has_review(user_id, order.id)
                )
            keyboard = actions(order, owner, user_id, has_review=has_review, prices=prices)
        await self.bot.send_message(
            platform_id,
            text,
            random_id=random_id,
            dont_parse_links=True,
            keyboard=keyboard,
        )
