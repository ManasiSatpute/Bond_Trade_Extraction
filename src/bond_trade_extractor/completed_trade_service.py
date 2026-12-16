"""Validated, idempotent persistence for completed bond trades."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import create_engine, or_, select
from sqlalchemy.engine import Connection, Engine

from . import config, mysql_db
from .bond_classification import classify_bond
from .bond_matching import BondMatchResult, BondMatchStatus
from .bond_reference import canonical_issuer_key
from .normalize import currency_code_from_text, is_valid_isin, normalize_quantity

logger = logging.getLogger(__name__)

_TRADE_NAMESPACE = uuid.UUID("bce915a1-9c2c-4a2d-a4b3-e7a7bced3a0c")
_BOND_TYPES = {
    "SOVEREIGN",
    "STATE_GOVERNMENT",
    "CORPORATE",
    "PSU",
    "MUNICIPAL",
    "TREASURY_BILL",
    "SUPRANATIONAL",
    "EUROBOND",
    "OTHER",
}
_CONFIRMATION_EVIDENCE_RE = re.compile(
    r"\b(?:confirm(?:ed|ing)?|agree(?:d)?|accept(?:ed)?|deal\s+done|"
    r"trade\s+done|closed\s+at|done\s+at)\b|"
    r"\b(?:(?:i|we)(?:'ll|\s+will)?\s+)?take\b[^?;\n]{0,60}\b(?:at|@)\s*\d",
    re.I,
)
_NON_FINAL_CONFIRMATION_RE = re.compile(
    r"\b(?:will|can|could|would|please|if|whether|subject\s+to|indicative|"
    r"interested|availability|available|looking|not)\b",
    re.I,
)


class CompletedTradeExtraction(BaseModel):
    """Strict, normalized values eligible for completed-trade persistence."""

    model_config = ConfigDict(extra="forbid", strict=True)

    instrument_name: str = Field(min_length=1, max_length=255)
    isin: str = Field(min_length=12, max_length=12)
    issuer_name: str = Field(min_length=1, max_length=255)
    bond_type: str = Field(min_length=1, max_length=50)
    buyer_name: str = Field(min_length=1, max_length=255)
    seller_name: str = Field(min_length=1, max_length=255)
    face_value: Decimal = Field(gt=Decimal("0"), max_digits=20, decimal_places=2)
    currency: str = Field(min_length=3, max_length=10)
    coupon_rate: Optional[Decimal] = Field(
        default=None, ge=Decimal("0"), le=Decimal("100"),
        max_digits=10, decimal_places=4,
    )
    maturity_date: date
    clean_price: Optional[Decimal] = Field(
        default=None, gt=Decimal("0"), max_digits=12, decimal_places=6,
    )
    dirty_price: Optional[Decimal] = Field(
        default=None, gt=Decimal("0"), max_digits=12, decimal_places=6,
    )
    ytm: Optional[Decimal] = Field(
        default=None, ge=Decimal("0"), le=Decimal("100"),
        max_digits=10, decimal_places=6,
    )
    trade_date: date
    settlement_date: Optional[date] = None
    trade_status: str = Field(pattern=r"^CONCLUDED$")
    validation_status: str = Field(pattern=r"^VERIFIED$")
    extraction_confidence: Optional[Decimal] = Field(
        default=None, ge=Decimal("0"), le=Decimal("1"),
        max_digits=4, decimal_places=3,
    )


def _engine(database_url: str) -> Tuple[Engine, bool]:
    if not database_url or not str(database_url).strip():
        raise ValueError("DATABASE_URL is required and must use mysql+pymysql://.")
    if database_url.startswith("sqlite:"):
        if os.getenv("BOND_TRADE_EXTRACTOR_TESTING") != "1":
            raise ValueError(
                "SQLite is only supported in isolated tests; configure a "
                "mysql+pymysql:// DATABASE_URL."
            )
        return create_engine(database_url), True
    return mysql_db._engine(database_url), False


def initialize_completed_trade_storage(
    database_url: Optional[str] = None,
) -> None:
    """Create the additive table when needed; never rebuild existing tables."""
    url = database_url or config.DATABASE_URL
    engine, owns_engine = _engine(url)
    try:
        if url.startswith("sqlite:"):
            mysql_db.completed_bond_trades_table.create(
                bind=engine,
                checkfirst=True,
            )
        elif not mysql_db.inspect(engine).has_table("completed_bond_trades"):
            raise RuntimeError(
                "The completed-trade MySQL migration has not been applied."
            )
    finally:
        if owns_engine:
            engine.dispose()


def _parse_date(value: Any) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    try:
        return date.fromisoformat(candidate)
    except ValueError:
        pass
    for fmt in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(candidate, fmt).date()
        except ValueError:
            continue
    return None


def _decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value).replace(",", "").replace("%", "").strip())
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _normalized_face_value(deal: Mapping[str, Any]) -> Tuple[Optional[Decimal], Optional[str]]:
    explicit_value = deal.get("face_value")
    quantity_text = deal.get("quantity_text")
    raw_amount = explicit_value if explicit_value is not None else quantity_text
    currency = deal.get("currency")
    if not isinstance(raw_amount, (str, int, float, Decimal)) or isinstance(raw_amount, bool):
        return None, currency if isinstance(currency, str) else None
    raw_text = str(raw_amount).strip()
    normalized = normalize_quantity(raw_text)
    if normalized is not None:
        amount = normalized.get("normalized_amount")
        if isinstance(amount, dict):
            return None, currency if isinstance(currency, str) else None
        if amount is not None:
            parsed_amount = _decimal(amount)
            if parsed_amount is not None:
                currency = currency or normalized.get("currency")
                return parsed_amount, currency if isinstance(currency, str) else None
    parsed_amount = _decimal(raw_amount)
    return parsed_amount, currency if isinstance(currency, str) else None


def _message_datetime(message: Mapping[str, Any]) -> Optional[datetime]:
    value = message.get("dt") or message.get("timestamp")
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _confirmation_trade_date(
    deal: Mapping[str, Any],
    messages: Sequence[Mapping[str, Any]],
) -> Optional[date]:
    mapped_ids: set[str] = set()
    message_number_map = deal.get("message_number_map")
    evidence = deal.get("evidence")
    if isinstance(message_number_map, Mapping) and isinstance(evidence, Mapping):
        for field in ("status", "status_evidence"):
            citations = evidence.get(field)
            if isinstance(citations, list):
                mapped_ids.update(
                    message_number_map[citation]
                    for citation in citations
                    if isinstance(citation, str) and citation in message_number_map
                )
    for event in deal.get("stack_events", []):
        if not isinstance(event, Mapping):
            continue
        event_type = str(event.get("event_type") or "").upper()
        if "CONFIRM" in event_type or "EXECUT" in event_type:
            message_id = event.get("message_id")
            if isinstance(message_id, str):
                mapped_ids.add(message_id)
    selected = []
    for message in messages:
        if mapped_ids and str(message.get("message_id") or "") not in mapped_ids:
            continue
        text = str(message.get("message_text") or "")
        if not re.search(
            r"\b(?:deal|trade)\s+(?:is\s+)?(?:confirmed|closed|done)\b|"
            r"\b(?:confirmed|closed|done)\s+at\b",
            text,
            re.IGNORECASE,
        ):
            continue
        timestamp = _message_datetime(message)
        if timestamp:
            selected.append(timestamp)
    return max(selected).date() if selected else None


def _field_is_evidenced(
    deal: Mapping[str, Any],
    fields: Iterable[str],
) -> bool:
    confidence = deal.get("field_confidence")
    evidence = deal.get("evidence")
    if not isinstance(confidence, Mapping):
        confidence = {}
    if not isinstance(evidence, Mapping):
        evidence = {}
    for field in fields:
        score = confidence.get(field)
        citations = evidence.get(field)
        if score == 1 or score == 1.0 or (
            isinstance(citations, list) and bool(citations)
        ):
            return True
    return False


def _reference_validation(
    deal: Mapping[str, Any],
    match_result: Optional[BondMatchResult],
    isin: str,
    issuer: str,
    maturity: Optional[date],
    coupon: Optional[Decimal],
) -> List[str]:
    errors: List[str] = []
    if match_result is None:
        return errors
    status = match_result.status
    if status == BondMatchStatus.REFERENCE_UNAVAILABLE:
        return errors
    if status != BondMatchStatus.PRIMARY_ISIN_MATCH or match_result.matched_reference is None:
        return ["ISIN was not verified against the available bond reference master."]

    reference = match_result.matched_reference
    if reference.normalized_isin != isin:
        errors.append("Reference ISIN does not match the extracted ISIN.")
    source = reference.source_values
    reference_issuer = str(source.get("NAME_OF_ISSUER") or "").strip()
    if reference_issuer and canonical_issuer_key(reference_issuer) != canonical_issuer_key(issuer):
        errors.append("Issuer conflicts with the bond reference master.")
    if (
        maturity is not None
        and reference.maturity_date is not None
        and reference.maturity_date != maturity
    ):
        errors.append("Maturity date conflicts with the bond reference master.")
    if coupon is not None:
        reference_coupon = _decimal(source.get("INTEREST_RATE"))
        if reference_coupon is not None and abs(reference_coupon - coupon) > Decimal("0.0001"):
            errors.append("Coupon rate conflicts with the bond reference master.")
    return errors


def prepare_completed_trade(
    deal: Mapping[str, Any],
    parsed_messages: Sequence[Mapping[str, Any]],
    match_result: Optional[BondMatchResult] = None,
) -> Dict[str, Any]:
    """Check strict eligibility and return a typed payload or explicit reasons."""
    reasons: List[str] = []
    rejection = False
    stack_status = str(deal.get("stack_status_hint") or "").upper()
    extraction_status = str(
        deal.get("trade_status") or deal.get("status") or ""
    ).upper()
    if extraction_status == "CANCELLED":
        rejection = True
        reasons.append("The trade is explicitly CANCELLED.")
    elif stack_status != "CONCLUDED" or extraction_status != "CONCLUDED":
        reasons.append("Both the deal stack and extracted trade must be CONCLUDED.")
    if deal.get("is_indicative"):
        reasons.append("An indicative quote cannot be stored as a completed trade.")
    buyer_confirmation_ids = set(deal.get("buyer_confirmation_message_ids") or [])
    seller_confirmation_ids = set(deal.get("seller_confirmation_message_ids") or [])
    source_by_id = {
        str(message.get("message_id")): message
        for message in parsed_messages
        if message.get("message_id")
    }

    def confirmation_ids_are_supported(message_ids: set[Any], party: Any) -> bool:
        normalized_party = " ".join(str(party or "").casefold().split())
        if not normalized_party or not message_ids:
            return False
        for message_id in message_ids:
            message = source_by_id.get(str(message_id))
            if message is None:
                return False
            sender = " ".join(str(message.get("sender") or "").casefold().split())
            text = str(message.get("message_text") or "")
            if (
                sender != normalized_party
                or "?" in text
                or not _CONFIRMATION_EVIDENCE_RE.search(text)
                or _NON_FINAL_CONFIRMATION_RE.search(text)
            ):
                return False
        return True

    if (
        not buyer_confirmation_ids
        or not seller_confirmation_ids
        or not buyer_confirmation_ids.isdisjoint(seller_confirmation_ids)
        or not confirmation_ids_are_supported(
            buyer_confirmation_ids,
            deal.get("buyer_name") or deal.get("buyer_text"),
        )
        or not confirmation_ids_are_supported(
            seller_confirmation_ids,
            deal.get("seller_name") or deal.get("seller_text"),
        )
    ):
        reasons.append(
            "Source-supported confirmation message IDs from distinct buyer and seller are required."
        )
    if not (deal.get("source_stack_id") or deal.get("stack_id")):
        reasons.append("The dynamic deal-stack ID is missing.")

    if deal.get("errors"):
        rejection = True
        reasons.extend(str(error) for error in deal["errors"])
    critical_warnings = {
        "stack_conflicting_terms",
        "invalid_isin",
        "unparsed_maturity_text",
        "yield_out_of_expected_range",
    }
    warnings = set(deal.get("warnings") or [])
    for warning in sorted(critical_warnings & warnings):
        rejection = True
        reasons.append(f"Critical validation warning: {warning}.")

    instrument = deal.get("instrument_name") or deal.get("bond_identity_text")
    issuer = deal.get("issuer_name") or deal.get("issuer_text")
    buyer = deal.get("buyer_name") or deal.get("buyer_text")
    seller = deal.get("seller_name") or deal.get("seller_text")
    isin = str(deal.get("isin") or deal.get("isin_text") or "").strip().upper()
    stack_terms = deal.get("stack_terms")
    if not isinstance(stack_terms, Mapping):
        stack_terms = {}
    bond_type = str(
        deal.get("bond_type") or stack_terms.get("bond_type") or ""
    ).upper()
    maturity = _parse_date(deal.get("maturity_date") or deal.get("maturity_text"))
    confirmed_trade_date = _confirmation_trade_date(deal, parsed_messages)
    extracted_trade_date = _parse_date(deal.get("trade_date"))
    if extracted_trade_date and not _field_is_evidenced(
        deal,
        ("trade_date",),
    ):
        reasons.append("Trade date is not supported by cited extraction evidence.")
    if (
        extracted_trade_date
        and confirmed_trade_date
        and extracted_trade_date != confirmed_trade_date
    ):
        reasons.append("Trade date conflicts with the confirmed-message timestamp.")
    trade_date = confirmed_trade_date or (
        extracted_trade_date
        if _field_is_evidenced(deal, ("trade_date",))
        else None
    )
    face_value, currency = _normalized_face_value(deal)
    currency = currency.strip().upper() if isinstance(currency, str) else None

    required_values = {
        "instrument name": instrument,
        "ISIN": isin,
        "issuer name": issuer,
        "bond type": bond_type if bond_type in _BOND_TYPES else None,
        "buyer": buyer,
        "seller": seller,
        "face value": face_value,
        "currency": currency,
        "maturity date": maturity,
        "trade date": trade_date,
    }
    for label, value in required_values.items():
        if value is None or value == "":
            reasons.append(f"Required {label} is missing or invalid.")

    if isin and not is_valid_isin(isin):
        rejection = True
        reasons.append("ISIN format or check digit is invalid.")
    if currency and not re.fullmatch(r"[A-Z]{3}", currency):
        rejection = True
        reasons.append("Currency must be an explicit three-letter currency code.")
    if buyer and seller and str(buyer).strip().casefold() == str(seller).strip().casefold():
        rejection = True
        reasons.append("Buyer and seller cannot be the same party.")

    deal_message_ids: List[str] = []
    seen_deal_message_ids: set[str] = set()

    def _add_deal_message_id(candidate: Any) -> None:
        if (
            isinstance(candidate, str)
            and candidate
            and candidate not in seen_deal_message_ids
        ):
            seen_deal_message_ids.add(candidate)
            deal_message_ids.append(candidate)

    for key in (
        "message_ids",
        "evidence_message_ids",
        "buyer_confirmation_message_ids",
        "seller_confirmation_message_ids",
    ):
        for candidate in deal.get(key) or []:
            _add_deal_message_id(candidate)
    number_map = deal.get("message_number_map")
    evidence_map = deal.get("evidence")
    if isinstance(number_map, Mapping) and isinstance(evidence_map, Mapping):
        for citations in evidence_map.values():
            if isinstance(citations, list):
                for citation in citations:
                    if isinstance(citation, str):
                        _add_deal_message_id(number_map.get(citation.strip()))

    scoped_messages = [
        source_by_id[message_id]
        for message_id in deal_message_ids
        if message_id in source_by_id
    ]
    if not scoped_messages:
        scoped_messages = parsed_messages

    source_text = "\n".join(
        str(message.get("message_text") or "")
        for message in scoped_messages
    )
    if isin and isin not in source_text.upper():
        reasons.append("ISIN is not present in the supplied source messages.")
    if not _field_is_evidenced(deal, ("buyer_text", "buyer_name")):
        reasons.append("Buyer is not supported by cited extraction evidence.")
    if not _field_is_evidenced(deal, ("seller_text", "seller_name")):
        reasons.append("Seller is not supported by cited extraction evidence.")
    if not _field_is_evidenced(deal, ("quantity_text", "face_value")):
        reasons.append("Face value is not supported by cited extraction evidence.")
    if not _field_is_evidenced(deal, ("currency",)):
        reasons.append("Currency is not supported by cited extraction evidence.")
    if not _field_is_evidenced(deal, ("maturity_text", "maturity_date")):
        reasons.append("Maturity date is not supported by cited extraction evidence.")

    if instrument and str(instrument).casefold() not in source_text.casefold():
        reasons.append("Instrument name is not present in the supplied source messages.")
    if issuer and str(issuer).casefold() not in source_text.casefold():
        reasons.append("Issuer name is not present in the supplied source messages.")
    if buyer and str(buyer).strip().casefold() not in source_text.casefold():
        reasons.append("Buyer name is not present in the supplied source messages.")
    if seller and str(seller).strip().casefold() not in source_text.casefold():
        reasons.append("Seller name is not present in the supplied source messages.")

    if bond_type in _BOND_TYPES:
        classification = classify_bond(
            text=source_text,
            isin=isin or None,
            issuer=str(issuer or ""),
        )
        if classification["bond_type"] != bond_type:
            reasons.append("Bond type is not supported by deterministic source classification.")

    if currency:
        source_currency = currency_code_from_text(source_text)
        if source_currency != currency:
            reasons.append("Currency is not explicitly found in the source messages.")

    coupon = _decimal(deal.get("coupon_rate"))
    clean_price = _decimal(deal.get("clean_price"))
    dirty_price = _decimal(deal.get("dirty_price"))
    if clean_price is None and deal.get("price_type") == "CLEAN":
        clean_price = _decimal(deal.get("price"))
    if dirty_price is None and deal.get("price_type") == "DIRTY":
        dirty_price = _decimal(deal.get("price"))
    ytm = _decimal(deal.get("ytm"))
    for label, raw_value, parsed_value in (
        ("coupon rate", deal.get("coupon_rate"), coupon),
        ("clean price", deal.get("clean_price"), clean_price),
        ("dirty price", deal.get("dirty_price"), dirty_price),
        ("yield to maturity", deal.get("ytm"), ytm),
    ):
        if raw_value not in (None, "") and parsed_value is None:
            reasons.append(f"Provided {label} is not a valid decimal value.")

    reasons.extend(
        _reference_validation(
            deal,
            match_result,
            isin,
            str(issuer or ""),
            maturity,
            coupon,
        )
    )
    if match_result is not None and match_result.status not in {
        BondMatchStatus.PRIMARY_ISIN_MATCH,
        BondMatchStatus.REFERENCE_UNAVAILABLE,
    }:
        rejection = True

    field_confidence = deal.get("field_confidence")
    if not isinstance(field_confidence, Mapping):
        field_confidence = {}
    confidence_fields = (
        "bond_identity_text",
        "isin_text",
        "issuer_text",
        "buyer_text",
        "seller_text",
        "quantity_text",
        "currency",
        "maturity_text",
    )
    confidence = Decimal(str(
        sum(
            1
            for field in confidence_fields
            if field_confidence.get(field) == 1
            or field_confidence.get(field) == 1.0
        ) / len(confidence_fields)
    ))
    if reasons:
        return {
            "eligible": False,
            "validation_status": "REJECTED" if rejection else "PENDING",
            "reasons": list(dict.fromkeys(reasons)),
            "payload": None,
            "extraction_confidence": confidence,
        }

    try:
        payload = CompletedTradeExtraction.model_validate({
            "instrument_name": str(instrument).strip(),
            "isin": isin,
            "issuer_name": str(issuer).strip(),
            "bond_type": bond_type,
            "buyer_name": str(buyer).strip(),
            "seller_name": str(seller).strip(),
            "face_value": face_value,
            "currency": currency,
            "coupon_rate": coupon,
            "maturity_date": maturity,
            "clean_price": clean_price,
            "dirty_price": dirty_price,
            "ytm": ytm,
            "trade_date": trade_date,
            "settlement_date": _parse_date(deal.get("settlement_date")),
            "trade_status": "CONCLUDED",
            "validation_status": "VERIFIED",
            "extraction_confidence": confidence,
        })
    except ValidationError as error:
        return {
            "eligible": False,
            "validation_status": "REJECTED",
            "reasons": [f"Typed trade validation failed: {error.error_count()} field error(s)."],
            "payload": None,
            "extraction_confidence": confidence,
        }
    return {
        "eligible": True,
        "validation_status": "VERIFIED",
        "reasons": [],
        "payload": payload,
        "extraction_confidence": confidence,
    }


def _ids_for_stack(stack_id: str) -> Tuple[int, str]:
    digest = hashlib.sha256(stack_id.encode("utf-8")).digest()
    deal_id = int.from_bytes(digest[:8], "big") & ((1 << 63) - 1)
    trade_id = uuid.uuid5(_TRADE_NAMESPACE, stack_id).hex
    return deal_id, trade_id


def _row_values(
    stack_id: str,
    source_transaction_id: str,
    payload: CompletedTradeExtraction,
) -> Dict[str, Any]:
    deal_id, _ = _ids_for_stack(stack_id)
    values = payload.model_dump()
    values.update({
        "deal_id": deal_id,
        "trade_id": source_transaction_id,
    })
    return values


def _equivalent(existing: Mapping[str, Any], expected: Mapping[str, Any]) -> bool:
    for key, value in expected.items():
        if key in {"deal_id", "trade_id"}:
            continue
        found = existing.get(key)
        if isinstance(value, datetime) and isinstance(found, str):
            try:
                found = datetime.fromisoformat(found)
            except ValueError:
                return False
        if found != value:
            return False
    return True


def _require_source_links(
    connection: Connection,
    source_transaction_id: str,
) -> None:
    from .mysql_db import transaction_messages_table

    count = connection.execute(
        select(transaction_messages_table.c.message_id)
        .where(
            transaction_messages_table.c.transaction_id
            == source_transaction_id
        )
        .limit(1)
    ).first()
    if count is None:
        raise ValueError(
            "Completed trade cannot be inserted without existing transaction-to-message audit links."
        )


def persist_completed_trade(
    stack_id: str,
    source_transaction_id: str,
    payload: CompletedTradeExtraction,
    database_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Insert one verified trade transactionally and make retries idempotent."""
    if not stack_id or not source_transaction_id:
        raise ValueError("A stack ID and source transaction ID are required.")
    if not isinstance(payload, CompletedTradeExtraction):
        raise TypeError("payload must be a validated CompletedTradeExtraction.")
    url = database_url or config.DATABASE_URL
    initialize_completed_trade_storage(url)
    engine, owns_engine = _engine(url)
    values = _row_values(stack_id, source_transaction_id, payload)
    table = mysql_db.completed_bond_trades_table
    lookup = or_(
        table.c.deal_id == values["deal_id"],
        table.c.trade_id == values["trade_id"],
    )
    try:
        with engine.begin() as connection:
            _require_source_links(connection, source_transaction_id)
            existing = connection.execute(
                select(table).where(lookup)
            ).mappings().first()
            if existing is not None:
                if (
                    existing["deal_id"] == values["deal_id"]
                    and _equivalent(existing, values)
                ):
                    return {
                        "inserted": False,
                        "already_present": True,
                        "trade_id": existing["trade_id"],
                    }
                raise ValueError(
                    "A completed trade already exists for this deal with conflicting identity or terms."
                )
            connection.execute(table.insert().values(**values))
        logger.info(
            "Completed trade committed deal_id=%d source_transaction_id=%s",
            values["deal_id"],
            source_transaction_id,
        )
        return {"inserted": True, "already_present": False, "trade_id": values["trade_id"]}
    except Exception:
        logger.exception(
            "Completed trade persistence failed stack_id=%s source_transaction_id=%s",
            stack_id,
            source_transaction_id,
        )
        raise
    finally:
        if owns_engine:
            engine.dispose()


