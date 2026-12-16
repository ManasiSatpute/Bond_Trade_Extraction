"""Deterministic, source-grounded Indian bond classification helpers."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Optional


SOVEREIGN = "SOVEREIGN"
STATE_GOVERNMENT = "STATE_GOVERNMENT"
CORPORATE = "CORPORATE"
PSU = "PSU"
MUNICIPAL = "MUNICIPAL"
TREASURY_BILL = "TREASURY_BILL"
SUPRANATIONAL = "SUPRANATIONAL"
EUROBOND = "EUROBOND"
OTHER = "OTHER"
UNKNOWN = "UNKNOWN"


def classify_bond(
    text: str = "",
    isin: Optional[str] = None,
    issuer: Optional[str] = None,
    context: Optional[str] = None,
    reference_rows: Optional[Iterable[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Classify a bond without inferring an issuer or instrument from weak cues."""
    haystack = " ".join(
        value for value in (text or "", context or "", issuer or "") if value
    ).casefold()
    isin_upper = (isin or "").strip().upper()

    issuer_category = UNKNOWN
    bond_type = UNKNOWN
    source = "INSUFFICIENT_EVIDENCE"
    confidence = 0.0

    sovereign_issuer = bool(re.search(r"\b(?:goi|government of india|india sovereign)\b", haystack))
    state_match = re.search(
        r"\b(?:sdl|state development loan|maharashtra|gujarat|karnataka|state government|state govt)\b",
        haystack,
    )
    tbill_match = re.search(r"\b(?:t[- ]?bill|t bills?|treasury bills?|91\s*day|182\s*day|364\s*day)\b", haystack)
    municipal_match = re.search(r"\b(?:municipal bond|municipal corporation|municipality|municipal)\b", haystack)
    supranational_match = re.search(r"\b(?:world bank|iadb|adb|ifc|africa development|supranational)\b", haystack)
    eurobond_match = re.search(r"\b(?:eurobond|masala bond|foreign currency bond)\b", haystack)
    psu_match = re.search(
        r"\b(?:psu|pfc|power finance corporation|rec|rural electrification corporation|nhai|nabard)\b",
        haystack,
    )
    ncd_match = re.search(
        r"\b(?:ncd|ncds|corporate bond|debenture|perpetual bond|floating[- ]rate|tax[- ]free bond)\b",
        haystack,
    )

    # Reference data is the strongest non-description source.
    for row in reference_rows or []:
        row_isin = str(row.get("isin") or "").strip().upper()
        if isin_upper and row_isin and isin_upper == row_isin:
            bond_type = str(row.get("bond_type") or row.get("instrument_type") or "").upper() or UNKNOWN
            issuer_category = str(row.get("issuer_category") or row.get("issuer_type") or "").upper() or UNKNOWN
            source = "ISIN_REFERENCE"
            confidence = 0.99
            return {
                "bond_type": bond_type,
                "issuer_category": issuer_category,
                "classification_source": source,
                "classification_confidence": confidence,
                "classification_status": "VALIDATED",
            }

    if tbill_match:
        bond_type, issuer_category = TREASURY_BILL, "CENTRAL_GOVT"
        source, confidence = "INSTRUMENT_KEYWORD", 0.95
    elif state_match:
        bond_type, issuer_category = STATE_GOVERNMENT, "STATE_GOVT"
        source, confidence = "INSTRUMENT_KEYWORD", 0.96
    elif municipal_match:
        bond_type, issuer_category = MUNICIPAL, "MUNICIPAL"
        source, confidence = "INSTRUMENT_KEYWORD", 0.94
    elif supranational_match:
        bond_type, issuer_category = SUPRANATIONAL, "SUPRANATIONAL"
        source, confidence = "ISSUER_KEYWORD", 0.96
    elif eurobond_match:
        bond_type, issuer_category = EUROBOND, "CORPORATE"
        source, confidence = "INSTRUMENT_KEYWORD", 0.94
    elif sovereign_issuer or re.search(
        r"\b(?:goi|g[- ]?sec|government security|government securities)\b",
        haystack,
    ) and re.search(r"\b(?:\d{1,2}(?:\.\d+)?%|20\d{2}|isin)\b", haystack):
        # GS alone is ambiguous; require surrounding GOI/instrument/date/coupon evidence.
        bond_type, issuer_category = SOVEREIGN, "CENTRAL_GOVT"
        source, confidence = "INSTRUMENT_OR_ISSUER", 0.96 if sovereign_issuer else 0.88
    elif psu_match:
        issuer_category = PSU
        bond_type = CORPORATE if ncd_match or re.search(r"\b(?:bond|debenture|debt|ncd)\b", haystack) else PSU
        source, confidence = "ISSUER_KEYWORD", 0.88
    elif ncd_match:
        issuer_category = "CORPORATE"
        bond_type = CORPORATE
        source, confidence = "INSTRUMENT_KEYWORD", 0.92
    elif issuer:
        issuer_category = CORPORATE
        source, confidence = "ISSUER_NAME", 0.55

    status = "VALIDATED" if bond_type != UNKNOWN else "UNKNOWN"
    return {
        "bond_type": bond_type,
        "issuer_category": issuer_category,
        "classification_source": source,
        "classification_confidence": confidence,
        "classification_status": status,
    }


def identify_owner(
    text: str,
    sender: str,
    existing_context: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Identify offer-side and buyer intent without claiming beneficial ownership."""
    raw = text or ""
    context = existing_context or {}
    lower = raw.casefold()

    buyer = context.get("buyer")
    seller = context.get("seller")
    offer_side = context.get("offer_side")
    dealer_side = context.get("dealer_side")

    interested_buyer = bool(re.search(
        r"\b(?:interested|i\s+can\s+take|buying|looking\s+to\s+buy|want\s+to\s+buy|bid|take\s+\d)\b",
        lower,
    ))
    seller_cue = bool(re.search(
        r"\b(?:looking\s+to\s+sell|have\s+\d.*available|available\b|offering|offer|selling|sell)\b",
        lower,
    ))
    client_cue = bool(re.search(r"\b(?:for\s+(?:my|our)\s+client|on\s+behalf\s+of)\b", lower))

    if interested_buyer:
        buyer = sender
        if seller is None:
            seller = offer_side or context.get("seller")
        dealer_side = dealer_side or seller
    if seller_cue:
        offer_side = offer_side or sender
        dealer_side = dealer_side or sender
        if client_cue:
            seller = None
            beneficial_owner = "UNKNOWN"
        else:
            seller = seller or sender
            beneficial_owner = sender

    owner_side = "SELL" if seller_cue or offer_side else ("BUY" if interested_buyer else "UNKNOWN")
    if interested_buyer and seller_cue:
        owner_side = "UNKNOWN"

    if interested_buyer and not buyer:
        buyer = sender

    status = "IDENTIFIED" if offer_side or buyer else "UNKNOWN"
    confidence = 0.9 if (seller_cue or interested_buyer) and sender else 0.0
    return {
        "owner_side": owner_side,
        "seller": seller,
        "buyer": buyer,
        "dealer_side": dealer_side,
        "counterparty": buyer if owner_side == "SELL" else (seller if owner_side == "BUY" else "UNKNOWN"),
        "potential_owner_side": "SELLER" if seller_cue else "UNKNOWN",
        "offer_side": offer_side,
        "beneficial_owner": locals().get("beneficial_owner", context.get("beneficial_owner", "UNKNOWN")),
        "intermediary_role": "possible dealer" if client_cue else ("dealer" if offer_side else "UNKNOWN"),
        "owner_identification_confidence": confidence,
        "owner_identification_status": status,
    }
