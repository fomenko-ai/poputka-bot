import asyncio
import csv
import hashlib
import io
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from poputka.application.settings_service import SettingsService
from poputka.compliance.order_journal import export_journal
from poputka.compliance.retention import add_months, prune_connection
from poputka.domain.documents import DocumentLinks
from poputka.domain.orders import State, utcnow
from poputka.infrastructure.audit import warn_conflicts
from poputka.infrastructure.backup import restore
from poputka.infrastructure.database.engine import Database
from poputka.infrastructure.database.models import OutboxRow
from poputka.infrastructure.outbox import Outbox
from tests.conftest import Harness

pytestmark = pytest.mark.integration


async def test_order_and_price_lifecycle_is_durable_and_idempotent(harness: Harness) -> None:
    h = harness
    order = await h.accept(await h.create())
    for target in (State.EN_ROUTE, State.ARRIVED, State.IN_PROGRESS):
        await h.orders.transition(h.owner, order.id, target, "status-" + target)
    await h.orders.propose(h.passenger, order.id, 40000, "Изменение маршрута", "change")
    proposed = await h.orders.get(h.owner, order.id)
    assert proposed.agreed_price == 30000
    await h.orders.decline(h.owner, order.id, proposed.offer_version, "decline")
    assert (await h.orders.get(h.owner, order.id)).agreed_price == 30000
    await h.orders.propose(h.passenger, order.id, 42000, "Остановка", "change-again")
    proposed = await h.orders.get(h.owner, order.id)
    await h.orders.accept(h.owner, order.id, proposed.offer_version, "agree-change")
    await h.orders.accept(h.owner, order.id, proposed.offer_version, "agree-change")
    await h.orders.propose(h.owner, order.id, 50000, "Ожидание", "unconfirmed")
    await h.orders.transition(h.owner, order.id, State.COMPLETED, "complete")
    restarted = Database(h.db.url)
    try:
        async with restarted.work() as work:
            saved = await work.get_order(order.id)
            events = await work.events(order.id)
        assert saved.state == State.COMPLETED
        assert saved.agreed_price == 42000
        assert saved.proposed_price is None
        changes = [event for event in events if event["kind"] == "PRICE_AGREED"]
        assert len(changes) == 2
        assert changes[-1]["data"]["previous_price"] == 30000
        assert changes[-1]["data"]["reason"] == "Остановка"
    finally:
        await restarted.close()
    with pytest.raises(ValueError, match="закрыт"):
        await h.orders.propose(h.owner, order.id, 10000, "Изменение", "after-completion")


async def test_concurrent_confirmation_cannot_double_book(harness: Harness) -> None:
    h = harness
    first, second = await h.create(), await h.create()
    for order in (first, second):
        await h.orders.propose(h.owner, order.id, 30000, "", "offer-" + order.id)
    results = await asyncio.gather(
        *(
            h.orders.accept(h.passenger, order.id, 1, "accept-" + order.id)
            for order in (first, second)
        ),
        return_exceptions=True,
    )
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, ValueError) for result in results) == 1
    saved = [await h.orders.get(h.owner, order.id) for order in (first, second)]
    winner = next(order for order in saved if order.state == State.ACCEPTED)
    loser = next(order for order in saved if order.state == State.NEGOTIATING)
    assert loser.agreed_price is None
    await h.orders.transition(h.passenger, winner.id, State.CANCELLED, "cancel-winner")
    await h.orders.accept(h.passenger, loser.id, 1, "accept-after-cancel")
    assert (await h.orders.get(h.owner, loser.id)).state == State.ACCEPTED


