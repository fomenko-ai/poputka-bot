import asyncio
import logging
from collections.abc import Awaitable, Callable

from poputka.application.ports import NotificationPort

logger = logging.getLogger(__name__)


async def deliver(
    port: NotificationPort, recipient: int, text: str, random_id: int, order_id: str | None = None
) -> None:
    if order_id is None:
        await port.send(recipient, text, random_id)
    else:
        await port.send(recipient, text, random_id, order_id)


async def periodically(action: Callable[[], Awaitable[object]], seconds: float) -> None:
    while True:
        try:
            await action()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Do not log exception text: third-party drivers may include SQL parameters.
            logger.error("Фоновая операция не выполнена: %s", type(exc).__name__)
        await asyncio.sleep(seconds)
