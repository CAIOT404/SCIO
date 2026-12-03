"""Issue #191 (the workflow audit's item 6): what a product build records so its handoffs,
verifies, stops and batch merges can be measured.

The owner's acceptance criteria (approved 2026-11-18): "Each cost-ledger line also records its
`started_at`." "One event per verify (feature, ok, failure kind, seconds, suite runs), per stop
(kind, node, feature, reason), per resume (decision) and per batch merge (features, ok,
conflicting files), each with a UTC time and the thread, in an append-only events file per
product workspace." "`scripts/metrics.py` reports from them: the verify failure rate, the
median and p90 handoff latency, the stopped hours per stop kind, and the batch conflict rate."
"A record written before this change still loads; a missing events file reads as no events."

``scio.product.events`` is imported inside each test, so on the code before it existed each
test fails on its own assertion rather than all of them on one collection error.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, get_args

import pytest

from scio.cli import main
from scio.graph.run_context import RunContext
from scio.harness.accounting import CostLedger
from scio.harness.providers.fake import FakeReply
from scio.harness.types import Usage
from scio.state.models import MilestoneFeatureOutput, MilestonePlan, ProductBuildPhase
from tests.graph.test_product_build_fake import _ctx, _harness, _settings
from tests.session_tools_support import load
from tests.unit.test_skipped_feature_tests import _product, _task

PROMPT = "A CLI todo app with tags and JSON export"
BUILD_THREAD = "build-todo_cli-m1"
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
H = timedelta(hours=1)
S = timedelta(seconds=1)


def _iso(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def _events(path: Path) -> list[dict[str, Any]]:
    raw = path.read_bytes()
    assert b"\r\n" not in raw
    return [json.loads(line) for line in raw.decode("utf-8").splitlines()]


def _quiet_ctx(tmp_path: Path, thread: str) -> RunContext:
    """A context on ``tmp_path/product`` with its work directory ``tmp_path/.scio``; its
    model is never called."""
    harness = _harness(_settings(tmp_path), lambda _req: FakeReply(text="{}"))
    return _ctx(tmp_path, harness, thread)


def _git(root: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    return out.stdout.strip()


# ---------- the cost ledger ----------


def test_a_ledger_line_records_its_start_time(tmp_path: Path) -> None:
    """Each line carries ``started_at`` beside ``at``: the call's end minus its latency, as an
    ISO UTC time, so the gap between one call's end and the next one's start can be read."""
    path = tmp_path / "ledger" / "t1.jsonl"
    ledger = CostLedger()
    ledger.persist_to(path)
    entry = ledger.record(
        role="coder",
        model="m",
        provider="fake",
        usage=Usage(input_tokens=1),
        usd=0.1,
        latency_ms=4200,
    )
    [line] = path.read_text(encoding="utf-8").splitlines()
    data = json.loads(line)
    assert {"at", "started_at", "latency_ms"} <= set(data)
    at = datetime.fromisoformat(data["at"].replace("Z", "+00:00"))
    started = datetime.fromisoformat(data["started_at"].replace("Z", "+00:00"))
    assert started.tzinfo is not None and started.utcoffset() == timedelta(0)
    assert at - started == timedelta(milliseconds=4200)
    assert entry.started_at == started and entry.at == at
    [loaded] = CostLedger.load_entries(path)
    assert loaded.started_at == started


# ---------- verify ----------


def test_verify_writes_one_event_per_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A product feature run's verify writes one ``verify`` event per run of the node: the
    step's features, ok, the failure kind, its seconds, the ``run_tests`` calls it made and
    the iteration, with the time and the thread. Task mode (no ``quality_values``) writes
    none. The quality checks are stubbed: they run a coverage tool, which is not the point."""
    import scio.graph.nodes.verify as verify_module

    monkeypatch.setattr(verify_module, "quality", lambda _ctx: "")
    test = "def test_f1():\n    assert True\n"
    ctx, base = _product(tmp_path, {"tests/test_f1.py": test})
    ctx.quality_values = {"coverage_floor": 0}  # what feature_context sets: a feature run
    path = tmp_path / ".scio" / "events.jsonl"

    missing = verify_module.verify(ctx)(_task(ctx, base, "tests/test_f1.py::test_missing"))
    passed = verify_module.verify(ctx)(_task(ctx, base, "tests/test_f1.py"))
    events = _events(path)
    assert [e["kind"] for e in events] == ["verify", "verify"]
    first, second = events
    assert first["thread"] == second["thread"] == ctx.thread_id
    assert first["feature_ids"] == second["feature_ids"] == ["F1"]
    assert (first["ok"], first["failure_kind"]) == (False, "tests")
    assert (second["ok"], second["failure_kind"]) == (True, "none")
    assert first["iteration"] == missing["progress"].iterations
    assert second["iteration"] == passed["progress"].iterations
    for e in events:
        assert e["suite_runs"] == 2  # the feature's one selector, then the whole suite
        assert isinstance(e["seconds"], float) and e["seconds"] > 0
        at = datetime.fromisoformat(e["at"].replace("Z", "+00:00"))
        assert at.utcoffset() == timedelta(0)
    assert set(first) == {
        "at",
        "kind",
        "thread",
        "feature_ids",
        "ok",
        "failure_kind",
        "seconds",
        "suite_runs",
        "iteration",
    }

    ctx.quality_values = None  # task mode
    verify_module.verify(ctx)(_task(ctx, base, "tests/test_f1.py"))
    assert len(_events(path)) == 2


