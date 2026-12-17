import hashlib
from pathlib import Path

import pytest
from sqlalchemy import select

from bond_trade_extractor import db, pipeline
from bond_trade_extractor.completed_trade_service import (
    CompletedTradeExtraction,
    fetch_completed_trades,
    persist_completed_trade,
    persist_completed_trades,
    prepare_completed_trade,
)
from bond_trade_extractor.mysql_db import completed_bond_trades_table


FIXTURE = Path(__file__).parents[1] / "testFiles" / "chat_all_fields.txt"


def _database(tmp_path):
    database_path = str(tmp_path / "completed-trades.sqlite")
    db.init_db(database_path)
    return database_path, f"sqlite:///{database_path}"


def _seed_source(database_path, transaction_id, message, include_confirmation=True):
    source_messages = (
        _source_messages(message)
        if include_confirmation
        else [message]
    )
    connection = db.get_db_connection(database_path)
    try:
        for source_message in source_messages:
            connection.execute(
                """
                INSERT INTO messages (
                    message_id, chat_id, sender, message_text, timestamp,
                    is_own, is_media
                ) VALUES (?, ?, ?, ?, ?, 0, 0)
                """,
                (
                    source_message["message_id"],
                    "fixture-chat",
                    source_message["sender"],
                    source_message["message_text"],
                    source_message["timestamp"],
                ),
            )
        connection.execute(
            """
            INSERT INTO transactions (
                transaction_id, created_at, updated_at
            ) VALUES (?, ?, ?)
            """,
            (transaction_id, message["timestamp"], message["timestamp"]),
        )
        connection.executemany(
            "INSERT INTO transaction_messages VALUES (?, ?)",
            [
                (transaction_id, source_message["message_id"])
                for source_message in source_messages
            ],
        )
        connection.commit()
    finally:
        connection.close()


def _source_message(day="2026-12-16T10:00:00"):
    return {
        "message_id": f"source-message-{day[:10]}",
        "sender": "Seller Two",
        "timestamp": day,
        "message_text": (
            "I confirm sale to Buyer One. INR 5 Crore GOI 7.18% GS 2033 "
            "ISIN IN0020230069. Buyer One and Seller Two, maturity 15/01/2033. "
            "Deal confirmed at 7.12%."
        ),
    }


def _source_messages(message):
    day = message["timestamp"][:10]
    return [
        message,
        {
            "message_id": f"buyer-confirmation-{day}",
            "sender": "Buyer One",
            "timestamp": f"{day}T10:01:00",
            "message_text": "I agree to the trade with Seller Two at 7.12%.",
        },
    ]


def _deal(message):
    return {
        "source_stack_id": "stable-stack-1",
        "stack_status_hint": "CONCLUDED",
        "status": "CONCLUDED",
        "is_indicative": False,
        "instrument_name": "GOI 7.18% GS 2033",
        "bond_identity_text": "GOI 7.18% GS 2033",
        "isin": "IN0020230069",
        "isin_text": "IN0020230069",
        "issuer_name": "GOI",
        "issuer_text": "GOI",
        "bond_type": "SOVEREIGN",
        "buyer_name": "Buyer One",
        "buyer_text": "Buyer One",
        "seller_name": "Seller Two",
        "seller_text": "Seller Two",
        "quantity_text": "INR 5 Crore",
        "currency": "INR",
        "coupon_rate": 7.18,
        "maturity_date": "2033-01-15",
        "maturity_text": "15/01/2033",
        "ytm": 7.12,
        "trade_date": None,
        "price_type": None,
        "evidence": {
            "status": ["#1"],
            "buyer_text": ["#1"],
            "seller_text": ["#1"],
            "quantity_text": ["#1"],
            "currency": ["#1"],
            "maturity_text": ["#1"],
        },
        "buyer_confirmation_message_ids": [
            f"buyer-confirmation-{message['timestamp'][:10]}"
        ],
        "seller_confirmation_message_ids": [message["message_id"]],
        "message_number_map": {"#1": message["message_id"]},
        "field_confidence": {
            "bond_identity_text": 1.0,
            "isin_text": 1.0,
            "issuer_text": 1.0,
            "buyer_text": 1.0,
            "seller_text": 1.0,
            "quantity_text": 1.0,
            "currency": 1.0,
            "maturity_text": 1.0,
        },
        "stack_events": [
            {"event_type": "DEAL_CONFIRMED", "message_id": message["message_id"]}
        ],
    }


