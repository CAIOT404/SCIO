"""ADR 0012: the Claude Code backend with a canned ``claude`` runner (no binary, no login).

The provider turns a tool-less request into one restricted ``claude -p`` run and a
structured call into ``--json-schema``; the worker turns a tool-using turn into a
``stream-json`` run plus one ``--resume`` summary call, renders the transcript in the shape
``scio report`` parses, and folds Claude Code's usage into the harness ledger and budget.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from scio.aci.sandbox.local import LocalSandbox
from scio.graph.report import parse_transcript
from scio.harness.budget import BudgetGuard, BudgetLimits
from scio.harness.config import ModelsConfig, ProviderRegistry
from scio.harness.core import Harness
from scio.harness.failures import FatalError, RetryableError
from scio.harness.providers.claude_code import (
    ClaudeCodeProvider,
    ClaudeRunResult,
    claude_runner,
    render_messages,
    subprocess_env,
)
from scio.harness.types import CompletionRequest, Message, ToolSpec
from scio.loop.claude_code_worker import ClaudeCodeWorker, allowed_tools_for, parse_stream
from scio.prompt.registry import PromptRegistry
from scio.settings import Settings
from scio.state.models import RouterOutput, WorkerOutput
from scio.toolchain import python_toolchain

HAIKU = ModelsConfig.load(Settings().models_path).role("router").model
"""A real model id from models.yaml, so no id is written in code (check_docs)."""


class FakeClaude:
    """Canned ``claude -p`` runs keyed by the call order; records argv, cwd and stdin, the
    process environment (``envs``, None when the caller left the default) and the text of
    each system prompt file while it still exists (``systems``)."""

    def __init__(
        self, results: list[dict[str, Any] | list[dict[str, Any]] | ClaudeRunResult]
    ) -> None:
        self.results = list(results)
        self.calls: list[tuple[list[str], str | None, str | None]] = []
        self.envs: list[dict[str, str] | None] = []
        self.systems: list[str] = []

    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | Path | None = None,
        stdin: str | None = None,
        timeout_s: float = 0.0,
        env: Mapping[str, str] | None = None,
    ) -> ClaudeRunResult:
        self.calls.append((list(argv), str(cwd) if cwd else None, stdin))
        self.envs.append(dict(env) if env is not None else None)
        if "--system-prompt-file" in argv:
            path = Path(_flag(list(argv), "--system-prompt-file"))
            self.systems.append(path.read_text(encoding="utf-8"))
        nxt = self.results.pop(0)
        if isinstance(nxt, ClaudeRunResult):
            return nxt
        if isinstance(nxt, list):  # stream-json lines
            return ClaudeRunResult(0, "\n".join(json.dumps(e) for e in nxt), "")
        return ClaudeRunResult(0, json.dumps(nxt), "")


def _result(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": "ok",
        "session_id": "sess-1",
        "total_cost_usd": 0.01,
        "duration_api_ms": 1200,
        "num_turns": 1,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 20,
            "cache_read_input_tokens": 300,
            "cache_creation_input_tokens": 40,
        },
        "modelUsage": {HAIKU: {"costUSD": 0.01}},
    }
    base.update(extra)
    return base


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


# ---------- provider ----------


def test_subprocess_env_strips_nesting_and_api_key_variables() -> None:
    env = subprocess_env({"CLAUDECODE": "1", "ANTHROPIC_API_KEY": "x", "PATH": "p", "HOME": "h"})
    assert env == {"PATH": "p", "HOME": "h"}


def test_claude_runner_uses_a_given_env_else_subprocess_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """I-114: a worker turn hands the runner its own environment; the provider's calls pass
    none and keep :func:`subprocess_env`."""
    seen: list[dict[str, str]] = []

    class FakePopen:
        returncode = 0

        def __init__(self, argv: list[str], **kwargs: Any) -> None:
            seen.append(kwargs["env"])

        def communicate(self, stdin: str | None = None, timeout: float | None = None) -> Any:
            return "{}", ""

    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    run = claude_runner("claude")
    run(["-p"], stdin="q", env={"PATH": "product-bin", "K": "v"})
    run(["-p"], stdin="q")
    assert seen[0] == {"PATH": "product-bin", "K": "v"}
    assert seen[1] == subprocess_env() and "CLAUDECODE" not in seen[1]


GRANDCHILD = "import sys, time; time.sleep(5); open(sys.argv[1], 'w').write('alive')"
"""A process the hung ``claude`` started (a worker's Bash command): it holds the pipes, and
writes its marker unless it is killed with its parent."""
HUNG_PARENT = (
    "import subprocess, sys, time; "
    "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]); "
    "open(sys.argv[3], 'w').write('started'); "
    "time.sleep(60)"
)
"""A ``claude`` that starts a child holding its pipes, says so, then hangs past its timeout."""


def test_a_claude_past_its_timeout_is_retryable_and_its_process_tree_is_killed(
    tmp_path: Path,
) -> None:
    """I-180, issue #105 (incident inc-20261114094856-5356c9): a ``claude -p`` that outlived
    its timeout raised ``subprocess.TimeoutExpired``, outside the harness's three failure
    kinds, so the harness never retried it and ``scio build`` ended in a traceback. It is a
    ``RetryableError`` now. The whole tree is killed: on Windows ``subprocess.run`` drained
    the pipes after killing only ``claude``, so a child holding them turned the timeout
    into a hang, and on POSIX the child outlived it."""
    marker, started = tmp_path / "grandchild-alive", tmp_path / "claude-started"
    run = claude_runner(sys.executable)
    t0 = time.monotonic()
    with pytest.raises(RetryableError, match="claude -p timed out after 3s") as info:
        run(["-c", HUNG_PARENT, GRANDCHILD, str(marker), str(started)], timeout_s=3.0)
    assert time.monotonic() - t0 < 5.0  # no drain waits for the child holding the pipes
    assert isinstance(info.value.cause, subprocess.TimeoutExpired)
    assert started.is_file()  # the child was running when the timeout fired
    time.sleep(max(0.0, t0 + 7.0 - time.monotonic()))  # past the child's own 5 s
    assert not marker.exists(), "the hung claude's child outlived the timeout"


def test_a_missing_claude_binary_is_a_fatal_error(tmp_path: Path) -> None:
    """The I-180 sweep: an ``OSError`` from starting the binary left the harness raw too."""
    run = claude_runner(str(tmp_path / "no-such-claude"))
    with pytest.raises(FatalError, match="cannot start"):
        run(["-p"], stdin="q", timeout_s=5.0)


def test_the_harness_retries_a_timed_out_claude_call(tmp_path: Path) -> None:
    """The drill's shape end to end, one call: the first ``claude -p`` hangs past the
    provider's timeout and is killed, the harness retries, and the second answers."""
    real = claude_runner(sys.executable)
    answer = {"tier": "T1", "rationale": "r", "confidence": 0.5}
    fake = FakeClaude([_result(structured_output=answer)])
    attempts: list[float] = []

    def runner(argv: Sequence[str], **kwargs: Any) -> ClaudeRunResult:
        attempts.append(kwargs["timeout_s"])
        if len(attempts) == 1:
            return real(["-c", "import time; time.sleep(60)"], **kwargs)
        return fake(argv, **kwargs)

    settings = Settings(provider_override="claude_code")
    config = ModelsConfig.load(settings.models_path)
    registry = ProviderRegistry(config, settings)
    registry.register("claude_code", ClaudeCodeProvider(runner=runner, timeout_s=1.0))
    slept: list[float] = []
    harness = Harness(config, registry, settings=settings, sleep=slept.append)
    req = harness.build_request("router", system="s", messages=[Message.user("route")])
    out = harness.structured(req, RouterOutput).value
    assert out.tier.value == "T1"
    assert attempts == [1.0, 1.0] and len(slept) == 1
    (entry,) = harness.ledger.to_dict()["entries"]
    assert entry["attempts"] == 2


def test_provider_structured_call_is_one_restricted_turn_with_a_schema() -> None:
    fake = FakeClaude(
        [_result(structured_output={"tier": "T0", "rationale": "r", "confidence": 0.9})]
    )
    provider = ClaudeCodeProvider(runner=fake)
    req = CompletionRequest(
        model=HAIKU,
        system="You are the router.",
        messages=[Message.user("classify this")],
        role="router",
        effort="low",
    )
    schema = {"type": "object", "properties": {"tier": {"type": "string"}}}
    resp = provider.structured(req, schema)
    argv, cwd, stdin = fake.calls[0]
    assert argv[:6] == [
        "-p",
        "--safe-mode",  # I-171
        "--setting-sources",  # I-251: no user settings
        "project,local",
        "--output-format",
        "json",
    ]
    assert (
        "--restricted" in argv
        and _flag(argv, "--tools") == ""
        and _flag(argv, "--max-turns") == "3"  # room for Claude Code's own schema retry (I-077)
    )
    assert "--no-session-persistence" in argv and _flag(argv, "--model") == HAIKU
    assert _flag(argv, "--effort") == "low" and json.loads(_flag(argv, "--json-schema")) == schema
    assert stdin == "classify this" and cwd is None
    assert "--system-prompt-file" in argv  # the static prompt travels by file, not argv
    assert json.loads(resp.text) == {"tier": "T0", "rationale": "r", "confidence": 0.9}
    assert resp.model == HAIKU and resp.request_id == "sess-1"
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (10, 20)
    assert (resp.usage.cache_read_tokens, resp.usage.cache_write_tokens) == (300, 40)
    assert resp.latency_ms == 1200


def test_provider_re_asks_a_schema_answer_capped_by_claude_codes_check_once() -> None:
    """I-100 (live p002 re-run): the documenter's PR body missed the schema within the three
    turns and the call was fatal; it is re-asked once with the length limits spelled out."""
    capped = _result(
        subtype="error_max_turns", is_error=True, result="Reached maximum number of turns (3)"
    )
    schema = {
        "type": "object",
        "properties": {"summary": {"type": "string", "maxLength": 1200}, "plan": {"type": "array"}},
        "required": ["summary", "plan"],
    }
    req = CompletionRequest(model=HAIKU, messages=[Message.user("write the PR body")])
    fake = FakeClaude([capped, _result(structured_output={"summary": "s", "plan": []})])
    resp = ClaudeCodeProvider(runner=fake).structured(req, schema)
    assert json.loads(resp.text) == {"summary": "s", "plan": []} and len(fake.calls) == 2
    again = fake.calls[1][2] or ""
    assert again.startswith("write the PR body") and "summary at most 1200 characters" in again
    assert "(summary, plan)" in again
    twice = FakeClaude([capped, capped])
    with pytest.raises(FatalError, match="error_max_turns"):
        ClaudeCodeProvider(runner=twice).structured(req, schema)
    plain = FakeClaude([capped])  # a plain completion is not re-asked: one turn by design
    with pytest.raises(FatalError):
        ClaudeCodeProvider(runner=plain).complete(req)
    assert len(plain.calls) == 1


def test_provider_complete_renders_a_repair_conversation_and_rejects_tools() -> None:
    fake = FakeClaude([_result(result="plain text")])
    provider = ClaudeCodeProvider(runner=fake)
    req = CompletionRequest(
        model=HAIKU,
        messages=[Message.user("q"), Message.assistant("bad json"), Message.user("fix it")],
    )
    assert provider.complete(req).text == "plain text"
    assert fake.calls[0][2] == render_messages(req)
    assert render_messages(req).startswith("[user]\nq\n\n[assistant]\nbad json")
    with_tools = CompletionRequest(
        model=HAIKU,
        messages=[Message.user("q")],
        tools=[ToolSpec(name="t", description="d", input_schema={"type": "object"})],
    )
    with pytest.raises(FatalError, match="tool-less"):
        provider.complete(with_tools)


def test_provider_failures_are_classified() -> None:
    fake = FakeClaude(
        [
            ClaudeRunResult(1, "", "Error: --json-schema is not a valid JSON Schema"),
            _result(is_error=True, result="API Error: rate_limit exceeded"),
            _result(is_error=True, result="Not logged in"),
            ClaudeRunResult(0, "not json", ""),
            _result(is_error=True, result="", subtype="error_during_execution"),  # I-068
            _result(is_error=True, result="", subtype="error_max_turns"),
            _result(is_error=True, result="Credit balance is too low"),
        ]
    )
    provider = ClaudeCodeProvider(runner=fake)
    req = CompletionRequest(model=HAIKU, messages=[Message.user("q")])
    with pytest.raises(FatalError, match="exited 1"):
        provider.complete(req)
    with pytest.raises(RetryableError, match="rate_limit"):
        provider.complete(req)
    with pytest.raises(FatalError, match="Not logged in"):
        provider.complete(req)
    with pytest.raises(FatalError, match="no JSON"):
        provider.complete(req)
    with pytest.raises(RetryableError, match="subtype=error_during_execution"):
        provider.complete(req)
    with pytest.raises(RetryableError, match="no message"):
        provider.complete(req)
    with pytest.raises(FatalError, match="Credit balance"):
        provider.complete(req)


def test_harness_routes_every_role_through_the_provider_with_the_override() -> None:
    settings = Settings(provider_override="claude_code")
    config = ModelsConfig.load(settings.models_path)
    registry = ProviderRegistry(config, settings)
    fake = FakeClaude(
        [_result(structured_output={"tier": "T1", "rationale": "r", "confidence": 0.5})]
    )
    registry.register("claude_code", ClaudeCodeProvider(runner=fake))
    harness = Harness(
        config,
        registry,
        settings=settings,
        budget=BudgetGuard(BudgetLimits(tokens_max=100_000, usd_max=1.0)),
    )
    req = harness.build_request(
        "router", system="s", messages=[Message.user("route")], tags={"thread": "t"}
    )
    out = harness.structured(req, RouterOutput).value
    assert out.tier.value == "T1"
    assert _flag(fake.calls[0][0], "--model") == config.role("router").model
    entries = harness.ledger.to_dict()
    assert harness.budget.snapshot().usd_used > 0 and harness.budget.snapshot().calls == 1
    assert entries


# ---------- worker ----------

STREAM = [
    {"type": "system", "subtype": "init", "session_id": "sess-w"},
    {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "text", "text": "Looking at the module."},
                {"type": "tool_use", "id": "tu1", "name": "Read", "input": {"file_path": "a.py"}},
            ]
        },
        "parent_tool_use_id": None,
    },
    {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu1",
                    "content": [{"type": "text", "text": "x = 1"}],
                }
            ]
        },
        "parent_tool_use_id": None,
    },
    {
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": "sub", "name": "Grep", "input": {}}]},
        "parent_tool_use_id": "tu-parent",  # a subagent's call: not this transcript
    },
    {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": "tu2", "name": "Edit", "input": {"file_path": "a.py"}},
            ]
        },
        "parent_tool_use_id": None,
    },
    {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "tu2",
                    "content": "error: x",
                    "is_error": True,
                }
            ]
        },
        "parent_tool_use_id": None,
    },
    {
        "type": "assistant",
        "message": {"content": [{"type": "text", "text": "Done."}]},
        "parent_tool_use_id": None,
    },
    _result(session_id="sess-w", num_turns=3),
]


