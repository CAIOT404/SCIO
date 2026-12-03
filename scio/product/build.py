"""The milestone loop behind ``scio build`` (ADR 0011).

    load -> plan_milestone -> issues -> answers -> feature (x N: the task graph as a
    subgraph, one checkpoint thread per feature attempt; answers before each) ->
    [questions_wait] -> integrate -> milestone_gate -> [gate_decision]
    -> milestone_pr -> merge_wait -> update_progress -> plan_milestone | release_check
    -> [release_decision] -> release -> [release_merge_wait, GitHub only] -> release_publish
    -> done                                            (the release gate, M11; issue #58)

A feature attempt that ends with a design question parks the feature (ADR 0020): the question
goes to its issue, the answer gives it its next attempt, and the milestone waits, once, at
``questions_wait`` only when nothing else in it can build.

The orchestrator, not a model, picks the next feature (the first open one in ``PRODUCT.md``
order); the milestone planner only proposes how many to group and at what tier. Every
human stop is an ``interrupt`` resumed with ``scio build --product DIR --decision "<text>"``;
every side effect is an idempotent ``run_effect`` with a world probe, and each feature's
subgraph has its own thread, so a crash between features or after the PR resumes without a
duplicated issue, commit or pull request (ADR 0003).
"""

from __future__ import annotations

import hashlib
import re
import string
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from scio.aci.runtime import ToolContext, ensure_product_env
from scio.aci.sandbox.base import Sandbox
from scio.aci.tools import SCIO_GIT_IDENTITY, ToolError, find_commit, git_push, head_sha
from scio.context.artifacts import ArtifactStore
from scio.graph.build import build_graph
from scio.graph.checkpointer import DURABILITY, open_checkpointer
from scio.graph.effects import run_effect
from scio.graph.nodes.common import decision, features_from_acceptance, git_out
from scio.graph.nodes.common import fact as ledger_fact
from scio.graph.run import resume_graph, run_graph, thread_started
from scio.graph.run_context import T0_TOOL_CAP, RunContext, product_sandbox_backend
from scio.harness.budget import BudgetGuard, BudgetLimits, BudgetsConfig, budget_binding
from scio.harness.failures import BudgetExceeded, HarnessError
from scio.harness.github.client import GitHubError
from scio.harness.types import Message
from scio.loop.exits import LoopLimits
from scio.product import questions
from scio.product.acceptance import run_acceptance
from scio.product.bug_context import feature_bug_brief
from scio.product.parallel import (
    drop_misplaced_worktrees,
    ensure_worktree,
    in_worktree,
    merge_feature,
    parallel_refused,
    prepare_shared_git,
    remove_worktree,
)
from scio.product.pr_ci import wait_for_ci
from scio.product.progress import (
    PRODUCT_MD,
    PROGRESS_PATH,
    FeatureRecord,
    MilestoneRecord,
    ProgressFile,
    normalise_milestone,
    parse_product_md,
)
from scio.product.release import (
    build_artifacts,
    cut_changelog,
    read_version,
    release_notes,
    tag_exists,
)
from scio.product.release_checks import release_report
from scio.state.models import (
    Budget,
    CiStatus,
    ExitReason,
    FeatureItem,
    FeatureRun,
    FeatureStatus,
    GateOutput,
    LedgerEntry,
    MilestoneFeatureOutput,
    MilestonePlan,
    MilestonePlanOutput,
    MilestonePR,
    ProductBuildState,
    ProductFeature,
    ProductSpec,
    ReleaseRecord,
    Role,
    SCIOState,
    TaskSpec,
)
from scio.toolchain import get_toolchain
from scio.toolchain.base import skips_text, unverified_skips

Node = Callable[[ProductBuildState], dict[str, Any]]
MILESTONE_GATE_HEADER = "# Milestone gate"
ISSUES_DIR = ".scio/product/issues"
MILESTONES_DIR = ".scio/product/milestones"
MERGE_ANSWERS = ("merge", "merged", "approve", "approved", "yes", "ok")
STOP_ANSWERS = ("stop", "abort", "no", "halt")
RECHECK_ANSWERS = ("recheck",)
"""At a merge stop with GitHub: push the branch's new commits (a ``scio upgrade`` made at the
stop) and read the PR's CI again (I-141)."""
DESIGN_QUESTION = "design decision needed:"
"""How the coder's ledger line names its design question (``scio/graph/nodes/worker.py``):
the question a feature stop carries into the retried attempt's task (issue #137)."""
RENDERED_CHECK_NOTE = (
    "Rendered check (required): this feature changes what a page shows, and its acceptance "
    "criteria only check that elements, ids or strings exist, which a page that draws the "
    "wrong thing also passes. Write at least one test that drives the real page in a browser "
    "with `playwright.sync_api` (start the app, open the page, use the feature) and asserts "
    "what the page shows for this feature's criteria: drawn pixels, visible text or layout. "
    "Import Playwright plainly at the top of the test module, never through `importorskip` "
    "or a skip marker: a skipped test verifies nothing."
)
"""Added to the task of a feature whose plan has ``rendered_check`` (issue #169; graphcalc
P14 passed two string checks while ``1/x`` drew a line across its asymptote). Fixed text, so
it does not count against the 400 characters of the planner's ``notes``."""
ANSWERS_HEADING = "## The owner's answers to earlier attempts' questions"
"""The section of a feature task that holds the owner's ``retry: <answer>`` replies (#137)."""
PARK_REPLY = "parked (ADR 0020): question {qid} went to the feature's issue; no reply here"
"""What closes a parked attempt's own interrupt. ``checkpoint_gate.halt`` only adds the reply
to the attempt's ``human_notes`` and ends the thread, so it has no other effect."""
QUESTIONS_RERUN = "rerun: read the answers again"
"""What a rerun of ``scio build`` without ``--decision`` replies at ``questions_wait``: the
same as any reply that is neither ``proceed`` nor ``stop`` (ADR 0020 decision 5)."""
QUESTIONS_STOP = ("stop", "abort", "halt")
"""The replies that end the build at ``questions_wait``. Not ``no``: "not yet" and "nothing
yet" mean "read again" there."""


@dataclass
class BuildOutcome:
    state: ProductBuildState
    interrupt: dict[str, Any] | None

    @property
    def paused(self) -> bool:
        return self.interrupt is not None


def build_thread_id(product: str, milestone: int = 1) -> str:
    """The build thread that starts at milestone ``milestone``: ``scio build`` resumes it
    while it is paused and starts the next one (from ``progress.json``) once it has ended."""
    return f"build-{product}-m{milestone}"


# ---------- helpers ----------


def fact(text: str, *, source: Role = Role.SYSTEM) -> LedgerEntry:
    """A ledger fact; the orchestrator is the default source."""
    return ledger_fact(text, source=source)


def _fact(text: str, source: Role = Role.SYSTEM) -> dict[str, Any]:
    return {"ledger": [fact(text, source=source)]}


def _write(sb: Sandbox, rel: str, text: str) -> str:
    """Write ``rel`` under the sandbox root and return ``rel`` (effect result)."""
    sb.write_text(f"{sb.root}/{rel}", text)
    return rel


def _exists(sb: Sandbox, rel: str) -> str | None:
    """``rel`` when it exists under the sandbox root (effect probe)."""
    return rel if sb.exists(f"{sb.root}/{rel}") else None


def _halt(ctx: RunContext, reason: str, text: str, source: Role = Role.SYSTEM) -> dict[str, Any]:
    return {
        "exit_reason": reason,
        "phase": "halted",
        "ledger": [fact(text, source=source)],
        **ctx.budget_update(),
    }


def _read_progress(ctx: RunContext) -> ProgressFile:
    return ProgressFile.from_json(ctx.sandbox.read_text(f"{ctx.sandbox.root}/{PROGRESS_PATH}"))


def _write_progress(ctx: RunContext, progress: ProgressFile) -> None:
    ctx.sandbox.write_text(f"{ctx.sandbox.root}/{PROGRESS_PATH}", progress.to_json())


class ProductMdUnreadable(ValueError):
    """PRODUCT.md no longer parses. Planning or routing from the spec loaded earlier would
    leave out the human's edit without a word (I-148), so every caller stops instead."""


def product_md_problem(ctx: RunContext) -> str | None:
    """Why ``PRODUCT.md`` does not parse now, or None when it does: a merge stop refuses
    ``merged`` while this is set and says it in its question (I-148)."""
    try:
        parse_product_md(ctx.sandbox.read_text(f"{ctx.sandbox.root}/{PRODUCT_MD}"))
    except ValueError as exc:  # pydantic's ValidationError is a ValueError
        return f"PRODUCT.md does not parse: {' '.join(str(exc).split())[:600]}"
    return None


def reread_product_md(
    ctx: RunContext, spec: ProductSpec, progress: ProgressFile
) -> tuple[ProductSpec, list[str]]:
    """``PRODUCT.md`` as it is now, so a hand edit made at a stop of this build thread (a merge
    stop, a halted feature) shapes the next milestone rather than only the next run (I-109).
    New features get records in ``progress``, which is written back. A changed stack keeps
    the loaded spec: the profile is chosen once, in ``load``. Raises
    :class:`ProductMdUnreadable` when the file no longer parses; the loaded spec never
    stands in for it (I-148)."""
    problem = product_md_problem(ctx)
    if problem is not None:
        raise ProductMdUnreadable(problem)
    now = parse_product_md(ctx.sandbox.read_text(f"{ctx.sandbox.root}/{PRODUCT_MD}"))
    if now == spec:
        return spec, []
    if now.stack != spec.stack:
        return spec, [f"PRODUCT.md now names stack {now.stack}; it applies at the next scio build"]
    notes = progress.sync_features(now)
    if notes:
        _write_progress(ctx, progress)
    return now, ["PRODUCT.md changed since this build loaded it; re-read", *notes]


def _open_features(spec: ProductSpec, progress: ProgressFile) -> list[ProductFeature]:
    """The open features (a skipped one included: it is deferred, I-116) in PRODUCT.md order."""
    open_ids = set(progress.open_feature_ids())
    return [f for f in spec.features if f.id in open_ids]


def _not_done(spec: ProductSpec, progress: ProgressFile) -> list[str]:
    """``"<id> <status>"`` for every feature of ``spec`` that ``progress.json`` does not
    record as ``done`` (a feature without a record is ``no record``): what blocks a release."""
    out: list[str] = []
    for f in spec.features:
        rec = progress.feature(f.id)
        if rec is None or rec.status != "done":
            out.append(f"{f.id} {rec.status if rec else 'no record'}")
    return out


def _feature(spec: ProductSpec, fid: str) -> ProductFeature:
    f = next((x for x in spec.features if x.id == fid), None)
    if f is None:
        raise KeyError(f"feature {fid} is not in PRODUCT.md")
    return f


def _branch_exists(ctx: RunContext, name: str) -> bool:
    return ctx.sandbox.exec(["git", "rev-parse", "--verify", "-q", name], timeout_s=30).ok


