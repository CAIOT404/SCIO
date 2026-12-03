"""``verify``: tests and lint are ground truth. Decides feature status, step completion,
exit reasons, and (T1/T2) the triage decision the next edge reads."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any, Literal

from scio.aci.tools import SKIPPED_ONLY, SKIPS_NOTE, RunTestsInput, ToolError, run_tests
from scio.graph.nodes.common import changed_since_head, diff_stat, fact
from scio.graph.run_context import RunContext
from scio.loop.escalation import decide, exit_for, review_decision
from scio.loop.exits import check_exit
from scio.state.models import ExitReason, FeatureStatus, ProgressLedger, Role, SCIOState
from scio.state.signatures import advance
from scio.toolchain import Toolchain, python_toolchain

Node = Callable[[SCIOState], dict[str, Any]]


def lint(ctx: RunContext) -> str:
    """The toolchain's lint findings on the sandbox tree, or '' when clean or unavailable."""
    tc = ctx.toolchain
    r = ctx.sandbox.exec(tc.lint_argv("."), timeout_s=120)
    findings = tc.lint_findings(r.exit_code, r.stdout, "")
    return (findings or "")[:3000]


QUALITY_HINT = (
    "These checks are the product's quality bar; the milestone is held to the same bar. "
    "Coverage counts the product's own code run inside the test process: test logic by "
    "importing it (a test that starts the app as a child process does not count), and mark "
    "code only a started process runs (the serve loop) with the coverage tool's ignore comment."
)


def quality(ctx: RunContext) -> str:
    """Product feature runs: the profile's ``verify: true`` checks (the coverage floor, the
    type check), so a feature meets the bar ``integrate`` holds the milestone to (M11, I-091).
    '' when they pass or are skipped (tool absent), and always in task mode."""
    if ctx.quality_values is None:
        return ""
    failed: list[str] = []
    for check in ctx.toolchain.quality_checks():
        if not check.verify:
            continue
        r = ctx.sandbox.exec(check.command(ctx.quality_values), timeout_s=check.timeout_s)
        if check.outcome(r.exit_code, r.output) == "failed":
            failed.append(f"[{check.name}] FAILED (exit {r.exit_code})\n{r.output[-2000:]}")
    return "\n\n".join([*failed, QUALITY_HINT]) if failed else ""


SELECTOR_SEP = " ; "


def is_path_selector(selector: str, toolchain: Toolchain | None = None) -> bool:
    """``path::name`` node ids and source paths are positional targets; else a filter."""
    return (toolchain or python_toolchain()).is_path_selector(selector)


def selector_input(root: str, selector: str, toolchain: Toolchain | None = None) -> RunTestsInput:
    """Turn one reported test selector into a ``run_tests`` call (ledger I-031)."""
    s = selector.strip()
    if is_path_selector(s, toolchain):
        path = s if s.startswith(root) or s[1:3] == ":\\" or s.startswith("/") else f"{root}/{s}"
        return RunTestsInput(path=path)
    return RunTestsInput(filter=s)


def join_selectors(selectors: list[str]) -> str:
    return SELECTOR_SEP.join(dict.fromkeys(s.strip() for s in selectors if s.strip()))


def split_selectors(test_filter: str) -> list[str]:
    return [s for s in (x.strip() for x in test_filter.split(SELECTOR_SEP)) if s]


SKIP_HINT = (
    " (a skipped test proves nothing: black-box acceptance tests run only at integrate, "
    "against the started app; prove the feature with tests that run here, in-process; "
    "existing tests count)"
)
UNVERIFIED_SKIP_HINT = (
    " (a feature test that skipped verified nothing, so this feature is not verified: make "
    "the skipped test run here. Import what it needs plainly, never through importorskip or "
    "a skip marker: the product's environment has it, or a missing package goes in the "
    "product's dependencies, from the approved list, and the install phase installs it. Or "
    "remove the skip)"
)
"""Appended to a feature's own selector run that passed with a ``skipped (not verified)``
line (issue #169, part B): the skips the whole-suite run leaves are reported, a feature's own
are a failure."""


def _unverified_skip(out: str) -> bool:
    """A passing ``run_tests`` result that names skips outside the acceptance directory."""
    return out.startswith("all tests passed") and f"\n{SKIPS_NOTE}:" in out


def _run(ctx: RunContext, flt: str | None, runs: list[int] | None = None) -> tuple[str, bool]:
    """The whole suite (the regression check): nothing may fail; skips are not failures, and
    a skip it names fails no feature (issue #169: integration and the gate report them).
    ``runs`` counts the ``run_tests`` calls (the verify event's ``suite_runs``, issue #191)."""
    if runs is not None:
        runs.append(1)
    try:
        out = run_tests(ctx.sandbox, RunTestsInput(filter=flt), toolchain=ctx.toolchain)
    except ToolError as exc:
        return str(exc), False
    return out, out.startswith(("all tests passed", SKIPPED_ONLY))