def test_parse_stream_renders_the_transcript_the_report_reads() -> None:
    turn = parse_stream(
        "\n".join(json.dumps(e) for e in STREAM) + "\nWaiting for background work\n"
    )
    assert turn.tool_calls == 2 and turn.turns == 3 and turn.result["session_id"] == "sess-w"
    from scio.loop.agent_loop import LoopResult

    text = LoopResult(
        output=None, stop="end_turn", tool_calls=2, model_calls=3, messages=turn.messages
    ).transcript()
    calls = parse_transcript(text)
    assert [(n, e) for n, _, e in calls] == [("Read", False), ("Edit", True)]
    assert "assistant: Looking at the module." in text and "tool_result (error): error: x" in text


def test_allowed_tools_follow_the_toolbox() -> None:
    tc = python_toolchain()
    assert allowed_tools_for(("repo_search", "view_file"), tc) == ["Read", "Glob", "Grep"]
    rules = allowed_tools_for(("repo_search", "view_file", "edit_file", "run_tests"), tc)
    assert rules[:6] == ["Read", "Glob", "Grep", "Edit", "Write", "MultiEdit"]
    # the profile's test command word (``python -m pytest`` is ``python``; M10 dropped the
    # redundant ``python -m pytest`` rule) and its lint command word
    assert "Bash(python *)" in rules
    from scio.toolchain import node_ts_toolchain

    node_rules = allowed_tools_for(("edit_file", "run_tests"), node_ts_toolchain())
    assert "Bash(node *)" in node_rules and not any("python" in r for r in node_rules)
    assert any(r.startswith("Bash(ruff") for r in rules)


