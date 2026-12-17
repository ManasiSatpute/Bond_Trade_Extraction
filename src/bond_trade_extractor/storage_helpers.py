"""Backend-agnostic storage helpers shared across MySQL and test SQLite backends."""

import hashlib
import json
from typing import Any, Dict, List, Optional

from . import config
from .bond_matching import BondMatchResult, BondMatchStatus
from .bond_reference import canonical_issuer_key, normalize_issuer_key
from .isin_utils import IsinStatus, normalize_isin_candidate
from .normalize import is_valid_isin


def _sender_hash(sender_id: Any) -> Optional[str]:
    if sender_id is None or not str(sender_id).strip():
        return None
    salted_sender_id = f"{config.SENDER_HASH_SALT}:{sender_id}".encode("utf-8")
    return hashlib.sha256(salted_sender_id).hexdigest()


def _sender_name_for_storage(message: Dict[str, Any]) -> str:
    sender = str(message.get("sender") or "")
    sender_number = str(message.get("sender_number") or "")
    sender_digits = "".join(character for character in sender if character.isdigit())
    number_digits = "".join(
        character for character in sender_number if character.isdigit()
    )
    return "" if sender_digits and sender_digits == number_digits else sender


def _context_identity(
    deal: Dict[str, Any],
    parsed_messages: List[Dict[str, Any]],
) -> str:
    chat_key = deal.get("chat_key")
    if not isinstance(chat_key, str) or not chat_key:
        raise ValueError("Cannot persist deal without its chat_key")

    message_ids = deal.get("message_ids")
    if not isinstance(message_ids, list) or not message_ids:
        message_number_map = deal.get("message_number_map")
        if isinstance(message_number_map, dict) and message_number_map:
            message_ids = [
                message_id
                for _, message_id in sorted(
                    message_number_map.items(),
                    key=lambda entry: int(entry[0][1:])
                    if isinstance(entry[0], str)
                    and entry[0].startswith("#")
                    and entry[0][1:].isdigit()
                    else float("inf"),
                )
            ]
        else:
            message_indices = deal.get("message_indices")
            if isinstance(message_indices, list):
                message_ids = [
                    parsed_messages[index]["message_id"]
                    for index in message_indices
                    if isinstance(index, int)
                    and 0 <= index < len(parsed_messages)
                    and parsed_messages[index].get("message_id")
                ]

    if not message_ids or not isinstance(message_ids[0], str) or not message_ids[0]:
        raise ValueError("Cannot persist deal without its first context message_id")

    context_key = json.dumps(
        [chat_key, message_ids[0]],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(context_key.encode("utf-8")).hexdigest()


def _deterministic_transaction_id(
    source_hash: Optional[str],
    context_id: str,
    deal_index: int,
) -> str:
    key = json.dumps(
        [source_hash, context_id, deal_index],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _deal_index_for_storage(
    deal: Dict[str, Any],
    stable_context_id: str,
    used_indexes: Dict[str, Any],
) -> int:
    taken = used_indexes.setdefault(stable_context_id, set())
    raw_index = deal.get("deal_index")
    if (
        isinstance(raw_index, int)
        and not isinstance(raw_index, bool)
        and raw_index >= 0
        and raw_index not in taken
    ):
        taken.add(raw_index)
        return raw_index
    candidate = 0
    while candidate in taken:
        candidate += 1
    taken.add(candidate)
    return candidate


def _transaction_ids_for_deals(
    source_hash: Optional[str],
    deals: List[Dict[str, Any]],
    parsed_messages: List[Dict[str, Any]],
) -> List[str]:
    context_deal_indexes: Dict[str, Any] = {}
    transaction_ids = []
    for deal in deals:
        stable_context_id = _context_identity(deal, parsed_messages)
        deal_index = _deal_index_for_storage(
            deal,
            stable_context_id,
            context_deal_indexes,
        )
        transaction_ids.append(
            _deterministic_transaction_id(
                source_hash,
                stable_context_id,
                deal_index,
            )
        )
    return transaction_ids


def _reference_record_payload(record: Any) -> Dict[str, Any]:
    return {
        "normalized_isin": record.normalized_isin,
        "normalized_issuer_key": record.normalized_issuer_key,
        "maturity_date": (
            record.maturity_date.isoformat()
            if record.maturity_date is not None
            else None
        ),
        "source_values": dict(record.source_values),
    }


def _match_evidence_payload(result: BondMatchResult) -> Dict[str, Any]:
    return {
        "reviewer_selected_isin": result.reviewer_selected_isin,
        "source_evidence": [
            dict(vars(evidence)) for evidence in result.source_evidence
        ],
        "isin_source_evidence": [
            dict(vars(evidence)) for evidence in result.isin_source_evidence
        ],
    }


def _link_authorized_by_evidence(
    result: BondMatchResult,
    reference: Any,
) -> bool:
    if result.status == BondMatchStatus.PRIMARY_ISIN_MATCH:
        if result.reviewer_selected_isin:
            return (
                result.matching_method == "reviewer_selected_isin"
                and result.normalized_isin == reference.normalized_isin
                and is_valid_isin(result.normalized_isin or "")
            )
        return (
            result.matching_method == "primary_isin"
            and result.isin_status == IsinStatus.VALID_ISIN
            and result.normalized_isin == reference.normalized_isin
            and bool(result.isin_source_evidence)
            and all(
                evidence.start >= 0
                and evidence.end > evidence.start
                and evidence.end <= len(evidence.source_message_text)
                and evidence.source_message_text[evidence.start:evidence.end]
                == evidence.matched_text
                and normalize_isin_candidate(evidence.matched_text)
                == reference.normalized_isin
                and (
                    (
                        evidence.relationship == "direct_message"
                        and evidence.message_id
                        and evidence.linked_to_message_id is None
                    )
                    or (
                        evidence.relationship == "linked_message"
                        and evidence.linked_to_message_id
                        and bool(evidence.link_evidence)
                    )
                )
                for evidence in result.isin_source_evidence
            )
        )
    if result.status == BondMatchStatus.SECONDARY_ISSUER_MATCH:
        if result.matching_method != "secondary_issuer" or not (
            result.raw_issuer_text and result.raw_issuer_text.strip()
        ):
            return False
        if result.reviewer_edited_secondary:
            return True
        return bool(result.source_evidence) and any(
            evidence.field_name == "issuer"
            and evidence.start >= 0
            and evidence.end > evidence.start
            and evidence.end <= len(evidence.source_message_text)
            and (
                normalize_issuer_key(evidence.source_value)
                == normalize_issuer_key(result.raw_issuer_text)
                or canonical_issuer_key(evidence.source_value)
                == canonical_issuer_key(result.raw_issuer_text)
            )
            and (
                (
                    evidence.linked_to_message_id is None
                    and bool(evidence.message_id)
                    and evidence.link_evidence is None
                )
                or (
                    bool(evidence.linked_to_message_id)
                    and bool(evidence.link_evidence)
                )
            )
            for evidence in result.source_evidence
        )
    return False


def _json_default(value: Any) -> Any:
    if hasattr(value, "value"):
        return value.value
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"Value of type {type(value).__name__} is not JSON serializable.")


def _deal_evidence_payload(deal: Dict[str, Any]) -> Any:
    evidence = deal.get("evidence")
    evidence_payload = evidence if isinstance(evidence, dict) else {}
    metadata_fields = (
        "currency",
        "price_type",
        "spread",
        "action",
        "normalized_quantity",
        "field_confidence",
        "stack_lifecycle_status",
        "stack_terms",
        "field_evidence",
        "negotiation_history",
        "conflicting_terms",
        "unresolved_conflicts",
        "buyer_confirmation_message_ids",
        "seller_confirmation_message_ids",
        "validation_status",
    )
    metadata = {
        field: deal[field]
        for field in metadata_fields
        if deal.get(field) not in (None, {}, [])
    }
    if not metadata:
        return evidence
    return {
        **evidence_payload,
        "__deal_metadata__": metadata,
    }
