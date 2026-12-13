import json
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from python_vk_bot import Bot, Context, Update

from poputka.adapters.vk.bot import VKNotification
from poputka.adapters.vk.router import Router
from poputka.adapters.vk.setup import Dialog
from poputka.domain.geo import Coordinates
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
        Outbox(h.db, VKNotification(transport)),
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
    assert any(
        "[https://vk.ru/@example-policy|" in call.args[1]
        for call in bot.send_message.await_args_list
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
        ("Москва, улица Первая, 1", "Москва, улица Вторая, 2", "+79990000002", "Нет"), start=3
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
