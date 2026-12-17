"""Inspect persisted tables and sample rows from the configured database."""

from pathlib import Path
import sys

from sqlalchemy import create_engine, func, inspect, select, text

ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from bond_trade_extractor import config, mysql_db, storage  # noqa: E402


def main() -> int:
    try:
        database_url = storage._configured_url()
        backend = storage._backend(database_url)
    except ValueError as error:
        print(f"Database configuration error: {error}")
        return 1

    owns_engine = backend != "mysql"
    if backend == "mysql":
        mysql_db.init_db(database_url)
        engine = mysql_db._engine(database_url)
    else:
        engine = create_engine(database_url)

    tables = (
        "transactions",
        "bonds",
        "messages",
        "completed_bond_trades",
        "identification_audit",
    )
    try:
        with engine.connect() as connection:
            existing_tables = set(inspect(connection).get_table_names())
            for table_name in tables:
                if table_name not in existing_tables:
                    print(f"\n=== {table_name} (table not present) ===")
                    continue
                table_obj = mysql_db.metadata.tables.get(table_name)
                if backend == "mysql" and table_obj is not None:
                    count = connection.execute(
                        select(func.count()).select_from(table_obj)
                    ).scalar_one()
                    rows = (
                        connection.execute(select(table_obj).limit(25))
                        .mappings()
                        .all()
                    )
                else:
                    count = connection.execute(
                        text(f'SELECT COUNT(*) FROM "{table_name}"')
                    ).scalar_one()
                    rows = (
                        connection.execute(text(f'SELECT * FROM "{table_name}" LIMIT 25'))
                        .mappings()
                        .all()
                    )
                print(f"\n=== {table_name} ({count} total) ===")
                if not rows:
                    print("No records found.")
                    continue
                columns = list(rows[0].keys())
                print(" | ".join(columns))
                print("-" * 80)
                for row in rows:
                    print(" | ".join(str(row[col]) for col in columns))
    finally:
        if owns_engine:
            engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