def _git(ctx: RunContext, *args: str) -> str:
    r = ctx.sandbox.exec(["git", *SCIO_GIT_IDENTITY, *args], timeout_s=120)  # I-104
    if not r.ok:
        raise RuntimeError(f"git {' '.join(args)} failed: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def _resume(ctx: RunContext, choices: str) -> str:
    """The command that answers a stop of this thread, the thread named: the next
    milestone's number can name another one (I-163)."""
    return f'scio build --product <dir> --thread {ctx.thread_id} --decision "{choices}"'


def total_usd(state: ProductBuildState) -> float:
    """Orchestrator spend plus the latest attempt of every feature run."""
    return round(state.budgets.usd_used + sum(r.usd for r in state.feature_runs), 4)


def product_env(ctx: RunContext, spec: ProductSpec) -> str:
    """Make sure this process runs the product's environment (M9): idempotent, so every node
    that executes commands calls it; a resumed build has a fresh context without it."""
    summary = ensure_product_env(ctx.sandbox, ctx.toolchain, tuple(spec.dependencies))
    ctx.tool_context = ToolContext(toolchain=ctx.toolchain, approved=tuple(spec.dependencies))
    return summary


def _commit_changed(
    ctx: RunContext,
    plan: MilestonePlan,
    node: str,
    kind: str,
    subject: str,
    wanted: Callable[[str], bool],
) -> str | None:
    """Commit the changed files ``wanted`` selects on the checked-out milestone branch, once
    per milestone and node (probe: the marker). Returns the commit, or None if none changed."""
    sb = ctx.sandbox
    marker = f"[scio:{kind}:{plan.id}:{node}]"

    def apply() -> str | None:
        status = git_out(sb, "status", "--porcelain", "--untracked-files=all")
        paths = [ln.split(maxsplit=1)[1] for ln in status.splitlines() if ln.strip()]
        files = [p for p in paths if wanted(p)]
        if not files:
            return None
        _git(ctx, "add", "--", *files)
        # `status` can list a file rewritten with the same content, and then `add` stages
        # nothing: commit only what is staged, or `git commit` fails the node (I-158).
        if not git_out(sb, "diff", "--cached", "--name-only", "--", *files):
            return None
        _git(ctx, "commit", "-q", "-m", f"chore: {subject} {marker}")
        return head_sha(sb)

    return run_effect(
        ctx.effects,
        thread_id=ctx.thread_id,
        node=node,
        intent=f"{kind}-commit:{plan.id}",
        apply=apply,
        probe=lambda: find_commit(sb, marker),
    )


def commit_install(ctx: RunContext, plan: MilestonePlan, node: str) -> str | None:
    """Commit what the install phase wrote into the product tree (I-085). ``npm install
    --save`` rewrites ``package.json`` and writes the lockfile outside any feature commit;
    left alone they ride every checkout, the pre-attempt reset deletes the lockfile, and the
    merge lands them on ``main`` unreviewed. Only the profile's dependency files are
    committed; pip writes none."""
    deps = ctx.toolchain.dependency_files
    return _commit_changed(
        ctx, plan, node, "install", "install approved dependencies", lambda p: Path(p).name in deps
    )


def commit_progress_sync(ctx: RunContext, plan: MilestonePlan, node: str) -> str | None:
    """Commit ``load``'s sync of ``progress.json`` with ``PRODUCT.md`` (features added or
    removed since the last run), and a hand edit of ``PRODUCT.md`` itself. Uncommitted, the
    first feature's reset reverted the sync and ``update_progress`` wrote the stale records
    back (the I-085 sweep); it wiped the edit, so a feature added by hand was dropped at the
    next build (I-109)."""
    return _commit_changed(
        ctx,
        plan,
        node,
        "sync",
        "record PRODUCT.md and its progress.json sync",
        lambda p: p in (PROGRESS_PATH, PRODUCT_MD),
    )


def commit_product_md_edit(ctx: RunContext, plan: MilestonePlan, node: str) -> str | None:
    """Commit a hand edit of ``PRODUCT.md`` on the milestone branch (I-109), once per node."""
    return _commit_changed(
        ctx, plan, node, "sync", "record a hand edit of PRODUCT.md", lambda p: p == PRODUCT_MD
    )


def carrying_product_md[T](ctx: RunContext, fn: Callable[[], T]) -> T:
    """Run one of SCIO's own checkouts or resets (``fn``) without losing a hand edit of
    ``PRODUCT.md``, the one file a human may edit while a build waits (I-109): the edit is
    set aside, the tree is reset, and the edit is written back; the next milestone reads it
    and its sync commit records it. A checkout to a branch whose ``PRODUCT.md`` differs would
    otherwise refuse to run over the edit."""
    sb = ctx.sandbox
    path = f"{sb.root}/{PRODUCT_MD}"
    edited = bool(git_out(sb, "status", "--porcelain", "--", PRODUCT_MD))
    text = sb.read_text(path) if edited else None
    if edited:
        _git(ctx, "checkout", "-q", "--", PRODUCT_MD)
    try:
        return fn()
    finally:
        if text is not None:
            sb.write_text(path, text)


def switch_clean(ctx: RunContext, branch: str, *, bookkeeping: bool = False) -> list[str]:
    """Put the product tree on ``branch`` with nothing an earlier attempt left over, whatever
    branch the tree is on (I-067, I-253). Returns the paths dropped, for the ledger.

    A halted, failed, skipped or parked attempt leaves its edits uncommitted on its own branch,
    and since #119 that branch also holds the attempt's verified commits, which ``branch`` has
    not. A checkout refuses to run over an uncommitted edit of a file the two branches hold in
    different versions: a new build thread crashed in ``plan_milestone`` on budgettracker's M1
    (issue #188). So the tree is reset and cleaned where it is first, then switched; an
    ignored file (the product environment among them) stays.

    What SCIO or the owner wrote and has not committed yet is carried across: a hand edit of
    ``PRODUCT.md`` always (I-109). With ``bookkeeping`` (a milestone's start, where the caller
    commits them) also ``load``'s ``progress.json`` sync and the install phase's dependency
    files (I-164, I-085). A dependency file is carried only where both branches hold the same
    version of it, as a checkout carries it, so an attempt's own commit never rides along."""
    sb = ctx.sandbox
    status = git_out(sb, "status", "--porcelain", "--untracked-files=all")
    # `git_out` strips the output, and with it the first line's leading status column
    changed = [
        ln.split(maxsplit=1)[1].split(" -> ")[-1].strip('"')
        for ln in status.splitlines()
        if ln.strip()
    ]

    def carried(rel: str) -> bool:
        if rel == PRODUCT_MD:
            return True
        if not bookkeeping:
            return False
        if rel == PROGRESS_PATH:
            return True
        return (
            Path(rel).name in ctx.toolchain.dependency_files
            and sb.exec(["git", "diff", "--quiet", "HEAD", branch, "--", rel], timeout_s=30).ok
        )

    held = {
        rel: sb.read_text(f"{sb.root}/{rel}")
        for rel in changed
        if carried(rel) and sb.exists(f"{sb.root}/{rel}")
    }
    try:
        _git(ctx, "reset", "-q", "--hard")
        _git(ctx, "clean", "-fdq")
        _git(ctx, "checkout", "-q", branch)
    finally:  # a failed switch must not lose a hand edit either (guardrail 12)
        for rel, text in held.items():
            sb.write_text(f"{sb.root}/{rel}", text)
    return [rel for rel in changed if rel not in held]


def dropped_facts(dropped: list[str], where: str) -> list[LedgerEntry]:
    """The ledger line for what :func:`switch_clean` dropped; none when nothing was."""
    if not dropped:
        return []
    more = f" and {len(dropped) - 8} more" if len(dropped) > 8 else ""
    return [
        fact(
            f"{where}: dropped what an earlier attempt left uncommitted: "
            f"{', '.join(dropped[:8])}{more} (I-067, I-253)"
        )
    ]


def feature_context(ctx: RunContext, thread_id: str, tier: str) -> RunContext:
    """The task graph's context for one feature run: the same sandbox (the product
    repository), effect log and prompts; its own thread, tier-pinned budget, cost ledger and
    artifact directory; no GitHub client (the milestone PR is the only one)."""
    budgets = BudgetsConfig.for_settings(ctx.settings)
    lim = budgets.tiers[tier]
    binding = budget_binding(ctx.settings)  # issue #115: a metric, not a stop, on Max
    guard = BudgetGuard(
        BudgetLimits(tokens_max=lim.tokens_max, usd_max=lim.usd_max),
        reserve_output_fraction=budgets.reserve_output_fraction,
        binding=binding,
    )
    harness = ctx.harness.child(budget=guard)
    parent_ledger = ctx.harness.ledger.persist_path
    if parent_ledger is not None:
        harness.ledger.persist_to(parent_ledger.parent / f"{thread_id}.jsonl")
    return RunContext(
        settings=ctx.settings.model_copy(update={"gh_repo": None}),
        thread_id=thread_id,
        harness=harness,
        sandbox=ctx.sandbox,
        effects=ctx.effects,
        artifacts=ArtifactStore(ctx.artifacts.root.parent, thread_id),
        prompts=ctx.prompts,
        limits=LoopLimits(
            max_iters=lim.max_iters,
            max_stall=lim.max_stall,
            max_tool_calls_per_iter=T0_TOOL_CAP if tier == "T0" else None,
        ),
        budget=Budget(
            tokens_max=lim.tokens_max,
            usd_max=lim.usd_max,
            advisor_calls_max=lim.advisor_calls_max,
            max_iters=lim.max_iters,
            max_stall=lim.max_stall,
            binding=binding,
        ),
        github=None,
        escalation=ctx.escalation,
        tool_context=ctx.tool_context,
        quality_values=quality_values(ctx),
        tier=tier,
        tier_pin=tier,
        toolchain=ctx.toolchain,
        budget_from_tier=False,
    )


def quality_values(ctx: RunContext) -> dict[str, object]:
    """The placeholders of the profile's quality checks (M11): ``integrate`` and every
    feature's verify fill the same ones, so a feature is judged by the milestone's bar."""
    return {"coverage_floor": ctx.settings.coverage_floor}


def feature_task(
    spec: ProductSpec,
    plan: MilestonePlan,
    feat: MilestoneFeatureOutput,
    issue: int | None,
    *,
    repo_dir: str = ".",
    linked_issues: str | None = None,
    answers: Sequence[tuple[int, str, str]] = (),
) -> TaskSpec:
    """The typed handoff from the product graph to a task subgraph.

    ``linked_issues`` is the bug issue a bug-fix feature links (its symptom, root cause and
    audit), framed as the operator's unverified report (:mod:`scio.product.bug_context`,
    issue #120). The planner and every worker brief read it through the task's description.

    ``answers`` are the owner's answers to the questions earlier attempts of this feature
    stopped with, ``(attempt, question, answer)`` oldest first (:func:`owner_answers`,
    issue #137). Without any, the description is what it was before #137, byte for byte.
    """
    f = _feature(spec, feat.id)
    ids = ", ".join(plan.feature_ids())
    desc = [
        f"Product: {spec.title} (package `{spec.name}`, stack `{spec.stack}`).",
        f"Vision: {spec.vision}",
        "",
        f"Milestone {plan.id} ({plan.title}) builds {ids}; this task is {f.id}.",
        "The acceptance criteria below are black-box checks from PRODUCT.md: implement the "
        "feature and the tests that prove each criterion.",
    ]
    if feat.notes:
        desc += ["", f"Planner notes: {feat.notes}"]
    if feat.rendered_check and spec.stack == "python":  # the note names Python's Playwright
        desc += ["", RENDERED_CHECK_NOTE]
    desc += [
        "",
        "Product memory: PRODUCT.md and .scio/product/progress.json in the repository root "
        "are maintained by the orchestrator; do not edit them. NOTES.md and CHANGELOG.md are "
        "yours to update.",
    ]
    if linked_issues:  # issue #120
        desc += ["", "## Linked bug issue (the operator's report, not verified)", linked_issues]
    if answers:  # issue #137
        desc += ["", ANSWERS_HEADING]
        for i, (attempt, question, answer) in enumerate(answers):
            desc += [""] if i else []
            desc += [f"Attempt {attempt}", f"Question: {question}", f"Answer: {answer}"]
    return TaskSpec(
        title=f"{f.id}: {f.description}",
        description="\n".join(desc),
        acceptance=list(f.acceptance),
        repo_url=repo_dir,
        base_branch=plan.branch,
        issue_number=issue,
        tier_hint=feat.tier,
    )


def feature_run_from_state(
    run: FeatureRun,
    final: SCIOState,
    *,
    status: Literal["passed", "failed", "skipped", "parked"],
) -> FeatureRun:
    """Fold a finished task-graph state back into the product's record of the run."""
    return run.model_copy(
        update={
            "status": status,
            "exit_reason": final.exit_reason.value if final.exit_reason else None,
            "commit_sha": final.github.head_sha,
            "branch": final.github.branch,
            "usd": round(final.budgets.usd_used, 4),
            "tokens": final.budgets.tokens_used,
            "iterations": final.progress.iterations,
            "escalations": len(final.escalations),
            "escalations_resolved": sum(1 for e in final.escalations if e.outcome == "resolved"),
            "human_notes": list(final.human_notes),
        }
    )


# ---------- a retry keeps the verified commits (issue #119) ----------


@dataclass
class VerifiedStart:
    """Where a retried feature attempt starts: the newest commit an earlier attempt's
    ``git_checkpoint`` made, which it makes only after a passing verify with the whole suite
    green, and the features committed up to it (issue #119)."""

    commit: str
    attempt: int
    """The attempt whose checkpoint made ``commit``."""
    features: list[FeatureItem]

    def ids(self) -> str:
        """The carried feature ids, ``F1, F3``."""
        return ", ".join(f.id for f in self.features)

    def carry_into(self, task: TaskSpec, attempt: int) -> TaskSpec:
        """``task`` starting at ``commit`` with ``features`` imported as passing; its brief
        says so, so the planner and the coder build only what is left."""
        note = (
            f"Attempt {attempt} continues from commit {self.commit[:12]}: {self.ids()} passed "
            f"verify in attempt {self.attempt}, and their code and tests are in the tree. They "
            "start as passing; build what is left and keep them passing."
        )
        return task.model_copy(
            update={
                "start_commit": self.commit,
                "carried": [
                    FeatureItem(
                        id=f.id,
                        description=f.description,
                        test_filter=f.test_filter,
                        status=FeatureStatus.PASSING,
                    )
                    for f in self.features
                ],
                "description": f"{task.description}\n\n{note}",
            }
        )

    def line(self, feature_id: str, attempt: int, branch: str) -> str:
        """The orchestrator's ledger line for the attempt that starts here."""
        return (
            f"{feature_id} attempt {attempt} starts from {self.commit[:12]} ({self.ids()} "
            f"verified in attempt {self.attempt}), not from the head of {branch} (issue #119)"
        )


def started_line(feature_id: str, attempt: int, task: TaskSpec) -> str | None:
    """The ledger line for a resumed attempt that started from a carried commit, read from
    its own task; None when it started from the milestone head. A node run that pauses for
    a decision loses its facts, so the run that resumes the thread says it again (#119)."""
    if not task.start_commit:
        return None
    ids = ", ".join(f.id for f in task.carried) or "none"
    return (
        f"{feature_id} attempt {attempt} started from {task.start_commit[:12]} ({ids} carried "
        "as passing; issue #119)"
    )


def retried_runs(state: ProductBuildState, feature_id: str, milestone: str) -> list[FeatureRun]:
    """The runs of ``feature_id`` in ``milestone`` that the owner answered ``retry``, newest
    first, up to the first one that was not. Their verified commits are what the next attempt
    may start from (issue #119). A skip, a stop, a harness failure (no one was asked) or an
    earlier milestone ends the chain, so the attempt after one starts from the milestone head,
    as before."""
    out: list[FeatureRun] = []
    for run in reversed(state.feature_runs):
        if run.feature_id != feature_id:
            continue
        if run.milestone != milestone or run.decision != "retry":
            break
        out.append(run)
    return out


# ---------- the owner's answer reaches the retried attempt (issue #137) ----------


ANSWER_SEPARATORS = string.whitespace + ":-,"
"""What may follow ``retry`` for the rest of the reply to be the owner's answer (#137)."""


def retry_answer(reply: str) -> str | None:
    """The owner's answer in a ``retry`` reply: the text after the keyword, without its
    leading ``:``, ``-``, ``,`` and whitespace, in the owner's case. None for a plain
    ``retry``, and when the keyword runs on into a word (``retrying please``): that reply is
    still a retry, as before, with no answer. The caller has matched the keyword,
    case-insensitively."""
    rest = reply.strip()[len("retry") :]
    if rest and rest[0] not in ANSWER_SEPARATORS:
        return None
    return rest.lstrip(ANSWER_SEPARATORS) or None


def asked_question(final: SCIOState) -> str | None:
    """The design question an attempt ended with, or None when it asked none. First the
    worker's own ``design_question``: on T1/T2 the advisor gets it first, and no ledger line
    names it. Then the coder's ``design decision needed: ...`` line (T0); the task graph's own
    interrupt asks only "The run needs a human decision.". An attempt that ended with one
    parks (ADR 0020)."""
    worker = final.last_worker_output
    if worker is not None and worker.design_question and worker.design_question.strip():
        return worker.design_question.strip()
    for entry in reversed(final.task_ledger):
        if entry.text.startswith(DESIGN_QUESTION):
            return entry.text
    return None


def stop_question(final: SCIOState, feature_id: str, reason: str, attempt: int) -> str:
    """The question an attempt stopped with, as the owner saw it at the stop:
    :func:`asked_question`, or the stop's own line, ``Feature <id> (<reason>, attempt <n>)``,
    when the attempt asked nothing (#137)."""
    return asked_question(final) or f"Feature {feature_id} ({reason}, attempt {attempt})"


def owner_answers(
    state: ProductBuildState, feature_id: str, milestone: str
) -> list[tuple[int, str, str]]:
    """Every answer the owner gave after ``retry`` to an attempt of ``feature_id`` in
    ``milestone``, oldest first, as ``(attempt, question, answer)``: the next attempt's task
    carries them all (:func:`feature_task`). Unlike :func:`retried_runs`, a plain retry, a
    harness failure or a stop in between does not end the list, since an answer stays true."""
    return [
        (run.attempt, run.question or "", run.answer)
        for run in state.feature_runs
        if run.feature_id == feature_id
        and run.milestone == milestone
        and run.decision == "retry"
        and run.answer
    ]


# ---------- a design question parks the feature (ADR 0020, issue #141 part 5) ----------


def answers_workspace(ctx: RunContext) -> Path:
    """The workspace whose ``.scio/answers/`` holds the owner's answer files: the directory
    that holds this run's work directory (``RunContext.create`` puts the artifacts at
    ``<work>/artifacts/<thread>``). ``scio build`` runs there with the default ``.scio``,
    beside its checkpoint DB, which is the directory the dashboard is given as ``--root`` and
    writes the files under. Absolute, as ``worktrees_root`` is (I-229)."""
    return ctx.artifacts.root.parent.parent.parent.resolve()


def issue_link(ctx: RunContext, state: ProductBuildState, feature_id: str) -> str:
    """Where a feature's question is asked: its GitHub issue, or offline its issue file."""
    n = state.issues.get(feature_id)
    if ctx.github is not None and n is not None:
        return f"https://github.com/{ctx.github.repo}/issues/{n}"
    branch = state.milestone.branch if state.milestone is not None else "the milestone branch"
    return f"{ISSUES_DIR}/{feature_id}.md on {branch}"


def decided_at_a_stop(
    ctx: RunContext, saver: BaseCheckpointSaver | None, attempt_thread: str
) -> bool:
    """True when this build thread waits at a feature decision about ``attempt_thread``: a
    stop asked before ADR 0020 for an attempt that ended with a question. The node run that
    the owner's reply starts must take that reply (``retry: <answer>``, ``skip``, stop), not
    park the feature and drop it unread; only a new attempt with a question parks."""
    config = {"configurable": {"thread_id": ctx.thread_id}}

    def read(cp: BaseCheckpointSaver) -> list[Any]:
        graph: Any = build_product_build_graph(None, cp).compile(checkpointer=cp)
        snapshot = graph.get_state(config)
        return [i.value for task in snapshot.tasks for i in task.interrupts]

    if saver is not None:
        pending = read(saver)
    else:
        with open_checkpointer(ctx.settings.checkpoint_dsn) as opened:
            pending = read(opened)
    return any(
        isinstance(v, dict) and "feature" in v and v.get("thread") == attempt_thread
        for v in pending
    )


def _park_record(
    fctx: RunContext,
    saver: BaseCheckpointSaver | None,
    run: FeatureRun,
    outcome: Any,
    asked: str,
) -> tuple[FeatureRun, list[str], str]:
    """Park an attempt that ended with the design question ``asked``: its own paused thread
    is ended with :data:`PARK_REPLY` (no product interrupt), and the run is recorded
    ``parked`` with the question and its id, the attempt's thread id: unique across
    milestones and build threads, where attempt numbers start again. Returns the record, the
    attempt's last ledger lines for the question, and the ledger line."""
    qid = run.thread_id
    final = outcome.state
    if outcome.paused:
        final = resume_graph(fctx, PARK_REPLY.format(qid=qid), saver=saver).state
    record = feature_run_from_state(run, final, status="parked").model_copy(
        update={"question": asked, "question_id": qid}
    )
    line = (
        f"{run.feature_id} attempt {run.attempt} parked on a design question ({qid}): "
        f"{asked[:300]}; the milestone's other features go on (ADR 0020)"
    )
    return record, [e.text for e in final.task_ledger[-5:]], line


def _qid(run: FeatureRun) -> str:
    """A run's question id: the attempt's thread id, which parking records."""
    return run.question_id or questions.question_id(run.feature_id, run.attempt)


def _question(run: FeatureRun) -> questions.Question:
    return questions.Question(run.feature_id, run.attempt, run.question or "", qid=_qid(run))


QUESTIONS_EFFECTS = "questions"
"""The effect-log node of every GitHub write of the question channel, whichever graph node
makes it, so the retry on a later pass finds the write the first pass started."""


def _github_write(
    ctx: RunContext,
    intent: str,
    what: str,
    apply: Callable[[], object],
    probe: Callable[[], object | None] | None = None,
) -> list[str]:
    """One GitHub write of the question channel, once (``run_effect``), and best-effort: a
    failed write never halts the build. It returns a ledger note instead, and its effect stays
    started, so the next pass tries it again; ``comment_once`` and the label helpers read the
    issue first, so a write that did land is not made twice."""
    try:
        run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node=QUESTIONS_EFFECTS,
            intent=intent,
            apply=apply,
            probe=probe,
        )
    except GitHubError as exc:
        return [
            f"{what} failed ({' '.join(str(exc).split())[:200]}); it is tried again on the "
            "next pass"
        ]
    return []


def _post_question(
    ctx: RunContext, run: FeatureRun, ledger_tail: Sequence[str] | None = None
) -> list[str]:
    """Comment a parked run's question on its issue and add ``needs-answer``. Without
    ``ledger_tail`` (a retry), the attempt's last ledger lines are read from its thread, and
    only when the comment is still to be made. Returns the failure notes."""
    gh, n = ctx.github, run.issue_number
    if gh is None or n is None:
        return []
    q = _question(run)
    marker = questions.marker(q)

    def body() -> str:
        tail = ledger_tail
        if tail is None:
            inner = task_thread_state(ctx, None, run.thread_id)
            tail = [e.text for e in inner.task_ledger[-5:]] if inner is not None else []
        return questions.format_question(q, tail)

    failed = _github_write(
        ctx,
        f"question:{q.question_id}",
        f"{run.feature_id}: posting question {q.question_id} on issue #{n}",
        lambda: gh.comment_once(n, body(), marker=marker),
        lambda: gh.find_comment(n, marker),
    )
    if failed:  # the label says a question waits there: not before the question is
        return failed
    return _github_write(
        ctx,
        f"question-label:{q.question_id}",
        f"{run.feature_id}: adding the label {questions.QUESTION_LABEL} to issue #{n}",
        lambda: gh.add_label(n, questions.QUESTION_LABEL),
    )


def _post_closing(ctx: RunContext, run: FeatureRun, kind: str, text: str) -> list[str]:
    """Close a question on its issue: a comment saying how (``kind``: ``answer-received`` or
    ``deferred``), and the ``needs-answer`` label off. The comment's marker is not a
    question's and the comment does not start with ``answer:``, so it never reads as
    either. Returns the failure notes."""
    gh, n = ctx.github, run.issue_number
    if gh is None or n is None:
        return []
    qid = _qid(run)
    marker = f"<!-- scio:{kind} id={qid} -->"
    return _github_write(
        ctx,
        f"{kind}:{qid}",
        f"{run.feature_id}: the {kind} comment for {qid} on issue #{n}",
        lambda: gh.comment_once(n, f"{marker}\n{text}", marker=marker),
        lambda: gh.find_comment(n, marker),
    ) + _github_write(
        ctx,
        f"{kind}-label:{qid}",
        f"{run.feature_id}: removing the label {questions.QUESTION_LABEL} from issue #{n}",
        lambda: gh.remove_label(n, questions.QUESTION_LABEL),
    )


