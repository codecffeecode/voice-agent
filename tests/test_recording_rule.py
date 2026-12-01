from datetime import UTC, datetime, timedelta

from backend.app.compliance.recording import check_recording_disclosure
from backend.app.compliance.types import Line

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def line(seq: int, speaker: str, text: str, start: float, end: float | None = None, kind: str = "speech") -> Line:
    return Line(seq, speaker, text, T0 + timedelta(seconds=start), T0 + timedelta(seconds=end) if end else None, kind)


def test_passes_when_disclosed_inside_window():
    lines = [line(1, "agent", "Hi! Just so you know, this call is being recorded.", 2, 6)]
    out = check_recording_disclosure(lines, T0, 30)
    assert out.passed
    assert out.details["matched_phrase"] == "call is being recorded"
    assert 2 < out.details["said_at_offset_seconds"] < 6


def test_fails_when_disclosed_too_late():
    lines = [
        line(1, "agent", "Hi, how can I help?", 1, 3),
        line(2, "agent", "By the way, this call is being recorded.", 40, 43),
    ]
    out = check_recording_disclosure(lines, T0, 30)
    assert not out.passed
    assert out.offending_line == "By the way, this call is being recorded."


def test_phrase_position_inside_long_line_counts():
    text = "word " * 50 + "this call is being recorded"
    lines = [line(1, "agent", text, 10, 40)]
    out = check_recording_disclosure(lines, T0, 30)
    assert not out.passed
    assert out.details["said_at_offset_seconds"] > 30


def test_customer_saying_phrase_does_not_count():
    lines = [line(1, "user", "Is this call being recorded? I hope the call is being recorded.", 1, 4)]
    out = check_recording_disclosure(lines, T0, 30)
    assert not out.passed
    assert out.details["reason"] == "no disclosure phrase found"


def test_whisper_does_not_count():
    lines = [line(1, "operator", "Tell them this call is being recorded", 1, None, kind="whisper")]
    assert not check_recording_disclosure(lines, T0, 30).passed


def test_unknown_join_time_fails_closed():
    lines = [line(1, "agent", "This call is being recorded.", 1, 2)]
    out = check_recording_disclosure(lines, None, 30)
    assert not out.passed
    assert out.details["reason"] == "customer join time unknown"


def test_punctuation_and_case_are_ignored():
    lines = [line(1, "agent", "THIS CALL... is being, RECORDED!", 1, 3)]
    assert check_recording_disclosure(lines, T0, 30).passed
