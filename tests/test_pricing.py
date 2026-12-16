from unittest.mock import Mock, patch

import pytest

from poputka.application.pricing_service import estimate_text, estimates
from poputka.domain.geo import Coordinates
from poputka.domain.orders import Order
from poputka.domain.tariffs import Tariff


@pytest.mark.parametrize(
    ("distance", "expected"),
    [(0, (10000, 10000)), (1, (13000, 14500)), (0.0005, (10002, 10002))],
)
def test_price_range_includes_base_fare_and_rounds_each_bound_to_kopecks(
    distance: float, expected: tuple[int, int]
) -> None:
    order = Mock(spec=Order, pickup=Coordinates(55.7, 37.6), destination=Coordinates(55.71, 37.61))
    with patch("poputka.application.pricing_service.haversine", return_value=distance):
        assert estimates(order, Tariff(base_fare=10000, route_factor="1.5")) == expected


@pytest.mark.parametrize(
    ("pickup", "destination"), [(None, None), (None, Coordinates(0, 0)), (Coordinates(0, 0), None)]
)
def test_price_range_requires_both_coordinates(
    pickup: Coordinates | None, destination: Coordinates | None
) -> None:
    assert estimates(Mock(spec=Order, pickup=pickup, destination=destination), Tariff()) is None


@pytest.mark.parametrize(
    ("prices", "expected"),
    [
        ((30000, 45000), "Расчетная стоимость: 300 - 450 ₽"),
        ((30025, 45038), "Расчетная стоимость: 300.25 - 450.38 ₽"),
        ((0, 0), "Расчетная стоимость: 0 - 0 ₽"),
        (None, "Расчетная стоимость недоступна"),
    ],
)
def test_price_range_format(prices: tuple[int, int] | None, expected: str) -> None:
    assert estimate_text(prices) == expected


@pytest.mark.parametrize(
    ("distance", "factor", "speed", "minutes"),
    [(5, "1.3", 30, 13), (5, "1.3", 40, 10), (1, "1", 40, 2), (0, "1.3", 40, 1)],
)
def test_duration_uses_route_factor_speed_and_rounds_up(
    distance: float, factor: str, speed: int, minutes: int
) -> None:
    from poputka.application.duration_service import estimate_duration

    order = Mock(spec=Order, pickup=Coordinates(0, 0), destination=Coordinates(0, 1))
    with patch("poputka.application.duration_service.haversine", return_value=distance):
        assert estimate_duration(order, factor, speed) == minutes


@pytest.mark.parametrize(
    ("pickup", "destination"), [(None, None), (None, Coordinates(0, 0)), (Coordinates(0, 0), None)]
)
def test_duration_requires_both_coordinates(
    pickup: Coordinates | None, destination: Coordinates | None
) -> None:
    from poputka.application.duration_service import estimate_duration

    order = Mock(spec=Order, pickup=pickup, destination=destination)
    assert estimate_duration(order, "1.3", 40) is None
