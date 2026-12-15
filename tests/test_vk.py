import json
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from python_vk_bot import Bot, Context, Update

from poputka.adapters.vk.bot import VKNotification
from poputka.adapters.vk.router import Router
from poputka.adapters.vk.setup import Dialog
from poputka.domain.geo import Coordinates
from poputka.domain.orders import State
from poputka.infrastructure.outbox import Outbox
from tests.conftest import Harness

pytestmark = pytest.mark.integration


def incoming(
    number: int,
    text: str,
    sender: int = 2,
    peer: int = 2,
    group: int = 123,
    payload: str | None = None,
    geo: dict | None = None,
) -> Update:
    message = {
        "id": number,
        "from_id": sender,
        "peer_id": peer,
        "conversation_message_id": number,
        "text": text,
    }
    if payload is not None:
        message["payload"] = payload
    if geo is not None:
        message["geo"] = geo
    return Update.model_validate(
        {
            "type": "message_new",
            "group_id": group,
            "event_id": str(number),
            "v": "5.199",
            "object": {"message": message},
        }
    )


@pytest.fixture
async def vk(harness: Harness) -> tuple[Router, Mock, Context]:
    h = harness
    bot = Mock(spec=Bot)
    bot.send_message = AsyncMock()
    transport = cast(Bot, bot)
    router = Router(
        transport,
        h.orders,
        h.passengers,
        h.driver,
        h.settings,
        h.privacy,
        h.backups,
        Outbox(h.db, VKNotification(transport, h.orders)),
        123,
        "Europe/Moscow",
        "estimate",
    )
    return router, bot, cast(Context, Mock(spec=Context))


async def test_first_interaction_shows_documents_once_and_deduplicates(
    vk: tuple[Router, Mock, Context],
) -> None:
    router, bot, context = vk
    update = incoming(1, "Начать")
    await router.handle(update, context)
    count = bot.send_message.await_count
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    assert any(
        getattr(button, "link", None) == "https://vk.ru/@example-policy"
        for row in keyboard.buttons
        for button in row
    )
    await router.handle(update, context)
    assert bot.send_message.await_count == count


@pytest.mark.parametrize(
    ("sender", "peer", "group"), [(2, 2000000001, 123), (-1, -1, 123), (2, 2, 999)]
)
async def test_untrusted_event_context_is_ignored(
    vk: tuple[Router, Mock, Context],
    sender: int,
    peer: int,
    group: int,
) -> None:
    router, bot, context = vk
    await router.handle(incoming(1, "Начать", sender, peer, group), context)
    bot.send_message.assert_not_awaited()


async def test_payload_cannot_impersonate_owner(vk: tuple[Router, Mock, Context]) -> None:
    router, bot, context = vk
    await router.handle(
        incoming(
            1,
            "",
            payload=json.dumps(
                {
                    "command": "/settings",
                    "role": "OWNER",
                    "sender_id": 1,
                }
            ),
        ),
        context,
    )
    assert "владельцу" in bot.send_message.await_args.args[1]


