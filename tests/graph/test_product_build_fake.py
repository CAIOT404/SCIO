"""M8 acceptance on the Fake provider (ADR 0011): a bootstrapped two-milestone product is
built feature by feature through the task graph on the milestone branch, integration checks
and the milestone gate run on the merged branch, a milestone PR stops for the human, and a
crash between features or after the PR resumes with no duplicated issue, commit or PR."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from evals.fake_scripts import ScriptedResponder
from scio.graph.build import compile_graph
from scio.graph.checkpointer import open_checkpointer
from scio.graph.effects import effect_key
from scio.graph.run_context import RunContext
from scio.harness.budget import BudgetGuard, BudgetLimits
from scio.harness.config import ModelsConfig, ProviderRegistry
from scio.harness.core import Harness
from scio.harness.failures import FatalError, RetryableError
from scio.harness.github.client import GitHubClient, GitHubError
from scio.harness.providers.fake import FakeProvider, FakeReply
from scio.harness.retry import RetryPolicy
from scio.harness.types import CompletionRequest
from scio.product import resume_product, run_product
from scio.product.build import (
    MILESTONES_DIR,
    after_release_check,
    build_thread_id,
    check_lines,
    integrate,
    integration_checks,
    integration_verdicts,
    milestone_gate,
    release_check,
    render_milestone_pr_body,
    resume_build,
    run_build,
)
from scio.product.progress import PRODUCT_MD, PROGRESS_PATH, ProgressFile, parse_product_md
from scio.settings import Settings
from scio.state.models import (
    FeatureRun,
    MilestoneFeatureOutput,
    MilestonePlan,
    ProductBuildState,
    ProductFeature,
    ProductSpec,
    SCIOState,
    Tier,
)
from scio.toolchain import Toolchain, get_toolchain, python_toolchain
from tests.node_support import requires_node
from tests.unit.test_github_client import FakeGh

PROMPT = "A CLI todo app with tags and JSON export"
PRODUCT = "todo_cli"
Responder = Callable[[CompletionRequest], Any]


class Crash(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _no_ci_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake GitHub answers at once; a status that is not final must not make a test
    poll for the real wait (15 minutes)."""
    monkeypatch.setattr("scio.product.pr_ci.CI_WAIT_S", 0.0)
    monkeypatch.setattr("scio.product.pr_ci.CI_POLL_S", 0.0)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        provider_override="fake",
        checkpoint_dsn=f"sqlite:///{(tmp_path / 'ckpt.sqlite').as_posix()}",
    )


def _harness(settings: Settings, responder: Responder) -> Harness:
    config = ModelsConfig.load(settings.models_path)
    registry = ProviderRegistry(config, settings)
    registry.register("fake", FakeProvider(responder=responder))
    return Harness(
        config,
        registry,
        settings=settings,
        budget=BudgetGuard(BudgetLimits(tokens_max=2_000_000, usd_max=20.0)),
        retry=RetryPolicy(max_attempts=2, base_delay_s=0, jitter=False),
        sleep=lambda _s: None,
    )


def _ctx(
    tmp_path: Path,
    harness: Harness,
    thread: str,
    *,
    github: GitHubClient | None = None,
) -> RunContext:
    return RunContext.create(
        thread_id=thread,
        sandbox_root=tmp_path / "product",
        tier="T1",
        tier_pin="T1",
        settings=harness.settings,
        harness=harness,
        work_dir=tmp_path / ".scio",
        github=github,
    )


def _bootstrap(tmp_path: Path, responder: Responder | None = None) -> Harness:
    """``scio new`` on the Fake: an empty directory becomes the bootstrapped product."""
    harness = _harness(_settings(tmp_path), responder or ScriptedResponder())
    ctx = _ctx(tmp_path, harness, "new-1")
    try:
        run_product(ctx, prompt=PROMPT)
        resume_product(ctx, "answers")
        out = resume_product(ctx, "approve")
        assert out.state.phase == "done" and out.state.bootstrap_commit
    finally:
        ctx.close()
    return harness


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _subjects(repo: Path, ref: str = "HEAD") -> list[str]:
    return _git(repo, "log", "--format=%s", ref).splitlines()


def _progress(repo: Path) -> ProgressFile:
    return ProgressFile.from_json((repo / PROGRESS_PATH).read_text(encoding="utf-8"))


def _feature_state(ctx: RunContext, thread: str) -> SCIOState:
    with open_checkpointer(ctx.settings.checkpoint_dsn) as saver:
        values = compile_graph(ctx, saver).get_state({"configurable": {"thread_id": thread}}).values
    return SCIOState.model_validate(values)


def _ci_green(repo: Path, toolchain: Toolchain | None = None) -> None:
    """The product's own CI commands pass on ``main`` (the profile's lint and test commands;
    a linter the product's devDependencies would install may be absent)."""
    tc = toolchain or python_toolchain()
    lint = subprocess.run(tc.lint_argv("."), cwd=repo, capture_output=True, text=True)
    assert tc.lint_findings(lint.returncode, lint.stdout, lint.stderr) is None, lint.stdout
    tests = subprocess.run(
        tc.test_argv(filter=None, path=None), cwd=repo, capture_output=True, text=True
    )
    assert tc.test_outcome(tests.returncode, tests.stdout) == "passed", tests.stdout + tests.stderr


# ---------- the loop ----------


def test_two_milestone_product_builds_through_the_task_graph(tmp_path: Path) -> None:
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        # M1 = P1 (T0) + P2 (T1): both features run, the branch integrates, the PR waits.
        out = run_build(ctx)
        assert out.paused and out.interrupt is not None, out.state.ledger[-3:]
        s = out.state
        assert s.phase == "merge_wait" and s.milestone and s.milestone.id == "M1"
        assert s.milestone.feature_ids() == ["P1", "P2"]
        assert [(r.feature_id, r.tier, r.status) for r in s.feature_runs] == [
            ("P1", Tier.T0, "passed"),
            ("P2", Tier.T1, "passed"),
        ]
        assert all(
            r.commit_sha and r.usd > 0 and r.exit_reason == "success" for r in s.feature_runs
        )
        assert s.integration_ok is True and s.last_gate and s.last_gate.verdict == "pass"
        assert s.pr and s.pr.body_path == f"{MILESTONES_DIR}/M1-pr.md"
        assert out.interrupt["branch"] == "milestone/1" and out.interrupt["cost_usd"] > 0
        assert out.interrupt["features"] == ["P1: passed", "P2: passed"]
        # offline issues: one file per feature, committed once on the milestone branch
        assert sorted(p.name for p in (repo / ".scio/product/issues").iterdir()) == [
            "P1.md",
            "P2.md",
        ]
        m1 = _subjects(repo, "milestone/1")
        assert sum("[scio:issues:M1]" in x for x in m1) == 1
        assert (
            sum(x.startswith("feat:") for x in m1) == 2
            and sum(x.startswith("docs:") for x in m1) == 2
        )
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "milestone/1"
        body = (repo / s.pr.body_path).read_text(encoding="utf-8")
        assert "| P1 " in body and "| P2 " in body and "## Milestone gate" in body

        # typed handoff: the feature thread's own state agrees with the product's record
        p2 = s.latest_run("P2")
        assert p2 is not None and p2.thread_id == f"{ctx.thread_id}-p2-a1"
        inner = _feature_state(ctx, p2.thread_id)
        assert (
            inner.task.base_branch == "milestone/1" and inner.task.title == "P2: Add and list todos"
        )
        assert inner.task.acceptance == ["`todo export --json` prints valid JSON with tags"] or (
            inner.task.acceptance == ["`todo add x` then `todo list` prints x"]
        )
        assert (
            inner.routing
            and inner.routing.tier is Tier.T1
            and inner.routing.classifier_model == "pinned"
        )
        assert inner.github.head_sha == p2.commit_sha and inner.github.branch == p2.branch
        assert (
            inner.github.branch == "agent/p2-add-and-list-todos" and inner.github.pr_number is None
        )
        assert round(inner.budgets.usd_used, 4) == p2.usd and inner.phase == "done"

        # human merges (offline: the orchestrator merges locally), M2 = P3 runs, waits again
        out = resume_build(ctx, "merge")
        assert out.paused and out.state.milestone and out.state.milestone.id == "M2"
        assert out.state.milestones_done == ["M1"]
        assert [r.feature_id for r in out.state.feature_runs] == ["P1", "P2", "P3"]
        progress = _progress(repo)
        assert [m.id for m in progress.milestones] == ["M1"] and progress.milestones[
            0
        ].status == "done"
        assert progress.milestones[0].merged_commit and progress.build_thread == ctx.thread_id
        assert [f.status for f in progress.features] == ["done", "done", "todo"]
        assert progress.feature("P2") and progress.feature("P2").commit == p2.commit_sha

        # the last merge leads to the release gate (M11): the bar is green on main, a human
        # approves, the changelog is cut, the tag and the artifact exist
        out = resume_build(ctx, "merged")
        assert out.paused and out.state.phase == "release_decision", out.state.ledger[-3:]
        assert out.state.milestones_done == ["M1", "M2"]
        rel = out.state.release
        assert rel is not None and rel.ok and rel.tag == "v0.1.0"
        assert out.interrupt and out.interrupt["tag"] == "v0.1.0"
        assert "[secrets] clean" in out.interrupt["report"]
        out = resume_build(ctx, "release")
        assert not out.paused and out.state.phase == "done" and out.state.exit_reason is None
        rel = out.state.release
        assert rel is not None and rel.commit and rel.url is None
        assert rel.artifacts == [".scio/sandbox/release/v0.1.0/todo_cli-0.1.0.tar.gz"]
    finally:
        ctx.close()

    progress = _progress(repo)
    assert [f.status for f in progress.features] == ["done", "done", "done"]
    assert [m.id for m in progress.milestones] == ["M1", "M2"]
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    main = _subjects(repo)
    assert (
        sum("[scio:merge:" in x for x in main) == 2
        and sum("[scio:progress:" in x for x in main) == 2
    )
    assert main[0] == "chore(release): v0.1.0 [scio:release:v0.1.0]"
    assert (
        _git(repo, "rev-parse", "v0.1.0^{commit}") == rel.commit == _git(repo, "rev-parse", "HEAD")
    )
    assert "## [0.1.0] - " in (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert (repo / rel.artifacts[0]).stat().st_size > 0
    assert _git(repo, "status", "--porcelain") == ""
    notes = (repo / "NOTES.md").read_text(encoding="utf-8")
    assert "M1 Milestone 1 merged" in notes and "M2 Milestone 2 merged" in notes
    assert (repo / "todo_cli" / "store.py").is_file() and (
        repo / "tests" / "test_export.py"
    ).is_file()
    _ci_green(repo)  # the product's own CI on main, ground truth


# ---------- crash and resume ----------


def _crash_at_gate_of(feature_title: str) -> ScriptedResponder:
    """A responder that dies once, at the task gate of the named feature."""
    inner = ScriptedResponder()
    armed = {"on": True}

    def responder(req: CompletionRequest) -> Any:
        schema = req.output_schema or {}
        props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        text = "\n".join(m.text() for m in req.messages)
        if "objective_met" in props and feature_title in text and armed["on"]:
            armed["on"] = False
            raise Crash(f"killed at the gate of {feature_title}")
        return inner(req)

    responder.inner = inner  # type: ignore[attr-defined]
    return responder  # type: ignore[return-value]


def test_crash_between_features_resumes_without_duplicates(tmp_path: Path) -> None:
    harness = _bootstrap(tmp_path, _crash_at_gate_of("P2: Add and list todos"))
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        with pytest.raises(Crash):
            run_build(ctx)
        # P1 finished and was recorded; P2's subgraph died at its gate, after its commits.
        before = _subjects(repo, "milestone/1..agent/p2-add-and-list-todos")
        assert sum(x.startswith("feat:") for x in before) == 1
        assert sum(x.startswith("docs:") for x in before) == 1
        out = resume_build(ctx, None)  # crash-style resume: no answer, same thread
        assert out.paused and out.state.phase == "merge_wait"
        runs = out.state.feature_runs
        assert [(r.feature_id, r.attempt, r.status) for r in runs] == [
            ("P1", 1, "passed"),
            ("P2", 1, "passed"),
        ]
        assert any("resuming thread" in e.text and "P2" in e.text for e in out.state.ledger)
        after = _subjects(repo, "milestone/1")
        assert sum("[scio:issues:M1]" in x for x in after) == 1
        assert sum(x.startswith("feat:") for x in after) == 2
        assert sum(x.startswith("docs:") for x in after) == 2
        assert sorted(p.name for p in (repo / ".scio/product/issues").iterdir()) == [
            "P1.md",
            "P2.md",
        ]
        assert len({r.thread_id for r in runs}) == 2
    finally:
        ctx.close()


def _github_product(
    tmp_path: Path, responder: Responder | None = None
) -> tuple[RunContext, FakeGh, Path, Path]:
    """A bootstrapped product with a bare origin and a canned ``gh`` (GitHub mode)."""
    harness = _bootstrap(tmp_path, responder)
    repo = tmp_path / "product"
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "main")
    fake = FakeGh()
    fake.origin = origin
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT), github=GitHubClient("o/r", runner=fake))
    return ctx, fake, repo, origin


