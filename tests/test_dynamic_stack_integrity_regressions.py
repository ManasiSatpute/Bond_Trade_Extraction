from bond_trade_extractor.deal_stack_manager import DealStackManager
from bond_trade_extractor.deal_stack_models import AssignmentDecision
from bond_trade_extractor.pipeline import consolidate_extracted_deals


def test_identical_message_ids_are_isolated_by_chat():
    manager = DealStackManager()

    first = manager.process_message(
        {
            "message_id": "same-id",
            "chat_key": "CHAT:group-a",
            "sender": "A",
            "message_text": "Selling 5Cr Maharashtra SDL 2029 at 7.25",
            "timestamp": "2026-12-16T10:00:00",
        }
    )
    duplicate_first = manager.process_message(
        {
            "message_id": "same-id",
            "chat_key": "CHAT:group-a",
            "sender": "A",
            "message_text": "Selling 5Cr Maharashtra SDL 2029 at 7.25",
            "timestamp": "2026-12-16T10:00:00",
        }
    )
    second = manager.process_message(
        {
            "message_id": "same-id",
            "chat_key": "CHAT:group-b",
            "sender": "B",
            "message_text": "Buying 2Cr GS 2030 at 99",
            "timestamp": "2026-12-16T10:01:00",
        }
    )

    assert duplicate_first is not None
    assert duplicate_first.assigned_stack_id == first.assigned_stack_id
    assert second.assigned_stack_id != first.assigned_stack_id
    assert len(manager.get_all_stacks("CHAT:group-a")) == 1
    assert len(manager.get_all_stacks("CHAT:group-b")) == 1


def test_one_message_with_two_bond_lines_returns_all_assignments():
    manager = DealStackManager()
    result = manager.process_message(
        {
            "message_id": "multi-1",
            "chat_key": "CHAT:multi",
            "sender": "Dealer",
            "message_text": (
                "Maharashtra SDL 2029 5Cr at 7.25\n"
                "GS 2030 2Cr at 99.10"
            ),
            "timestamp": "2026-12-16T10:00:00",
        }
    )

    assert result.original_message_id == "multi-1"
    assert len(result.assignment_results) == 2
    assert len(result.segment_assignments) == 2
    assert set(result.segment_assignments.values()) == {
        item.assigned_stack_id for item in result.assignment_results
    }


def test_partial_deals_with_different_isins_are_never_consolidated():
    deals = [
        {
            "isin_text": "INE000A01010",
            "quantity_text": "5Cr",
            "price": 99.0,
            "status": "PENDING",
            "source_context_id": "shared-context",
        },
        {
            "isin_text": "INE000A01011",
            "quantity_text": "5Cr",
            "price": 99.0,
            "status": "PENDING",
            "source_context_id": "shared-context",
        },
    ]

    assert len(consolidate_extracted_deals(deals)) == 2


def test_manager_state_restore_preserves_chat_scoped_duplicate_protection():
    manager = DealStackManager()
    result = manager.process_message(
        {
            "message_id": "restore-1",
            "chat_key": "CHAT:restore",
            "sender": "Dealer",
            "message_text": "Selling 5Cr SDL 2029 at 7.25",
            "timestamp": "2026-12-16T10:00:00",
        }
    )

    restored = DealStackManager()
    restored.import_state(manager.export_state())
    duplicate = restored.process_message(
        {
            "message_id": "restore-1",
            "chat_key": "CHAT:restore",
            "sender": "Dealer",
            "message_text": "Selling 5Cr SDL 2029 at 7.25",
            "timestamp": "2026-12-16T10:00:00",
        }
    )

    assert duplicate.decision == AssignmentDecision(result.decision)
    assert duplicate.assigned_stack_id == result.assigned_stack_id
