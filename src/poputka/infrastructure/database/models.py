"""Storage schema; current price offer fields are stored directly in orders."""

from datetime import UTC, datetime

from sqlalchemy import JSON, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import DateTime, TypeDecorator


class UTCDateTime(TypeDecorator):
    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Требуется дата с часовым поясом")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Dialect) -> datetime | None:
        return value.replace(tzinfo=UTC) if value else None


class Base(DeclarativeBase):
    pass


class UserRow(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(primary_key=True)
    saved_phone: Mapped[str | None]


class IdentityRow(Base):
    __tablename__ = "user_identities"
    __table_args__ = (UniqueConstraint("platform", "external_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    platform: Mapped[str]
    external_id: Mapped[int]


class SettingRow(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(primary_key=True)
    value: Mapped[dict] = mapped_column(JSON)


class OrderRow(Base):
    __tablename__ = "orders"
    id: Mapped[str] = mapped_column(primary_key=True)
    passenger_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    pickup_address: Mapped[str]
    destination_address: Mapped[str]
    passenger_phone: Mapped[str]
    requirements: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    planned_start: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    planned_end: Mapped[datetime] = mapped_column(UTCDateTime)
    slot_minutes: Mapped[int]
    preorder: Mapped[bool]
    pickup_lat: Mapped[float | None]
    pickup_lon: Mapped[float | None]
    destination_lat: Mapped[float | None]
    destination_lon: Mapped[float | None]
    state: Mapped[str] = mapped_column(String(20), index=True)
    proposed_price: Mapped[int | None]
    proposed_by: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    offer_version: Mapped[int]
    offer_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    offer_reason: Mapped[str | None]
    agreed_price: Mapped[int | None]
    price_agreed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    arrived_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, index=True)
    carrier_snapshot: Mapped[str]
    legal_hold: Mapped[bool]


class EventRow(Base):
    __tablename__ = "order_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    command_key: Mapped[str] = mapped_column(unique=True)
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"), index=True)
    actor_id: Mapped[str | None] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    data: Mapped[dict] = mapped_column(JSON)


class ReviewRow(Base):
    __tablename__ = "reviews"
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), primary_key=True)
    passenger_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    rating: Mapped[int]
    text: Mapped[str]
    hidden: Mapped[bool] = mapped_column(default=False)
    moderation_reason: Mapped[str | None]


class OutboxRow(Base):
    __tablename__ = "outbox"
    __table_args__ = ({"sqlite_autoincrement": True},)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(unique=True)
    recipient: Mapped[int]
    text: Mapped[str]
    attempts: Mapped[int] = mapped_column(default=0)
    next_attempt: Mapped[datetime] = mapped_column(UTCDateTime)
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    failed: Mapped[bool] = mapped_column(default=False)


class PrivacyRequestRow(Base):
    __tablename__ = "privacy_requests"
    id: Mapped[str] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    kind: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    outcome: Mapped[str | None]
