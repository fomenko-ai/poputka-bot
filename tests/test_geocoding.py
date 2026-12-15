from time import monotonic
from unittest.mock import Mock

import pytest

from poputka.domain.geo import Coordinates
from poputka.infrastructure.geocoding import Nominatim


async def test_reverse_geocoding_caches_identical_coordinates() -> None:
    geocoder = Nominatim("https://geo.example.org")
    geocoder._lookup = Mock(return_value="Москва, Арбат, 10")
    point = Coordinates(55.7, 37.6)
    assert await geocoder.reverse(point) == "Москва, Арбат, 10"
    assert await geocoder.reverse(point) == "Москва, Арбат, 10"
    geocoder._lookup.assert_called_once_with(point)


async def test_unconfigured_geocoding_uses_no_network() -> None:
    geocoder = Nominatim()
    geocoder._lookup = Mock()
    with pytest.raises(ValueError, match="не настроен"):
        await geocoder.reverse(Coordinates(55.7, 37.6))
    geocoder._lookup.assert_not_called()


async def test_geocoder_errors_do_not_expose_transport_details() -> None:
    geocoder = Nominatim("https://geo.example.org")
    geocoder._lookup = Mock(side_effect=OSError("sensitive transport details"))
    with pytest.raises(ValueError, match=r"^Не удалось определить адрес\.$"):
        await geocoder.reverse(Coordinates(55.7, 37.6))


def test_idle_geocoding_cache_can_be_cleared() -> None:
    geocoder = Nominatim()
    point = Coordinates(55.7, 37.6)
    geocoder.cache[point] = (monotonic() - 3601, "Москва, Арбат, 10")
    geocoder.cleanup()
    assert not geocoder.cache


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (
            {
                "country": "Россия",
                "state": "Московская область",
                "city": "Москва",
                "suburb": "Центр",
                "road": "Арбат",
                "house_number": "10",
            },
            "Москва, Центр, Арбат, 10",
        ),
        (
            {
                "state": "Московская область",
                "county": "Район",
                "village": "Деревня",
                "road": "Главная",
                "house_number": "1",
            },
            "Московская область, Район, Деревня, Главная, 1",
        ),
        ({"city": "Москва", "suburb": " москва ", "road": "Арбат"}, "Москва, Арбат"),
        ({"country": "Россия", "road": "Арбат"}, None),
    ],
)
def test_addresses_have_stable_component_order(address: dict, expected: str | None) -> None:
    from poputka.infrastructure.geocoding import format_address

    assert format_address(address) == expected