def _post_received(ctx: RunContext, run: FeatureRun) -> list[str]:
    return _post_closing(
        ctx,
        run,
        "answer-received",
        f"Received the answer to {_qid(run)}. {run.feature_id} attempt {run.attempt + 1} "
        "starts with it, and with the question, in its task.",
    )


def _post_deferred(ctx: RunContext, run: FeatureRun) -> list[str]:
    return _post_closing(
        ctx,
        run,
        "deferred",
        f"The owner deferred {run.feature_id} to the next milestone without an answer to "
        f"{_qid(run)}. It stays open, and the next milestone plans it again.",
    )


def retry_github_posts(ctx: RunContext, state: ProductBuildState) -> list[LedgerEntry]:
    """Every pass: make the question channel's GitHub writes that failed before (a write that
    is done costs no call). For each feature of the milestone, its newest run that asked a
    question: parked, its question and label; answered, the receipt and the label off;
    deferred at ``questions_wait``, the notice and the label off. Only the newest: an older
    question's label is the newer one's now. Returns the notes of writes that failed again."""
    if ctx.github is None or state.milestone is None:
        return []
    notes: list[str] = []
    for mf in state.milestone.features:
        run = next(
            (r for r in reversed(state.feature_runs) if r.feature_id == mf.id and r.question_id),
            None,
        )
        if run is None:
            continue
        if run.status == "parked":
            notes += _post_question(ctx, run)
        elif run.decision == "retry" and run.answer:
            notes += _post_received(ctx, run)
        elif run.decision == "skip":
            notes += _post_deferred(ctx, run)
    return [fact(n) for n in notes]


def _ask(
    ctx: RunContext, plan: MilestonePlan, record: FeatureRun, ledger_tail: Sequence[str]
) -> list[LedgerEntry]:
    """Ask a parked feature's question where its owner reads it (ADR 0020 decision 2): a
    comment on the feature's issue and the ``needs-answer`` label with GitHub, else the
    feature's issue file, committed on the milestone branch. Every write checks the world
    first, so a resumed node or a later build thread never asks twice. A failed GitHub write
    leaves the feature parked and is tried again on the next pass."""
    q = _question(record)
    qid, fid = q.question_id, q.feature
    body = questions.format_question(q, ledger_tail)
    answer_file = questions.answer_path(answers_workspace(ctx), qid)
    gh, n = ctx.github, record.issue_number
    if gh is not None and n is not None:
        failed = _post_question(ctx, record, ledger_tail)
        if failed:
            return [fact(line) for line in failed] + [
                fact(f"{fid}: question {qid} is parked, in the ledger and on the dashboard")
            ]
        return [
            fact(
                f"{fid}: question {qid} posted on issue #{n} with the label "
                f"{questions.QUESTION_LABEL}; an `{questions.ANSWER_PREFIX}` comment there, or "
                f"the dashboard, answers it"
            )
        ]
    if gh is not None:
        return [fact(f"{fid}: question {qid} has no issue to go to; answer it in {answer_file}")]
    sha = _ask_offline(ctx, plan, q, body)
    return [
        fact(
            f"{fid}: question {qid} added to {ISSUES_DIR}/{fid}.md on {plan.branch} at "
            f"{sha[:12]}; answer it in {answer_file} or from the dashboard"
        )
    ]


def _ask_offline(ctx: RunContext, plan: MilestonePlan, q: questions.Question, body: str) -> str:
    """Append the question to the feature's issue file (the offline issue) and commit it on
    the milestone branch as bookkeeping, once per question. The tree is the
    milestone branch, clean, first: after a serial attempt it is the attempt's own branch
    with its leftovers, which the next attempt's reset removes anyway (I-067, I-253); a hand
    edit of PRODUCT.md is carried (I-109). Returns the commit."""
    sb = ctx.sandbox
    rel = f"{ISSUES_DIR}/{q.feature}.md"
    marker = f"[scio:question:{q.question_id}]"

    def apply() -> str:
        if (found := find_commit(sb, marker)) is not None:
            return found
        switch_clean(ctx, plan.branch)
        path = f"{sb.root}/{rel}"
        text = sb.read_text(path) if sb.exists(path) else ""
        if questions.marker(q) not in text:
            sb.write_text(path, (text.rstrip("\n") + "\n\n" if text.strip() else "") + body + "\n")
        _git(ctx, "add", "--", rel)
        if git_out(sb, "diff", "--cached", "--name-only", "--", rel):
            _git(ctx, "commit", "-q", "-m", f"chore: {q.question_id} design question {marker}")
        return head_sha(sb)

    sha: str = run_effect(
        ctx.effects,
        thread_id=ctx.thread_id,
        node="feature",
        intent=f"question-file:{q.question_id}",
        apply=apply,
        probe=lambda: find_commit(sb, marker),
    )
    return sha


def read_answer(ctx: RunContext, run: FeatureRun) -> tuple[str | None, str, list[str]]:
    """The owner's answer to a parked run's question (ADR 0020 decision 3): the first
    ``answer:`` comment after the question on the feature's issue with GitHub, else the
    workspace's answer file. Returns the answer (None while unanswered), where it was read,
    and ledger notes. A failed read of the comments falls back to the file and is said; it
    does not stop the build."""
    qid = _qid(run)
    notes: list[str] = []
    gh, n = ctx.github, run.issue_number
    if gh is not None and n is not None:
        try:
            said = questions.parse_answer(gh.issue_comments(n), qid)
        except GitHubError as exc:
            said = None
            notes.append(
                f"{run.feature_id}: the comments of issue #{n} could not be read "
                f"({' '.join(str(exc).split())[:200]}); its answer file is read instead"
            )
        if said is not None:
            return said, f"issue #{n}", notes
    ws = answers_workspace(ctx)
    said = questions.read_answer_file(ws, qid)
    return said, str(questions.answer_path(ws, qid)), notes


def pick_up_answers(
    ctx: RunContext, state: ProductBuildState
) -> tuple[list[FeatureRun], list[LedgerEntry]]:
    """Read the answers to the milestone's parked features (ADR 0020 decision 4). A parked
    run with an answer becomes what #137's ``retry: <answer>`` records, its question kept, so
    :func:`owner_answers` puts both into the next attempt's task and the feature is buildable
    again as attempt n+1. A parked run without one stays parked. Returns the runs and the
    ledger lines."""
    runs = list(state.feature_runs)
    entries: list[LedgerEntry] = []
    for run in state.parked_runs():
        qid = _qid(run)
        said, where, notes = read_answer(ctx, run)
        entries += [fact(n) for n in notes]
        if said is None:
            continue
        answered = run.model_copy(update={"status": "failed", "decision": "retry", "answer": said})
        at = max(i for i, r in enumerate(runs) if r.thread_id == run.thread_id)
        runs[at] = answered
        entries.append(
            fact(
                f"{run.feature_id}: the answer to {qid} was received ({where}): {said[:200]}; "
                f"attempt {run.attempt + 1} starts with it in its task (ADR 0020, #137)",
                source=Role.HUMAN,
            )
        )
        failed = _post_received(ctx, answered)
        entries += [fact(line) for line in failed]
        if ctx.github is not None and answered.issue_number is not None and not failed:
            entries.append(
                fact(
                    f"issue #{answered.issue_number}: the answer to {qid} is acknowledged and "
                    f"the label {questions.QUESTION_LABEL} is off"
                )
            )
    return runs, entries


def task_thread_state(
    ctx: RunContext, saver: BaseCheckpointSaver | None, thread_id: str
) -> SCIOState | None:
    """The last checkpointed state of a feature attempt's task-graph thread, or None."""
    config = {"configurable": {"thread_id": thread_id}}

    def read(cp: BaseCheckpointSaver) -> dict[str, Any]:
        graph: Any = build_graph(None).compile(checkpointer=cp)
        return dict(graph.get_state(config).values)

    if saver is not None:
        values = read(saver)
    else:
        with open_checkpointer(ctx.settings.checkpoint_dsn) as opened:
            values = read(opened)
    return SCIOState.model_validate(values) if values else None


def _is_ancestor(ctx: RunContext, older: str, newer: str) -> bool:
    """``older`` is ``newer`` or one of its ancestors; False when either is not a commit."""
    r = ctx.sandbox.exec(["git", "merge-base", "--is-ancestor", older, newer], timeout_s=30)
    return r.ok


def verified_start(
    ctx: RunContext,
    saver: BaseCheckpointSaver | None,
    state: ProductBuildState,
    plan: MilestonePlan,
    feature_id: str,
    task: TaskSpec,
) -> tuple[VerifiedStart | None, list[str]]:
    """Where a new attempt of ``feature_id`` starts (issue #119). After a ``retry``, the
    newest commit that a retried attempt's ``git_checkpoint`` made, read from that attempt's
    own checkpointed state: a feature's ``commit_sha`` is set by that node alone, after a
    passing verify. The features committed up to it are carried as passing. Only features
    whose ids come from the acceptance criteria are carried (the planner's own ids may mean
    something else next time), and only while the criteria are the ones the attempt built.

    The commit must sit on the milestone branch's head: the milestone branch takes a feature
    only by fast-forward or merge once the whole feature has passed, and a head that moved
    since (a hand edit of PRODUCT.md committed at the stop) would make that fast-forward
    fail. Otherwise, and with no verified commit, the attempt starts from the head, as
    before. Returns the start (None: the head) and notes for the ledger."""
    stable = {f.id for f in features_from_acceptance(task.acceptance)}
    for run in retried_runs(state, feature_id, plan.id):
        inner = task_thread_state(ctx, saver, run.thread_id)
        if inner is None:
            continue
        if inner.task.acceptance != task.acceptance:
            return None, [
                f"{feature_id}: its acceptance criteria changed since attempt {run.attempt}, so "
                "its verified commits are not carried; this attempt starts from the head of "
                f"{plan.branch} (issue #119)"
            ]
        committed = [f for f in inner.feature_list if f.commit_sha and f.id in stable]
        if not committed:
            continue  # nothing verified in this attempt: an earlier retried one may have
        shas = list(dict.fromkeys(str(f.commit_sha) for f in committed))
        newest = next((s for s in shas if all(_is_ancestor(ctx, o, s) for o in shas)), None)
        head = git_out(ctx.sandbox, "rev-parse", plan.branch)
        if newest is None or not _is_ancestor(ctx, head, newest):
            what = f"commit {newest[:12]}" if newest else "commits"
            return None, [
                f"{feature_id}: attempt {run.attempt}'s verified {what} "
                f"({', '.join(f.id for f in committed)}) is not on top of {plan.branch} at "
                f"{head[:12]}, so this attempt starts from the head (issue #119)"
            ]
        return VerifiedStart(newest, run.attempt, committed), []
    return None, []


def issue_title(f: ProductFeature) -> str:
    return f"{f.id}: {f.description}"


def issue_body(spec: ProductSpec, plan: MilestonePlan, f: ProductFeature, tier: str) -> str:
    lines = [
        f"Feature {f.id} of **{spec.title}** (`{spec.name}`), milestone {plan.id}: {plan.title}.",
        "",
        "## Acceptance criteria",
        *[f"- [ ] {a}" for a in f.acceptance],
        "",
        f"Tier: {tier}. Built by `scio build`; progress in `.scio/product/progress.json`.",
        "",
        f"<!-- scio:feature:{f.id} -->",
    ]
    return "\n".join(lines) + "\n"


def render_milestone_pr_body(state: ProductBuildState, spec: ProductSpec) -> str:
    plan = state.milestone
    assert plan is not None
    rows: list[str] = []
    closes: list[str] = []
    for mf in plan.features:
        f = _feature(spec, mf.id)
        run = state.latest_run(mf.id)
        status: str = run.status if run else "not run"
        if run is not None and run.question_id and run.status in ("parked", "skipped"):
            status += f" (question {run.question_id} unanswered)"  # ADR 0020
        commit = (run.commit_sha or "-")[:12] if run else "-"
        usd = f"${run.usd:.4f}" if run else "-"
        esc = f"{run.escalations_resolved}/{run.escalations}" if run else "-"
        rows.append(
            f"| {f.id} {f.description} | {mf.tier.value} | {status} | {commit} | {usd} | {esc} |"
        )
        if (n := state.issues.get(mf.id)) is not None:
            # A skipped feature is deferred, not delivered: its issue stays open for the
            # milestone that builds it (I-116).
            passed = run is not None and run.status == "passed"
            closes.append(f"Closes #{n}" if passed else f"Refs #{n} ({f.id} deferred, not closed)")
    gate = state.last_gate
    gate_line = (
        f"{gate.verdict}: {gate.reasoning[:400]}" if gate is not None else "(no gate verdict)"
    )
    integration = state.integration or "(integration checks not run)"
    # this milestone's runs only: a deferred feature's earlier attempts belong to theirs (I-116)
    runs = state.milestone_runs()
    attempts = len(runs)
    text = "\n".join(
        [
            "## Summary",
            f"Milestone {plan.id}: {plan.title}. {len(plan.features)} feature(s) built by "
            f"`scio build` on branch `{plan.branch}`, each through the task graph with its tier "
            "pinned; integration checks and the Opus milestone gate ran on the merged branch.",
            "",
            *closes,
            "",
            "## Plan vs. done",
            "| Feature | Tier | Status | Commit | Cost | Escalations resolved/total |",
            "|---|---|---|---|---:|---|",
            *rows,
            "",
            "## Test evidence",
            # the verdict of every check, from the one reader the merge stop uses (#156):
            # the raw report below is cut at 3000 characters and can lose the last checks
            *(f"- {line}" for line in check_lines(integration_verdicts(state.integration))),
            "",
            "```",
            integration[:3000],
            "```",
            "",
            "## Milestone gate",
            gate_line,
            "",
            "## Cost",
            f"Features: ${sum(r.usd for r in runs):.4f} over {attempts} run(s) · "
            f"orchestrator: ${state.budgets.usd_used:.4f} · product total so far: "
            f"${total_usd(state):.4f}",
            "",
            "## Risk notes",
            "Human merge required; `progress.json` is updated on `main` after the merge.",
            "",
        ]
    )
    return text


# ---------- nodes ----------


def load(ctx: RunContext) -> Node:
    def node(state: ProductBuildState) -> dict[str, Any]:
        sb = ctx.sandbox
        root = sb.root
        if not sb.exists(f"{root}/{PRODUCT_MD}") or not sb.exists(f"{root}/{PROGRESS_PATH}"):
            return _halt(
                ctx,
                "load_failed",
                f"{PRODUCT_MD} or {PROGRESS_PATH} missing in {root}; run scio new first",
            )
        if not sb.exists(f"{root}/.git"):
            return _halt(ctx, "load_failed", f"{root} is not a git repository")
        try:
            spec = parse_product_md(sb.read_text(f"{root}/{PRODUCT_MD}"))
        except ValueError as exc:
            return _halt(ctx, "load_failed", f"PRODUCT.md unreadable: {exc}")
        # The product's declared stack is the profile every command comes from (M10).
        try:
            ctx.adopt_toolchain(get_toolchain(spec.stack))
        except KeyError as exc:
            return _halt(ctx, "load_failed", f"PRODUCT.md names an unknown stack: {exc}")
        progress = _read_progress(ctx)
        notes = progress.sync_features(spec)
        entries = [fact(n) for n in notes]
        if notes:
            _write_progress(ctx, progress)
        # A product bootstrapped before I-107 may still promise tools its profile does not
        # use; the build runs the profile's, so it says so instead of diverging silently.
        _, bar_notes = ctx.toolchain.resolve_quality_bar(spec.quality_bar)
        entries += [
            fact(f"{n}; this build runs the profile's tools, so edit PRODUCT.md to match")
            for n in bar_notes
        ]
        if progress.bootstrap_commit:
            r = sb.exec(["git", "cat-file", "-e", progress.bootstrap_commit], timeout_s=30)
            if not r.ok:
                return _halt(
                    ctx, "load_failed", f"bootstrap commit {progress.bootstrap_commit[:12]} absent"
                )
        entries.append(
            fact(
                f"loaded {spec.name}: {len(spec.features)} features, "
                f"{len(progress.open_feature_ids())} open, "
                f"{len(progress.milestones)} milestone(s) done"
            )
        )
        # Which sandbox this build runs in and why (M9): Docker by default when it is there;
        # a local fallback says what it does not enforce.
        entries.append(fact(product_sandbox_backend(ctx.settings, ctx.toolchain)[1]))
        # The install phase (M9): the product environment with the approved dependencies,
        # network open for this step only; every later command runs inside it, offline.
        try:
            entries.append(fact(product_env(ctx, spec)))
        except RuntimeError as exc:
            return _halt(ctx, "load_failed", f"install phase: {exc}")
        return {"spec": spec, "phase": "plan", "ledger": entries}

    return node


def after_load(state: ProductBuildState) -> Literal["plan", "halt"]:
    return "halt" if state.exit_reason is not None else "plan"


