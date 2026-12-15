import hashlib
from collections.abc import Callable
from uuid import uuid4

from poputka.application.ports import WorkFactory, WorkPort
from poputka.application.settings_service import require_profile
from poputka.domain.documents import DocumentLinks
from poputka.domain.orders import State
from poputka.domain.phone import normalize_phone
from poputka.domain.reviews import Review
from poputka.domain.users import Actor, Role


class PassengerService:
    def __init__(
        self,
        work: WorkFactory,
        owner_id: int,
        documents: DocumentLinks,
        format_link: Callable[[str, str], str],
    ) -> None:
        self.work, self.owner_id, self.documents = work, owner_id, documents
        self.format_link = format_link

    async def actor(self, sender_id: int, peer_id: int) -> Actor:
        if sender_id <= 0 or sender_id != peer_id:
            raise ValueError("Откройте личный диалог с сообществом.")
        async with self.work() as work:
            user_id = await work.identity(sender_id)
        return Actor(
            user_id, sender_id, Role.OWNER if sender_id == self.owner_id else Role.PASSENGER, True
        )

    async def saved_phone(self, actor: Actor) -> str | None:
        actor.require_private()
        async with self.work() as work:
            return await work.saved_phone(actor.user_id)

    async def save_phone(self, actor: Actor, phone: str | None) -> None:
        actor.require_private()
        async with self.work() as work:
            normalized = None if phone is None else normalize_phone(phone)
            await work.save_phone(actor.user_id, normalized)
            await work.event(
                f"phone:{uuid4()}",
                "SAVED_PHONE_UPDATED" if normalized is not None else "SAVED_PHONE_CLEARED",
                actor.user_id,
                None,
                {},
            )

    async def review(self, actor: Actor, order_id: str, rating: int, text: str, key: str) -> None:
        actor.require_private()
        async with self.work() as work:
            order = await work.get_order(order_id)
            if (
                actor.role != Role.PASSENGER
                or order.passenger_id != actor.user_id
                or order.state != State.COMPLETED
            ):
                raise ValueError("Отзыв доступен только пассажиру завершённой поездки.")
            if await work.seen(key):
                return
            consent = None
            for event in await work.events(order_id):
                if event["kind"] == "REVIEW_ERASED":
                    consent = None
                elif event["kind"] == "REVIEW_CONSENT_GIVEN":
                    consent = event["data"]
            if not consent or consent.get("passenger_id") != actor.user_id:
                raise ValueError("Сначала подтвердите согласие на публикацию отзыва.")
            current = await self._consent(work, order_id)
            if consent["hash"] != current["hash"]:
                raise ValueError("Условия изменились.\n\nПовторно нажмите «Оставить отзыв».")
            await work.save_review(Review(order_id, actor.user_id, rating, text.strip()))
            await work.event(
                key,
                "REVIEW_UPDATED",
                actor.user_id,
                order_id,
                {"consent_hash": consent["hash"]},
            )

    async def review_consent(self, actor: Actor, order_id: str) -> dict:
        actor.require_private()
        async with self.work() as work:
            order = await work.get_order(order_id)
            if (
                actor.role != Role.PASSENGER
                or order.passenger_id != actor.user_id
                or order.state != State.COMPLETED
            ):
                raise ValueError("Согласие доступно пассажиру завершённой поездки.")
            return await self._consent(work, order_id)

    async def _consent(self, work: WorkPort, order_id: str) -> dict:
        profile = await require_profile(work, self.documents)
        carrier, documents = profile["carrier"], profile["documents"]
        months = (await work.setting("retention", {"months": 6}))["months"]
        status = {"physical": "физическое лицо", "ip": "ИП", "organization": "организация"}
        text = (
            "Отдельное согласие на обработку оценки и текста отзыва, "
            "разрешённых для распространения.\n\n"
            f"Оператор: {carrier['name']} ({status[carrier['legal_status']]}), "
            f"телефон {carrier['phone']}.\n\n"
            f"Я разрешаю обрабатывать мою оценку, текст отзыва, связь с заказом {order_id} "
            "и идентификатором пользователя для обратной связи и расчёта рейтинга: "
            "собирать, записывать, хранить, уточнять, использовать и удалять автоматизированно.\n\n"
            "Разрешаю публиковать оценку и введённый мной текст отзыва в разделе «Отзывы» "
            "для всех пользователей бота.\n\nИмя, телефон, идентификатор пользователя "
            "и номер заказа не публикуются.\n\n"
            "Разрешён доступ к опубликованным оценке и тексту. Передачу и обработку "
            "этих данных другими лицами за пределами такого доступа не разрешаю.\n\n"
            "Не указывайте в тексте имена, телефоны и другие персональные данные.\n\n"
            "Перевозчик может скрыть текст; оценка продолжает учитываться в рейтинге.\n\n"
            f"Срок — до удаления соответствующего заказа: {months} календарных месяцев "
            "после закрытия.\n\n"
            "При законном сохранении по претензии — до окончания его основания.\n\n"
            "Отозвать согласие и удалить отзыв можно кнопкой «Удалить свой отзыв» "
            "в карточке заказа или разделе «Мои персональные данные» "
            "или обратиться по телефону оператора.\n\nОтказ не влияет на перевозки.\n\n"
            "Доказательство согласия сохраняется с историей заказа в обоснованный срок.\n\n"
            f"{self.format_link(documents['privacy_policy_url'], 'Политика обработки данных')}\n"
            f"{self.format_link(documents['carrier_info_url'], 'Сведения об операторе')}\n\n"
            "Подтверждаю согласие отдельным действием «Согласен, оставить отзыв»."
        )
        summary = (
            "Оценка и отзыв\n\nОценка учитывается в рейтинге. "
            "Оценка и текст доступны всем пользователям бота без имени, телефона "
            "и номера заказа.\n\n"
            "Нажимая «Согласен, оставить отзыв», вы отдельно соглашаетесь на публикацию "
            "оценки и текста на указанных условиях.\n\n"
            "Полные условия доступны по кнопке «Условия обработки отзыва»."
        )
        return {
            "version": "2",
            "summary": summary,
            "text": text,
            "hash": hashlib.sha256((summary + "\n\n" + text).encode()).hexdigest(),
            "privacy_policy_url": documents["privacy_policy_url"],
            "carrier_info_url": documents["carrier_info_url"],
        }

    async def consent(self, actor: Actor, order_id: str, expected_hash: str, key: str) -> None:
        actor.require_private()
        async with self.work() as work:
            order = await work.get_order(order_id)
            if (
                actor.role != Role.PASSENGER
                or order.passenger_id != actor.user_id
                or order.state != State.COMPLETED
            ):
                raise ValueError("Согласие доступно пассажиру завершённой поездки.")
            if await work.seen(key):
                return
            evidence = await self._consent(work, order_id)
            if evidence["hash"] != expected_hash:
                raise ValueError("Условия изменились.\n\nПовторно нажмите «Оставить отзыв».")
            await work.event(
                key,
                "REVIEW_CONSENT_GIVEN",
                actor.user_id,
                order_id,
                {**evidence, "passenger_id": actor.user_id},
            )

    async def public_reviews(self) -> list[dict]:
        async with self.work() as work:
            return await work.reviews(public=True)

    async def rating(self) -> tuple[float | None, int]:
        async with self.work() as work:
            rows = await work.reviews(public=True)
            return (sum(row["rating"] for row in rows) / len(rows) if rows else None, len(rows))

    async def moderate(self, actor: Actor, order_id: str, reason: str, key: str) -> None:
        actor.require_owner()
        if not reason.strip() or len(reason) > 500:
            raise ValueError("Укажите законное основание модерации.")
        async with self.work() as work:
            if await work.seen(key):
                return
            await work.moderate_review(order_id, reason)
            await work.event(key, "REVIEW_MODERATED", actor.user_id, order_id, {"reason": reason})