# ---------- stops and resumes ----------


@pytest.fixture
def _offline_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``scio new`` and ``scio build`` on the scripted Fake, in ``tmp_path``."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIO_PROVIDER_OVERRIDE", "fake")
    monkeypatch.setenv("SCIO_FAKE_SCRIPT", "1")
    monkeypatch.setenv("SCIO_CHECKPOINT_DSN", f"sqlite:///{(tmp_path / 'ckpt.sqlite').as_posix()}")
    monkeypatch.setattr("scio.product.pr_ci.CI_WAIT_S", 0.0)
    monkeypatch.setattr("scio.product.pr_ci.CI_POLL_S", 0.0)


@pytest.mark.usefixtures("_offline_cli")
def test_a_paused_build_writes_a_stop_and_its_decision_a_resume(tmp_path: Path) -> None:
    """``scio new`` and ``scio build`` write a ``stop`` (its kind, node, feature and reason)
    when they return paused, and a ``resume`` (the decision) when they resume a paused
    thread, at the command line. A rerun without a decision resumes the waiting thread too,
    and its stop is asked again. The feature runs of that build wrote their verify events in
    the same file: the path a real build takes, not a stand-in."""
    target = str(tmp_path / "product")
    assert main(["new", "--prompt", PROMPT, "--dir", target, "--thread", "new-cli"]) == 0
    assert main(["new", "--thread", "new-cli", "--decision", "answers"]) == 0
    assert main(["new", "--thread", "new-cli", "--decision", "approve"]) == 0
    assert main(["build", "--product", target]) == 0  # M1 to its merge stop
    assert main(["build", "--product", target]) == 0  # a rerun asks again
    long = "stop " + "x" * 200
    assert main(["build", "--product", target, "--decision", long]) == 1

    events = _events(tmp_path / ".scio" / "events.jsonl")
    new = [e for e in events if e["thread"] == "new-cli"]
    assert [(e["kind"], e.get("stop_kind"), e.get("decision")) for e in new] == [
        ("stop", "answers", None),
        ("resume", None, "answers"),
        ("stop", "approval", None),
        ("resume", None, "approve"),
    ]
    build = [e for e in events if e["thread"] == BUILD_THREAD]
    assert [e["kind"] for e in build] == ["stop", "resume", "stop", "resume"]
    stop, rerun, again, answer = build
    assert set(stop) == {"at", "kind", "thread", "stop_kind", "node", "feature", "reason"}
    assert (stop["stop_kind"], stop["node"], stop["feature"]) == ("merge_wait", "merge_wait", None)
    assert stop["reason"].startswith("Milestone M1") and len(stop["reason"]) <= 300
    assert rerun["decision"] is None and again["stop_kind"] == "merge_wait"
    assert answer["decision"] == long[:120]
    assert stop["at"] <= rerun["at"] <= again["at"] <= answer["at"]

    verifies = [e for e in events if e["kind"] == "verify"]
    assert verifies and all(e["thread"].startswith(f"{BUILD_THREAD}-") for e in verifies)
    assert any(e["ok"] for e in verifies)


