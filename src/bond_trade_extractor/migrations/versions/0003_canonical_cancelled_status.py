"""Use CANCELLED as the only business status for declined/cancelled trades."""

from datetime import datetime, timezone

from alembic import op
from sqlalchemy import inspect, insert, select, text

from bond_trade_extractor.mysql_db import schema_version_table

revision = "0003_canonical_cancelled_status"
down_revision = "0002_completed_bond_trades"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "mysql":
        checks = inspect(bind).get_check_constraints("transactions")
        for check in checks:
            sqltext = str(check.get("sqltext") or "").upper()
            name = check.get("name")
            if name and "STATUS" in sqltext:
                op.drop_constraint(name, "transactions", type_="check")

        bind.execute(
            text(
                "UPDATE transactions SET status = 'CANCELLED' "
                "WHERE status = 'REJECTED'"
            )
        )
        op.create_check_constraint(
            "transactions_status_check",
            "transactions",
            "status IS NULL OR status IN ('PENDING', 'CONCLUDED', 'CANCELLED')",
        )

    existing_version = bind.execute(
        select(schema_version_table.c.version).where(
            schema_version_table.c.version == 7
        )
    ).first()
    if existing_version is None:
        bind.execute(
            insert(schema_version_table).values(
                version=7,
                applied_at=datetime.now(timezone.utc).isoformat(),
            )
        )


def downgrade():
    pass