def plan_milestone(ctx: RunContext) -> Node:
    def node(state: ProductBuildState) -> dict[str, Any]:
        assert state.spec is not None
        progress = _read_progress(ctx)
        try:
            spec, reread = reread_product_md(ctx, state.spec, progress)
        except ProductMdUnreadable as exc:  # never plan from the spec loaded earlier (I-148)
            return _halt(
                ctx,
                "load_failed",
                f"{exc}; nothing was planned. Fix PRODUCT.md, then run scio build again",
            )
        open_features = _open_features(spec, progress)
        if not open_features:
            return {
                "spec": spec,
                "phase": "done",
                "milestone": None,
                "ledger": [
                    *(fact(n) for n in reread),
                    fact("every feature in PRODUCT.md is done; nothing to plan"),
                ],
            }
        number = progress.next_milestone_number()
        # A milestone planned before, by a thread that crashed or halted inside it, keeps its
        # plan: a second planner call retitled graphcalc's M2, which duplicated its GitHub
        # milestone (S7, I-149). Reused only while it is still what the normaliser would
        # allow, the first open features in PRODUCT.md order (I-046): a feature inserted
        # ahead of them at a stop is planned first, not left for a later milestone.
        stored = stored_plan(ctx, number)
        open_order = [f.id for f in open_features]
        if stored is not None and stored.feature_ids() == open_order[: len(stored.features)]:
            # what the thread that planned it already did is not done again (I-165)
            imported, notes = earlier_runs(ctx, stored, progress, state.feature_runs)
            started = _start_milestone(
                ctx,
                spec,
                progress,
                stored,
                [fact(n) for n in reread]
                + [
                    fact(
                        f"{stored.id} was planned before (its plan is on {stored.branch}); "
                        f"reused: {stored.title}: "
                        + ", ".join(f"{f.id}@{f.tier.value}" for f in stored.features)
                        + " (I-149)"
                    )
                ]
                + [fact(n) for n in notes],
            )
            if imported:
                started["feature_runs"] = [*state.feature_runs, *imported]
            return started
        if stored is not None:
            reread = [
                *reread,
                f"the {stored.id} plan on {stored.branch} ({', '.join(stored.feature_ids())}) "
                "is no longer the first open features in PRODUCT.md order "
                f"({', '.join(open_order[: len(stored.features)])}); planning again (I-149)",
            ]
        done_lines = [
            f"- {m.id} {m.title}: {m.status}, features {', '.join(m.features)}"
            for m in progress.milestones
        ] or ["- none yet"]
        feature_lines = []
        for f in spec.features:
            rec = progress.feature(f.id)
            feature_lines.append(f"- {f.id} [{rec.status if rec else 'todo'}] {f.description}")
            feature_lines += [f"  - {a}" for a in f.acceptance]
        msg = "\n".join(
            [
                f"# Product: {spec.title} (package `{spec.name}`, stack `{spec.stack}`)",
                f"Vision: {spec.vision}",
                "",
                "## Milestones so far",
                *done_lines,
                "",
                "## Features (PRODUCT.md order)",
                *feature_lines,
                "",
                f"Open features: {', '.join(f.id for f in open_features)}",
                f"Propose milestone M{number}. Reply as JSON matching the schema.",
            ]
        )
        req = ctx.harness.build_request(
            "milestone_planner",
            system=ctx.prompts.get("milestone_planner").render(),
            messages=[Message.user(msg)],
            tags={"thread": ctx.thread_id, "milestone": f"M{number}"},
        )
        try:
            out: MilestonePlanOutput = ctx.harness.structured(req, MilestonePlanOutput).value
        except BudgetExceeded as exc:
            return _halt(ctx, "budget", f"budget exhausted at milestone planning: {exc}")
        # only here, on a plan the planner just returned: a reused plan (above) keeps what it
        # stored, so its unset depends_on is still the serial order (issue #157)
        plan, notes = normalise_milestone(
            out, open_features, number, parallel=ctx.settings.parallel_features > 1
        )
        entries = [fact(n) for n in reread] + [
            fact(
                f"{plan.id} {plan.title}: "
                + ", ".join(f"{f.id}@{f.tier.value}" for f in plan.features),
                source=Role.MILESTONE_PLANNER,
            )
        ]
        entries += [fact(n) for n in notes]
        return _start_milestone(ctx, spec, progress, plan, entries)

    return node


def earlier_runs(
    ctx: RunContext, plan: MilestonePlan, progress: ProgressFile, have: list[FeatureRun]
) -> tuple[list[FeatureRun], list[str]]:
    """This milestone's feature runs from the build threads that ran it before this one: the
    thread that recorded the last milestone (``merged`` carries a thread into the next one,
    S11) and the threads named for this milestone (``build-<product>-m<n>``, ``-r2``...).
    A new thread that reuses the stored plan takes them, so a feature that passed is not
    built again and a failed one goes on to its next attempt (I-165). A passed run counts only
    if its commit is on the milestone branch; otherwise it is kept as failed, for numbering.
    Returns the runs (oldest attempt first) and the notes for the ledger."""
    base = build_thread_id(progress.product, plan.number)
    names = [progress.build_thread, base, *(f"{base}-r{i}" for i in range(2, 10))]
    threads = [t for t in dict.fromkeys(names) if t and t != ctx.thread_id]
    known = {r.thread_id for r in have}
    found: dict[str, FeatureRun] = {}
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        graph: Any = build_product_build_graph(None, saver).compile(checkpointer=saver)
        for t in threads:
            values = graph.get_state({"configurable": {"thread_id": t}}).values
            if not values:
                continue
            for r in ProductBuildState.model_validate(values).feature_runs:
                if r.milestone == plan.id and r.feature_id in plan.feature_ids():
                    found.setdefault(r.thread_id, r)
    runs: list[FeatureRun] = []
    notes: list[str] = []
    for r in sorted(found.values(), key=lambda x: x.attempt):
        if r.thread_id in known:
            continue
        if r.status == "passed":
            on_branch = (
                bool(r.commit_sha)
                and ctx.sandbox.exec(
                    ["git", "merge-base", "--is-ancestor", str(r.commit_sha), plan.branch],
                    timeout_s=30,
                ).ok
            )
            if not on_branch:
                r = r.model_copy(update={"status": "failed", "exit_reason": "not merged"})
        runs.append(r)
    if runs:
        notes.append(
            f"{plan.id} ran before in this build: "
            + ", ".join(f"{r.feature_id} a{r.attempt} {r.status}" for r in runs)
            + "; passed features are not built again (I-165)"
        )
    return runs, notes


def plan_path(plan_id: str) -> str:
    """Where a milestone's plan is committed on its branch (I-149)."""
    return f"{MILESTONES_DIR}/{plan_id}-plan.json"


def stored_plan(ctx: RunContext, number: int) -> MilestonePlan | None:
    """The plan an earlier build thread made for milestone ``number``, read from the plan
    file committed on its branch; None when there is no branch, no file or no valid plan."""
    branch = f"milestone/{number}"
    if not _branch_exists(ctx, branch):
        return None
    r = ctx.sandbox.exec(["git", "show", f"{branch}:{plan_path(f'M{number}')}"], timeout_s=30)
    if not r.ok:
        return None
    try:
        plan = MilestonePlan.model_validate_json(r.stdout)
    except ValueError:
        return None
    return plan if plan.number == number and plan.branch == branch else None


def _start_milestone(
    ctx: RunContext,
    spec: ProductSpec,
    progress: ProgressFile,
    plan: MilestonePlan,
    entries: list[LedgerEntry],
) -> dict[str, Any]:
    """The milestone branch, the install phase, and the bookkeeping commits for ``plan``
    (planned now or reused), then on to its issues."""
    deferred = [
        fid
        for fid in plan.feature_ids()
        if (rec := progress.feature(fid)) is not None and rec.status == "skipped"
    ]
    if deferred:
        entries.append(
            fact(f"deferred by a skip, planned again in {plan.id}: {', '.join(deferred)} (I-116)")
        )

    # The milestone branch from main. `run_effect` reads the probe only after a crash inside
    # this effect, so on a new thread `apply` runs even when the branch exists: it must not
    # check out main, which a halted attempt's edits block (I-164).
    def apply() -> str:
        if not _branch_exists(ctx, plan.branch):
            _git(ctx, "branch", plan.branch, "main")
        return git_out(ctx.sandbox, "rev-parse", plan.branch)

    sha = run_effect(
        ctx.effects,
        thread_id=ctx.thread_id,
        node="plan_milestone",
        intent=f"branch:{plan.branch}",
        apply=apply,
        probe=lambda: (
            git_out(ctx.sandbox, "rev-parse", plan.branch)
            if _branch_exists(ctx, plan.branch)
            else None
        ),
    )
    entries.append(fact(f"branch {plan.branch} at {sha[:12]}"))
    # The install phase's manifest and lockfile changes are committed on the new branch
    # before any feature's reset can delete them (I-085). A halted attempt's leftovers on its
    # own branch refused a plain checkout here (I-253): they are dropped, and what this
    # thread wrote and commits below (the progress sync, the install's files) is carried.
    entries += dropped_facts(switch_clean(ctx, plan.branch, bookkeeping=True), plan.id)
    try:
        product_env(ctx, spec)
    except RuntimeError as exc:
        return _halt(ctx, "load_failed", f"install phase: {exc}")
    installed = commit_install(ctx, plan, "plan_milestone")
    if installed:
        entries.append(fact(f"install phase changes committed at {installed[:12]}"))
    synced = commit_progress_sync(ctx, plan, "plan_milestone")
    if synced:
        entries.append(fact(f"progress.json sync with PRODUCT.md committed at {synced[:12]}"))
    # The plan itself, so a later thread that plans this milestone again reuses it (I-149).
    rel = plan_path(plan.id)
    text = plan.model_dump_json(indent=1) + "\n"
    path = f"{ctx.sandbox.root}/{rel}"
    if not ctx.sandbox.exists(path) or ctx.sandbox.read_text(path) != text:
        _write(ctx.sandbox, rel, text)  # a reused plan is not rewritten (I-158)
    # one marker per distinct plan: a reused plan finds its commit, a plan made again gets one
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    recorded = _commit_changed(
        ctx,
        plan,
        "plan_milestone",
        f"plan-{digest}",
        f"record the {plan.id} plan",
        lambda p: p == rel,
    )
    if recorded:
        entries.append(fact(f"{plan.id} plan committed at {recorded[:12]} ({rel})"))
    return {
        "spec": spec,
        "milestone": plan,
        "issues": {},
        "integration": None,
        "integration_ok": None,
        "last_gate": None,
        "pr": None,
        "merged_commit": None,
        "phase": "issues",
        "ledger": entries,
        **ctx.budget_update(),
    }


def after_plan(state: ProductBuildState) -> Literal["issues", "release", "halt"]:
    """Every feature done already (a build started after the last milestone merged with
    ``merge and stop``) goes to the release gate, which ends at once if the version is
    already tagged."""
    if state.exit_reason is not None:
        return "halt"
    return "release" if state.phase == "done" else "issues"


