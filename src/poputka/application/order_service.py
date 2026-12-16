import json
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from uuid import uuid4

from poputka.application.order_text import (
    CORRECTION_FIELDS,
    arrival_text,
    creation_body,
    local_time,
    order_number,
)
from poputka.application.ports import WorkFactory, WorkPort
from poputka.application.pricing_service import estimates, money
from poputka.application.settings_service import require_setup
from poputka.domain.carrier import Availability, Carrier
from poputka.domain.documents import DocumentLinks
from poputka.domain.geo import Coordinates, in_service_area
from poputka.domain.orders import (
    CLOSED,
    CONFIRMED,
    Order,
    State,
    overlaps,
    status_label,
    utcnow,
    valid_slot,
)
from poputka.domain.phone import normalize_phone
from poputka.domain.tariffs import Tariff
from poputka.domain.users import Actor, Role


@dataclass(frozen=True)
class NewOrder:
    pickup_address: str
    destination_address: str
    phone: str
    requirements: str = "Нет"
    pickup: Coordinates | None = None
    destination: Coordinates | None = None
    scheduled_at: datetime | None = None

    def validate(self) -> None:
        for value in (self.pickup_address, self.destination_address):
            if not value.strip() or len(value) > 500:
                raise ValueError("Для журнала укажите адрес каждой точки (до 500 символов).")
        if not re.fullmatch(r"\+?\d{10,15}", self.phone):
            raise ValueError("Укажите телефон с кодом страны.")
        if not self.requirements.strip() or len(self.requirements) > 1000:
            raise ValueError("Требования: до 1000 символов, либо «Нет».")
        if self.scheduled_at is not None and self.scheduled_at.tzinfo is None:
            raise ValueError("Укажите часовой пояс предзаказа.")


