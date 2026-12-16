import asyncio
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from bond_trade_extractor import app, pipeline
from bond_trade_extractor.deal_stack_manager import DealStackManager
from bond_trade_extractor.deal_stack_models import (
    AssignmentDecision,
    StackStatus,
)
from bond_trade_extractor.stack_contexts import build_contexts_from_stacks


def _message(
    message_id,
    chat_key,
    sender,
    text,
    minute,
    *,
    chat_name="Treasury Dealers",
    reply_to=None,
):
    dt = datetime(2026, 12, 16, 10, minute)
    return {
        "message_id": message_id,
        "chat_id": chat_key,
        "chat_key": chat_key,
        "chat_name": chat_name,
        "chat_type": "GROUP",
        "sender": sender,
        "message_text": text,
        "timestamp": dt.isoformat(),
        "dt": dt,
        "replying_to": None,
        "replying_to_id": reply_to,
    }


def _build(manager, messages):
    return build_contexts_from_stacks(messages, manager=manager)


def _mock_usage():
    return {
        "prompt_tokens": 10,
        "completion_tokens": 10,
        "total_tokens": 20,
    }


async def _extract_context(context):
    def llm_response(snippet, context_id=None):
        line_refs = pipeline._numbered_lines(snippet)
        refs = list(line_refs)
        first_ref = refs[0] if refs else "#1"
        identity = context["chat_name"]

        for token in (
            "RELIANCE",
            "NHAI",
            "HDFC",
            "MAHARASHTRA",
            "GS",
            "SDL",
        ):
            if any(token in str(message.get("message_text", "")).upper()
                   for message in context["messages"]):
                identity = token
                break

        deal = {
            "bond_identity_text": identity,
            "isin_text": None,
            "issuer_text": identity,
            "maturity_text": None,
            "coupon_rate": None,
            "quantity_text": "5Cr",
            "price": None,
            "ytm": None,
            "buyer_text": None,
            "seller_text": None,
            "owner_side": "UNKNOWN",
            "status": context["stack_status_hint"],
            "status_evidence": first_ref,
            "evidence": {
                "bond_identity_text": [first_ref],
                "quantity_text": [first_ref],
                "status": [first_ref],
            },
            "prompt_version": "integration-test",
        }

        texts = " ".join(
            str(message.get("message_text", ""))
            for message in context["messages"]
        ).upper()
        if "INE002A01018" in texts:
            deal["isin_text"] = "INE002A01018"
            deal["evidence"]["isin_text"] = [first_ref]
        elif "INE090A01021" in texts:
            deal["isin_text"] = "INE090A01021"
            deal["evidence"]["isin_text"] = [first_ref]

        price_values = [
            float(part)
            for part in []
        ]
        for message in context["messages"]:
            text = str(message.get("message_text", ""))
            if "Clean price" in text:
                import re
                match = re.search(
                    r"Clean price\s*:\s*([0-9]+(?:\.[0-9]+)?)",
                    text,
                    re.I,
                )
                if match:
                    deal["price"] = float(match.group(1))
                    ref = f"#{context['messages'].index(message) + 1}"
                    deal["evidence"]["price"] = [ref]
            if "YTM" in text.upper():
                import re
                match = re.search(r"YTM[^0-9]*([0-9]+(?:\.[0-9]+)?)", text, re.I)
                if match:
                    deal["ytm"] = float(match.group(1))
                    deal["evidence"]["ytm"] = [
                        f"#{context['messages'].index(message) + 1}"
                    ]
            if "final at" in text.lower():
                import re
                match = re.search(r"final at\s*([0-9]+(?:\.[0-9]+)?)", text, re.I)
                if match:
                    deal["price"] = float(match.group(1))
                    deal["evidence"]["price"] = [first_ref]

        return {"deals": [deal], "prompt_version": "integration-test"}, _mock_usage()

    with patch.object(pipeline, "call_llm_extraction", side_effect=llm_response):
        return await app._process_extraction_context(
            context,
            None,
            None,
            None,
        )


def test_two_simultaneous_bond_negotiations_same_group():
    manager = DealStackManager()
    chat = "CHAT:treasury"
    messages = [
        _message("a1", chat, "Dealer A", "Selling 5Cr Reliance bond ISIN INE002A01018, maturity 2030", 0),
        _message("b1", chat, "Dealer B", "Buying 3Cr HDFC bond ISIN INE090A01021, maturity 2032", 1),
        _message("a2", chat, "Dealer C", "Reliance 7.25 YTM for 5Cr", 2),
        _message("b2", chat, "Dealer D", "HDFC clean price 99.25", 3),
    ]

    contexts, unresolved = _build(manager, messages)

    assert len(contexts) >= 2
    assert {ctx["chat_key"] for ctx in contexts} == {chat}
    assert len({ctx["stack_id"] for ctx in contexts}) >= 2


