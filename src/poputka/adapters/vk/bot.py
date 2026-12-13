from python_vk_bot import Bot

from poputka.adapters.vk.keyboards import inline


class VKNotification:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

    async def send(self, platform_id: int, text: str, random_id: int) -> None:
        await self.bot.send_message(
            platform_id,
            text,
            random_id=random_id,
            dont_parse_links=True,
            keyboard=inline(
                [("Заказы", "/orders")]
                + (
                    [("Обращения о данных", "/requests")]
                    if text.startswith("Обращение о персональных данных")
                    else []
                )
            ),
        )
