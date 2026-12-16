from datetime import datetime

from bond_trade_extractor.deal_stack_manager import DealStackManager
from bond_trade_extractor.stack_contexts import build_contexts_from_stacks


def _message(index, sender, text):
    timestamp = datetime(2026, 12, 12, 10, index)
    return {
        "message_id": f"message-{index}",
        "chat_key": "CHAT:test",
        "chat_name": "Synthetic",
        "chat_type": "GROUP",
        "sender": sender,
        "message_text": text,
        "dt": timestamp,
        "timestamp": timestamp.isoformat(),
    }


def test_interleaved_chat_builds_separate_stack_contexts():
    messages = [
        _message(0, "Person A", "Looking for 5Cr Maharashtra SDL 8.25% 2029"),
        _message(1, "Person C", "Looking for 2Cr GS 6.65% 2030"),
        _message(2, "Person B", "Maharashtra 8.29 final"),
        _message(3, "Person D", "GS 99.10 take"),
    ]
    contexts, unassigned = build_contexts_from_stacks(messages)
    assert len(contexts) >= 2
    snippets = [context["snippet_text"] for context in contexts]
    assert any("Maharashtra" in snippet for snippet in snippets)
    assert any("GS" in snippet for snippet in snippets)
    assert all(context["stack_id"] for context in contexts)
    assert all(context["message_number_map"] for context in contexts)


def test_unresolved_message_is_not_sent_in_a_snippet():
    messages = [
        _message(0, "Person A", "Selling 5Cr SDL 2028 @ 7.25"),
        _message(1, "Person C", "Buying 2Cr GS 2027 @ 7.25"),
        _message(2, "Unknown Trader", "7.20"),
    ]
    contexts, unassigned = build_contexts_from_stacks(messages)
    unresolved_text = " ".join(
        context["snippet_text"]
        for context in contexts
    )
    assert unassigned
    assert "7.20" not in unresolved_text


def test_split_bond_message_uses_segment_text_per_context():
    message = _message(
        0,
        "Dealer",
        "Reliance INE002A01018 2030 5Cr\nHDFC INE090A01021 2032 3Cr",
    )

    contexts, _ = build_contexts_from_stacks([message])

    assert len(contexts) >= 2
    reliance = next(context for context in contexts if "Reliance" in context["snippet_text"])
    hdfc = next(context for context in contexts if "HDFC" in context["snippet_text"])
    assert "INE090A01021" not in reliance["snippet_text"]
    assert "INE002A01018" not in hdfc["snippet_text"]
    assert reliance["messages"][0]["message_text"] == message["message_text"]


def test_context_carries_stack_negotiation_history_and_conflicts():
    messages = [
        _message(0, "Person A", "Selling 5Cr SDL 2028 at 99.10"),
        _message(1, "Person B", "SDL 2028 counter at 99.20"),
    ]

    contexts, _ = build_contexts_from_stacks(messages)

    context = next(
        context for context in contexts if context["stack_status_hint"] == "PENDING"
    )
    assert context["negotiation_history"]["price_history"]
    assert context["field_evidence"]["price"]


def test_context_restores_prior_upload_messages_from_the_stack():
    manager = DealStackManager()
    opening = _message(0, "Person A", "Selling 5Cr SDL 2028 at 99.10")
    manager.process_message(opening)
    continuation = _message(1, "Person B", "SDL 2028 counter at 99.20")

    contexts, _ = build_contexts_from_stacks([continuation], manager=manager)

    context = next(item for item in contexts if item["stack_id"])
    assert "Selling 5Cr SDL 2028 at 99.10" in context["snippet_text"]
    assert "counter at 99.20" in context["snippet_text"]
    assert opening["message_id"] in context["message_ids"]
    assert continuation["message_id"] in context["message_ids"]


def test_context_preserves_conflicts_without_copying_raw_message_text():
    manager = DealStackManager()
    opening = _message(
        0,
        "Person A",
        "Buyer is Person B, seller is Person A. Selling 5Cr SDL 2028 at 99.10",
    )
    buyer_confirmation = _message(1, "Person B", "I agree to the deal at 99.10")
    seller_confirmation = _message(2, "Person A", "I confirm the deal at 99.10")
    manager.process_message(opening)
    manager.process_message(buyer_confirmation)
    manager.process_message(seller_confirmation)
    follow_up = _message(3, "Person A", "SDL 2028 at 99.30")
    follow_up["reply_to_message_id"] = opening["message_id"]
    manager.process_message(follow_up)

    contexts, _ = build_contexts_from_stacks(
        [opening, buyer_confirmation, seller_confirmation, follow_up],
        manager=manager,
    )

    context = next(item for item in contexts if item["stack_status_hint"] == "CONCLUDED")
    assert context["stack_has_conflicts"]
    assert context["conflicting_terms"]
    assert all("raw_text" not in conflict for conflict in context["conflicting_terms"])
    assert context["conflicting_terms"][0]["incoming_value"] == 99.3


def test_prior_upload_keeps_original_multibond_text_for_review_only():
    manager = DealStackManager()
    original_text = (
        "Reliance INE002A01018 2030 5Cr\n"
        "HDFC INE090A01021 2032 3Cr"
    )
    manager.process_message(_message(0, "Dealer", original_text))
    continuation = _message(1, "Trader B", "Reliance 7.10 YTM")

    contexts, _ = build_contexts_from_stacks([continuation], manager=manager)

    reliance = next(context for context in contexts if "Reliance" in context["snippet_text"])
    assert reliance["messages"][0]["message_text"] == original_text
    assert "INE090A01021" not in reliance["snippet_text"]