def test_three_interleaved_bond_negotiations():
    manager = DealStackManager()
    chat = "CHAT:interleaved"
    messages = [
        _message("n1", chat, "A", "Buy 2Cr NHAI SDL 2031 ISIN INE906B01019", 0),
        _message("r1", chat, "B", "Sell 5Cr Reliance NCD 2030 ISIN INE002A01018", 1),
        _message("h1", chat, "C", "Buy 3Cr HDFC bond 2032 ISIN INE090A01021", 2),
        _message("n2", chat, "D", "NHAI 7.18 YTM", 3),
        _message("r2", chat, "E", "Reliance final at 98.40", 4),
        _message("h2", chat, "F", "HDFC 99.10 take", 5),
    ]

    contexts, unresolved = _build(manager, messages)
    assert len(contexts) >= 3
    assert len(manager.get_active_stacks(chat) + manager.get_sealed_stacks(chat)) >= 3


def test_multiple_bond_identifiers_in_one_message():
    manager = DealStackManager()
    chat = "CHAT:multiline"
    message = _message(
        "multi-1",
        chat,
        "Dealer",
        "Reliance INE002A01018 2030 5Cr\nHDFC INE090A01021 2032 3Cr",
        0,
    )
    result = manager.process_message(message)

    assert len(result.assignment_results) == 2
    assert len(result.segment_assignments) == 2
    assert all(segment_id != "multi-1" for segment_id in result.segment_assignments)
    contexts, unresolved = _build(manager, [message])
    assert len(contexts) >= 2


def test_identical_message_ids_across_groups_do_not_cross_assign():
    manager = DealStackManager()
    first = manager.process_message(
        _message("same-id", "CHAT:A", "A", "Sell 5Cr Reliance INE002A01018 2030", 0)
    )
    first_duplicate = manager.process_message(
        _message("same-id", "CHAT:A", "A", "Sell 5Cr Reliance INE002A01018 2030", 0)
    )
    second = manager.process_message(
        _message("same-id", "CHAT:B", "B", "Buy 3Cr HDFC INE090A01021 2032", 1)
    )

    assert first_duplicate.assigned_stack_id == first.assigned_stack_id
    assert second.assigned_stack_id != first.assigned_stack_id


def test_ambiguous_price_only_message_is_unresolved_with_multiple_stacks():
    manager = DealStackManager()
    chat = "CHAT:ambiguous"
    manager.process_message(_message("r1", chat, "A", "Sell 5Cr Reliance INE002A01018 2030", 0))
    manager.process_message(_message("h1", chat, "B", "Buy 3Cr HDFC INE090A01021 2032", 1))

    result = manager.process_message(
        _message("level", chat, "Unknown Counterparty", "99.25", 2)
    )
    assert result.decision == AssignmentDecision.UNRESOLVED
    assert result.requires_human_review
    assert len(result.candidate_matches) == 2


def test_explicit_reply_to_assigns_within_the_correct_chat():
    manager = DealStackManager()
    chat = "CHAT:reply"
    first = manager.process_message(
        _message("offer-a", chat, "A", "Sell 5Cr Reliance INE002A01018 2030", 0)
    )
    stack_a = first.assigned_stack_id
    manager.process_message(
        _message("offer-b", chat, "B", "Buy 3Cr HDFC INE090A01021 2032", 1)
    )

    reply = manager.process_message(
        _message("reply-a", chat, "C", "Can do 98.50", 2, reply_to="offer-a")
    )
    assert reply.decision == AssignmentDecision.ASSIGN_EXISTING
    assert reply.assigned_stack_id == stack_a


def test_duplicate_upload_does_not_create_duplicate_stack_or_messages():
    manager = DealStackManager()
    messages = [
        _message("dup-1", "CHAT:upload", "A", "Sell 5Cr Reliance INE002A01018 2030 at 7.25", 0),
        _message("dup-2", "CHAT:upload", "B", "Can do 7.24 done", 1),
    ]

    contexts_1, unresolved_1 = _build(manager, messages)
    stack_count_1 = len(manager.get_all_stacks("CHAT:upload"))
    contexts_2, unresolved_2 = _build(manager, messages)
    stack_count_2 = len(manager.get_all_stacks("CHAT:upload"))

    assert stack_count_2 == stack_count_1
    assert len(contexts_2) == len(contexts_1)
    for stack in manager.get_all_stacks("CHAT:upload"):
        ids = [message.message_id for message in stack.messages]
        assert len(ids) == len(set(ids))


