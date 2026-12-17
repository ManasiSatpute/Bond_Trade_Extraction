import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text

from bond_trade_extractor import config, storage
from bond_trade_extractor.bond_matching import BondMatchResult, BondMatchStatus
from bond_trade_extractor import mysql_db
from bond_trade_extractor.mysql_db import schema_version_table


@pytest.mark.parametrize(
    ("database_url", "expected_backend"),
    [
        ("sqlite:///./bond-test.sqlite", "sqlite"),
        ("mysql+pymysql://user:password@localhost/bond_trade_extraction", "mysql"),
    ],
)
def test_backend_selection(database_url, expected_backend):
    assert storage._backend(database_url) == expected_backend


@pytest.mark.parametrize(
    ("database_url", "expected_backend"),
    [
        ("sqlite:///./bond-test.sqlite", "sqlite"),
        ("mysql+pymysql://user:password@localhost/bond_trade_extraction", "mysql"),
    ],
)
def test_database_initialization_uses_selected_backend(
    database_url,
    expected_backend,
    monkeypatch,
):
    calls = []
    completed_calls = []
    monkeypatch.setattr(config, "DATABASE_URL", database_url)
    monkeypatch.setattr(storage.db, "init_db", lambda path: calls.append(("sqlite", path)))
    monkeypatch.setattr(
        storage.mysql_db,
        "init_db",
        lambda url: calls.append(("mysql", url)),
    )
    monkeypatch.setattr(
        "bond_trade_extractor.completed_trade_service.initialize_completed_trade_storage",
        lambda url: completed_calls.append(url),
    )

    storage.init_db()

    assert len(calls) == 1
    assert calls[0][0] == expected_backend
    assert completed_calls == ([database_url] if expected_backend == "sqlite" else [])


def _message(message_id):
    return {
        "message_id": message_id,
        "sender": "Synthetic trader",
        "message_text": "Synthetic trade message",
        "timestamp": "2026-10-26T10:00:00",
        "chat_key": "CHAT:storage-test",
        "chat_name": "Synthetic chat",
        "chat_type": "GROUP",
        "direction": "INCOMING",
        "is_own": False,
        "is_media": False,
        "sender_number": "synthetic-number",
    }


def _deal(context_id, message_id):
    return {
        "context_id": context_id,
        "chat_key": "CHAT:storage-test",
        "message_ids": [message_id],
        "message_number_map": {"#1": message_id},
        "evidence": {"status": ["#1"]},
        "status": "PENDING",
        "bond_identity_text": None,
        "isin_text": None,
        "quantity_text": None,
        "normalized_quantity": None,
        "created_at": "2026-10-26T10:00:00+00:00",
    }


def _invalid_identification_result():
    return BondMatchResult(
        status=BondMatchStatus.PRIMARY_ISIN_MATCH,
        identity_level="isin",
        matching_method="primary_isin",
        attempted_methods=("primary_isin",),
        explanation="Synthetic invalid match for rollback testing.",
        matched_reference=None,
        candidate_references=(),
        isin_status=None,
        normalized_isin="US0378331005",
        raw_issuer_text=None,
        normalized_issuer_key=None,
        source_evidence=(),
        isin_source_evidence=(),
    )


