"""Canonical extraction schemas shared by the API, pipeline, and database."""

from enum import Enum
from decimal import Decimal
from typing import Dict, List, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DealStatus(str, Enum):
    CONCLUDED = "CONCLUDED"
    CANCELLED = "CANCELLED"
    PENDING = "PENDING"


class ValidationStatus(str, Enum):
    PENDING = "PENDING"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"


class DealExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bond_identity_text: Optional[str] = None
    instrument_name: Optional[str] = None
    isin_text: Optional[str] = None
    isin: Optional[str] = None
    partial_isin_text: Optional[str] = None
    issuer_text: Optional[str] = None
    issuer_name: Optional[str] = None
    maturity_text: Optional[str] = None
    maturity_date: Optional[str] = None
    coupon_rate: Optional[float] = None
    credit_rating: Optional[str] = None
    currency: Optional[str] = None
    quantity_text: Optional[str] = None
    face_value: Optional[Union[Decimal, float, str]] = None
    ytm: Optional[Union[float, str]] = None
    ytm_is_two_way: Optional[bool] = None
    price: Optional[float] = None
    clean_price: Optional[Union[Decimal, float, str]] = None
    dirty_price: Optional[Union[Decimal, float, str]] = None
    trade_date: Optional[str] = None
    settlement_text: Optional[str] = None
    settlement_term: Optional[str] = None
    settlement_date: Optional[str] = None
    settlement_needs_review: Optional[bool] = None
    bond_type: Optional[Literal["SOVEREIGN","STATE_GOVERNMENT","CORPORATE","PSU","MUNICIPAL","TREASURY_BILL","SUPRANATIONAL","EUROBOND","OTHER","UNKNOWN"]] = None
    issuer_category: Optional[str] = None
    classification_source: Optional[str] = None
    classification_confidence: Optional[float] = None
    classification_status: Optional[Literal["VALIDATED","UNKNOWN","PENDING_VALIDATION"]] = None
    owner_side: Optional[Literal["BUY", "SELL", "UNKNOWN"]] = None
    buyer_text: Optional[str] = None
    seller_text: Optional[str] = None
    dealer_side: Optional[str] = None
    counterparty: Optional[str] = None
    offer_side: Optional[str] = None
    beneficial_owner: Optional[str] = None
    potential_owner_side: Optional[str] = None
    intermediary_role: Optional[str] = None
    owner_identification_confidence: Optional[float] = None
    owner_identification_status: Optional[Literal["IDENTIFIED","UNKNOWN","PENDING_VALIDATION"]] = None
    rfq_id: Optional[str] = None
    package_note: Optional[str] = None
    is_indicative: Optional[bool] = Field(
        default=None,
        description=(
            "True for indicative or subject-to-confirmation quotes; false for "
            "explicit firm quotes. Indicative quotes cannot be CONCLUDED."
        ),
    )
    status: Optional[DealStatus] = None
    trade_status: Optional[DealStatus] = None
    status_evidence: Optional[str] = None
    discard_reason: Optional[str] = None
    evidence: Optional[Dict[str, List[str]]] = None
    stack_id: Optional[str] = None
    evidence_message_ids: List[str] = Field(default_factory=list)
    deal_time: Optional[str] = None
    price_type: Optional[Literal["CLEAN", "DIRTY"]] = None
    spread: Optional[float] = None
    action: Optional[
        Literal["BUY", "SELL", "TWO_WAY", "INQUIRY", "AXE"]
    ] = None

    @field_validator("evidence_message_ids", mode="before")
    @classmethod
    def _coerce_none_evidence_message_ids(cls, value):
        return [] if value is None else value

    @field_validator("status", "trade_status", mode="before")
    @classmethod
    def _normalize_status_aliases(cls, value):
        if not isinstance(value, str):
            return value
        normalized = value.strip().upper()
        return {
            "REJECTED": "CANCELLED",
            "CANCELED": "CANCELLED",
            "CANCEL": "CANCELLED",
            "CLOSED": "CONCLUDED",
            "DONE": "CONCLUDED",
            "INITIATED": "PENDING",
            "NEGOTIATING": "PENDING",
            "UNCERTAIN": "PENDING",
        }.get(normalized, normalized)


class ExtractionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    deals: List[DealExtraction] = Field(default_factory=list)