def _payload(message):
    result = prepare_completed_trade(_deal(message), _source_messages(message))
    assert result["eligible"], result["reasons"]
    return result["payload"]


def _row_count(database_url):
    from sqlalchemy import create_engine

    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            return connection.execute(
                select(completed_bond_trades_table.c.id)
            ).all()
    finally:
        engine.dispose()


def test_fully_concluded_valid_trade_is_inserted(tmp_path):
    database_path, url = _database(tmp_path)
    message = _source_message()
    transaction_id = hashlib.sha256(b"source-transaction").hexdigest()
    _seed_source(database_path, transaction_id, message)

    outcome = prepare_completed_trade(_deal(message), _source_messages(message))
    assert outcome["eligible"]
    assert outcome["validation_status"] == "VERIFIED"
    result = persist_completed_trade(
        "stable-stack-1",
        transaction_id,
        outcome["payload"],
        database_url=url,
    )

    assert result["inserted"]
    rows = fetch_completed_trades(url)
    assert len(rows) == 1
    assert rows[0]["face_value"] == "50000000.00"


def test_incomplete_negotiation_is_not_eligible(tmp_path):
    message = _source_message()
    deal = _deal(message)
    deal["status"] = "PENDING"
    deal["stack_status_hint"] = "PENDING"

    outcome = prepare_completed_trade(deal, [message])
    assert not outcome["eligible"]
    assert outcome["validation_status"] == "PENDING"
    assert any("CONCLUDED" in reason for reason in outcome["reasons"])


@pytest.mark.parametrize("party", ["buyer_name", "seller_name"])
def test_missing_buyer_or_seller_prevents_insertion(party):
    message = _source_message()
    deal = _deal(message)
    deal[party] = None
    deal["buyer_text" if party == "buyer_name" else "seller_text"] = None

    outcome = prepare_completed_trade(deal, [message])
    assert not outcome["eligible"]
    assert any(party.removesuffix("_name") in reason for reason in outcome["reasons"])


def test_invalid_isin_prevents_verification():
    message = _source_message()
    message["message_text"] = message["message_text"].replace(
        "IN0020230069", "IN0020230060"
    )
    deal = _deal(message)
    deal["isin"] = deal["isin_text"] = "IN0020230060"

    outcome = prepare_completed_trade(deal, [message])
    assert not outcome["eligible"]
    assert outcome["validation_status"] == "REJECTED"
    assert any("ISIN" in reason for reason in outcome["reasons"])


def test_missing_optional_prices_do_not_reject_completed_trade(tmp_path):
    database_path, url = _database(tmp_path)
    message = _source_message()
    transaction_id = hashlib.sha256(b"no-prices-transaction").hexdigest()
    _seed_source(database_path, transaction_id, message)

    result = persist_completed_trade(
        "stable-stack-1",
        transaction_id,
        _payload(message),
        database_url=url,
    )
    assert result["inserted"]
    row = fetch_completed_trades(url)[0]
    assert row["clean_price"] is None
    assert row["dirty_price"] is None


def test_duplicate_processing_is_idempotent(tmp_path):
    database_path, url = _database(tmp_path)
    message = _source_message()
    transaction_id = hashlib.sha256(b"duplicate-transaction").hexdigest()
    _seed_source(database_path, transaction_id, message)
    payload = _payload(message)

    first = persist_completed_trade(
        "stable-stack-1", transaction_id, payload, database_url=url
    )
    second = persist_completed_trade(
        "stable-stack-1", transaction_id, payload, database_url=url
    )
    assert first["inserted"]
    assert second["already_present"]
    assert len(_row_count(url)) == 1