async def test_native_location_keeps_draft_in_ram_until_addresses_are_given(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, _, context = vk
    router.geocoder.reverse = AsyncMock(side_effect=ValueError("offline"))
    await router.handle(incoming(1, "Заказать поездку"), context)
    await router.handle(
        incoming(
            2,
            "",
            geo={
                "type": "point",
                "coordinates": {"latitude": 55.7, "longitude": 37.6},
            },
        ),
        context,
    )
    assert router.dialogs[2].step == 0
    assert router.dialogs[2].data["pickup"]["coordinates"] == Coordinates(55.7, 37.6)
    assert await harness.orders.list_orders(harness.passenger) == []
    for number, value in enumerate(
        (
            "Москва, улица Первая, 1",
            "Москва, улица Вторая, 2",
            "+79990000002",
            "Не сохранять",
            "Нет",
        ),
        start=3,
    ):
        await router.handle(incoming(number, value), context)
    orders = await harness.orders.list_orders(harness.passenger)
    assert len(orders) == 1
    assert orders[0].pickup == Coordinates(55.7, 37.6)
    assert 2 not in router.dialogs


async def test_consent_requires_an_active_dialog_and_explicit_confirmation(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, _, context = vk
    order = await harness.complete()
    await router.handle(
        incoming(
            1,
            "",
            payload=json.dumps(
                {
                    "command": "Согласен, оставить отзыв",
                    "order_id": order.id,
                }
            ),
        ),
        context,
    )
    async with harness.db.work() as work:
        assert not any(
            event["kind"] == "REVIEW_CONSENT_GIVEN" for event in await work.events(order.id)
        )
    await router.handle(incoming(2, "/review " + order.id), context)
    await router.handle(incoming(3, "Пропустить"), context)
    assert 2 not in router.dialogs
    assert await harness.passengers.rating() == (None, 0)
    await router.handle(incoming(4, "/review " + order.id), context)
    await router.handle(incoming(5, "Согласен, оставить отзыв"), context)
    await router.handle(incoming(6, "5"), context)
    await router.handle(incoming(7, "Хорошая поездка"), context)
    assert await harness.passengers.rating() == (5, 1)


async def test_idle_drafts_expire_after_24_hours(vk: tuple[Router, Mock, Context]) -> None:
    router, _, _ = vk
    recent = Dialog("order")
    router.dialogs = {2: Dialog("order", touched=recent.touched - 86401), 3: recent}
    router.cleanup()
    assert 2 not in router.dialogs
    assert 3 in router.dialogs


def button_event(number: int, command: str, sender: int = 2, cmid: int = 100) -> Update:
    return Update.model_validate(
        {
            "type": "message_event",
            "group_id": 123,
            "event_id": str(number),
            "v": "5.199",
            "object": {
                "user_id": sender,
                "peer_id": sender,
                "event_id": str(number),
                "conversation_message_id": cmid,
                "payload": {"command": command},
            },
        }
    )


async def test_callback_changes_only_clicked_card_and_deduplicates(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, bot, context = vk
    bot.edit_message = AsyncMock()
    bot.send_message_event_answer = AsyncMock()
    order = await harness.create()
    event = button_event(1, f"/cancel {order.id}", cmid=456)
    await router.handle_event(event, context)
    assert (await harness.orders.get(harness.passenger, order.id)).state == "CANCELLED"
    bot.edit_message.assert_awaited_once()
    call = bot.edit_message.await_args
    assert call is not None
    assert call.kwargs["conversation_message_id"] == 456
    assert call.args[0] == 2
    assert "Статус: ОТМЕНЁН" in call.args[1]
    bot.send_message.assert_not_awaited()
    await router.handle_event(event, context)
    bot.edit_message.assert_awaited_once()


async def test_callback_cannot_change_another_passengers_order(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, bot, context = vk
    bot.edit_message = AsyncMock()
    bot.send_message_event_answer = AsyncMock()
    order = await harness.create()
    await router.handle_event(button_event(1, f"/cancel {order.id}", sender=3), context)
    assert (await harness.orders.get(harness.passenger, order.id)).state == "PENDING"
    bot.edit_message.assert_not_awaited()
    assert "недоступен" in bot.send_message.await_args.args[1]


async def test_price_input_sends_new_card_after_dialog(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, bot, context = vk
    bot.edit_message = AsyncMock()
    bot.send_message_event_answer = AsyncMock()
    order = await harness.create()
    await router.handle_event(button_event(1, f"/price {order.id}", sender=1), context)
    assert "330" in bot.send_message.await_args.args[1]
    bot.edit_message.assert_awaited_once()
    bot.edit_message.reset_mock()
    for number, text in enumerate(("350", "Пропустить", "Пропустить"), start=2):
        await router.handle(incoming(number, text, sender=1, peer=1), context)
    bot.edit_message.assert_not_awaited()
    text = bot.send_message.await_args.args[1]
    assert order.id[-8:] in text
    assert "СОГЛАСОВАНИЕ ЦЕНЫ" in text
    assert "350" in text
    assert 1 not in router.dialogs


async def test_start_launches_owner_setup_and_single_field_edit_keeps_other_values(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, bot, context = vk
    original = await harness.settings.get()
    await router.handle(
        incoming(1, "", sender=1, peer=1, payload=json.dumps({"command": "/field vehicle color"})),
        context,
    )
    await router.handle(incoming(2, "Чёрный", sender=1, peer=1), context)
    profile = await harness.settings.get()
    assert profile["vehicle"] == {**original["vehicle"], "color": "Чёрный"}
    assert profile["carrier"] == original["carrier"]
    assert router.dialogs[1].kind == "activation"
    async with harness.db.work() as work:
        await work.set_setting("profile", {})
    await router.handle(incoming(3, "Старт", sender=1, peer=1), context)
    assert router.dialogs[1].kind == "setup"
    assert router.dialogs[1].step == 0
    assert "Статус перевозчика" in bot.send_message.await_args.args[1]


async def test_settings_are_reply_keyboard_and_each_field_has_its_own_action(
    vk: tuple[Router, Mock, Context],
) -> None:
    router, bot, context = vk
    await router.handle(incoming(1, "Настройки", sender=1, peer=1), context)
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    assert not keyboard.inline
    await router.handle(
        incoming(2, "", sender=1, peer=1, payload=json.dumps({"command": "/fields carrier"})),
        context,
    )
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    assert not keyboard.inline
    assert any(
        button.payload == {"command": "/field carrier phone"}
        for row in keyboard.buttons
        for button in row
    )


async def test_geolocation_saves_address_and_phone_can_be_reused_then_forgotten(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, bot, context = vk
    router.geocoder.reverse = AsyncMock(return_value="Москва, Тверская улица, 1")
    await router.handle(incoming(1, "Заказать поездку"), context)
    await router.handle(
        incoming(
            2,
            "",
            geo={
                "coordinates": {"latitude": 55.7, "longitude": 37.6},
            },
        ),
        context,
    )
    assert router.dialogs[2].step == 1
    assert router.dialogs[2].data["pickup"]["address"] == "Москва, Тверская улица, 1"
    for number, text in enumerate(("Москва, Арбат, 10", "8 (999) 123-45-67"), start=3):
        await router.handle(incoming(number, text), context)
    assert await harness.passengers.saved_phone(harness.passenger) is None
    await router.handle(incoming(5, "Сохранить"), context)
    assert await harness.passengers.saved_phone(harness.passenger) == "+79991234567"
    await router.handle(incoming(6, "Нет"), context)
    order = (await harness.orders.list_orders(harness.passenger))[0]
    assert order.passenger_phone == "+79991234567"
    assert order.pickup == Coordinates(55.7, 37.6)
    assert (
        json.loads(await harness.privacy.export(harness.passenger))["saved_phone"] == "+79991234567"
    )
    for number, text in enumerate(
        ("Заказать поездку", "Первая улица, 1", "Вторая улица, 2"), start=7
    ):
        await router.handle(incoming(number, text), context)
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    assert any(
        "+79991234567" in getattr(button, "label", "") for row in keyboard.buttons for button in row
    )
    await router.handle(
        incoming(10, "", payload=json.dumps({"command": "use_saved_phone"})), context
    )
    assert router.dialogs[2].step == 3
    assert not router.dialogs[2].data.get("save_phone_choice")
    await router.handle(incoming(11, "Нет"), context)
    await router.handle(incoming(12, "", payload=json.dumps({"command": "/forget_phone"})), context)
    assert await harness.passengers.saved_phone(harness.passenger) is None
    assert len(await harness.orders.list_orders(harness.passenger)) == 2


async def test_geocoder_failure_can_be_retried_without_reentering_coordinates(
    vk: tuple[Router, Mock, Context],
) -> None:
    router, _, context = vk
    router.geocoder.reverse = AsyncMock(side_effect=[ValueError("offline"), "Москва, Арбат, 10"])
    await router.handle(incoming(1, "Заказать поездку"), context)
    await router.handle(
        incoming(
            2,
            "",
            geo={
                "coordinates": {"latitude": 55.7, "longitude": 37.6},
            },
        ),
        context,
    )
    assert router.dialogs[2].step == 0
    await router.handle(incoming(3, "", payload=json.dumps({"command": "/retry_geo"})), context)
    assert router.dialogs[2].step == 1
    assert router.dialogs[2].data["pickup"]["address"] == "Москва, Арбат, 10"
    assert "retry_geo" not in router.dialogs[2].data


async def test_declining_phone_storage_does_not_save_profile_number(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, _, context = vk
    for number, text in enumerate(
        ("Заказать поездку", "Первая, 1", "Вторая, 2", "+79991234567", "Не сохранять", "Нет"),
        start=1,
    ):
        await router.handle(incoming(number, text), context)
    assert await harness.passengers.saved_phone(harness.passenger) is None
    assert len(await harness.orders.list_orders(harness.passenger)) == 1


async def test_back_and_manual_address_change_drops_old_coordinates(
    vk: tuple[Router, Mock, Context],
) -> None:
    router, _, context = vk
    router.geocoder.reverse = AsyncMock(return_value="Москва, Арбат, 10")
    await router.handle(incoming(1, "Заказать поездку"), context)
    await router.handle(
        incoming(
            2,
            "",
            geo={
                "coordinates": {"latitude": 55.7, "longitude": 37.6},
            },
        ),
        context,
    )
    await router.handle(incoming(3, "Назад"), context)
    await router.handle(incoming(4, "Москва, Тверская улица, 1"), context)
    assert router.dialogs[2].data["pickup"]["address"] == "Москва, Тверская улица, 1"
    assert "coordinates" not in router.dialogs[2].data["pickup"]


async def test_initial_owner_setup_ends_with_readiness_confirmation(
    vk: tuple[Router, Mock, Context],
    harness: Harness,
) -> None:
    router, bot, context = vk
    async with harness.db.work() as work:
        await work.set_setting("profile", {})
        await work.set_setting("owner_readiness", {})
    await router.handle(incoming(1, "Начать", sender=1, peer=1), context)
    fields = [
        "ИП",
        "Иванов Иван Иванович",
        "Я водитель",
        "8 999 123-45-67",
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
    for number, text in enumerate(fields, start=2):
        geo = {"coordinates": {"latitude": 55.7, "longitude": 37.6}} if number == 12 else None
        await router.handle(incoming(number, text, sender=1, peer=1, geo=geo), context)
    assert router.dialogs[1].kind == "activation"
    profile = await harness.settings.get()
    assert profile["carrier"]["driver_name"] == profile["carrier"]["name"]
    assert profile["carrier"]["phone"] == "+79991234567"
    await router.handle(incoming(18, "Подтверждаю", sender=1, peer=1), context)
    assert 1 not in router.dialogs
    assert await harness.settings.ready()
    assert "Подтверждение сохранено" in bot.send_message.await_args.args[1]


@pytest.mark.parametrize("replaced", [False, True])
async def test_old_dialog_reply_button_opens_menu_without_changing_data(
    vk: tuple[Router, Mock, Context], harness: Harness, replaced: bool
) -> None:
    router, bot, context = vk
    order = await harness.complete()
    await router.handle(incoming(1, "/review " + order.id), context)
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    payload = keyboard.buttons[0][0].payload
    assert isinstance(payload, dict)
    assert payload["dialog"] == router.dialogs[2].token
    if replaced:
        await router.handle(incoming(2, "/new"), context)
    else:
        router.dialogs[2].touched -= 86401
    await router.handle(incoming(3, "", payload=json.dumps(payload)), context)
    assert 2 not in router.dialogs
    assert await harness.passengers.rating() == (None, 0)
    assert (
        bot.send_message.await_args.args[1] == "Время для изменения истекло.\n\nВыберите команду."
    )
    async with harness.db.work() as work:
        assert not any(
            event["kind"] == "REVIEW_CONSENT_GIVEN" for event in await work.events(order.id)
        )


async def test_old_callback_does_not_continue_new_dialog(vk: tuple[Router, Mock, Context]) -> None:
    router, bot, context = vk
    bot.send_message_event_answer = AsyncMock()
    router.dialogs[2] = Dialog("order")
    event = button_event(1, "/back")
    assert event.message_event is not None
    event.message_event.payload = {"command": "/back", "dialog": "old-dialog"}
    await router.handle_event(event, context)
    assert 2 not in router.dialogs
    assert (
        bot.send_message.await_args.args[1] == "Время для изменения истекло.\n\nВыберите команду."
    )
    bot.send_message_event_answer.assert_awaited_once()


async def test_review_terms_keep_dialog_and_current_consent_button_works(
    vk: tuple[Router, Mock, Context], harness: Harness
) -> None:
    router, bot, context = vk
    order = await harness.complete()
    await router.handle(incoming(1, "/review " + order.id), context)
    dialog = router.dialogs[2]
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    terms = keyboard.buttons[1][0].payload
    consent = keyboard.buttons[0][0].payload
    await router.handle(incoming(2, "", payload=json.dumps(terms)), context)
    assert router.dialogs[2] is dialog
    assert "Оператор:" in bot.send_message.await_args.args[1]
    await router.handle(incoming(3, "", payload=json.dumps(consent)), context)
    assert router.dialogs[2].kind == "review"
    await router.handle(incoming(4, "5"), context)
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    skip = next(
        button.payload
        for row in keyboard.buttons
        for button in row
        if getattr(button, "label", "") == "Пропустить"
    )
    await router.handle(incoming(5, "", payload=json.dumps(skip)), context)
    assert await harness.passengers.public_reviews() == [{"rating": 5, "text": "", "hidden": False}]


async def test_notification_renders_current_actions_and_full_id_on_registration_only(
    vk: tuple[Router, Mock, Context], harness: Harness
) -> None:
    router, bot, context = vk
    for number, text in enumerate(
        ("/new", "Первая, 1", "Вторая, 2", "89991234567", "Не сохранять", "Нет"), start=1
    ):
        await router.handle(incoming(number, text), context)
    order = (await harness.orders.list_orders(harness.passenger))[0]
    messages = [call.args[1] for call in bot.send_message.await_args_list]
    assert f"Заявка {order.id} зарегистрирована." in messages
    assert any(order.id[-8:] in message and order.id not in message for message in messages)
    await harness.orders.transition(harness.owner, order.id, State.REJECTED, "reject")
    notification = VKNotification(cast(Bot, bot), harness.orders)
    await notification.send(2, "Уведомление", 123, order.id)
    keyboard = bot.send_message.await_args.kwargs["keyboard"]
    assert not keyboard.buttons