def _squash_merge(origin: Path, fake: FakeGh, branch: str, pr: int) -> str:
    """What GitHub's squash button does: one new commit on origin main with the branch's
    tree, a new SHA, the branch's own commits left out of main's history (I-102)."""
    tree = _git(origin, "rev-parse", f"refs/heads/{branch}^{{tree}}")
    sha = _git(
        origin,
        *("-c", "user.name=GitHub", "-c", "user.email=noreply@github.com"),  # I-104
        *("commit-tree", tree, "-p", "refs/heads/main", "-m", f"{branch} (#{pr})"),
    )
    _git(origin, "update-ref", "refs/heads/main", sha)
    fake.merged.add(pr)
    return sha


def test_github_mode_survives_squash_merged_milestone_prs(tmp_path: Path) -> None:
    """I-102: M2's PR carries M1's progress commit; a squash merge replaces its SHA, so the
    old ``pull --ff-only`` failed. The sync resets local main to origin's when only SCIO's
    bookkeeping is local, and the build reaches the release gate with both milestones."""
    ctx, fake, repo, origin = _github_product(tmp_path)
    try:
        out = run_build(ctx, gh_repo="o/r")
        assert out.paused and out.state.phase == "merge_wait" and out.state.pr
        _squash_merge(origin, fake, "milestone/1", int(out.state.pr.number or 0))
        out = resume_build(ctx, "merged")
        assert out.paused and out.state.milestone and out.state.milestone.id == "M2"
        assert out.state.pr and out.state.pr.number
        squash2 = _squash_merge(origin, fake, "milestone/2", int(out.state.pr.number))
        out = resume_build(ctx, "merged")
        assert out.paused and out.state.phase == "release_decision", out.state.ledger[-3:]
        assert out.state.milestones_done == ["M1", "M2"]
        assert _git(repo, "rev-parse", "main~1") == squash2  # origin's squash + M2's record
        # the release PR, squash-merged too: M2's record and the cut reach origin main in it,
        # and the tag lands on origin main's history (I-103). Its CI is red first: the
        # release stop says so, and `recheck` reads it again once it is green (I-141)
        fake.ci_default = "fail"
        out = resume_build(ctx, "release")
        assert out.paused and out.state.release and out.state.release.pr_number
        question = str(out.interrupt["question"])
        assert "CI failed" in question and "is ready" not in question and "'recheck'" in question
        assert out.interrupt["ci"]["state"] == "failed"
        fake.ci_default = "pass"
        out = resume_build(ctx, "recheck")
        assert out.paused and out.state.phase == "release_merge_wait" and out.state.release
        assert "Release v0.1.0 is ready; CI passed" in str(out.interrupt["question"])
        assert out.state.release.pr_number
        squash3 = _squash_merge(origin, fake, "release/v0.1.0", out.state.release.pr_number)
        out = resume_build(ctx, "merged")
        assert not out.paused and out.state.phase == "done", out.state.ledger[-3:]
    finally:
        ctx.close()
    assert _git(origin, "rev-parse", "v0.1.0^{commit}") == squash3
    assert _git(repo, "rev-parse", "main") == squash3
    assert [m.id for m in _progress(repo).milestones] == ["M1", "M2"]
    assert "## [0.1.0] - " in (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert _git(repo, "status", "--porcelain") == ""


def test_github_mode_never_drops_a_human_commit_on_local_main(tmp_path: Path) -> None:
    """I-102: the reset applies only to SCIO's own bookkeeping; a human's commit that exists
    only on local main halts the build with ``sync_failed`` and stays where it is."""
    ctx, fake, repo, origin = _github_product(tmp_path)
    try:
        out = run_build(ctx, gh_repo="o/r")
        assert out.state.pr
        _squash_merge(origin, fake, "milestone/1", int(out.state.pr.number or 0))
        out = resume_build(ctx, "merged")
        assert out.state.pr and out.state.pr.number
        _git(repo, "checkout", "-q", "main")
        (repo / "LOCAL.md").write_text("a human's note\n", encoding="utf-8", newline="\n")
        _git(repo, "add", "LOCAL.md")
        _git(repo, "-c", "user.name=h", "-c", "user.email=h@x", "commit", "-q", "-m", "docs: note")
        _squash_merge(origin, fake, "milestone/2", int(out.state.pr.number))
        out = resume_build(ctx, "merged")
        assert not out.paused and out.state.exit_reason == "sync_failed", out.state.ledger[-2:]
        assert "docs: note" in out.state.ledger[-1].text
    finally:
        ctx.close()
    assert _git(repo, "log", "-1", "--format=%s", "main") == "docs: note"


def test_a_red_ci_is_never_called_ready_and_recheck_pushes_the_upgrade_made_at_the_stop(
    tmp_path: Path,
) -> None:
    """I-141, I-142 (the graphcalc run's S6): a product from the 0.9.0 scaffold, whose CI never
    installed the project, gets a red PR. The merge stop says so instead of "ready";
    ``scio upgrade`` at the stop commits the current install line on the milestone branch;
    ``recheck`` pushes it once, reads the new head's CI, and only then asks for the merge."""
    from scio.aci.sandbox.local import LocalSandbox
    from scio.product.scaffold import PYTHON_INSTALL
    from scio.product.upgrade import upgrade_product

    ctx, fake, repo, origin = _github_product(tmp_path)
    for rel in (".github/workflows/ci.yml", "README.md"):
        p = repo / rel
        old = p.read_text(encoding="utf-8").replace(PYTHON_INSTALL, "pip install ruff pytest")
        p.write_text(old, encoding="utf-8", newline="\n")
    scio_id = ("-c", "user.name=scio", "-c", "user.email=scio@users.noreply.github.com")
    _git(repo, *scio_id, "commit", "-q", "-am", "chore: the 0.9.0 scaffold's install line")
    _git(repo, "push", "-q", "origin", "main")
    fake.ci_default = "fail"
    try:
        out = run_build(ctx, gh_repo="o/r")
        assert out.paused and out.state.phase == "merge_wait" and out.state.pr
        number = int(out.state.pr.number or 0)
        red = out.state.pr.ci
        assert red and red.state == "failed" and "ci/checks (https://" in red.detail
        question = str(out.interrupt["question"])
        assert "is ready" not in question and "CI failed" in question and "'recheck'" in question
        assert out.interrupt["pr"]["ci"]["state"] == "failed"
        texts = [e.text for e in out.state.ledger]
        assert any(f"milestone PR #{number} not ready, CI failed" in t for t in texts)
        assert not any("ready for review" in t for t in texts)

        # at the stop, as the graphcalc session would: the upgrade lands on milestone/1
        assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == "milestone/1"
        report = upgrade_product(LocalSandbox(repo))
        assert any(a.startswith(".github/workflows/ci.yml: ") for a in report.added)
        fixed = _git(repo, "rev-parse", "milestone/1")
        assert report.commit == fixed
        assert _git(origin, "rev-parse", "refs/heads/milestone/1") != fixed  # not pushed yet
        fake.ci[fixed] = "pass"

        out = resume_build(ctx, "recheck")
        assert out.paused and out.state.phase == "merge_wait" and out.state.pr
        assert _git(origin, "rev-parse", "refs/heads/milestone/1") == fixed
        green = out.state.pr.ci
        assert green and green.state == "passed" and green.head == fixed
        assert f"is ready; CI passed on {fixed[:12]}" in str(out.interrupt["question"])
        key = effect_key(ctx.thread_id, "merge_wait", f"push:milestone/1:{fixed}")
        pushed = ctx.effects.get(key)
        assert pushed is not None and pushed.status == "done"
        reads = sum(1 for a, _ in fake.calls if a[:2] == ["pr", "checks"])
        again = resume_build(ctx, "recheck")  # the same head: read again, pushed once only
        assert again.paused and again.state.pr and again.state.pr.ci == green
        assert sum(1 for a, _ in fake.calls if a[:2] == ["pr", "checks"]) == reads + 1
        assert ctx.effects.get(key) == pushed

        subprocess.run(
            ["git", "update-ref", "refs/heads/main", "refs/heads/milestone/1"],
            cwd=origin,
            check=True,
        )
        fake.merged.add(number)
        out = resume_build(ctx, "merged")
        assert out.paused and out.state.milestone and out.state.milestone.id == "M2"
    finally:
        ctx.close()
    assert f"- run: {PYTHON_INSTALL}\n" in _git(origin, "show", "main:.github/workflows/ci.yml")


def test_a_merge_stop_without_a_ci_reading_asks_for_recheck() -> None:
    """I-141: a checkpoint from before the field (the graphcalc thread, paused on 0.9.0) has
    no CI reading; its stop says so and offers ``recheck``, never "ready"."""
    from scio.product.build import _ci_question
    from scio.state.models import CiStatus

    unread = _ci_question("Milestone M1 (x)", 6, "milestone/1", None)
    assert "CI not read yet" in unread and "'recheck'" in unread and "is ready" not in unread
    pending = _ci_question("Milestone M1 (x)", 6, "milestone/1", CiStatus(state="pending"))
    assert "CI is still running" in pending and "is ready" not in pending
    none = _ci_question("Release v0.1.0", 9, "release/v0.1.0", CiStatus(state="none"))
    assert "no CI checks reported" in none and "is ready" not in none


def test_github_mode_crash_after_the_pr_duplicates_nothing(tmp_path: Path) -> None:
    """Milestone, issues and the PR go through the GitHub client (a canned ``gh``); the branch
    is pushed to a bare origin; a resume after the PR re-applies no write; the merge is read
    back from GitHub and pulled."""
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "push", "-q", "-u", "origin", "main")
    fake = FakeGh()
    fake.origin = origin
    client = GitHubClient("o/r", runner=fake)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT), github=client)
    try:
        out = run_build(ctx, gh_repo="o/r")
        # a halt names its reason, so a parallel-run failure is diagnosable (I-145)
        assert out.paused and out.state.phase == "merge_wait", (
            f"exit_reason={out.state.exit_reason} phase={out.state.phase} "
            f"last ledger lines: {[e.text for e in out.state.ledger[-5:]]}"
        )
        s = out.state
        assert s.pr and s.pr.number and s.pr.url and s.pr.body_path is None
        assert s.issues == {"P1": 102, "P2": 103} or set(s.issues) == {"P1", "P2"}
        assert fake.milestones == {"M1: Milestone 1": min(fake.milestones.values())}
        assert [i["title"] for i in fake.issues.values()] == [
            "P1: Walking skeleton: the app starts, answers --version, and one smoke test passes",
            "P2: Add and list todos",
        ]
        assert not (repo / ".scio/product/issues").exists()  # GitHub holds the issues
        assert _git(origin, "rev-parse", "refs/heads/milestone/1") == _git(
            repo, "rev-parse", "milestone/1"
        )
        pr = next(iter(fake.prs.values()))
        assert pr["isDraft"] is False and "Closes #" in str(pr["body"])
        creates = lambda op: sum(1 for a, _ in fake.calls if a[:2] == op)  # noqa: E731
        assert creates(["pr", "create"]) == 1 and creates(["issue", "create"]) == 2
        milestone_posts = sum(
            1 for a, _ in fake.calls if a[0] == "api" and "-X" in a and "milestones" in " ".join(a)
        )
        assert milestone_posts == 1

        # the process dies after the PR: a resume with no answer asks again, writes nothing
        again = resume_build(ctx, None)
        assert again.paused and again.interrupt == out.interrupt
        assert creates(["pr", "create"]) == 1 and creates(["issue", "create"]) == 2
        assert len(fake.milestones) == 1

        # "merged" before the PR is merged: the orchestrator checks GitHub and asks again
        early = resume_build(ctx, "merged")
        assert early.paused and any("not merged yet" in e.text for e in early.state.ledger)
        # the human merges on GitHub: origin/main moves to the milestone head
        subprocess.run(
            ["git", "update-ref", "refs/heads/main", "refs/heads/milestone/1"],
            cwd=origin,
            check=True,
        )
        fake.merged.add(int(s.pr.number))
        out = resume_build(ctx, "merged")
        assert out.paused and out.state.milestone and out.state.milestone.id == "M2"
        assert out.state.milestones_done == ["M1"]
        progress = _progress(repo)
        assert progress.milestones[0].pr_number == s.pr.number
        assert progress.feature("P1") and progress.feature("P1").issue == s.issues["P1"]
        assert _git(repo, "merge-base", "--is-ancestor", "milestone/1", "main") == ""

        # M11: M2 merges on GitHub, the release gate approves, the tag is pushed, and the
        # Release create fails once; the resume publishes it once and pushes nothing twice
        m2 = out.state.pr
        assert m2 is not None and m2.number is not None
        subprocess.run(
            ["git", "update-ref", "refs/heads/main", "refs/heads/milestone/2"],
            cwd=origin,
            check=True,
        )
        fake.merged.add(int(m2.number))
        out = resume_build(ctx, "merged")
        assert out.paused and out.state.phase == "release_decision", out.state.ledger[-3:]
        assert "publish a GitHub Release" in str(out.interrupt["question"])
        # issue #58, I-103: the release goes through a PR like SCIO's own; nothing pushes main
        out = resume_build(ctx, "release")
        assert out.paused and out.state.phase == "release_merge_wait", out.state.ledger[-3:]
        rel = out.state.release
        assert rel is not None and rel.pr_number is not None
        assert _git(origin, "log", "-1", "--format=%s", "refs/heads/release/v0.1.0").startswith(
            "chore(release): v0.1.0"
        )
        assert creates(["release", "create"]) == 0  # no tag and no Release before the merge
        early = resume_build(ctx, "merged")  # not merged on GitHub yet: asked again
        assert early.paused and any("not merged yet" in e.text for e in early.state.ledger)
        subprocess.run(
            ["git", "update-ref", "refs/heads/main", "refs/heads/release/v0.1.0"],
            cwd=origin,
            check=True,
        )
        fake.merged.add(int(rel.pr_number))
        fake.fail_next_release = True
        with pytest.raises(GitHubError, match="502"):
            resume_build(ctx, "merged")
        tagged = _git(origin, "rev-parse", "v0.1.0^{commit}")
        assert tagged == _git(repo, "rev-parse", "v0.1.0^{commit}")
        assert tagged == _git(origin, "rev-parse", "refs/heads/main")  # the tag is on main (I-103)
        out = resume_build(ctx, None)
        assert not out.paused and out.state.phase == "done", out.state.ledger[-3:]
        rel = out.state.release
        assert rel is not None and rel.url == "https://github.com/o/r/releases/tag/v0.1.0"
        assert creates(["release", "create"]) == 2  # the failed one and the one that stuck
        assert list(fake.releases) == ["v0.1.0"]
        assets = fake.releases["v0.1.0"]["assets"]
        assert isinstance(assets, list) and str(assets[0]).endswith("todo_cli-0.1.0.tar.gz")
        assert "### Added" in str(fake.releases["v0.1.0"]["notes"])
    finally:
        ctx.close()


