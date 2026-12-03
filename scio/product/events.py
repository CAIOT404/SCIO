"""The product build's events file (issue #191, the workflow audit's item 6).

One JSON object per line in ``<work dir>/events.jsonl``: the ``.scio`` directory ``scio build``
runs with, beside its checkpoint DB and its cost ledgers (``<work dir>/ledger``), which is the
directory ``scripts/metrics.py --product-root`` and the dashboard read. Each line is
``{"at", "kind", "thread", ...}``, ``at`` in UTC:

- ``verify``: one per run of the task graph's verify node in a product feature run
  (``feature_ids``, ``ok``, ``failure_kind``, ``seconds``, ``suite_runs``, ``iteration``);
- ``stop`` and ``resume``: written by ``scio build`` and ``scio new`` at the command line, never
  inside a node: LangGraph runs a node's code before ``interrupt()`` again on resume, so an
  event written there would be written twice (``stop_kind``, since ``kind`` is the event's
  own, ``node``, ``feature``, ``reason``; and ``decision``, None for a rerun without one);
- ``batch_merge``: one per merge of a batched feature onto the milestone branch
  (``feature``, ``attempt``, ``ok``, ``conflict_files``).

Append-only and untracked. The file is the workspace's, outside the product repository in the
layout ``scio.sh`` runs (its ``.scio`` sits beside the product, not in it). Instrumentation
never fails a build: a write that fails is logged once per process and dropped. A reader
skips a torn last line and any line that is not a JSON object.

The module itself needs only the standard library. Importing it loads the ``scio.product``
package, whose ``__init__`` imports the product graph, so the verify node (in ``scio.graph``)
and ``scripts/metrics.py`` (stdlib at the top) import it inside the function that writes or
reads.
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from scio.graph.run_context import RunContext

EVENTS_FILE = "events.jsonl"
REASON_MAX = 300
"""A stop's ``reason``: the first characters of its question, whitespace folded."""
DECISION_MAX = 120
"""A resume's ``decision``, as the build's own notes cut it."""

STOP_NODES: dict[str, tuple[str, str]] = {
    "feature": ("feature_decision", "feature"),
    "gate": ("gate_decision", "gate_decision"),
}
"""A paused thread's phase to its stop ``(kind, node)``, where the two differ from the phase.
A build's interrupt leaves the phase the node before it set: ``feature`` at a feature's
decision (the ``feature`` node asks it), ``gate`` at ``gate_decision`` (the gate failed). The
other stops' phase is their kind and their node: ``questions_wait``, ``merge_wait``,
``release_decision`` and ``release_merge_wait`` in ``scio build``; ``answers``, ``approval`` and
``publish`` in ``scio new``."""

log = logging.getLogger(__name__)
_lock = threading.Lock()
_warned = False


def events_path(work_dir: Path | str) -> Path:
    """``<work dir>/events.jsonl``."""
    return Path(work_dir) / EVENTS_FILE


def run_events_path(ctx: RunContext) -> Path:
    """The events file of the run ``ctx`` belongs to: in its work directory, which holds its
    artifacts at ``<work>/artifacts/<thread>`` (``RunContext.create``; a feature run's context
    keeps its build's directory, as ``worktrees_root`` reads it). Absolute (I-229)."""
    return events_path(ctx.artifacts.root.parent.parent.resolve())


def feature_events_path(ctx: RunContext) -> Path | None:
    """A product feature run's events file; None in task mode, which records none. A feature
    run is the context ``feature_context`` builds, the only one with ``quality_values`` (M11:
    "None in task mode")."""
    return run_events_path(ctx) if ctx.quality_values is not None else None


def stop_of(phase: str) -> tuple[str, str]:
    """``(kind, node)`` of a thread paused in ``phase``: :data:`STOP_NODES`, else the phase."""
    return STOP_NODES.get(phase, (phase, phase))


def cut(text: object, limit: int) -> str:
    """``text`` on one line, whitespace folded, at most ``limit`` characters."""
    return " ".join(str(text).split())[:limit]


def append_event(path: Path | None, kind: str, thread: str, **fields: Any) -> None:
    """Append one ``{"at", "kind", "thread", **fields}`` line to ``path`` with one write call,
    so the features of a batch never interleave their lines. ``path`` None: nothing to record.
    An ``OSError`` is logged once per process and never raised."""
    global _warned
    if path is None:
        return
    # fixed width (a whole second keeps its .000000), so the times also sort as text
    at = datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    line = json.dumps({"at": at, "kind": kind, "thread": thread, **fields}, default=str) + "\n"
    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except OSError as exc:
        if not _warned:
            _warned = True
            log.warning("scio: events not recorded: could not append to %s: %s", path, exc)


def read_events(path: Path) -> list[dict[str, Any]]:
    """Every complete line of ``path`` that is a JSON object. A writer appends ``<json>\\n``, so
    a reader racing it can see a last line without its newline: that line is not an event
    yet (as ``CostLedger.load_entries`` reads a ledger, I-127). A missing file is no events."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    complete = data[: data.rfind(b"\n") + 1].decode("utf-8", errors="replace")
    out: list[dict[str, Any]] = []
    for line in complete.splitlines():
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out
