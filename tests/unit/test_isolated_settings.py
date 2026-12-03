"""I-251: no ``claude`` session SCIO starts loads the owner's user settings, and the worker
passes its effort from ``configs/models.yaml``.

``--safe-mode`` drops CLAUDE.md, hooks and plugins, but "permissions work normally" (``claude
--help``): every session loaded ``~/.claude/settings.json``, with its allow rules (``Bash(gh pr
merge *)``), its default permission mode, its model and its effort level. The owner's choice
(option C, 2026-12-03 04:52 UTC): "SCIO's sessions stop loading the user settings and pass
``--effort`` explicitly, at xhigh". No test runs a live ``claude``: the backend tests' fake
runner stands in for it.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scio.aci.sandbox.local import LocalSandbox
from scio.graph.nodes.implement import WRITER_TOOLS
from scio.harness.budget import BudgetGuard, BudgetLimits
from scio.harness.config import ModelsConfig, ProviderConfig, ProviderRegistry
from scio.harness.core import Harness
from scio.harness.failures import FatalError
from scio.harness.preflight import check_sign_in
from scio.harness.providers.claude_code import ClaudeCodeProvider
from scio.harness.types import CompletionRequest, Message
from scio.loop.claude_code_worker import ClaudeCodeWorker
from scio.prompt.registry import PromptRegistry
from scio.settings import Settings
from scio.state.models import WorkerOutput
from scio.toolchain import python_toolchain
from tests.unit.test_claude_code_backend import STREAM, FakeClaude, _result

ROOT = Path(__file__).resolve().parents[2]
NO_USER_SETTINGS = ["--setting-sources", "project,local"]
"""What follows ``--safe-mode`` in every argv: the project's and the local settings only."""
SUMMARY = {
    "step_id": "S1", "summary": "done", "files_touched": [], "confidence": "high",
    "needs_design_decision": False, "design_question": None, "next_action": "verify",
    "tests_added": [], "sweep": None,
}  # fmt: skip


def _config(worker_effort: str | None = "keep") -> ModelsConfig:
    """The repository's config; with ``worker_effort`` other than ``"keep"``, its
    ``claude_code`` provider section replaced by one with that value (None: the key unset)."""
    config = ModelsConfig.load(Settings().models_path)
    if worker_effort == "keep":
        return config
    section = ProviderConfig.model_validate(
        {"adapter": "claude_code"}
        | ({} if worker_effort is None else {"worker_effort": worker_effort})
    )
    return config.model_copy(update={"providers": {**config.providers, "claude_code": section}})


def _worker(tmp_path: Path, fake: FakeClaude, config: ModelsConfig) -> ClaudeCodeWorker:
    settings = Settings(provider_override="fake", worker_backend="claude_code")
    budget = BudgetGuard(BudgetLimits(tokens_max=1_000_000, usd_max=3.0))
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings, budget=budget)
    return ClaudeCodeWorker(
        harness, LocalSandbox(tmp_path / "repo"), PromptRegistry(), "coder",
        toolchain=python_toolchain(), tool_names=WRITER_TOOLS, max_turns=10, runner=fake,
    )  # fmt: skip


def _worker_argvs(tmp_path: Path, config: ModelsConfig) -> dict[str, list[str]]:
    """The argv of each kind of worker call: a new session and its summary, then a tool-using
    ``--resume`` of it (ladder step 1) and that resume's summary."""
    summary = _result(session_id="sess-w", structured_output=SUMMARY)
    fake = FakeClaude([STREAM, summary, STREAM, summary])
    worker = _worker(tmp_path, fake, config)
    worker.run("# Task: do it")
    worker.resume_typed("sess-w", "carry on", WorkerOutput, max_turns=5)
    names = ("worker", "worker summary", "resume", "resume summary")
    return {name: call[0] for name, call in zip(names, fake.calls, strict=True)}