# ---------- orchestrator versus gate ----------


def _state_for_gate(
    ctx: RunContext, *, integration_ok: bool, statuses: list[str]
) -> ProductBuildState:
    spec = ProductSpec(
        name=PRODUCT,
        title="Todo",
        vision="v",
        users=["u"],
        features=[
            ProductFeature(id="P1", description="skeleton", acceptance=["a1"]),
            ProductFeature(id="P2", description="add", acceptance=["a2"]),
        ],
        quality_bar=["q"],
    )
    plan = MilestonePlan(
        number=1,
        title="t",
        branch="milestone/1",
        features=[MilestoneFeatureOutput(id="P1"), MilestoneFeatureOutput(id="P2")],
    )
    runs = [
        FeatureRun(feature_id=f"P{i + 1}", thread_id=f"t{i}", tier=Tier.T1, status=st)  # type: ignore[arg-type]
        for i, st in enumerate(statuses)
    ]
    return ProductBuildState(
        thread_id=ctx.thread_id,
        product_dir=str(ctx.sandbox.root),
        spec=spec,
        milestone=plan,
        feature_runs=runs,
        integration="[tests] failed" if not integration_ok else "[tests] passed",
        integration_ok=integration_ok,
        budgets=ctx.budget,
    )


def test_failing_integration_check_overrides_a_passing_milestone_gate(tmp_path: Path) -> None:
    harness = _harness(_settings(tmp_path), ScriptedResponder(milestone_gate_verdict="pass"))
    ctx = _ctx(tmp_path, harness, "build-gate")
    try:
        node = milestone_gate(ctx)
        patch = node(_state_for_gate(ctx, integration_ok=False, statuses=["passed", "passed"]))
        gate = patch["last_gate"]
        assert gate.verdict == "escalate_human" and gate.objective_met is False
        assert gate.reasoning.startswith("overridden: integration checks failed")
        assert patch["phase"] == "gate"

        patch = node(_state_for_gate(ctx, integration_ok=True, statuses=["passed", "skipped"]))
        assert patch["last_gate"].verdict == "escalate_human"
        assert "features not passed: P2" in patch["last_gate"].reasoning

        patch = node(_state_for_gate(ctx, integration_ok=True, statuses=["passed", "passed"]))
        assert patch["last_gate"].verdict == "pass" and patch["phase"] == "pr"
    finally:
        ctx.close()


def test_integration_checks_are_ground_truth_on_the_milestone_branch(tmp_path: Path) -> None:
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    _git(repo, "checkout", "-q", "-b", "milestone/1")
    ctx = _ctx(tmp_path, harness, "build-int")
    try:
        text, ok = integration_checks(ctx)
        assert ok and "[lint] clean" in text and "[tests] passed" in text
        # M9: the profile's quality bar runs after tests and lint; an absent tool is a skip
        for name in ("coverage", "build", "audit"):
            line = next(ln for ln in text.splitlines() if ln.startswith(f"[{name}]"))
            assert " passed" in line or " skipped: tool absent" in line, line
        (repo / "tests" / "test_broken.py").write_text(
            "def test_broken():\n    assert 1 == 2\n", encoding="utf-8", newline="\n"
        )
        text, ok = integration_checks(ctx)
        assert not ok and "[tests] failed" in text
        state = _state_for_gate(ctx, integration_ok=True, statuses=["passed", "passed"])
        # I-253: `integrate` checks the milestone branch as committed, so an attempt's
        # uncommitted file is dropped first and never decides the verdict either way
        patch = integrate(ctx)(state)
        assert patch["integration_ok"] is True and "exit_reason" not in patch
        assert not (repo / "tests" / "test_broken.py").exists()
        (repo / "tests" / "test_broken.py").write_text(
            "def test_broken():\n    assert 1 == 2\n", encoding="utf-8", newline="\n"
        )
        _git(repo, "add", "tests/test_broken.py")
        _git(repo, "commit", "-q", "-m", "test: a broken test on the milestone branch")
        patch = integrate(ctx)(state)
        assert patch["exit_reason"] == "integration_failed" and patch["integration_ok"] is False
    finally:
        ctx.close()


# ---------- escalations and human decisions across features ----------


def test_escalation_records_cross_from_the_feature_run_to_the_product(tmp_path: Path) -> None:
    """P3's first implementation is wrong (same error twice), the advisor is consulted and
    the guided fix passes: the product records the escalation, the PR body and the report
    show it."""
    harness = _bootstrap(tmp_path, ScriptedResponder(coder_mode="wrong_first", milestone_size=3))
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait"
        s = out.state
        assert s.milestone and s.milestone.feature_ids() == ["P1", "P2", "P3"]
        p3 = s.latest_run("P3")
        assert p3 is not None and p3.status == "passed"
        assert p3.escalations == 1 and p3.escalations_resolved == 1 and p3.iterations >= 4
        assert s.latest_run("P2") and s.latest_run("P2").escalations == 0
        inner = _feature_state(ctx, p3.thread_id)
        assert inner.escalations[0].outcome == "resolved" and inner.budgets.advisor_calls_used == 1
        assert s.pr and s.pr.body_path
        body = (repo / s.pr.body_path).read_text(encoding="utf-8")
        assert "| P3 Tags and JSON export | T1 | passed |" in body and "| 1/1 |" in body
        from scio.product.report import build_product_report

        report = build_product_report(s, [])
        md = report.to_markdown()
        assert "| P3 | 1 |" in md and "| 1/1 |" in md and report.features_usd > 0
    finally:
        ctx.close()


@pytest.mark.parametrize(
    ("scripted", "inner_pause"),
    [({"coder_mode": "idle"}, False), ({"gate_verdict": "escalate_human"}, True)],
    ids=["stall-exit", "escalate_human-interrupt"],
)
def test_feature_failure_stops_for_one_human_decision(
    tmp_path: Path, scripted: dict[str, Any], inner_pause: bool
) -> None:
    """A feature that halts (a stall exit, or the task graph's own human interrupt, here its
    gate's escalation) stops the build once: 'skip' defers it (the milestone goes on without
    it; the next milestone plans it again, I-116), 'retry' starts a new attempt on a new
    thread, anything else halts the build with feature_failed. A design question parks the
    feature instead (ADR 0020, ``tests/unit/test_question_channel.py``)."""
    harness = _bootstrap(tmp_path, ScriptedResponder(**scripted))
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt is not None
        assert out.interrupt["feature"] == "P1" and out.interrupt["thread"].endswith("-p1-a1")
        assert (out.interrupt["inner"] is not None) is inner_pause
        if inner_pause:
            assert out.interrupt["inner"]["reason"] == "escalate_human"
        # leftovers of the failed attempt (I-067): a stray file and a modified tracked file
        repo = tmp_path / "product"
        (repo / "tests" / "test_leftover.py").write_text(
            "def test_x():\n    pass\n", encoding="utf-8"
        )
        readme = repo / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "\nleftover\n", encoding="utf-8")
        out = resume_build(ctx, "skip")
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P2"
        assert out.state.latest_run("P1") and out.state.latest_run("P1").status == "skipped"
        assert not (repo / "tests" / "test_leftover.py").exists()
        assert "leftover" not in _git(repo, "show", "HEAD:README.md")
        assert "leftover" not in readme.read_text(encoding="utf-8")
        out = resume_build(ctx, "retry")
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P2"
        assert out.interrupt["thread"].endswith("-p2-a2")
        out = resume_build(ctx, "stop: fix the spec first")
        assert not out.paused and out.state.exit_reason == "feature_failed"
        runs = out.state.feature_runs
        assert [(r.feature_id, r.attempt, r.status) for r in runs] == [
            ("P1", 1, "skipped"),
            ("P2", 1, "failed"),
            ("P2", 2, "failed"),
        ]
        assert len({r.thread_id for r in runs}) == 3
        assert all(r.exit_reason not in (None, "success") for r in runs)
        assert any("fix the spec first" in n for n in out.state.human_notes)
    finally:
        ctx.close()


def test_a_skipped_feature_is_deferred_to_the_next_milestone_not_dropped(tmp_path: Path) -> None:
    """I-116 (live): 'skip' recorded the feature ``skipped``, which left the open set, so the
    loop never planned it again and reached the release without it. Now the skip defers: M1
    records both skipped features, M2 plans them again first, and the deferred feature runs
    again on its next attempt's thread: the build thread keeps M1's skipped run, which
    finishes the feature in M1 only. M2's PR and record count M2's runs, not M1's again."""
    harness = _bootstrap(tmp_path, ScriptedResponder(coder_mode="idle"))
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P1"
        question = out.interrupt["question"]
        assert "'skip' to defer it" in question and "remove it from PRODUCT.md" in question
        out = resume_build(ctx, "skip")
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P2"
        out = resume_build(ctx, "skip")
        # both features skipped: nothing was delivered, so the gate's pass is overridden and
        # the human is asked (a skip alone no longer stops the gate, #140)
        assert out.paused and out.state.phase == "gate", out.state.ledger[-3:]
        assert out.state.last_gate and "every feature was deferred by the owner" in (
            out.state.last_gate.reasoning
        )
        out = resume_build(ctx, "proceed")
        assert out.paused and out.state.phase == "merge_wait"
        assert out.interrupt and out.interrupt["features"] == ["P1: skipped", "P2: skipped"]
        out = resume_build(ctx, "merge")

        # M1 is recorded with its skipped features, which stay open ...
        progress = _progress(repo)
        assert [(m.id, m.features) for m in progress.milestones] == [("M1", ["P1", "P2"])]
        assert [(f.id, f.status) for f in progress.features] == [
            ("P1", "skipped"),
            ("P2", "skipped"),
            ("P3", "todo"),
        ]
        assert progress.open_feature_ids() == ["P1", "P2", "P3"]
        notes = (repo / "NOTES.md").read_text(encoding="utf-8")
        assert "M1 Milestone 1 merged by `scio build`: P1 skipped, P2 skipped" in notes
        # ... so the loop plans M2 rather than the release, with the deferred features first,
        # and P1 runs again: attempt 2 on a new thread, not M1's skipped run passed over
        s = out.state
        assert out.paused and out.interrupt, s.ledger[-3:]
        assert s.milestones_done == ["M1"] and s.release is None
        assert s.milestone and s.milestone.id == "M2" and s.milestone.feature_ids() == ["P1", "P2"]
        assert out.interrupt["feature"] == "P1" and out.interrupt["thread"].endswith("-p1-a2")
        assert [(r.feature_id, r.attempt, r.status, r.milestone) for r in s.feature_runs] == [
            ("P1", 1, "skipped", "M1"),
            ("P2", 1, "skipped", "M1"),
        ]
        texts = [e.text for e in s.ledger]
        assert sum("deferred to the next milestone" in t for t in texts) == 2
        assert any(t.startswith("M2 Milestone 2: P1@T0, P2@T1") for t in texts)
        assert any("deferred by a skip, planned again in M2: P1, P2" in t for t in texts)

        # skipped again in M2: M2's PR and record count M2's runs only, not M1's as well
        out = resume_build(ctx, "skip")
        assert out.paused and out.interrupt and out.interrupt["thread"].endswith("-p2-a2")
        out = resume_build(ctx, "skip")
        assert out.paused and out.state.phase == "gate"
        out = resume_build(ctx, "proceed")
        s = out.state
        assert out.paused and s.phase == "merge_wait" and s.pr and s.pr.body_path
        m1 = [r for r in s.feature_runs if r.milestone == "M1"]
        m2 = [r for r in s.feature_runs if r.milestone == "M2"]
        assert [(r.feature_id, r.attempt) for r in m2] == [("P1", 2), ("P2", 2)]
        assert s.milestone_runs() == m2 and all(r.usd > 0 for r in m1 + m2)
        body = (repo / s.pr.body_path).read_text(encoding="utf-8")
        assert f"Features: ${sum(r.usd for r in m2):.4f} over 2 run(s)" in body
        out = resume_build(ctx, "merge and stop")
        assert not out.paused and out.state.phase == "done"
    finally:
        ctx.close()
    progress = _progress(repo)
    assert [(m.id, m.usd) for m in progress.milestones] == [
        ("M1", round(sum(r.usd for r in m1), 4)),
        ("M2", round(sum(r.usd for r in m2), 4)),
    ]
    assert [f.status for f in progress.features] == ["skipped", "skipped", "todo"]
    notes = (repo / "NOTES.md").read_text(encoding="utf-8")
    assert "M2 Milestone 2 merged by `scio build`: P1 skipped, P2 skipped;" in notes


