from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from poputka.adapters.vk.links import document_link
from poputka.application.driver_service import DriverService
from poputka.application.order_service import NewOrder, OrderService
from poputka.application.passenger_service import PassengerService
from poputka.application.settings_service import SettingsService, readiness_digest
from poputka.compliance.privacy import PrivacyService
from poputka.domain.documents import DocumentLinks
from poputka.domain.orders import Order, State
from poputka.domain.users import Actor
from poputka.infrastructure.backup import Backups
from poputka.infrastructure.database.engine import Database


@dataclass
class Harness:
    db: Database
    path: Path
    documents: DocumentLinks
    owner: Actor
    passenger: Actor
    stranger: Actor
    orders: OrderService
    settings: SettingsService
    passengers: PassengerService
    driver: DriverService
    privacy: PrivacyService
    backups: Backups

    async def create(self, scheduled_at: datetime | None = None) -> Order:
        return await self.orders.create(
            self.passenger,
            NewOrder(
                "Москва, улица Первая, 1",
                "Москва, улица Вторая, 2",
                "+79990000002",
                scheduled_at=scheduled_at,
            ),
            str(uuid4()),
        )

    async def accept(self, order: Order, slot: int | None = None) -> Order:
        await self.orders.propose(self.owner, order.id, 30000, "", str(uuid4()), slot)
        current = await self.orders.get(self.passenger, order.id)
        await self.orders.accept(self.passenger, order.id, current.offer_version, str(uuid4()))
        return await self.orders.get(self.passenger, order.id)

    async def complete(self) -> Order:
        order = await self.accept(await self.create())
        for target in (State.EN_ROUTE, State.ARRIVED, State.IN_PROGRESS, State.COMPLETED):
            await self.orders.transition(self.owner, order.id, target, str(uuid4()))
        return await self.orders.get(self.passenger, order.id)


@pytest.fixture
async def harness(tmp_path: Path) -> AsyncIterator[Harness]:
    path = tmp_path / "bot.db"
    db = Database(f"sqlite+aiosqlite:///{path}")
    try:
        await db.migrate(Path(__file__).resolve().parents[1])
        documents = DocumentLinks(
            "https://vk.ru/@example-policy",
            "https://vk.ru/@example-info",
            "https://example.ru/terms",
        )
        passengers = PassengerService(db.work, 1, documents, document_link)
        owner, passenger, stranger = [await passengers.actor(n, n) for n in (1, 2, 3)]
        settings = SettingsService(db.work, documents)
        await settings.configure(
            owner,
            {
                "carrier": {
                    "name": "Тестовый перевозчик",
                    "legal_status": "ip",
                    "driver_name": "Иванов Иван Иванович",
                    "phone": "+79990000001",
                },
                "vehicle": {
                    "brand": "Лада",
                    "model": "Веста",
                    "plate": "А123АА77",
                    "color": "Белый",
                },
                "tariff": {},
                "area": {"latitude": 55.7, "longitude": 37.6, "radius_km": 50},
            },
            "configure",
        )
        await settings.activate(owner, readiness_digest(await settings.get()), "activate")
        driver = DriverService(db.work, documents)
        await driver.availability(owner, True, "online")
        yield Harness(
            db,
            path,
            documents,
            owner,
            passenger,
            stranger,
            OrderService(db.work, 1, "Europe/Moscow", documents),
            settings,
            passengers,
            driver,
            PrivacyService(db.work),
            Backups(path),
        )
    finally:
        await db.close()
