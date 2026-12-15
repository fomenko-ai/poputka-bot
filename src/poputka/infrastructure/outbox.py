import asyncio
import logging
from datetime import timedelta

from sqlalchemy import select

from poputka.application.notification_service import deliver
from poputka.application.ports import NotificationPort
from poputka.domain.orders import utcnow
from poputka.infrastructure.database.engine import Database
from poputka.infrastructure.database.models import OutboxRow

logger = logging.getLogger(__name__)


class Outbox:
    def __init__(self, database: Database, port: NotificationPort) -> None:
        self.database, self.port = database, port

    async def dispatch(self) -> None:
        # Use one worker per instance; network requests do not hold the SQLite lock.
        async with self.database.sessions() as session:
            rows = list(
                await session.scalars(
                    select(OutboxRow)
                    .where(
                        OutboxRow.delivered_at.is_(None),
                        OutboxRow.failed.is_(False),
                        OutboxRow.next_attempt <= utcnow(),
                    )
                    .order_by(OutboxRow.id)
                    .limit(20)
                )
            )
        for row in rows:
            try:
                await deliver(
                    self.port, row.recipient, row.text, row.id % 2147483647 or 1, row.order_id
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Keep random_id stable across all retries.
                row.attempts += 1
                row.failed = row.attempts >= 8 or getattr(exc, "code", None) in {7, 15, 901, 902}
                row.next_attempt = utcnow() + timedelta(seconds=min(3600, 2**row.attempts))
                logger.warning(
                    "Доставка отложена: %s; попытка %d; окончательный отказ %s",
                    type(exc).__name__,
                    row.attempts,
                    row.failed,
                )
            else:
                row.delivered_at = utcnow()
                row.text = ""
            async with self.database.sessions.begin() as session:
                await session.merge(row)
            await asyncio.sleep(0.35)

    async def failures(self) -> int:
        async with self.database.sessions() as session:
            return len(list(await session.scalars(select(OutboxRow.id).where(OutboxRow.failed))))