def test_each_stop_kind_comes_from_the_paused_threads_phase() -> None:
    """A build's interrupt leaves the phase the node before it set: ``feature`` at a feature's
    decision, ``gate`` at the gate's. Every other stop's phase is its own name. Each phase
    named here must still be a build phase, so a renamed one breaks this test."""
    from scio.product.events import stop_of

    expected = {
        "feature": ("feature_decision", "feature"),
        "gate": ("gate_decision", "gate_decision"),
        "questions_wait": ("questions_wait", "questions_wait"),
        "merge_wait": ("merge_wait", "merge_wait"),
        "release_decision": ("release_decision", "release_decision"),
        "release_merge_wait": ("release_merge_wait", "release_merge_wait"),
    }
    assert set(expected) <= set(get_args(ProductBuildPhase))
    assert {phase: stop_of(phase) for phase in expected} == expected
    assert stop_of("approval") == ("approval", "approval")  # scio new's stops: their phase


def test_an_event_that_cannot_be_written_is_logged_once_and_never_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Instrumentation never fails a build: an ``OSError`` is one warning per process."""
    import scio.product.events as events

    monkeypatch.setattr(events, "_warned", False)
    blocked = tmp_path / "events.jsonl"
    blocked.mkdir()  # a directory where the file should be: opening it fails
    with caplog.at_level(logging.WARNING, logger="scio.product.events"):
        events.append_event(blocked, "verify", "t1", ok=True)
        events.append_event(blocked, "verify", "t1", ok=False)
    assert len([r for r in caplog.records if "events not recorded" in r.getMessage()]) == 1
    events.append_event(None, "verify", "t1")  # no path: nothing to record


# ---------- batch merges ----------


def test_a_batch_merge_writes_its_outcome(tmp_path: Path) -> None:
    """``merge_feature`` writes one ``batch_merge`` event per merge it makes: the milestone,
    the feature and attempt, ok, and the conflicting files (none when it merged). A merge it
    already made (its effect record) writes none again."""
    from scio.product.parallel import merge_feature

    repo = tmp_path / "product"
    repo.mkdir()
    (repo / "README.md").write_text("base\n", encoding="utf-8", newline="\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "branch", "milestone/1")
    _git(repo, "checkout", "-q", "-b", "agent/p1")
    (repo / "p1.txt").write_text("p1\n", encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "p1")
    p1 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "agent/p2", "main")
    (repo / "README.md").write_text("p2\n", encoding="utf-8", newline="\n")
    _git(repo, "commit", "-qam", "p2")
    p2 = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")

    ctx = _quiet_ctx(tmp_path, "build-x-m1")
    plan = MilestonePlan(
        number=1,
        title="t",
        branch="milestone/1",
        features=[MilestoneFeatureOutput(id="P1"), MilestoneFeatureOutput(id="P2")],
    )
    assert merge_feature(ctx, plan, "P1", 1, "agent/p1", p1)["ok"] is True
    assert merge_feature(ctx, plan, "P1", 1, "agent/p1", p1)["ok"] is True  # replayed
    # milestone/1 moves on with its own README line, so P2's merge conflicts
    _git(repo, "checkout", "-q", "milestone/1")
    (repo / "README.md").write_text("m1\n", encoding="utf-8", newline="\n")
    _git(repo, "commit", "-qam", "m1")
    assert merge_feature(ctx, plan, "P2", 1, "agent/p2", p2)["ok"] is False

    events = _events(tmp_path / ".scio" / "events.jsonl")
    assert [e["kind"] for e in events] == ["batch_merge", "batch_merge"]
    merged, conflicted = events
    assert merged["thread"] == conflicted["thread"] == "build-x-m1"
    assert (merged["milestone"], merged["feature"], merged["attempt"]) == ("M1", "P1", 1)
    assert merged["ok"] is True and merged["conflict_files"] == []
    assert conflicted["feature"] == "P2" and conflicted["ok"] is False
    assert conflicted["conflict_files"] == ["README.md"]
    assert "conflict in README.md" in conflicted["how"]
    ctx.close()


# ---------- scripts/metrics.py ----------


def _write_lines(path: Path, lines: list[dict[str, Any]], tail: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(line) + "\n" for line in lines) + tail
    path.write_text(text, encoding="utf-8", newline="\n")


def _ledger_line(at: datetime, latency_s: float | None) -> dict[str, Any]:
    line: dict[str, Any] = {
        "at": _iso(at),
        "role": "coder",
        "model": "m",
        "provider": "fake",
        "usage": {"input_tokens": 1},
        "usd": 0.1,
        "latency_ms": int((latency_s or 0) * 1000),
    }
    if latency_s is not None:
        line["started_at"] = _iso(at - latency_s * S)
    return line


@pytest.fixture
def _no_supervisor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The supervisor's store is this test's own (absent), never the machine's."""
    monkeypatch.setenv("SCIO_RECOVERY_HOME", str(tmp_path / "recovery"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "machine"))