class OrderService:
    def __init__(
        self,
        work: WorkFactory,
        owner_id: int,
        timezone: str,
        documents: DocumentLinks,
        offer_minutes: int = 15,
    ) -> None:
        self.work, self.owner_id = work, owner_id
        self.timezone, self.offer_minutes = timezone, offer_minutes
        self.documents = documents

    async def _notify(
        self,
        work: WorkPort,
        order: Order,
        key: str,
        actor: Actor,
        text: str,
        heading: str = "Заказ",
    ) -> None:
        passenger = await work.platform_id(order.passenger_id)
        for recipient in {passenger, self.owner_id}:
            if recipient != actor.platform_id:
                await work.notify(
                    f"{key}:{recipient}",
                    recipient,
                    f"{heading} {order_number(order.id)}\n\n{text}",
                    order.id,
                )

    async def create(self, actor: Actor, draft: NewOrder, key: str) -> Order:
        actor.require_private()
        if actor.role == Role.OWNER:
            raise ValueError("Оформите заказ с аккаунта пассажира.")
        draft.validate()
        now = utcnow()
        start = draft.scheduled_at or now
        if start < now and draft.scheduled_at is not None:
            raise ValueError("Предзаказ должен быть на будущее время.")
        async with self.work() as work:
            if await work.seen(key):
                for order in await work.orders(actor.user_id):
                    events = await work.events(order.id)
                    if any(item["data"].get("creation_key") == key for item in events):
                        return order
                raise ValueError("Действие уже выполнено")
            profile = await require_setup(work, self.documents)
            status = await work.setting("availability", {"value": Availability.OFFLINE})
            if draft.scheduled_at is None and status["value"] != Availability.AVAILABLE:
                raise ValueError("Водитель сейчас недоступен. Можно оформить предзаказ.")
            if not Carrier(**profile["carrier"]).working_at(start, self.timezone):
                raise ValueError("Время подачи находится вне рабочего графика перевозчика.")
            if draft.pickup:
                area = profile["area"]
                if not in_service_area(
                    draft.pickup,
                    Coordinates(area["latitude"], area["longitude"]),
                    area["radius_km"],
                ):
                    raise ValueError("Точка подачи вне зоны обслуживания.")
            existing = await work.orders(actor.user_id)
            if sum(State(item.state) not in CLOSED for item in existing) >= 5:
                raise ValueError("У вас уже пять открытых заказов.")
            slot = profile["slot_minutes"]
            order = Order(
                id=str(uuid4()),
                passenger_id=actor.user_id,
                pickup_address=draft.pickup_address.strip(),
                destination_address=draft.destination_address.strip(),
                passenger_phone=draft.phone,
                requirements=draft.requirements.strip(),
                created_at=now,
                planned_start=start,
                planned_end=start + timedelta(minutes=slot),
                slot_minutes=slot,
                preorder=draft.scheduled_at is not None,
                pickup_lat=draft.pickup.latitude if draft.pickup else None,
                pickup_lon=draft.pickup.longitude if draft.pickup else None,
                destination_lat=draft.destination.latitude if draft.destination else None,
                destination_lon=draft.destination.longitude if draft.destination else None,
            )
            await work.save_order(order)
            await work.event(key, "REGISTERED", actor.user_id, order.id, {"creation_key": key})
            await self._notify(
                work,
                order,
                key,
                actor,
                creation_body(
                    order, self.timezone, estimates(order, Tariff(**profile["tariff"])), True
                ),
                heading="🚕 Новый заказ",
            )
            return order

    async def get(self, actor: Actor, order_id: str) -> Order:
        async with self.work() as work:
            order = await work.get_order(order_id)
            order.authorize(actor)
            return order

    async def list_orders(self, actor: Actor) -> list[Order]:
        actor.require_private()
        async with self.work() as work:
            return await work.orders(None if actor.role == Role.OWNER else actor.user_id)

    @staticmethod
    def schedule(
        order: Order,
        minutes: int,
        approach_minutes: int | None = None,
        planned_start: datetime | None = None,
    ) -> None:
        valid_slot(minutes)
        if approach_minutes is not None:
            if type(approach_minutes) is not int or not 0 <= approach_minutes <= 1440:
                raise ValueError("Время до точки старта должно быть от 0 до 1440 минут.")
            if not order.preorder:
                order.approach_minutes = approach_minutes
                if planned_start is not None and planned_start.tzinfo is None:
                    raise ValueError("Время подачи должно содержать часовой пояс.")
                order.planned_start = planned_start or utcnow() + timedelta(
                    minutes=approach_minutes
                )
        order.slot_minutes = minutes
        order.planned_end = order.planned_start + timedelta(minutes=minutes)

    async def duration_conflicts(
        self,
        actor: Actor,
        order_id: str,
        minutes: int,
        approach_minutes: int | None = None,
        planned_start: datetime | None = None,
    ) -> tuple[Order, list[Order]]:
        actor.require_owner()
        valid_slot(minutes)
        async with self.work() as work:
            order = await work.get_order(order_id)
            if order.state not in {State.PENDING, State.NEGOTIATING}:
                raise ValueError("Длительность задаётся до подтверждения заказа.")
            candidate = replace(order)
            self.schedule(candidate, minutes, approach_minutes, planned_start)
            conflicts = [
                other
                for other in await work.orders()
                if other.id != order_id and other.state in CONFIRMED and overlaps(candidate, other)
            ]
            return candidate, conflicts

    async def propose(
        self,
        actor: Actor,
        order_id: str,
        price: int,
        reason: str,
        key: str,
        slot_minutes: int | None = None,
        approach_minutes: int | None = None,
        planned_start: datetime | None = None,
    ) -> None:
        async with self.work() as work:
            order = await work.get_order(order_id)
            order.authorize(actor)
            if await work.seen(key):
                return
            if slot_minutes is not None:
                actor.require_owner()
                valid_slot(slot_minutes)
                if order.state not in {State.PENDING, State.NEGOTIATING}:
                    raise ValueError("Длительность подтверждённого заказа изменять нельзя.")
                self.schedule(order, slot_minutes, approach_minutes, planned_start)
            order.propose(actor, price, reason, utcnow(), self.offer_minutes)
            await work.save_order(order)
            # Do not archive unconfirmed price negotiations in the order journal.
            await work.event(
                key, "OFFER_UPDATED", actor.user_id, order.id, {"version": order.offer_version}
            )
            await self._notify(
                work,
                order,
                key,
                actor,
                f"Предложена цена {money(price)}.\n\n"
                f"Причина: {reason or 'первичное согласование'}.\n\n"
                f"{arrival_text(order, self.timezone)}\n\n"
                f"Действует прежняя цена: {money(order.agreed_price)}.\n\n"
                "Выберите действие.",
            )

    async def accept(
        self,
        actor: Actor,
        order_id: str,
        version: int,
        key: str,
        slot_minutes: int | None = None,
        approach_minutes: int | None = None,
        planned_start: datetime | None = None,
    ) -> None:
        async with self.work() as work:
            order = await work.get_order(order_id)
            order.authorize(actor)
            if await work.seen(key):
                return
            if slot_minutes is not None:
                actor.require_owner()
                valid_slot(slot_minutes)
                if order.agreed_price is not None:
                    raise ValueError("Длительность подтверждённого заказа изменять нельзя.")
                self.schedule(order, slot_minutes, approach_minutes, planned_start)
            was_confirmed = order.agreed_price is not None
            now = utcnow()
            change = order.accept_offer(actor, version, now)
            if not was_confirmed:
                profile = await require_setup(work, self.documents)
                if order.preorder and order.planned_start < now:
                    raise ValueError("Время предзаказа уже прошло. Оформите новую заявку.")
                if not order.preorder:
                    order.planned_start = max(order.planned_start, now)
                    order.planned_end = order.planned_start + timedelta(minutes=order.slot_minutes)
                if not Carrier(**profile["carrier"]).working_at(order.planned_start, self.timezone):
                    raise ValueError("Время подачи находится вне рабочего графика.")
                order.carrier_snapshot = json.dumps(
                    {"carrier": profile["carrier"], "vehicle": profile["vehicle"]},
                    ensure_ascii=False,
                )
                for other in await work.orders():
                    if other.id == order.id or other.state not in CONFIRMED:
                        continue
                    if not order.preorder and not other.preorder:
                        raise ValueError("Время занято подтверждённым заказом.")
                if not order.preorder:
                    status = await work.setting("availability", {"value": Availability.OFFLINE})
                    if status["value"] != Availability.AVAILABLE:
                        raise ValueError("Водитель сейчас не на линии.")
                    await work.set_setting("availability", {"value": Availability.BUSY})
            await work.save_order(order)
            await work.event(key, "PRICE_AGREED", actor.user_id, order.id, change)
            await self._notify(
                work,
                order,
                key,
                actor,
                f"Цена согласована: {money(order.agreed_price)}.\n\n"
                f"Статус: {status_label(order.state)}.\n\n"
                f"Планируемая подача: {local_time(order.planned_start, self.timezone)}.\n\n"
                f"Перевозчик: {json.loads(order.carrier_snapshot)['carrier']['name']}.\n\n"
                "Дополнительные требования: "
                f"{order.requirements or 'не указаны'}.\n\n"
                "Изменение условий может повлиять на цену только после нового согласования.",
            )

    async def arrival_plan(
        self, actor: Actor, order_id: str, planned_at: datetime, key: str
    ) -> None:
        actor.require_owner()
        if planned_at.tzinfo is None or planned_at <= utcnow():
            raise ValueError("Укажите будущее время подачи с часовым поясом.")
        async with self.work() as work:
            order = await work.get_order(order_id)
            if await work.seen(key):
                return
            if order.state not in {State.PENDING, State.NEGOTIATING}:
                raise ValueError("План подачи задаётся до подтверждения заказа.")
            profile = await require_setup(work, self.documents)
            if not Carrier(**profile["carrier"]).working_at(planned_at, self.timezone):
                raise ValueError("Время подачи находится вне рабочего графика.")
            order.planned_start = planned_at
            if not order.preorder:
                order.approach_minutes = 0
            order.planned_end = planned_at + timedelta(minutes=order.slot_minutes)
            order.offer_version += 1
            order.clear_offer()
            await work.save_order(order)
            await work.event(
                key,
                "ARRIVAL_PLAN_UPDATED",
                actor.user_id,
                order.id,
                {"planned_at": planned_at.isoformat()},
            )
            await self._notify(
                work,
                order,
                key,
                actor,
                f"Предложено время подачи {local_time(planned_at, self.timezone)}.\n\n"
                "Для подтверждения условий требуется новое предложение цены.",
            )

    async def decline(self, actor: Actor, order_id: str, version: int, key: str) -> None:
        async with self.work() as work:
            order = await work.get_order(order_id)
            order.authorize(actor)
            if await work.seen(key):
                return
            if order.offer_version != version or order.proposed_price is None:
                raise ValueError("Предложение устарело")
            if order.proposed_by == actor.user_id:
                raise ValueError("Отказаться может другая сторона.")
            order.clear_offer()
            await work.save_order(order)
            await work.event(key, "OFFER_DECLINED", actor.user_id, order.id, {"version": version})
            await self._notify(
                work,
                order,
                key,
                actor,
                f"Предложение отклонено.\n\nДействует цена {money(order.agreed_price)}.",
            )

    async def transition(self, actor: Actor, order_id: str, target: State, key: str) -> None:
        async with self.work() as work:
            order = await work.get_order(order_id)
            order.authorize(actor)
            if target != State.CANCELLED:
                actor.require_owner()
            if target not in {
                State.EN_ROUTE,
                State.ARRIVED,
                State.IN_PROGRESS,
                State.COMPLETED,
                State.CANCELLED,
                State.REJECTED,
                State.EXPIRED,
            }:
                raise ValueError("Для подтверждения используйте согласование цены.")
            if await work.seen(key):
                return
            if target in {State.EN_ROUTE, State.ARRIVED, State.IN_PROGRESS}:
                for other in await work.orders():
                    if other.id != order.id and other.state in {
                        State.EN_ROUTE,
                        State.ARRIVED,
                        State.IN_PROGRESS,
                    }:
                        raise ValueError("Уже выполняется другая поездка.")
                await work.set_setting("availability", {"value": Availability.BUSY})
            now = utcnow()
            order.transition(target, now)
            await work.save_order(order)
            if target in CLOSED:
                others = [item for item in await work.orders() if item.id != order.id]
                if not any(
                    item.state in {State.EN_ROUTE, State.ARRIVED, State.IN_PROGRESS}
                    or (item.state == State.ACCEPTED and not item.preorder)
                    for item in others
                ):
                    status = await work.setting("availability", {"value": Availability.OFFLINE})
                    if status["value"] == Availability.BUSY:
                        await work.set_setting("availability", {"value": Availability.AVAILABLE})
            await work.event(key, "STATUS_CHANGED", actor.user_id, order.id, {"state": target})
            info = f"Статус: {status_label(target)}.\n\nЦена: {money(order.agreed_price)}."
            if target == State.ARRIVED:
                snapshot = json.loads(order.carrier_snapshot)
                carrier, vehicle = snapshot["carrier"], snapshot["vehicle"]
                info += (
                    f"\n\nАвтомобиль: {vehicle['brand']} {vehicle['model']}, {vehicle['color']}, "
                    f"{vehicle['plate']}.\n\n"
                    f"Водитель: {carrier['driver_name']}, {carrier['phone']}."
                    f"\n\nМесто: {order.pickup_address}.\n\n"
                    f"Прибытие: {local_time(now, self.timezone)}"
                )
            await self._notify(work, order, key, actor, info)

    async def legal_hold(
        self, actor: Actor, order_id: str, hold: bool, reason: str, key: str
    ) -> None:
        actor.require_owner()
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Укажите основание (до 500 символов).")
        async with self.work() as work:
            if await work.seen(key):
                return
            order = await work.get_order(order_id)
            order.legal_hold = hold
            await work.save_order(order)
            await work.event(
                key, "LEGAL_HOLD_CHANGED", actor.user_id, order.id, {"hold": hold, "reason": reason}
            )

    async def corrections(self, actor: Actor, order_id: str) -> list[dict]:
        async with self.work() as work:
            order = await work.get_order(order_id)
            order.authorize(actor)
            return [
                event
                for event in await work.events(order_id)
                if event["kind"] == "LEGAL_CORRECTION"
            ]

    async def correction(
        self, actor: Actor, order_id: str, field: str, value: str, reason: str, key: str
    ) -> None:
        actor.require_owner()
        if field not in CORRECTION_FIELDS:
            raise ValueError("Выберите поле для исправления.")
        if not value.strip() or len(value) > 500:
            raise ValueError("Укажите исправленное значение до 500 символов.")
        if not reason.strip() or len(reason) > 1000:
            raise ValueError("Укажите основание исправления до 1000 символов.")
        value = normalize_phone(value) if field == "passenger_phone" else value.strip()
        async with self.work() as work:
            order = await work.get_order(order_id)
            if await work.seen(key):
                return
            await work.event(
                key,
                "LEGAL_CORRECTION",
                actor.user_id,
                order.id,
                {"field": field, "value": value, "reason": reason.strip()},
            )