async def test_slot_snapshot_and_default_changes(harness: Harness) -> None:
    h = harness
    start = utcnow() + timedelta(days=1)
    first = await h.accept(await h.create(start), slot=90)
    await h.settings.update(h.owner, "slot_minutes", {"value": 30}, "slot-default")
    second = await h.create(start + timedelta(minutes=90))
    await h.accept(second)
    saved = await h.orders.get(h.owner, first.id)
    assert saved.slot_minutes == 90
    assert second.slot_minutes == 30
    await h.settings.update(h.owner, "vehicle", {"plate": "В456ВВ77"}, "vehicle-change")
    with pytest.raises(ValueError, match="отключён"):
        await h.settings.ready()
    assert (await h.orders.get(h.owner, first.id)).carrier_snapshot == first.carrier_snapshot
    journal = list(
        csv.DictReader(
            io.StringIO(
                (await export_journal(h.db.work, h.owner, "Europe/Moscow")).decode("utf-8-sig")
            ),
            delimiter=";",
        )
    )
    row = next(row for row in journal if row["Номер"] == first.id)
    assert row["Госномер"] == "А123АА77"
    changed = DocumentLinks(
        "https://vk.ru/@new-policy", h.documents.carrier_info_url, h.documents.terms_url
    )
    with pytest.raises(ValueError, match="отключён"):
        await SettingsService(h.db.work, changed).ready()
    async with h.db.work() as work:
        profile = await work.setting("profile", {})
    assert "documents" not in profile


async def test_authorization_and_stale_arrival_offer(harness: Harness) -> None:
    h = harness
    order = await h.create(utcnow() + timedelta(days=1))
    with pytest.raises(ValueError, match="недоступен"):
        await h.orders.get(h.stranger, order.id)
    with pytest.raises(ValueError, match="владельцу"):
        await h.settings.update(h.passenger, "slot_minutes", {"value": 30}, "forged-owner")
    await h.orders.propose(h.owner, order.id, 30000, "", "offer")
    await h.orders.arrival_plan(h.owner, order.id, utcnow() + timedelta(days=2), "reschedule")
    with pytest.raises(ValueError, match="устарело"):
        await h.orders.accept(h.passenger, order.id, 1, "stale")
    async with h.db.work() as work:
        assert not await work.seen("stale")


