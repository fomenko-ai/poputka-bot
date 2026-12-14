import hashlib
from collections.abc import Callable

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
            await work.save_phone(actor.user_id, normalize_phone(phone) if phone else None)

    async def review(self, actor: Actor, order_id: str, rating: int, text: str, key: str) -> None:
        actor.require_private()
        async with self.work() as work:
            order = await work.get_order(order_id)
            if order.passenger_id != actor.user_id or order.state != State.COMPLETED:
                raise ValueError("Отзыв доступен только пассажиру завершённой поездки.")
            if await work.seen(key):
                return
            if any(event["kind"] == "REVIEW_ERASED" for event in await work.events(order_id)):
                raise ValueError(
                    "Отзыв был удалён. Повторное размещение требует обращения к перевозчику."
                )
            consents = [
                event
                for event in await work.events(order_id)
                if event["kind"] == "REVIEW_CONSENT_GIVEN"
            ]
            if not consents or consents[-1]["data"].get("passenger_id") != actor.user_id:
                raise ValueError(
                    "Сначала подтвердите согласие кнопкой «Оставить отзыв» в карточке поездки."
                )
            await work.save_review(Review(order_id, actor.user_id, rating, text.strip()))
            await work.event(
                key,
                "REVIEW_UPDATED",
                actor.user_id,
                order_id,
                {"consent_hash": consents[-1]["data"]["hash"]},
            )

    async def review_consent(self, actor: Actor, order_id: str) -> dict:
        actor.require_private()
        async with self.work() as work:
            order = await work.get_order(order_id)
            if order.passenger_id != actor.user_id or order.state != State.COMPLETED:
                raise ValueError("Согласие доступно пассажиру завершённой поездки.")
            return await self._consent(work, order_id)

    async def _consent(self, work: WorkPort, order_id: str) -> dict:
        profile = await require_profile(work, self.documents)
        carrier, documents = profile["carrier"], profile["documents"]
        months = (await work.setting("retention", {"months": 6}))["months"]
        status = {"physical": "физическое лицо", "ip": "ИП", "organization": "организация"}
        text = (
            f"Отдельное добровольное согласие на обработку оценки и отзыва.\n\n"
            f"Оператор: {carrier['name']} ({status[carrier['legal_status']]}), "
            f"телефон {carrier['phone']}.\n\n"
            f"Я разрешаю обрабатывать мою оценку, текст отзыва, связь с заказом {order_id} "
            "и идентификатором пользователя для обратной связи и расчёта рейтинга: "
            "собирать, записывать, хранить, уточнять, использовать и удалять автоматизированно.\n\n"
            "Доступ к тексту имеет перевозчик.\n\nДругим пассажирам показываются только "
            "средняя оценка и количество оценок.\n\nПубликация текста не разрешается.\n\n"
            f"Срок — до удаления соответствующего заказа: {months} календарных месяцев "
            "после закрытия.\n\n"
            "При законном сохранении по претензии — до окончания его основания.\n\n"
            "Отозвать согласие и удалить отзыв можно кнопкой «Удалить свой отзыв» "
            "в разделе «Мои персональные данные» "
            "или обратиться по телефону оператора.\n\nОтказ не влияет на перевозки.\n\n"
            "Доказательство согласия сохраняется с историей заказа в обоснованный срок.\n\n"
            f"{self.format_link(documents['privacy_policy_url'], 'Политика обработки данных')}\n"
            f"{self.format_link(documents['carrier_info_url'], 'Сведения об операторе')}\n"
            "Подтверждаю согласие отдельным действием «Согласен, оставить отзыв»."
        )
        return {
            "version": "1",
            "text": text,
            "hash": hashlib.sha256(text.encode()).hexdigest(),
            "privacy_policy_url": documents["privacy_policy_url"],
            "carrier_info_url": documents["carrier_info_url"],
        }

    async def consent(self, actor: Actor, order_id: str, expected_hash: str, key: str) -> None:
        actor.require_private()
        async with self.work() as work:
            order = await work.get_order(order_id)
            if order.passenger_id != actor.user_id or order.state != State.COMPLETED:
                raise ValueError("Согласие доступно пассажиру завершённой поездки.")
            if await work.seen(key):
                return
            if any(event["kind"] == "REVIEW_ERASED" for event in await work.events(order_id)):
                raise ValueError("Согласие отозвано. Повторное размещение — через перевозчика.")
            evidence = await self._consent(work, order_id)
            if evidence["hash"] != expected_hash:
                raise ValueError("Условия изменились. Повторно нажмите «Оставить отзыв».")
            await work.event(
                key,
                "REVIEW_CONSENT_GIVEN",
                actor.user_id,
                order_id,
                {**evidence, "passenger_id": actor.user_id},
            )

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