def test_worker_turn_then_resume_summary_accounts_both_calls(tmp_path: Path) -> None:
    settings = Settings(provider_override="fake", worker_backend="claude_code")
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(
        config,
        ProviderRegistry(config, settings),
        settings=settings,
        budget=BudgetGuard(BudgetLimits(tokens_max=1_000_000, usd_max=3.0)),
    )
    summary = {
        "step_id": "S1",
        "summary": "added slugify",
        "files_touched": ["a.py"],
        "confidence": "high",
        "needs_design_decision": False,
        "design_question": None,
        "next_action": "verify",
        "tests_added": ["slugify"],
        "sweep": None,
    }
    fake = FakeClaude([STREAM, _result(session_id="sess-w", structured_output=summary)])
    worker = ClaudeCodeWorker(
        harness,
        LocalSandbox(tmp_path),
        PromptRegistry(),
        "coder",
        toolchain=python_toolchain(),
        tool_names=("repo_search", "view_file", "edit_file", "run_tests"),
        max_turns=10,
        runner=fake,
    )
    result = worker.run("# Task: do it", tags={"thread": "t"})
    assert isinstance(result.output, WorkerOutput) and result.output.summary == "added slugify"
    assert result.stop == "end_turn" and result.tool_calls == 2 and result.model_calls == 4
    first, second = fake.calls[0][0], fake.calls[1][0]
    assert _flag(first, "--output-format") == "stream-json" and "--verbose" in first
    assert (
        _flag(first, "--permission-mode") == "acceptEdits"
        and _flag(first, "--permission-prompts") == "none"
    )
    assert _flag(first, "--max-turns") == "10" and float(_flag(first, "--max-budget-usd")) == 3.0
    assert "Edit" in _flag(first, "--allowedTools") and fake.calls[0][1] == str(tmp_path)
    assert fake.calls[0][2] == "# Task: do it"
    # the summary keeps the session's tool list, so it reads the prompt cache (#185, I-250)
    assert _flag(second, "--resume") == "sess-w" and "--tools" not in second
    assert "--json-schema" not in second
    schema_text = (fake.calls[1][2] or "").rsplit("\n", 1)[-1]  # the prompt ends with it
    assert "WorkerOutput" not in schema_text  # a wire schema, not a title
    assert json.loads(schema_text)["type"] == "object"
    assert "--no-session-persistence" not in first  # the session must survive for --resume
    system_file = Path(_flag(first, "--system-prompt-file"))
    assert not system_file.exists()  # temp file removed after the run
    snap = harness.budget.snapshot()
    assert snap.calls == 2 and snap.usd_used > 0
    rows = harness.ledger.to_dict()
    assert all(r["provider"] == "claude_code" and r["role"] == "coder" for r in rows["entries"])
    text = result.transcript()
    assert text.startswith("user: # Task: do it") and "<tool_use Read" in text
    assert text.endswith(json.dumps(summary))


