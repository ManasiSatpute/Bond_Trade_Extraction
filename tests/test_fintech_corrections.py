from datetime import datetime

from bond_trade_extractor.bond_classification import classify_bond, identify_owner
from bond_trade_extractor.deal_stack_matcher import extract_bond_features
from bond_trade_extractor.normalize import resolve_settlement


def test_goi_classification_and_offer_owner():
    text = "GOI 7.18% GS 2033, ISIN IN0020230069. Have 5 Cr available. Looking to sell."
    classification = classify_bond(text=text)
    owner = identify_owner(text, "Sender One")

    assert classification["bond_type"] == "SOVEREIGN"
    assert owner["seller"] == "Sender One"
    assert owner["buyer"] is None
    assert owner["potential_owner_side"] == "SELLER"


def test_reliance_ncd_is_corporate_not_sovereign():
    result = classify_bond(text="Available 2 Cr of Reliance Industries NCD.")
    assert result["bond_type"] == "CORPORATE"
    assert result["issuer_category"] == "CORPORATE"


def test_maharashtra_sdl_classification():
    result = classify_bond(text="Maharashtra SDL 2034 available.")
    assert result["bond_type"] == "STATE_GOVERNMENT"


def test_unknown_for_generic_inquiry():
    result = classify_bond(text="Anyone interested in bonds?")
    assert result["bond_type"] == "UNKNOWN"
    assert result["classification_status"] == "UNKNOWN"


def test_client_offer_preserves_beneficial_owner_unknown():
    owner = identify_owner("Have 5 Cr available for my client. Looking to sell.", "Dealer One")
    assert owner["offer_side"] == "Dealer One"
    assert owner["beneficial_owner"] == "UNKNOWN"
    assert "dealer" in owner["intermediary_role"]


def test_t_plus_1_uses_trade_date_and_business_day():
    result = resolve_settlement("Settlement T+1", datetime(2026, 12, 16))
    assert result["settlement_term"] == "T+1"
    assert result["settlement_date"] == "2026-12-17"


def test_t_plus_1_skips_weekend():
    result = resolve_settlement("Settlement T+1", datetime(2026, 12, 18))
    assert result["settlement_date"] == "2026-12-21"


def test_interested_sender_is_buyer_in_feature_context():
    features = extract_bond_features({
        "message_id": "m1",
        "sender": "Buyer One",
        "message_text": "Interested. I can take the full 5 Cr.",
        "timestamp": "2026-12-16T10:00:00",
    })
    assert features.owner_side == "BUY"
    assert features.offer_side is None