def _value(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def test_every_claude_argv_excludes_the_user_settings(tmp_path: Path) -> None:
    """Invariant 1, the owner's words: "SCIO's sessions stop loading the user settings". The
    worker's session, its resume, both summaries, an orchestrator call and the pre-flight
    each pass ``--setting-sources project,local`` right after ``--safe-mode``."""
    argvs = _worker_argvs(tmp_path, _config())
    router = _config().role("router")
    provider_fake = FakeClaude([_result()])
    ClaudeCodeProvider(runner=provider_fake).complete(
        CompletionRequest(
            model=router.model,
            system="You are the router.",
            messages=[Message.user("classify this")],
            role="router",
            effort=router.effort,
        )
    )
    argvs["provider"] = provider_fake.calls[0][0]
    preflight_fake = FakeClaude([_result()])
    assert check_sign_in(preflight_fake) is None
    argvs["pre-flight"] = preflight_fake.calls[0][0]

    for name, argv in argvs.items():
        assert argv[0] == "-p" and "--safe-mode" in argv, name
        after = argv.index("--safe-mode") + 1
        assert argv[after : after + 2] == NO_USER_SETTINGS, (name, argv)
        assert argv.count("--setting-sources") == 1, name


def test_the_worker_passes_its_configured_effort(tmp_path: Path) -> None:
    """Invariant 2, the owner's words: "and pass ``--effort`` explicitly, at xhigh". The
    value is ``worker_effort`` in the ``claude_code`` provider section, ``xhigh``; the
    summary resume passes the same value as the session (its cache prefix is unchanged); and
    another configured value is what the argv carries, so it is read, never hard-coded."""
    config = _config()
    section = config.providers["claude_code"]
    assert getattr(section, "worker_effort", None) == "xhigh"
    for name, argv in _worker_argvs(tmp_path / "xhigh", config).items():
        assert _value(argv, "--effort") == "xhigh", (name, argv)

    for name, argv in _worker_argvs(tmp_path / "medium", _config("medium")).items():
        assert _value(argv, "--effort") == "medium", (name, argv)


def test_a_config_without_worker_effort_refuses_before_any_call(tmp_path: Path) -> None:
    """Failure edge: with no ``worker_effort`` the CLI's own default would set the level,
    the machine dependence I-251 removes. The worker raises before it starts ``claude``."""
    fake = FakeClaude([STREAM, _result(session_id="sess-w", structured_output=SUMMARY)])
    worker = _worker(tmp_path, fake, _config(None))
    with pytest.raises(FatalError, match="worker_effort"):
        worker.run("# Task: do it")
    with pytest.raises(FatalError, match="worker_effort"):
        worker.resume_typed("sess-w", "carry on", WorkerOutput, max_turns=5)
    assert fake.calls == []


# ---------- the scan ----------


def _is_safe_mode(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == "SAFE_MODE") or (
        isinstance(node, ast.Constant) and node.value == "--safe-mode"
    )


def _is_isolation(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Starred)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ISOLATED_SETTINGS"
    )


def argv_without_isolation(path: Path) -> list[int]:
    """The lines of ``claude`` argv literals in ``path`` that could load the user settings: a
    list or tuple holding ``SAFE_MODE`` not followed by ``*ISOLATED_SETTINGS``, or one that
    starts with ``"-p"`` and holds no ``SAFE_MODE`` at all."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    lines: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.List | ast.Tuple) or not node.elts:
            continue
        elts = node.elts
        first = elts[0]
        print_mode = isinstance(first, ast.Constant) and first.value == "-p"
        safe = [i for i, e in enumerate(elts) if _is_safe_mode(e)]
        unsafe = print_mode and not safe
        bare = any(i + 1 >= len(elts) or not _is_isolation(elts[i + 1]) for i in safe)
        if unsafe or bare:
            lines.append(node.lineno)
    return lines


@pytest.mark.scan
def test_no_claude_argv_without_isolated_settings() -> None:
    """Invariant 3: every ``claude`` argv built under ``scio/`` carries
    ``*ISOLATED_SETTINGS`` right after ``SAFE_MODE``, so a new builder cannot bring the
    owner's user settings back."""
    found = {
        f"{path.relative_to(ROOT).as_posix()}:{line}"
        for path in sorted((ROOT / "scio").rglob("*.py"))
        for line in argv_without_isolation(path)
    }
    assert not found, f"put *ISOLATED_SETTINGS right after SAFE_MODE (I-251): {sorted(found)}"


def test_the_isolation_scan_sees_the_constructs_it_forbids(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "a = ['-p', SAFE_MODE, '--output-format', 'json']\n"
        "b = ['-p', '--output-format', 'json']\n"
        "c = ['-p', SAFE_MODE, *ISOLATED_SETTINGS, '--model', m]\n"
        "d = ('-p', '--safe-mode')\n"
        "e = [sys.executable, '-m', 'pytest', '-p', 'no:cacheprovider']\n",
        encoding="utf-8",
        newline="\n",
    )
    assert argv_without_isolation(sample) == [1, 2, 4]