async def test_separate_review_consent_and_erasure_in_backup(
    harness: Harness, tmp_path: Path
) -> None:
    h = harness
    order = await h.complete()
    with pytest.raises(ValueError, match="согласие"):
        await h.passengers.review(h.passenger, order.id, 5, "Хорошо", "no-consent")
    consent = await h.passengers.review_consent(h.passenger, order.id)
    with pytest.raises(ValueError, match="пассажиру"):
        await h.passengers.consent(h.stranger, order.id, consent["hash"], "forged")
    with pytest.raises(ValueError, match="изменились"):
        await h.passengers.consent(h.passenger, order.id, "invalid-hash", "invalid")
    await h.passengers.consent(h.passenger, order.id, consent["hash"], "consent")
    await h.passengers.consent(h.passenger, order.id, consent["hash"], "consent")
    await h.passengers.review(h.passenger, order.id, 5, "Хорошо", "review")
    assert await h.passengers.rating() == (5, 1)
    async with h.db.work() as work:
        events = await work.events(order.id)
    evidence = [event for event in events if event["kind"] == "REVIEW_CONSENT_GIVEN"]
    assert len(evidence) == 1
    assert evidence[0]["data"]["text"] == consent["text"]
    assert (
        evidence[0]["data"]["hash"]
        == hashlib.sha256((consent["summary"] + "\n\n" + consent["text"]).encode()).hexdigest()
    )
    backup = await h.backups.create()
    await h.privacy.remove_review(h.passenger, order.id, "Отзыв согласия", "erase")
    await h.backups.maintain()
    assert await h.passengers.rating() == (None, 0)
    with pytest.raises(ValueError, match="согласие"):
        await h.passengers.review(h.passenger, order.id, 4, "Новый", "revoked")
    restored = tmp_path / "restored.db"
    await asyncio.to_thread(restore, backup, restored)
    with closing(sqlite3.connect(restored)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM reviews").fetchone() == (0,)
        assert connection.execute("SELECT COUNT(*) FROM orders").fetchone() == (1,)
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    with pytest.raises(FileExistsError):
        await asyncio.to_thread(restore, backup, restored)


async def test_calendar_cleanup_protects_active_held_and_boundary_orders(harness: Harness) -> None:
    h = harness
    now = utcnow()
    cutoff = add_months(now, -6)
    source = await h.create()
    closed = replace(
        source,
        id="old-closed",
        state=State.COMPLETED,
        closed_at=cutoff - timedelta(seconds=1),
        completed_at=cutoff,
    )
    held = replace(closed, id="old-held", legal_hold=True)
    active = replace(source, id="old-active", created_at=now - timedelta(days=500))
    boundary = replace(closed, id="boundary", closed_at=cutoff)
    async with h.db.work() as work:
        for order in (closed, held, active, boundary):
            await work.save_order(order)

    def prune() -> int:
        with closing(sqlite3.connect(h.path)) as connection:
            return prune_connection(connection, now)

    assert await asyncio.to_thread(prune) == 1
    async with h.db.work() as work:
        remaining = {order.id for order in await work.orders()}
    assert closed.id not in remaining
    assert {held.id, active.id, boundary.id} <= remaining


async def test_events_are_append_only_and_notifications_contain_snapshot(harness: Harness) -> None:
    h = harness
    order = await h.accept(await h.create())
    await h.orders.transition(h.owner, order.id, State.EN_ROUTE, "enroute")
    await h.orders.transition(h.owner, order.id, State.ARRIVED, "arrived")
    async with h.db.sessions() as session:
        messages = list(await session.scalars(select(OutboxRow.text)))
    arrival = next(message for message in messages if "Прибытие:" in message)
    assert "А123АА77" in arrival
    assert "Иванов Иван Иванович" in arrival
    assert "+79990000001" in arrival
    assert order.pickup_address in arrival
    async with h.db.sessions() as session:
        with pytest.raises(DBAPIError):
            await session.execute(text("UPDATE order_events SET kind='FORGED'"))
        await session.rollback()
    await h.orders.correction(
        h.owner, order.id, "pickup_address", "Москва, Первая, 2", "Ошибка номера дома", "correction"
    )
    async with h.db.work() as work:
        assert any(event["kind"] == "LEGAL_CORRECTION" for event in await work.events(order.id))


async def test_delayed_trip_warning_is_sent_once(harness: Harness) -> None:
    h = harness
    current = await h.accept(await h.create())
    await h.orders.transition(h.owner, current.id, State.EN_ROUTE, "enroute")
    await h.orders.transition(h.owner, current.id, State.ARRIVED, "arrived")
    future = await h.accept(await h.create(current.planned_end + timedelta(minutes=1)))
    now = utcnow()
    async with h.db.work() as work:
        saved = await work.get_order(current.id)
        saved.planned_end = now - timedelta(minutes=1)
        await work.save_order(saved)
        saved = await work.get_order(future.id)
        saved.planned_start = now + timedelta(minutes=20)
        await work.save_order(saved)
    await warn_conflicts(h.db.work, 1)
    await warn_conflicts(h.db.work, 1)
    async with h.db.work() as work:
        events = await work.events(current.id)
    assert sum(event["kind"] == "SLOT_WARNING" for event in events) == 1


class RecordingPort:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str, int]] = []
        self.fail = True

    async def send(
        self, platform_id: int, text: str, random_id: int, order_id: str | None = None
    ) -> None:
        self.calls.append((platform_id, text, random_id))
        if self.fail:
            raise ConnectionError("temporary failure")


async def test_outbox_retries_with_same_random_id_and_clears_delivered_text(
    harness: Harness,
) -> None:
    h = harness
    port = RecordingPort()
    outbox = Outbox(h.db, port)
    async with h.db.work() as work:
        await work.notify("test-notification", 2, "Registered order")
    await outbox.dispatch()
    async with h.db.sessions.begin() as session:
        row = await session.scalar(select(OutboxRow))
        assert row is not None
        assert row.attempts == 1
        assert row.delivered_at is None
        row.next_attempt = utcnow() - timedelta(seconds=1)
    port.fail = False
    await outbox.dispatch()
    assert len(port.calls) == 2
    assert port.calls[0][2] == port.calls[1][2] != 0
    async with h.db.sessions() as session:
        row = await session.scalar(select(OutboxRow))
        assert row is not None
        assert row.delivered_at is not None
        assert row.text == ""