def test_a_milestone_pr_closes_only_the_issues_of_passed_features(tmp_path: Path) -> None:
    """I-116 sweep: the milestone PR said ``Closes #n`` for a skipped feature too, so with
    GitHub its merge closed the issue of a feature that was only deferred."""
    harness = _harness(_settings(tmp_path), ScriptedResponder())
    ctx = _ctx(tmp_path, harness, "build-closes")
    try:
        state = _state_for_gate(ctx, integration_ok=True, statuses=["passed", "skipped"])
        state = state.model_copy(update={"issues": {"P1": 11, "P2": 12}})
        assert state.spec is not None
        body = render_milestone_pr_body(state, state.spec)
        assert "Closes #11" in body and "Closes #12" not in body
        assert "Refs #12 (P2 deferred, not closed)" in body
    finally:
        ctx.close()


def test_the_release_gate_refuses_while_a_feature_is_not_done(tmp_path: Path) -> None:
    """I-116 defence in depth: with a skip deferring, the loop reaches the release only once
    every feature is done; a stale ``progress.json`` that still records one as not done stops
    the release with the features named, before anything is checked or tagged."""
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    progress = _progress(repo)
    for rec in progress.features:
        rec.status = "skipped" if rec.id == "P2" else "done"
    (repo / PROGRESS_PATH).write_text(progress.to_json(), encoding="utf-8", newline="\n")
    _git(repo, "commit", "-q", "-am", "chore: a stale progress record")
    ctx = _ctx(tmp_path, harness, "build-release-guard")
    try:
        spec = parse_product_md((repo / PRODUCT_MD).read_text(encoding="utf-8"))
        assert [f.id for f in spec.features] == ["P1", "P2", "P3"]
        state = ProductBuildState(
            thread_id=ctx.thread_id, product_dir=str(repo), spec=spec, budgets=ctx.budget
        )
        patch = release_check(ctx)(state)
        assert patch.get("exit_reason") == "release_failed", patch.get("phase")
        assert patch["phase"] == "halted" and "release" not in patch
        text = patch["ledger"][-1].text
        assert text.startswith("release refused") and "(P2 skipped)" in text
        assert "remove a feature from PRODUCT.md" in text
        assert after_release_check(state.model_copy(update={"exit_reason": "release_failed"})) == (
            "halt"
        )
    finally:
        ctx.close()
    assert _git(repo, "tag", "--list") == ""


def test_milestone_gate_escalation_asks_the_human(tmp_path: Path) -> None:
    harness = _bootstrap(tmp_path, ScriptedResponder(milestone_gate_verdict="escalate_human"))
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert (
            out.paused
            and out.interrupt
            and "Milestone gate verdict escalate_human" in out.interrupt["question"]
        )
        assert out.state.phase == "gate" and out.state.pr is None
        out = resume_build(ctx, "proceed")
        assert out.paused and out.state.phase == "merge_wait" and out.state.pr is not None
        out = resume_build(ctx, "stop")
        assert not out.paused and out.state.exit_reason == "stopped"
    finally:
        ctx.close()


# ---------- the CLI ----------


def test_cli_build_status_and_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from scio.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIO_PROVIDER_OVERRIDE", "fake")
    monkeypatch.setenv("SCIO_FAKE_SCRIPT", "1")
    monkeypatch.setenv("SCIO_CHECKPOINT_DSN", f"sqlite:///{(tmp_path / 'ckpt.sqlite').as_posix()}")
    target = str(tmp_path / "product")
    assert main(["status", "--product", target]) == 2  # nothing bootstrapped yet
    assert main(["new", "--prompt", PROMPT, "--dir", target, "--thread", "new-cli"]) == 0
    assert main(["new", "--thread", "new-cli", "--dir", target, "--decision", "answers"]) == 0
    assert main(["new", "--thread", "new-cli", "--dir", target, "--decision", "approve"]) == 0
    capsys.readouterr()
    assert main(["build", "--product", target]) == 0
    out = capsys.readouterr().out
    assert "PAUSED for a human" in out and "merge" in out and "P1 a1 T0 passed" in out
    assert main(["status", "--product", target]) == 0
    status = capsys.readouterr().out
    assert "milestones: 0 done" in status and "P1 [todo]" in status
    # "merge and stop": the milestone is recorded, the thread ends, nothing more is spent
    assert main(["build", "--product", target, "--decision", "merge and stop"]) == 0
    out = capsys.readouterr().out
    assert "milestones done M1" in out and "phase=done" in out and "current -" in out
    assert main(["status", "--product", target]) == 0
    status = capsys.readouterr().out
    assert "milestones: 1 done" in status and "M1 [done]" in status and "P3 [todo]" in status
    thread = f"build-{PRODUCT}-m1"
    assert main(["report", "--thread", thread, "--out", str(tmp_path / "reports")]) == 0
    report = capsys.readouterr().out
    assert f"# Product build {thread}" in report and "| P2 | 1 |" in report
    data = json.loads((tmp_path / "reports" / f"{thread}.json").read_text(encoding="utf-8"))
    assert data["milestones_done"] == ["M1"] and data["current_milestone"] is None
    # a feature thread inside the build is a task thread, whatever its name (I-066)
    assert main(["report", "--thread", f"{thread}-p2-a1", "--out", str(tmp_path / "reports")]) == 0
    assert f"# Run {thread}-p2-a1: P2: Add and list todos" in capsys.readouterr().out
    # the `scio new` thread has its own view; the task model crashed on it (I-108)
    assert main(["report", "--thread", "new-cli", "--out", str(tmp_path / "reports")]) == 0
    boot = capsys.readouterr().out
    assert "# Product bootstrap new-cli" in boot and f"product {PRODUCT}" in boot
    data = json.loads((tmp_path / "reports" / "new-cli.json").read_text(encoding="utf-8"))
    assert data["phase"] == "done" and data["bootstrap_commit"] and data["features"] >= 3
    # the next scio build starts a new thread for M2 (the m1 thread has ended)
    assert main(["build", "--product", target]) == 0
    out = capsys.readouterr().out
    assert f"build thread build-{PRODUCT}-m2" in out and "current M2" in out
    assert "P3 a1 T1 passed" in out and "PAUSED" in out


# ---------- M9: a dependency and an HTTP server through the whole loop ----------


def test_http_product_with_a_dependency_builds_and_passes_black_box_acceptance(
    tmp_path: Path,
) -> None:
    """M9 done criterion on the Fake: ``todo_api`` approves ``pyyaml`` (present offline through
    the host's packages), the install phase creates the product environment, P1 and P2 run
    through the task graph, and ``integrate`` starts the server, runs the black-box acceptance
    tests against it, and merges the milestone."""
    from evals.product_scripts_http import DEPENDENCY

    harness = _bootstrap(tmp_path, ScriptedResponder(product="todo_api", milestone_size=2))
    repo = tmp_path / "product"
    md = (repo / "PRODUCT.md").read_text(encoding="utf-8")
    assert "- kind: http" in md and f"- {DEPENDENCY}" in md
    assert (repo / "tests" / "acceptance" / "test_acceptance.py").is_file()
    ctx = _ctx(tmp_path, harness, build_thread_id("todo_api"))
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-4:]
        s = out.state
        assert [(r.feature_id, r.status) for r in s.feature_runs] == [
            ("P1", "passed"),
            ("P2", "passed"),
        ]
        assert any(
            "product environment created" in e.text and DEPENDENCY in e.text for e in s.ledger
        )
        # the ledger says which sandbox the build ran in and what a local one does not enforce
        notices = [e.text for e in s.ledger if e.text.startswith("sandbox: local")]
        assert notices and "not enforced" in notices[0]
        assert s.integration and "[acceptance] passed (http http://127.0.0.1:" in s.integration
        assert "[tests] passed" in s.integration and "[lint] clean" in s.integration
        out = resume_build(ctx, "merge and stop")
        assert out.state.phase == "done" and out.state.milestones_done == ["M1"]
    finally:
        ctx.close()
    assert (repo / "todo_api" / "store.py").read_text(encoding="utf-8").startswith('"""YAML')
    assert (repo / ".scio" / "sandbox" / "venv").is_dir()
    assert _git(repo, "status", "--porcelain") == ""  # the black-box run left no junk behind
    _ci_green(repo)


@pytest.mark.parametrize(
    "stack",
    ["python", pytest.param("node-ts", marks=requires_node)],
)
def test_same_spec_builds_in_both_stacks(tmp_path: Path, stack: str) -> None:
    """M10 done criterion on the Fake: the ``todo_api`` spec (health endpoint, create and list
    todos over HTTP) bootstraps and builds its first milestone in Python and in TypeScript.
    Every command comes from the profile: scaffold, install phase, lint, tests, the started
    server, the black-box acceptance run, the quality bar."""
    tc = get_toolchain(stack)
    responder = ScriptedResponder(product="todo_api", milestone_size=2, stack=stack)
    harness = _bootstrap(tmp_path, responder)
    repo = tmp_path / "product"
    md = (repo / "PRODUCT.md").read_text(encoding="utf-8")
    assert "- kind: http" in md and f"Stack: `{stack}`" in md
    assert (repo / tc.acceptance_dir).is_dir()
    assert not any(p.suffix == (".py" if stack == "node-ts" else ".ts") for p in repo.rglob("*"))
    ctx = _ctx(tmp_path, harness, build_thread_id("todo_api"))
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-4:]
        assert ctx.toolchain.name == stack  # load adopted the spec's stack
        s = out.state
        assert [(r.feature_id, r.status) for r in s.feature_runs] == [
            ("P1", "passed"),
            ("P2", "passed"),
        ]
        assert s.integration and "[acceptance] passed (http http://127.0.0.1:" in s.integration
        assert "[tests] passed" in s.integration and "[lint] clean" in s.integration
        # M11: the coverage floor and the stack-neutral release checks are real in both stacks
        assert "[coverage] passed" in s.integration and "[secrets] clean" in s.integration
        assert "[release files] present: README.md, CHANGELOG.md, LICENSE, Dockerfile" in (
            s.integration
        )
        assert "[readme] passed: 1 run command(s)" in s.integration
        if stack == "node-ts":
            assert "[typecheck] skipped: tool absent" in s.integration
            assert any("product environment not needed yet" in e.text for e in s.ledger)
        out = resume_build(ctx, "merge and stop")
        assert out.state.phase == "done" and out.state.milestones_done == ["M1"]
    finally:
        ctx.close()
    store = "src/store.ts" if stack == "node-ts" else "todo_api/store.py"
    assert (repo / store).is_file()
    assert _git(repo, "status", "--porcelain") == ""  # the black-box run left no junk behind
    tracked = _git(repo, "ls-files").splitlines()
    assert not any(t.startswith("node_modules/") or ".scio/sandbox" in t for t in tracked)
    _ci_green(repo, tc)