@pytest.mark.parametrize(
    ("backend", "database_url"),
    [
        pytest.param("sqlite", None, id="sqlite"),
        pytest.param("mysql", None, id="mysql", marks=pytest.mark.skipif(
            not os.getenv("TEST_MYSQL_URL"),
            reason="TEST_MYSQL_URL is not configured",
        )),
    ],
)
def test_store_fetch_idempotency_and_transactional_rollback(
    backend,
    database_url,
    tmp_path,
    monkeypatch,
):
    if backend == "sqlite":
        database_url = "sqlite:///" + (tmp_path / "storage.sqlite").as_posix()
    else:
        database_url = os.environ["TEST_MYSQL_URL"]
    monkeypatch.setattr(config, "DATABASE_URL", database_url)
    storage.init_db()

    upload_token = uuid.uuid4().hex
    message_id = f"synthetic-{upload_token}"
    message = _message(message_id)
    deal = _deal(f"context-{upload_token}", message_id)
    arguments = {
        "chat_id": f"upload-{upload_token}",
        "parsed_messages": [message],
        "validated_deals": [deal],
        "context_message_maps": {
            deal["context_id"]: {"#1": message_id},
        },
        "source_hash": upload_token,
        "defer_bond_creation": True,
    }

    first = storage.persist_upload(**arguments)
    retry = storage.persist_upload(**arguments)
    assert first["transactions_stored"] == 1
    assert first["messages_stored"] == 1
    assert retry["already_stored"] is True
    assert retry["transactions_stored"] == 0
    result = storage.fetch_database_data()
    stored = [
        transaction
        for transaction in result["transactions"]
        if transaction["source_hash"] == upload_token
    ]
    assert len(stored) == 1
    assert stored[0]["message_ids"] == [message_id]

    rollback_token = uuid.uuid4().hex
    rollback_message_id = f"rollback-{rollback_token}"
    rollback_deal = _deal(f"context-{rollback_token}", rollback_message_id)
    with pytest.raises(ValueError, match="matched result must include"):
        storage.persist_upload(
            chat_id=f"upload-{rollback_token}",
            parsed_messages=[_message(rollback_message_id)],
            validated_deals=[rollback_deal],
            context_message_maps={
                rollback_deal["context_id"]: {"#1": rollback_message_id},
            },
            source_hash=rollback_token,
            defer_bond_creation=True,
            identification_results=[_invalid_identification_result()],
        )

    after_rollback = storage.fetch_database_data()
    assert not any(
        transaction["source_hash"] == rollback_token
        for transaction in after_rollback["transactions"]
    )
    verification_engine = create_engine(database_url)
    try:
        with verification_engine.connect() as connection:
            persisted_message_count = connection.execute(
                text("SELECT COUNT(*) FROM messages WHERE message_id = :message_id"),
                {"message_id": rollback_message_id},
            ).scalar_one()
    finally:
        verification_engine.dispose()
    assert persisted_message_count == 0


def test_alembic_migrations_reach_latest_schema_version(tmp_path):
    database_path = tmp_path / "mysql-baseline.sqlite"
    engine = create_engine("sqlite:///" + database_path.as_posix())
    alembic_config = Config()
    alembic_config.set_main_option(
        "script_location",
        str(Path(__file__).parents[1] / "src" / "bond_trade_extractor" / "migrations"),
    )
    try:
        with engine.connect() as connection:
            alembic_config.attributes["connection"] = connection
            command.upgrade(alembic_config, "head")
        with engine.connect() as connection:
            table_names = set(inspect(connection).get_table_names())
            versions = connection.execute(
                select(schema_version_table.c.version).order_by(
                    schema_version_table.c.version.asc()
                )
            ).scalars().all()
            transaction_columns = {
                column["name"]
                for column in inspect(connection).get_columns("transactions")
            }
    finally:
        engine.dispose()

    assert {
        "messages",
        "bonds",
        "transactions",
        "transaction_messages",
        "identification_audit",
        "completed_bond_trades",
        "schema_version",
    }.issubset(table_names)
    assert versions == [6, 7, mysql_db.SCHEMA_VERSION]
    assert not any(name.startswith("pipeline_") for name in table_names)
    assert {
        "settlement_text",
        "settlement_term",
        "settlement_date",
        "bond_type",
        "issuer_category",
        "classification_source",
        "classification_confidence",
        "classification_status",
        "dealer_side",
        "counterparty",
        "offer_side",
        "beneficial_owner",
        "potential_owner_side",
        "intermediary_role",
        "owner_identification_confidence",
        "owner_identification_status",
    }.issubset(transaction_columns)


def test_legacy_mysql_schema_runs_additive_migrations(monkeypatch):
    class Result:
        @staticmethod
        def scalar_one_or_none():
            return mysql_db.SCHEMA_VERSION

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        @staticmethod
        def execute(_statement):
            return Result()

    class Engine:
        @staticmethod
        def connect():
            return Connection()

    existing_tables = set(mysql_db.metadata.tables)
    existing_tables.discard("completed_bond_trades")
    existing_tables.add("schema_version")
    monkeypatch.setattr(mysql_db, "_engine", lambda _url: Engine())
    monkeypatch.setattr(
        mysql_db,
        "inspect",
        lambda _connection: type(
            "Inspector",
            (),
            {"get_table_names": lambda _self: sorted(existing_tables)},
        )(),
    )
    migration_calls = []
    monkeypatch.setattr(
        mysql_db.command,
        "stamp",
        lambda _config, revision: migration_calls.append(("stamp", revision)),
    )
    monkeypatch.setattr(
        mysql_db.command,
        "upgrade",
        lambda _config, revision: migration_calls.append(("upgrade", revision)),
    )

    mysql_db.init_db("mysql+pymysql://user:password@localhost/bond_trade_extraction")

    assert migration_calls == [
        ("stamp", "0001_mysql_schema_v6"),
        ("upgrade", "head"),
    ]


