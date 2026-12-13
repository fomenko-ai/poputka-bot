import json
import logging
from time import monotonic

from python_vk_bot import Bot, Context, Update
from python_vk_bot.models import Keyboard, LocationButton, TextButton

from poputka.adapters.vk.driver import describe
from poputka.adapters.vk.keyboards import actions, menu
from poputka.adapters.vk.links import document_link
from poputka.adapters.vk.passenger import (
    collect_order,
    new_order,
    order_prompt,
    parse_local_datetime,
    price_to_kopecks,
)
from poputka.adapters.vk.setup import Dialog, collect_setup, setup_fields
from poputka.application.driver_service import DriverService
from poputka.application.order_service import OrderService
from poputka.application.passenger_service import PassengerService
from poputka.application.pricing_service import estimate, money
from poputka.application.settings_service import READINESS_TEXT, SettingsService, readiness_digest
from poputka.compliance.order_journal import export_journal
from poputka.compliance.privacy import PrivacyService
from poputka.domain.geo import Coordinates
from poputka.domain.orders import CLOSED, State
from poputka.domain.tariffs import Tariff
from poputka.domain.users import Actor, Role
from poputka.infrastructure.backup import Backups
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
    ) -> None:
        self.bot, self.orders, self.passengers = bot, orders, passengers
        self.driver, self.settings, self.privacy = driver, settings, privacy
        self.backups, self.outbox = backups, outbox
        self.group_id, self.timezone, self.pricing_mode = group_id, timezone, pricing_mode
        self.dialogs: dict[int, Dialog] = {}
        self.rates: dict[int, tuple[float, int]] = {}
        self.processed: dict[str, float] = {}
        self.introduced: dict[int, float] = {}

    async def say(self, peer: int, text: str, keyboard: Keyboard | None = None) -> None:
        # VK limits message length; splitting messages does not change the registered order.
        for offset in range(0, len(text), 3500):
            await self.bot.send_message(
                peer, text[offset : offset + 3500], keyboard=keyboard, dont_parse_links=True
            )

    def cleanup(self) -> None:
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
            if actor.platform_id in self.dialogs and not text.startswith("/"):
                await self.dialog(actor, text, geo, key)
            else:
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
                "Не удалось выполнить действие. Повторите позже или откройте /menu. "
                "Зарегистрированный заказ доступен в /orders.",
            )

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
            f"Перевозчик: {carrier['name']} ({status[carrier['legal_status']]}). "
            f"Телефон: {carrier['phone']}. Водитель: {carrier['driver_name']}.\n"
            f"Автомобиль: {vehicle['brand']} {vehicle['model']}, "
            f"{vehicle['color']}, {vehicle['plate']}.\n"
            f"График: {carrier['schedule_start']}–{carrier['schedule_end']} "
            "(равные значения — круглосуточно; местное время перевозчика).\n"
            f"{document_link(documents['privacy_policy_url'], 'Политика обработки данных')}\n"
            f"{document_link(documents['carrier_info_url'], 'Сведения о перевозчике')}\n"
            f"{document_link(documents['terms_url'], 'Условия перевозки')}\n"
            "Оплата напрямую перевозчику. Просмотр информации не является согласием на отзывы."
        )

    async def activation_prompt(self, peer: int) -> None:
        profile = await self.settings.get()
        if not profile:
            raise ValueError("Сначала завершите /setup")
        self.dialogs[peer] = Dialog("activation", data={"digest": readiness_digest(profile)})
        await self.say(
            peer,
            READINESS_TEXT + "\nДля подтверждения отправьте «Подтверждаю». "
            "Для выхода без подтверждения: /menu.",
            Keyboard(buttons=[[TextButton(label="Подтверждаю")]], one_time=True),
        )

    async def setup_prompt(self, peer: int, dialog: Dialog, prefix: str = "") -> None:
        section, name, prompt, _ = setup_fields(dialog.data.get("section"))[dialog.step]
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
            keyboard = Keyboard(buttons=[[TextButton(label="Я же водитель")]], one_time=True)
        await self.say(peer, prefix + prompt, keyboard)

    async def command(self, actor: Actor, text: str, key: str) -> None:
        aliases = {
            "Выйти на линию": "/online",
            "Уйти с линии": "/offline",
            "Новые заявки": "/pending",
            "Текущая поездка": "/current",
            "Предзаказы": "/preorders",
            "Журнал заказов": "/journal",
            "Статистика": "/stats",
            "Тарифы": "/tariffs",
            "Отзывы": "/reviews",
            "Настройки": "/settings",
            "Заказать поездку": "/new",
            "Предзаказ": "/preorder",
            "Мои поездки": "/orders",
            "О перевозчике": "/about",
            "Мои персональные данные": "/privacy",
            "Начать": "/menu",
        }
        text = aliases.get(text, text)
        parts = text.split(maxsplit=1)
        command = parts[0].lower() if parts else "/menu"
        argument = parts[1] if len(parts) == 2 else ""
        peer, owner = actor.platform_id, actor.role == Role.OWNER
        if command in {"/menu", "/help"} or (command == "/start" and not argument):
            self.dialogs.pop(peer, None)
            profile = await self.settings.get()
            await self.say(
                peer,
                "Меню PoputkaBot. /menu отменяет незавершённый ввод."
                + ("\nДля первого запуска: /setup" if owner and not profile else ""),
                menu(owner),
            )
        elif command in {"/setup", "/edit"}:
            actor.require_owner()
            section = argument.strip() if command == "/edit" else None
            if section is not None and section not in {"carrier", "vehicle", "tariff", "area"}:
                raise ValueError("Раздел: carrier, vehicle, tariff или area")
            profile = await self.settings.get()
            if section and not profile:
                raise ValueError("Сначала завершите /setup")
            self.dialogs[peer] = Dialog("setup", data={"section": section, "profile": profile})
            await self.setup_prompt(
                peer,
                self.dialogs[peer],
                "Данные не проходят автоматическую юридическую проверку. "
                "Подготовьте документы перевозчика. Для отмены: /menu.\n",
            )
        elif command in {"/new", "/preorder"}:
            profile = await self.settings.ready()
            self.dialogs[peer] = Dialog("order", data={"preorder": command == "/preorder"})
            await self.say(
                peer,
                self.carrier_information(profile) + "\nЧерновик исчезает через "
                "24 часа без активности и при перезапуске. Отмена ввода: /menu.\n"
                + order_prompt(self.dialogs[peer]),
            )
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
            await self.say(
                peer,
                "\n".join(
                    f"{item.state} · {item.pickup_address} → {item.destination_address}\n"
                    f"/order {item.id}"
                    for item in orders[:20]
                )
                or "Заказов нет",
            )
        elif command == "/order":
            order = await self.orders.get(actor, argument.strip())
            await self.say(
                peer,
                describe(order, self.timezone, owner),
                actions(order.id, order.offer_version, owner, order.proposed_price is not None),
            )
            if order.state == State.COMPLETED and not owner:
                await self.say(peer, f"Оставить оценку и отзыв: /review {order.id}")
        elif command == "/price":
            order = await self.orders.get(actor, argument.strip())
            if order.state in CLOSED:
                raise ValueError("Заказ закрыт")
            self.dialogs[peer] = Dialog(
                "offer", data={"order_id": order.id, "agreed": order.agreed_price is not None}
            )
            await self.say(
                peer,
                "Укажите предлагаемую цену в рублях:"
                + (
                    " Предлагая цену, подтвердите возможность выполнить указанные "
                    "в заказе дополнительные требования."
                    if owner
                    else ""
                ),
            )
        elif command == "/arrival":
            actor.require_owner()
            order = await self.orders.get(actor, argument.strip())
            self.dialogs[peer] = Dialog("arrival", data={"order_id": order.id})
            await self.say(
                peer,
                "Планируемое время подачи: ГГГГ-ММ-ДД ЧЧ:ММ (местное время). "
                "После изменения нужно заново предложить цену и получить подтверждение.",
            )
        elif command in {"/accept", "/decline"}:
            values = argument.split()
            if len(values) != 2:
                raise ValueError(f"Формат: {command} номер-заказа версия")
            action = self.orders.accept if command == "/accept" else self.orders.decline
            await action(actor, values[0], int(values[1]), key)
            await self.say(peer, "Действие выполнено. Актуальное состояние: /order " + values[0])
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
            await self.say(peer, "Статус изменён")
        elif command in {"/online", "/offline"}:
            await self.driver.availability(actor, command == "/online", key)
            await self.say(peer, "Вы на линии" if command == "/online" else "Вы не на линии")
        elif command == "/stats":
            data = await self.driver.statistics(actor)
            await self.say(
                peer,
                f"Заказов: {data['orders']}. Завершено: {data['completed']}. "
                f"Активных: {data['active']}. Выручка: {money(data['revenue'])}.",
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
                raise ValueError("Перевозчик ещё не завершил настройку")
            if command == "/tariffs":
                tariff = Tariff(**profile["tariff"])
                await self.say(
                    peer,
                    f"Подача: {money(tariff.base_fare)}. Километр: "
                    f"{money(tariff.price_per_km)}. Минимум: {money(tariff.minimum_fare)}. "
                    f"Коэффициент: {tariff.route_factor}. "
                    "Оценка приблизительная. Итоговая цена согласовывается обеими сторонами.",
                )
            else:
                await self.say(peer, self.carrier_information(profile))
        elif command == "/reviews":
            rating, count = await self.passengers.rating()
            await self.say(
                peer,
                f"Средняя оценка: {rating:.2f}; оценок: {count}"
                if rating is not None
                else "Оценок пока нет",
            )
            if owner:
                async with self.orders.work() as work:
                    reviews = await work.reviews()
                await self.say(
                    peer,
                    "\n".join(
                        f"{item['order_id']}: {item['rating']}/5 {item['text']} "
                        f"{'(скрыт)' if item['hidden'] else ''}"
                        for item in reviews[:20]
                    )
                    or "Отзывов нет",
                )
        elif command == "/review":
            order = await self.orders.get(actor, argument.strip())
            if order.state != State.COMPLETED or order.passenger_id != actor.user_id:
                raise ValueError("Оценка доступна пассажиру завершённой поездки")
            consent = await self.passengers.review_consent(actor, order.id)
            self.dialogs[peer] = Dialog(
                "review_consent", data={"order_id": order.id, "hash": consent["hash"]}
            )
            await self.say(
                peer, consent["text"] + "\nОтправьте «Согласен, оставить отзыв» либо «Пропустить»."
            )
        elif command == "/moderate":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Формат: /moderate номер-заказа законное-основание")
            await self.passengers.moderate(actor, values[0], values[1], key)
            await self.say(peer, "Отзыв скрыт, основание зафиксировано")
        elif command == "/remove_review":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Формат: /remove_review номер-заказа основание")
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
                "Первоначальная настройка: /setup\nПодтвердить готовность: /activate\n"
                "Изменить сведения: /edit carrier\n"
                "Автомобиль: /edit vehicle\nТарифы: /edit tariff\nЗона: /edit area\n"
                "Слот по умолчанию: /slot 60\nРезервная копия: /backup\n"
                "Ошибки доставки: /delivery\nОбращения о данных: /requests\n"
                "Срок хранения закрытых заказов: /retention 6 (месяцев, минимум 6)\n"
                "Сохранить данные для претензии: /hold номер-заказа причина\n"
                "Снять сохранение: /unhold номер-заказа причина\n"
                "Юридическое исправление: /correction номер-заказа содержание",
            )
        elif command == "/activate":
            actor.require_owner()
            await self.activation_prompt(peer)
        elif command == "/slot":
            await self.settings.update(actor, "slot_minutes", {"value": int(argument)}, key)
            await self.say(peer, "Слот по умолчанию обновлён; подтверждённые слоты не изменены")
        elif command == "/retention":
            actor.require_owner()
            months = int(argument)
            if not 6 <= months <= 120:
                raise ValueError(
                    "Срок: от 6 до 120 календарных месяцев; учитывайте законные основания"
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
                f"Не доставлено окончательно: {await self.outbox.failures()}. "
                "Проверьте разрешения сообщества и связь; актуальные заказы: /orders.",
            )
        elif command == "/privacy":
            profile = await self.settings.get()
            if profile:
                await self.say(peer, self.carrier_information(profile))
            contact = profile.get("carrier", {}).get("phone", "не настроен")
            await self.say(
                peer,
                f"Обращения: {contact}. Экспорт собственных данных: /mydata.\n"
                "Заявление на удаление: /request delete\n"
                "Удалить свой отзыв: /remove_review номер-заказа основание\n"
                "Исправление: /request correct\nДоступ: /request access\n"
                "Удаление сообщения VK не отменяет заказ. Для отмены используйте "
                "/cancel номер-заказа. Обязательные сведения и данные по претензиям "
                "могут сохраняться на законном основании.",
            )
        elif command == "/mydata":
            await self.document(actor, await self.privacy.export(actor), "my-data.json")
        elif command == "/request":
            result = await self.privacy.request(actor, argument.strip(), key)
            await self.say(peer, f"Обращение зарегистрировано: {result}")
        elif command == "/requests":
            rows = await self.privacy.list_requests(actor)
            await self.say(
                peer,
                "\n".join(
                    f"{row['id']} · {row['kind']} · пользователь {row['user_id']}" for row in rows
                )
                or "Открытых обращений нет",
            )
            await self.say(
                peer, "Закрыть обращение: /resolve номер-обращения результат-и-основание"
            )
        elif command == "/resolve":
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Формат: /resolve номер-обращения результат-и-основание")
            await self.privacy.resolve(actor, values[0], values[1], key)
            await self.say(peer, "Результат обращения зарегистрирован")
        elif command in {"/hold", "/unhold", "/correction"}:
            values = argument.split(maxsplit=1)
            if len(values) != 2:
                raise ValueError("Укажите номер заказа и основание")
            if command == "/correction":
                await self.orders.correction(actor, values[0], values[1], key)
            else:
                await self.orders.legal_hold(actor, values[0], command == "/hold", values[1], key)
            await self.say(peer, "Действие зафиксировано")
        else:
            await self.say(peer, "Откройте /menu для списка действий", menu(owner))

    async def dialog(self, actor: Actor, text: str, geo: Coordinates | None, key: str) -> None:
        peer = actor.platform_id
        dialog = self.dialogs[peer]
        dialog.touched = monotonic()
        if dialog.kind == "activation":
            if text.casefold() != "подтверждаю":
                raise ValueError("Для подтверждения отправьте «Подтверждаю» либо /menu для выхода")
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
                raise ValueError("Отправьте «Согласен, оставить отзыв» или «Пропустить»")
            await self.passengers.consent(actor, dialog.data["order_id"], dialog.data["hash"], key)
            self.dialogs[peer] = Dialog("review", data={"order_id": dialog.data["order_id"]})
            await self.say(peer, "Оценка от 1 до 5:")
        elif dialog.kind == "arrival":
            await self.orders.arrival_plan(
                actor, dialog.data["order_id"], parse_local_datetime(text, self.timezone), key
            )
            self.dialogs.pop(peer, None)
            await self.say(peer, "План подачи обновлён. Предложите цену через карточку заказа.")
        elif dialog.kind == "setup":
            actor.require_owner()
            if collect_setup(dialog, text, geo):
                try:
                    await self.settings.configure(actor, dialog.data["profile"], key)
                except (ValueError, KeyError, TypeError) as exc:
                    self.dialogs.pop(peer, None)
                    raise ValueError(
                        f"Настройки не сохранены: {exc}. Повторите /setup или /edit"
                    ) from None
                self.dialogs.pop(peer, None)
                await self.say(
                    peer, "Настройки сохранены. Проверьте перечень перед приёмом заказов."
                )
                await self.activation_prompt(peer)
            else:
                await self.setup_prompt(peer, dialog)
        elif dialog.kind == "order":
            if dialog.step < (5 if dialog.data.get("preorder") else 4):
                ready = collect_order(dialog, text, geo, self.timezone)
            else:
                ready = True
            if ready:
                order = await self.orders.create(actor, new_order(dialog), key)
                self.dialogs.pop(peer, None)
                await self.say(
                    peer,
                    f"Заявка {order.id} зарегистрирована. Открыть: /order {order.id}",
                    menu(False),
                )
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
                await self.say(peer, order_prompt(dialog))
        elif dialog.kind == "offer":
            if dialog.step == 0:
                dialog.data["price"] = price_to_kopecks(text)
                dialog.step = 1
                await self.say(peer, "Причина изменения цены (для первого предложения можно «-»):")
                return
            if dialog.step == 1:
                reason = "" if text == "-" else text.strip()
                if dialog.data["agreed"] and not reason:
                    raise ValueError("Для изменения согласованной цены обязательна причина")
                if len(reason) > 500:
                    raise ValueError("Причина: до 500 символов")
                dialog.data["reason"] = reason
                order = await self.orders.get(actor, dialog.data["order_id"])
                if actor.role == Role.OWNER and order.state in {State.PENDING, State.NEGOTIATING}:
                    dialog.step = 2
                    await self.say(
                        peer, f"Длительность слота в минутах или «-» для {order.slot_minutes}:"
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
            await self.say(peer, "Предложение отправлено второй стороне")
        elif dialog.kind == "review":
            if dialog.step == 0:
                rating = int(text)
                if not 1 <= rating <= 5:
                    raise ValueError("Оценка должна быть от 1 до 5")
                dialog.data["rating"] = rating
                dialog.step = 1
                await self.say(
                    peer,
                    "Текст отзыва до 2000 символов или «-» без текста. "
                    "Не указывайте персональные данные других людей:",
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
                await self.say(peer, "Оценка сохранена")
