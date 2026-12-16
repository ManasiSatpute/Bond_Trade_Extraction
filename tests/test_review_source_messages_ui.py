from pathlib import Path

from bond_trade_extractor import app


def _frontend_files():
    package_dir = Path(app.__file__).resolve().parent
    html = (package_dir / "static" / "index.html").read_text()
    css = (package_dir / "static" / "style.css").read_text()
    return html, css


def test_source_messages_header_has_count_chat_date_and_id_details():
    html, _ = _frontend_files()
    assert "Source Messages" in html
    assert "source-header-title" in html
    assert "source-header-context" in html
    assert "source-id-details" in html
    assert "data-copy-message-id" in html


def test_source_messages_use_real_direction_fields_not_sender_inference():
    html, _ = _frontend_files()
    assert "typeof message.is_own === 'boolean'" in html
    assert "direction === 'OUTGOING'" in html
    assert "direction === 'INCOMING'" in html
    assert "source-message-${direction}" in html


def test_source_messages_render_sender_timestamp_text_and_evidence_badges():
    html, _ = _frontend_files()
    assert "source-sender" in html
    assert "source-bubble-meta" in html
    assert "source-message-text" in html
    assert "source-evidence-badge" in html
    assert "Bond Identity" in html
    assert "Owner Side" in html
    assert "source-evidence-more" in html


def test_evidence_badges_link_to_deal_detail_fields():
    html, _ = _frontend_files()
    assert "data-evidence-field" in html
    assert "highlightEvidenceField(field)" in html
    assert "is-evidence-highlighted" in html


def test_review_panel_displays_field_confidence_and_negotiation_trace():
    html, css = _frontend_files()
    assert "field-confidence" in html
    assert "renderNegotiationTrace" in html
    assert "Conflicting terms need review" in html
    assert "persisted-negotiation-trace" in html
    assert ".negotiation-history-list" in css


def test_source_panel_is_scrollable_responsive_and_not_yellow():
    _, css = _frontend_files()
    assert "position: sticky" in css
    assert "overflow-y: auto" in css
    assert ".source-conversation" in css
    assert "source-bubble" in css
    assert "#e6f4ec" in css
    assert "#f1f5f9" in css
    assert "yellow" not in css.lower()