def test_worker_retries_an_invalid_summary_once_then_fails(tmp_path: Path) -> None:
    settings = Settings(provider_override="fake")
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
    bad = {"step_id": "S1"}  # missing required fields
    fake = FakeClaude([STREAM, _result(structured_output=bad), _result(structured_output=bad)])
    worker = ClaudeCodeWorker(
        harness, LocalSandbox(tmp_path), PromptRegistry(), "coder",
        toolchain=python_toolchain(), tool_names=("edit_file",), runner=fake,
    )  # fmt: skip
    with pytest.raises(FatalError, match="never matched WorkerOutput"):
        worker.run("task")
    assert len(fake.calls) == 3 and "previous reply was invalid" in (fake.calls[2][2] or "")


def test_worker_summary_capped_by_claude_codes_schema_check_is_re_asked(tmp_path: Path) -> None:
    """I-077: the first live http milestone died in the explorer's summary: the model's first
    StructuredOutput missed a required key, Claude Code bounced it, and `--max-turns 1` left no
    turn for the retry, so the run ended `error_max_turns`. The summary call now has three turns
    and a capped attempt is re-asked with the required keys named instead of being fatal."""
    settings = Settings(provider_override="fake")
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
    good = {
        "step_id": "S1", "summary": "done", "files_touched": [], "confidence": "high",
        "needs_design_decision": False, "design_question": None, "next_action": "verify",
        "tests_added": [], "sweep": None,
    }  # fmt: skip
    capped = _result(
        subtype="error_max_turns", is_error=True, result="Reached maximum number of turns (3)"
    )
    fake = FakeClaude([STREAM, capped, _result(structured_output=good)])
    worker = ClaudeCodeWorker(
        harness, LocalSandbox(tmp_path), PromptRegistry(), "coder",
        toolchain=python_toolchain(), tool_names=("edit_file",), runner=fake,
    )  # fmt: skip
    result = worker.run("task")
    assert isinstance(result.output, WorkerOutput) and result.output.summary == "done"
    assert len(fake.calls) == 3
    summary_argv = fake.calls[1][0]
    assert _flag(summary_argv, "--max-turns") == "3" and "--tools" not in summary_argv
    re_ask = fake.calls[2][2] or ""
    assert "never matched the schema" in re_ask and "required keys: step_id" in re_ask


