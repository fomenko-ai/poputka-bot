from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, inspect, text

from poputka.infrastructure.database.models import Base
from tests.conftest import Harness

pytestmark = pytest.mark.integration


async def test_initial_migration_matches_models_and_is_repeatable(harness: Harness) -> None:
    h = harness
    order = await h.create()
    root = Path(__file__).resolve().parents[1]
    assert sorted(p.name for p in (root / "migrations/versions").glob("*.py")) == [
        "0001_initial.py"
    ]
    await h.db.migrate(root)

    def compare(connection: Connection) -> None:
        context = MigrationContext.configure(connection)
        assert compare_metadata(context, Base.metadata) == []
        assert "privacy_requests" not in inspect(connection).get_table_names()
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0001"
        assert (
            connection.scalar(
                text(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type='trigger' AND name='events_no_update'"
                )
            )
            == 1
        )

    async with h.db.engine.connect() as connection:
        await connection.run_sync(compare)
    assert (await h.orders.get(h.passenger, order.id)).passenger_phone == order.passenger_phone