@requires_node
def test_install_phase_changes_are_committed_on_the_milestone_branch(tmp_path: Path) -> None:
    """I-085: ``npm install --save`` rewrites ``package.json`` and writes the lockfile outside
    any feature commit. They must land as one ``[scio:install]`` commit on the milestone
    branch, survive the pre-attempt reset, and leave a clean tree after the merge. A ``file:``
    package stands in for the registry, so the install runs offline."""
    responder = ScriptedResponder(
        product="todo_api", milestone_size=2, stack="node-ts", dependencies=["file:vendor/greet"]
    )
    harness = _bootstrap(tmp_path, responder)
    repo = tmp_path / "product"
    vendor = repo / "vendor" / "greet"
    vendor.mkdir(parents=True)
    (vendor / "package.json").write_text(
        '{"name": "greet", "version": "1.0.0", "main": "index.js"}\n',
        encoding="utf-8",
        newline="\n",
    )
    (vendor / "index.js").write_text(
        'module.exports = () => "hi";\n', encoding="utf-8", newline="\n"
    )
    _git(repo, "add", "vendor")
    _git(repo, "commit", "-q", "-m", "chore: vendor a local package")
    ctx = _ctx(tmp_path, harness, build_thread_id("todo_api"))
    try:
        out = run_build(ctx)
        last = "\n".join(e.text for e in out.state.ledger[-4:])
        assert out.paused and out.state.phase == "merge_wait", last
        assert [r.status for r in out.state.feature_runs] == ["passed", "passed"]
        out = resume_build(ctx, "merge and stop")
        assert out.state.phase == "done" and out.state.milestones_done == ["M1"]
    finally:
        ctx.close()
    assert _git(repo, "status", "--porcelain") == ""
    tracked = _git(repo, "ls-files").splitlines()
    assert "package-lock.json" in tracked
    assert '"greet": "file:vendor/greet"' in _git(repo, "show", "main:package.json")
    grep = ("--fixed-strings", "--grep=[scio:install:")
    install = _git(repo, "log", "main", "--format=%s", *grep)
    assert install.splitlines() == [
        "chore: install approved dependencies [scio:install:M1:plan_milestone]"
    ]
    sha = _git(repo, "log", "main", "-n1", "--format=%H", *grep)
    changed = _git(repo, "show", "--name-only", "--format=", sha)
    assert sorted(changed.splitlines()) == ["package-lock.json", "package.json"]


def test_a_feature_below_the_coverage_floor_is_fixed_inside_its_own_run(tmp_path: Path) -> None:
    """I-091: verify runs the profile's coverage check in a product feature run, so a feature
    that misses the floor fails its own verify (``quality``), triage sends it to the debugger,
    and the debugger's tests lift it; ``integrate`` never sees the miss. P2 covers 93% of the
    product as first written; the floor here is 95."""
    harness = _bootstrap(tmp_path, ScriptedResponder(product="todo_api", milestone_size=2))
    ctx = _ctx(tmp_path, harness, build_thread_id("todo_api"))
    ctx.settings = ctx.settings.model_copy(update={"coverage_floor": 95})
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-3:]
        s = out.state
        assert [(r.feature_id, r.status) for r in s.feature_runs] == [
            ("P1", "passed"),
            ("P2", "passed"),
        ]
        p2 = s.latest_run("P2")
        assert p2 is not None and p2.iterations == 2
        p2_ledger = [e.text for e in _feature_state(ctx, p2.thread_id).task_ledger]
        assert any("verify: quality" in t and "triage -> debug" in t for t in p2_ledger)
        assert s.integration and "[coverage] passed" in s.integration
    finally:
        ctx.close()
    assert (tmp_path / "product" / "tests" / "test_todos_errors.py").is_file()


def test_a_provider_failure_inside_a_feature_ends_the_build_gracefully(tmp_path: Path) -> None:
    """I-100 (live p002 re-run): a fatal provider error in P1's PR-body call crashed the whole
    product build as a traceback. It ends that attempt, recorded with its spend, and the
    build with ``feature_failed``; the next build starts attempt 2 and finishes."""
    inner = ScriptedResponder()
    armed = {"on": True}

    def responder(req: CompletionRequest) -> Any:
        props = (req.output_schema or {}).get("properties", {})
        if armed["on"] and "plan_vs_done" in props and "Walking skeleton" in str(req.messages):
            armed["on"] = False
            raise FatalError("claude -p failed: Reached maximum number of turns (3)")
        return inner(req)

    harness = _bootstrap(tmp_path, responder)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert not out.paused and out.state.exit_reason == "feature_failed", out.state.ledger[-2:]
        (run,) = out.state.feature_runs
        assert (run.feature_id, run.status, run.exit_reason, run.attempt) == (
            "P1",
            "failed",
            "error",
            1,
        )
        assert run.usd > 0 and "FatalError" in out.state.ledger[-1].text
    finally:
        ctx.close()
    ctx = _ctx(tmp_path, harness, f"{build_thread_id(PRODUCT)}-again")
    try:
        out = run_build(ctx)  # a later build: P1's attempt 2 runs and the milestone completes
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-3:]
        # I-165: the new thread takes the first thread's runs of M1 with the stored plan, so
        # P1 goes on to attempt 2 (as the halt said); before, it started over at attempt 1
        assert [(r.feature_id, r.attempt, r.status) for r in out.state.feature_runs] == [
            ("P1", 1, "failed"),
            ("P1", 2, "passed"),
            ("P2", 1, "passed"),
        ]
        assert any("M1 ran before in this build: P1 a1 failed" in e.text for e in out.state.ledger)
    finally:
        ctx.close()


def test_the_release_gate_can_be_declined_reentered_and_is_idempotent(tmp_path: Path) -> None:
    """M11: 'stop' at the release gate ends the build with nothing tagged; a later build of
    the finished product goes straight to the gate and releases; a build after that finds
    the tag and ends with nothing to do. No duplicate tag or changelog cut."""
    harness = _bootstrap(tmp_path, ScriptedResponder(milestone_size=4))  # one milestone
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-3:]
        out = resume_build(ctx, "merge")
        assert out.paused and out.state.phase == "release_decision"
        out = resume_build(ctx, "stop")
        assert not out.paused and out.state.phase == "done" and out.state.exit_reason is None
    finally:
        ctx.close()
    assert _git(repo, "tag", "--list") == ""

    for thread in (build_thread_id(PRODUCT, 2), "build-todo_cli-again"):
        ctx = _ctx(tmp_path, harness, thread)
        try:
            out = run_build(ctx)
            if thread.endswith("-m2"):  # every feature done: plan -> the release gate
                assert out.paused and out.state.phase == "release_decision", out.state.ledger
                out = resume_build(ctx, "release")
            assert not out.paused and out.state.phase == "done"
            assert out.state.release and out.state.release.tag == "v0.1.0"
        finally:
            ctx.close()
    assert "v0.1.0 already exists" in out.state.ledger[-1].text
    assert _git(repo, "tag", "--list") == "v0.1.0"
    assert sum("[scio:release:v0.1.0]" in s for s in _subjects(repo)) == 1
    assert _git(repo, "status", "--porcelain") == ""


def test_progress_sync_with_product_md_survives_the_first_feature_reset(tmp_path: Path) -> None:
    """The I-085 sweep: ``load`` re-adds a feature record that ``progress.json`` lacks. The
    write was uncommitted, so P1's pre-attempt reset reverted it and ``update_progress``
    wrote the stale file back; it is committed on the milestone branch now."""
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    progress = _progress(repo)
    last = progress.features[-1].id
    assert last not in ("P1", "P2")  # outside M1, so no feature run re-creates it
    progress.features = progress.features[:-1]
    (repo / PROGRESS_PATH).write_text(progress.to_json(), encoding="utf-8", newline="\n")
    _git(repo, "commit", "-q", "-am", "chore: an older progress file")
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-3:]
        out = resume_build(ctx, "merge and stop")
        assert out.state.phase == "done" and out.state.milestones_done == ["M1"]
    finally:
        ctx.close()
    assert _git(repo, "status", "--porcelain") == ""
    assert last in [f.id for f in _progress(repo).features]
    assert sum("[scio:sync:M1:plan_milestone]" in x for x in _subjects(repo, "main")) == 1


def test_a_hand_edit_of_product_md_survives_resets_merges_and_reaches_main(tmp_path: Path) -> None:
    """I-109: PRODUCT.md is the file a human may edit by hand, but ``scio build`` never
    committed it, and P1's pre-attempt reset wiped an edit made before the build. An edit
    made at the merge stop broke the offline merge's checkout of ``main`` and was only read
    by the next run. Now each edit is committed as bookkeeping on a milestone branch, carried
    across SCIO's checkouts, and re-read by the next milestone of the same thread."""
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    md = repo / PRODUCT_MD
    first, second = "Edited by hand before the build.", "Edited by hand at the M1 merge stop."
    # a product bootstrapped before I-107 can still promise other tools: the build says so
    bar = "## Quality bar (release gate)\n"
    md.write_text(
        md.read_text(encoding="utf-8")
        .replace("## Vision\n", f"## Vision\n{first}\n", 1)
        .replace(bar, f"{bar}- Tests use only the stdlib unittest module\n", 1),
        encoding="utf-8",
        newline="\n",
    )
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-3:]
        assert any(
            "contradicts the python profile" in e.text and "edit PRODUCT.md" in e.text
            for e in out.state.ledger
        )
        assert first in _git(repo, "show", f"milestone/1:{PRODUCT_MD}")  # survived P1's reset
        # the human edits again while the PR waits; milestone/1's PRODUCT.md now differs
        # from main's, so a plain checkout of main would refuse to run over the edit
        md.write_text(
            md.read_text(encoding="utf-8").replace(first, second), encoding="utf-8", newline="\n"
        )
        out = resume_build(ctx, "merge")
        assert out.paused and out.state.milestone and out.state.milestone.id == "M2"
        assert out.state.spec and second in out.state.spec.vision  # re-read for M2
        assert any("re-read" in e.text for e in out.state.ledger)
    finally:
        ctx.close()
    # M1's merge took the first edit; M1's progress commit on main records the edit made at
    # its merge stop (I-116 review), so main and milestone/2 both carry the second one
    merged = _git(repo, "log", "-1", "--format=%H", "--grep=Merge milestone/1", "main")
    assert first in _git(repo, "show", f"{merged}:{PRODUCT_MD}")
    progress_commit = _git(repo, "log", "-1", "--format=%H", "--grep=scio:progress:M1", "main")
    assert PRODUCT_MD in _git(repo, "show", "--name-only", "--format=", progress_commit)
    assert second in _git(repo, "show", f"main:{PRODUCT_MD}")
    assert second in _git(repo, "show", f"milestone/2:{PRODUCT_MD}")
    assert _git(repo, "status", "--porcelain", "--", PRODUCT_MD) == ""  # committed, not dangling


def test_a_feature_added_at_the_last_merge_stop_is_planned_not_left_out_of_the_release(
    tmp_path: Path,
) -> None:
    """I-116 with I-109: ``update_progress`` chose the route from ``progress.json`` alone, so
    a feature added to PRODUCT.md by hand at the last merge stop had no record yet: nothing
    was open, the build went to the release gate, and the release would ship without it.
    PRODUCT.md is re-read before the route is chosen now, so the feature gets its record and
    a milestone of its own."""
    responder = ScriptedResponder(milestone_size=4)  # one milestone builds P1, P2 and P3
    harness = _bootstrap(tmp_path, responder)
    repo = tmp_path / "product"
    md = repo / PRODUCT_MD
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.state.phase == "merge_wait", out.state.ledger[-3:]
        assert out.state.milestone and out.state.milestone.feature_ids() == ["P1", "P2", "P3"]
        bar = "## Quality bar (release gate)\n"
        text = md.read_text(encoding="utf-8")
        added = "### P4: Slugify todo titles\n- [ ] `todo slug A` prints a\n\n"
        md.write_text(text.replace(bar, added + bar, 1), encoding="utf-8", newline="\n")
        assert [f.id for f in parse_product_md(md.read_text(encoding="utf-8")).features][-1] == "P4"
        responder.coder_mode = "idle"  # P4 halts at once: this test is about the route
        out = resume_build(ctx, "merge")
        s = out.state
        assert s.milestones_done == ["M1"] and s.release is None, s.ledger[-3:]
        assert s.milestone and s.milestone.id == "M2" and s.milestone.feature_ids() == ["P4"]
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P4"
        assert s.spec and [f.id for f in s.spec.features] == ["P1", "P2", "P3", "P4"]
        texts = [e.text for e in s.ledger]
        assert any("P4 added from PRODUCT.md" in t for t in texts)
        assert any("1 open feature(s) left: P4" in t for t in texts)
        out = resume_build(ctx, "stop")
        assert not out.paused and out.state.exit_reason == "feature_failed"
    finally:
        ctx.close()
    # the record and the edit are committed with M2's bookkeeping, not left dangling on main
    recorded = ProgressFile.from_json(_git(repo, "show", f"milestone/2:{PROGRESS_PATH}"))
    assert [(f.id, f.status) for f in recorded.features] == [
        ("P1", "done"),
        ("P2", "done"),
        ("P3", "done"),
        ("P4", "todo"),
    ]
    assert "### P4: Slugify todo titles" in _git(repo, "show", f"milestone/2:{PRODUCT_MD}")
    # committed on main by M1's progress commit itself, so a release cut right there would
    # tag a main that agrees with PRODUCT.md (I-116 review)
    main_progress = ProgressFile.from_json(_git(repo, "show", f"main:{PROGRESS_PATH}"))
    assert "P4" in [f.id for f in main_progress.features]
    assert "### P4: Slugify todo titles" in _git(repo, "show", f"main:{PRODUCT_MD}")
    assert _git(repo, "tag", "--list") == ""