def test_worker_without_a_result_line_fails_loudly(tmp_path: Path) -> None:
    settings = Settings(provider_override="fake")
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
    fake = FakeClaude([ClaudeRunResult(1, "", "Not logged in")])
    worker = ClaudeCodeWorker(
        harness, LocalSandbox(tmp_path), PromptRegistry(), "coder",
        toolchain=python_toolchain(), tool_names=("edit_file",), runner=fake,
    )  # fmt: skip
    with pytest.raises(FatalError, match="no result"):
        worker.run("task")


def test_tier_budgets_scale_on_the_claude_code_backend() -> None:
    """I-069: a T0 task that costs $0.11 on the API reads as about $0.57 through Claude Code,
    so the API-price caps in budgets.yaml are scaled for this backend."""
    from scio.harness.budget import BudgetsConfig, budget_factor, token_factor

    aci = Settings(provider_override="fake")
    cc = Settings(provider_override="fake", worker_backend="claude_code")
    assert budget_factor(aci) == 1.0 and budget_factor(cc) == 4.0
    assert token_factor(aci) == 1.0 and token_factor(cc) == 10.0
    base = BudgetsConfig.load(aci.budgets_path).tiers["T0"]
    scaled = BudgetsConfig.for_settings(cc).tiers["T0"]
    assert scaled.usd_max == base.usd_max * 4 and scaled.tokens_max == base.tokens_max * 10
    # I-099: at the measured ~380,000 billable tokens per estimated dollar on this backend,
    # no tier's token cap binds before about 80% of its dollar cap
    for tier in BudgetsConfig.for_settings(cc).tiers.values():
        assert tier.tokens_max >= 0.8 * tier.usd_max * 380_000, tier
    assert scaled.max_iters == base.max_iters and scaled.advisor_calls_max == base.advisor_calls_max
    assert BudgetsConfig.for_settings(aci).tiers["T0"] == base
    custom = Settings(
        provider_override="fake", worker_backend="claude_code", claude_code_budget_factor=2.5
    )
    assert BudgetsConfig.for_settings(custom).tiers["T1"].usd_max == round(
        BudgetsConfig.load(custom.budgets_path).tiers["T1"].usd_max * 2.5, 4
    )


