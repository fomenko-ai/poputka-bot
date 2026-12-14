from dataclasses import asdict, fields
from uuid import uuid4

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from poputka.domain.orders import Order, utcnow
from poputka.domain.reviews import Review
from poputka.infrastructure.database.models import (
    EventRow,
    IdentityRow,
    OrderRow,
    OutboxRow,
    PrivacyRequestRow,
    ReviewRow,
    SettingRow,
    UserRow,
)


class SQLiteWork:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def identity(self, platform_id: int) -> str:
        row = await self.session.scalar(
            select(IdentityRow).where(
                IdentityRow.platform == "vk", IdentityRow.external_id == platform_id
            )
        )
        if row:
            return row.user_id
        user_id = str(uuid4())
        self.session.add(UserRow(id=user_id))
        await self.session.flush()
        self.session.add(IdentityRow(user_id=user_id, platform="vk", external_id=platform_id))
        await self.session.flush()
        return user_id

    async def platform_id(self, user_id: str) -> int:
        value = await self.session.scalar(
            select(IdentityRow.external_id).where(IdentityRow.user_id == user_id)
        )
        if value is None:
            raise ValueError("Нет адреса доставки")
        return value

    async def saved_phone(self, user_id: str) -> str | None:
        row = await self.session.get(UserRow, user_id)
        return row.saved_phone if row else None

    async def save_phone(self, user_id: str, phone: str | None) -> None:
        row = await self.session.get(UserRow, user_id)
        if row is None:
            raise ValueError("Пользователь не найден")
        row.saved_phone = phone

    async def get_order(self, order_id: str) -> Order:
        row = await self.session.get(OrderRow, order_id)
        if row is None:
            raise ValueError("Заказ не найден")
        return self.order_from_row(row)

    @staticmethod
    def order_from_row(row: OrderRow) -> Order:
        return Order(**{field.name: getattr(row, field.name) for field in fields(Order)})

    async def save_order(self, order: Order) -> None:
        await self.session.merge(OrderRow(**asdict(order)))
        await self.session.flush()

    async def orders(self, passenger_id: str | None = None) -> list[Order]:
        query = select(OrderRow).order_by(OrderRow.created_at.desc())
        if passenger_id is not None:
            query = query.where(OrderRow.passenger_id == passenger_id)
        return [self.order_from_row(row) for row in await self.session.scalars(query)]

    async def seen(self, command_key: str) -> bool:
        return (
            await self.session.scalar(
                select(EventRow.id).where(EventRow.command_key == command_key)
            )
            is not None
        )

    async def event(
        self, key: str, kind: str, actor_id: str | None, order_id: str | None, data: dict
    ) -> None:
        self.session.add(
            EventRow(
                command_key=key,
                kind=kind,
                actor_id=actor_id,
                order_id=order_id,
                created_at=utcnow(),
                data=data,
            )
        )

    async def notify(self, key: str, recipient: int, text: str) -> None:
        self.session.add(OutboxRow(key=key, recipient=recipient, text=text, next_attempt=utcnow()))

    async def setting(self, key: str, default: dict) -> dict:
        row = await self.session.get(SettingRow, key)
        return dict(row.value) if row else dict(default)

    async def set_setting(self, key: str, value: dict) -> None:
        await self.session.merge(SettingRow(key=key, value=value))

    async def save_review(self, review: Review) -> None:
        existing = await self.session.get(ReviewRow, review.order_id)
        if existing and existing.hidden:
            raise ValueError("Изменение скрытого отзыва требует обращения к перевозчику.")
        await self.session.merge(ReviewRow(**asdict(review), hidden=False))

    async def reviews(self, public: bool = False) -> list[dict]:
        rows = await self.session.scalars(select(ReviewRow))
        return [
            {
                "order_id": row.order_id,
                "passenger_id": row.passenger_id,
                "rating": row.rating,
                "text": row.text,
                "hidden": row.hidden,
            }
            for row in rows
            if not public or not row.hidden
        ]

    async def moderate_review(self, order_id: str, reason: str) -> None:
        row = await self.session.get(ReviewRow, order_id)
        if row is None:
            raise ValueError("Отзыв не найден")
        row.hidden = True
        row.text = ""
        row.moderation_reason = reason

    async def delete_review(self, order_id: str) -> None:
        await self.session.execute(delete(ReviewRow).where(ReviewRow.order_id == order_id))

    async def events(self, order_id: str) -> list[dict]:
        rows = await self.session.scalars(
            select(EventRow).where(EventRow.order_id == order_id).order_by(EventRow.id)
        )
        return [
            {"kind": row.kind, "at": row.created_at.isoformat(), "data": row.data} for row in rows
        ]

    async def privacy_request(self, user_id: str, kind: str) -> str:
        request_id = str(uuid4())
        self.session.add(
            PrivacyRequestRow(
                id=request_id,
                user_id=user_id,
                kind=kind,
                created_at=utcnow(),
            )
        )
        return request_id

    async def privacy_requests(self) -> list[dict]:
        rows = await self.session.scalars(
            select(PrivacyRequestRow).where(PrivacyRequestRow.resolved_at.is_(None))
        )
        return [{"id": row.id, "user_id": row.user_id, "kind": row.kind} for row in rows]

    async def resolve_request(self, request_id: str, outcome: str) -> None:
        row = await self.session.get(PrivacyRequestRow, request_id)
        if row is None or row.resolved_at is not None:
            raise ValueError("Обращение не найдено или уже закрыто.")
        row.outcome, row.resolved_at = outcome, utcnow()
