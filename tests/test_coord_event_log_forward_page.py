from __future__ import annotations

import json
from pathlib import Path

import pytest

from hapax.spine.coord_event_log import (
    CoordEvent,
    CoordEventLog,
    CoordEventLogError,
    CoordWriter,
    ForwardPage,
)


def _event(event_id: str = "evt-1") -> CoordEvent:
    return CoordEvent(
        event_id=event_id,
        timestamp="2026-05-31T14:05:36Z",
        event_type="sdlc.stage_transition",
        actor="cx-cyan",
        subject="reform-4a-event-log-20260531",
        authority_case="CASE-SDLC-REFORM-001",
        parent_spec=(
            "~/Documents/Personal/30-areas/hapax/coordination-reform-master-design-2026-05-30.md"
        ),
        payload={"from_stage": "S6_IMPLEMENTATION", "to_stage": "S7_RELEASE"},
    )


def _log(tmp_path: Path) -> CoordEventLog:
    return CoordEventLog(
        db_path=tmp_path / "coord" / "ledger.db",
        jsonl_path=tmp_path / "coord" / "ledger.jsonl",
        spool_dir=tmp_path / "coord" / "spool",
    )


def _drain(
    log: CoordEventLog, *, limit: int, fail_open: bool = False, after_sequence: int = 0
) -> tuple[list[CoordEvent], list[ForwardPage]]:
    """Page until the pass provably ends: an empty or proven-exhausted page."""
    events: list[CoordEvent] = []
    pages: list[ForwardPage] = []
    after = after_sequence
    while True:
        page = log.read_forward_page(after_sequence=after, limit=limit, fail_open=fail_open)
        pages.append(page)
        events.extend(page.events)
        if not page.events or page.exhausted:
            return events, pages
        after = page.next_after_sequence


@pytest.mark.parametrize("limit", [7, 30, 1024, 1025])
def test_read_forward_page_sqlite_paging_equals_full_replay(
    tmp_path: Path, limit: int
) -> None:
    log = _log(tmp_path)
    for i in range(1024):
        log.append(_event(f"page-{i}"), writer=CoordWriter.daemon())
    expected = log.replay().events

    events, pages = _drain(log, limit=limit)

    assert events == list(expected)
    assert len(events) == 1024
    # A full page cannot prove exhaustion; every non-final page is full and unproven.
    for page in pages[:-1]:
        assert len(page.events) == limit
        assert page.exhausted is False
        assert page.source == "sqlite"
        assert page.degraded is False
        assert page.errors == ()
    # The pass ends on a proven-exhausted page (short, or empty after a full last page).
    assert pages[-1].exhausted is True
    # Stable ordering: strictly ascending sequences across the whole concatenation.
    sequences = [event.sequence for event in events]
    assert sequences == sorted(sequences)
    assert len(set(sequences)) == len(sequences)
    # Continuation cursor: each page resumes exactly at its last event.
    for page in pages:
        if page.events:
            assert page.next_after_sequence == page.events[-1].sequence
        else:
            assert page.next_after_sequence == page.after_sequence


