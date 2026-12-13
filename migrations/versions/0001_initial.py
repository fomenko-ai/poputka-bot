"""Initial MVP schema snapshot, independent of future model changes."""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
CREATE TABLE outbox (
	id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, 
	"key" VARCHAR NOT NULL, 
	recipient INTEGER NOT NULL, 
	text VARCHAR NOT NULL, 
	attempts INTEGER NOT NULL, 
	next_attempt DATETIME NOT NULL, 
	delivered_at DATETIME, 
	failed BOOLEAN NOT NULL, 
	UNIQUE ("key")
)
    """)
    op.execute("""
CREATE TABLE settings (
	"key" VARCHAR NOT NULL, 
	value JSON NOT NULL, 
	PRIMARY KEY ("key")
)
    """)
    op.execute("""
CREATE TABLE users (
	id VARCHAR NOT NULL, 
	PRIMARY KEY (id)
)
    """)
    op.execute("""
CREATE TABLE orders (
	id VARCHAR NOT NULL, 
	passenger_id VARCHAR NOT NULL, 
	pickup_address VARCHAR NOT NULL, 
	destination_address VARCHAR NOT NULL, 
	passenger_phone VARCHAR NOT NULL, 
	requirements VARCHAR NOT NULL, 
	created_at DATETIME NOT NULL, 
	planned_start DATETIME NOT NULL, 
	planned_end DATETIME NOT NULL, 
	slot_minutes INTEGER NOT NULL, 
	preorder BOOLEAN NOT NULL, 
	pickup_lat DOUBLE, 
	pickup_lon DOUBLE, 
	destination_lat DOUBLE, 
	destination_lon DOUBLE, 
	state VARCHAR(20) NOT NULL, 
	proposed_price INTEGER, 
	proposed_by VARCHAR, 
	offer_version INTEGER NOT NULL, 
	offer_expires_at DATETIME, 
	offer_reason VARCHAR, 
	agreed_price INTEGER, 
	price_agreed_at DATETIME, 
	accepted_at DATETIME, 
	arrived_at DATETIME, 
	started_at DATETIME, 
	completed_at DATETIME, 
	closed_at DATETIME, 
	carrier_snapshot VARCHAR NOT NULL, 
	legal_hold BOOLEAN NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(passenger_id) REFERENCES users (id), 
	FOREIGN KEY(proposed_by) REFERENCES users (id)
)
    """)
    op.execute("""
CREATE INDEX ix_orders_closed_at ON orders (closed_at)
    """)
    op.execute("""
CREATE INDEX ix_orders_passenger_id ON orders (passenger_id)
    """)
    op.execute("""
CREATE INDEX ix_orders_planned_start ON orders (planned_start)
    """)
    op.execute("""
CREATE INDEX ix_orders_state ON orders (state)
    """)
    op.execute("""
CREATE TABLE privacy_requests (
	id VARCHAR NOT NULL, 
	user_id VARCHAR NOT NULL, 
	kind VARCHAR NOT NULL, 
	created_at DATETIME NOT NULL, 
	resolved_at DATETIME, 
	outcome VARCHAR, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
)
    """)
    op.execute("""
CREATE TABLE user_identities (
	id INTEGER NOT NULL, 
	user_id VARCHAR NOT NULL, 
	platform VARCHAR NOT NULL, 
	external_id INTEGER NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (platform, external_id), 
	FOREIGN KEY(user_id) REFERENCES users (id)
)
    """)
    op.execute("""
CREATE INDEX ix_user_identities_user_id ON user_identities (user_id)
    """)
    op.execute("""
CREATE TABLE order_events (
	id INTEGER NOT NULL, 
	command_key VARCHAR NOT NULL, 
	order_id VARCHAR, 
	actor_id VARCHAR, 
	kind VARCHAR NOT NULL, 
	created_at DATETIME NOT NULL, 
	data JSON NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (command_key), 
	FOREIGN KEY(order_id) REFERENCES orders (id), 
	FOREIGN KEY(actor_id) REFERENCES users (id)
)
    """)
    op.execute("""
CREATE INDEX ix_order_events_order_id ON order_events (order_id)
    """)
    op.execute("""
CREATE TABLE reviews (
	order_id VARCHAR NOT NULL, 
	passenger_id VARCHAR NOT NULL, 
	rating INTEGER NOT NULL, 
	text VARCHAR NOT NULL, 
	hidden BOOLEAN NOT NULL, 
	moderation_reason VARCHAR, 
	PRIMARY KEY (order_id), 
	FOREIGN KEY(order_id) REFERENCES orders (id), 
	FOREIGN KEY(passenger_id) REFERENCES users (id)
)
    """)
    op.execute("""
CREATE TRIGGER events_no_update BEFORE UPDATE ON order_events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END
    """)


def downgrade() -> None:
    raise RuntimeError("Откат с удалением журнала запрещён; восстановите резервную копию")