async def test_privacy_export_does_not_expose_other_passenger_orders(harness: Harness) -> None:
    h = harness
    order = await h.create()
    exported = json.loads(await h.privacy.export(h.passenger))
    assert exported["orders"][0]["id"] == order.id
    assert json.loads(await h.privacy.export(h.stranger))["orders"] == []


async def test_overlapping_preorders_warn_but_cannot_execute_together(harness: Harness) -> None:
    h = harness
    start = utcnow() + timedelta(days=1)
    first = await h.accept(await h.create(start), slot=60)
    second = await h.create(start + timedelta(minutes=15))
    candidate, conflicts = await h.orders.duration_conflicts(h.owner, second.id, 30)
    assert candidate.slot_minutes == 30
    assert [order.id for order in conflicts] == [first.id]
    second = await h.accept(second)
    assert second.state == State.ACCEPTED
    await h.orders.transition(h.owner, first.id, State.EN_ROUTE, "first-enroute")
    with pytest.raises(ValueError, match="другая поездка"):
        await h.orders.transition(h.owner, second.id, State.EN_ROUTE, "second-enroute")
    await h.orders.transition(h.owner, first.id, State.CANCELLED, "first-cancel")
    await h.orders.transition(h.owner, second.id, State.EN_ROUTE, "second-enroute")


async def test_public_reviews_are_anonymous_and_owner_can_only_hide_text(harness: Harness) -> None:
    h = harness
    order = await h.complete()
    consent = await h.passengers.review_consent(h.passenger, order.id)
    await h.passengers.consent(h.passenger, order.id, consent["hash"], "consent")
    await h.passengers.review(h.passenger, order.id, 5, "Хорошая поездка", "review")
    assert await h.passengers.public_reviews() == [
        {"rating": 5, "text": "Хорошая поездка", "hidden": False}
    ]
    for actor in (h.owner, h.stranger):
        with pytest.raises(ValueError, match="пассажиру"):
            await h.passengers.review(actor, order.id, 1, "Подмена", "forged-review")
        with pytest.raises(ValueError, match="автор"):
            await h.privacy.remove_review(actor, order.id, "Удаление", "forged-delete")
    await h.passengers.moderate(h.owner, order.id, "Персональные данные", "moderate")
    assert await h.passengers.public_reviews() == [{"rating": 5, "text": "", "hidden": True}]
    assert await h.passengers.rating() == (5, 1)
    await h.passengers.review(h.passenger, order.id, 4, "Исправленный отзыв", "edit-review")
    assert await h.passengers.rating() == (4, 1)
    assert (await h.passengers.public_reviews())[0]["text"] == ""
    async with h.db.work() as work:
        assert (await work.reviews())[0]["text"] == "Исправленный отзыв"
    await h.privacy.remove_review(h.passenger, order.id, "Отзыв согласия", "erase-review")
    assert await h.passengers.public_reviews() == []


async def test_new_review_and_phone_survive_maintenance_after_previous_erasure(
    harness: Harness,
) -> None:
    h = harness
    order = await h.complete()
    consent = await h.passengers.review_consent(h.passenger, order.id)
    await h.passengers.consent(h.passenger, order.id, consent["hash"], "consent")
    await h.passengers.review(h.passenger, order.id, 5, "Первый", "review")
    await h.passengers.save_phone(h.passenger, "+79991234567")
    old_backup = await h.backups.create()
    await h.privacy.erase_optional_data(h.passenger, "erase-all")
    await h.privacy.erase_optional_data(h.passenger, "erase-all")
    await h.backups.maintain()
    assert await h.passengers.saved_phone(h.passenger) is None
    assert await h.passengers.public_reviews() == []
    assert (await h.orders.get(h.passenger, order.id)).passenger_phone == order.passenger_phone
    with closing(sqlite3.connect(old_backup)) as connection:
        assert connection.execute("SELECT COUNT(*) FROM reviews").fetchone() == (0,)
        assert connection.execute(
            "SELECT saved_phone FROM users WHERE id=?", (h.passenger.user_id,)
        ).fetchone() == (None,)
    with pytest.raises(ValueError, match="согласие"):
        await h.passengers.review(h.passenger, order.id, 4, "Без согласия", "revoked")
    await h.passengers.consent(h.passenger, order.id, consent["hash"], "new-consent")
    await h.passengers.review(h.passenger, order.id, 4, "Новый", "new-review")
    await h.passengers.save_phone(h.passenger, "89997654321")
    new_backup = await h.backups.create()
    await h.backups.maintain()
    assert await h.passengers.saved_phone(h.passenger) == "+79997654321"
    assert await h.passengers.rating() == (4, 1)
    with closing(sqlite3.connect(new_backup)) as connection:
        assert connection.execute("SELECT text FROM reviews").fetchone() == ("Новый",)
        assert connection.execute(
            "SELECT saved_phone FROM users WHERE id=?", (h.passenger.user_id,)
        ).fetchone() == ("+79997654321",)


