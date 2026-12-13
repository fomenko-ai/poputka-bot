"""Shared retention policy for the live database, backups, and restoration."""

import calendar
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from poputka.domain.orders import utcnow


def add_months(value: datetime, months: int) -> datetime:
    year, month0 = divmod(value.year * 12 + value.month - 1 + months, 12)
    month = month0 + 1
    return value.replace(
        year=year, month=month, day=min(value.day, calendar.monthrange(year, month)[1])
    )


def sql_stamp(value: datetime) -> str:
    return value.replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


def prune_connection(connection: sqlite3.Connection, now: datetime | None = None) -> int:
    now = now or utcnow()
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("PRAGMA secure_delete=ON")
    profile_row = connection.execute("SELECT value FROM settings WHERE key='retention'").fetchone()
    months = max(6, int(json.loads(profile_row[0])["months"])) if profile_row else 6
    cutoff = sql_stamp(add_months(now, -months))
    old = connection.execute(
        """SELECT id FROM orders WHERE closed_at IS NOT NULL AND closed_at < ?
        AND legal_hold = 0 AND passenger_id NOT IN
        (SELECT user_id FROM privacy_requests WHERE resolved_at IS NULL)""",
        (cutoff,),
    ).fetchall()
    with connection:
        for (order_id,) in old:
            connection.execute("DELETE FROM reviews WHERE order_id=?", (order_id,))
            connection.execute("DELETE FROM order_events WHERE order_id=?", (order_id,))
            connection.execute("DELETE FROM orders WHERE id=?", (order_id,))
        connection.execute(
            """UPDATE orders SET proposed_price=NULL, proposed_by=NULL, offer_reason=NULL,
            offer_expires_at=NULL WHERE closed_at IS NOT NULL OR offer_expires_at <= ?""",
            (sql_stamp(now),),
        )
        connection.execute(
            "DELETE FROM outbox WHERE delivered_at IS NOT NULL OR (failed=1 AND next_attempt < ?)",
            (sql_stamp(now - timedelta(hours=24)),),
        )
        connection.execute(
            "DELETE FROM order_events WHERE order_id IS NULL AND created_at < ?",
            (cutoff,),
        )
        connection.execute(
            "DELETE FROM privacy_requests WHERE resolved_at < ?",
            (cutoff,),
        )
        connection.execute("""
            DELETE FROM user_identities WHERE user_id NOT IN (SELECT passenger_id FROM orders)
            AND user_id NOT IN (SELECT actor_id FROM order_events WHERE actor_id IS NOT NULL)
            AND user_id NOT IN (SELECT user_id FROM privacy_requests)
        """)
        connection.execute(
            "DELETE FROM users WHERE id NOT IN (SELECT user_id FROM user_identities)"
        )
    return len(old)


def prune_file(path: Path) -> int:
    with closing(sqlite3.connect(path, timeout=10)) as connection:
        count = prune_connection(connection)
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("VACUUM")
        return count