@pytest.mark.usefixtures("_no_supervisor")
def test_metrics_reports_verify_failures_handoff_latency_stops_and_conflicts(
    tmp_path: Path,
) -> None:
    """From a hand-written events file and ledger: the verify failure rate, the median and
    p90 handoff latency within a thread, the stopped hours per stop kind (a stop to its
    thread's next resume, a stop asked again folded into the open one, an unpaired one to
    now), and the batch conflict rate, in the JSON and in the printed graphcalc line."""
    metrics = load("metrics")
    window = metrics.Window(NOW - 7 * 24 * H, NOW)
    root = tmp_path / "run"
    t0 = NOW - 10 * H

    def ev(at: datetime, kind: str, thread: str, **fields: Any) -> dict[str, Any]:
        return {"at": _iso(at), "kind": kind, "thread": thread, **fields}

    events = [
        ev(t0, "verify", "f1", ok=False, failure_kind="tests", seconds=30.0, suite_runs=2),
        ev(t0, "verify", "f1", ok=False, failure_kind="lint_only", seconds=20.0, suite_runs=2),
        ev(t0, "verify", "f2", ok=True, failure_kind="none", seconds=10.0, suite_runs=2),
        ev(NOW - 9 * 24 * H, "verify", "f0", ok=False, failure_kind="tests"),  # before
        ev(t0, "stop", "b1", stop_kind="merge_wait", node="merge_wait"),
        ev(t0 + 1 * H, "stop", "b1", stop_kind="merge_wait", node="merge_wait"),  # asked again
        ev(t0 + 2 * H, "stop", "b2", stop_kind="feature_decision", node="feature", feature="P3"),
        ev(t0 + 2.5 * H, "resume", "b2", decision="retry"),
        ev(t0 + 3 * H, "resume", "b1", decision="merged"),
        ev(t0 + 4 * H, "resume", "b9", decision="merged"),  # no stop open: ignored
        ev(NOW - 1 * H, "stop", "b3", stop_kind="gate_decision", node="gate_decision"),
        ev(window.since - 2 * H, "stop", "b4", stop_kind="questions_wait", node="questions_wait"),
        ev(window.since + 1 * H, "resume", "b4", decision=None),
        ev(t0, "batch_merge", "b1", feature="P1", ok=True, conflict_files=[]),
        ev(t0, "batch_merge", "b1", feature="P2", ok=False, conflict_files=["README.md"]),
        ev(t0, "batch_merge", "b1", feature="P4", ok=False, conflict_files=[]),  # red suite
    ]
    torn = '{"at": "2026-11-20T11:00:00Z", "kind": "verify", "ok": fa'
    _write_lines(root / ".scio" / "events.jsonl", events, tail="not json\n" + torn)
    _write_lines(
        root / ".scio" / "ledger" / "f1.jsonl",
        [_ledger_line(t0, None), _ledger_line(t0 + 20 * S, 10), _ledger_line(t0 + 60 * S, 10)],
    )
    _write_lines(
        root / ".scio" / "ledger" / "f2.jsonl",
        [_ledger_line(t0, 1), _ledger_line(t0 + 8 * S, 3)],
    )

    out = metrics.graphcalc_numbers(root, window)
    assert out["verify_runs"] == 3 and out["verify_failed"] == 2
    assert out["verify_failure_rate"] == pytest.approx(2 / 3)
    assert out["verify_failed_by_kind"] == {"lint_only": 1, "tests": 1}
    # f1: 10 s after its first line (which has no started_at), 30 s after its second; f2: 5 s
    assert out["handoff_seconds"] == {"n": 3, "median": 10.0, "p90": 30.0}
    assert out["ledger_lines_without_start"] == 1
    assert out["stopped_hours_by_kind"] == {
        "merge_wait": pytest.approx(3.0),
        "questions_wait": pytest.approx(1.0),
        "gate_decision": pytest.approx(1.0),
        "feature_decision": pytest.approx(0.5),
    }
    assert out["stops_by_kind"] == {
        "feature_decision": 1,
        "gate_decision": 1,
        "merge_wait": 1,
        "questions_wait": 1,
    }
    assert out["stopped_now_kinds"] == ["gate_decision"]
    assert out["batch_merges"] == 3 and out["batch_conflicts"] == 1
    assert out["batch_conflict_rate"] == pytest.approx(1 / 3)
    assert out["not_recorded"] == []
    for key in ("verify_failure_rate", "handoff_seconds", "stopped_hours_by_kind"):
        assert key in metrics.GRAPHCALC_SOURCES
    assert "batch_conflict_rate" in metrics.GRAPHCALC_SOURCES

    [row] = [
        text for label, text in metrics.summary_rows({"graphcalc": out}) if label == "graphcalc"
    ]
    assert "verify failed 2/3 (67%)" in row
    assert "handoff median 10.0 s, p90 30.0 s" in row
    assert "stopped merge_wait 3.0 h" in row and "(now: gate_decision)" in row
    assert "batch conflicts 1/3 (33%)" in row
    json.dumps(out)  # the --json and --write output


