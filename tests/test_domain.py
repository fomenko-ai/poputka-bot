from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from poputka.adapters.vk.links import document_link
from poputka.adapters.vk.passenger import collect_order, new_order, parse_local_datetime
from poputka.adapters.vk.setup import Dialog, collect_setup, rubles_to_kopecks, setup_fields
from poputka.compliance.retention import add_months
from poputka.domain.geo import Coordinates, haversine
from poputka.domain.orders import Order, State, overlaps
from poputka.domain.tariffs import Tariff
from poputka.domain.users import Actor, Role


@pytest.mark.parametrize(("distance", "expected"), [(0, 10000), (1, 13900), (10, 49000)])
def test_estimate_uses_base_fare_and_route_factor(distance: float, expected: int) -> None:
    assert Tariff(base_fare=10000).estimate(distance) == expected


def test_estimate_rounds_half_up_and_can_be_zero() -> None:
    assert Tariff(base_fare=0, price_per_km=1, route_factor="1.5").estimate(1) == 2
    assert Tariff(price_per_km=0).estimate(10) == 0


@pytest.mark.parametrize("distance", [-1, float("nan"), float("inf")])
def test_invalid_distance_is_rejected(distance: float) -> None:
    with pytest.raises(ValueError, match="расстояние"):
        Tariff().estimate(distance)


@pytest.mark.parametrize(("text", "expected"), [("150", 15000), ("150,50", 15050), ("0", 0)])
def test_ruble_input(text: str, expected: int) -> None:
    assert rubles_to_kopecks(text) == expected


@pytest.mark.parametrize("text", ["nan", "-1", "1.001", "1000001", "1e3"])
def test_invalid_ruble_input(text: str) -> None:
    with pytest.raises(ValueError, match=r"сумму|Сумма"):
        rubles_to_kopecks(text)


def test_order_requires_address_after_native_geolocation() -> None:
    dialog = Dialog("order")
    location = Coordinates(55.7, 37.6)
    assert not collect_order(dialog, "", location, "Europe/Moscow")
    assert dialog.step == 0
    for text in ("Москва, улица Первая, 1", "Москва, улица Вторая, 2", "+79990000002", "Нет"):
        ready = collect_order(dialog, text, None, "Europe/Moscow")
    assert ready
    order = new_order(dialog)
    assert order.pickup == location
    assert order.destination is None


def test_setup_uses_native_geolocation_and_reuses_driver_name() -> None:
    dialog = Dialog("setup")
    values = [
        "ИП",
        "Иванов Иван Иванович",
        "Я же водитель",
        "+79990000001",
        "Лада",
        "Веста",
        "А123АА77",
        "Белый",
        "00:00",
        "00:00",
        "",
        "50",
        "150",
        "30",
        "1.3",
    ]
    for value in values:
        ready = collect_setup(dialog, value, Coordinates(55.7, 37.6))
    assert ready
    profile = dialog.data["profile"]
    assert profile["carrier"]["driver_name"] == profile["carrier"]["name"]
    assert profile["tariff"]["base_fare"] == 15000
    assert profile["area"]["latitude"] == 55.7
    assert not {field[1] for field in setup_fields()} & {
        "tolerance",
        "privacy_policy_url",
        "terms_url",
    }
    center = Dialog("setup", data={"section": "area"})
    with pytest.raises(ValueError, match="геопозицию"):
        collect_setup(center, "55.7,37.6")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://vk.ru/@example", "[https://vk.ru/@example|Политика]"),
        ("https://example.ru/privacy", "Политика: https://example.ru/privacy"),
        ("https://vk.ru.example.com/privacy", "Политика: https://vk.ru.example.com/privacy"),
    ],
)
def test_document_link_uses_full_hostname(url: str, expected: str) -> None:
    assert document_link(url, "Политика") == expected


def test_calendar_retention_and_local_time() -> None:
    assert add_months(datetime(2024, 8, 31, tzinfo=UTC), 6) == datetime(2025, 2, 28, tzinfo=UTC)
    assert add_months(datetime(2023, 8, 31, tzinfo=UTC), 6).day == 29
    assert parse_local_datetime("2026-12-13 12:00", "Europe/Moscow").hour == 9
    for value in ("2026-03-29 02:30", "2026-10-25 02:30"):
        with pytest.raises(ValueError, match="местное время"):
            parse_local_datetime(value, "Europe/Berlin")


def test_price_agreement_requires_other_party_and_preserves_old_price() -> None:
    now = datetime(2026, 12, 13, tzinfo=UTC)
    passenger = Actor("passenger", 2, Role.PASSENGER, True)
    owner = Actor("owner", 1, Role.OWNER, True)
    order = Order(
        "order",
        passenger.user_id,
        "A",
        "B",
        "+79990000002",
        "Нет",
        now,
        now,
        now + timedelta(hours=1),
    )
    order.propose(owner, 30000, "", now, 15)
    with pytest.raises(ValueError, match="другая сторона"):
        order.accept_offer(owner, 1, now)
    order.accept_offer(passenger, 1, now)
    order.transition(State.EN_ROUTE, now)
    order.transition(State.ARRIVED, now)
    order.transition(State.IN_PROGRESS, now)
    with pytest.raises(ValueError, match="причину"):
        order.propose(passenger, 40000, "", now, 15)
    order.propose(passenger, 40000, "Изменение маршрута", now, 15)
    assert order.agreed_price == 30000
    with pytest.raises(ValueError, match="устарело"):
        order.accept_offer(owner, 1, now)
    with pytest.raises(ValueError, match="истекло"):
        order.accept_offer(owner, 2, now + timedelta(minutes=15))
    change = order.accept_offer(owner, 2, now)
    assert change["previous_price"] == 30000
    assert order.agreed_price == 40000
    order.propose(owner, 50000, "Ожидание", now, 15)
    order.transition(State.COMPLETED, now)
    assert order.proposed_price is None
    with pytest.raises(ValueError, match="закрыт"):
        order.propose(owner, 50000, "Ожидание", now, 15)
    adjacent = replace(
        order,
        id="other",
        planned_start=order.planned_end,
        planned_end=order.planned_end + timedelta(hours=1),
    )
    assert not overlaps(order, adjacent)
    assert overlaps(
        order, replace(adjacent, planned_start=order.planned_end - timedelta(seconds=1))
    )


def test_haversine_uses_geographic_coordinates() -> None:
    assert haversine(Coordinates(0, 0), Coordinates(0, 1)) == pytest.approx(111.195, rel=0.001)
    with pytest.raises(ValueError, match="Широта"):
        Coordinates(91, 0)


@pytest.mark.parametrize(
    ("timezone", "expected"),
    [
        ("Europe/Kaliningrad", "02:00 (КЛН)"),
        ("Europe/Moscow", "03:00 (МСК)"),
        ("Asia/Yekaterinburg", "05:00 (ЕКБ)"),
        ("Asia/Kamchatka", "12:00 (КАМЧ)"),
        ("Asia/Kolkata", "05:30 (UTC+05:30)"),
    ],
)
def test_order_time_uses_configured_timezone(timezone: str, expected: str) -> None:
    from poputka.application.order_text import local_time

    assert local_time(datetime(2026, 12, 15, tzinfo=UTC), timezone) == f"15.12.2026 в {expected}"


def test_vehicle_plate_is_normalized_before_validation() -> None:
    from poputka.domain.vehicles import Vehicle

    assert Vehicle("Лада", "Веста", "а123аа77", "Белый").plate == "А123АА77"