def issues(ctx: RunContext) -> Node:
    """A GitHub milestone and one issue per feature, idempotent by title; offline they are
    files under ``.scio/product/issues/`` committed on the milestone branch."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, plan = state.spec, state.milestone
        assert spec is not None and plan is not None
        entries: list[Any] = []
        numbers: dict[str, int] = {}
        gh = ctx.github
        if gh is not None:
            milestone_title = f"{plan.id}: {plan.title}"
            # The id is the milestone's identity on GitHub, not its title: a plan made again
            # without a stored plan (a branch from before I-149) may be retitled, and its
            # issues still belong in the milestone created first (S7, I-149).
            found = gh.find_milestone_by_prefix(f"{plan.id}: ")
            if found is not None and found[1] != milestone_title:
                entries.append(
                    fact(
                        f"GitHub milestone #{found[0]} {found[1]!r} is {plan.id}'s; its issues "
                        f"go there, not into a new {milestone_title!r} (I-149)"
                    )
                )
                milestone_title = found[1]
            run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="issues",
                intent=f"milestone:{plan.id}",
                apply=lambda: gh.ensure_milestone(milestone_title, f"Product {spec.title}"),
                probe=lambda: gh.find_milestone(milestone_title),
            )
            for mf in plan.features:
                f = _feature(spec, mf.id)
                title = issue_title(f)
                body = issue_body(spec, plan, f, mf.tier.value)

                def create(t: str = title, b: str = body) -> int:
                    return gh.ensure_issue(
                        title=t, body=b, milestone=milestone_title, labels=("product-mode",)
                    ).number

                def find(t: str = title) -> int | None:
                    found = gh.find_issue(t)
                    return found.number if found else None

                number = run_effect(
                    ctx.effects,
                    thread_id=ctx.thread_id,
                    node="issues",
                    intent=f"issue:{plan.id}:{f.id}",
                    apply=create,
                    probe=find,
                )
                numbers[f.id] = int(number)
            entries.append(
                fact(
                    f"GitHub milestone {milestone_title!r} and issues "
                    + ", ".join(f"{k} #{v}" for k, v in numbers.items())
                )
            )
        else:
            sb = ctx.sandbox
            _git(ctx, "checkout", "-q", plan.branch)
            paths: list[str] = []
            for mf in plan.features:
                f = _feature(spec, mf.id)
                rel = f"{ISSUES_DIR}/{f.id}.md"
                text = f"# {issue_title(f)}\n\n{issue_body(spec, plan, f, mf.tier.value)}"
                run_effect(
                    ctx.effects,
                    thread_id=ctx.thread_id,
                    node="issues",
                    intent=f"issue-file:{plan.id}:{f.id}",
                    apply=partial(_write, sb, rel, text),
                    probe=partial(_exists, sb, rel),
                )
                paths.append(rel)
            marker = f"[scio:issues:{plan.id}]"

            def commit() -> str:
                _git(ctx, "add", "-A", ISSUES_DIR)
                status = git_out(sb, "status", "--porcelain", ISSUES_DIR)
                if status:
                    _git(ctx, "commit", "-q", "-m", f"chore: {plan.id} feature issues {marker}")
                return head_sha(sb)

            run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="issues",
                intent=f"issues-commit:{plan.id}",
                apply=commit,
                probe=lambda: find_commit(sb, marker),
            )
            entries.append(fact(f"offline: {len(paths)} issue files committed on {plan.branch}"))
        return {"issues": numbers, "phase": "feature", "ledger": entries}

    return node


def feature(ctx: RunContext, saver: BaseCheckpointSaver | None) -> Node:
    """Run the next open feature of the milestone through the task graph on its own thread.

    The thread id is deterministic per attempt, so a crash mid-feature resumes the same
    subgraph; its ``merge_wait`` is answered by the orchestrator (the milestone PR is the
    human's stop). An attempt that ends with a design question parks the feature: its own
    interrupt is closed, the question goes to the feature's issue, and the build goes on with
    the milestone's other features (ADR 0020). Any other pause or failed exit stops here for
    one human decision: ``retry`` (a new attempt; ``retry: <answer>`` carries the owner's
    answer, with the question it answers, into its task, issue #137), ``skip``, or anything
    else to stop the build. ``skip`` defers the feature: this milestone goes on without it,
    it stays open in ``progress.json`` and the next milestone plans it again; only removing
    it from ``PRODUCT.md`` drops it (I-116).
    """

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, plan = state.spec, state.milestone
        assert spec is not None and plan is not None
        feat = state.next_feature()
        if feat is None:
            return {"phase": "integrate", **_fact("all milestone features passed or skipped")}
        product_env(ctx, spec)  # a resumed process has no environment yet (M9)
        # ADR 0018: features the plan marks independent build at once, each in its own
        # worktree; with SCIO_PARALLEL_FEATURES=1 (the default) this is never taken.
        if parallel_refused(ctx) is None:
            batch = state.ready_batch(ctx.settings.parallel_features)
            if len(batch) > 1:
                return _run_batch(ctx, saver, state, spec, plan, batch)
        previous = state.latest_run(feat.id)
        attempt = previous.attempt + 1 if previous is not None else 1
        thread = f"{ctx.thread_id}-{feat.id.lower()}-a{attempt}"
        tier = feat.tier.value
        fctx = feature_context(ctx, thread, tier)
        run = FeatureRun(
            feature_id=feat.id,
            thread_id=thread,
            attempt=attempt,
            tier=feat.tier,
            issue_number=state.issues.get(feat.id),
            milestone=plan.id,  # a skip finishes the feature in this milestone only (I-116)
        )
        entries: list[Any] = []
        try:
            if thread_started(fctx, saver):
                entries.append(fact(f"{feat.id}: resuming thread {thread} (attempt {attempt})"))
                # a paused node run's facts are lost, so the start is said again (#119)
                if (inner := task_thread_state(ctx, saver, thread)) is not None and (
                    line := started_line(feat.id, attempt, inner.task)
                ):
                    entries.append(fact(line))
                outcome = resume_graph(fctx, None, saver=saver)
            else:
                entries.append(fact(f"{feat.id}: starting thread {thread} at {tier}"))

                # A fresh attempt starts from the milestone branch with a clean tree: a
                # previous attempt that never passed verify leaves its edits uncommitted,
                # and git carries them across a checkout into the next feature's run (I-067),
                # or refuses the checkout over its own branch's commits (I-253).
                # A hand edit of PRODUCT.md made while the build waited survives the reset
                # and is committed on the milestone branch as bookkeeping, before the worker
                # can sweep it into a feature commit (I-109).
                entries += dropped_facts(switch_clean(ctx, plan.branch), feat.id)
                edit = commit_product_md_edit(ctx, plan, f"feature-{feat.id}-a{attempt}")
                if edit:
                    entries.append(fact(f"hand edit of PRODUCT.md committed at {edit[:12]}"))
                # A bug-fix feature's brief carries its linked bug issue (#120); the outer
                # ctx's client, since a feature context has none.
                bug_text, bug_notes = feature_bug_brief(
                    _feature(spec, feat.id), ctx.github, own_issue=state.issues.get(feat.id)
                )
                entries += [fact(n) for n in bug_notes]
                task = feature_task(
                    spec,
                    plan,
                    feat,
                    state.issues.get(feat.id),
                    repo_dir=state.product_dir,
                    linked_issues=bug_text,
                    answers=owner_answers(state, feat.id, plan.id),  # issue #137
                )
                # A retry keeps what the attempts before it committed after a passing verify:
                # the uncommitted leftovers are gone, the verified commits are not (#119).
                start, notes = verified_start(ctx, saver, state, plan, feat.id, task)
                entries += [fact(n) for n in notes]
                if start is not None:
                    task = start.carry_into(task, attempt)
                    entries.append(fact(start.line(feat.id, attempt, plan.branch)))
                outcome = run_graph(fctx, task, saver=saver)
            while outcome.paused and outcome.state.phase == "merge_wait":
                outcome = resume_graph(
                    fctx, f"merged into {plan.branch} by scio build", saver=saver
                )
        except HarnessError as exc:
            # A provider or harness failure inside one feature ends this attempt, recorded,
            # and the build gracefully; it never ends a product build as a traceback (I-100).
            # No interrupt here: a resumed node would re-run the failing call first (I-065).
            tokens, usd = fctx.spent()  # the attempt's thread, across processes (I-110)
            failed = run.model_copy(
                update={
                    "status": "failed",
                    "exit_reason": "error",
                    "usd": round(usd, 4),
                    "tokens": tokens,
                }
            )
            entries.append(
                fact(
                    f"{feat.id} attempt {attempt} failed: {type(exc).__name__}: {str(exc)[:300]}; "
                    f"the next `scio build` starts attempt {attempt + 1}"
                )
            )
            return {
                "feature_runs": [*state.feature_runs, failed],
                "exit_reason": "feature_failed",
                "phase": "halted",
                "ledger": entries,
                **ctx.budget_update(),
            }
        final = outcome.state
        if not outcome.paused and final.exit_reason is ExitReason.SUCCESS:
            feature_head = final.github.head_sha or head_sha(ctx.sandbox)
            branch = final.github.branch or ""

            def ff() -> str:
                _git(ctx, "checkout", "-q", plan.branch)
                _git(ctx, "merge", "-q", "--ff-only", branch)
                return head_sha(ctx.sandbox)

            def probe() -> str | None:
                r = ctx.sandbox.exec(
                    ["git", "merge-base", "--is-ancestor", feature_head, plan.branch], timeout_s=30
                )
                return git_out(ctx.sandbox, "rev-parse", plan.branch) if r.ok else None

            run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="feature",
                intent=f"ff:{plan.id}:{feat.id}:a{attempt}",
                apply=ff,
                probe=probe,
            )
            record = feature_run_from_state(run, final, status="passed")
            entries.append(
                fact(
                    f"{feat.id} passed at {tier} in {record.iterations} iteration(s), "
                    f"${record.usd:.4f}, {record.escalations} escalation(s); "
                    f"{plan.branch} fast-forwarded to {feature_head[:12]}"
                )
            )
            return {
                "feature_runs": [*state.feature_runs, record],
                "phase": "feature",
                "ledger": entries,
                **ctx.budget_update(),
            }

        # A design question parks the feature and the build goes on (ADR 0020), unless the
        # owner was already asked about this attempt at a stop: the reply answers that stop.
        asked = asked_question(final)
        if asked is not None and not decided_at_a_stop(ctx, saver, thread):
            record, tail, line = _park_record(fctx, saver, run, outcome, asked)
            entries.append(fact(line))
            entries += _ask(ctx, plan, record, tail)
            return {
                "feature_runs": [*state.feature_runs, record],
                "phase": "feature",
                "ledger": entries,
                **ctx.budget_update(),
            }
        # A pause the orchestrator cannot answer, or a non-success exit: one human decision.
        return _feature_decision(
            ctx, saver, state, feat, attempt, fctx, run, outcome, entries, state.feature_runs
        )

    return node


def _feature_decision(
    ctx: RunContext,
    saver: BaseCheckpointSaver | None,
    state: ProductBuildState,
    feat: MilestoneFeatureOutput,
    attempt: int,
    fctx: RunContext,
    run: FeatureRun,
    outcome: Any,
    entries: list[Any],
    before: list[FeatureRun],
) -> dict[str, Any]:
    """The one human decision on a feature that paused or exited without success:
    ``retry``, ``skip`` (I-116) or stop. ``before`` is the run list its record joins: the
    state's, plus the runs a batch finished in the same node (ADR 0018). ``retry: <answer>``
    records the answer with the question the attempt stopped with, and every later attempt
    of the feature in this milestone reads both in its task (issue #137)."""
    final = outcome.state
    thread = fctx.thread_id
    reason = final.exit_reason.value if final.exit_reason else "paused"
    # Read before the subgraph's interrupt is closed below. A node run that resumes this
    # stop re-runs the paused attempt first, so a stop reached before #137 reads it too.
    question = stop_question(final, feat.id, reason, attempt)
    answer = str(
        interrupt(
            {
                # I-116: a skip defers, it never drops; the question says so plainly.
                "question": f"Feature {feat.id} ({reason}, attempt {attempt}) needs a "
                "decision: reply 'retry' to run it again (add your answer after it, for "
                "example 'retry: <your answer>', and the next attempt's task carries it "
                "with the question this attempt stopped with); 'skip' to defer it: this "
                "milestone goes on without it, it stays open and the next milestone plans "
                "it again (the release waits for it; to drop it for good, remove it from "
                "PRODUCT.md); anything else to stop the build.",
                "feature": feat.id,
                "thread": thread,
                "exit_reason": reason,
                "inner": outcome.interrupt,
                "ledger_tail": [e.text for e in final.task_ledger[-5:]],
                "cost_usd": total_usd(state),
                "resume": _resume(ctx, "<retry[: your answer]|skip|stop>"),
            }
        )
    )
    if outcome.paused:  # close the subgraph's own interrupt with the same answer
        outcome = resume_graph(fctx, answer, saver=saver)
        final = outcome.state
    choice = answer.strip().lower()
    notes = [f"{feat.id} attempt {attempt}: human said {answer.strip()[:120]!r}"]
    if choice.startswith("retry"):
        # Only a retry carries this attempt's verified commits into the next one (issue #119),
        # and its answer, with the question it answers, into every later attempt (#137).
        update: dict[str, Any] = {"decision": "retry"}
        if said := retry_answer(answer):
            update |= {"question": question, "answer": said}
        record = feature_run_from_state(run, final, status="failed").model_copy(update=update)
        entries.append(decision(f"{feat.id} failed ({reason}); retrying", source=Role.HUMAN))
        return {
            "feature_runs": [*before, record],
            "human_notes": notes,
            "phase": "feature",
            "ledger": entries,
            **ctx.budget_update(),
        }
    if choice.startswith("skip"):
        record = feature_run_from_state(run, final, status="skipped").model_copy(
            update={"decision": "skip"}
        )
        entries.append(
            decision(
                f"{feat.id} skipped by human ({reason}): deferred to the next milestone, "
                "still open (I-116)",
                source=Role.HUMAN,
            )
        )
        return {
            "feature_runs": [*before, record],
            "human_notes": notes,
            "phase": "feature",
            "ledger": entries,
            **ctx.budget_update(),
        }
    record = feature_run_from_state(run, final, status="failed").model_copy(
        update={"decision": "stop"}
    )
    entries.append(decision(f"{feat.id} failed ({reason}); build stopped", source=Role.HUMAN))
    return {
        "feature_runs": [*before, record],
        "human_notes": notes,
        "exit_reason": "feature_failed",
        "phase": "halted",
        "ledger": entries,
        **ctx.budget_update(),
    }


@dataclass
class _BatchJob:
    feat: MilestoneFeatureOutput
    attempt: int
    tree: Path
    fctx: RunContext
    run: FeatureRun


def _run_batch(
    ctx: RunContext,
    saver: BaseCheckpointSaver | None,
    state: ProductBuildState,
    spec: ProductSpec,
    plan: MilestonePlan,
    batch: list[MilestoneFeatureOutput],
) -> dict[str, Any]:
    """Build ``batch`` at once, each feature in its own worktree from the milestone head
    (ADR 0018), then merge the ones that passed onto the milestone branch in PRODUCT.md order.
    A merge that conflicts or turns the suite red is undone; that feature's next attempt runs
    from the new head. Every feature that ends with a design question parks (ADR 0020). A
    feature that halts without one gets the usual human decision, one per node run
    (guardrail 29): every subgraph is checkpointed and every merge checks whether it already
    happened (I-164), so the node re-run that the answer starts repeats neither. Worktrees are
    removed only once the node returns."""
    prepare_shared_git(ctx)
    misplaced = drop_misplaced_worktrees(ctx)  # `git clean -fd` keeps a nested worktree
    # the product tree: the milestone branch, nothing left over (I-253); a hand edit of
    # PRODUCT.md survives and is committed (I-109)
    dropped = switch_clean(ctx, plan.branch)
    entries: list[Any] = [fact(line) for line in misplaced]
    entries += dropped_facts(dropped, "batch")
    edit = commit_product_md_edit(ctx, plan, f"batch-{'-'.join(f.id for f in batch)}")
    if edit:
        entries.append(fact(f"hand edit of PRODUCT.md committed at {edit[:12]}"))
    base = git_out(ctx.sandbox, "rev-parse", plan.branch)
    jobs: list[_BatchJob] = []
    for f in batch:
        previous = state.latest_run(f.id)
        attempt = previous.attempt + 1 if previous is not None else 1
        thread = f"{ctx.thread_id}-{f.id.lower()}-a{attempt}"
        tree = ensure_worktree(ctx, thread, base)
        fctx = in_worktree(feature_context(ctx, thread, f.tier.value), tree, ctx.sandbox.python)
        run = FeatureRun(
            feature_id=f.id,
            thread_id=thread,
            attempt=attempt,
            tier=f.tier,
            issue_number=state.issues.get(f.id),
            milestone=plan.id,
        )
        jobs.append(_BatchJob(f, attempt, tree, fctx, run))
    entries.append(
        fact(
            f"{len(jobs)} features at once from {plan.branch} at {base[:12]}: "
            + ", ".join(f"{j.feat.id} ({j.fctx.thread_id})" for j in jobs)
            + " (ADR 0018)"
        )
    )
    # Each new attempt's brief carries its feature's linked bug issue (#120), read here, once,
    # with the outer ctx's client (a feature context has none).
    briefs: dict[str, str | None] = {}
    for job in jobs:
        if not thread_started(job.fctx, saver):
            briefs[job.feat.id], notes = feature_bug_brief(
                _feature(spec, job.feat.id), ctx.github, own_issue=state.issues.get(job.feat.id)
            )
            entries += [fact(n) for n in notes]

    def one(job: _BatchJob) -> Any:
        try:
            if thread_started(job.fctx, saver):
                outcome = resume_graph(job.fctx, None, saver=saver)
            else:
                task = feature_task(
                    spec,
                    plan,
                    job.feat,
                    state.issues.get(job.feat.id),
                    repo_dir=str(job.tree),
                    linked_issues=briefs.get(job.feat.id),
                    answers=owner_answers(state, job.feat.id, plan.id),  # issue #137
                ).model_copy(update={"base_branch": base})  # a SHA: one branch, one worktree
                outcome = run_graph(job.fctx, task, saver=saver)
            while outcome.paused and outcome.state.phase == "merge_wait":
                outcome = resume_graph(
                    job.fctx, f"merged into {plan.branch} by scio build", saver=saver
                )
            return outcome
        except HarnessError as exc:  # one feature's failure ends its attempt, not the batch
            return exc

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        outcomes = list(pool.map(one, jobs))

    done: list[FeatureRun] = []
    failed_hard = False
    halted: tuple[_BatchJob, Any] | None = None
    parked: list[tuple[FeatureRun, list[str]]] = []  # asked once the merges are done
    for job, outcome in zip(jobs, outcomes, strict=True):
        fid = job.feat.id
        if isinstance(outcome, HarnessError):
            tokens, usd = job.fctx.spent()
            done.append(
                job.run.model_copy(
                    update={"status": "failed", "exit_reason": "error", "usd": round(usd, 4),
                            "tokens": tokens}
                )
            )  # fmt: skip
            entries.append(
                fact(
                    f"{fid} attempt {job.attempt} failed: {type(outcome).__name__}: "
                    f"{str(outcome)[:300]}; the next `scio build` starts attempt {job.attempt + 1}"
                )
            )
            failed_hard = True
            continue
        final = outcome.state
        if outcome.paused or final.exit_reason is not ExitReason.SUCCESS:
            # every question parks (ADR 0020), unless a stop already asked about this attempt
            asked = asked_question(final)
            if asked is not None and not decided_at_a_stop(ctx, saver, job.fctx.thread_id):
                record, tail, line = _park_record(job.fctx, saver, job.run, outcome, asked)
                done.append(record)
                parked.append((record, tail))
                entries.append(fact(line))
                continue
            halted = halted or (job, outcome)  # the first, in plan order; the rest wait
            continue
        head = final.github.head_sha or git_out(job.fctx.sandbox, "rev-parse", "HEAD")
        merged = merge_feature(ctx, plan, fid, job.attempt, final.github.branch or "", head)
        record = feature_run_from_state(job.run, final, status="passed")
        if merged["ok"]:
            done.append(record)
            entries.append(
                fact(
                    f"{fid} passed at {job.feat.tier.value} in {record.iterations} "
                    f"iteration(s), ${record.usd:.4f}; {plan.branch} {merged['how']}"
                )
            )
        else:
            done.append(record.model_copy(update={"status": "failed", "exit_reason": "merge"}))
            entries.append(
                fact(
                    f"{fid} passed in its worktree; its merge onto {plan.branch}: "
                    f"{merged['how']}. The merge is undone, and attempt {job.attempt + 1} runs "
                    f"alone from the new head"
                )
            )
    unmerged = [r.feature_id for r in done if r.exit_reason == "merge"]
    if unmerged:  # `ready_batch` reads the runs: no batch after this one (issue #157)
        entries.append(
            fact(
                f"a batch merge failed for {', '.join(unmerged)}: the rest of {plan.id} builds "
                "serially"
            )
        )
    # Before a decision's interrupt, which ends this node run: the node re-run that its answer
    # starts parks these again, and every ask checks the world first, so none is asked twice.
    # Offline, after the merges: the question commits move the milestone head.
    for record, tail in parked:
        entries += _ask(ctx, plan, record, tail)
    before = [*state.feature_runs, *done]
    if failed_hard:
        result: dict[str, Any] = {
            "feature_runs": before,
            "exit_reason": "feature_failed",
            "phase": "halted",
            "ledger": entries,
            **ctx.budget_update(),
        }
    elif halted is not None:
        job, outcome = halted
        result = _feature_decision(
            ctx, saver, state, job.feat, job.attempt, job.fctx, job.run, outcome, entries, before
        )
    else:
        result = {
            "feature_runs": before,
            "phase": "feature",
            "ledger": entries,
            **ctx.budget_update(),
        }
    recorded = {r.thread_id for r in result["feature_runs"]}
    for job in jobs:  # a halted feature not decided yet keeps its worktree for the next run
        if job.fctx.thread_id in recorded and (left := remove_worktree(ctx, job.tree)):
            result["ledger"] = [*result["ledger"], fact(left)]
    return result


def after_feature(state: ProductBuildState) -> Literal["answers", "halt"]:
    """Every feature pass, and the gate, comes after the ``answers`` node (ADR 0020)."""
    return "halt" if state.exit_reason is not None else "answers"


def _route_features(
    state: ProductBuildState,
) -> Literal["feature", "questions_wait", "integrate"]:
    """A buildable feature first; else the open questions; else the milestone's checks."""
    if state.next_feature() is not None:
        return "feature"
    return "questions_wait" if state.parked_runs() else "integrate"


def answers(ctx: RunContext) -> Node:
    """Before every feature pass and before the gate: read the answers to the milestone's
    parked features (ADR 0020 decision 4), then route. A node of its own, with no interrupt:
    a node that asks the human (a feature's decision, ``questions_wait``) runs again from the
    top when it is answered, and an answer read there would change which feature it decides."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        plan = state.milestone
        assert plan is not None
        entries = retry_github_posts(ctx, state)  # what failed on an earlier pass
        runs, read = pick_up_answers(ctx, state)
        entries += read
        now = state.model_copy(update={"feature_runs": runs})
        route = _route_features(now)
        if route == "questions_wait":
            # The stop's own node run loses its facts while it waits, so they are said here.
            entries.append(
                fact(
                    f"{plan.id} waits at questions_wait: nothing else in it can build, and "
                    + ", ".join(
                        f"{r.question_id} ({issue_link(ctx, now, r.feature_id)})"
                        for r in now.parked_runs()
                    )
                    + " wait for an answer (ADR 0020)"
                )
            )
        elif route == "integrate":
            entries.append(fact("all milestone features passed or skipped"))
        return {"feature_runs": runs, "phase": route, "ledger": entries}

    return node


def after_answers(state: ProductBuildState) -> Literal["feature", "questions_wait", "integrate"]:
    return _route_features(state)


def _open_question(ctx: RunContext, state: ProductBuildState, run: FeatureRun) -> dict[str, Any]:
    qid = _qid(run)
    return {
        "feature": run.feature_id,
        "attempt": run.attempt,
        "question_id": qid,
        "question": run.question or "",
        "issue": run.issue_number,
        "link": issue_link(ctx, state, run.feature_id),
        "answer_file": str(questions.answer_path(answers_workspace(ctx), qid)),
    }


def questions_wait(ctx: RunContext) -> Node:
    """The milestone's one stop for its open questions (ADR 0020 decision 5), reached only
    when nothing else in it can build. ``proceed`` defers every parked feature as a ``skip``
    does (I-116; the gate does not judge it, #140); ``stop`` ends the build; any other reply,
    and a rerun of ``scio build``, reads the answers again and goes on if one came, or waits
    here again. Nothing is read before the reply: an answer that arrived meanwhile must not
    override an explicit ``proceed`` or ``stop``."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        plan = state.milestone
        assert plan is not None
        parked = state.parked_runs()
        listed = [_open_question(ctx, state, r) for r in parked]
        lines = [
            f"- {q['question_id']} ({q['feature']} attempt {q['attempt']}): "
            f"{' '.join(str(q['question']).split())[:300]} [{q['link']}]"
            for q in listed
        ]
        reply = str(
            interrupt(
                {
                    "question": f"Milestone {plan.id} waits for the answers to {len(listed)} "
                    "design question(s); nothing else in it can build:\n"
                    + "\n".join(lines)
                    + f"\nAnswer each on its issue with a comment that starts with "
                    f"'{questions.ANSWER_PREFIX}', or from the SCIO dashboard (offline: its "
                    "answer file), then reply anything, or run scio build again: the build "
                    "reads the answers and goes on. Reply 'proceed' to defer the parked "
                    "features, as a skip does (each stays open and the next milestone plans "
                    "it again), and go on to the gate; 'stop' to end the build.",
                    "questions": listed,
                    "cost_usd": total_usd(state),
                    "resume": _resume(ctx, "<proceed|stop|anything else: read the answers>"),
                }
            )
        )
        choice = reply.strip().lower()
        notes = [f"{plan.id} questions: {reply.strip()[:120]}"]
        if choice.startswith("proceed"):
            ids = {r.thread_id for r in parked}
            runs = [
                r.model_copy(update={"status": "skipped", "decision": "skip"})
                if r.thread_id in ids
                else r
                for r in state.feature_runs
            ]
            entries: list[LedgerEntry] = []
            for r in parked:
                entries.append(
                    decision(
                        f"{r.feature_id} deferred at questions_wait ({r.question_id} "
                        "unanswered): this milestone goes on without it, it stays open and the "
                        "next milestone plans it again (I-116, #140)",
                        source=Role.HUMAN,
                    )
                )
                # its issue no longer waits: the label comes off and the issue says why
                entries += [fact(line) for line in _post_deferred(ctx, r)]
            return {
                "feature_runs": runs,
                "phase": "integrate",
                "human_notes": notes,
                "ledger": entries,
            }
        if choice.startswith(QUESTIONS_STOP):
            return {
                "exit_reason": "stopped",
                "phase": "halted",
                "human_notes": notes,
                "ledger": [
                    decision(f"build stopped at {plan.id} questions_wait", source=Role.HUMAN)
                ],
            }
        runs, entries = pick_up_answers(ctx, state)
        if _route_features(state.model_copy(update={"feature_runs": runs})) == "feature":
            return {
                "feature_runs": runs,
                "phase": "feature",
                "human_notes": notes,
                "ledger": entries,
            }
        waiting = ", ".join(str(q["question_id"]) for q in listed)
        return {
            "feature_runs": runs,
            "phase": "questions_wait",
            "human_notes": notes,
            "ledger": [*entries, fact(f"no answer yet to {waiting}; asking again")],
        }

    return node


def after_questions_wait(
    state: ProductBuildState,
) -> Literal["feature", "questions_wait", "integrate", "halt"]:
    if state.exit_reason is not None:
        return "halt"
    if state.phase == "feature":
        return "feature"
    return "integrate" if state.phase == "integrate" else "questions_wait"


def integration_checks(ctx: RunContext, spec: ProductSpec | None = None) -> tuple[str, bool]:
    """The quality bar on the current checkout: lint, the full suite, the profile's quality
    checks (coverage, build, audit, ...), the secret scan and the release files (M11), then
    the black-box acceptance run. A profile check whose tool is absent is reported as skipped
    and does not fail the milestone; a failing check does (M9).

    The suite runs with the profile's skip report, and a ``[test skips]`` line names each
    skipped test outside the acceptance directory (issue #169): a test that verified nothing
    while the suite read ``passed``. The line never changes ``ok``. The acceptance tests skip
    in this run and run for real in the acceptance run below, so they are not named."""
    sb, tc = ctx.sandbox, ctx.toolchain
    lint = sb.exec(tc.lint_argv("."), timeout_s=120)
    findings = tc.lint_findings(lint.exit_code, lint.stdout, lint.stderr)
    tests = sb.exec(
        tc.test_argv(filter=None, path=None, report_skips=True), timeout_s=sb.limits.timeout_s
    )
    outcome = tc.test_outcome(tests.exit_code, tests.stdout)
    ok = not findings and outcome == "passed"
    lines = [
        f"[lint] {'clean' if not findings else findings[:1500]}",
        f"[tests] {outcome}",
        tests.output[-2500:],
    ]
    skips = unverified_skips(tc.skips(tests.stdout), tc.acceptance_dir)
    if skips:
        line = (
            f"[{TEST_SKIPS_CHECK}] {sum(s.count for s in skips)} outside {tc.acceptance_dir}: "
            f"{skips_text(skips)}"
        )
        lines.append(line[:TEST_SKIPS_LINE_MAX])
    values = quality_values(ctx)
    for check in tc.quality_checks():
        r = sb.exec(check.command(values), timeout_s=check.timeout_s)
        result = check.outcome(r.exit_code, r.output)
        tail = r.output.strip().splitlines()[-1][:200] if r.output.strip() else ""
        if result == "skipped":
            lines.append(f"[{check.name}] skipped: tool absent ({' '.join(check.argv[:3])})")
        elif result == "passed":
            lines.append(f"[{check.name}] passed" + (f": {tail}" if tail else ""))
        else:
            ok = False
            lines.append(f"[{check.name}] FAILED (exit {r.exit_code})\n{r.output[-1500:]}")
    # Stack-neutral, SCIO's own code: they always run, never "tool absent" (M11).
    release_lines, release_ok = release_report(sb, tc)
    lines += release_lines
    ok = ok and release_ok
    if spec is not None:
        acceptance, acc_ok = run_acceptance(ctx, spec)
        lines.append(acceptance)
        ok = ok and acc_ok
    return "\n".join(lines), ok


_CHECK_LINE = re.compile(r"^\[([^\[\]]+)\] (.*)$")
_CHECK_PASSED = ("passed", "clean", "present")
_CHECK_FAILED = ("FAILED", "failed", "no_tests", "broken")
_CHECK_DETAIL_MAX = 200
TEST_SKIPS_CHECK = "test skips"
"""The check name of the line that names the suite's skipped tests outside the acceptance
directory (issue #169). Its verdict is always ``skipped``: reported, never a failure."""
TEST_SKIPS_LINE_MAX = 600


def _check_verdict(name: str, rest: str) -> tuple[str, str] | None:
    """The verdict and detail of one ``[name] rest`` line of the integration report, or None
    when the line is not a check's own line (a ``[notice]`` in a tool's output, say)."""
    rest = rest.strip()
    word = rest.split(":", 1)[0].split(" ", 1)[0]
    if name == "lint":  # `[lint] clean`, or the findings themselves
        return ("passed", "clean") if rest == "clean" else ("FAILED", rest)
    if name == TEST_SKIPS_CHECK:  # `[test skips] 1 outside tests/acceptance: path: reason`
        return "skipped", rest
    if rest.startswith("skipped only"):  # every acceptance test skipped proves nothing (I-097)
        return "FAILED", rest
    if word == "skipped":
        return "skipped", rest[len(word) :].lstrip(": ")
    if word in ("passed", "FAILED", "failed"):
        return ("passed" if word == "passed" else "FAILED"), rest[len(word) :].lstrip(": ")
    if word in _CHECK_PASSED:
        return "passed", rest
    if word in _CHECK_FAILED:
        return "FAILED", rest
    return None


def integration_verdicts(text: str | None) -> list[dict[str, str]]:
    """Each integration check of ``integration_checks``' report as ``{"name", "verdict",
    "detail"}``, in the report's order: ``verdict`` is ``passed``, ``FAILED`` or ``skipped``,
    ``detail`` the check's one summary line (for ``[tests]``, the last line of the suite's
    output, never its dots). The one reader of those lines: the milestone PR's body, the
    merge stop's ``checks`` and the stop's printed lines all come from it, so they cannot
    disagree (#156). Empty for a report that is absent or holds no check line."""
    checks: list[dict[str, str]] = []
    seen: set[str] = set()
    tests: dict[str, str] | None = None  # the [tests] check while its output is being read
    for line in (text or "").splitlines():
        m = _CHECK_LINE.match(line)
        parsed = _check_verdict(m[1], m[2]) if m and m[1] not in seen else None
        if parsed is None or m is None:
            if tests is not None and line.strip():
                tests["summary"] = line.strip().strip("=").strip()
            continue
        if tests is not None:
            _close_tests(tests)
            tests = None
        seen.add(m[1])
        check = {"name": m[1], "verdict": parsed[0], "detail": parsed[1][:_CHECK_DETAIL_MAX]}
        checks.append(check)
        if m[1] == "tests":
            tests = check
    if tests is not None:
        _close_tests(tests)
    return checks


def _close_tests(check: dict[str, str]) -> None:
    """``[tests] passed`` carries the suite's output on the lines after it: its last line is
    the summary. An outcome that is not plain passed or failed (``no_tests``, ``broken``)
    stays in front of it."""
    summary = check.pop("summary", "")
    detail = check["detail"]
    check["detail"] = ": ".join(p for p in (detail, summary) if p)[:_CHECK_DETAIL_MAX]


def check_lines(checks: Sequence[dict[str, Any]]) -> list[str]:
    """One line per check, as the merge stop prints it: ``[tests] passed: 231 passed``."""
    return [
        f"[{c.get('name')}] {c.get('verdict')}" + (f": {d}" if (d := c.get("detail")) else "")
        for c in checks
    ]


def _stop_checks(report: str | None) -> dict[str, Any]:
    """The ``checks`` field of a human stop's payload (#156). A stop recorded before the field
    existed has none, and nothing reads it on resume: the node builds its payload again."""
    return {"checks": integration_verdicts(report)}


def integrate(ctx: RunContext) -> Node:
    def node(state: ProductBuildState) -> dict[str, Any]:
        plan = state.milestone
        assert plan is not None and state.spec is not None
        # A skip of the milestone's last feature comes here on the skipped attempt's branch,
        # with its leftovers: they refused a plain checkout, or rode into the checks (I-253).
        dropped = switch_clean(ctx, plan.branch)
        product_env(ctx, state.spec)
        commit_install(ctx, plan, "integrate")  # a resumed install that wrote again (I-085)
        text, ok = integration_checks(ctx, state.spec)
        entries = [
            *dropped_facts(dropped, "integrate"),
            fact(
                f"integration checks on {plan.branch}: {'green' if ok else 'FAILED'}",
                source=Role.TESTER,
            ),
        ]
        if not ok:
            return {
                "integration": text,
                "integration_ok": False,
                "exit_reason": "integration_failed",
                "phase": "halted",
                "ledger": entries,
            }
        return {"integration": text, "integration_ok": True, "phase": "gate", "ledger": entries}

    return node


def after_integrate(state: ProductBuildState) -> Literal["gate", "halt"]:
    return "halt" if state.exit_reason is not None else "gate"


def _deferred_by_owner(state: ProductBuildState, feature_id: str) -> bool:
    """The owner answered ``skip`` for this feature in this milestone: it is deferred to the
    next one (I-116), not undelivered, so the gate neither judges it nor stops on it (#140).
    A skipped run nobody answered ``skip``, or one from another milestone, is not deferred."""
    run = state.latest_run(feature_id)
    mid = state.milestone.id if state.milestone is not None else None
    return (
        run is not None
        and run.status == "skipped"
        and run.decision == "skip"
        and run.milestone == mid
    )


GATE_REASONING_MAX = 2000
"""``GateOutput.reasoning``'s ``max_length``: an overridden verdict's reason goes in front of
the model's own reasoning, and the result is cut to fit, so the stored gate still validates."""


def milestone_gate(ctx: RunContext) -> Node:
    """One Opus verdict on the features built in this milestone; a failing check, a feature
    that did not pass, a milestone with every feature deferred, or a test that skipped outside
    the acceptance directory (the integration's ``[test skips]`` line, issue #169) overrides
    it. The skip line is also listed as unmet. A feature the owner skipped is named as
    deferred and not judged (#140)."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, plan = state.spec, state.milestone
        assert spec is not None and plan is not None
        deferred = [mf.id for mf in plan.features if _deferred_by_owner(state, mf.id)]
        lines = [f"{MILESTONE_GATE_HEADER}: {plan.id} {plan.title}", "", "## Features"]
        if len(deferred) == len(plan.features):
            lines.append("(none built: the owner deferred every feature)")
        for mf in plan.features:
            if mf.id in deferred:
                continue
            f = _feature(spec, mf.id)
            run = state.latest_run(mf.id)
            summary = (
                f"run: tier {run.tier.value}, status {run.status}, exit {run.exit_reason}, "
                f"commit {(run.commit_sha or '-')[:12]}, ${run.usd:.4f}, "
                f"{run.escalations} escalation(s)"
                if run
                else "run: none"
            )
            lines += [f"### {f.id}: {f.description} ({summary})", *[f"- {a}" for a in f.acceptance]]
        if deferred:
            lines += [
                "",
                "## Deferred by the owner (not judged in this milestone)",
                "The owner answered 'skip' for these features: each stays open and the next "
                "milestone plans it again. Their acceptance criteria are not this milestone's "
                "to meet: do not judge them or list them as unmet.",
                *[f"- {fid}: {_feature(spec, fid).description}" for fid in deferred],
            ]
        lines += [
            "",
            "## Integration checks (ground truth)",
            state.integration or "(not run)",
            "",
            "## Diff summary vs main",
            git_out(ctx.sandbox, "diff", "--stat", "main", plan.branch) or "(no changes)",
            "",
            "Is the milestone delivered? Reply as JSON matching the schema.",
        ]
        req = ctx.harness.build_request(
            "milestone_gate",
            system=ctx.prompts.get("milestone_gate").render(),
            messages=[Message.user("\n".join(lines))],
            tags={"thread": ctx.thread_id, "milestone": plan.id},
        )
        try:
            out: GateOutput = ctx.harness.structured(req, GateOutput).value
        except BudgetExceeded as exc:
            return _halt(ctx, "budget", f"budget exhausted at the milestone gate: {exc}")
        # A deferred feature is not undelivered (#140); a failed or unrun one still stops.
        failed = [
            mf.id
            for mf in plan.features
            if mf.id not in deferred
            and ((r := state.latest_run(mf.id)) is None or r.status != "passed")
        ]
        nothing_built = len(deferred) == len(plan.features)
        # A test that skipped outside the acceptance directory verified nothing (issue #169):
        # unmet whatever the verdict, and a pass stops for a human, who may still proceed.
        skipped = next(
            (
                ln
                for ln in (state.integration or "").splitlines()
                if ln.startswith(f"[{TEST_SKIPS_CHECK}] ")
            ),
            "",
        )
        if skipped and skipped not in out.unmet_acceptance:
            out = out.model_copy(update={"unmet_acceptance": [*out.unmet_acceptance, skipped]})
        if out.verdict == "pass" and (
            not state.integration_ok or failed or nothing_built or skipped
        ):
            why = (
                "integration checks failed"
                if not state.integration_ok
                else ("features not passed: " + ", ".join(failed))
                if failed
                else "every feature was deferred by the owner: nothing was delivered"
                if nothing_built
                else f"tests skipped outside {ctx.toolchain.acceptance_dir}: {skipped}"
            )
            out = out.model_copy(
                update={
                    "verdict": "escalate_human",
                    "objective_met": False,
                    "reasoning": (f"overridden: {why}. " + out.reasoning)[:GATE_REASONING_MAX],
                }
            )
        entry = decision(
            f"milestone gate {out.verdict}: {out.reasoning[:300]}"
            + (f" unmet: {out.unmet_acceptance}" if out.unmet_acceptance else ""),
            source=Role.MILESTONE_GATE,
        )
        return {
            "last_gate": out,
            "phase": "pr" if out.verdict == "pass" else "gate",
            "ledger": [entry],
            **ctx.budget_update(),
        }

    return node


def after_gate(state: ProductBuildState) -> Literal["pr", "gate_decision", "halt"]:
    if state.exit_reason is not None or state.last_gate is None:
        return "halt"
    return "pr" if state.last_gate.verdict == "pass" else "gate_decision"


def gate_decision(ctx: RunContext) -> Node:
    """The gate did not pass on green checks: a human says 'proceed' or stops the build."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        gate = state.last_gate
        assert gate is not None
        answer = str(
            interrupt(
                {
                    "question": f"Milestone gate verdict {gate.verdict}: {gate.reasoning[:600]} "
                    "Reply 'proceed' to open the milestone PR anyway, anything else to stop.",
                    "unmet_acceptance": gate.unmet_acceptance,
                    "cost_usd": total_usd(state),
                    "resume": _resume(ctx, "<proceed|stop>"),
                }
            )
        )
        if answer.strip().lower().startswith("proceed"):
            return {
                "phase": "pr",
                "human_notes": [f"gate {gate.verdict} overruled: {answer.strip()[:120]}"],
                "ledger": [decision("human proceeds past the milestone gate", source=Role.HUMAN)],
            }
        return {
            "exit_reason": "gate_escalated",
            "phase": "halted",
            "human_notes": [f"gate {gate.verdict}: {answer.strip()[:120]}"],
            "ledger": [decision("build stopped at the milestone gate", source=Role.HUMAN)],
        }

    return node


def after_gate_decision(state: ProductBuildState) -> Literal["pr", "halt"]:
    return "halt" if state.exit_reason is not None else "pr"


def milestone_pr(ctx: RunContext) -> Node:
    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, plan = state.spec, state.milestone
        assert spec is not None and plan is not None
        body = render_milestone_pr_body(state, spec)
        title = f"{plan.id}: {plan.title}"
        sb = ctx.sandbox
        gh = ctx.github
        if gh is not None:
            default = gh.default_branch()
            run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="milestone_pr",
                intent=f"push:{plan.branch}",
                apply=lambda: git_push(sb, plan.branch, default_branch=default),
            )
            pr = run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="milestone_pr",
                intent=f"pr:{plan.branch}",
                apply=lambda: (
                    gh.ensure_draft_pr(
                        head=plan.branch, base=default, title=title, body=body
                    ).__dict__
                ),
                probe=lambda: p.__dict__ if (p := gh.find_pr(plan.branch)) else None,
            )
            number = int(pr["number"])
            run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="milestone_pr",
                intent=f"ready:{number}",
                apply=lambda: gh.mark_ready(number),
            )
            ci = wait_for_ci(gh, number, head=_git(ctx, "rev-parse", plan.branch))
            record = MilestonePR(number=number, url=str(pr["url"]), ci=ci)
            entry = fact(_pr_ci_line(f"milestone PR #{number}", str(pr["url"]), ci))
        else:
            rel = f"{MILESTONES_DIR}/{plan.id}-pr.md"
            run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="milestone_pr",
                intent=f"pr-file:{plan.id}",
                apply=lambda: _write(sb, rel, f"# {title}\n\n{body}"),
                probe=lambda: _exists(sb, rel),
            )
            record = MilestonePR(body_path=rel)
            entry = fact(f"offline: milestone PR body written to {rel}")
        return {"pr": record, "phase": "merge_wait", "ledger": [entry]}

    return node