def test_same_stack_completed_across_days_creates_one_row(tmp_path):
    database_path, url = _database(tmp_path)
    first_message = _source_message("2026-12-16T10:00:00")
    second_message = _source_message("2026-12-17T10:00:00")
    first_transaction = hashlib.sha256(b"day-one-transaction").hexdigest()
    second_transaction = hashlib.sha256(b"day-two-transaction").hexdigest()
    _seed_source(database_path, first_transaction, first_message)
    _seed_source(database_path, second_transaction, second_message)
    payload = _payload(first_message)

    persist_completed_trade(
        "stable-stack-1", first_transaction, payload, database_url=url
    )
    retry = persist_completed_trade(
        "stable-stack-1", second_transaction, payload, database_url=url
    )
    assert retry["already_present"]
    assert len(_row_count(url)) == 1


def test_batch_database_failure_rolls_back_prior_trade(tmp_path):
    database_path, url = _database(tmp_path)
    message = _source_message()
    transaction_id = hashlib.sha256(b"rollback-transaction").hexdigest()
    _seed_source(database_path, transaction_id, message)
    payload = _payload(message)

    with pytest.raises(ValueError, match="audit links"):
        persist_completed_trades(
            [
                ("stable-stack-1", transaction_id, payload),
                ("stable-stack-2", "missing-source-transaction", payload),
            ],
            database_url=url,
        )
    assert len(_row_count(url)) == 0


def test_concluded_trade_is_not_marked_settled(tmp_path):
    database_path, url = _database(tmp_path)
    message = _source_message()
    transaction_id = hashlib.sha256(b"concluded-transaction").hexdigest()
    _seed_source(database_path, transaction_id, message)

    persist_completed_trade(
        "stable-stack-1",
        transaction_id,
        _payload(message),
        database_url=url,
    )
    assert fetch_completed_trades(url)[0]["trade_status"] == "CONCLUDED"


def test_completed_trade_retains_existing_source_message_links(tmp_path):
    database_path, url = _database(tmp_path)
    message = _source_message()
    transaction_id = hashlib.sha256(b"audit-transaction").hexdigest()
    _seed_source(database_path, transaction_id, message)
    result = persist_completed_trade(
        "stable-stack-1",
        transaction_id,
        _payload(message),
        database_url=url,
    )

    connection = db.get_db_connection(database_path)
    try:
        linked_messages = connection.execute(
            """
            SELECT m.message_id, m.message_text
            FROM completed_bond_trades c
            JOIN transactions t ON t.transaction_id = c.trade_id
            JOIN transaction_messages tm
              ON tm.transaction_id = t.transaction_id
            JOIN messages m ON m.message_id = tm.message_id
            WHERE c.trade_id = ?
            """,
            (result["trade_id"],),
        ).fetchall()
    finally:
        connection.close()
    assert {
        row["message_id"] for row in linked_messages
    } == {
        message["message_id"],
        f"buyer-confirmation-{message['timestamp'][:10]}",
    }