def test_budget_cap_from_the_binary_is_a_graceful_budget_exit() -> None:
    from scio.harness.failures import BudgetExceeded

    fake = FakeClaude(
        [
            _result(
                is_error=True,
                result="Reached maximum budget ($0.29)",
                subtype="error_max_budget_usd",
            )
        ]
    )
    provider = ClaudeCodeProvider(runner=fake)
    req = CompletionRequest(model=HAIKU, messages=[Message.user("q")])
    with pytest.raises(BudgetExceeded, match="budget cap"):
        provider.complete(req)


def test_worker_treats_the_turn_cap_as_a_stop_not_an_error(tmp_path: Path) -> None:
    settings = Settings(provider_override="fake")
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
    capped = [
        *STREAM[:-1],
        _result(session_id="sess-w", num_turns=10, is_error=True, subtype="error_max_turns"),
    ]
    summary = {
        "step_id": "S1", "summary": "ran out of turns", "files_touched": [], "confidence": "low",
        "needs_design_decision": False, "design_question": None, "next_action": "verify",
        "tests_added": [], "sweep": None,
    }  # fmt: skip
    fake = FakeClaude([capped, _result(session_id="sess-w", structured_output=summary)])
    worker = ClaudeCodeWorker(
        harness, LocalSandbox(tmp_path), PromptRegistry(), "coder",
        toolchain=python_toolchain(), tool_names=("edit_file",), max_turns=10, runner=fake,
    )  # fmt: skip
    result = worker.run("task")
    assert result.stop == "tool_cap" and result.output.summary == "ran out of turns"
    assert harness.budget.snapshot().calls == 2


def test_worker_trims_overlong_prose_fields_instead_of_failing(tmp_path: Path) -> None:
    """I-070: the schema given to --json-schema has no maxLength, so Claude Code may write a
    1,000-character summary; SCIO's 800 cap is presentation, not correctness: trim and go on."""
    from scio.loop.claude_code_worker import validate_with_trimming

    settings = Settings(provider_override="fake")
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
    long_summary = {
        "step_id": "S1", "summary": "x" * 1200, "files_touched": [], "confidence": "high",
        "needs_design_decision": False, "design_question": None, "next_action": "verify",
        "tests_added": [], "sweep": None,
    }  # fmt: skip
    fake = FakeClaude([STREAM, _result(session_id="sess-w", structured_output=long_summary)])
    worker = ClaudeCodeWorker(
        harness, LocalSandbox(tmp_path), PromptRegistry(), "documenter",
        toolchain=python_toolchain(), tool_names=("edit_file",), runner=fake,
    )  # fmt: skip
    result = worker.run("task")
    assert len(result.output.summary) == 800 and result.output.summary.endswith("...")
    assert len(fake.calls) == 2  # no re-ask was needed
    with pytest.raises(Exception, match="step_id"):  # a structural error is not trimmed away
        validate_with_trimming(WorkerOutput, {"summary": "s"})


def test_claude_code_backend_requires_the_local_sandbox(tmp_path: Path) -> None:
    """ADR 0012 boundary enforced (M9): the binary runs on the host in the sandbox root."""
    from scio.aci.toolbox import ToolBox
    from scio.graph.run_context import RunContext
    from scio.loop.backends import make_worker

    settings = Settings(
        provider_override="fake", worker_backend="claude_code", sandbox_backend="docker"
    )
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
    sandbox = LocalSandbox(tmp_path)  # injected, so no Docker daemon is needed for the check
    ctx = RunContext.create(
        thread_id="t", sandbox_root=tmp_path, settings=settings, harness=harness, sandbox=sandbox
    )
    try:
        toolbox = ToolBox(sandbox, ("edit_file", "delete_file"), human_gate=False, role="coder")
        with pytest.raises(ValueError, match="SCIO_SANDBOX_BACKEND=local"):
            make_worker(ctx, toolbox, "coder")
        assert "Bash(rm *)" in allowed_tools_for(("edit_file", "delete_file"), python_toolchain())
    finally:
        ctx.close()