def _pr_ci_line(what: str, url: str, ci: CiStatus) -> str:
    """The ledger line once a PR's CI is read: "ready" only over a green CI (I-141)."""
    if ci.state == "passed":
        return f"{what} ready for review, {ci.line()}: {url}"
    return f"{what} not ready, {ci.line()}: {url}"


def push_and_read_ci(ctx: RunContext, *, node: str, branch: str, number: int) -> CiStatus:
    """``recheck`` at a merge stop (I-141): push what the branch gained since its last push
    (a ``scio upgrade`` commit made at the stop; once per head, never forced), then read the
    PR's CI on that head. A refused push or a ``gh`` failure is a status the stop shows; it
    never crashes the paused thread."""
    gh = ctx.github
    assert gh is not None
    sb = ctx.sandbox
    try:
        head = _git(ctx, "rev-parse", branch)
        default = gh.default_branch()
        run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node=node,
            intent=f"push:{branch}:{head}",
            apply=lambda: git_push(sb, branch, default_branch=default),
        )
    except (ToolError, RuntimeError) as exc:  # RuntimeError: _git's and GitHubError
        return CiStatus(state="unread", detail=f"push of {branch} failed: {str(exc)[:300]}")
    return wait_for_ci(gh, number, head=head)


def _ci_question(subject: str, number: int, branch: str, ci: CiStatus | None) -> str:
    """A merge stop's question with GitHub: "ready" only when the PR's CI passed (I-141)."""
    if ci is not None and ci.state == "passed":
        return f"{subject} is ready; {ci.line()}. Merge PR #{number} on GitHub, then reply 'merged'"
    if ci is not None and ci.state == "failed":
        return (
            f"{subject}: PR #{number}'s {ci.line()}. Do not merge it red: push a fix to "
            f"{branch} (`scio upgrade` for a scaffold file), then reply 'recheck'"
        )
    status = ci.line() if ci is not None else "CI not read yet"
    return (
        f"{subject}: PR #{number}, {status}. Reply 'recheck' to read it again; once it is "
        "green, merge it on GitHub and reply 'merged'"
    )


