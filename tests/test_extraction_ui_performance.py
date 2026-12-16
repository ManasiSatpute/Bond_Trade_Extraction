import asyncio
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from bond_trade_extractor import app, pipeline


def _context(context_id: str, delay: float = 0.0):
    message = {
        "message_id": f"message-{context_id}",
        "chat_key": "CHAT:test",
        "chat_name": "Synthetic Desk",
        "chat_type": "GROUP",
        "sender": "Dealer",
        "message_text": "Selling 5Cr SDL 2029",
        "message_text_original": "Selling 5Cr SDL 2029",
        "timestamp": "2026-12-16T10:00:00",
        "dt": datetime(2026, 12, 16, 10, 0),
    }
    context = {
        "context_id": context_id,
        "chat_key": "CHAT:test",
        "chat_name": "Synthetic Desk",
        "chat_type": "GROUP",
        "message_ids": [message["message_id"]],
        "message_indices": [0],
        "message_number_map": {"#1": message["message_id"]},
        "messages": [message],
        "snippet_text": "Chat: Synthetic Desk\n#1 [10:00:00] Dealer: Selling 5Cr SDL 2029",
        "start": "2026-12-16T10:00:00",
        "stack_id": f"stack-{context_id}",
        "stack_status_hint": "PENDING",
    }
    context["_test_delay"] = delay
    return context


def test_frontend_contains_all_real_processing_stages():
    package_dir = Path(app.__file__).resolve().parent
    html = package_dir.joinpath("static", "index.html").read_text()
    backend = package_dir.joinpath("app.py").read_text()

    for stage in (
        "Message preprocessing",
        "Dynamic deal stacking",
        "Deal context construction",
        "AI extraction",
        "Financial field validation",
        "Deal deduplication",
        "Database persistence",
        "Processing completed",
    ):
        assert (
            stage.lower() in html.lower()
            or stage.lower().replace(" ", "_") in backend.lower()
        )

    assert "context-status" in html
    assert "extractionInProgress" in html


def test_three_contexts_run_concurrently_with_bounded_concurrency():
    contexts = [_context("one", 0.08), _context("two", 0.08), _context("three", 0.08)]
    session = {
        "parsed_messages": [
            message
            for context in contexts
            for message in context["messages"]
        ],
        "parse_report": {},
        "unassigned_messages": [],
    }
    job = {
        "job_id": "job-test",
        "state": "running",
        "contexts_total": 3,
        "contexts_done": 0,
        "contexts_failed": 0,
        "skipped": 0,
        "context_errors": [],
        "started_monotonic": time.monotonic(),
        "cancel_requested": False,
        "processing_stages": app._new_processing_stages(),
        "context_statuses": [
            {
                "context_id": context["context_id"],
                "status": "waiting",
                "started_at": None,
                "duration_seconds": None,
                "error": None,
            }
            for context in contexts
        ],
        "performance": [],
    }

    active = 0
    peak_active = 0

    async def fake_process(context, *args):
        nonlocal active, peak_active
        active += 1
        peak_active = max(peak_active, active)
        await asyncio.sleep(context["_test_delay"])
        active -= 1
        return {
            "extractions": [{
                "deal_index": len(context["context_id"]),
                "context_id": context["context_id"],
                "stack_id": context["stack_id"],
                "status": "PENDING",
                "evidence_message_ids": context["message_ids"],
            }],
            "identification_results": [None],
            "tokens": {
                "prompt_tokens": 100,
                "completion_tokens": 20,
                "total_tokens": 120,
                "reasoning_tokens": 0,
                "attempts": 1,
            },
            "failed": False,
        }

    async def run():
        with (
            patch.object(app, "_process_extraction_context", side_effect=fake_process),
            patch.object(app, "get_bond_reference_index", return_value=None),
            patch.object(pipeline, "get_model_context_length", return_value=100000),
        ):
            await app._run_extraction_job(
                "upload-test",
                session,
                job,
                contexts,
                contexts,
                [],
                0,
            )

    started = time.monotonic()
    asyncio.run(run())
    elapsed = time.monotonic() - started

    assert job["state"] == "done"
    assert peak_active <= app.config.LLM_CONCURRENCY
    assert elapsed < 0.15
    assert job["contexts_done"] == 3
    assert len(session["extractions"]) == 3
    assert {deal["context_id"] for deal in session["extractions"]} == {
        "one",
        "two",
        "three",
    }
    assert all(status["status"] == "extracted" for status in job["context_statuses"])


