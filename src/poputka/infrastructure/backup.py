import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from poputka.compliance.retention import prune_connection, prune_file
from poputka.domain.orders import utcnow


class Backups:
    def __init__(self, database_path: Path, keep_days: int = 7) -> None:
        self.database_path = database_path
        self.directory = database_path.parent / "backups"
        self.keep_days = keep_days
        self.lock = asyncio.Lock()

    def _create(self) -> Path:
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = self.directory / f"poputka-{utcnow():%Y%m%dT%H%M%S}-{uuid4().hex[:8]}.sqlite3"
        temporary = target.with_suffix(".partial")
        try:
            with (
                closing(sqlite3.connect(self.database_path, timeout=10)) as source,
                closing(sqlite3.connect(temporary)) as destination,
            ):
                source.backup(destination)
                prune_connection(destination)
                if destination.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise RuntimeError("Резервная копия не прошла проверку целостности")
                if destination.execute("PRAGMA foreign_key_check").fetchone():
                    raise RuntimeError("Нарушена ссылочная целостность резервной копии")
                destination.execute("VACUUM")
            temporary.chmod(0o600)
            with temporary.open("rb") as file:
                os.fsync(file.fileno())
            temporary.replace(target)
            return target
        finally:
            temporary.unlink(missing_ok=True)

    async def create(self) -> Path:
        async with self.lock:
            await asyncio.to_thread(self._maintain)
            return await asyncio.to_thread(self._create)

    def _maintain(self) -> None:
        cutoff = utcnow().timestamp() - timedelta(days=self.keep_days).total_seconds()
        with closing(sqlite3.connect(self.database_path, timeout=10)) as live:
            erased_reviews = live.execute(
                "SELECT id, command_key, order_id, created_at, data FROM order_events "
                "WHERE kind='REVIEW_ERASED'"
            ).fetchall()
            cleared_phones = live.execute(
                "SELECT id, command_key, actor_id, created_at FROM order_events "
                "WHERE kind='SAVED_PHONE_CLEARED' ORDER BY id"
            ).fetchall()
            holds = live.execute("SELECT id, legal_hold FROM orders").fetchall()
        for path in self.directory.glob("poputka-*.sqlite3"):
            # Pruning changes mtime; calculate retention from the creation time in the filename.
            created_at = datetime.strptime(path.name.split("-")[1], "%Y%m%dT%H%M%S").replace(
                tzinfo=UTC
            )
            if created_at.timestamp() < cutoff:
                path.unlink()
            else:
                with closing(sqlite3.connect(path, timeout=10)) as snapshot, snapshot:
                    snapshot.execute("PRAGMA secure_delete=ON")
                    snapshot.executemany(
                        "UPDATE orders SET legal_hold=? WHERE id=?",
                        [(hold, order_id) for order_id, hold in holds],
                    )
                    for event_id, command_key, user_id, cleared_at in cleared_phones:
                        # Keep a later phone entered after the deletion request.
                        updated = snapshot.execute(
                            "SELECT MAX(id) FROM order_events "
                            "WHERE actor_id=? AND kind='SAVED_PHONE_UPDATED'",
                            (user_id,),
                        ).fetchone()[0]
                        if updated is None or updated < event_id:
                            snapshot.execute(
                                "UPDATE users SET saved_phone=NULL WHERE id=?", (user_id,)
                            )
                        if snapshot.execute(
                            "SELECT 1 FROM users WHERE id=?", (user_id,)
                        ).fetchone():
                            snapshot.execute(
                                "INSERT OR IGNORE INTO order_events "
                                "(command_key, actor_id, kind, created_at, data) "
                                "VALUES (?, ?, 'SAVED_PHONE_CLEARED', ?, '{}')",
                                (command_key, user_id, cleared_at),
                            )
                    for event_id, command_key, order_id, created_at, data in erased_reviews:
                        # A fresh review after renewed consent must survive an older erasure.
                        updated = snapshot.execute(
                            "SELECT MAX(id) FROM order_events "
                            "WHERE order_id=? AND kind='REVIEW_UPDATED'",
                            (order_id,),
                        ).fetchone()[0]
                        if updated is None or updated < event_id:
                            snapshot.execute("DELETE FROM reviews WHERE order_id=?", (order_id,))
                        if snapshot.execute(
                            "SELECT 1 FROM orders WHERE id=?", (order_id,)
                        ).fetchone():
                            snapshot.execute(
                                "INSERT OR IGNORE INTO order_events "
                                "(command_key, order_id, kind, created_at, data) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (command_key, order_id, "REVIEW_ERASED", created_at, data),
                            )
                prune_file(path)

    async def maintain(self) -> None:
        async with self.lock:
            # Propagate released holds before pruning their live order records.
            await asyncio.to_thread(self._maintain)
            await asyncio.to_thread(prune_file, self.database_path)


def restore(source: Path, target: Path) -> None:
    """The application must be stopped and the target file must not exist."""
    if not source.is_file() or source.resolve() == target.resolve():
        raise ValueError("Укажите существующую отдельную резервную копию")
    if (
        target.with_name(target.name + "-wal").exists()
        or target.with_name(target.name + "-shm").exists()
    ):
        raise ValueError("У целевого файла остались WAL/SHM; используйте новый путь")
    target.parent.mkdir(parents=True, exist_ok=True)
    # O_EXCL prevents overwriting an existing database and its WAL.
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(fd)
    try:
        with (
            closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original,
            closing(sqlite3.connect(target)) as restored,
        ):
            original.backup(restored)
            if restored.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("Копия повреждена")
            prune_connection(restored)
            if restored.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Копия нарушает ссылочную целостность")
    except BaseException:
        target.unlink(missing_ok=True)
        raise
