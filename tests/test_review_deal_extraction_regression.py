import asyncio
import csv
from pathlib import Path
from unittest.mock import patch

from bond_trade_extractor import app, config, pipeline, storage
from bond_trade_extractor.bond_reference import BondReferenceIndex
from bond_trade_extractor.completed_trade_service import (
    fetch_completed_trades,
    prepare_completed_trade,
)
from bond_trade_extractor.deal_stack_manager import DealStackManager
from bond_trade_extractor.deal_stack_models import StackStatus
from bond_trade_extractor.stack_contexts import build_contexts_from_stacks


def _write_govt_reference_without_target_isin(path: Path) -> BondReferenceIndex:
    columns = (
        "ISIN",
        "NAME_OF_ISSUER",
        "SECURITY_DESCRIPTION",
        "MATURITY_DATE",
        "INTEREST_RATE",
        "CURRENCY",
    )
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        writer.writerow(
            (
                "IN0020230085",
                "GOVERNMENT OF INDIA",
                "GOVERNMENT OF INDIA 7.18% GS 2033",
                "14-Aug-2033",
                "7.180000",
                "INR",
            )
        )
    return BondReferenceIndex.load(path)


def test_review_deal_extraction_isin_evidence_sides_and_pending_status(tmp_path, monkeypatch):
    db_url = "sqlite:///" + (tmp_path / "review_regression.db").as_posix()
    monkeypatch.setattr(config, "DATABASE_URL", db_url)
    storage.init_db()

    ref_index = _write_govt_reference_without_target_isin(tmp_path / "ref.csv")

    raw_chat = (
        "[11/08/26, 10:00:00 AM] Dealer A: GOI 7.18% GS 2033, ISIN IN0020230069, "
        "maturity 14-Aug-2033. Have INR 5 Cr available. Looking to sell @ 7.12% YTM.\n"
        "[11/08/26, 10:01:00 AM] Dealer B: Interested\n"
    )
    parsed_messages, _ = pipeline.parse_raw_chat_content(raw_chat, return_report=True)
    assert len(parsed_messages) == 2

    manager = DealStackManager()
    for message in parsed_messages:
        manager.process_message(message)

    stacks = manager.get_all_stacks()
    assert len(stacks) == 1
    stack = stacks[0]
    assert stack.status == StackStatus.PENDING
    assert stack.terms.isin == "IN0020230069"
    assert stack.terms.seller == "Dealer A"
    assert stack.terms.buyer is None

    contexts, unassigned = build_contexts_from_stacks(parsed_messages, manager)
    assert unassigned == []
    assert len(contexts) == 1
    ctx = contexts[0]

    # Simulate an LLM response that omitted isin_text & evidence citations and
    # mistakenly inferred Dealer B as buyer from bare "Interested".
    simulated_llm_result = {
        "prompt_version": "bond-extraction-v4",
        "deals": [
            {
                "status": "PENDING",
                "bond_identity_text": "GOI 7.18% GS 2033",
                "isin_text": None,
                "issuer_text": "GOI",
                "coupon_rate": 7.18,
                "maturity_text": "14-Aug-2033",
                "quantity_text": "INR 5 Cr",
                "ytm": 7.12,
                "price": None,
                "credit_rating": None,
                "settlement_text": None,
                "owner_side": "SELL",
                "seller_text": "Dealer A",
                "buyer_text": "Dealer B",
                "evidence": {
                    "bond_identity_text": ["#1"],
                    "seller_text": ["#1"],
                    "buyer_text": ["#2"],
                },
            }
        ],
        "tokens": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
    }

    with patch.object(
        pipeline,
        "call_llm_extraction",
        return_value=(simulated_llm_result, simulated_llm_result["tokens"]),
    ):
        processed = asyncio.run(
            app._process_extraction_context(ctx, ref_index, None)
        )

    assert len(processed["extractions"]) == 1
    deal = processed["extractions"][0]
    match_result = processed["identification_results"][0]

    # 1-3. Explicit ISIN extracted, linked to deal, preferred over identified_by_terms
    assert deal["isin_text"] == "IN0020230069"
    assert match_result.normalized_isin == "IN0020230069"
    assert deal["identification"]["normalized_isin"] == "IN0020230069"
    assert deal["identification"]["status"] == "valid_isin_not_found"
    assert deal["identification"]["status"] != "identified_by_terms"

    # 4-5. Seller is Dealer A; Buyer remains NULL (not inferred from "Interested")
    assert deal["seller_text"] == "Dealer A"
    assert deal["buyer_text"] is None

    # 6-9. Financial terms extracted accurately without inventing missing fields
    assert deal["ytm"] == 7.12
    assert deal["coupon_rate"] == 7.18
    assert deal["maturity_date"] == "2033-08-14"
    assert deal["normalized_quantity"]["amount_inr"] == 50_000_000
    assert deal["normalized_quantity"]["currency"] == "INR"

    # 5 & Issue 5: Unsupported fields remain NULL
    assert deal["price"] is None
    assert deal["credit_rating"] is None
    assert deal["settlement_date"] is None
    assert deal["settlement_text"] is None

    # 10. Statuses remain PENDING
    assert deal["status"] == "PENDING"
    assert deal["trade_status"] == "PENDING"
    assert deal["validation_status"] == "PENDING"
    assert deal["settlement_status"] == "PENDING"

    # 11. Incomplete negotiation is not inserted into completed_bond_trades
    completion_eval = prepare_completed_trade(deal, parsed_messages, match_result)
    assert completion_eval["eligible"] is False
    storage.persist_upload(
        chat_id="regression-upload",
        parsed_messages=parsed_messages,
        validated_deals=[deal],
        context_message_maps={ctx["context_id"]: ctx["message_number_map"]},
        source_hash="regression-hash",
        defer_bond_creation=True,
        identification_results=[match_result],
    )
    assert fetch_completed_trades(db_url) == []

    # 12. All extracted values have structured source evidence
    details = deal["field_evidence_details"]
    for field_name, expected_val in (
        ("isin_text", "IN0020230069"),
        ("bond_identity_text", "GOI 7.18% GS 2033"),
        ("coupon_rate", 7.18),
        ("maturity_text", "14-Aug-2033"),
        ("quantity_text", "INR 5 Cr"),
        ("ytm", 7.12),
        ("seller_text", "Dealer A"),
    ):
        assert field_name in deal["evidence"] and deal["evidence"][field_name]
        assert field_name in details and details[field_name]
        entry = details[field_name][0]
        assert entry["value"] == expected_val
        assert entry["message_id"] == parsed_messages[0]["message_id"]
        assert entry["timestamp"] == parsed_messages[0]["timestamp"]
        assert entry["sender"] == "Dealer A"
        assert "IN0020230069" in entry["evidence_text"]
        assert entry["validation_status"] == "VALIDATED"
        assert entry["confidence"] == 1.0

    # Review Deal frontend binds deal.isin_text and field_evidence_details
    index_html = (Path(app.STATIC_DIR) / "index.html").read_text(encoding="utf-8")
    assert "fieldInput('isin_text', 'Optional ISIN', deal.isin_text)" in index_html
    assert "fieldEvidenceDetails" in index_html