class _OneFeatureIdles(ScriptedResponder):
    """The coder idles in one feature's threads only (``idle_in``, e.g. ``-p2-``)."""

    def __init__(self, idle_in: str, **kw: Any) -> None:
        super().__init__(**kw)
        self.idle_in = idle_in
        self.threads: list[str] = []

    def __call__(self, req: CompletionRequest) -> FakeReply:
        thread = str(req.tags.get("thread", ""))
        self.threads.append(thread)
        self.coder_mode = "idle" if self.idle_in and self.idle_in in thread else "solve"
        return super().__call__(req)


def test_a_new_thread_on_a_started_milestone_goes_on_where_the_last_one_stopped(
    tmp_path: Path,
) -> None:
    """I-165 and I-164, graphcalc S11: P1 passed and P2 halted in the first thread, then the build
    stopped. The next `scio build` is a new thread; it reuses M1's stored plan and takes the
    first thread's runs: P1 counts as passed (its commit is on milestone/1) and is not built
    again, and P2 goes on to attempt 2."""
    responder = _OneFeatureIdles("-p2-")
    harness = _bootstrap(tmp_path, responder)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P2", out.state.ledger[
            -3:
        ]
        out = resume_build(ctx, "stop")
        assert not out.paused and out.state.exit_reason == "feature_failed"
    finally:
        ctx.close()
    responder.idle_in = ""
    # I-164: the halted attempt leaves edits behind, in a file main has another version of
    # (P1's changelog line is on milestone/1 only); `git checkout main` refused to run over it
    repo = tmp_path / "product"
    assert _git(repo, "diff", "main", "milestone/1", "--", "CHANGELOG.md")
    changelog = repo / "CHANGELOG.md"
    changelog.write_text(
        changelog.read_text(encoding="utf-8") + "left over\n", encoding="utf-8", newline="\n"
    )
    again = _ctx(tmp_path, harness, f"{build_thread_id(PRODUCT)}-r2")
    try:
        out = run_build(again)
        s = out.state
        assert out.paused and s.phase == "merge_wait", s.ledger[-3:]
    finally:
        again.close()
    assert [(r.feature_id, r.attempt, r.status) for r in s.feature_runs] == [
        ("P1", 1, "passed"),
        ("P2", 1, "failed"),
        ("P2", 2, "passed"),
    ]
    assert not any("-r2-p1-" in t for t in responder.threads)  # P1 never ran again
    assert any("M1 ran before in this build" in e.text for e in s.ledger)


def _leave_an_attempt_behind(repo: Path) -> str:
    """The tree a halted attempt leaves since #119 (issue #188, I-253): on the attempt's own
    branch, which holds a verified commit the milestone branch has not, with the attempt's
    next edit of the same file uncommitted and a new file beside it. A plain checkout of the
    milestone branch refuses to run over that edit. Returns the attempt's branch."""
    branch = _git(repo, "branch", "--show-current")
    assert branch.startswith("agent/"), branch
    changelog = repo / "CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    changelog.write_text(text + "verified step\n", encoding="utf-8", newline="\n")
    _git(repo, "commit", "-q", "-m", "feat: a verified step of the attempt", "--", "CHANGELOG.md")
    text = changelog.read_text(encoding="utf-8")
    changelog.write_text(text + "left over\n", encoding="utf-8", newline="\n")
    (repo / "tests" / "test_left_over.py").write_text(
        "def test_x():\n    pass\n", encoding="utf-8", newline="\n"
    )
    assert _git(repo, "diff", "milestone/1", "HEAD", "--", "CHANGELOG.md")
    return branch


def _nothing_left_over(repo: Path, ledger: list[Any]) -> None:
    assert not (repo / "tests" / "test_left_over.py").exists()
    on_milestone = _git(repo, "show", "milestone/1:CHANGELOG.md")
    assert "left over" not in on_milestone and "verified step" not in on_milestone
    assert any(
        "left uncommitted" in e.text and "CHANGELOG.md" in e.text and "I-253" in e.text
        for e in ledger
    ), [e.text for e in ledger]


def test_a_new_thread_starts_its_milestone_over_an_attempts_leftovers_on_its_own_branch(
    tmp_path: Path,
) -> None:
    """Issue #188, I-253 (budgettracker M1): P4's attempt timed out and halted the build on its
    own branch, past milestone/1 by a verified commit, with edits of the same files left
    uncommitted. The next `scio build` (thread -r2) crashed in `plan_milestone`: `git checkout
    -q milestone/1 failed: ... would be overwritten by checkout`. I-164 had assumed the
    leftovers sat on a branch with the milestone's own base. Now the new thread drops them,
    keeps its own uncommitted bookkeeping, and builds P2 again from milestone/1."""
    responder = _OneFeatureIdles("-p2-")
    harness = _bootstrap(tmp_path, responder)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P2"
        out = resume_build(ctx, "stop")
        assert not out.paused and out.state.exit_reason == "feature_failed"
    finally:
        ctx.close()
    responder.idle_in = ""
    repo = tmp_path / "product"
    _leave_an_attempt_behind(repo)
    again = _ctx(tmp_path, harness, f"{build_thread_id(PRODUCT)}-r2")
    try:
        out = run_build(again)
        s = out.state
        assert out.paused and s.phase == "merge_wait", s.ledger[-3:]
    finally:
        again.close()
    assert [(r.feature_id, r.attempt, r.status) for r in s.feature_runs] == [
        ("P1", 1, "passed"),
        ("P2", 1, "failed"),
        ("P2", 2, "passed"),
    ]
    _nothing_left_over(repo, s.ledger)


def test_a_retry_starts_clean_over_the_last_attempts_leftovers_on_its_own_branch(
    tmp_path: Path,
) -> None:
    """The I-253 sweep: the same thread's `retry` reached the next attempt's `clean_tree`,
    which checked out the milestone branch before it reset, so the same leftovers refused it
    too. Now the tree is reset where it is first, then switched."""
    responder = _OneFeatureIdles("-p2-")
    harness = _bootstrap(tmp_path, responder)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    repo = tmp_path / "product"
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P2"
        _leave_an_attempt_behind(repo)
        responder.idle_in = ""
        out = resume_build(ctx, "retry")
        s = out.state
        assert out.paused and s.phase == "merge_wait", s.ledger[-3:]
    finally:
        ctx.close()
    assert [(r.feature_id, r.attempt, r.status) for r in s.feature_runs] == [
        ("P1", 1, "passed"),
        ("P2", 1, "failed"),
        ("P2", 2, "passed"),
    ]
    _nothing_left_over(repo, s.ledger)


def test_integration_runs_on_the_milestone_branch_after_a_skip_leaves_an_attempt_behind(
    tmp_path: Path,
) -> None:
    """The I-253 sweep: a `skip` of the milestone's last feature goes straight to `integrate`
    with the tree still on the skipped attempt's branch. Its plain checkout of the milestone
    branch refused the leftovers, or carried them into the integration checks. Now they are
    dropped first, and the checks run on the milestone branch as it is."""
    responder = _OneFeatureIdles("-p2-")
    harness = _bootstrap(tmp_path, responder)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    repo = tmp_path / "product"
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P2"
        _leave_an_attempt_behind(repo)
        out = resume_build(ctx, "skip")
        s = out.state
        assert s.integration_ok is True, s.ledger[-3:]
    finally:
        ctx.close()
    assert [(r.feature_id, r.attempt, r.status) for r in s.feature_runs] == [
        ("P1", 1, "passed"),
        ("P2", 1, "skipped"),
    ]
    assert _git(repo, "branch", "--show-current") != "agent/2"
    _nothing_left_over(repo, s.ledger)


