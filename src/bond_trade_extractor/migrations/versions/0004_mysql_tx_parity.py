"""Add all remaining transaction parity columns to the MySQL schema."""

from datetime import datetime, timezone

from alembic import op
from sqlalchemy import Column, Date, Float, String, inspect, insert, select

from bond_trade_extractor.mysql_db import LONG_TEXT, schema_version_table

revision = "0004_mysql_tx_parity"
down_revision = "0003_canonical_cancelled_status"
branch_labels = None
depends_on = None


def _parity_columns():
    return (
        Column("settlement_term", String(32)),
        Column("settlement_date", Date),
        Column("bond_type", String(50)),
        Column("issuer_category", String(128)),
        Column("classification_source", String(128)),
        Column("classification_confidence", Float),
        Column("classification_status", String(128)),
        Column("dealer_side", String(32)),
        Column("counterparty", LONG_TEXT),
        Column("offer_side", String(32)),
        Column("beneficial_owner", String(128)),
        Column("potential_owner_side", String(32)),
        Column("intermediary_role", String(128)),
        Column("owner_identification_confidence", Float),
        Column("owner_identification_status", String(128)),
    )


def upgrade():
    bind = op.get_bind()
    existing_columns = {
        column["name"] for column in inspect(bind).get_columns("transactions")
    }
    for column in _parity_columns():
        if column.name not in existing_columns:
            op.add_column("transactions", column)

    existing_version = bind.execute(
        select(schema_version_table.c.version).where(
            schema_version_table.c.version == 8
        )
    ).first()
    if existing_version is None:
        bind.execute(
            insert(schema_version_table).values(
                version=8,
                applied_at=datetime.now(timezone.utc).isoformat(),
            )
        )


def downgrade():
    pass