def _run_selectors(
    ctx: RunContext, test_filter: str, runs: list[int] | None = None
) -> tuple[str, bool]:
    """Run every selector in a feature's ``test_filter``; all must pass and collect tests, and
    none may skip outside the acceptance directory (issue #169): a skipped feature test
    verified nothing. The result keeps the skip line, so the feature's output names it.
    ``runs`` counts the ``run_tests`` calls, one per selector (issue #191)."""
    chunks: list[str] = []
    ok_all = True
    for sel in split_selectors(test_filter):
        inp = selector_input(ctx.sandbox.root, sel, ctx.toolchain)
        if runs is not None:
            runs.append(1)
        try:
            out = run_tests(ctx.sandbox, inp, toolchain=ctx.toolchain)
            ok = out.startswith("all tests passed")
        except ToolError as exc:
            out, ok = str(exc), False
        if out.startswith("no tests collected"):
            ok = False
            out += f" (selector matched nothing: use {ctx.toolchain.selector_help})"
        if out.startswith(SKIPPED_ONLY):  # a feature's proof must run (I-097)
            ok = False
            out += SKIP_HINT
        if _unverified_skip(out):  # and every test of it must run (issue #169)
            ok = False
            out += UNVERIFIED_SKIP_HINT
        label = f"path={inp.path!r}" if inp.path else f"filter={inp.filter!r}"
        chunks.append(f"[run_tests {label}]\n{out}")
        ok_all &= ok
    return "\n\n".join(chunks), ok_all


def _record(
    ctx: RunContext,
    feature_ids: list[str],
    ok: bool,
    progress: ProgressLedger,
    seconds: float,
    suite_runs: int,
) -> None:
    """A product feature run's ``verify`` event (issue #191), one per run of the node; task
    mode records none. Imported here: ``scio.product`` imports the graph at its top."""
    from scio.product.events import append_event, feature_events_path

    append_event(
        feature_events_path(ctx),
        "verify",
        ctx.thread_id,
        feature_ids=feature_ids,
        ok=ok,
        failure_kind=progress.last_failure_kind,
        seconds=round(seconds, 3),
        suite_runs=suite_runs,
        iteration=progress.iterations,
    )


