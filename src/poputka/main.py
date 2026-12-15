import argparse
import asyncio
import fcntl
import logging
import os
import signal
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError
from python_vk_bot import Application, Bot, MessageEventHandler, MessageHandler

from poputka.adapters.vk.bot import VKNotification
from poputka.adapters.vk.links import document_link
from poputka.adapters.vk.router import Router
from poputka.application.driver_service import DriverService
from poputka.application.notification_service import periodically
from poputka.application.order_service import OrderService
from poputka.application.passenger_service import PassengerService
from poputka.application.settings_service import SettingsService
from poputka.compliance.privacy import PrivacyService
from poputka.infrastructure.audit import warn_conflicts
from poputka.infrastructure.backup import Backups, restore
from poputka.infrastructure.database.engine import Database
from poputka.infrastructure.geocoding import Nominatim
from poputka.infrastructure.outbox import Outbox
from poputka.settings import Settings

logger = logging.getLogger(__name__)


@contextmanager
def instance_lock(path: Path) -> Generator[None]:
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with path.with_suffix(path.suffix + ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Другой экземпляр уже использует эту базу") from None
        yield


async def serve(settings: Settings) -> None:
    database = Database(settings.database_url)
    try:
        project_root = Path(__file__).resolve().parents[2]
        if not (project_root / "alembic.ini").exists():
            project_root = Path.cwd()
        await database.migrate(project_root)
        backups = Backups(settings.database_path, settings.backup_keep_days)
        await backups.maintain()
        bot = Bot(settings.vk.token, api_version="5.199")
        documents = settings.carrier.documents
        orders = OrderService(
            database.work, settings.vk.owner_id, settings.tz, documents, settings.offer_minutes
        )
        outbox = Outbox(database, VKNotification(bot, orders))
        router = Router(
            bot,
            orders,
            PassengerService(database.work, settings.vk.owner_id, documents, document_link),
            DriverService(database.work, documents),
            SettingsService(database.work, documents),
            PrivacyService(database.work),
            backups,
            outbox,
            settings.vk.group_id,
            settings.tz,
            settings.pricing_mode,
            Nominatim(settings.nominatim_url, settings.nominatim_user_agent),
        )
        app = Application(bot, settings.vk.group_id)
        app.add_handler(MessageHandler(router.handle))
        app.add_handler(MessageEventHandler(router.handle_event))

        async def housekeeping() -> None:
            router.cleanup()
            await backups.maintain()

        async def warnings() -> None:
            await warn_conflicts(database.work, settings.vk.owner_id, settings.tz)

        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        try:

            async def polling() -> None:
                try:
                    await app.run_polling()
                finally:
                    stop.set()

            async with asyncio.TaskGroup() as group:
                tasks = [
                    group.create_task(polling()),
                    group.create_task(periodically(outbox.dispatch, 2)),
                    group.create_task(periodically(housekeeping, 3600)),
                    group.create_task(periodically(backups.create, settings.backup_hours * 3600)),
                    group.create_task(periodically(warnings, 60)),
                ]
                await stop.wait()
                for task in tasks:
                    task.cancel()
        finally:
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.remove_signal_handler(sig)
            await bot.shutdown()
    finally:
        await database.close()


def run() -> None:
    parser = argparse.ArgumentParser(description="Персональный бот перевозчика")
    subparsers = parser.add_subparsers(dest="command")
    recovery = subparsers.add_parser(
        "restore", help="Восстановить в новый файл при остановленном боте"
    )
    recovery.add_argument("source", type=Path)
    recovery.add_argument("target", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    if args.command == "restore":
        with instance_lock(args.target):
            restore(args.source, args.target)
        print("База восстановлена; просроченные данные очищены. Проверьте удержания по претензиям.")
        return
    try:
        settings = Settings()
    except ValidationError as exc:
        fields = ", ".join(
            dict.fromkeys(
                "__".join(str(part).upper() for part in error["loc"]) for error in exc.errors()
            )
        )
        raise SystemExit(f"Проверьте параметры окружения: {fields}") from None
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(message)s")
    # Third-party HTTP/SQL libraries must not log request contents or tokens.
    for name in ("httpx2", "httpcore2", "httpx", "httpcore", "sqlalchemy", "aiosqlite"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        with instance_lock(settings.database_path):
            asyncio.run(serve(settings))
    except Exception as exc:
        logger.error("Приложение остановлено: %s", type(exc).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    run()
