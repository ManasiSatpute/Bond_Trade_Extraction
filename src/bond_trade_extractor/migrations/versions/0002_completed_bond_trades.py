"""Add an additive, idempotent completed-trades table."""

from alembic import op
from sqlalchemy import text
from sqlalchemy.dialects.mysql import TIMESTAMP

from bond_trade_extractor.mysql_db import completed_bond_trades_table

revision = "0002_completed_bond_trades"
down_revision = "0001_mysql_schema_v6"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    completed_bond_trades_table.create(bind=bind, checkfirst=True)
    if bind.dialect.name == "mysql":
        op.alter_column(
            "completed_bond_trades",
            "updated_at",
            existing_type=TIMESTAMP(),
            server_default=text(
                "CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP"
            ),
        )


def downgrade():
    pass