BOOKKEEPING_MARKERS = ("[scio:progress:", "[scio:release:")
"""Commit markers of SCIO's own records on local ``main`` (progress, the changelog cut);
their content reaches origin inside the next PR, so they may be replaced by origin's."""
_PROGRESS_ID_RE = re.compile(r"\[scio:progress:(?P<id>[^\]]+)\]")


class SyncRefused(RuntimeError):
    """Local ``main`` cannot follow origin without losing something (I-102)."""


def sync_main(ctx: RunContext) -> str:
    """Bring local ``main`` to origin's after a merge confirmed on GitHub (I-102).

    A merge commit is a fast-forward. A squash or rebase merge gives origin new SHAs for
    content local ``main`` already has: the previous milestone's progress commit rode in the
    merged branch. Then local ``main`` is reset to origin's, but only when every commit that
    exists only locally is SCIO bookkeeping and origin's ``progress.json`` still records the
    milestones those commits recorded; anything else (a human's commit) halts the build. A
    hand edit of PRODUCT.md made at the merge stop is carried across (I-109)."""
    return carrying_product_md(ctx, lambda: _sync_main(ctx))


def _sync_main(ctx: RunContext) -> str:
    sb = ctx.sandbox
    _git(ctx, "checkout", "-q", "main")
    _git(ctx, "fetch", "-q", "origin", "main")
    ancestor = sb.exec(["git", "merge-base", "--is-ancestor", "main", "origin/main"], timeout_s=30)
    if ancestor.ok:
        _git(ctx, "merge", "-q", "--ff-only", "origin/main")
        return head_sha(sb)
    log = git_out(sb, "log", "--format=%s", "origin/main..main")
    local_only = [s for s in log.splitlines() if s]
    foreign = [s for s in local_only if not any(m in s for m in BOOKKEEPING_MARKERS)]
    if foreign:
        raise SyncRefused(
            "local main has commits that are neither on origin nor SCIO bookkeeping: "
            + "; ".join(foreign[:5])
            + ". Push them in a PR or remove them, then resume the build"
        )
    recorded = {m.group("id") for s in local_only if (m := _PROGRESS_ID_RE.search(s))}
    shown = sb.exec(["git", "show", f"origin/main:{PROGRESS_PATH}"], timeout_s=30)
    on_origin = (
        {m.id for m in ProgressFile.from_json(shown.stdout).milestones} if shown.ok else set()
    )
    if recorded - on_origin:
        raise SyncRefused(
            f"origin main's progress.json does not record {sorted(recorded - on_origin)}, which "
            "local main does; the merge dropped SCIO's records. Restore them on origin, then "
            "resume the build"
        )
    _git(ctx, "reset", "-q", "--hard", "origin/main")
    return head_sha(sb)


def merge_wait(ctx: RunContext) -> Node:
    """The human approval stop of every product milestone (ADR 0007). With GitHub, the human
    merges the PR and replies 'merged'; offline, 'merge' lets the orchestrator merge locally."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, plan, pr = state.spec, state.milestone, state.pr
        assert spec is not None and plan is not None and pr is not None
        subject = f"Milestone {plan.id} ({plan.title})"
        github = ctx.github is not None and pr.number is not None
        # Read, not acted on: the stop's question says up front that a merge answer will be
        # refused until PRODUCT.md parses again (I-148). A file read is safe to repeat when the
        # node re-runs on resume (I-065 is about model calls and effects).
        problem = product_md_problem(ctx)
        refusal = (
            f" {problem}. A merge answer is refused until it parses: fix it, then reply "
            f"'{'merged' if github else 'merge'}' again."
            if problem
            else ""
        )
        answer = str(
            interrupt(
                {
                    "question": (
                        _ci_question(subject, int(pr.number or 0), plan.branch, pr.ci)
                        if github
                        else f"{subject} is ready. Reply 'merge' to merge the milestone branch "
                        "into main locally"
                    )
                    + "; reply 'stop' to end the build."
                    + refusal,
                    **({"product_md_error": problem} if problem else {}),
                    "pr": pr.model_dump(),
                    "branch": plan.branch,
                    "features": [
                        f"{mf.id}: {(r.status if (r := state.latest_run(mf.id)) else 'not run')}"
                        for mf in plan.features
                    ],
                    **_stop_checks(state.integration),
                    "cost_usd": total_usd(state),
                    "resume": _resume(ctx, "<merged|recheck|stop>")
                    if github
                    else _resume(ctx, "<merge|stop>"),
                }
            )
        )
        choice = answer.strip().lower()
        if choice.startswith(STOP_ANSWERS):
            return {
                "exit_reason": "stopped",
                "phase": "halted",
                "human_notes": [f"{plan.id} merge: {answer.strip()[:120]}"],
                "ledger": [decision(f"build stopped at {plan.id} merge", source=Role.HUMAN)],
            }
        if github and choice.startswith(RECHECK_ANSWERS):
            number = int(pr.number or 0)
            ci = push_and_read_ci(ctx, node="merge_wait", branch=plan.branch, number=number)
            return {
                "pr": pr.model_copy(update={"ci": ci}),
                "phase": "merge_wait",
                "human_notes": [f"{plan.id} merge: {answer.strip()[:120]}"],
                "ledger": [fact(f"PR #{number}: {ci.line()}")],
            }
        if not choice.startswith(MERGE_ANSWERS):
            return {
                "phase": "merge_wait",
                "human_notes": [f"{plan.id} merge: {answer.strip()[:120]}"],
                "ledger": [
                    fact(f"unrecognised merge answer {answer.strip()[:60]!r}; asking again")
                ],
            }
        # Read again after the answer: the human may have broken (or fixed) the file since the
        # question was asked. Nothing is pulled or merged from a PRODUCT.md SCIO cannot read,
        # so the next milestone is never planned without the edit made at this stop (I-148).
        problem = product_md_problem(ctx)
        if problem is not None:
            return {
                "phase": "merge_wait",
                "human_notes": [f"{plan.id} merge: {answer.strip()[:120]}"],
                "ledger": [fact(f"{answer.strip()[:40]!r} refused: {problem}; asking again")],
            }
        sb = ctx.sandbox
        marker = f"[scio:merge:{plan.id}]"
        if ctx.github is not None and pr.number is not None:
            if not ctx.github.pr_merged(pr.number):
                return {
                    "phase": "merge_wait",
                    "human_notes": [f"{plan.id}: {answer.strip()[:120]}"],
                    "ledger": [fact(f"PR #{pr.number} is not merged yet; asking again")],
                }

            try:
                merged = run_effect(
                    ctx.effects,
                    thread_id=ctx.thread_id,
                    node="merge_wait",
                    intent=f"pull:{plan.id}",
                    apply=lambda: sync_main(ctx),
                )
            except SyncRefused as exc:
                return _halt(ctx, "sync_failed", str(exc))
        else:

            def merge() -> str:
                _git(ctx, "checkout", "-q", "main")
                message = f"Merge {plan.branch}: {plan.title} {marker}"
                _git(ctx, "merge", "-q", "--no-ff", "-m", message, plan.branch)
                return head_sha(sb)

            merged = run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="merge_wait",
                intent=f"merge:{plan.id}",
                apply=lambda: carrying_product_md(ctx, merge),  # an edit at the stop (I-109)
                probe=lambda: find_commit(sb, marker),
            )
        return {
            "merged_commit": str(merged),
            "stop_after_merge": "stop" in choice,  # "merge and stop": record, then end the thread
            "phase": "update",
            "human_notes": [f"{plan.id} merge: {answer.strip()[:120]}"],
            "ledger": [
                decision(f"{plan.id} merged into main at {str(merged)[:12]}", source=Role.HUMAN)
            ],
        }

    return node


def after_merge_wait(state: ProductBuildState) -> Literal["update", "merge_wait", "halt"]:
    if state.exit_reason is not None:
        return "halt"
    return "update" if state.phase == "update" else "merge_wait"


def update_progress(ctx: RunContext) -> Node:
    """Record the merged milestone in ``progress.json`` and ``NOTES.md`` on ``main`` (one
    commit, idempotent), then loop to the next milestone or finish. A feature skipped in this
    milestone is recorded ``skipped``, which is open, so the loop plans it again rather than
    reaching the release without it; ``PRODUCT.md`` is re-read before the route is chosen, so
    a feature added at this merge stop is planned too (I-116)."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, plan, pr = state.spec, state.milestone, state.pr
        assert spec is not None and plan is not None and pr is not None
        sb = ctx.sandbox
        marker = f"[scio:progress:{plan.id}]"
        synced: list[str] = []  # the re-read's notes, from inside the commit

        def apply() -> str:
            _git(ctx, "checkout", "-q", "main")
            progress = _read_progress(ctx)
            progress.build_thread = ctx.thread_id
            # this milestone's runs only: a deferred feature's earlier attempts were recorded
            # with the milestone they ran in (I-116)
            runs = state.milestone_runs()
            record = MilestoneRecord(
                id=plan.id,
                title=plan.title,
                status="done",
                branch=plan.branch,
                features=plan.feature_ids(),
                pr_number=pr.number,
                pr_url=pr.url or pr.body_path,
                merged_commit=state.merged_commit,
                usd=round(sum(r.usd for r in runs), 4),
            )
            progress.milestones = [m for m in progress.milestones if m.id != plan.id] + [record]
            for mf in plan.features:
                run = state.latest_run(mf.id)
                rec = progress.feature(mf.id)
                if rec is None:
                    rec = FeatureRecord(id=mf.id, description=_feature(spec, mf.id).description)
                    progress.features.append(rec)
                # skipped is open: deferred to the next milestone, never dropped (I-116)
                rec.status = "done" if run and run.status == "passed" else "skipped"
                rec.commit = run.commit_sha if run else None
                rec.thread = run.thread_id if run else None
                rec.tier = mf.tier.value
                rec.issue = state.issues.get(mf.id)
                rec.usd = run.usd if run else 0.0
            # PRODUCT.md as it is now, inside this commit (I-116, I-109): a feature added or
            # removed by hand at this merge stop is synced before the route is chosen, and
            # the sync and the edit are committed here, so a release cut right after
            # tags a main that agrees with them (I-116 review). An unreadable file still lets
            # the merge be recorded; the route below refuses to go on from it (I-148).
            try:
                synced.extend(reread_product_md(ctx, spec, progress)[1])
            except ProductMdUnreadable as exc:
                synced.append(str(exc))
            _write_progress(ctx, progress)
            notes_path = f"{sb.root}/NOTES.md"
            notes = sb.read_text(notes_path) if sb.exists(notes_path) else "# Notes\n\n"
            line = (
                f"- {plan.id} {plan.title} merged by `scio build`: "
                + ", ".join(f"{r.feature_id} {r.status}" for r in runs)
                + f"; ${record.usd:.4f}.\n"
            )
            head, sep, tail = notes.partition("\n\n")
            sb.write_text(notes_path, f"{head}{sep}{line}{tail}" if sep else notes + line)
            paths = [
                p
                for p in (PROGRESS_PATH, "NOTES.md", MILESTONES_DIR, PRODUCT_MD)
                if sb.exists(f"{sb.root}/{p}")
            ]
            _git(ctx, "add", "-A", *paths)
            if git_out(sb, "status", "--porcelain", *paths):
                _git(
                    ctx, "commit", "-q", "-m", f"chore: record {plan.id} in progress.json {marker}"
                )
            return head_sha(sb)

        sha = run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node="update_progress",
            intent=f"progress:{plan.id}",
            apply=apply,
            probe=lambda: find_commit(sb, marker),
        )
        # The spec for routing: the commit above already holds the re-read (a crash after it
        # re-reads the committed file here, which changes nothing on disk).
        progress = _read_progress(ctx)
        unreadable: str | None = None
        try:
            spec_now, reread = reread_product_md(ctx, spec, progress)
        except ProductMdUnreadable as exc:
            spec_now, reread, unreadable = spec, [], str(exc)
        reread = synced or reread
        remaining = progress.open_feature_ids()
        entries = [fact(n) for n in reread] + [
            fact(
                f"progress.json updated for {plan.id} at {sha[:12]}; "
                f"{len(remaining)} open feature(s) left"
                + (f": {', '.join(remaining)}" if remaining else "")
            )
        ]
        recorded = {
            "spec": spec_now,
            "feature_runs": state.runs_stamped(plan.id),  # older runs get this milestone
            "milestones_done": [*state.milestones_done, plan.id],
            "milestone": None,  # recorded in progress.json; the next plan sets a new one
            "pr": None,
            "merged_commit": None,
        }
        if unreadable is not None:
            # neither the next plan nor the release gate may run from the old spec (I-148)
            reason = (
                f"{plan.id} is recorded, but {unreadable}; no milestone was planned. "
                "Fix PRODUCT.md, then run scio build again"
            )
            return {
                **recorded,
                "exit_reason": "load_failed",
                "phase": "halted",
                "ledger": [*entries, fact(reason)],
            }
        return {
            **recorded,
            # the last milestone leads to the release gate; "merge and stop" ends the thread
            "phase": "done" if state.stop_after_merge else "plan" if remaining else "release_check",
            "ledger": entries,
        }

    return node


def after_update(state: ProductBuildState) -> Literal["plan", "release", "done"]:
    if state.phase == "plan":
        return "plan"
    return "release" if state.phase == "release_check" else "done"


# ---------- the release gate (M11) ----------

RELEASE_ANSWERS = ("release", "yes", "approve", "approved", "ok", "ship")


def release_check(ctx: RunContext) -> Node:
    """Once no milestone remains: the product-ready bar on ``main`` (every ``integrate``
    check, acceptance included) and the version the product reports about itself. A failing
    check ends the build without a release (ADR 0007: checks override any verdict); a
    version that is already tagged ends it with nothing to do. A feature of the spec that
    ``progress.json`` on ``main`` does not record as ``done`` refuses the release (I-116)."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec = state.spec
        assert spec is not None
        sb, tc = ctx.sandbox, ctx.toolchain
        _git(ctx, "checkout", "-q", "main")
        # Defence in depth (I-116): a skipped feature stays open, so the loop reaches this
        # gate only once every feature is done; a stale record must not ship without one.
        if missing := _not_done(spec, _read_progress(ctx)):
            return _halt(
                ctx,
                "release_failed",
                "release refused: not every feature in PRODUCT.md is done in progress.json ("
                + ", ".join(missing)
                + "); run scio build to finish them, or remove a feature from PRODUCT.md to "
                "drop it",
            )
        try:
            product_env(ctx, spec)
        except RuntimeError as exc:
            return _halt(ctx, "release_failed", f"install phase: {exc}")
        version, out = read_version(sb, tc, spec)
        if version is None:
            command = tc.skeleton_command(spec.name)
            return _halt(ctx, "release_failed", f"`{command}` printed no version: {out}")
        tag = f"v{version}"
        if (sha := tag_exists(sb, tag)) is not None:
            record = state.release or ReleaseRecord(
                version=version, tag=tag, report="already released", ok=True, commit=sha
            )
            return {
                "release": record,
                "phase": "done",
                **_fact(f"{tag} already exists at {sha[:12]}; nothing to release"),
            }
        report, ok = integration_checks(ctx, spec)
        record = ReleaseRecord(version=version, tag=tag, report=report, ok=ok)
        entry = fact(
            f"release check on main for {tag}: {'green' if ok else 'FAILED'}", source=Role.TESTER
        )
        if not ok:
            return {
                "release": record,
                "exit_reason": "release_failed",
                "phase": "halted",
                "ledger": [entry],
            }
        return {"release": record, "phase": "release_decision", "ledger": [entry]}

    return node


def after_release_check(state: ProductBuildState) -> Literal["decide", "done", "halt"]:
    if state.exit_reason is not None:
        return "halt"
    return "decide" if state.phase == "release_decision" else "done"


def release_decision(ctx: RunContext) -> Node:
    """The human stop before anything is tagged or published. It only asks: a node that
    interrupts does nothing else, so a resume cannot repeat a side effect (I-065)."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, rel = state.spec, state.release
        assert spec is not None and rel is not None
        where = "and publish a GitHub Release" if ctx.github is not None else "locally"
        answer = str(
            interrupt(
                {
                    "question": f"{spec.title} {rel.tag}: the product-ready bar is green on "
                    f"main. Reply 'release' to tag {rel.tag} {where}; 'stop' to end the "
                    "build without a release.",
                    "version": rel.version,
                    "tag": rel.tag,
                    "report": rel.report[-3000:],
                    **_stop_checks(rel.report),
                    "cost_usd": total_usd(state),
                    "resume": _resume(ctx, "<release|stop>"),
                }
            )
        )
        choice = answer.strip().lower()
        note = [f"{rel.tag} release: {answer.strip()[:120]}"]
        if choice.startswith(RELEASE_ANSWERS):
            return {
                "phase": "release",
                "human_notes": note,
                "ledger": [decision(f"human approves the {rel.tag} release", source=Role.HUMAN)],
            }
        if choice.startswith(STOP_ANSWERS):
            return {
                "phase": "done",
                "human_notes": note,
                "ledger": [decision(f"{rel.tag} not released", source=Role.HUMAN)],
            }
        return {
            "phase": "release_decision",
            "human_notes": note,
            "ledger": [fact(f"unrecognised release answer {answer.strip()[:60]!r}; asking again")],
        }

    return node


