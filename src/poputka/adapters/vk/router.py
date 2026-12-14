import json
import logging
from datetime import datetime, timedelta
from time import monotonic
from zoneinfo import ZoneInfo

from python_vk_bot import Bot, Context, Update
from python_vk_bot.models import Keyboard, LocationButton, TextButton

from poputka.adapters.vk.driver import describe
from poputka.adapters.vk.keyboards import (
    MAIN_ACTIONS,
    PRIVACY_ACTIONS,
    SETTINGS_ACTIONS,
    actions,
    controls,
    inline,
    menu,
    text_menu,
)
from poputka.adapters.vk.links import document_link
from poputka.adapters.vk.passenger import (
    collect_order,
    new_order,
    order_prompt,
    parse_local_datetime,
    price_to_kopecks,
)
from poputka.adapters.vk.setup import FIELD_LABELS, SAMPLES, Dialog, collect_setup, setup_fields
from poputka.application.driver_service import DriverService
from poputka.application.order_service import OrderService
from poputka.application.passenger_service import PassengerService
from poputka.application.pricing_service import estimate, money
from poputka.application.settings_service import READINESS_TEXT, SettingsService, readiness_digest
from poputka.compliance.order_journal import export_journal
from poputka.compliance.privacy import PrivacyService
from poputka.domain.geo import Coordinates
from poputka.domain.orders import CLOSED, State, status_label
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
        pricing_mode: str,
        geocoder: Nominatim | None = None,
    ) -> None:
        self.bot, self.orders, self.passengers = bot, orders, passengers
        self.driver, self.settings, self.privacy = driver, settings, privacy
        self.backups, self.outbox = backups, outbox
        self.group_id, self.timezone, self.pricing_mode = group_id, timezone, pricing_mode
        self.geocoder = geocoder or Nominatim()
        self.dialogs: dict[int, Dialog] = {}
        self.rates: dict[int, tuple[float, int]] = {}
        self.processed: dict[str, float] = {}
        self.introduced: dict[int, float] = {}

    async def say(self, peer: int, text: str, keyboard: Keyboard | None = None) -> None:
        # VK limits message length; splitting messages does not change the registered order.
        for offset in range(0, len(text), 3500):
            await self.bot.send_message(
                peer,
                text[offset : offset + 3500],
                keyboard=keyboard or (controls() if peer in self.dialogs else None),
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
            if text not in {"/back", "/retry_geo"}:
                self.dialogs.pop(event.peer_id, None)
            await self.command(actor, text, key, event.conversation_message_id)
            self.processed[key] = monotonic()
        except (ValueError, TypeError) as exc:
            await self.say(event.peer_id, str(exc))
        except Exception as exc:
            logger.error("Ошибка действия кнопки: %s", type(exc).__name__)
            await self.say(event.peer_id, "Не удалось обновить карточку. Откройте список поездок.")
        finally:
            await self.bot.send_message_event_answer(event.event_id, event.user_id, event.peer_id)

    async def order_card(
        self,
        actor: Actor,
        order_id: str,
        cmid: int | None = None,
        page: int = 0,
    ) -> None:
        order = await self.orders.get(actor, order_id)
        owner = actor.role == Role.OWNER
        text = describe(order, self.timezone, owner)
        keyboard = actions(order, owner, actor.user_id, page)
        if cmid is not None:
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
                if text not in {"/back", "/retry_geo"}:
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
                menu(actor is not None and actor.role == Role.OWNER),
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
            raise ValueError("Страница недоступна. Откройте список заново.")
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
            "Документ содержит персональные данные. Сохраните его только в защищённом месте.",
            attachment=document,
        )

    @staticmethod
    def carrier_information(profile: dict) -> str:
        carrier, vehicle = profile["carrier"], profile["vehicle"]
        documents = profile["documents"]
        status = {"physical": "физическое лицо", "ip": "ИП", "organization": "организация"}
        return (
            f"Перевозчик: {carrier['name']} ({status[carrier['legal_status']]}).\n\n"
            f"Телефон: {carrier['phone']}.\n\nВодитель: {carrier['driver_name']}.\n\n"
            f"Автомобиль: {vehicle['brand']} {vehicle['model']}, "
            f"{vehicle['color']}, {vehicle['plate']}.\n\n"
            f"График: {carrier['schedule_start']}–{carrier['schedule_end']} "
            "(равные значения — круглосуточно, местное время перевозчика).\n\n"
            f"{document_link(documents['privacy_policy_url'], 'Политика обработки данных')}\n"
            f"{document_link(documents['carrier_info_url'], 'Сведения о перевозчике')}\n"
            f"{document_link(documents['terms_url'], 'Условия перевозки')}\n"
            "Оплата напрямую перевозчику.\n\nПросмотр информации не является согласием на отзывы."
        )

    async def activation_prompt(self, peer: int) -> None:
        profile = await self.settings.get()
        if not profile:
            raise ValueError("Нажмите «Начать» и завершите первоначальную настройку.")
        self.dialogs[peer] = Dialog("activation", data={"digest": readiness_digest(profile)})
        await self.say(
            peer,
            READINESS_TEXT + "\n\nДля подтверждения отправьте «Подтверждаю».\n\n"
            "Для выхода нажмите «Отмена».",
            Keyboard(buttons=[[TextButton(label="Подтверждаю")], *controls().buttons]),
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
            keyboard.buttons.extend(controls().buttons)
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
            await self.say(peer, "Бот активирован. Добро пожаловать!", menu(owner))
            if owner and not await self.settings.get():
                await self.command(actor, "/setup", key)
            return
        if command == "/retry_geo":
            dialog = self.dialogs.get(peer)
            if not dialog or dialog.kind != "order" or "retry_geo" not in dialog.data:
                raise ValueError("Сначала отправьте геопозицию")
            await self.dialog(actor, "", dialog.data["retry_geo"], key)
            return
        if command == "/forget_phone":
            await self.passengers.save_phone(actor, None)
            await self.say(
                peer, "Сохранённый телефон удалён. Телефоны в журнале поездок сохранены."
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
                    elif dialog.kind == "parameter":
                        parent = {
                            "/moderate": "/reviews",
                            "/resolve": "/requests",
                            "/remove_review": "/privacy",
                        }.get(dialog.data["command"], parent)
                await self.command(actor, parent, key)
            return
        if command == "/select":
            selection = argument.split(maxsplit=1)
            argument = selection[0] if selection else ""
            page_text = selection[1] if len(selection) == 2 else ""
            if argument not in {"hold", "unhold", "correction", "remove_review"}:
                raise ValueError("Неизвестное действие")
            if argument != "remove_review":
                actor.require_owner()
            orders = await self.orders.list_orders(actor)
            await self.choices(
                peer,
                [
                    (
                        f"{item.id} · {item.pickup_address} → {item.destination_address}",
                        [("Выбрать заказ", f"/{argument} {item.id}")],
                    )
                    for item in orders
                ],
                f"/select {argument}",
                page_text,
            )
            return
        if command in {"/slot", "/retention"} and not argument:
            actor.require_owner()
            self.dialogs[peer] = Dialog("parameter", data={"command": command})
            await self.say(
                peer,
                "Длительность слота в минутах.\n\nПример: 60"
                if command == "/slot"
                else "Срок хранения закрытых заказов в месяцах (от 6 до 120).\n\nПример: 6",
            )
            return
        if (
            command
            in {"/hold", "/unhold", "/correction", "/remove_review", "/moderate", "/resolve"}
            and len(argument.split(maxsplit=1)) == 1
        ):
            if command not in {"/remove_review"}:
                actor.require_owner()
            self.dialogs[peer] = Dialog("parameter", data={"command": command, "id": argument})
            await self.say(
                peer,
                "Содержание исправления.\n\nПример: Уточнён адрес подачи: Москва, Арбат, 10"
                if command == "/correction"
                else "Укажите результат и основание.\n\nПример: Данные предоставлены по запросу."
                if command == "/resolve"
                else "Укажите основание.\n\nПример: Отзыв согласия на обработку отзыва.",
            )
            return
        if command in {"/menu", "/help"} or (command == "/start" and not argument):
            self.dialogs.pop(peer, None)
            profile = await self.settings.get()
            await self.say(
                peer,
                "Меню PoputkaBot.\n\nВыберите действие кнопкой."
                + (
                    "\n\nДля первого запуска нажмите «Начать» или отправьте «Старт»."
                    if owner and not profile
                    else ""
                ),
                menu(owner),
            )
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
                "Данные не проходят автоматическую юридическую проверку.\n\n"
                "Подготовьте документы перевозчика.\n\nДля отмены нажмите «Отмена».\n\n",
            )
        elif command in {"/new", "/preorder"}:
            profile = await self.settings.ready()
            self.dialogs[peer] = Dialog("order", data={"preorder": command == "/preorder"})
            await self.say(
                peer,
                self.carrier_information(profile) + "\n\nЧерновик исчезает через "
                "24 часа без активности и при перезапуске.\n\nДля отмены нажмите «Отмена».\n",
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
                orders = [
                    item
                    for item in orders
                    if item.state in {State.ACCEPTED, State.ARRIVED, State.IN_PROGRESS}
                ]
            elif command == "/preorders":
                orders = [item for item in orders if item.preorder and item.state not in CLOSED]
            await self.choices(
                peer,
                [
                    (
                        f"{status_label(item.state)} · "
                        f"{item.pickup_address} → {item.destination_address}",
                        [("Открыть заказ", f"/order {item.id}")],
                    )
                    for item in orders
                ],
                command,
                argument,
            )
        elif command == "/order":
            values = argument.split()
            if not values:
                raise ValueError("Выберите заказ в списке поездок.")
            await self.order_card(
                actor, values[0], edit_cmid, int(values[1]) if len(values) > 1 else 0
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
                    " Предлагая цену, подтвердите возможность выполнить указанные "
                    "в заказе дополнительные требования."
                    if owner
                    else ""
                )
                + "\n\nПример: 350\n350,50",
            )
        elif command == "/arrival":
            actor.require_owner()
            order = await self.orders.get(actor, argument.strip())
            self.dialogs[peer] = Dialog("arrival", data={"order_id": order.id})
            await self.say(
                peer,
                "Планируемое время подачи: ГГГГ-ММ-ДД ЧЧ:ММ (местное время). "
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
            await action(actor, values[0], int(values[1]), key)
            await self.order_card(actor, values[0], edit_cmid)
        elif command in {"/arrived", "/start", "/complete", "/cancel", "/reject", "/expire"}:
            targets = {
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
            await self.say(peer, "Вы на линии" if command == "/online" else "Вы не на линии.")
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
                f"Локальная резервная копия создана: {path.name}. "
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
                    f"{money(tariff.price_per_km)}.\n\nМинимум: {money(tariff.minimum_fare)}.\n\n"
                    f"Коэффициент: {tariff.route_factor}.\n\n"
                    "Оценка приблизительная.\n\nИтоговая цена согласовывается обеими сторонами.",
                )
            else:
                await self.say(peer, self.carrier_information(profile))
        elif command == "/reviews":
            rating, count = await self.passengers.rating()
            await self.say(
                peer,
                f"Средняя оценка: {rating:.2f}. Оценок: {count}"
                if rating is not None
                else "Оценок пока нет",
            )
            if owner:
                async with self.orders.work() as work:
                    reviews = await work.reviews()
                await self.choices(
                    peer,
                    [
                        (
                            f"{item['order_id']}: {item['rating']}/5 {item['text']} "
                            f"{'(скрыт)' if item['hidden'] else ''}",
                            [
                                ("Скрыть отзыв", f"/moderate {item['order_id']}"),
                                ("Удалить отзыв", f"/remove_review {item['order_id']}"),
                            ],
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
                "review_consent", data={"order_id": order.id, "hash": consent["hash"]}
            )
            await self.say(
                peer,
                consent["text"],
                Keyboard(
                    buttons=[
                        [TextButton(label="Согласен, оставить отзыв")],
                        [TextButton(label="Пропустить")],
                        *controls().buttons,
                    ]
                ),
            )
        elif command == "/moderate":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Выберите запись кнопкой и укажите основание.")
            await self.passengers.moderate(actor, values[0], values[1], key)
            await self.say(peer, "Отзыв скрыт, основание зафиксировано.")
        elif command == "/remove_review":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Выберите запись кнопкой и укажите основание.")
            await self.privacy.remove_review(actor, values[0], values[1], key)
            await self.backups.maintain()
            await self.say(
                peer,
                "Отзыв удалён из базы и локальных резервных копий. "
                "Для удаления внешних копий и экспортов обратитесь к перевозчику.",
            )
        elif command == "/settings":
            actor.require_owner()
            await self.say(
                peer,
                "Настройки. Выберите действие.",
                text_menu([*SETTINGS_ACTIONS, ("Назад", "/menu")]),
            )
        elif command == "/activate":
            actor.require_owner()
            await self.activation_prompt(peer)
        elif command == "/slot":
            await self.settings.update(actor, "slot_minutes", {"value": int(argument)}, key)
            await self.say(peer, "Слот по умолчанию обновлён. Подтверждённые слоты не изменены.")
        elif command == "/retention":
            actor.require_owner()
            months = int(argument)
            if not 6 <= months <= 120:
                raise ValueError(
                    "Срок: от 6 до 120 календарных месяцев. Учитывайте законные основания."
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
                f"Не доставлено окончательно: {await self.outbox.failures()}.\n\n"
                "Проверьте разрешения сообщества и связь.\n\nАктуальные заказы доступны в меню.",
                inline([("Заказы", "/orders")]),
            )
        elif command == "/privacy":
            profile = await self.settings.get()
            if profile:
                await self.say(peer, self.carrier_information(profile))
            contact = (profile or {}).get("carrier", {}).get("phone", "не настроен")
            await self.say(
                peer,
                f"Обращения: {contact}.\n\nВыберите действие ниже.\n\n"
                "Удаление сообщения VK не отменяет заказ.\n\nДля отмены откройте «Мои поездки», "
                "выберите заказ и нажмите «Отменить заказ».\n\nОбязательные сведения и данные "
                "по претензиям могут сохраняться на законном основании.",
                inline(PRIVACY_ACTIONS),
            )
        elif command == "/mydata":
            await self.document(actor, await self.privacy.export(actor), "my-data.json")
        elif command == "/request":
            result = await self.privacy.request(actor, argument.strip(), key)
            await self.say(peer, f"Обращение зарегистрировано: {result}")
        elif command == "/requests":
            rows = await self.privacy.list_requests(actor)
            await self.choices(
                peer,
                [
                    (
                        f"{row['id']} · {row['kind']} · пользователь {row['user_id']}",
                        [("Закрыть обращение", f"/resolve {row['id']}")],
                    )
                    for row in rows
                ],
                command,
                argument,
            )
        elif command == "/resolve":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Выберите запись кнопкой и укажите основание.")
            await self.privacy.resolve(actor, values[0], values[1], key)
            await self.say(peer, "Результат обращения зарегистрирован")
        elif command in {"/hold", "/unhold", "/correction"}:
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Укажите номер заказа и основание.")
            if command == "/correction":
                await self.orders.correction(actor, values[0], values[1], key)
            else:
                await self.orders.legal_hold(actor, values[0], command == "/hold", values[1], key)
            await self.say(peer, "Действие зафиксировано")
        else:
            await self.say(peer, "Выберите действие в меню.", menu(owner))

    async def dialog(self, actor: Actor, text: str, geo: Coordinates | None, key: str) -> None:
        peer = actor.platform_id
        dialog = self.dialogs[peer]
        dialog.touched = monotonic()
        if dialog.kind == "parameter":
            if not text.strip():
                raise ValueError("Укажите значение")
            command = dialog.data["command"]
            argument = (dialog.data["id"] + " " if "id" in dialog.data else "") + text
            try:
                if command in {"/slot", "/retention"}:
                    int(text)
            except ValueError:
                raise ValueError("Укажите целое число") from None
            await self.command(actor, command + " " + argument, key)
            self.dialogs.pop(peer, None)
            await self.say(peer, "Выберите следующее действие.", menu(actor.role == Role.OWNER))
        elif dialog.kind == "activation":
            if text.casefold() != "подтверждаю":
                raise ValueError("Нажмите «Подтверждаю» либо «Отмена» для выхода.")
            await self.settings.activate(actor, dialog.data["digest"], key)
            self.dialogs.pop(peer, None)
            await self.say(
                peer, "Подтверждение сохранено. Для приёма заказов: «Выйти на линию».", menu(True)
            )
        elif dialog.kind == "review_consent":
            if text.casefold() == "пропустить":
                self.dialogs.pop(peer, None)
                await self.say(peer, "Отзыв пропущен. Это не влияет на перевозки.", menu(False))
                return
            if text.casefold() != "согласен, оставить отзыв":
                raise ValueError("Отправьте «Согласен, оставить отзыв» или «Пропустить».")
            await self.passengers.consent(actor, dialog.data["order_id"], dialog.data["hash"], key)
            self.dialogs[peer] = Dialog("review", data={"order_id": dialog.data["order_id"]})
            await self.say(
                peer,
                "Оценка от 1 до 5.",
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
                        f"Настройки не сохранены: {exc}. Повторите ввод через «Настройки»."
                    ) from None
                self.dialogs.pop(peer, None)
                await self.say(
                    peer, "Настройки сохранены. Проверьте перечень перед приёмом заказов."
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
                        "Не удалось определить адрес. Повторите запрос "
                        "или введите адрес вручную.\n\nПример: Москва, Тверская улица, 1",
                        text_menu([("Повторить", "/retry_geo"), ("Отмена", "/menu")]),
                    )
                    return
                dialog.data.pop("retry_geo", None)
                await self.say(peer, f"Адрес: {text}\n© OpenStreetMap contributors (ODbL)")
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
                            [TextButton(label="Сохранить"), TextButton(label="Не сохранять")],
                            *controls().buttons,
                        ]
                    ),
                )
                return
            if ready:
                order = await self.orders.create(actor, new_order(dialog), key)
                self.dialogs.pop(peer, None)
                await self.say(
                    peer,
                    f"Заявка {order.id} зарегистрирована.",
                    menu(False),
                )
                await self.order_card(actor, order.id)
                if self.pricing_mode == "estimate":
                    profile = await self.settings.get()
                    result = estimate(order, Tariff(**profile["tariff"]))
                    if result is not None:
                        await self.say(
                            peer,
                            f"Ориентировочная стоимость: {money(result)}. "
                            "Это не гарантированная цена.",
                        )
            else:
                await self.order_input_prompt(actor, dialog)
        elif dialog.kind == "offer":
            if dialog.step == 0:
                dialog.data["price"] = price_to_kopecks(text)
                dialog.step = 1
                await self.say(
                    peer,
                    "Причина изменения цены (для первого предложения можно «-»)."
                    "\n\nПример: Изменился маршрут",
                )
                return
            if dialog.step == 1:
                reason = "" if text == "-" else text.strip()
                if dialog.data["agreed"] and not reason:
                    raise ValueError("Для изменения согласованной цены обязательна причина.")
                if len(reason) > 500:
                    raise ValueError("Причина: до 500 символов.")
                dialog.data["reason"] = reason
                order = await self.orders.get(actor, dialog.data["order_id"])
                if actor.role == Role.OWNER and order.state in {State.PENDING, State.NEGOTIATING}:
                    dialog.step = 2
                    await self.say(
                        peer,
                        f"Длительность слота в минутах или «-» для {order.slot_minutes}."
                        "\n\nПример: 60",
                    )
                    return
            slot = int(text) if dialog.step == 2 and text != "-" else None
            await self.orders.propose(
                actor,
                dialog.data["order_id"],
                dialog.data["price"],
                dialog.data["reason"],
                key,
                slot,
            )
            self.dialogs.pop(peer, None)
            await self.say(
                peer, "Предложение отправлено второй стороне.", menu(actor.role == Role.OWNER)
            )
            await self.order_card(actor, dialog.data["order_id"])
        elif dialog.kind == "review":
            if dialog.step == 0:
                rating = int(text)
                if not 1 <= rating <= 5:
                    raise ValueError("Оценка должна быть от 1 до 5.")
                dialog.data["rating"] = rating
                dialog.step = 1
                await self.say(
                    peer,
                    "Текст отзыва до 2000 символов или «-» без текста.\n\n"
                    "Не указывайте персональные данные других людей."
                    "\n\nПример: Поездка прошла хорошо.",
                )
            else:
                await self.passengers.review(
                    actor,
                    dialog.data["order_id"],
                    dialog.data["rating"],
                    "" if text == "-" else text,
                    key,
                )
                self.dialogs.pop(peer, None)
                await self.say(peer, "Оценка сохранена", menu(False))