async def test_corrections_preserve_original_order_and_are_authorized(harness: Harness) -> None:
    h = harness
    order = await h.create()
    for actor in (h.passenger, h.stranger):
        with pytest.raises(ValueError, match="владельцу"):
            await h.orders.correction(
                actor, order.id, "passenger_phone", "89991234567", "Ошибка", "forged"
            )
    await h.orders.correction(
        h.owner, order.id, "passenger_phone", "89991234567", "Ошибка", "correct"
    )
    await h.orders.correction(
        h.owner, order.id, "passenger_phone", "89991234567", "Ошибка", "correct"
    )
    saved = await h.orders.get(h.passenger, order.id)
    assert saved.passenger_phone == order.passenger_phone
    corrections = await h.orders.corrections(h.passenger, order.id)
    assert len(corrections) == 1
    assert corrections[0]["data"] == {
        "field": "passenger_phone",
        "value": "+79991234567",
        "reason": "Ошибка",
    }
    with pytest.raises(ValueError, match="недоступен"):
        await h.orders.corrections(h.stranger, order.id)


async def test_approach_interval_is_checked_and_persisted_with_offer(harness: Harness) -> None:
    from poputka.domain.orders import overlaps

    h = harness
    now = utcnow()
    other = await h.accept(await h.create(now + timedelta(minutes=1)), slot=4)
    order = await h.create()
    arrival = now + timedelta(minutes=10)
    candidate, conflicts = await h.orders.duration_conflicts(h.owner, order.id, 30, 10, arrival)
    assert [item.id for item in conflicts] == [other.id]
    assert candidate.busy_start == now
    assert not overlaps(replace(candidate, approach_minutes=0), other)
    assert not overlaps(candidate, replace(other, planned_start=candidate.planned_end))
    await h.orders.propose(h.owner, order.id, 30000, "", "approach-offer", 30, 10, arrival)
    saved = await h.orders.get(h.passenger, order.id)
    assert saved.approach_minutes == 10
    assert saved.planned_start == arrival
    assert saved.planned_end == now + timedelta(minutes=40)
    await h.orders.accept(h.passenger, order.id, saved.offer_version, "approach-agreed")
    agreed = await h.orders.get(h.owner, order.id)
    assert agreed.busy_start == now
    assert agreed.planned_end == now + timedelta(minutes=40)


@pytest.mark.parametrize("speed", [0, -1, 201, 40.5, True])
async def test_average_speed_rejects_invalid_values(harness: Harness, speed: object) -> None:
    with pytest.raises(ValueError, match="Средняя скорость"):
        await harness.settings.update(harness.owner, "average_speed_kmh", {"value": speed}, "speed")
    assert (await harness.settings.ready())["average_speed_kmh"] == 40


@pytest.mark.parametrize("minutes", [-1, 1441])
async def test_invalid_approach_does_not_change_order(harness: Harness, minutes: int) -> None:
    order = await harness.create()
    with pytest.raises(ValueError, match="Время до точки старта"):
        await harness.orders.propose(
            harness.owner, order.id, 30000, "", "invalid-approach", 30, minutes
        )
    saved = await harness.orders.get(harness.owner, order.id)
    assert saved.approach_minutes is None
    assert saved.proposed_price is None