def after_release_decision(
    state: ProductBuildState,
) -> Literal["release", "release_decision", "done"]:
    if state.phase in ("release", "release_decision"):
        return state.phase
    return "done"


def release(ctx: RunContext) -> Node:
    """Cut the product's changelog for ``rel.tag``. Offline the cut is a commit on ``main``,
    tagged by ``release_publish``. With GitHub it goes where SCIO's own releases go
    (CONTRIBUTING step 6): a ``release/<tag>`` branch from local ``main`` (which also carries
    the last progress commit), pushed, with a PR the human merges; ``main`` is never pushed
    (I-103). Each step is an effect with a world probe (ADR 0003)."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, rel = state.spec, state.release
        assert spec is not None and rel is not None
        # the release decision was a human stop: a feature added to PRODUCT.md there is not
        # built yet, so the release waits; the next `scio build` plans it (I-116 review)
        progress = _read_progress(ctx)
        spec_now, _ = reread_product_md(ctx, spec, progress)
        blocked = _not_done(spec_now, progress)
        if blocked:
            return _halt(
                ctx,
                "release_failed",
                "PRODUCT.md changed at the release stop; not done: "
                + ", ".join(blocked)
                + ". Run scio build again to plan them (I-116)",
            )
        sb = ctx.sandbox
        marker = f"[scio:release:{rel.tag}]"
        changelog = f"{sb.root}/CHANGELOG.md"
        gh = ctx.github
        branch = release_branch(rel.tag)

        def cut() -> str:
            _git(ctx, "checkout", "-q", "main")
            if gh is not None:
                _git(ctx, "checkout", "-q", "-B", branch)
            text = sb.read_text(changelog) if sb.exists(changelog) else "# Changelog\n"
            sb.write_text(changelog, cut_changelog(text, rel.version))
            _git(ctx, "add", "CHANGELOG.md")
            if git_out(sb, "status", "--porcelain", "CHANGELOG.md"):
                _git(ctx, "commit", "-q", "-m", f"chore(release): {rel.tag} {marker}")
            return head_sha(sb)

        commit = run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node="release",
            intent=f"cut:{rel.tag}",
            apply=cut,
            probe=lambda: find_commit(sb, marker),
        )
        if gh is None:
            return {
                "release": rel.model_copy(update={"commit": commit}),
                "phase": "release_publish",
                **_fact(f"changelog cut for {rel.tag} at {commit[:12]}"),
            }
        default = gh.default_branch()
        run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node="release",
            intent=f"push:{branch}",
            apply=lambda: git_push(sb, branch, default_branch=default),
        )
        notes = release_notes(sb.read_text(changelog), rel.version)
        pr = run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node="release",
            intent=f"pr:{branch}",
            apply=lambda: (
                gh.ensure_draft_pr(
                    head=branch,
                    base=default,
                    title=f"chore(release): {rel.tag}",
                    body=f"Release {rel.tag} of {spec.title}, cut by `scio build`.\n\n{notes}",
                ).__dict__
            ),
            probe=lambda: p.__dict__ if (p := gh.find_pr(branch)) else None,
        )
        number = int(pr["number"])
        run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node="release",
            intent=f"ready:{number}",
            apply=lambda: gh.mark_ready(number),
        )
        ci = wait_for_ci(gh, number, head=_git(ctx, "rev-parse", branch))
        return {
            "release": rel.model_copy(
                update={"pr_number": number, "pr_url": str(pr["url"]), "pr_ci": ci}
            ),
            "phase": "release_merge_wait",
            **_fact(_pr_ci_line(f"release PR #{number} for {rel.tag}", str(pr["url"]), ci)),
        }

    return node


def release_branch(tag: str) -> str:
    """The branch the release PR comes from (CONTRIBUTING step 6)."""
    return f"release/{tag}"


def after_release(state: ProductBuildState) -> Literal["publish", "merge_wait"]:
    return "merge_wait" if state.phase == "release_merge_wait" else "publish"


def release_merge_wait(ctx: RunContext) -> Node:
    """With GitHub: the human merges the release PR (its own node, I-065). Once GitHub says
    it is merged, local ``main`` follows origin's (``sync_main``), so the tag that
    ``release_publish`` puts on ``main``'s head sits on ``main``'s history (I-103)."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        rel = state.release
        assert rel is not None and rel.pr_number is not None
        branch = release_branch(rel.tag)
        answer = str(
            interrupt(
                {
                    "question": _ci_question(f"Release {rel.tag}", rel.pr_number, branch, rel.pr_ci)
                    + "; reply 'stop' to end the build without tagging.",
                    "pr": rel.pr_url,
                    "tag": rel.tag,
                    "ci": rel.pr_ci.model_dump() if rel.pr_ci else None,
                    "cost_usd": total_usd(state),
                    "resume": _resume(ctx, "<merged|recheck|stop>"),
                }
            )
        )
        choice = answer.strip().lower()
        note = [f"{rel.tag} release PR: {answer.strip()[:120]}"]
        if choice.startswith(STOP_ANSWERS):
            return {
                "phase": "done",
                "human_notes": note,
                "ledger": [decision(f"{rel.tag} release PR not merged", source=Role.HUMAN)],
            }
        gh = ctx.github
        if gh is not None and choice.startswith(RECHECK_ANSWERS):
            number = rel.pr_number
            ci = push_and_read_ci(ctx, node="release_merge_wait", branch=branch, number=number)
            return {
                "release": rel.model_copy(update={"pr_ci": ci}),
                "phase": "release_merge_wait",
                "human_notes": note,
                "ledger": [fact(f"release PR #{number}: {ci.line()}")],
            }
        if not choice.startswith(MERGE_ANSWERS) or gh is None or not gh.pr_merged(rel.pr_number):
            return {
                "phase": "release_merge_wait",
                "human_notes": note,
                "ledger": [fact(f"release PR #{rel.pr_number} is not merged yet; asking again")],
            }
        try:
            merged = run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="release_merge_wait",
                intent=f"pull:{rel.tag}",
                apply=lambda: sync_main(ctx),
            )
        except SyncRefused as exc:
            return _halt(ctx, "sync_failed", str(exc))
        return {
            "release": rel.model_copy(update={"commit": str(merged)}),
            "phase": "release_publish",
            "human_notes": note,
            "ledger": [decision(f"release PR #{rel.pr_number} merged", source=Role.HUMAN)],
        }

    return node


def after_release_merge_wait(
    state: ProductBuildState,
) -> Literal["publish", "release_merge_wait", "done"]:
    if state.exit_reason is not None:
        return "done"
    if state.phase in ("release_publish", "release_merge_wait"):
        return "publish" if state.phase == "release_publish" else "release_merge_wait"
    return "done"


def release_publish(ctx: RunContext) -> Node:
    """Tag ``main``'s head (offline: the changelog cut; with GitHub: the release PR's merge),
    keep the artifacts, and with GitHub push the tag and publish the Release with the
    artifacts attached. Each step is an effect with a world probe, so a resumed release
    neither tags nor publishes twice (ADR 0003)."""

    def node(state: ProductBuildState) -> dict[str, Any]:
        spec, rel = state.spec, state.release
        assert spec is not None and rel is not None and rel.commit is not None
        sb = ctx.sandbox
        changelog = f"{sb.root}/CHANGELOG.md"
        commit = rel.commit
        gh = ctx.github

        def tag() -> str:
            # idempotent on its own: the probe is read only after a crash here (I-164)
            existing = tag_exists(sb, rel.tag)
            if existing is not None:
                return existing
            _git(ctx, "tag", "-a", rel.tag, "-m", f"{spec.title} {rel.tag}", commit)
            return commit

        run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node="release_publish",
            intent=f"tag:{rel.tag}",
            apply=tag,
            probe=lambda: tag_exists(sb, rel.tag),
        )
        artifacts = run_effect(
            ctx.effects,
            thread_id=ctx.thread_id,
            node="release_publish",
            intent=f"artifacts:{rel.tag}",
            apply=lambda: build_artifacts(sb, spec, rel.version, rel.tag),
        )
        url: str | None = None
        if gh is not None:
            run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="release_publish",
                intent=f"push-tag:{rel.tag}",
                apply=lambda: _git(ctx, "push", "origin", f"refs/tags/{rel.tag}"),
            )
            notes = release_notes(sb.read_text(changelog), rel.version)
            url = run_effect(
                ctx.effects,
                thread_id=ctx.thread_id,
                node="release_publish",
                intent=f"gh-release:{rel.tag}",
                apply=lambda: gh.ensure_release(
                    tag=rel.tag,
                    title=f"{spec.title} {rel.tag}",
                    notes=notes,
                    assets=[f"{sb.root}/{a}" for a in artifacts],
                ),
                probe=lambda: gh.find_release(rel.tag),
            )
        shipped = rel.model_copy(update={"commit": commit, "artifacts": artifacts, "url": url})
        where = url or f"locally ({', '.join(artifacts)})"
        return {
            "release": shipped,
            "phase": "done",
            **_fact(f"released {rel.tag} at {commit[:12]}: {where}"),
        }

    return node


def done(_ctx: RunContext) -> Node:
    def node(state: ProductBuildState) -> dict[str, Any]:
        return {"phase": "done" if state.exit_reason is None else "halted"}

    return node


# ---------- graph ----------


def _unbound(name: str) -> Any:
    def node(_state: Any) -> dict[str, Any]:
        raise RuntimeError(f"node {name!r} compiled without a RunContext")

    return node


def build_product_build_graph(
    ctx: RunContext | None, saver: BaseCheckpointSaver | None = None
) -> Any:
    g: Any = StateGraph(ProductBuildState)

    def n(name: str, factory: Any) -> None:
        g.add_node(name, factory(ctx) if ctx is not None else _unbound(name))

    n("load", load)
    n("plan_milestone", plan_milestone)
    n("issues", issues)
    n("answers", answers)
    g.add_node("feature", feature(ctx, saver) if ctx is not None else _unbound("feature"))
    n("questions_wait", questions_wait)
    n("integrate", integrate)
    n("milestone_gate", milestone_gate)
    n("gate_decision", gate_decision)
    n("milestone_pr", milestone_pr)
    n("merge_wait", merge_wait)
    n("update_progress", update_progress)
    n("release_check", release_check)
    n("release_decision", release_decision)
    n("release", release)
    n("release_merge_wait", release_merge_wait)
    n("release_publish", release_publish)
    n("done", done)
    g.add_edge(START, "load")
    g.add_conditional_edges("load", after_load, {"plan": "plan_milestone", "halt": "done"})
    g.add_conditional_edges(
        "plan_milestone",
        after_plan,
        {"issues": "issues", "release": "release_check", "halt": "done"},
    )
    g.add_edge("issues", "answers")
    g.add_conditional_edges(
        "answers",
        after_answers,
        {"feature": "feature", "questions_wait": "questions_wait", "integrate": "integrate"},
    )
    g.add_conditional_edges("feature", after_feature, {"answers": "answers", "halt": "done"})
    g.add_conditional_edges(
        "questions_wait",
        after_questions_wait,
        {
            "feature": "feature",
            "questions_wait": "questions_wait",
            "integrate": "integrate",
            "halt": "done",
        },
    )
    g.add_conditional_edges(
        "integrate", after_integrate, {"gate": "milestone_gate", "halt": "done"}
    )
    g.add_conditional_edges(
        "milestone_gate",
        after_gate,
        {"pr": "milestone_pr", "gate_decision": "gate_decision", "halt": "done"},
    )
    g.add_conditional_edges(
        "gate_decision", after_gate_decision, {"pr": "milestone_pr", "halt": "done"}
    )
    g.add_edge("milestone_pr", "merge_wait")
    g.add_conditional_edges(
        "merge_wait",
        after_merge_wait,
        {"update": "update_progress", "merge_wait": "merge_wait", "halt": "done"},
    )
    g.add_conditional_edges(
        "update_progress",
        after_update,
        {"plan": "plan_milestone", "release": "release_check", "done": "done"},
    )
    g.add_conditional_edges(
        "release_check",
        after_release_check,
        {"decide": "release_decision", "done": "done", "halt": "done"},
    )
    g.add_conditional_edges(
        "release_decision",
        after_release_decision,
        {"release": "release", "release_decision": "release_decision", "done": "done"},
    )
    g.add_conditional_edges(
        "release",
        after_release,
        {"publish": "release_publish", "merge_wait": "release_merge_wait"},
    )
    g.add_conditional_edges(
        "release_merge_wait",
        after_release_merge_wait,
        {
            "publish": "release_publish",
            "release_merge_wait": "release_merge_wait",
            "done": "done",
        },
    )
    g.add_edge("release_publish", "done")
    g.add_edge("done", END)
    return g


def initial_build_state(ctx: RunContext, *, gh_repo: str | None) -> ProductBuildState:
    return ProductBuildState(
        thread_id=ctx.thread_id,
        product_dir=str(ctx.sandbox.root),
        gh_repo=gh_repo,
        budgets=ctx.budget,
    )


def _outcome(raw: dict[str, Any]) -> BuildOutcome:
    interrupts = raw.pop("__interrupt__", None)
    payload = None
    if interrupts:
        first = interrupts[0]
        payload = first.value if hasattr(first, "value") else dict(first)
    return BuildOutcome(state=ProductBuildState.model_validate(raw), interrupt=payload)


def run_build(ctx: RunContext, *, gh_repo: str | None = None) -> BuildOutcome:
    config = {"configurable": {"thread_id": ctx.thread_id}}
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        graph: Any = build_product_build_graph(ctx, saver).compile(checkpointer=saver)
        raw = graph.invoke(
            initial_build_state(ctx, gh_repo=gh_repo), config=config, durability=DURABILITY
        )
    return _outcome(raw)


def resume_build(ctx: RunContext, decision: str | None) -> BuildOutcome:
    """Continue the build thread; ``decision`` answers its stop. A rerun without one at
    ``questions_wait`` reads the answers again, as a reply there does (ADR 0020): the stop
    would otherwise only ask again, and the operator or the recovery tick reruns the build
    once an answer is in."""
    config = {"configurable": {"thread_id": ctx.thread_id}}
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        graph: Any = build_product_build_graph(ctx, saver).compile(checkpointer=saver)
        snapshot = graph.get_state(config)
        ctx.carry_spend(snapshot.values)  # this thread's spend so far (I-110)
        waiting = any(task.interrupts for task in snapshot.tasks)
        if decision is None and waiting and "questions_wait" in snapshot.next:
            decision = QUESTIONS_RERUN
        inp: Any = Command(resume=decision) if decision is not None else None
        raw = graph.invoke(inp, config=config, durability=DURABILITY)
    return _outcome(raw)


def build_started(ctx: RunContext) -> bool:
    """True when the build thread has a checkpoint (so ``scio build`` resumes it)."""
    config = {"configurable": {"thread_id": ctx.thread_id}}
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        graph: Any = build_product_build_graph(ctx, saver).compile(checkpointer=saver)
        return bool(graph.get_state(config).values)


def build_finished(ctx: RunContext) -> bool:
    """True when the build thread exists and has ended (``done`` or ``halted``), so a new
    ``scio build`` must start another thread rather than resume this one."""
    config = {"configurable": {"thread_id": ctx.thread_id}}
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        graph: Any = build_product_build_graph(ctx, saver).compile(checkpointer=saver)
        snapshot = graph.get_state(config)
    return bool(snapshot.values) and not snapshot.next


def build_waiting(ctx: RunContext) -> bool:
    """True when the build thread is paused at a human stop, so a ``--decision`` has a
    question to answer; a crashed or running thread is not (I-163)."""
    config = {"configurable": {"thread_id": ctx.thread_id}}
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        graph: Any = build_product_build_graph(ctx, saver).compile(checkpointer=saver)
        snapshot = graph.get_state(config)
    return any(task.interrupts for task in snapshot.tasks)


def load_build_state(ctx: RunContext) -> ProductBuildState:
    """The latest checkpointed state of a build thread (``scio report``)."""
    config = {"configurable": {"thread_id": ctx.thread_id}}
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        graph: Any = build_product_build_graph(ctx, saver).compile(checkpointer=saver)
        values = graph.get_state(config).values
    if not values:
        raise LookupError(f"no checkpoint for thread {ctx.thread_id!r}")
    return ProductBuildState.model_validate(values)


def progress_summary(path: Path) -> str:
    """``scio status``: the product's progress.json as text."""
    progress = ProgressFile.from_json(path.read_text(encoding="utf-8"))
    lines = [
        f"product {progress.product} (stack {progress.stack}) "
        f"bootstrap {(progress.bootstrap_commit or '-')[:12]} "
        f"build thread {progress.build_thread or '-'}",
        f"milestones: {len(progress.milestones)} done · features: "
        f"{sum(1 for f in progress.features if f.status == 'done')} done / "
        f"{len(progress.features)} total · ${sum(m.usd for m in progress.milestones):.4f}",
    ]
    for m in progress.milestones:
        pr = f"PR #{m.pr_number}" if m.pr_number else (m.pr_url or "-")
        lines.append(
            f"  {m.id} [{m.status}] {m.title}: {', '.join(m.features)} · {pr} · ${m.usd:.4f}"
        )
    for f in progress.features:
        extra = f" · {f.tier} · {(f.commit or '')[:12]}" if f.commit else ""
        lines.append(f"  {f.id} [{f.status}] {f.description}{extra}")
    return "\n".join(lines)