def verify(ctx: RunContext) -> Node:
    """Ground truth, in order: changes exist; feature tests exist and pass; suite passes; lint;
    in a product feature run, the profile's verify-time quality checks (M11)."""

    def node(state: SCIOState) -> dict[str, Any]:
        started = time.monotonic()
        runs: list[int] = []  # one item per run_tests call: the event's suite_runs (#191)
        outputs: list[str] = []
        tests_ok = True
        no_changes = False

        # 0. Something must have changed since the base commit.
        changed = diff_stat(ctx.sandbox, state.github.base_sha)
        if changed.startswith("(no changes"):
            tests_ok = False
            no_changes = True
            outputs.append(
                "[diff] no changes since the base commit; nothing to verify. A step must "
                "change code or tests; do not treat a step as exploration"
            )

        # 1. Feature tests for the features in scope (the current step, or all in T0).
        reported = state.last_worker_output.tests_added if state.last_worker_output else []
        fallback = join_selectors(reported) or None
        step = state.current_step()
        scope_ids = (
            set(step.feature_ids) if step is not None else {f.id for f in state.feature_list}
        )
        features = [
            f
            if f.test_filter or f.id not in scope_ids
            else f.model_copy(update={"test_filter": fallback})
            for f in state.feature_list
        ]
        in_scope = [f for f in features if f.id in scope_ids]
        per_filter_ok: dict[str | None, bool] = {}
        for flt in sorted({f.test_filter for f in in_scope if f.test_filter}):
            out, ok = _run_selectors(ctx, flt, runs)
            unproven = "matched nothing" in out or SKIPPED_ONLY in out or SKIPS_NOTE in out
            if not ok and fallback and fallback != flt and unproven:
                # The plan guessed test names before the tests existed (I-037). The tests the
                # worker actually reports are the ground truth; adopt them if they pass.
                out2, ok2 = _run_selectors(ctx, fallback, runs)
                out += f"\n\n[plan filter matched nothing; trying worker-reported tests]\n{out2}"
                if ok2:
                    ok = True
                    features = [
                        f.model_copy(update={"test_filter": fallback})
                        if f.id in scope_ids and f.test_filter == flt
                        else f
                        for f in features
                    ]
                    per_filter_ok[fallback] = True
            per_filter_ok[flt] = ok
            tests_ok &= ok
            outputs.append(out)
        if not any(f.test_filter for f in in_scope):
            tests_ok = False
            outputs.append(
                "[tests] no feature tests reported. In tests_added, list the tests that prove "
                f"each feature ({ctx.toolchain.selector_help}); existing tests count, you do "
                "not have to write new ones"
            )

        # 2. Whole suite (regressions) and 3. lint.
        out, ok = _run(ctx, None, runs)
        tests_ok &= ok
        outputs.append(f"[run_tests all]\n{out}")
        lint_out = lint(ctx)
        if lint_out:
            outputs.append(f"[lint]\n{lint_out}")
        # 4. Product feature runs: the quality checks the milestone will be held to (M11).
        quality_out = quality(ctx) if tests_ok and not lint_out else ""
        if quality_out:
            outputs.append(quality_out)
        all_ok = tests_ok and not lint_out and not quality_out
        text = "\n\n".join(outputs)
        ref = ctx.artifacts.put("test_output", text, produced_by=Role.TESTER)

        features = [
            f.model_copy(
                update={
                    "status": FeatureStatus.PASSING
                    if all_ok and f.id in scope_ids and per_filter_ok.get(f.test_filter, False)
                    else (
                        FeatureStatus.PASSING
                        if f.status is FeatureStatus.PASSING and f.id not in scope_ids
                        else FeatureStatus.FAILING
                    ),
                    "evidence": ref if f.id in scope_ids else f.evidence,
                }
            )
            for f in features
        ]
        progress = advance(
            state.progress,
            features,
            error_text=None if all_ok else text,
            signature_fn=ctx.toolchain.error_signature,
        )
        progress.last_failure_kind = (
            "none"
            if all_ok
            else "no_changes"
            if no_changes
            else "lint_only"
            if tests_ok and lint_out
            else "quality"
            if tests_ok
            else "tests"
        )
        plan = state.plan
        if all_ok and plan is not None and step is not None:
            steps = [
                s.model_copy(update={"done": True}) if s.id == step.id else s for s in plan.steps
            ]
            plan = plan.model_copy(update={"steps": steps})  # git_checkpoint advances the step

        # Escalation outcome: a pending advisor call is resolved by the next passing verify.
        escalations = list(state.escalations)
        if escalations and escalations[-1].outcome == "pending":
            escalations[-1] = escalations[-1].model_copy(
                update={"outcome": "resolved" if all_ok else "unresolved"}
            )

        exit_reason = state.exit_reason
        triage_decision = None
        if not all_ok and exit_reason is None:
            exit_reason = check_exit(progress, ctx.budget, ctx.limits)
        if all_ok and exit_reason is None and progress.stall_count > ctx.limits.max_stall:
            # Passing verifies that change nothing (no new commit, same step) are a loop,
            # not progress; the stall cap applies to them too (I-046).
            exit_reason = ExitReason.STALL
        if not all_ok and exit_reason is None and plan is not None:
            probe = state.model_copy(update={"progress": progress, "feature_list": features})
            worker = probe.last_worker_output
            if worker is not None:
                # Plan drift compares what git says changed, never the worker's own spelling
                # of its paths (I-166); the state keeps the worker's report as it was.
                git_changed = changed_since_head(ctx.sandbox)
                actual = worker.model_copy(update={"files_touched": git_changed})
                probe = probe.model_copy(update={"last_worker_output": actual})
            triage_decision = decide(probe, ctx.escalation, root=ctx.sandbox.root)
            exit_reason = exit_for(triage_decision)
        if all_ok and exit_reason is None and plan is not None:
            # ADR 0008: a passing high-impact diff gets one advisor review before commit.
            probe = state.model_copy(update={"progress": progress})
            triage_decision = review_decision(probe, ctx.escalation)
        entry = fact(
            f"verify: {'all checks passed' if all_ok else progress.last_failure_kind} "
            f"(iteration {progress.iterations}, stall {progress.stall_count})"
            + (
                f"; triage -> {triage_decision.route} ({triage_decision.reason})"
                if triage_decision
                else ""
            ),
            source=Role.TESTER,
        )
        _record(ctx, sorted(scope_ids), all_ok, progress, time.monotonic() - started, len(runs))
        return {
            "feature_list": features,
            "progress": progress,
            "plan": plan,
            "escalations": escalations,
            "triage": triage_decision,
            "artifacts": {**state.artifacts, "verify:last": ref},
            "exit_reason": exit_reason,
            "task_ledger": [entry],
            "phase": "checkpoint" if all_ok else "implement",
        }

    return node


def after_verify(state: SCIOState) -> Literal["checkpoint", "t0_loop", "triage", "halt"]:
    """T0: loop back to the coder. T1/T2: the triage edge decides debug / advise / halt."""
    if state.exit_reason is not None:
        return "halt"
    if state.progress.last_failure_kind == "none":
        # ADR 0008: verify stores an advise decision for a passing high-impact diff.
        reviewing = state.triage is not None and state.triage.route == "advise"
        return "triage" if reviewing and state.plan is not None else "checkpoint"
    return "t0_loop" if state.plan is None else "triage"