def test_read_forward_page_sqlite_continuation_from_nonzero_cursor(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for i in range(200):
        log.append(_event(f"cont-{i}"), writer=CoordWriter.daemon())
    expected = log.replay(since_sequence=50).events

    events, pages = _drain(log, limit=7, after_sequence=50)

    assert events == list(expected)
    assert pages[0].after_sequence == 50


def test_read_forward_page_sqlite_materializes_one_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _log(tmp_path)
    for i in range(1024):
        log.append(_event(f"bound-{i}"), writer=CoordWriter.daemon())
    expected = log.replay().events[:100]
    parse, calls = CoordEvent.from_record, []

    def counted(record):
        calls.append(record)
        return parse(record)

    monkeypatch.setattr(CoordEvent, "from_record", counted)
    page = log.read_forward_page(after_sequence=0, limit=100)
    assert len(calls) == 100
    assert page.events == expected


def test_read_forward_page_mirror_materializes_one_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = _log(tmp_path)
    for i in range(1024):
        log.append(_event(f"mbound-{i}"), writer=CoordWriter.daemon())
    expected = log.replay().events[:100]
    log.db_path = tmp_path / "broken.db"
    log.db_path.write_bytes(b"broken sqlite")
    parse, calls = CoordEvent.from_record, []

    def counted(record):
        calls.append(record)
        return parse(record)

    monkeypatch.setattr(CoordEvent, "from_record", counted)
    page = log.read_forward_page(after_sequence=0, limit=100, fail_open=True)
    assert len(calls) == 100
    assert page.events == expected
    assert page.source == "jsonl_mirror"
    assert page.degraded is True


def test_read_forward_page_mirror_paging_equals_full_replay_and_never_claims_exhaustion(
    tmp_path: Path,
) -> None:
    log = _log(tmp_path)
    for i in range(1024):
        log.append(_event(f"mirror-{i}"), writer=CoordWriter.daemon())
    log.db_path = tmp_path / "broken.db"
    log.db_path.write_bytes(b"broken sqlite")
    with log.jsonl_path.open("a") as stream:
        stream.write("not json\n")
    expected = log.replay(fail_open=True).events

    events, pages = _drain(log, limit=17, fail_open=True)

    assert events == list(expected)
    assert len(events) == 1024
    # The mirror is honestly dark: every page reports degradation and its cause,
    # never exhaustion — INCLUDING the final short/empty page.
    for page in pages:
        assert page.source == "jsonl_mirror"
        assert page.degraded is True
        assert page.errors[0].startswith("sqlite_replay_failed")
        assert page.exhausted is False
    assert pages[-1].events == ()
    assert pages[-1].exhausted is False
    assert "line 1025" in pages[-1].errors[1]


def test_read_forward_page_mirror_skips_unsequenced_lines(tmp_path: Path) -> None:
    log = _log(tmp_path)
    for i in range(5):
        log.append(_event(f"noseq-{i}"), writer=CoordWriter.daemon())
    log.db_path = tmp_path / "broken.db"
    log.db_path.write_bytes(b"broken sqlite")
    # A complete record without "sequence": full mirror replay includes it
    # (sequence=None), but the paged path cannot order or continue from it, so
    # it is reported as a malformed line and skipped — a deliberate divergence.
    with log.jsonl_path.open("a") as stream:
        stream.write(json.dumps(_event("unsequenced").to_record()) + "\n")

    events, pages = _drain(log, limit=3, fail_open=True)

    assert [event.event_id for event in events] == [f"noseq-{i}" for i in range(5)]
    assert any("line 6" in error for page in pages for error in page.errors[1:])
    full = log.replay(fail_open=True).events
    assert len(full) == 6
    assert full[-1].sequence is None


@pytest.mark.parametrize("limit", [0, -1])
def test_read_forward_page_rejects_nonpositive_limit(tmp_path: Path, limit: int) -> None:
    log = _log(tmp_path)
    log.append(_event(), writer=CoordWriter.daemon())
    with pytest.raises(ValueError):
        log.read_forward_page(limit=limit)


def test_read_forward_page_missing_db_is_empty_and_proven_exhausted(tmp_path: Path) -> None:
    log = _log(tmp_path)
    page = log.read_forward_page(limit=7)
    assert page.events == ()
    assert page.source == "sqlite"
    assert page.exhausted is True
    assert page.after_sequence == 0
    assert page.next_after_sequence == 0
    assert page.degraded is False
    assert page.errors == ()
    assert not log.db_path.exists()
    # A nonzero cursor stays put on an empty page.
    page = log.read_forward_page(after_sequence=5, limit=7)
    assert page.events == ()
    assert page.next_after_sequence == 5


@pytest.mark.parametrize("fail_open", [False, True])
def test_read_forward_page_corrupt_db(tmp_path: Path, fail_open: bool) -> None:
    log = _log(tmp_path)
    log.append(_event(), writer=CoordWriter.daemon())
    expected = log.replay().events
    log.db_path = tmp_path / "broken.db"
    log.db_path.write_bytes(b"broken sqlite")
    if not fail_open:
        with pytest.raises(CoordEventLogError, match="inspect ledger"):
            log.read_forward_page(limit=7)
    else:
        page = log.read_forward_page(limit=7, fail_open=True)
        assert page.events == expected
        assert page.source == "jsonl_mirror"
        assert page.degraded is True
        assert page.errors[0].startswith("sqlite_replay_failed")
        # A short mirror page is dark, never exhaustion.
        assert page.exhausted is False


def test_read_forward_page_missing_mirror_reports_dark_not_exhausted(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.append(_event(), writer=CoordWriter.daemon())
    log.db_path = tmp_path / "broken.db"
    log.db_path.write_bytes(b"broken sqlite")
    log.jsonl_path.unlink()
    page = log.read_forward_page(limit=7, fail_open=True)
    assert page.events == ()
    assert page.source == "jsonl_mirror"
    assert page.degraded is True
    assert page.exhausted is False
    assert page.errors[0].startswith("sqlite_replay_failed")
    assert page.errors[1].startswith("jsonl_mirror_unavailable")