class _RetitlingPlanner(ScriptedResponder):
    """The live milestone planner's title is not stable across calls: graphcalc's M2 became
    "...variables and tab UI" when it was planned a second time (S7)."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.planner_calls = 0

    def _structured(self, role: str, kind: str, text: str) -> FakeReply:
        reply = super()._structured(role, kind, text)
        if kind != "milestone_plan":
            return reply
        self.planner_calls += 1
        data = json.loads(reply.text)
        data["milestone_title"] += f" (take {self.planner_calls})"
        return FakeReply(text=json.dumps(data))


def test_a_milestone_planned_again_reuses_its_plan_github_milestone_and_issues(
    tmp_path: Path,
) -> None:
    """I-149, graphcalc S7: a thread that stops inside a milestone leaves it planned but not
    recorded, so the next `scio build` (a new thread) planned it again. The planner retitled
    it, `ensure_milestone` matched by title and made a second GitHub milestone. Now the plan
    is committed on the milestone branch and reused: one planner call, one milestone, one
    issue per feature."""
    responder = _RetitlingPlanner(coder_mode="idle")  # P1 halts at once
    ctx, fake, repo, _origin = _github_product(tmp_path, responder)
    harness = ctx.harness
    try:
        out = run_build(ctx, gh_repo="o/r")
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P1"
        first = out.state.milestone
        assert first and first.title == "Milestone 1 (take 1)"
        out = resume_build(ctx, "stop")
        assert not out.paused and out.state.exit_reason == "feature_failed"
    finally:
        ctx.close()
    on_branch = _git(repo, "ls-tree", "-r", "--name-only", "milestone/1")
    assert f"{MILESTONES_DIR}/M1-plan.json" in on_branch.splitlines()
    issues_before = sorted(str(i["title"]) for i in fake.issues.values())
    responder.coder_mode = "solve"
    again = _ctx(
        tmp_path,
        harness,
        f"{build_thread_id(PRODUCT)}-r2",
        github=GitHubClient("o/r", runner=fake),
    )
    try:
        out = run_build(again, gh_repo="o/r")
        s = out.state
        assert out.paused and s.phase == "merge_wait", s.ledger[-3:]
    finally:
        again.close()
    assert responder.planner_calls == 1  # the second thread asked no planner
    assert s.milestone == first
    assert any("M1 was planned before" in e.text and "(I-149)" in e.text for e in s.ledger)
    assert list(fake.milestones) == ["M1: Milestone 1 (take 1)"]
    titles = sorted(str(i["title"]) for i in fake.issues.values())
    assert titles == issues_before and len(set(titles)) == len(titles)


def test_a_stored_plan_is_not_reused_ahead_of_a_feature_inserted_before_it(
    tmp_path: Path,
) -> None:
    """I-149 review: a stored plan must still be what the normaliser allows, the first open
    features in PRODUCT.md order (I-046). graphcalc's bug workflow inserts fixes mid-file
    (P23 to P26 went after P4), so a feature inserted ahead of a halted milestone's features
    is planned first; the GitHub milestone is still the one M1 already has."""
    responder = _RetitlingPlanner(coder_mode="idle")
    ctx, fake, repo, _origin = _github_product(tmp_path, responder)
    harness = ctx.harness
    try:
        out = run_build(ctx, gh_repo="o/r")
        assert out.state.milestone and out.state.milestone.feature_ids() == ["P1", "P2"]
        out = resume_build(ctx, "stop")
        assert not out.paused and out.state.exit_reason == "feature_failed"
    finally:
        ctx.close()
    md = repo / PRODUCT_MD
    text = md.read_text(encoding="utf-8")
    inserted = "### P4: Slugify todo titles first\n- [ ] `todo slug A` prints a\n\n"
    edited = text.replace("### P1: ", inserted + "### P1: ", 1)
    md.write_text(edited, encoding="utf-8", newline="\n")
    again = _ctx(
        tmp_path,
        harness,
        f"{build_thread_id(PRODUCT)}-r2",
        github=GitHubClient("o/r", runner=fake),
    )
    try:
        out = run_build(again, gh_repo="o/r")
        s = out.state
    finally:
        again.close()
    assert responder.planner_calls == 2, s.ledger[-4:]
    assert s.milestone and s.milestone.feature_ids() == ["P4", "P1"]
    assert out.paused and out.interrupt and out.interrupt["feature"] == "P4"
    assert any("is no longer the first open features" in e.text for e in s.ledger)
    assert list(fake.milestones) == ["M1: Milestone 1 (take 1)"]
    stored = _git(repo, "show", f"milestone/1:{MILESTONES_DIR}/M1-plan.json")
    assert '"P4"' in stored  # the new plan is committed, so a third thread reuses it


def test_a_retitled_milestone_finds_its_github_milestone_by_its_id(tmp_path: Path) -> None:
    """I-149: a milestone branch from before plans were stored can still be planned again
    under another title; its issues go into the GitHub milestone that already carries its
    id (`M1: `), not into a new one."""
    ctx, fake, _repo, _origin = _github_product(tmp_path)
    fake.milestones["M1: An older title"] = 7
    try:
        out = run_build(ctx, gh_repo="o/r")
        s = out.state
        assert out.paused and s.phase == "merge_wait", s.ledger[-3:]
    finally:
        ctx.close()
    assert fake.milestones == {"M1: An older title": 7}
    assert {i["milestone"] for i in fake.issues.values()} == {"M1: An older title"}
    assert any("GitHub milestone #7 'M1: An older title' is M1's" in e.text for e in s.ledger)


def _added_features(first: int, last: int, *, long_id: int | None = None) -> str:
    """``### Pn`` sections for P``first``..P``last``; ``long_id``'s description is over the
    400-character cap, so PRODUCT.md stops parsing (a realistic hand-edit slip)."""
    out = []
    for i in range(first, last + 1):
        # "slugify" names a scripted Fake feature, so a planned one can run
        desc = f"Slugify todo titles, fix {i}" + (" for every input" * 30 if i == long_id else "")
        out.append(f"### P{i}: {desc}\n- [ ] `todo slug A` prints a ({i})\n\n")
    return "".join(out)


def test_a_merge_stop_refuses_merged_while_product_md_does_not_parse(tmp_path: Path) -> None:
    """I-147, I-148, graphcalc S10: at merge stop 2 the owner added bug-fix features, taking
    PRODUCT.md past SCIO's 24-feature cap, and `reread_product_md` kept the old spec without a
    word, so `merged` would have planned M3 with none of the fixes. Now the file has no feature
    cap, and while it does not parse the stop refuses `merged`, says why, and pulls nothing;
    once it is fixed, the same answer goes through and the next milestone plans from it."""
    responder = ScriptedResponder(milestone_size=4)  # M1 builds P1, P2 and P3
    ctx, fake, repo, origin = _github_product(tmp_path, responder)
    md = repo / PRODUCT_MD
    bar = "## Quality bar (release gate)\n"
    try:
        out = run_build(ctx, gh_repo="o/r")
        assert out.paused and out.state.phase == "merge_wait" and out.state.pr
        assert "product_md_error" not in out.interrupt
        # the live shape: the edit sits uncommitted on the milestone branch at the stop
        assert _git(repo, "branch", "--show-current") == "milestone/1"
        text = md.read_text(encoding="utf-8")
        md.write_text(
            text.replace(bar, _added_features(4, 30, long_id=17) + bar, 1),
            encoding="utf-8",
            newline="\n",
        )
        _squash_merge(origin, fake, "milestone/1", int(out.state.pr.number or 0))
        main_before = _git(repo, "rev-parse", "main")
        out = resume_build(ctx, "merged")
        s = out.state
        assert out.paused and s.phase == "merge_wait", s.ledger[-3:]
        question = str(out.interrupt["question"])
        assert "PRODUCT.md does not parse" in question and "reply 'merged' again" in question
        assert "400" in str(out.interrupt["product_md_error"])  # the parser's own reason
        assert any("'merged' refused: PRODUCT.md does not parse" in e.text for e in s.ledger)
        assert s.milestones_done == [] and s.milestone and s.milestone.id == "M1"
        assert _git(repo, "rev-parse", "main") == main_before  # nothing pulled or merged
        assert ctx.effects.get(effect_key(ctx.thread_id, "merge_wait", "pull:M1")) is None
        # fixed: 30 features, past the old cap of 24; the same answer goes through
        md.write_text(
            text.replace(bar, _added_features(4, 30) + bar, 1), encoding="utf-8", newline="\n"
        )
        responder.coder_mode = "idle"  # M2's first feature halts at once: this is about the plan
        out = resume_build(ctx, "merged")
        s = out.state
        assert s.milestones_done == ["M1"], s.ledger[-3:]
        assert s.spec and len(s.spec.features) == 30
        assert s.milestone and s.milestone.id == "M2" and s.milestone.feature_ids()[0] == "P4"
        assert any("P30 added from PRODUCT.md" in e.text for e in s.ledger)
        assert out.paused and out.interrupt and out.interrupt["feature"] == "P4"
    finally:
        ctx.close()
    recorded = ProgressFile.from_json(_git(repo, "show", f"milestone/2:{PROGRESS_PATH}"))
    assert len(recorded.features) == 30


def test_no_milestone_is_planned_from_the_old_spec_when_product_md_stops_parsing(
    tmp_path: Path,
) -> None:
    """I-148's sweep: every reader of PRODUCT.md after `load` stops rather than goes on from
    the spec loaded earlier. `plan_milestone` halts with the parser's reason (the merge stop
    above is the usual gate; this is the one behind it, for an edit that lands after it)."""
    from scio.product.build import initial_build_state, plan_milestone

    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    md = repo / PRODUCT_MD
    spec = parse_product_md(md.read_text(encoding="utf-8"))
    bar = "## Quality bar (release gate)\n"
    md.write_text(
        md.read_text(encoding="utf-8").replace(bar, _added_features(4, 4, long_id=4) + bar, 1),
        encoding="utf-8",
        newline="\n",
    )
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        state = initial_build_state(ctx, gh_repo=None).model_copy(
            update={"spec": spec, "phase": "plan"}
        )
        update = plan_milestone(ctx)(state)
    finally:
        ctx.close()
    assert update["exit_reason"] == "load_failed" and update["phase"] == "halted"
    reason = update["ledger"][-1].text
    assert "PRODUCT.md does not parse" in reason and "nothing was planned" in reason
    assert "milestone" not in update
    assert "milestone/1" not in _git(repo, "branch", "--list")


def test_scio_build_reaches_the_merge_stop_refusal_when_product_md_does_not_parse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I-148 through the CLI (I-061): `scio build` parsed the whole PRODUCT.md for its stack
    before the graph resumed, so the merge stop's refusal could never be reached; the command
    ended in a ValidationError traceback. Now it reads the stack line only, and the paused
    question says why the merge answer was refused."""
    from scio.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIO_PROVIDER_OVERRIDE", "fake")
    monkeypatch.setenv("SCIO_FAKE_SCRIPT", "1")
    monkeypatch.setenv("SCIO_CHECKPOINT_DSN", f"sqlite:///{(tmp_path / 'ckpt.sqlite').as_posix()}")
    target = tmp_path / "product"
    assert main(["new", "--prompt", PROMPT, "--dir", str(target), "--thread", "new-cli"]) == 0
    assert main(["new", "--thread", "new-cli", "--dir", str(target), "--decision", "answers"]) == 0
    assert main(["new", "--thread", "new-cli", "--dir", str(target), "--decision", "approve"]) == 0
    assert main(["build", "--product", str(target)]) == 0
    assert "PAUSED for a human" in capsys.readouterr().out
    md = target / PRODUCT_MD
    bar = "## Quality bar (release gate)\n"
    md.write_text(
        md.read_text(encoding="utf-8").replace(bar, _added_features(9, 9, long_id=9) + bar, 1),
        encoding="utf-8",
        newline="\n",
    )
    assert main(["build", "--product", str(target), "--decision", "merge"]) == 0
    out = capsys.readouterr().out
    assert "PAUSED for a human" in out and "phase=merge_wait" in out
    assert "PRODUCT.md does not parse" in out and "reply 'merge' again" in out
    assert "Traceback" not in out


def test_a_decision_reaches_the_thread_that_carried_on_into_the_next_milestone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I-163, graphcalc S11: `merge` at M1's stop carries thread m1 on into M2, while
    progress.json records only M1, so the CLI named `build-todo_cli-m2` from the count; that
    thread had no checkpoint, a fresh build started and the decision was dropped. The CLI
    resumes the thread progress.json recorded while it is unfinished, refuses a decision for
    a thread that is not waiting, and its resume hint names the thread."""
    from scio.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIO_PROVIDER_OVERRIDE", "fake")
    monkeypatch.setenv("SCIO_FAKE_SCRIPT", "1")
    monkeypatch.setenv("SCIO_CHECKPOINT_DSN", f"sqlite:///{(tmp_path / 'ckpt.sqlite').as_posix()}")
    target = str(tmp_path / "product")
    assert main(["new", "--prompt", PROMPT, "--dir", target, "--thread", "new-cli"]) == 0
    assert main(["new", "--thread", "new-cli", "--dir", target, "--decision", "answers"]) == 0
    assert main(["new", "--thread", "new-cli", "--dir", target, "--decision", "approve"]) == 0
    capsys.readouterr()
    # nothing waits yet: a decision is refused and nothing runs
    assert main(["build", "--product", target, "--decision", "merge"]) == 2
    err = capsys.readouterr().err
    assert "has no checkpoint" in err and "nothing was run" in err
    assert main(["build", "--product", target]) == 0  # M1 to its merge stop
    out = capsys.readouterr().out
    assert "--thread build-todo_cli-m1 --decision" in out  # the hint names the thread
    assert main(["build", "--product", target, "--decision", "merge"]) == 0  # on into M2
    out = capsys.readouterr().out
    assert "build thread build-todo_cli-m1 " in out and "milestones done M1" in out, out
    recorded = ProgressFile.from_json(
        (tmp_path / "product" / PROGRESS_PATH).read_text(encoding="utf-8")
    )
    assert [m.id for m in recorded.milestones] == ["M1"] and recorded.next_milestone_number() == 2
    # M2's stop is in thread m1; the count would name build-todo_cli-m2
    assert main(["build", "--product", target, "--decision", "merge"]) == 0
    out = capsys.readouterr().out
    assert "build thread build-todo_cli-m1 " in out and "milestones done M1, M2" in out, out


def test_a_github_refusal_stops_scio_build_with_a_resume_hint_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I-113: graphcalc's first `scio build --gh` ended in a traceback at its first issue.
    A GitHub refusal in an orchestrator node now stops the command with the error and how to
    resume; the checkpoint already holds every finished node."""
    import scio.product.build as build_module
    from scio.cli import main

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIO_PROVIDER_OVERRIDE", "fake")
    monkeypatch.setenv("SCIO_FAKE_SCRIPT", "1")
    monkeypatch.setenv("SCIO_CHECKPOINT_DSN", f"sqlite:///{(tmp_path / 'ckpt.sqlite').as_posix()}")
    target = str(tmp_path / "product")
    assert main(["new", "--prompt", PROMPT, "--dir", target, "--thread", "new-gh"]) == 0
    assert main(["new", "--thread", "new-gh", "--dir", target, "--decision", "answers"]) == 0
    assert main(["new", "--thread", "new-gh", "--dir", target, "--decision", "approve"]) == 0
    capsys.readouterr()

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise GitHubError(
            "gh issue create -R... failed (1): could not add label: 'product-mode' not found"
        )

    monkeypatch.setattr(build_module, "run_build", refused)
    assert main(["build", "--product", target, "--gh", "o/r"]) == 1
    err = capsys.readouterr().err
    assert "scio build stopped on GitHub" in err and "product-mode" in err
    assert "run the same scio build command again to resume" in err and "Traceback" not in err


def test_a_harness_error_in_an_orchestrator_node_stops_scio_build_with_a_resume_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """I-180, I-182, issue #105 (incident inc-20261114094856-5356c9), in the incident's
    shape: ``--decision merge`` answered the merge stop, the next milestone's planner timed
    out on every try, and ``scio build`` ended in a traceback with outcome ``crashed``. A
    ``HarnessError`` an orchestrator node does not catch now stops the command with the
    error and the command that resumes the thread at the failed node (no ``--decision``: the
    thread no longer waits at a stop), and that command carries the build on."""
    import scio.cli as cli

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIO_PROVIDER_OVERRIDE", "fake")
    monkeypatch.setenv("SCIO_FAKE_SCRIPT", "1")
    monkeypatch.setenv("SCIO_MAX_ATTEMPTS", "1")  # the harness's retries have run out
    monkeypatch.setenv("SCIO_CHECKPOINT_DSN", f"sqlite:///{(tmp_path / 'ckpt.sqlite').as_posix()}")
    target = str(tmp_path / "product")
    assert cli.main(["new", "--prompt", PROMPT, "--dir", target, "--thread", "new-h"]) == 0
    assert cli.main(["new", "--thread", "new-h", "--dir", target, "--decision", "answers"]) == 0
    assert cli.main(["new", "--thread", "new-h", "--dir", target, "--decision", "approve"]) == 0
    hung = {"planner": False}
    scripted = cli._scripted_harness

    def harness(settings: Any) -> Harness | None:
        h = scripted(settings)
        assert h is not None
        inner = ScriptedResponder()

        def responder(req: CompletionRequest) -> Any:
            if hung["planner"] and req.role == "milestone_planner":
                raise RetryableError("claude -p timed out after 600s; its process tree was killed")
            return inner(req)

        h.providers.register("fake", FakeProvider(responder=responder))
        return h

    monkeypatch.setattr(cli, "_scripted_harness", harness)
    assert cli.main(["build", "--product", target]) == 0  # M1 waits at its merge stop
    capsys.readouterr()
    hung["planner"] = True
    file = tmp_path / "outcome.json"
    argv = ["build", "--product", target, "--decision", "merge", "--outcome-file", str(file)]
    assert cli.main(argv) == 1
    err = capsys.readouterr().err
    stop = "scio build stopped on a harness error: RetryableError: claude -p timed out after 600s"
    assert stop in err and "Traceback" not in err
    data = json.loads(file.read_text(encoding="utf-8"))
    thread = build_thread_id(PRODUCT)
    resume = f"scio build --product {target} --thread {thread}"
    assert (data["status"], data["exit_reason"], data["thread"]) == ("halted", "harness", thread)
    assert data["reason"].startswith(stop) and data["resume"] == resume and resume in err
    hung["planner"] = False
    assert cli.main(resume.split()[1:]) == 0  # the hint resumes at the planner, and M2 builds
    out = capsys.readouterr().out
    assert "milestones done M1 " in out and "current M2 " in out and "PAUSED for a human" in out


