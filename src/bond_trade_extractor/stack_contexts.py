"""Build validated extraction contexts from deal stacks."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Dict, List, Tuple

from .deal_stack_manager import DealStackManager
from .pipeline import format_context_snippet, has_trade_signal


def build_contexts_from_stacks(
    parsed_messages: List[Dict[str, Any]],
    manager: DealStackManager | None = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    manager = manager or DealStackManager()
    chat_keys: set[str] = set()
    message_lookup: Dict[Tuple[str, str], Dict[str, Any]] = {}
    message_positions = {
        id(message): index for index, message in enumerate(parsed_messages)
    }

    for message in parsed_messages:
        chat_key = str(message.get("chat_key") or "default")
        message_id = str(message.get("message_id") or "")
        if message_id:
            message_lookup.setdefault((chat_key, message_id), message)

    for message_position, message in enumerate(parsed_messages):
        chat_key = message.get("chat_key") or "default"
        chat_keys.add(str(chat_key))
        manager.process_message(
            {
                **message,
                "chat_key": str(chat_key),
                "message_id": message.get("message_id")
                or f"message-{message_position}",
                "sender": message.get("sender") or "SYSTEM",
                "message_text": message.get("message_text") or "",
                "timestamp": (
                    message["dt"].isoformat()
                    if hasattr(message.get("dt"), "isoformat")
                    else str(message.get("timestamp") or "")
                ),
            },
            chat_key=str(chat_key),
        )

    contexts: List[Dict[str, Any]] = []
    for chat_key in sorted(chat_keys):
        manager.snapshot_batch_end(chat_key=chat_key)
        stacks = manager.get_all_stacks(chat_key)
        stacks.sort(
            key=lambda stack: (
                min(
                    (
                        message.timestamp
                        for message in stack.messages
                    ),
                    default=stack.opened_at,
                ),
                stack.stack_id,
            )
        )
        for stack in stacks:
            source_messages_by_id: Dict[str, Dict[str, Any]] = {}
            context_messages_by_id: Dict[str, Dict[str, Any]] = {}
            message_indices: List[int] = []
            for stack_message in stack.messages:
                original_id = stack_message.original_message_id or stack_message.message_id
                parsed = message_lookup.get((chat_key, original_id))
                try:
                    timestamp = datetime.fromisoformat(stack_message.timestamp)
                except (TypeError, ValueError):
                    timestamp = (
                        parsed.get("dt")
                        if parsed is not None and isinstance(parsed.get("dt"), datetime)
                        else datetime.min
                    )
                if parsed is not None:
                    source_message = parsed
                    index = message_positions.get(id(parsed))
                    if index is not None and index not in message_indices:
                        message_indices.append(index)
                else:
                    source_message = {
                        "message_id": original_id,
                        "chat_key": chat_key,
                        "chat_name": stack.chat_name or chat_key,
                        "chat_type": "",
                        "sender": stack_message.sender,
                        "message_text": (
                            stack_message.source_message_text
                            or stack_message.message_text
                        ),
                        "timestamp": stack_message.timestamp,
                        "dt": timestamp,
                        "direction": stack_message.direction,
                        "is_own": stack_message.is_own,
                        "replying_to": stack_message.reply_to_message_id,
                    }
                source_messages_by_id.setdefault(original_id, source_message)
                segment_message = {
                    **source_message,
                    "message_id": original_id,
                    "message_text": stack_message.message_text,
                    "dt": timestamp,
                    "direction": stack_message.direction or source_message.get("direction"),
                    "is_own": (
                        stack_message.is_own
                        if stack_message.is_own is not None
                        else source_message.get("is_own")
                    ),
                }
                existing_segment = context_messages_by_id.get(original_id)
                if existing_segment is None:
                    context_messages_by_id[original_id] = segment_message
                elif stack_message.message_text not in existing_segment["message_text"]:
                    existing_segment["message_text"] += "\n" + stack_message.message_text

            source_messages = sorted(
                source_messages_by_id.values(),
                key=lambda message: (
                    (
                        message["dt"].isoformat()
                        if isinstance(message.get("dt"), datetime)
                        else ""
                    ),
                    str(message.get("message_id") or ""),
                ),
            )
            context_messages = sorted(
                context_messages_by_id.values(),
                key=lambda message: (
                    (
                        message["dt"].isoformat()
                        if isinstance(message.get("dt"), datetime)
                        else ""
                    ),
                    str(message.get("message_id") or ""),
                ),
            )
            if not context_messages:
                continue

            group_name = (
                source_messages[0].get("chat_name")
                or source_messages[0].get("group_name")
                or chat_key
            )
            privacy_map: Dict[str, str] = {}
            snippet_text, message_number_map = format_context_snippet(
                context_messages,
                str(group_name),
                privacy_map,
            )
            message_ids = [
                message.get("message_id")
                for message in source_messages
                if message.get("message_id")
            ]

            def without_raw_text(entries: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
                return [
                    {
                        key: value
                        for key, value in entry.items()
                        if key not in {"raw_text", "message_text"}
                    }
                    for entry in entries
                ]

            terms = stack.terms
            negotiation_history = {
                "price_history": without_raw_text(terms.price_history),
                "yield_history": without_raw_text(terms.yield_history),
                "quantity_history": without_raw_text(terms.quantity_history),
                "spread_history": without_raw_text(terms.spread_history),
                "settlement_history": without_raw_text(terms.settlement_history),
            }
            conflicting_terms = without_raw_text(terms.conflicting_terms)
            unresolved_conflicts = [
                conflict
                for conflict in conflicting_terms
                if not conflict.get("resolved", False)
            ]
            context = {
                "context_id": str(uuid.uuid4()),
                "chat_key": chat_key,
                "chat_name": str(group_name),
                "chat_type": source_messages[0].get("chat_type", ""),
                "message_ids": message_ids,
                "start": context_messages[0]["dt"].isoformat(),
                "end": context_messages[-1]["dt"].isoformat(),
                "reply_linked_count": sum(
                    bool(message.get("replying_to"))
                    for message in source_messages
                ),
                "unresolved_replies": [],
                "group_name": str(group_name),
                "messages": source_messages,
                "source_messages": source_messages,
                "context_messages": context_messages,
                "message_indices": message_indices,
                "snippet_text": snippet_text,
                "privacy_map": privacy_map,
                "message_number_map": message_number_map,
                "relevance_score": sum(
                    1 for message in context_messages if has_trade_signal([message])
                ),
                "stack_id": stack.stack_id,
                "stack_status_hint": stack.status.value,
                "stack_lifecycle_status": stack.internal_lifecycle_status,
                "stack_requires_review": stack.requires_review,
                "stack_has_conflicts": bool(unresolved_conflicts)
                or (terms.has_conflicting_terms and not conflicting_terms),
                "stack_terms": {
                    "isin": terms.isin,
                    "issuer": terms.issuer,
                    "instrument": terms.instrument,
                    "maturity": terms.maturity,
                    "coupon_rate": terms.coupon_rate,
                    "credit_rating": terms.credit_rating,
                    "action": terms.action,
                    "quantity": terms.quantity,
                    "quantity_unit": terms.quantity_unit,
                    "price": terms.price,
                    "yield_value": terms.yield_value,
                    "spread": terms.spread,
                    "settlement_text": terms.settlement_text,
                    "buyer": terms.buyer,
                    "seller": terms.seller,
                    "is_indicative": terms.is_indicative,
                    "buyer_confirmation_message_ids": list(
                        terms.buyer_confirmation_message_ids
                    ),
                    "seller_confirmation_message_ids": list(
                        terms.seller_confirmation_message_ids
                    ),
                    "bond_type": terms.bond_type,
                    "issuer_category": terms.issuer_category,
                    "classification_status": terms.classification_status,
                    "offer_side": terms.offer_side,
                    "beneficial_owner": terms.beneficial_owner,
                },
                "field_evidence": terms.field_evidence,
                "negotiation_history": negotiation_history,
                "conflicting_terms": conflicting_terms,
                "unresolved_conflicts": unresolved_conflicts,
                "stack_events": [
                    {
                        "event_type": event.event_type,
                        "message_id": event.message_id,
                        "evidence": event.evidence,
                    }
                    for event in stack.events
                ],
                "assignment_confidence": stack.matching_confidence,
            }
            contexts.append(context)

    contexts.sort(key=lambda context: (context["start"], context["context_id"]))
    unassigned_messages: List[Dict[str, Any]] = []
    seen_unresolved: set[Tuple[str, str]] = set()
    for chat_key in sorted(chat_keys):
        for unresolved in manager.get_unresolved_messages(chat_key):
            message_id = unresolved.get("message_id")
            unresolved_key = (chat_key, str(message_id or ""))
            if not message_id or unresolved_key in seen_unresolved:
                continue
            seen_unresolved.add(unresolved_key)
            unassigned_messages.append({
                "id": str(message_id),
                "sender": unresolved.get("sender"),
                "time": unresolved.get("timestamp"),
                "text": unresolved.get("message_text"),
                "candidate_stack_ids": [
                    candidate.get("stack_id")
                    for candidate in unresolved.get("candidate_matches", [])
                    if candidate.get("stack_id")
                ],
            })

    unassigned_messages.sort(
        key=lambda item: (str(item.get("time") or ""), str(item["id"]))
    )
    return contexts, unassigned_messages