def test_claude_code_turn_caps_are_measured_turns_not_scios_tool_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-153: ``make_worker`` handed T0's tool-call cap (10) to Claude Code as ``--max-turns
    10``, and a Claude Code turn is one assistant message carrying 1.6 tool calls at T0. In
    graphcalc S9 every T0 coder session hit the cap mid-reconnaissance and four of five edited
    nothing; all 8 documenter sessions hit their 12. The claude_code backend now gets its own
    measured turn caps, and SCIO's own loop keeps its tool cap of 10."""
    from scio.aci.toolbox import ToolBox
    from scio.graph.run_context import T0_TOOL_CAP, T0_TURN_CAP, RunContext
    from scio.loop import backends
    from scio.loop.agent_loop import AgentLoop
    from scio.loop.claude_code_worker import DEFAULT_MAX_TURNS

    summary = {
        "step_id": "S1", "summary": "done", "files_touched": [], "confidence": "high",
        "needs_design_decision": False, "design_question": None, "next_action": "verify",
        "tests_added": [], "sweep": None,
    }  # fmt: skip

    def contexts(backend: str) -> RunContext:
        settings = Settings(provider_override="fake", worker_backend=backend)
        config = ModelsConfig.load(settings.models_path)
        harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
        return RunContext.create(
            thread_id="t",
            sandbox_root=tmp_path,
            settings=settings,
            harness=harness,
            sandbox=LocalSandbox(tmp_path),
            work_dir=tmp_path / ".scio",
        )

    def max_turns_sent(ctx: RunContext, role: str, **kw: Any) -> str:
        """The ``--max-turns`` the ``claude`` runner receives for one worker turn."""
        max_calls = kw.pop("max_calls", None)
        fake = FakeClaude([STREAM, _result(session_id="sess-w", structured_output=summary)])
        monkeypatch.setattr(backends, "RUNNER_OVERRIDE", fake)
        tb = ToolBox(ctx.sandbox, ("edit_file",), human_gate=False, max_calls=max_calls, role=role)
        backends.make_worker(ctx, tb, role, **kw).run("task")
        return _flag(fake.calls[0][0], "--max-turns")

    cc = contexts("claude_code")
    aci = contexts("aci")
    try:
        assert T0_TURN_CAP != T0_TOOL_CAP
        # T0 coder: the toolbox carries the T0 tool cap; Claude Code gets the measured turns
        assert max_turns_sent(cc, "coder", max_calls=T0_TOOL_CAP) == str(T0_TURN_CAP)
        # the documenter's tool cap (12) is not its turn cap either
        assert max_turns_sent(cc, "documenter", max_calls=12) == str(backends.DOCUMENTER_TURN_CAP)
        # T1/T2 coder and debugger carry no tool cap: unchanged at the worker's default
        assert max_turns_sent(cc, "coder") == max_turns_sent(cc, "debugger")
        assert max_turns_sent(cc, "coder") == str(DEFAULT_MAX_TURNS)
        # the explorer is unchanged (it delivered every summary; reported under I-153)
        assert max_turns_sent(cc, "explorer", max_calls=8, max_model_calls=6) == "8"
        # SCIO's own loop keeps the tool cap of 10 per T0 iteration
        tb = ToolBox(aci.sandbox, ("edit_file",), human_gate=False, max_calls=T0_TOOL_CAP)
        loop = backends.make_worker(aci, tb, "coder")
        assert isinstance(loop, AgentLoop) and loop.toolbox.max_calls == T0_TOOL_CAP == 10
        assert aci.limits.max_tool_calls_per_iter == T0_TOOL_CAP  # T0 limits are unchanged
    finally:
        cc.close()
        aci.close()


# ---------- the turn's environment (I-114) ----------


