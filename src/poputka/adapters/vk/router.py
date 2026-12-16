import json
import logging
from datetime import datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from python_vk_bot import Bot, Context, Update
from python_vk_bot.models import CallbackButton, Keyboard, LocationButton, TextButton

from poputka.adapters.vk.driver import describe
from poputka.adapters.vk.keyboards import (
    MAIN_ACTIONS,
    PRIVACY_ACTIONS,
    action_color,
    actions,
    controls,
    inline,
    menu,
    settings_menu,
    text_menu,
)
from poputka.adapters.vk.passenger import (
    collect_order,
    new_order,
    order_prompt,
    parse_local_datetime,
    price_to_kopecks,
)
from poputka.adapters.vk.setup import FIELD_LABELS, SAMPLES, Dialog, collect_setup, setup_fields
from poputka.application.driver_service import DriverService
from poputka.application.duration_service import estimate_duration
from poputka.application.order_service import OrderService
from poputka.application.order_text import (
    CORRECTION_FIELDS,
    conflict_text,
    corrections_text,
    order_number,
    route,
)
from poputka.application.passenger_service import PassengerService
from poputka.application.pricing_service import estimate_text, estimates, money
from poputka.application.settings_service import READINESS_TEXT, SettingsService, readiness_digest
from poputka.compliance.order_journal import export_journal
from poputka.compliance.privacy import PrivacyService
from poputka.domain.geo import Coordinates
from poputka.domain.orders import CLOSED, CONFIRMED, State, status_label
from poputka.domain.phone import normalize_phone
from poputka.domain.tariffs import Tariff
from poputka.domain.users import Actor, Role
from poputka.infrastructure.backup import Backups
from poputka.infrastructure.geocoding import Nominatim
from poputka.infrastructure.outbox import Outbox

logger = logging.getLogger(__name__)


