"""Optional phone saved by explicit passenger choice."""

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column("saved_phone", sa.String(), nullable=True))


def downgrade() -> None:
    raise RuntimeError("Восстановите резервную копию для отката без потери данных")