def test_supplied_chat_fixture_can_be_parsed_and_source_linked(tmp_path):
    database_path, url = _database(tmp_path)
    parsed = pipeline.parse_raw_chat_content(
        FIXTURE.read_text(encoding="utf-8"),
        chat_id="completed-trade-fixture",
    )
    assert parsed
    source_messages = parsed[:2]
    outcome = prepare_completed_trade(_deal(source_messages[0]), parsed)
    assert not outcome["eligible"]
    transaction_id = hashlib.sha256(b"fixture-transaction").hexdigest()
    for index, message in enumerate(source_messages):
        message["timestamp"] = message["timestamp"] or "2026-12-16T10:00:00"
        message["message_id"] = f"fixture-message-{index}"
    # Store source trace using the project's existing message/audit relation.
    _seed_source(
        database_path,
        transaction_id,
        source_messages[0],
        include_confirmation=False,
    )
    connection = db.get_db_connection(database_path)
    try:
        for message in source_messages[1:]:
            connection.execute(
                """
                INSERT INTO messages (
                    message_id, chat_id, sender, message_text, timestamp,
                    is_own, is_media
                ) VALUES (?, ?, ?, ?, ?, 0, 0)
                """,
                (
                    message["message_id"],
                    "fixture-chat",
                    message["sender"],
                    message["message_text"],
                    message["timestamp"],
                ),
            )
            connection.execute(
                "INSERT INTO transaction_messages VALUES (?, ?)",
                (transaction_id, message["message_id"]),
            )
        connection.commit()
    finally:
        connection.close()

    connection = db.get_db_connection(database_path)
    try:
        links = connection.execute(
            "SELECT COUNT(*) FROM transaction_messages WHERE transaction_id = ?",
            (transaction_id,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert links == len(source_messages)
    assert fetch_completed_trades(url) == []


def test_prepare_completed_trade_scopes_classification_and_currency_to_deal_messages():
    unrelated_tbill_usd = {
        "message_id": "unrelated-tbill",
        "sender": "Other Desk",
        "timestamp": "2026-12-16T09:00:00",
        "message_text": "91 day T-Bill 1M USD indicative quote",
    }
    seller_msg = {
        "message_id": "corp-seller",
        "sender": "Seller Two",
        "timestamp": "2026-12-16T10:00:00",
        "message_text": (
            "I confirm sale to Buyer One. INR 5 Crore Reliance Industries NCD 8.50% "
            "ISIN INE002A01018. Buyer One and Seller Two, maturity 15/01/2033. "
            "Deal confirmed at 8.40%."
        ),
    }
    buyer_msg = {
        "message_id": "corp-buyer",
        "sender": "Buyer One",
        "timestamp": "2026-12-16T10:01:00",
        "message_text": "I agree to the trade with Seller Two at 8.40%.",
    }
    deal = {
        "source_stack_id": "corp-stack-1",
        "stack_status_hint": "CONCLUDED",
        "status": "CONCLUDED",
        "is_indicative": False,
        "instrument_name": "Reliance Industries NCD",
        "bond_identity_text": "Reliance Industries NCD",
        "isin": "INE002A01018",
        "isin_text": "INE002A01018",
        "issuer_name": "Reliance Industries",
        "issuer_text": "Reliance Industries",
        "bond_type": "CORPORATE",
        "buyer_name": "Buyer One",
        "buyer_text": "Buyer One",
        "seller_name": "Seller Two",
        "seller_text": "Seller Two",
        "quantity_text": "INR 5 Crore",
        "currency": "INR",
        "coupon_rate": 8.50,
        "maturity_date": "2033-01-15",
        "maturity_text": "15/01/2033",
        "ytm": 8.40,
        "trade_date": None,
        "price_type": None,
        "message_ids": ["corp-seller", "corp-buyer"],
        "evidence_message_ids": ["corp-seller", "corp-buyer"],
        "buyer_confirmation_message_ids": ["corp-buyer"],
        "seller_confirmation_message_ids": ["corp-seller"],
        "message_number_map": {"#1": "corp-seller", "#2": "corp-buyer"},
        "evidence": {
            "status": ["#1", "#2"],
            "buyer_text": ["#1"],
            "seller_text": ["#1"],
            "quantity_text": ["#1"],
            "currency": ["#1"],
            "maturity_text": ["#1"],
        },
        "field_confidence": {
            "bond_identity_text": 1.0,
            "isin_text": 1.0,
            "issuer_text": 1.0,
            "buyer_text": 1.0,
            "seller_text": 1.0,
            "quantity_text": 1.0,
            "currency": 1.0,
            "maturity_text": 1.0,
        },
    }

    outcome = prepare_completed_trade(deal, [unrelated_tbill_usd, seller_msg, buyer_msg])
    assert outcome["eligible"], outcome["reasons"]
    assert outcome["payload"].bond_type == "CORPORATE"
    assert outcome["payload"].currency == "INR"