def test_negotiation_continues_across_separate_uploads():
    first_manager = DealStackManager()
    chat = "CHAT:uploads"
    first = first_manager.process_message(
        _message("up1-1", chat, "A", "Sell 5Cr Reliance INE002A01018 2030 at 7.25", 0)
    )
    original_stack_id = first.assigned_stack_id

    restored = DealStackManager()
    restored.import_state(first_manager.export_state())
    second = restored.process_message(
        _message("up2-1", chat, "B", "Counteroffer 5Cr at YTM 7.20", 30)
    )

    assert second.decision == AssignmentDecision.ASSIGN_EXISTING
    assert second.assigned_stack_id == original_stack_id
    stack = restored.get_stack(original_stack_id)
    assert stack is not None
    assert {message.message_id for message in stack.messages} >= {"up1-1", "up2-1"}


def test_different_isins_are_never_merged():
    deals = [
        {
            "isin_text": "INE002A01018",
            "quantity_text": "5Cr",
            "price": 98.4,
            "status": "PENDING",
            "source_context_id": "shared",
            "evidence_message_ids": ["a1"],
        },
        {
            "isin_text": "INE090A01021",
            "quantity_text": "5Cr",
            "price": 98.4,
            "status": "PENDING",
            "source_context_id": "shared",
            "evidence_message_ids": ["b1"],
        },
    ]

    consolidated = pipeline.consolidate_extracted_deals(deals)
    assert len(consolidated) == 2
    assert {deal["isin_text"] for deal in consolidated} == {
        "INE002A01018",
        "INE090A01021",
    }


def test_negotiation_history_is_preserved_for_price_yield_quantity():
    manager = DealStackManager()
    chat = "CHAT:history"
    manager.process_message(
        _message("h1", chat, "A", "Sell 5Cr Reliance INE002A01018 2030 at YTM 7.25", 0)
    )
    result = manager.process_message(
        _message("h2", chat, "B", "Counteroffer 5Cr at YTM 7.20", 1)
    )
    stack = manager.get_stack(result.assigned_stack_id)

    assert stack is not None
    assert len(stack.terms.yield_history) >= 2
    assert {entry["message_id"] for entry in stack.terms.yield_history} >= {"h1", "h2"}
    assert stack.terms.field_evidence.get("yield_value")
    assert all(
        item["message_id"] in {"h1", "h2"}
        for item in stack.terms.detailed_field_evidence.get("yield_value", [])
    )


def test_final_price_and_yield_are_extracted_for_the_correct_deal():
    manager = DealStackManager()
    chat = "CHAT:final"
    messages = [
        _message("f1", chat, "A", "Sell 5Cr Reliance INE002A01018 2030", 0),
        _message("f2", chat, "B", "Counteroffer YTM 7.20", 1),
        _message("f3", chat, "A", "Clean price: 98.40 final", 2),
        _message("f4", chat, "B", "Confirmed YTM 7.18", 3),
    ]
    contexts, unresolved = _build(manager, messages)
    assert contexts

    extracted = []
    async def extract_all():
        for context in contexts:
            result = await _extract_context(context)
            extracted.extend(result["extractions"])

    asyncio.run(extract_all())

    reliance = [
        deal for deal in extracted
        if deal.get("isin_text") == "INE002A01018"
    ]
    assert reliance
    for deal in reliance:
        assert deal["evidence_message_ids"]
        assert set(deal["evidence_message_ids"]).issubset(
            set(deal["message_ids"])
        )
        assert deal["status"] in {"PENDING", "CONCLUDED"}
        assert deal["price"] == 98.40
        assert deal["ytm"] == 7.18


def test_pending_and_concluded_lifecycle_states_are_preserved():
    manager = DealStackManager()
    chat = "CHAT:lifecycle"
    pending = manager.process_message(
        _message("l1", chat, "A", "Sell 5Cr Reliance INE002A01018 2030 at YTM 7.25", 0)
    )
    pending_stack = manager.get_stack(pending.assigned_stack_id)
    assert pending_stack is not None
    assert pending_stack.status == StackStatus.PENDING
    assert pending_stack.stack_state.value == "ACTIVE"

    concluded = manager.process_message(
        _message("l2", chat, "B", "Confirmed, done", 1)
    )
    concluded_stack = manager.get_stack(concluded.assigned_stack_id)
    assert concluded_stack is not None
    assert concluded_stack.status == StackStatus.CONCLUDED
    assert concluded_stack.stack_state.value == "SEALED"