def test_a_feature_added_at_the_release_stop_holds_the_release(tmp_path: Path) -> None:
    """I-116 review: `release_decision` is a human stop too. A feature added to PRODUCT.md
    there is not built, so `release` re-reads PRODUCT.md and refuses, naming it, before it
    cuts or tags anything; the next `scio build` plans it."""
    from scio.product.build import release
    from scio.state.models import ReleaseRecord

    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    progress = _progress(repo)
    for rec in progress.features:
        rec.status = "done"
    (repo / PROGRESS_PATH).write_text(progress.to_json(), encoding="utf-8", newline="\n")
    _git(repo, "commit", "-q", "-am", "chore: every feature done")
    md = repo / PRODUCT_MD
    spec = parse_product_md(md.read_text(encoding="utf-8"))
    bar = "## Quality bar (release gate)"
    md.write_text(
        md.read_text(encoding="utf-8").replace(
            bar, "### P4: Added at the release stop\n- [ ] it works\n\n" + bar, 1
        ),
        encoding="utf-8",
        newline="\n",
    )
    ctx = _ctx(tmp_path, harness, "build-release-stop")
    try:
        state = ProductBuildState(
            thread_id=ctx.thread_id,
            product_dir=str(repo),
            spec=spec,
            budgets=ctx.budget,
            release=ReleaseRecord(version="0.1.0", tag="v0.1.0", report="", ok=True),
        )
        patch = release(ctx)(state)
        assert patch.get("exit_reason") == "release_failed", patch.get("phase")
        assert "P4 todo" in patch["ledger"][-1].text
    finally:
        ctx.close()
    assert _git(repo, "tag", "--list") == ""
    assert not any("[scio:release:" in s for s in _subjects(repo, "main"))


def test_report_reads_a_build_that_stopped_before_its_first_feature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build that died before any feature ran (graphcalc's S4 died at ``issues``) still
    reports as a build: ``initial_build_state`` writes every field, ``feature_runs`` included,
    into the first checkpoint, which ``scio report`` and the dashboard classify by (I-121)."""
    from scio.cli import main

    inner = ScriptedResponder()

    def planner_dies(req: CompletionRequest) -> Any:
        schema = req.output_schema or {}
        props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        if "milestone_title" in props:
            raise Crash("killed at the milestone planner")
        return inner(req)

    harness = _bootstrap(tmp_path, planner_dies)
    thread = build_thread_id(PRODUCT)
    ctx = _ctx(tmp_path, harness, thread)
    try:
        with pytest.raises(Crash):
            run_build(ctx)
    finally:
        ctx.close()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SCIO_PROVIDER_OVERRIDE", "fake")
    monkeypatch.setenv("SCIO_CHECKPOINT_DSN", harness.settings.checkpoint_dsn)
    capsys.readouterr()
    assert main(["report", "--thread", thread, "--out", str(tmp_path / "reports")]) == 0
    out = capsys.readouterr().out
    assert f"# Product build {thread}" in out and "| none |" in out


# ---------- #156: the merge stop lists each integration check's verdict ----------

_CHECK_NAMES = ["lint", "tests", "coverage", "build", "audit", "secrets", "release files", "readme"]


def test_the_merge_stop_lists_each_integration_check_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """At a merge stop the verdict lines existed only in the milestone PR's body (#156): the
    stop's payload now carries them as ``checks`` and ``scio build`` prints one line per
    check before the stop's JSON."""
    from scio.cli import _print_build

    harness = _bootstrap(tmp_path)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt and out.state.phase == "merge_wait"
        checks = out.interrupt["checks"]
        assert [c["name"] for c in checks][: len(_CHECK_NAMES)] == _CHECK_NAMES
        assert all(set(c) == {"name", "verdict", "detail"} for c in checks)
        assert {c["verdict"] for c in checks} <= {"passed", "skipped"}  # the stop is green
        by_name = {c["name"]: c for c in checks}
        assert by_name["lint"] == {"name": "lint", "verdict": "passed", "detail": "clean"}
        tests = by_name["tests"]
        assert tests["verdict"] == "passed" and " passed" in tests["detail"]
        assert "\n" not in tests["detail"] and "...." not in tests["detail"]  # no pytest dots
        capsys.readouterr()
        _print_build(out)
        printed = capsys.readouterr().out
        lines = printed.splitlines()
        marker, brace = lines.index("PAUSED for a human:"), lines.index("{")
        assert lines[marker + 1 : brace] == check_lines(checks)  # one line each, before the JSON
        assert lines[marker + 1] == "[lint] passed: clean"
        assert lines[marker + 2].startswith("[tests] passed: ")
    finally:
        ctx.close()


SKIPPING_TEST = (
    "import pytest\n\n"
    'pytest.importorskip("no_such_browser_module")\n\n\n'
    "def test_the_page_draws():\n    assert True\n"
)


def test_integration_reports_skips_outside_acceptance_without_failing(tmp_path: Path) -> None:
    """Issue #169 (I-242): a module that skips where Playwright is absent left the suite
    ``passed`` and nothing said a test had verified nothing. Integration names each skip
    outside the acceptance directory on its own check line, read as ``skipped`` by the merge
    stop and the PR body; the milestone's verdict is what it was."""
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, "build-skips")
    try:
        text, ok = integration_checks(ctx)
        assert ok and "[test skips]" not in text  # nothing skipped: no line
        (repo / "tests" / "test_page.py").write_text(SKIPPING_TEST, encoding="utf-8", newline="\n")
        text, ok = integration_checks(ctx)
        assert ok, text
        lines = text.splitlines()
        assert "[tests] passed" in lines
        skips = [ln for ln in lines if ln.startswith("[test skips] ")]
        assert len(skips) == 1 and len(skips[0]) <= 600
        assert skips[0].startswith(
            "[test skips] 1 outside tests/acceptance: tests/test_page.py: could not import "
        ), skips[0]
        assert "no_such_browser_module" in skips[0]
        assert lines.index(skips[0]) > lines.index("[tests] passed")
        checks = {c["name"]: c for c in integration_verdicts(text)}
        assert checks["tests"]["verdict"] == "passed"
        assert " passed, 1 skipped in " in checks["tests"]["detail"]
        assert checks["test skips"]["verdict"] == "skipped"
        assert checks["test skips"]["detail"].startswith(
            "1 outside tests/acceptance: tests/test_page.py: could not import "
        )
        assert any(
            ln.startswith("[test skips] skipped: 1 outside ")
            for ln in check_lines(list(checks.values()))
        )
        # many skips: the line is capped, and the report still parses
        for i in range(40):
            (repo / "tests" / f"test_page_{i}.py").write_text(
                SKIPPING_TEST.replace("no_such", f"no_such_{i}"), encoding="utf-8", newline="\n"
            )
        text, ok = integration_checks(ctx)
        long = next(ln for ln in text.splitlines() if ln.startswith("[test skips] "))
        assert ok and len(long) == 600 and long.startswith("[test skips] 41 outside ")
    finally:
        ctx.close()


def test_an_acceptance_skip_is_not_reported(tmp_path: Path) -> None:
    """The acceptance tests skip in the whole-suite run (no ``APP_URL``) and run for real in
    the acceptance run: their skips are expected, and naming them at every merge stop would
    teach the owner to ignore the line (issue #169)."""
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, "build-acc-skips")
    try:
        (repo / "tests" / "acceptance" / "test_needs_the_app.py").write_text(
            "import os\n\nimport pytest\n\n\n"
            "def test_health_black_box():\n"
            '    if not os.environ.get("APP_URL"):\n'
            '        pytest.skip("APP_URL not set: scio build starts the app for these tests")\n',
            encoding="utf-8",
            newline="\n",
        )
        text, ok = integration_checks(ctx)
        assert ok and "[tests] passed" in text
        assert "SKIPPED [1] tests" in text and "APP_URL not set" in text  # it did skip
        assert "[test skips]" not in text
        assert "test skips" not in {c["name"] for c in integration_verdicts(text)}
    finally:
        ctx.close()


def test_a_skipped_check_reads_skipped_and_a_failed_one_FAILED() -> None:
    """Every line shape ``integration_checks`` writes, read by the one function: a tool that
    is absent is ``skipped``, anything that fails the milestone is ``FAILED``, and a line of
    a tool's own output that only looks like a check is not one."""
    report = "\n".join(
        [
            "[lint] src/app.py:3:1: F401 `os` imported but unused",
            "Found 1 error.",
            "[tests] failed",
            "....F.... [100%]",
            "[notice] A new release of pip is available",
            "===== 1 failed, 230 passed, 1 skipped in 3.21s =====",
            "[coverage] passed: TOTAL 120 4 97%",
            "[build] skipped: tool absent (python -m build)",
            "[audit] FAILED (exit 1)",
            "[coverage] passed: a line of the audit's own output",
            "found 2 vulnerabilities",
            "[secrets] clean",
            "[release files] FAILED: missing LICENSE",
            "[readme] passed: 2 run command(s)",
            "[acceptance] skipped only (cli): 3 skipped in 0.1s",
        ]
    )
    checks = integration_verdicts(report)
    assert [(c["name"], c["verdict"]) for c in checks] == [
        ("lint", "FAILED"),
        ("tests", "FAILED"),
        ("coverage", "passed"),
        ("build", "skipped"),
        ("audit", "FAILED"),
        ("secrets", "passed"),
        ("release files", "FAILED"),
        ("readme", "passed"),
        ("acceptance", "FAILED"),
    ]
    detail = {c["name"]: c["detail"] for c in checks}
    assert detail["tests"] == "1 failed, 230 passed, 1 skipped in 3.21s"
    assert detail["coverage"] == "TOTAL 120 4 97%"
    assert detail["build"] == "tool absent (python -m build)"
    assert detail["audit"] == "(exit 1)" and detail["release files"] == "missing LICENSE"
    assert check_lines(checks)[3] == "[build] skipped: tool absent (python -m build)"
    assert check_lines(checks)[4] == "[audit] FAILED: (exit 1)"
    green = integration_verdicts(
        "[lint] clean\n[tests] passed\n..... [100%]\n231 passed, 1 skipped\n"
        "[acceptance] skipped: no tests/acceptance\n"
    )
    assert check_lines(green) == [
        "[lint] passed: clean",
        "[tests] passed: 231 passed, 1 skipped",
        "[acceptance] skipped: no tests/acceptance",
    ]
    assert integration_verdicts("[tests] no_tests\nno tests ran in 0.01s")[0] == {
        "name": "tests",
        "verdict": "FAILED",
        "detail": "no_tests: no tests ran in 0.01s",
    }
    assert integration_verdicts(None) == [] and integration_verdicts("") == []


def test_the_pr_body_and_the_stop_show_the_same_verdicts(tmp_path: Path) -> None:
    """One source, two readers: the milestone PR's "Test evidence" verdict lines are the
    stop's ``checks``, line for line, and they sit above the raw report (which is cut at
    3000 characters and can lose the last checks)."""
    harness = _bootstrap(tmp_path)
    repo = tmp_path / "product"
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        out = run_build(ctx)
        assert out.paused and out.interrupt and out.state.pr and out.state.pr.body_path
        body = (repo / out.state.pr.body_path).read_text(encoding="utf-8")
        evidence = body.split("## Test evidence\n", 1)[1].split("```", 1)[0]
        in_body = [ln[2:] for ln in evidence.splitlines() if ln.startswith("- [")]
        assert in_body and in_body == check_lines(out.interrupt["checks"])
        # a report longer than the body's cut still shows every verdict
        long_report = "[lint] clean\n[tests] passed\n" + "x" * 4000 + "\n[secrets] FAILED: 1\n"
        state = out.state.model_copy(update={"integration": long_report})
        assert out.state.spec is not None
        long_body = render_milestone_pr_body(state, out.state.spec)
        assert "- [secrets] FAILED: 1" in long_body
    finally:
        ctx.close()


def test_a_merge_stop_recorded_before_the_checks_field_still_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build paused at a merge stop by an older SCIO has no ``checks`` in its recorded
    payload: it prints as before and its merge answer is taken, since the node builds its
    payload again on resume and never reads the recorded one."""
    from scio.cli import _print_build
    from scio.product import build as build_module

    harness = _bootstrap(tmp_path)
    ctx = _ctx(tmp_path, harness, build_thread_id(PRODUCT))
    try:
        with monkeypatch.context() as old:
            old.setattr(build_module, "_stop_checks", lambda report: {})  # the old payload
            out = run_build(ctx)
        assert out.paused and out.interrupt and out.state.phase == "merge_wait"
        assert "checks" not in out.interrupt
        capsys.readouterr()
        _print_build(out)
        lines = capsys.readouterr().out.splitlines()
        assert lines[lines.index("PAUSED for a human:") + 1] == "{"  # no check line, no error
        out = resume_build(ctx, "merge")
        assert out.state.milestones_done == ["M1"], out.state.ledger[-3:]
        assert out.paused and out.interrupt and "checks" in out.interrupt  # M2's own stop
    finally:
        ctx.close()