@pytest.mark.parametrize(
    ("backend", "database_url"),
    [
        pytest.param("sqlite", None, id="sqlite"),
        pytest.param("mysql", None, id="mysql", marks=pytest.mark.skipif(
            not os.getenv("TEST_MYSQL_URL"),
            reason="TEST_MYSQL_URL is not configured",
        )),
    ],
)
def test_fetch_resolves_settlement_date_and_display_across_backends(
    backend,
    database_url,
    tmp_path,
    monkeypatch,
):
    if backend == "sqlite":
        database_url = "sqlite:///" + (tmp_path / "settlement.sqlite").as_posix()
    else:
        database_url = os.environ["TEST_MYSQL_URL"]
    monkeypatch.setattr(config, "DATABASE_URL", database_url)
    storage.init_db()

    token = uuid.uuid4().hex
    message_id = f"settle-msg-{token}"
    message = _message(message_id)
    deal = _deal(f"settle-ctx-{token}", message_id)
    deal["settlement_text"] = "T+1"
    deal["settlement_label"] = "T1"
    deal["settlement_date"] = "2026-10-27"
    deal["bond_type"] = "CORPORATE"
    deal["issuer_category"] = "NBFC"
    deal["classification_source"] = "reference"
    deal["classification_confidence"] = 0.95
    deal["classification_status"] = "CLASSIFIED"
    deal["dealer_side"] = "BUY"
    deal["counterparty"] = "Alpha Capital"
    deal["offer_side"] = "SELL"
    deal["beneficial_owner"] = "CLIENT"
    deal["potential_owner_side"] = "BUY"
    deal["intermediary_role"] = "BROKER"
    deal["owner_identification_confidence"] = 0.9
    deal["owner_identification_status"] = "IDENTIFIED"
    deal["evidence"] = {"status": ["#1"], "settlement_text": ["#1"]}

    storage.persist_upload(
        chat_id=f"upload-{token}",
        parsed_messages=[message],
        validated_deals=[deal],
        context_message_maps={deal["context_id"]: {"#1": message_id}},
        source_hash=token,
        defer_bond_creation=True,
    )

    data = storage.fetch_database_data()
    matching = [tx for tx in data["transactions"] if tx["source_hash"] == token]
    assert len(matching) == 1
    assert matching[0]["settlement_text"] == "T+1"
    assert matching[0]["settlement_term"] == "T1"
    assert matching[0]["settlement_date"] == "2026-10-27"
    assert matching[0]["settlement_display"] == "2026-10-27 (T+1)"
    assert matching[0]["bond_type"] == "CORPORATE"
    assert matching[0]["issuer_category"] == "NBFC"
    assert matching[0]["classification_status"] == "CLASSIFIED"
    assert matching[0]["dealer_side"] == "BUY"
    assert matching[0]["counterparty"] == "Alpha Capital"
    assert matching[0]["beneficial_owner"] == "CLIENT"
    assert matching[0]["owner_identification_status"] == "IDENTIFIED"

    if backend == "mysql":
        cleanup_engine = create_engine(database_url)
        try:
            with cleanup_engine.begin() as connection:
                connection.execute(
                    text("DELETE FROM transaction_messages WHERE transaction_id = :tx_id"),
                    {"tx_id": matching[0]["transaction_id"]},
                )
                connection.execute(
                    text("DELETE FROM transactions WHERE transaction_id = :tx_id"),
                    {"tx_id": matching[0]["transaction_id"]},
                )
                connection.execute(
                    text("DELETE FROM messages WHERE message_id = :msg_id"),
                    {"msg_id": message_id},
                )
        finally:
            cleanup_engine.dispose()


def test_runtime_requires_mysql_outside_test_mode(monkeypatch):
    monkeypatch.delenv("BOND_TRADE_EXTRACTOR_TESTING", raising=False)
    monkeypatch.setattr(config, "DATABASE_URL", "")
    with pytest.raises(ValueError, match="DATABASE_URL is required"):
        storage._configured_url()

    with pytest.raises(ValueError, match="SQLite is only supported in isolated tests"):
        storage._backend("sqlite:///bond_deals.db")

    assert (
        storage._backend("mysql+pymysql://user:password@localhost:3306/bond_deals")
        == "mysql"
    )