@pytest.mark.usefixtures("_no_supervisor")
def test_old_ledger_lines_and_a_missing_events_file_still_load(tmp_path: Path) -> None:
    """A ledger line written before ``started_at`` existed loads, with no start; a missing
    events file is no events, and the metrics say "not recorded" for its numbers, never 0. A
    cached metrics file written before these numbers still prints."""
    from scio.product.events import read_events

    old = {
        "at": "2026-11-01T10:00:00.123456Z",
        "role": "coder",
        "model": "m",
        "provider": "fake",
        "usage": {"input_tokens": 1},
        "usd": 0.1,
        "latency_ms": 5,
        "request_id": None,
        "attempts": 1,
        "tags": {},
    }
    root = tmp_path / "run"
    ledger = root / ".scio" / "ledger" / "old.jsonl"
    _write_lines(ledger, [old, old])
    [first, second] = CostLedger.load_entries(ledger)
    assert first.started_at is None and second.latency_ms == 5

    assert read_events(root / ".scio" / "events.jsonl") == []
    metrics = load("metrics")
    window = metrics.Window(datetime(2026, 10, 30, tzinfo=UTC), datetime(2026, 11, 2, tzinfo=UTC))
    out = metrics.graphcalc_numbers(root, window)
    assert "verify_runs" not in out and "stopped_hours_by_kind" not in out
    assert [n.split()[0] for n in out["not_recorded"]] == ["events"]
    assert out["handoff_seconds"]["n"] == 0 and out["ledger_lines_without_start"] == 2
    [row] = [
        text for label, text in metrics.summary_rows({"graphcalc": out}) if label == "graphcalc"
    ]
    assert "not recorded: events" in row and "verify failed" not in row

    cached = {"features_passed": 1, "usd_per_feature": 2.0, "attempts": 1, "escalated": 0}
    [row] = [
        text for label, text in metrics.summary_rows({"graphcalc": cached}) if label == "graphcalc"
    ]
    assert "verify" not in row and "handoff" not in row and "not recorded" not in row


def test_a_context_outside_a_feature_run_records_no_verify(tmp_path: Path) -> None:
    """The events file sits in the run's work directory, the ``.scio`` its ledgers sit in."""
    from scio.product.events import feature_events_path, run_events_path

    ctx = _quiet_ctx(tmp_path, "t")
    try:
        assert run_events_path(ctx) == (tmp_path / ".scio" / "events.jsonl").resolve()
        assert feature_events_path(ctx) is None
        ctx.quality_values = {"coverage_floor": 0}
        assert feature_events_path(ctx) == run_events_path(ctx)
    finally:
        ctx.close()
