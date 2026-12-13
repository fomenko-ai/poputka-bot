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


@pytest.mark.parametrize("state", list(State))
@pytest.mark.parametrize("owner", [True, False])
def test_order_actions_obey_vk_limits_and_label_layout(state: State, owner: bool) -> None:
    order = Mock(
        spec=Order,
        id="test-order",
        state=state,
        proposed_price=35000,
        proposed_by="other",
        offer_version=1,
    )
    for page in (0, 1):
        keyboard = actions(order, owner, "actor", page)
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
    with pytest.raises(ValueError, match=r"\+7 999"):
        normalize_phone(value)
