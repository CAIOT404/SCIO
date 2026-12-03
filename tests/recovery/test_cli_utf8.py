"""I-254: ``python -m recovery`` writes UTF-8 whatever its stdout is. Piped on Windows,
Python's stdout is cp1252, and ``watch --follow`` crashed with UnicodeEncodeError on an arrow
in a repair session's own words."""

from __future__ import annotations

import io
import sys

import pytest

from recovery import cli


def test_recovery_output_is_utf8_even_on_a_cp1252_pipe(monkeypatch: pytest.MonkeyPatch) -> None:
    raw = io.BytesIO()
    piped = io.TextIOWrapper(raw, encoding="cp1252")
    monkeypatch.setattr(sys, "stdout", piped)
    cli.utf8_output()
    print("repair says: root cause → a checkout over leftover edits")
    sys.stdout.flush()
    assert "→".encode() in raw.getvalue()


def test_a_stream_that_cannot_reconfigure_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    class Plain:
        def write(self, text: str) -> int:
            return len(text)

    monkeypatch.setattr(sys, "stdout", Plain())
    monkeypatch.setattr(sys, "stderr", Plain())
    cli.utf8_output()  # no reconfigure attribute: nothing raised