class Router:
    def __init__(
        self,
        bot: Bot,
        orders: OrderService,
        passengers: PassengerService,
        driver: DriverService,
        settings: SettingsService,
        privacy: PrivacyService,
        backups: Backups,
        outbox: Outbox,
        group_id: int,
        timezone: str,
        geocoder: Nominatim | None = None,
    ) -> None:
        self.bot, self.orders, self.passengers = bot, orders, passengers
        self.driver, self.settings, self.privacy = driver, settings, privacy
        self.backups, self.outbox = backups, outbox
        self.group_id, self.timezone = group_id, timezone
        self.geocoder = geocoder or Nominatim()
        self.dialogs: dict[int, Dialog] = {}
        self.rates: dict[int, tuple[float, int]] = {}
        self.processed: dict[str, float] = {}
        self.introduced: dict[int, float] = {}

    def menu(self, owner: bool) -> Keyboard:
        return menu(owner, self.settings.documents)

    def dialog_controls(self, peer: int) -> Keyboard | None:
        dialog = self.dialogs.get(peer)
        if dialog is None:
            return None
        settings_input = (
            dialog.kind == "activation"
            or (dialog.kind == "setup" and bool(dialog.data.get("field")))
            or (
                dialog.kind == "parameter"
                and dialog.data.get("command") in {"/slot", "/retention", "/speed"}
            )
        )
        return controls(cancel=not settings_input)

    def dialog_keyboard(self, peer: int, keyboard: Keyboard | None) -> Keyboard | None:
        dialog = self.dialogs.get(peer)
        if keyboard is None or dialog is None:
            return keyboard
        keyboard = keyboard.model_copy(deep=True)
        dialog_commands = {
            "/back",
            "/retry_geo",
            "/duration_continue",
            "/duration_edit",
            "/review_terms",
        }
        for row in keyboard.buttons:
            for button in row:
                if not isinstance(button, (TextButton, CallbackButton)):
                    continue
                payload = getattr(button, "payload", None)
                if payload is None and isinstance(button, TextButton):
                    payload = {"command": button.label}
                if not isinstance(payload, dict):
                    continue
                command = payload.get("command")
                if keyboard.inline and command not in dialog_commands:
                    continue
                if command in MAIN_ACTIONS.values() and command != "/back":
                    continue
                button.payload = {**payload, "dialog": dialog.token}
        return keyboard

    async def stale_dialog_button(self, actor: Actor, payload: dict) -> bool:
        token = payload.get("dialog")
        if token is None:
            return False
        dialog = self.dialogs.get(actor.platform_id)
        if dialog is not None and token == dialog.token:
            return False
        self.dialogs.pop(actor.platform_id, None)
        await self.say(
            actor.platform_id,
            "Время для изменения истекло.\n\nВыберите команду.",
            self.menu(actor.role == Role.OWNER),
        )
        return True

    async def say(self, peer: int, text: str, keyboard: Keyboard | None = None) -> None:
        # VK limits message length; splitting messages does not change the registered order.
        for offset in range(0, len(text), 3500):
            await self.bot.send_message(
                peer,
                text[offset : offset + 3500],
                keyboard=self.dialog_keyboard(peer, keyboard or self.dialog_controls(peer)),
                dont_parse_links=True,
            )

    def cleanup(self) -> None:
        self.geocoder.cleanup()
        now = monotonic()
        self.dialogs = {
            key: value for key, value in self.dialogs.items() if now - value.touched < 86400
        }
        self.introduced = {
            key: value for key, value in self.introduced.items() if now - value < 86400
        }
        self.rates = {key: value for key, value in self.rates.items() if now - value[0] < 60}
        self.processed = {
            key: value for key, value in self.processed.items() if now - value < 86400
        }

    def allow(self, sender: int) -> bool:
        self.cleanup()
        now = monotonic()
        start, count = self.rates.get(sender, (now, 0))
        if sender not in self.rates and len(self.rates) >= 5000:
            return False
        self.rates[sender] = (start, count + 1)
        return count < 30

    async def handle_event(self, update: Update, context: Context) -> None:
        event = update.message_event
        if (
            event is None
            or update.group_id != self.group_id
            or event.user_id <= 0
            or event.peer_id != event.user_id
        ):
            return
        key = f"vk:event:{self.group_id}:{event.peer_id}:{event.event_id}"
        if key in self.processed or not self.allow(event.user_id):
            return
        try:
            payload = json.loads(event.payload) if isinstance(event.payload, str) else event.payload
            if not isinstance(payload, dict) or not isinstance(payload.get("command"), str):
                raise TypeError("Неизвестное действие кнопки")
            text = payload["command"]
            if not isinstance(text, str):
                raise TypeError("Некорректное действие кнопки")
            if len(text) > 300:
                raise ValueError("Некорректное действие")
            actor = await self.passengers.actor(event.user_id, event.peer_id)
            if await self.stale_dialog_button(actor, payload):
                self.processed[key] = monotonic()
                return
            if text not in {
                "/back",
                "/retry_geo",
                "/duration_continue",
                "/duration_edit",
                "/review_terms",
            }:
                self.dialogs.pop(event.peer_id, None)
            parts = text.split()
            if len(parts) > 1 and parts[0] in {"/price", "/arrival"}:
                await self.order_card(actor, parts[1], event.conversation_message_id)
            await self.command(actor, text, key, event.conversation_message_id)
            self.processed[key] = monotonic()
        except (ValueError, TypeError) as exc:
            await self.say(event.peer_id, str(exc))
        except Exception as exc:
            logger.error("Ошибка действия кнопки: %s", type(exc).__name__)
            await self.say(
                event.peer_id, "Не удалось обновить карточку.\n\nОткройте список поездок."
            )
        finally:
            await self.bot.send_message_event_answer(event.event_id, event.user_id, event.peer_id)

    async def order_card(
        self,
        actor: Actor,
        order_id: str,
        cmid: int | None = None,
        page: int = 0,
        created: bool = False,
    ) -> None:
        order = await self.orders.get(actor, order_id)
        owner = actor.role == Role.OWNER
        text = describe(order, self.timezone, owner)
        if created:
            text = text.replace(
                f"Заказ {order_number(order.id)}",
                f"✅ Заказ №{order_number(order.id)} создан",
                1,
            )
        additions = corrections_text(await self.orders.corrections(actor, order.id), self.timezone)
        if additions:
            text += "\n\n" + additions
        has_review = False
        if not owner and order.state == State.COMPLETED:
            async with self.orders.work() as work:
                has_review = await work.has_review(actor.user_id, order.id)
        profile = await self.settings.get()
        prices = estimates(order, Tariff(**profile["tariff"]))
        if order.state in {State.PENDING, State.NEGOTIATING}:
            text += "\n\n" + estimate_text(prices)
        if created:
            text += "\n\nЖдем ответа от водителя."
        keyboard = actions(order, owner, actor.user_id, page, has_review=has_review, prices=prices)
        if cmid is not None and len(text) <= 3500:
            await self.bot.edit_message(
                actor.platform_id,
                text,
                conversation_message_id=cmid,
                keyboard=keyboard,
                dont_parse_links=True,
            )
        else:
            await self.say(actor.platform_id, text, keyboard)

    async def order_input_prompt(self, actor: Actor, dialog: Dialog) -> None:
        buttons = []
        if dialog.step < 2:
            buttons = [[LocationButton()]]
        elif dialog.step == 2:
            phone = await self.passengers.saved_phone(actor)
            if phone:
                buttons = [
                    [
                        TextButton(
                            label=f"Использовать {phone}", payload={"command": "use_saved_phone"}
                        )
                    ],
                    [TextButton(label="Другой номер", payload={"command": "other_phone"})],
                ]
        if dialog.step == 3:
            buttons = [[TextButton(label="Нет")]]
        await self.say(
            actor.platform_id,
            order_prompt(dialog),
            Keyboard(buttons=[*buttons, *controls().buttons]),
        )

    async def handle(self, update: Update, context: Context) -> None:
        message = update.message
        if message is None or update.group_id != self.group_id:
            return
        if message.from_id <= 0 or message.peer_id != message.from_id:
            return
        key = f"vk:{self.group_id}:{message.peer_id}:{message.conversation_message_id}"
        if key in self.processed or not self.allow(message.from_id):
            return
        if len(message.text) > 4000:
            await self.say(message.peer_id, "Сообщение слишком длинное (максимум 4000 символов)")
            return
        actor = None
        try:
            actor = await self.passengers.actor(message.from_id, message.peer_id)
            if actor.role != Role.OWNER and actor.platform_id not in self.introduced:
                profile = await self.settings.get()
                if profile:
                    await self.say(actor.platform_id, self.carrier_information(profile))
                    self.introduced[actor.platform_id] = monotonic()
            text = message.text.strip()
            if message.payload:
                try:
                    payload = json.loads(message.payload)
                except ValueError, TypeError:
                    raise ValueError("Некорректная команда кнопки") from None
                if not isinstance(payload, dict) or not isinstance(payload.get("command"), str):
                    raise ValueError("Неизвестная команда кнопки")
                # Never trust roles or sender identifiers supplied in the payload.
                if await self.stale_dialog_button(actor, payload):
                    self.processed[key] = monotonic()
                    return
                text = payload["command"]
                if len(text) > 300:
                    raise ValueError("Некорректная команда")
            geo = (
                Coordinates(message.geo.coordinates.latitude, message.geo.coordinates.longitude)
                if message.geo
                else None
            )
            if text.casefold() in {"начать", "старт"}:
                text = "/begin"
            if text in {"Назад", "Отмена"} or (
                actor.platform_id not in self.dialogs and text in MAIN_ACTIONS
            ):
                text = MAIN_ACTIONS[text]
            if actor.platform_id in self.dialogs and not text.startswith("/"):
                await self.dialog(actor, text, geo, key)
            else:
                if text not in {
                    "/back",
                    "/retry_geo",
                    "/duration_continue",
                    "/duration_edit",
                    "/review_terms",
                }:
                    self.dialogs.pop(actor.platform_id, None)
                await self.command(actor, text, key)
            self.processed[key] = monotonic()
            if len(self.processed) > 10000:
                self.processed.pop(next(iter(self.processed)))
        except ValueError as exc:
            await self.say(message.peer_id, str(exc))
        except Exception as exc:
            logger.error("Ошибка обработки события: %s", type(exc).__name__)
            await self.say(
                message.peer_id,
                "Не удалось выполнить действие.\n\nПовторите позже.\n\n"
                "Зарегистрированный заказ доступен в списке поездок.",
                self.menu(actor is not None and actor.role == Role.OWNER),
            )

    async def choices(
        self,
        peer: int,
        entries: list[tuple[str, list[tuple[str, str]]]],
        command: str,
        page_text: str = "",
    ) -> None:
        try:
            page = int(page_text or "0")
        except ValueError:
            raise ValueError("Некорректная страница списка") from None
        if page < 0 or (page and page * 5 >= len(entries)):
            raise ValueError("Страница недоступна.\n\nОткройте список заново.")
        for text, buttons in entries[page * 5 : page * 5 + 5]:
            await self.say(peer, text, inline(buttons))
        if not entries:
            await self.say(peer, "Список пуст")
        navigation: list[tuple[str, str]] = []
        if page:
            navigation.append(("Предыдущая страница", f"{command} {page - 1}"))
        if (page + 1) * 5 < len(entries):
            navigation.append(("Следующая страница", f"{command} {page + 1}"))
        if navigation:
            await self.say(peer, "Страницы списка", inline(navigation))

    async def document(self, actor: Actor, data: bytes, filename: str) -> None:
        document = await self.bot.upload_document(actor.platform_id, data, filename=filename)
        await self.bot.send_message(
            actor.platform_id,
            "Документ содержит персональные данные. Сохраните его в защищённом месте.",
            attachment=document,
        )

    @staticmethod
    def carrier_information(profile: dict) -> str:
        carrier, vehicle = profile["carrier"], profile["vehicle"]
        schedule = (
            "круглосуточно"
            if carrier["schedule_start"] == carrier["schedule_end"]
            else f"{carrier['schedule_start']}–{carrier['schedule_end']}"
        )
        status = {"physical": "физическое лицо", "ip": "ИП", "organization": "организация"}
        return (
            f"Перевозчик: {carrier['name']} ({status[carrier['legal_status']]}).\n\n"
            f"Телефон: {carrier['phone']}.\n\nВодитель: {carrier['driver_name']}.\n\n"
            f"Автомобиль: {vehicle['brand']} {vehicle['model']}, "
            f"{vehicle['color']}, {vehicle['plate']}.\n\n"
            f"График: {schedule}.\n\n"
            "Оплата напрямую перевозчику."
        )

    async def activation_prompt(self, peer: int) -> None:
        profile = await self.settings.get()
        if not profile:
            raise ValueError("Нажмите «Начать» и завершите первоначальную настройку.")
        self.dialogs[peer] = Dialog("activation", data={"digest": readiness_digest(profile)})
        await self.say(
            peer,
            READINESS_TEXT + "\n\nДля подтверждения отправьте «Подтверждаю».\n\n"
            "Для возврата нажмите «Назад».",
            Keyboard(
                buttons=[
                    [TextButton(label="Подтверждаю", color=action_color("/activate"))],
                    *controls(cancel=False).buttons,
                ]
            ),
        )

    async def setup_prompt(self, peer: int, dialog: Dialog, prefix: str = "") -> None:
        section, name, prompt, _ = setup_fields(
            dialog.data.get("section"), dialog.data.get("field")
        )[dialog.step]
        keyboard = (
            Keyboard(buttons=[[LocationButton()]], one_time=True)
            if section == "area" and name == "center"
            else None
        )
        if section == "carrier" and name == "legal_status":
            keyboard = Keyboard(
                buttons=[[TextButton(label=value)] for value in ("Физлицо", "ИП", "Организация")],
                one_time=True,
            )
        elif (
            section == "carrier"
            and name == "driver_name"
            and dialog.data.get("profile", {}).get("carrier", {}).get("legal_status")
            in {"physical", "ip"}
        ):
            keyboard = Keyboard(buttons=[[TextButton(label="Я водитель")]], one_time=True)
        if keyboard:
            keyboard.buttons.extend(controls(cancel=not bool(dialog.data.get("field"))).buttons)
        sample = SAMPLES.get(name, "")
        await self.say(
            peer, prefix + prompt + ("\n\nПример: " + sample if sample else ""), keyboard
        )

    async def command(
        self,
        actor: Actor,
        text: str,
        key: str,
        edit_cmid: int | None = None,
    ) -> None:
        text = MAIN_ACTIONS.get(text, text)
        if text.casefold() in {"начать", "старт", "/start"}:
            text = "/begin"
        parts = text.split(maxsplit=1)
        command = parts[0].lower() if parts else "/menu"
        argument = parts[1] if len(parts) == 2 else ""
        peer, owner = actor.platform_id, actor.role == Role.OWNER
        if command == "/begin":
            self.dialogs.pop(peer, None)
            if owner and not await self.settings.get():
                await self.command(actor, "/setup", key)
            else:
                await self.command(actor, "/menu", key)
            return
        if command == "/retry_geo":
            dialog = self.dialogs.get(peer)
            if not dialog or dialog.kind != "order" or "retry_geo" not in dialog.data:
                raise ValueError("Сначала отправьте геопозицию")
            await self.dialog(actor, "", dialog.data["retry_geo"], key)
            return
        if command == "/change_phone":
            self.dialogs[peer] = Dialog("saved_phone")
            await self.say(
                peer,
                "Новый номер телефона.\n\nПример:\n+79991234567\n89991234567",
            )
            return
        if command == "/erase_my_data":
            self.dialogs.pop(peer, None)
            await self.privacy.erase_optional_data(actor, key)
            await self.backups.maintain()
            await self.say(
                peer,
                "Сохранённый телефон, отзывы и черновик удалены.\n\n"
                "Данные действующих заказов и записи, подлежащие обязательному хранению, "
                "сохранены.\n\nСохранённые данные будут удалены после окончания "
                "применимого срока хранения.",
                self.menu(owner),
            )
            return
        if command == "/forget_phone":
            await self.passengers.save_phone(actor, None)
            await self.backups.maintain()
            await self.say(
                peer, "Сохранённый телефон удалён.\n\nТелефоны в журнале поездок сохранены."
            )
            return
        if command == "/fields":
            actor.require_owner()
            fields = setup_fields(argument)
            if not fields:
                raise ValueError("Раздел не найден")
            await self.say(
                peer,
                "Выберите поле для изменения.",
                text_menu(
                    [
                        (FIELD_LABELS[name], f"/field {section} {name}")
                        for section, name, _, _ in fields
                    ]
                    + [("Назад", "/settings")]
                ),
            )
            return
        if command == "/field":
            actor.require_owner()
            values = argument.split()
            if len(values) != 2 or not setup_fields(values[0], values[1]):
                raise ValueError("Поле не найдено")
            profile = await self.settings.get()
            if not profile:
                raise ValueError("Нажмите «Начать», чтобы заполнить стартовые настройки.")
            self.dialogs[peer] = Dialog(
                "setup",
                data={
                    "section": values[0],
                    "field": values[1],
                    "profile": profile,
                },
            )
            await self.setup_prompt(peer, self.dialogs[peer])
            return
        if command == "/review_terms":
            dialog = self.dialogs.get(peer)
            if dialog is None or dialog.kind != "review_consent":
                raise ValueError("Сначала нажмите «Оставить отзыв» в карточке поездки.")
            dialog.touched = monotonic()
            await self.say(peer, dialog.data["terms"], self.review_consent_keyboard())
            return
        if command == "/remove_review":
            if owner:
                raise ValueError("Удалить отзыв может только его автор.")
            order_id = argument.split(maxsplit=1)[0] if argument else ""
            if order_id:
                await self.orders.get(actor, order_id)
        if command in {"/duration_continue", "/duration_edit"}:
            actor.require_owner()
            dialog = self.dialogs.get(peer)
            if dialog is None or dialog.kind != "duration_conflict":
                raise ValueError("Откройте заказ и повторите действие.")
            if command == "/duration_edit":
                dialog.kind = "duration"
                await self.duration_prompt(peer, dialog)
            else:
                await self.check_duration(actor, dialog, key, confirmed=True)
            return
        if command == "/back" and peer in self.dialogs:
            dialog = self.dialogs[peer]
            if dialog.kind == "correction":
                if dialog.step == 2:
                    dialog.step = 1
                    await self.correction_value_prompt(peer, dialog)
                elif dialog.step == 1:
                    dialog.step = 0
                    await self.correction_field_prompt(peer)
                else:
                    self.dialogs.pop(peer, None)
                    await self.command(actor, "/select correction", key)
                return
            if dialog.kind == "duration_conflict":
                dialog.kind = "duration"
                await self.duration_prompt(peer, dialog)
                return
            if dialog.kind == "duration" and "approach_minutes" in dialog.data:
                dialog.kind = "approach"
                await self.approach_prompt(peer, dialog)
                return
            if dialog.kind in {"duration", "approach"}:
                self.dialogs.pop(peer, None)
                await self.order_card(actor, dialog.data["order_id"])
                return
        if command == "/back":
            dialog = self.dialogs.get(peer)
            if dialog and dialog.kind in {"setup", "order"} and dialog.step > 0:
                if not dialog.data.pop("save_phone_choice", False):
                    dialog.step -= 1
                else:
                    dialog.step = 2
                dialog.data.pop("retry_geo", None)
                if dialog.kind == "setup":
                    await self.setup_prompt(peer, dialog)
                else:
                    await self.order_input_prompt(actor, dialog)
            else:
                self.dialogs.pop(peer, None)
                parent = "/settings" if owner else "/privacy"
                if dialog:
                    if dialog.kind in {"offer", "arrival", "review", "review_consent"}:
                        parent = f"/order {dialog.data['order_id']}"
                    elif dialog.kind == "setup" and dialog.data.get("field"):
                        parent = f"/fields {dialog.data['section']}"
                    elif dialog.kind == "order":
                        parent = "/menu"
                    elif dialog.kind == "saved_phone":
                        parent = "/privacy"
                    elif dialog.kind == "parameter":
                        parent = {
                            "/moderate": "/reviews",
                            "/remove_review": "/privacy",
                        }.get(dialog.data["command"], parent)
                await self.command(actor, parent, key)
            return
        if command == "/select":
            selection = argument.split(maxsplit=1)
            argument = selection[0] if selection else ""
            page_text = selection[1] if len(selection) == 2 else ""
            if argument not in {"hold", "unhold", "correction", "remove_review", "edit_review"}:
                raise ValueError("Неизвестное действие")
            if argument not in {"remove_review", "edit_review"}:
                actor.require_owner()
            elif owner:
                raise ValueError("Удалить отзыв может только его автор.")
            orders = await self.orders.list_orders(actor)
            if argument in {"remove_review", "edit_review"}:
                async with self.orders.work() as work:
                    review_orders = {
                        row["order_id"]
                        for row in await work.reviews()
                        if row["passenger_id"] == actor.user_id
                    }
                orders = [order for order in orders if order.id in review_orders]
            await self.choices(
                peer,
                [
                    (
                        f"Заказ {order_number(item.id)}\n\n{route(item)}",
                        [
                            (
                                "Выбрать заказ",
                                f"/{'review' if argument == 'edit_review' else argument} {item.id}",
                            )
                        ],
                    )
                    for item in orders
                ],
                f"/select {argument}",
                page_text,
            )
            return
        if command == "/correction":
            actor.require_owner()
            order = await self.orders.get(actor, argument.strip())
            self.dialogs[peer] = Dialog("correction", data={"order_id": order.id})
            await self.correction_field_prompt(peer)
            return
        if command in {"/slot", "/retention", "/speed"} and not argument:
            actor.require_owner()
            self.dialogs[peer] = Dialog("parameter", data={"command": command})
            if command == "/retention":
                async with self.orders.work() as work:
                    months = (await work.setting("retention", {"months": 6}))["months"]
                prompt = (
                    "Срок хранения закрытых заказов в месяцах.\n\n"
                    f"Текущее значение: {months}\n\nДопустимые значения от 6 до 120."
                )
            elif command == "/speed":
                profile = await self.settings.get()
                prompt = (
                    "Средняя скорость для расчёта времени поездки\n\n"
                    f"Текущее значение: {profile.get('average_speed_kmh', 40)} км/ч\n\n"
                    "Укажите скорость в км/ч.\nПример: 35"
                )
            else:
                prompt = "Предполагаемая длительность заказа по умолчанию в минутах.\n\nПример: 30"
            await self.say(peer, prompt)
            return
        if (
            command in {"/hold", "/unhold", "/remove_review", "/moderate"}
            and len(argument.split(maxsplit=1)) == 1
        ):
            if command not in {"/remove_review"}:
                actor.require_owner()
            self.dialogs[peer] = Dialog("parameter", data={"command": command, "id": argument})
            if command == "/hold":
                prompt = (
                    f"Заказ {order_number(argument)} не будет удаляться автоматически, "
                    "пока продление хранения не снято.\n\nУкажите основание.\n\n"
                    "Пример: Претензия пассажира по поездке."
                )
            elif command == "/unhold":
                prompt = (
                    f"Для заказа {order_number(argument)} будет возвращён обычный срок хранения."
                    "\n\nУкажите основание.\n\nПример: Претензия урегулирована."
                )
            else:
                prompt = "Укажите основание.\n\nПример: Отзыв согласия на обработку отзыва."
            await self.say(peer, prompt)
            return
        if command in {"/menu", "/help"} or (command == "/start" and not argument):
            self.dialogs.pop(peer, None)
            await self.say(peer, "Выберите команду.", self.menu(owner))
        elif command in {"/setup", "/edit"}:
            actor.require_owner()
            section = argument.strip() if command == "/edit" else None
            if section is not None and section not in {"carrier", "vehicle", "tariff", "area"}:
                raise ValueError("Раздел: carrier, vehicle, tariff или area.")
            profile = await self.settings.get()
            if section and not profile:
                raise ValueError("Нажмите «Начать» и завершите первоначальную настройку.")
            self.dialogs[peer] = Dialog(
                "setup", data={"section": section, "profile": profile or {}}
            )
            await self.setup_prompt(
                peer,
                self.dialogs[peer],
                "Подготовьте документы перевозчика.\n\nДля отмены нажмите «Отмена».\n\n",
            )
        elif command in {"/new", "/preorder"}:
            profile = await self.settings.ready()
            self.dialogs[peer] = Dialog("order", data={"preorder": command == "/preorder"})
            await self.say(
                peer,
                self.carrier_information(profile) + "\n\nДля отмены нажмите «Отмена».",
            )
            await self.order_input_prompt(actor, self.dialogs[peer])
        elif command in {"/orders", "/pending", "/current", "/preorders"}:
            if command != "/orders":
                actor.require_owner()
            orders = await self.orders.list_orders(actor)
            if command == "/pending":
                orders = [
                    item for item in orders if item.state in {State.PENDING, State.NEGOTIATING}
                ]
            elif command == "/current":
                orders = [item for item in orders if item.state in CONFIRMED]
            elif command == "/preorders":
                orders = [item for item in orders if item.preorder and item.state not in CLOSED]
            entries = []
            for item in orders:
                text = (
                    f"Заказ {order_number(item.id)}\n\n{status_label(item.state)}\n\n{route(item)}"
                )
                additions = corrections_text(
                    await self.orders.corrections(actor, item.id), self.timezone
                )
                if additions:
                    text += "\n\n" + additions
                entries.append((text, [("Открыть заказ", f"/order {item.id}")]))
            await self.choices(peer, entries, command, argument)
        elif command == "/order":
            values = argument.split()
            if not values:
                raise ValueError("Выберите заказ в списке поездок.")
            await self.order_card(
                actor, values[0], edit_cmid, int(values[1]) if len(values) > 1 else 0
            )
        elif command == "/estimate":
            actor.require_owner()
            values = argument.split()
            if len(values) != 2 or values[1] not in {"0", "1"}:
                raise ValueError("Выберите сумму в карточке заказа.")
            order = await self.orders.get(actor, values[0])
            if order.state not in {State.PENDING, State.NEGOTIATING}:
                raise ValueError("Откройте актуальную карточку заказа.")
            profile = await self.settings.get()
            prices = estimates(order, Tariff(**profile["tariff"]))
            if prices is None:
                raise ValueError("Расчетная стоимость недоступна. Предложите другую сумму.")
            await self.begin_duration(
                actor,
                {
                    "order_id": order.id,
                    "price": prices[int(values[1])],
                    "reason": "",
                    "action": "offer",
                },
            )
        elif command == "/price":
            order = await self.orders.get(actor, argument.strip())
            if order.state in CLOSED:
                raise ValueError("Заказ закрыт")
            self.dialogs[peer] = Dialog(
                "offer", data={"order_id": order.id, "agreed": order.agreed_price is not None}
            )
            await self.say(
                peer,
                "Укажите предлагаемую цену в рублях."
                + (
                    "\n\nПредлагая цену, подтвердите возможность выполнить указанные "
                    "в заказе дополнительные требования."
                    if owner
                    else ""
                )
                + "\n\nПример: 330",
            )
        elif command == "/arrival":
            actor.require_owner()
            order = await self.orders.get(actor, argument.strip())
            self.dialogs[peer] = Dialog("arrival", data={"order_id": order.id})
            await self.say(
                peer,
                "Планируемое время подачи: ГГГГ-ММ-ДД ЧЧ:ММ.\n\n"
                "После изменения нужно заново предложить цену и получить подтверждение.\n\nПример: "
                + (datetime.now(ZoneInfo(self.timezone)) + timedelta(hours=1)).strftime(
                    "%Y-%m-%d %H:%M"
                ),
            )
        elif command in {"/accept", "/decline"}:
            values = argument.split()
            if len(values) != 2:
                raise ValueError("Откройте карточку заказа и выберите предложение заново.")
            action = self.orders.accept if command == "/accept" else self.orders.decline
            if command == "/accept" and owner:
                order = await self.orders.get(actor, values[0])
                if order.agreed_price is None:
                    await self.order_card(actor, order.id, edit_cmid)
                    await self.begin_duration(
                        actor, {"order_id": order.id, "action": "accept", "version": int(values[1])}
                    )
                    return
            await action(actor, values[0], int(values[1]), key)
            await self.order_card(actor, values[0], edit_cmid)
        elif command in {
            "/enroute",
            "/arrived",
            "/start",
            "/complete",
            "/cancel",
            "/reject",
            "/expire",
        }:
            targets = {
                "/enroute": State.EN_ROUTE,
                "/arrived": State.ARRIVED,
                "/start": State.IN_PROGRESS,
                "/complete": State.COMPLETED,
                "/cancel": State.CANCELLED,
                "/reject": State.REJECTED,
                "/expire": State.EXPIRED,
            }
            await self.orders.transition(actor, argument.strip(), targets[command], key)
            await self.order_card(actor, argument.strip(), edit_cmid)
        elif command in {"/online", "/offline"}:
            await self.driver.availability(actor, command == "/online", key)
            await self.say(peer, "🛞 Вы на линии" if command == "/online" else "🅿️ Вы не на линии")
        elif command == "/stats":
            data = await self.driver.statistics(actor)
            await self.say(
                peer,
                f"Заказов: {data['orders']}.\n\nЗавершено: {data['completed']}.\n\n"
                f"Активных: {data['active']}.\n\nВыручка: {money(data['revenue'])}.",
            )
        elif command == "/journal":
            data = await export_journal(self.orders.work, actor, self.timezone)
            await self.document(actor, data, "journal.csv")
        elif command == "/backup":
            actor.require_owner()
            path = await self.backups.create()
            await self.say(
                peer,
                f"Локальная резервная копия создана: {path.name}.\n\n"
                "Она находится в каталоге backups рядом с базой данных.",
            )
        elif command in {"/tariffs", "/about"}:
            profile = await self.settings.get()
            if not profile:
                raise ValueError("Перевозчик ещё не завершил настройку.")
            if command == "/tariffs":
                tariff = Tariff(**profile["tariff"])
                await self.say(
                    peer,
                    f"Подача: {money(tariff.base_fare)}.\n\nКилометр: "
                    f"{money(tariff.price_per_km)}.\n\n"
                    + (f"Коэффициент: {tariff.route_factor}.\n\n" if owner else "")
                    + "Итоговая цена согласовывается обеими сторонами.",
                )
            else:
                await self.say(peer, self.carrier_information(profile))
        elif command == "/reviews":
            rating, count = await self.passengers.rating()
            await self.say(
                peer,
                f"Средняя оценка: {rating:.2f}\n\nОценок: {count}"
                if rating is not None
                else "Оценок пока нет",
            )
            if owner:
                async with self.orders.work() as work:
                    reviews = await work.reviews()
            else:
                reviews = await self.passengers.public_reviews()
            if reviews:
                await self.choices(
                    peer,
                    [
                        (
                            self.review_description(item, owner),
                            [("Скрыть текст отзыва", f"/moderate {item['order_id']}")]
                            if owner and item["text"] and not item["hidden"]
                            else [],
                        )
                        for item in reviews
                    ],
                    command,
                    argument,
                )
        elif command == "/review":
            order = await self.orders.get(actor, argument.strip())
            if order.state != State.COMPLETED or order.passenger_id != actor.user_id:
                raise ValueError("Оценка доступна пассажиру завершённой поездки.")
            consent = await self.passengers.review_consent(actor, order.id)
            self.dialogs[peer] = Dialog(
                "review_consent",
                data={"order_id": order.id, "hash": consent["hash"], "terms": consent["text"]},
            )
            await self.say(peer, consent["summary"], self.review_consent_keyboard())
        elif command == "/moderate":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Выберите запись кнопкой и укажите основание.")
            await self.passengers.moderate(actor, values[0], values[1], key)
            await self.say(peer, "Текст отзыва скрыт.\n\nОценка продолжает учитываться в рейтинге.")
        elif command == "/remove_review":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Выберите запись кнопкой и укажите основание.")
            await self.privacy.remove_review(actor, values[0], values[1], key)
            await self.backups.maintain()
            await self.say(
                peer,
                "Отзыв удалён из базы и локальных резервных копий.\n\n"
                "Для удаления внешних копий и экспортов обратитесь к перевозчику.",
            )
        elif command == "/settings":
            actor.require_owner()
            if argument not in {"", "storage"}:
                raise ValueError("Неизвестный раздел настроек.")
            await self.say(peer, "Выберите команду.", settings_menu(storage=argument == "storage"))
        elif command == "/activate":
            actor.require_owner()
            await self.activation_prompt(peer)
        elif command == "/speed":
            await self.settings.update(actor, "average_speed_kmh", {"value": int(argument)}, key)
            await self.say(peer, f"Средняя скорость сохранена: {int(argument)} км/ч.")
        elif command == "/slot":
            await self.settings.update(actor, "slot_minutes", {"value": int(argument)}, key)
            await self.say(
                peer, "Длительность по умолчанию обновлена.\n\nПодтверждённые заказы не изменены."
            )
        elif command == "/retention":
            actor.require_owner()
            months = int(argument)
            if not 6 <= months <= 120:
                raise ValueError(
                    "Срок: от 6 до 120 календарных месяцев.\n\nУчитывайте законные основания."
                )
            async with self.orders.work() as work:
                if not await work.seen(key):
                    await work.set_setting("retention", {"months": months})
                    await work.event(
                        key, "RETENTION_UPDATED", actor.user_id, None, {"months": months}
                    )
            await self.say(peer, "Срок хранения обновлён")
        elif command == "/delivery":
            actor.require_owner()
            await self.say(
                peer,
                f"Не доставлено: {await self.outbox.failures()}.\n\n"
                "Проверьте логи сервиса.\n\nДля Docker Compose:\n"
                "docker compose logs --tail=50 bot",
                inline([("Назад", "/settings")]),
            )
        elif command == "/privacy":
            profile = await self.settings.get()
            if profile:
                await self.say(peer, self.carrier_information(profile))
            contact = (profile or {}).get("carrier", {}).get("phone", "не настроен")
            async with self.orders.work() as work:
                has_review = await work.has_review(actor.user_id)
            privacy_actions = [
                pair
                for pair in PRIVACY_ACTIONS
                if pair[1] not in {"/select remove_review", "/select edit_review"} or has_review
            ]
            await self.say(
                peer,
                f"Обращения: {contact}.\n\nВыберите действие ниже.\n\n"
                "Для отмены откройте «Мои поездки», "
                "выберите заказ и нажмите «Отменить заказ».\n\nОбязательные сведения и данные "
                "по претензиям могут сохраняться на законном основании.",
                inline(privacy_actions),
            )
        elif command == "/mydata":
            await self.document(actor, await self.privacy.export(actor), "my-data.json")
        elif command in {"/hold", "/unhold"}:
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Укажите номер заказа и основание.")
            await self.orders.legal_hold(actor, values[0], command == "/hold", values[1], key)
            await self.say(peer, "Действие зафиксировано")
        else:
            await self.say(peer, "Выберите действие в меню.", self.menu(owner))

    async def correction_field_prompt(self, peer: int) -> None:
        await self.say(
            peer,
            "Выберите поле для исправления.",
            Keyboard(
                buttons=[
                    *[[TextButton(label=label)] for label in CORRECTION_FIELDS.values()],
                    *controls().buttons,
                ]
            ),
        )

    async def correction_value_prompt(self, peer: int, dialog: Dialog) -> None:
        label = CORRECTION_FIELDS[dialog.data["field"]]
        await self.say(peer, f"Исправленное значение — {label.lower()}.")

    @staticmethod
    def review_consent_keyboard() -> Keyboard:
        return Keyboard(
            buttons=[
                [TextButton(label="Согласен, оставить отзыв", color=action_color("/accept"))],
                [
                    TextButton(
                        label="Условия обработки отзыва", payload={"command": "/review_terms"}
                    )
                ],
                [TextButton(label="Пропустить")],
                *controls().buttons,
            ]
        )

    @staticmethod
    def review_description(review: dict, owner: bool) -> str:
        text = f"🚕 Заказ {order_number(review['order_id'])}\n\n" if owner else ""
        text += f"⭐ Оценка: {review['rating']}/5"
        if review["hidden"] and not owner:
            text += "\n\n💬 Текст отзыва скрыт."
        elif review["text"]:
            text += f"\n\n💬 Отзыв:\n{review['text']}"
        if owner and review["hidden"]:
            text += "\n\nТекст скрыт от пассажиров."
        return text

    @staticmethod
    def duration_value(text: str) -> int:
        try:
            return int(text)
        except ValueError:
            raise ValueError("Укажите длительность целым числом минут.") from None

    async def begin_duration(self, actor: Actor, data: dict) -> None:
        profile = await self.settings.get()
        order = await self.orders.get(actor, data["order_id"])
        speed = profile.get("average_speed_kmh", 40)
        calculated = estimate_duration(order, profile["tariff"]["route_factor"], speed)
        default = calculated if calculated is not None else profile.get("slot_minutes", 30)
        dialog = Dialog(
            "duration" if order.preorder else "approach",
            data={
                **data,
                "default": default,
                "calculated": calculated is not None,
                "speed": speed,
                "approach_default": 10,
            },
        )
        self.dialogs[actor.platform_id] = dialog
        if order.preorder:
            await self.duration_prompt(actor.platform_id, dialog)
        else:
            await self.approach_prompt(actor.platform_id, dialog)

    async def approach_prompt(self, peer: int, dialog: Dialog) -> None:
        await self.say(
            peer,
            "Предполагаемое время до точки старта\n\n"
            "Укажите время в минутах.\n\n"
            f"По умолчанию: {dialog.data['approach_default']} минут.",
            Keyboard(buttons=[[TextButton(label="Пропустить")], *controls().buttons]),
        )

    async def duration_prompt(self, peer: int, dialog: Dialog) -> None:
        detail = (
            f"По маршруту рассчитано: {dialog.data['default']} минут.\n"
            f"Средняя скорость: {dialog.data['speed']} км/ч.\n\n"
            "Укажите время в минутах или оставьте рассчитанное."
            if dialog.data.get("calculated")
            else f"Укажите время в минутах.\n\nПо умолчанию: {dialog.data['default']} минут."
        )
        await self.say(
            peer,
            "Предполагаемая длительность заказа\n\n" + detail,
            Keyboard(buttons=[[TextButton(label="Пропустить")], *controls().buttons]),
        )

    async def check_duration(
        self, actor: Actor, dialog: Dialog, key: str, confirmed: bool = False
    ) -> None:
        candidate, conflicts = await self.orders.duration_conflicts(
            actor,
            dialog.data["order_id"],
            dialog.data["minutes"],
            dialog.data.get("approach_minutes"),
            dialog.data.get("planned_start"),
        )
        signature = (
            candidate.planned_start,
            candidate.approach_minutes,
            candidate.slot_minutes,
            tuple(sorted((o.id, o.busy_start, o.planned_end, o.state) for o in conflicts)),
        )
        if conflicts and (not confirmed or dialog.data.get("conflicts") != signature):
            dialog.kind = "duration_conflict"
            dialog.data["conflicts"] = signature
            await self.say(
                actor.platform_id,
                conflict_text(candidate, conflicts, self.timezone),
                Keyboard(
                    buttons=[
                        [
                            TextButton(
                                label=label,
                                payload={"command": command},
                                color=action_color(command),
                            )
                        ]
                        for label, command in [
                            ("Продолжить", "/duration_continue"),
                            ("Изменить длительность", "/duration_edit"),
                            ("Отклонить новый заказ", f"/reject {candidate.id}"),
                            ("Назад", "/back"),
                        ]
                    ]
                ),
            )
            return
        if dialog.data["action"] == "accept":
            await self.orders.accept(
                actor,
                candidate.id,
                dialog.data["version"],
                key,
                candidate.slot_minutes,
                candidate.approach_minutes,
                candidate.planned_start,
            )
            self.dialogs.pop(actor.platform_id, None)
            await self.order_card(actor, candidate.id)
        else:
            await self.finish_offer(actor, dialog.data, key)

    async def finish_offer(self, actor: Actor, data: dict, key: str) -> None:
        await self.orders.propose(
            actor,
            data["order_id"],
            data["price"],
            data["reason"],
            key,
            data.get("minutes"),
            data.get("approach_minutes"),
            data.get("planned_start"),
        )
        self.dialogs.pop(actor.platform_id, None)
        await self.say(
            actor.platform_id,
            "Предложение отправлено второй стороне.",
            self.menu(actor.role == Role.OWNER),
        )
        await self.order_card(actor, data["order_id"])

    async def dialog(self, actor: Actor, text: str, geo: Coordinates | None, key: str) -> None:
        peer = actor.platform_id
        dialog = self.dialogs[peer]
        dialog.touched = monotonic()
        if dialog.kind == "correction":
            actor.require_owner()
            if dialog.step == 0:
                field = next(
                    (name for name, label in CORRECTION_FIELDS.items() if label == text), None
                )
                if field is None:
                    raise ValueError("Выберите поле кнопкой.")
                dialog.data["field"] = field
                dialog.step = 1
                await self.correction_value_prompt(peer, dialog)
            elif dialog.step == 1:
                if not text.strip() or len(text) > 500:
                    raise ValueError("Укажите исправленное значение до 500 символов.")
                dialog.data["value"] = (
                    normalize_phone(text)
                    if dialog.data["field"] == "passenger_phone"
                    else text.strip()
                )
                dialog.step = 2
                await self.say(
                    peer, "Укажите основание исправления.\n\nПример: Ошибка при записи номера дома."
                )
            else:
                await self.orders.correction(
                    actor,
                    dialog.data["order_id"],
                    dialog.data["field"],
                    dialog.data["value"],
                    text,
                    key,
                )
                self.dialogs.pop(peer, None)
                await self.say(peer, "Исправление зафиксировано.")
                await self.order_card(actor, dialog.data["order_id"])
        elif dialog.kind == "saved_phone":
            await self.passengers.save_phone(actor, text)
            self.dialogs.pop(peer, None)
            await self.say(
                peer,
                "Телефон сохранён.\n\nНовый номер будет доступен для следующих поездок.",
                self.menu(actor.role == Role.OWNER),
            )
        elif dialog.kind == "parameter":
            if not text.strip():
                raise ValueError("Укажите значение")
            command = dialog.data["command"]
            argument = (dialog.data["id"] + " " if "id" in dialog.data else "") + text
            try:
                if command in {"/slot", "/retention", "/speed"}:
                    int(text)
            except ValueError:
                raise ValueError("Укажите целое число") from None
            await self.command(actor, command + " " + argument, key)
            self.dialogs.pop(peer, None)
            await self.say(peer, "Выберите команду.", self.menu(actor.role == Role.OWNER))
        elif dialog.kind == "activation":
            if text.casefold() != "подтверждаю":
                raise ValueError("Нажмите «Подтверждаю» либо «Назад» для возврата.")
            await self.settings.activate(actor, dialog.data["digest"], key)
            self.dialogs.pop(peer, None)
            await self.say(
                peer,
                "Подтверждение сохранено.\n\nДля приёма заказов: «Выйти на линию».",
                self.menu(True),
            )
        elif dialog.kind == "review_consent":
            if text.casefold() == "пропустить":
                self.dialogs.pop(peer, None)
                await self.say(peer, "Выберите команду.", self.menu(False))
                return
            if text.casefold() != "согласен, оставить отзыв":
                raise ValueError("Отправьте «Согласен, оставить отзыв» или «Пропустить».")
            await self.passengers.consent(actor, dialog.data["order_id"], dialog.data["hash"], key)
            self.dialogs[peer] = Dialog("review", data={"order_id": dialog.data["order_id"]})
            await self.say(
                peer,
                "Оцените поездку.",
                Keyboard(
                    buttons=[
                        [TextButton(label=str(value)) for value in range(1, 6)],
                        *controls().buttons,
                    ]
                ),
            )
        elif dialog.kind == "arrival":
            await self.orders.arrival_plan(
                actor, dialog.data["order_id"], parse_local_datetime(text, self.timezone), key
            )
            self.dialogs.pop(peer, None)
            await self.say(peer, "План подачи обновлён. Предложите цену через карточку заказа.")
            await self.command(actor, f"/order {dialog.data['order_id']}", key)
        elif dialog.kind == "setup":
            actor.require_owner()
            if collect_setup(dialog, text, geo):
                try:
                    await self.settings.configure(actor, dialog.data["profile"], key)
                except (ValueError, KeyError, TypeError) as exc:
                    self.dialogs.pop(peer, None)
                    raise ValueError(
                        f"Настройки не сохранены: {exc}.\n\nПовторите ввод через «Настройки»."
                    ) from None
                self.dialogs.pop(peer, None)
                await self.say(
                    peer, "Настройки сохранены.\n\nПроверьте перечень перед приёмом заказов."
                )
                if not dialog.data.get("field") or dialog.data.get("section") in {
                    "carrier",
                    "vehicle",
                }:
                    await self.activation_prompt(peer)
                else:
                    await self.command(actor, f"/fields {dialog.data['section']}", key)
            else:
                await self.setup_prompt(peer, dialog)
        elif dialog.kind == "order":
            if dialog.data.get("save_phone_choice"):
                if text not in {"Сохранить", "Не сохранять"}:
                    raise ValueError("Выберите «Сохранить» или «Не сохранять».")
                if text == "Сохранить":
                    await self.passengers.save_phone(actor, dialog.data["phone"])
                dialog.data.pop("save_phone_choice")
                await self.order_input_prompt(actor, dialog)
                return
            if dialog.step == 2 and text == "other_phone":
                await self.say(peer, order_prompt(dialog), controls())
                return
            reused_phone = dialog.step == 2 and text == "use_saved_phone"
            if reused_phone:
                text = await self.passengers.saved_phone(actor) or ""
            previous_step = dialog.step
            if dialog.step < 2 and geo is not None:
                name = "pickup" if dialog.step == 0 else "destination"
                dialog.data.setdefault(name, {})["coordinates"] = geo
                dialog.data[name].pop("address", None)
                try:
                    text = await self.geocoder.reverse(geo)
                except ValueError:
                    dialog.data["retry_geo"] = geo
                    await self.say(
                        peer,
                        "Не удалось определить адрес.\n\nПовторите запрос "
                        "или введите адрес вручную.\n\nПример: Москва, Тверская улица, 1",
                        text_menu([("Повторить", "/retry_geo"), ("Отмена", "/menu")]),
                    )
                    return
                dialog.data.pop("retry_geo", None)
                await self.say(peer, f"Адрес: {text}")
                geo = None
            if dialog.step < (5 if dialog.data.get("preorder") else 4):
                ready = collect_order(dialog, text, geo, self.timezone)
            else:
                ready = True
            if dialog.step != previous_step:
                dialog.data.pop("retry_geo", None)
            if previous_step == 2 and not reused_phone:
                dialog.data["save_phone_choice"] = True
                await self.say(
                    peer,
                    "Сохранить телефон для следующих поездок?",
                    Keyboard(
                        buttons=[
                            [TextButton(label="Сохранить")],
                            [TextButton(label="Не сохранять")],
                            *controls().buttons,
                        ]
                    ),
                )
                return
            if ready:
                order = await self.orders.create(actor, new_order(dialog), key)
                self.dialogs.pop(peer, None)
                await self.order_card(actor, order.id, created=True)
            else:
                await self.order_input_prompt(actor, dialog)
        elif dialog.kind == "approach":
            minutes = (
                dialog.data["approach_default"]
                if text == "Пропустить"
                else self.duration_value(text)
            )
            if not 0 <= minutes <= 1440:
                raise ValueError("Время до точки старта должно быть от 0 до 1440 минут.")
            dialog.data["approach_minutes"] = minutes
            dialog.data["approach_default"] = minutes
            dialog.data["planned_start"] = datetime.now(ZoneInfo(self.timezone)) + timedelta(
                minutes=minutes
            )
            dialog.kind = "duration"
            await self.duration_prompt(peer, dialog)
        elif dialog.kind == "duration":
            minutes = (
                dialog.data["default"]
                if text.casefold() == "пропустить"
                else self.duration_value(text)
            )
            dialog.data["minutes"] = minutes
            await self.check_duration(actor, dialog, key)
        elif dialog.kind == "duration_conflict":
            raise ValueError("Выберите действие кнопкой.")
        elif dialog.kind == "offer":
            if dialog.step == 0:
                dialog.data["price"] = price_to_kopecks(text)
                dialog.step = 1
                buttons = [] if dialog.data["agreed"] else [[TextButton(label="Пропустить")]]
                await self.say(
                    peer,
                    "Причина изменения цены.\n\nПример: Изменился маршрут",
                    Keyboard(buttons=[*buttons, *controls().buttons]),
                )
                return
            reason = "" if text in {"-", "Пропустить"} else text.strip()
            if dialog.data["agreed"] and not reason:
                raise ValueError("Для изменения согласованной цены обязательна причина.")
            if len(reason) > 500:
                raise ValueError("Причина: до 500 символов.")
            dialog.data["reason"] = reason
            order = await self.orders.get(actor, dialog.data["order_id"])
            if actor.role == Role.OWNER and order.state in {State.PENDING, State.NEGOTIATING}:
                await self.begin_duration(actor, {**dialog.data, "action": "offer"})
            else:
                await self.finish_offer(actor, dialog.data, key)
        elif dialog.kind == "review":
            if dialog.step == 0:
                try:
                    rating = int(text)
                except ValueError:
                    raise ValueError("Выберите оценку от 1 до 5.") from None
                if not 1 <= rating <= 5:
                    raise ValueError("Оценка должна быть от 1 до 5.")
                dialog.data["rating"] = rating
                dialog.step = 1
                await self.say(
                    peer,
                    "Текст отзыва до 2000 символов.\n\n"
                    "Не указывайте имена, телефоны и другие персональные данные."
                    "\n\nПример: Поездка прошла хорошо.",
                    Keyboard(buttons=[[TextButton(label="Пропустить")], *controls().buttons]),
                )
            else:
                await self.passengers.review(
                    actor,
                    dialog.data["order_id"],
                    dialog.data["rating"],
                    "" if text.casefold() == "пропустить" else text,
                    key,
                )
                self.dialogs.pop(peer, None)
                await self.say(peer, "Оценка сохранена", self.menu(False))