def persist_completed_trades(
    entries: Sequence[Tuple[str, str, CompletedTradeExtraction]],
    database_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist an eligible batch atomically; any write error rolls it all back."""
    if not entries:
        return {"inserted": 0, "already_present": 0, "trade_ids": []}
    url = database_url or config.DATABASE_URL
    initialize_completed_trade_storage(url)
    engine, owns_engine = _engine(url)
    table = mysql_db.completed_bond_trades_table
    inserted = 0
    already_present = 0
    trade_ids: List[str] = []
    try:
        with engine.begin() as connection:
            for stack_id, source_transaction_id, payload in entries:
                if not stack_id or not source_transaction_id:
                    raise ValueError("A stack ID and source transaction ID are required.")
                if not isinstance(payload, CompletedTradeExtraction):
                    raise TypeError("Every payload must be a validated completed trade.")
                _require_source_links(connection, source_transaction_id)
                values = _row_values(stack_id, source_transaction_id, payload)
                existing = connection.execute(
                    select(table).where(
                        or_(
                            table.c.deal_id == values["deal_id"],
                            table.c.trade_id == values["trade_id"],
                        )
                    )
                ).mappings().first()
                if existing is not None:
                    if (
                        existing["deal_id"] == values["deal_id"]
                        and _equivalent(existing, values)
                    ):
                        already_present += 1
                        trade_ids.append(existing["trade_id"])
                        continue
                    raise ValueError(
                        "A completed trade already exists for this deal with conflicting identity or terms."
                    )
                connection.execute(table.insert().values(**values))
                inserted += 1
                trade_ids.append(values["trade_id"])
        logger.info(
            "Completed trade batch committed inserted=%d already_present=%d",
            inserted,
            already_present,
        )
        return {
            "inserted": inserted,
            "already_present": already_present,
            "trade_ids": trade_ids,
        }
    except Exception:
        logger.exception(
            "Completed trade batch failed; all completed-trade inserts rolled back."
        )
        raise
    finally:
        if owns_engine:
            engine.dispose()


def fetch_completed_trades(
    database_url: Optional[str] = None,
    *,
    search: Optional[str] = None,
    trade_date: Optional[date] = None,
    trade_status: Optional[str] = None,
    validation_status: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Read completed trades with parameterized search/filter predicates."""
    url = database_url or config.DATABASE_URL
    initialize_completed_trade_storage(url)
    engine, owns_engine = _engine(url)
    table = mysql_db.completed_bond_trades_table
    statement = select(table).order_by(table.c.trade_date.desc(), table.c.id.desc())
    if search:
        pattern = f"%{search.strip()}%"
        statement = statement.where(or_(
            table.c.isin.like(pattern),
            table.c.instrument_name.like(pattern),
            table.c.buyer_name.like(pattern),
            table.c.seller_name.like(pattern),
        ))
    if trade_date is not None:
        statement = statement.where(table.c.trade_date == trade_date)
    if trade_status:
        statement = statement.where(table.c.trade_status == trade_status)
    if validation_status:
        statement = statement.where(table.c.validation_status == validation_status)
    try:
        with engine.connect() as connection:
            rows = connection.execute(statement).mappings().all()
            return [
                {
                    key: value.isoformat() if isinstance(value, (date, datetime)) else (
                        str(value) if isinstance(value, Decimal) else value
                    )
                    for key, value in row.items()
                }
                for row in rows
            ]
    finally:
        if owns_engine:
            engine.dispose()
