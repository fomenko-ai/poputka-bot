from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from poputka.domain.geo import Coordinates
from poputka.domain.users import Actor, Role


class State(StrEnum):
    DRAFT = "DRAFT"
    PENDING = "PENDING"
    NEGOTIATING = "NEGOTIATING"
    ACCEPTED = "ACCEPTED"
    EN_ROUTE = "EN_ROUTE"
    ARRIVED = "ARRIVED"
    IN_PROGRESS = "IN_PROGRESS"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


STATUS_LABELS = {
    State.DRAFT: "Черновик",
    State.PENDING: "Ожидает ответа водителя",
    State.NEGOTIATING: "Согласование цены",
    State.ACCEPTED: "Подтверждён",
    State.EN_ROUTE: "Водитель едет к месту подачи",
    State.ARRIVED: "Водитель прибыл",
    State.IN_PROGRESS: "Поездка началась",
    State.COMPLETED: "Завершён",
    State.REJECTED: "Отклонён",
    State.CANCELLED: "Отменён",
    State.EXPIRED: "Срок заявки истёк",
}


def status_label(state: str) -> str:
    return STATUS_LABELS.get(state, "Неизвестный статус").upper()


CLOSED = {State.COMPLETED, State.REJECTED, State.CANCELLED, State.EXPIRED}
CONFIRMED = {State.ACCEPTED, State.EN_ROUTE, State.ARRIVED, State.IN_PROGRESS}
TRANSITIONS = {
    State.DRAFT: {State.PENDING, State.CANCELLED},
    State.PENDING: {State.NEGOTIATING, State.REJECTED, State.CANCELLED, State.EXPIRED},
    State.NEGOTIATING: {State.ACCEPTED, State.REJECTED, State.CANCELLED, State.EXPIRED},
    State.ACCEPTED: {State.EN_ROUTE, State.CANCELLED},
    State.EN_ROUTE: {State.ARRIVED, State.CANCELLED},
    State.ARRIVED: {State.IN_PROGRESS, State.CANCELLED},
    State.IN_PROGRESS: {State.COMPLETED, State.CANCELLED},
}


def utcnow() -> datetime:
    return datetime.now(UTC)


def valid_slot(minutes: int) -> None:
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError("Предполагаемая длительность должна быть от 1 до 1440 минут.")


@dataclass
class Order:
    id: str
    passenger_id: str
    pickup_address: str
    destination_address: str
    passenger_phone: str
    requirements: str
    created_at: datetime
    planned_start: datetime
    planned_end: datetime
    slot_minutes: int = 30
    preorder: bool = False
    pickup_lat: float | None = None
    pickup_lon: float | None = None
    destination_lat: float | None = None
    destination_lon: float | None = None
    state: str = State.PENDING
    proposed_price: int | None = None
    proposed_by: str | None = None
    offer_version: int = 0
    offer_expires_at: datetime | None = None
    offer_reason: str | None = None
    agreed_price: int | None = None
    price_agreed_at: datetime | None = None
    accepted_at: datetime | None = None
    arrived_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    closed_at: datetime | None = None
    carrier_snapshot: str = "{}"
    legal_hold: bool = False
    approach_minutes: int | None = None

    @property
    def busy_start(self) -> datetime:
        return self.planned_start - timedelta(minutes=self.approach_minutes or 0)

    @property
    def pickup(self) -> Coordinates | None:
        if self.pickup_lat is None or self.pickup_lon is None:
            return None
        return Coordinates(self.pickup_lat, self.pickup_lon)

    @property
    def destination(self) -> Coordinates | None:
        if self.destination_lat is None or self.destination_lon is None:
            return None
        return Coordinates(self.destination_lat, self.destination_lon)

    def authorize(self, actor: Actor) -> None:
        actor.require_private()
        if actor.role != Role.OWNER and actor.user_id != self.passenger_id:
            raise ValueError("Заказ недоступен")

    def transition(self, target: State, now: datetime) -> None:
        if target not in TRANSITIONS.get(State(self.state), set()):
            raise ValueError(
                f"Недопустимый переход {status_label(self.state)} → {status_label(target)}."
            )
        self.state = target
        match target:
            case State.ACCEPTED:
                self.accepted_at = now
            case State.ARRIVED:
                self.arrived_at = now
            case State.IN_PROGRESS:
                self.started_at = now
            case State.COMPLETED:
                self.completed_at = now
        if target in CLOSED:
            self.closed_at = now
            self.clear_offer()

    def clear_offer(self) -> None:
        self.proposed_price = None
        self.proposed_by = None
        self.offer_expires_at = None
        self.offer_reason = None

    def propose(
        self, actor: Actor, price: int, reason: str, now: datetime, ttl_minutes: int
    ) -> None:
        self.authorize(actor)
        if State(self.state) in CLOSED:
            raise ValueError("Заказ закрыт")
        if type(price) is not int or not 0 < price <= 100_000_000:
            raise ValueError("Цена должна быть от 1 до 100000000 копеек.")
        if self.agreed_price is not None and not reason.strip():
            raise ValueError("Укажите причину изменения согласованной цены.")
        if len(reason) > 500:
            raise ValueError("Причина не должна превышать 500 символов.")
        self.proposed_price = price
        self.proposed_by = actor.user_id
        self.offer_reason = reason.strip()
        self.offer_version += 1
        self.offer_expires_at = now + timedelta(minutes=ttl_minutes)
        if self.state == State.PENDING:
            self.transition(State.NEGOTIATING, now)

    def accept_offer(self, actor: Actor, version: int, now: datetime) -> dict:
        self.authorize(actor)
        if State(self.state) in CLOSED:
            raise ValueError("Заказ закрыт")
        if self.proposed_price is None or version != self.offer_version:
            raise ValueError("Предложение устарело.\n\nОткройте заказ заново.")
        if self.offer_expires_at is None or now >= self.offer_expires_at:
            raise ValueError("Время предложения истекло")
        if (self.proposed_by == self.passenger_id) == (actor.user_id == self.passenger_id):
            raise ValueError("Предложение должна подтвердить другая сторона.")
        change = {
            "previous_price": self.agreed_price,
            "agreed_price": self.proposed_price,
            "proposed_by": self.proposed_by,
            "confirmed_by": actor.user_id,
            "reason": self.offer_reason,
            "offer_version": self.offer_version,
        }
        self.agreed_price = self.proposed_price
        self.price_agreed_at = now
        self.clear_offer()
        if self.state == State.NEGOTIATING:
            self.transition(State.ACCEPTED, now)
        return change


def overlaps(a: Order, b: Order) -> bool:
    return a.busy_start < b.planned_end and b.busy_start < a.planned_end
