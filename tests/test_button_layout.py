from unittest.mock import Mock

import pytest
from python_vk_bot.models import CallbackButton, TextButton

from poputka.adapters.vk.keyboards import actions, inline, menu
from poputka.domain.orders import Order, State
from poputka.domain.phone import normalize_phone


def test_inline_layout_counts_spaces_and_isolates_long_labels() -> None:
    keyboard = inline(
        [
            (label, str(n))
            for n, label in enumerate(
                ("1234 678", "12345678", "123456789", "Коротко", "Да", "Длинная подпись")
            )
        ]
    )
    assert [
        [button.label for button in row if isinstance(button, CallbackButton)]
        for row in keyboard.buttons
    ] == [
        ["1234 678", "12345678"],
        ["123456789"],
        ["Коротко", "Да"],
        ["Длинная подпись"],
    ]
    assert all(isinstance(button, CallbackButton) for row in keyboard.buttons for button in row)
    keyboard.model_dump_json()


@pytest.mark.parametrize("prices", [None, (30000, 45000)])
@pytest.mark.parametrize("state", list(State))
@pytest.mark.parametrize("owner", [True, False])
def test_order_actions_obey_vk_limits_and_label_layout(
    state: State, owner: bool, prices: tuple[int, int] | None
) -> None:
    order = Mock(
        spec=Order,
        id="test-order",
        state=state,
        proposed_price=35000,
        proposed_by="other",
        offer_version=1,
        pickup=None,
        destination=None,
    )
    for page in (0, 1):
        keyboard = actions(order, owner, "actor", page, prices=prices)
        assert len(keyboard.buttons) <= 6
        keyboard.model_dump_json()
        for row in keyboard.buttons:
            assert len(row) <= 2
            if len(row) == 2:
                assert all(
                    isinstance(button, CallbackButton) and len(button.label) <= 8 for button in row
                )


@pytest.mark.parametrize("owner", [True, False])
def test_main_keyboard_has_no_menu_button(owner: bool) -> None:
    labels = [
        button.label
        for row in menu(owner).buttons
        for button in row
        if isinstance(button, TextButton)
    ]
    assert "Меню" not in labels
    assert "Открыть меню" not in labels


@pytest.mark.parametrize("value", ["+79991234567", "8 (999) 123-45-67", "+7 999 123 45 67"])
def test_russian_phone_normalization(value: str) -> None:
    assert normalize_phone(value) == "+79991234567"


@pytest.mark.parametrize("value", ["+19991234567", "8999", "номер телефона", "+799912345678"])
def test_invalid_phone_has_input_samples(value: str) -> None:
    with pytest.raises(ValueError, match=r"\+79991234567"):
        normalize_phone(value)


@pytest.mark.parametrize(
    ("state", "prefix"),
    [(State.ACCEPTED, "📍"), (State.EN_ROUTE, "📍"), (State.IN_PROGRESS, "🏁")],
)
def test_driver_map_links_follow_stage_and_coordinate_order(state: State, prefix: str) -> None:
    from urllib.parse import parse_qs, urlparse

    from poputka.adapters.vk.keyboards import route_buttons
    from poputka.domain.geo import Coordinates

    order = Mock(
        spec=Order, state=state, pickup=Coordinates(55.7, 37.6), destination=Coordinates(56.1, 38.2)
    )
    buttons = route_buttons(order, True)
    assert [button.label for button in buttons] == [f"{prefix} 2ГИС", f"{prefix} Яндекс"]
    assert route_buttons(order, False) == []
    if state == State.IN_PROGRESS:
        assert buttons[0].link.endswith("/37.6,55.7|38.2,56.1")
        expected = "55.7,37.6~56.1,38.2"
    else:
        assert buttons[0].link.endswith("/|37.6,55.7")
        expected = "~55.7,37.6"
    assert parse_qs(urlparse(buttons[1].link).query)["rtext"] == [expected]
    keyboard = actions(
        Mock(
            spec=Order,
            id="order",
            state=state,
            pickup=order.pickup,
            destination=order.destination,
            proposed_price=35000,
            proposed_by="other",
            offer_version=1,
        ),
        True,
        "owner",
    )
    assert len(keyboard.buttons) <= 6


def test_map_links_hidden_at_arrival_and_when_coordinates_are_missing() -> None:
    from poputka.adapters.vk.keyboards import route_buttons
    from poputka.domain.geo import Coordinates

    order = Mock(
        spec=Order,
        state=State.ARRIVED,
        pickup=Coordinates(55.7, 37.6),
        destination=Coordinates(56.1, 38.2),
    )
    assert route_buttons(order, True) == []
    order.state = State.IN_PROGRESS
    order.destination = None
    assert route_buttons(order, True) == []


def test_author_review_actions_depend_on_existing_review() -> None:
    order = Mock(spec=Order, id="order", state=State.COMPLETED, pickup=None, destination=None)
    for has_review in (True, False):
        labels = [
            button.label
            for row in actions(order, False, "author", has_review=has_review).buttons
            for button in row
            if isinstance(button, CallbackButton)
        ]
        assert ("Удалить свой отзыв" in labels) == has_review
        assert ("Изменить отзыв" in labels) == has_review
        assert ("Оставить отзыв" in labels) != has_review
    assert not actions(order, True, "owner", has_review=True).buttons


@pytest.mark.parametrize("storage", [False, True])
def test_settings_layout_labels_colors_and_back_navigation(storage: bool) -> None:
    from python_vk_bot.models import ButtonColor

    from poputka.adapters.vk.keyboards import settings_menu

    keyboard = settings_menu(storage)
    expected = (
        [
            ["Резервная копия"],
            ["Ошибки доставки"],
            ["Срок хранения"],
            ["Продлить хранение"],
            ["Вернуть обычный срок"],
            ["Юридическое исправление"],
            ["Назад"],
        ]
        if storage
        else [
            ["Перевозчик", "Автомобиль"],
            ["Зона", "Тарифы"],
            ["Длительность", "Скорость"],
            ["Хранение заказов"],
            ["Персональные данные"],
            ["Подтвердить готовность"],
            ["Назад"],
        ]
    )
    assert [
        [button.label for button in row if isinstance(button, TextButton)]
        for row in keyboard.buttons
    ] == expected
    assert len(keyboard.buttons) <= 10
    for row in keyboard.buttons:
        for button in row:
            assert isinstance(button, TextButton)
            assert button.color == (
                ButtonColor.POSITIVE
                if button.label == "Подтвердить готовность"
                else ButtonColor.SECONDARY
            )
    back = keyboard.buttons[-1][0]
    assert isinstance(back, TextButton)
    assert back.payload == {"command": "/settings" if storage else "/menu"}
    keyboard.model_dump_json()