def test_one_context_failure_keeps_two_successful_results():
    contexts = [_context("one"), _context("two"), _context("three")]
    session = {"parsed_messages": [], "parse_report": {}, "unassigned_messages": []}
    job = {
        "job_id": "job-failure",
        "state": "running",
        "contexts_total": 3,
        "contexts_done": 0,
        "contexts_failed": 0,
        "skipped": 0,
        "context_errors": [],
        "started_monotonic": time.monotonic(),
        "cancel_requested": False,
        "processing_stages": app._new_processing_stages(),
        "context_statuses": [
            {"context_id": c["context_id"], "status": "waiting",
             "started_at": None, "duration_seconds": None, "error": None}
            for c in contexts
        ],
        "performance": [],
    }

    async def fake_process(context, *args):
        if context["context_id"] == "two":
            return {
                "extractions": [],
                "identification_results": [],
                "tokens": {},
                "failed": True,
                "context_error": {
                    "context_id": "two",
                    "error_category": "timeout",
                    "error": "Extraction failed for this context.",
                },
            }
        return {
            "extractions": [{
                "deal_index": 0,
                "context_id": context["context_id"],
                "status": "PENDING",
            }],
            "identification_results": [None],
            "tokens": {"prompt_tokens": 50, "completion_tokens": 10,
                       "total_tokens": 60, "reasoning_tokens": 0},
            "failed": False,
        }

    async def run():
        with (
            patch.object(app, "_process_extraction_context", side_effect=fake_process),
            patch.object(app, "get_bond_reference_index", return_value=None),
            patch.object(pipeline, "get_model_context_length", return_value=100000),
        ):
            await app._run_extraction_job(
                "upload-failure",
                session,
                job,
                contexts,
                contexts,
                [],
                0,
            )

    asyncio.run(run())

    assert job["contexts_failed"] == 1
    assert len(session["extractions"]) == 2
    assert {deal["context_id"] for deal in session["extractions"]} == {"one", "three"}


def test_progress_payload_reports_real_stages_context_status_and_duration():
    upload_id = "progress-test"
    job = {
        "job_id": "job-progress",
        "state": "running",
        "contexts_total": 2,
        "contexts_done": 1,
        "contexts_failed": 1,
        "skipped": 0,
        "context_errors": [{
            "context_id": "failed",
            "error_category": "timeout",
        }],
        "started_monotonic": time.monotonic() - 1.25,
        "cancel_requested": False,
        "processing_stages": app._new_processing_stages(),
        "context_statuses": [
            {"context_id": "success", "status": "extracted",
             "started_at": None, "duration_seconds": 0.4, "error": None},
            {"context_id": "failed", "status": "failed",
             "started_at": None, "duration_seconds": 0.8, "error": "timeout"},
        ],
        "performance": [],
    }
    app._store_upload_session(upload_id, {
        "parsed_messages": [],
        "extraction_job": job,
    })
    try:
        payload = asyncio.run(app.extraction_progress(upload_id))
    finally:
        app.UPLOAD_SESSIONS.pop(upload_id, None)

    assert payload["contexts_done"] == 1
    assert payload["contexts_failed"] == 1
    assert payload["elapsed_seconds"] >= 1.0
    assert len(payload["processing_stages"]) == 8
    assert payload["context_statuses"][0]["status"] == "extracted"
    assert payload["context_statuses"][1]["status"] == "failed"