def _run_worker(sandbox: LocalSandbox) -> FakeClaude:
    """One worker turn plus its typed summary on ``sandbox``; returns the fake runner."""
    settings = Settings(provider_override="fake")
    config = ModelsConfig.load(settings.models_path)
    harness = Harness(config, ProviderRegistry(config, settings), settings=settings)
    summary = {
        "step_id": "S1", "summary": "done", "files_touched": [], "confidence": "high",
        "needs_design_decision": False, "design_question": None, "next_action": "verify",
        "tests_added": [], "sweep": None,
    }  # fmt: skip
    fake = FakeClaude([STREAM, _result(session_id="sess-w", structured_output=summary)])
    worker = ClaudeCodeWorker(
        harness, sandbox, PromptRegistry(), "coder",
        toolchain=python_toolchain(), tool_names=("edit_file", "run_tests"), runner=fake,
    )  # fmt: skip
    worker.run("task")
    assert len(fake.calls) == 2
    return fake


def _path_entries(env: Mapping[str, str]) -> list[str]:
    keys = [k for k in env if k.upper() == "PATH"]
    assert len(keys) == 1, keys  # one PATH variable, whatever its spelling
    return env[keys[0]].split(os.pathsep)


def test_worker_turn_runs_with_the_product_interpreter_first_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """I-114 (live run): the turn's Bash ran SCIO's own interpreter, first on SCIO's PATH
    under ``uv run``, which lacked the product's approved dependency; the coder spent 36
    tool calls looking for one that had it. Both calls now lead PATH with the directory of
    ``sandbox.python`` and set ``VIRTUAL_ENV`` to its environment root."""
    interpreter = tmp_path / "product-env" / "bin" / "python"
    scio_bin, other = str(tmp_path / "scio-bin"), str(tmp_path / "other")
    monkeypatch.setenv("PATH", os.pathsep.join([scio_bin, str(interpreter.parent), other]))
    monkeypatch.setenv("CLAUDECODE", "1")
    fake = _run_worker(LocalSandbox(tmp_path / "repo", python=str(interpreter)))
    assert len(fake.envs) == 2  # the turn and the --resume summary
    for env in fake.envs:
        assert env is not None
        # prepended once, SCIO's own directories kept after it in order (the lint tool)
        assert _path_entries(env) == [str(interpreter.parent), scio_bin, other]
        assert env["VIRTUAL_ENV"] == str(interpreter.parent.parent)
        assert "CLAUDECODE" not in env  # still built on subprocess_env


def test_worker_without_a_product_interpreter_runs_with_subprocess_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stack with no interpreter of its own (``sandbox.python`` is None) keeps the plain
    ``claude -p`` environment; SCIO injects no ``VIRTUAL_ENV``."""
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)  # ``uv run`` sets SCIO's own
    monkeypatch.setenv("CLAUDECODE", "1")
    fake = _run_worker(LocalSandbox(tmp_path))
    assert fake.envs == [subprocess_env(), subprocess_env()]
    assert all(env is not None and "VIRTUAL_ENV" not in env for env in fake.envs)


def test_worker_env_keeps_one_path_variable_in_its_own_spelling(tmp_path: Path) -> None:
    """Windows spells the key ``Path``: it is updated in place, not shadowed by a second
    ``PATH``; an environment with no PATH gets one."""
    from scio.loop.claude_code_worker import worker_env

    interpreter = tmp_path / "product-env" / "bin" / "python"
    bin_dir = str(interpreter.parent)
    sandbox = LocalSandbox(tmp_path / "repo", python=str(interpreter))
    env = worker_env(sandbox, {"Path": os.pathsep.join(["a", bin_dir]), "ANTHROPIC_API_KEY": "x"})
    assert env == {
        "Path": os.pathsep.join([bin_dir, "a"]),
        "VIRTUAL_ENV": str(interpreter.parent.parent),
    }
    assert worker_env(sandbox, {"HOME": "h"})["PATH"] == bin_dir
    assert worker_env(LocalSandbox(tmp_path / "plain"), {"Path": "a"}) == {"Path": "a"}
    # ``env_interpreter`` joins a Windows root and its relative path with "/": normalised
    mixed = f"{tmp_path}/product-env/bin/python"
    joined = worker_env(LocalSandbox(tmp_path / "repo", python=mixed), {"PATH": "a"})
    assert _path_entries(joined) == [str(Path(mixed).parent), "a"]
    assert joined["VIRTUAL_ENV"] == str(Path(mixed).parent.parent)


def test_worker_system_prompt_says_python_is_the_product_environment(tmp_path: Path) -> None:
    """I-114: the backend note tells the worker the interpreter question is already settled,
    so it never goes looking for another one; the rest of the note is kept."""
    fake = _run_worker(LocalSandbox(tmp_path))
    assert len(fake.systems) == 1  # the summary call resumes the session, no new prompt
    system = " ".join(fake.systems[0].split())
    assert (
        "`python` already runs the product's environment with its approved dependencies "
        "installed; never look for another interpreter." in system
    )
    assert "never install packages yourself" in system and "Bash for run_tests" in system
