"""Structured execution and persistence for coding-agent runs."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import math
import os
import queue
import re
import shutil
import stat
import sqlite3
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.parse
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterator, Mapping, Protocol, Sequence, TypeVar

import yaml
from yaml.constructor import ConstructorError

from . import codex_auth, zcode, zcode_protocol, prompt_transport
from .codex_routes import (
    inventory_document,
    projected_codex_config,
    resolve_codex_route,
    verify_codex_route,
)
from .models import (
    BillingProvenance,
    InputFile,
    InputSnapshot,
    InferenceRoute,
    PromptPart,
    RunArtifact,
    RunRequest,
    RunResult,
    ProviderReportedCost,
)
from .locks import exclusive_lock, task_lock_path
from .isolation import PROFILES, resolve_policy
from .pricing import (
    CalculatedCost,
    TokenUsage,
    estimate_api_cost,
    nonnegative_float,
    nonnegative_int,
    merge_estimates,
    merge_periods,
    merge_suffixes,
    sum_usage,
)
from .provider_versions import require_supported_agy
from . import egress, sandbox_launch
from .worktrees import (
    AdmissionRefused,
    AOPError,
    Worktree,
    WorktreeManager,
    register_state_root,
    results_archive_dir,
)


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"found duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _rounded(value: float | None) -> float | None:
    return round(value, 6) if value is not None else None


@dataclass(frozen=True)
class _Accounting:
    usage: TokenUsage | None
    calculated_cost: CalculatedCost | None
    provider_reported_cost: ProviderReportedCost | None
    status: str


def _finalize_accounting(
    *,
    timed_out: bool,
    usage: TokenUsage,
    usage_observed: bool,
    calculated_cost: CalculatedCost | None,
    provider_reported_cost: ProviderReportedCost | None = None,
    require_observed: bool = False,
) -> _Accounting:
    if require_observed and not usage_observed:
        return _Accounting(
            usage=None,
            calculated_cost=None,
            provider_reported_cost=None,
            status="unavailable",
        )
    if not timed_out:
        return _Accounting(
            usage=usage,
            calculated_cost=calculated_cost,
            provider_reported_cost=provider_reported_cost,
            status="complete",
        )
    retained_usage = usage if usage_observed else None
    retained_calculated_cost = calculated_cost if usage_observed else None
    if retained_usage is None and provider_reported_cost is None:
        return _Accounting(
            usage=None,
            calculated_cost=None,
            provider_reported_cost=None,
            status="unavailable",
        )
    return _Accounting(
        usage=retained_usage,
        calculated_cost=retained_calculated_cost,
        provider_reported_cost=provider_reported_cost,
        status="partial",
    )


def _write_run_logs(
    run_dir: Path,
    capture: _ProcessCapture | zcode_protocol.Capture,
    final_message: str | None = None,
) -> None:
    _atomic_write(run_dir / "events.jsonl", capture.stdout)
    _atomic_write(run_dir / "stderr.log", capture.stderr)
    if final_message is not None:
        _atomic_write(run_dir / "last-message.txt", final_message)


def _check_resumed_session(
    label: str,
    noun: str,
    requested_session_id: str | None,
    reported_session_id: str | None,
) -> tuple[str | None, str | None]:
    if not requested_session_id or reported_session_id == requested_session_id:
        return reported_session_id, None
    if reported_session_id is None:
        return (
            None,
            f"{label} resume result did not report the requested {noun} ID "
            f"{requested_session_id}",
        )
    return (
        None,
        f"{label} resumed as {noun} {reported_session_id} instead of "
        f"the requested {noun} {requested_session_id}",
    )


# DeepSeek's tool-call markup, as in "<｜DSML｜invoke name=...>". A final answer
# made of it is a tool call the harness did not recognize or run.
_TOOL_CALL_AS_TEXT = re.compile(r"<｜+\s*DSML\s*｜+")


def _unanswered(
    final_message: str | None, *, artifacts_declared: bool = False
) -> str | None:
    """Why a final message that a harness reported is not an answer, if it is not.

    A run that declares artifacts delivers them as files, so an empty closing
    message is acceptable there; AOP checks the artifacts themselves.
    """
    if final_message is None:
        return None
    if not final_message.strip():
        if artifacts_declared:
            return None
        return "the harness returned an empty answer"
    if _TOOL_CALL_AS_TEXT.search(final_message):
        return (
            "the model wrote a tool call as text instead of making it, "
            "so the harness never ran it"
        )
    return None


# The model-prices provider each harness's models are priced under; None
# lets model-prices find the provider from the model name.
_PRICING_PROVIDERS: dict[str, str | None] = {
    "agy": "google",
    "claude": "anthropic",
    "codex": "openai",
    "cursor": None,
    "devin": None,
    "grok": "xai",
    "hermes": None,
    "muse": "meta",
    "zcode": "zai",
}


def price_result_usage(
    agent: str,
    model: str | None,
    usage: TokenUsage | None,
    started_at: str,
    finished_at: str,
    *,
    inference_provider: str | None = None,
) -> CalculatedCost | None:
    """API-equivalent cost of a run's total usage at its model's rates.

    For harnesses whose runs report no cost of their own, and for pricing a
    recorded result again once model-prices has a rate for its model.
    """
    if usage is None or model is None:
        return None
    provider = _PRICING_PROVIDERS.get(agent)
    priced_model = model
    if agent == "opencode":
        provider, _, priced_model = model.partition("/") if "/" in model else (None, "", model)
    elif agent == "dsh":
        provider = DeepSeekHarnessAdapter.pricing_provider(inference_provider)
    return estimate_api_cost(
        priced_model,
        usage,
        provider=provider,
        started_at=started_at,
        finished_at=finished_at,
        estimate=agent == "muse",
    )


def recover_lost_result(request: RunRequest, run_dir: Path) -> RunResult | None:
    """A result for a run whose AOP process ended without writing one, such
    as after SIGKILL or a host restart, from the events it left.

    Returns None for harnesses whose usage is not in their event stream.
    """
    parsers: dict[str, Callable[[str], dict[str, object]]] = {
        "agy": AgyAdapter._parse,
        "claude": ClaudeAdapter._parse,
        "codex": CodexAdapter._parse_events,
        "cursor": CursorAdapter._parse,
        "dsh": DeepSeekHarnessAdapter._parse,
        "grok": lambda output: GrokAdapter._parse(output, request.model),
        "muse": MuseAdapter._parse,
        "opencode": lambda output: OpenCodeAdapter._parse(output, request.model),
    }
    parse = parsers.get(request.provider)
    events = run_dir / "events.jsonl"
    if parse is None or not events.is_file():
        return None
    output = events.read_text(errors="replace")
    parsed = parse(output)
    usage = parsed.get("usage") if parsed.get("usage_observed") else None
    model = parsed.get("model") or request.model
    finished_at = datetime.fromtimestamp(events.stat().st_mtime, UTC).isoformat()
    started = datetime.fromisoformat(request.created_at)
    capture = _ProcessCapture(
        stdout=output,
        stderr="",
        exit_code=-1,
        timed_out=False,
        duration_seconds=round(
            max(0.0, (datetime.fromisoformat(finished_at) - started).total_seconds()), 6
        ),
        first_event_seconds=None,
        first_response_seconds=None,
    )
    return _build_run_result(
        request,
        capture,
        model=model if isinstance(model, str) else request.model,
        session_id=parsed.get("session_id") or request.session_id,
        command=[],
        started_at=request.created_at,
        finished_at=finished_at,
        error=(
            "AOP stopped without recording a result, as after SIGKILL or a host "
            "restart; recovered from the run's events"
        ),
        final_message=None,
        accounting=_Accounting(
            usage=usage,
            calculated_cost=price_result_usage(
                request.provider,
                model if isinstance(model, str) else request.model,
                usage,
                request.created_at,
                finished_at,
                inference_provider=request.inference_provider,
            ),
            provider_reported_cost=None,
            status="partial" if usage is not None else "unavailable",
        ),
        billing=BillingProvenance(),
    )


def _interrupted_result(
    request: RunRequest, run_dir: Path, started_at: str, signal_name: str
) -> RunResult:
    """A result for a run stopped by a signal before its adapter parsed it."""
    try:
        stdout = (run_dir / "events.jsonl").read_text()
    except OSError:
        stdout = ""
    capture = _ProcessCapture(
        stdout=stdout,
        stderr="",
        exit_code=128 + _signal_number(signal_name),
        timed_out=False,
        duration_seconds=round(
            (datetime.now(UTC) - datetime.fromisoformat(started_at)).total_seconds(), 6
        ),
        first_event_seconds=None,
        first_response_seconds=None,
        interrupted=signal_name,
    )
    return _build_run_result(
        request,
        capture,
        model=request.model,
        session_id=request.session_id,
        command=[],
        started_at=started_at,
        finished_at=_now(),
        error=f"interrupted by {signal_name}",
        final_message=None,
        accounting=_Accounting(
            usage=None,
            calculated_cost=None,
            provider_reported_cost=None,
            status="unavailable",
        ),
        billing=BillingProvenance(),
    )


def _signal_number(name: str) -> int:
    import signal

    return int(getattr(signal, name, signal.SIGTERM))


def _build_run_result(
    request: RunRequest,
    capture: _ProcessCapture | zcode_protocol.Capture,
    *,
    model: str | None,
    session_id: str | None,
    command: list[str],
    started_at: str,
    finished_at: str,
    error: str | None,
    final_message: str | None,
    accounting: _Accounting,
    billing: BillingProvenance,
    secret_names: set[str] | None = None,
    inference_provider: str | None = None,
    provider_duration_seconds: float | None = None,
    provider_status: str | None = None,
    provider_error: str | None = None,
    refusal: dict[str, Any] | None = None,
) -> RunResult:
    if error is None:
        error = _unanswered(final_message, artifacts_declared=bool(request.artifacts))
    return RunResult(
        run_id=request.run_id,
        provider=request.provider,
        mode=request.mode,
        task=request.task,
        model=model,
        effort=(
            capture.effort
            if isinstance(capture, zcode_protocol.Capture)
            else request.effort
        ),
        session_id=session_id,
        command=_recorded_command(command, secret_names=secret_names),
        started_at=started_at,
        finished_at=finished_at,
        duration_seconds=capture.duration_seconds,
        time_to_first_event_seconds=capture.first_event_seconds,
        time_to_first_response_seconds=capture.first_response_seconds,
        exit_code=capture.exit_code,
        timed_out=capture.timed_out,
        error=error,
        final_message=final_message,
        usage=accounting.usage,
        calculated_cost=accounting.calculated_cost,
        provider_reported_cost=accounting.provider_reported_cost,
        accounting_status=accounting.status,
        billing=billing,
        inference_provider=inference_provider,
        inference_route=request.inference_route,
        provider_duration_seconds=provider_duration_seconds,
        provider_status=provider_status,
        provider_error=provider_error,
        refusal=refusal,
        admission=request.admission,
    )


def _billing_probe(
    command: list[str], cwd: Path, environment: dict[str, str]
) -> subprocess.CompletedProcess[str] | None:
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return result if result.returncode == 0 else None


def _atomic_write(path: Path, content: str) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(content)
    os.replace(temporary, path)


def _atomic_write_private(path: Path, content: str) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w") as handle:
            handle.write(content)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


T = TypeVar("T")
# Claude tools that cannot reach the network, the default set under --no-web.
CLAUDE_NO_WEB_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep")
# Values of Claude Code's --thinking-display, which print mode applies.
CLAUDE_THINKING_DISPLAYS = ("summarized", "omitted", "highlights")
# The environment variable each harness reads its inference base URL from.
PROVIDER_BASE_URL_VARIABLES = {"claude": "ANTHROPIC_BASE_URL"}


class RunStore:
    """Store durable inputs and terminal results for each invocation."""

    def __init__(self, root: Path):
        self.root = root

    def create(self, request: RunRequest) -> Path:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        run_dir = self.root / request.run_id
        register_state_root(self.root.parent)
        try:
            run_dir.mkdir(mode=0o700)
        except FileExistsError as error:
            raise AOPError(f"run already exists: {request.run_id}") from error
        self.write_json(run_dir / "request.json", request.to_dict())
        return run_dir

    def load_request(self, run_id: str) -> RunRequest:
        return self._load(run_id, "request.json", RunRequest.from_dict)

    def load_result(self, run_id: str) -> RunResult:
        return self._load(run_id, "result.json", RunResult.from_dict)

    def _load(self, run_id: str, name: str, load: Callable[[dict[str, object]], T]) -> T:
        value = self._load_json(run_id, name)
        try:
            return load(value)
        except (TypeError, ValueError, KeyError) as error:
            raise AOPError(
                f"{self.path(run_id) / name} is not in the current run record format "
                f"({error}); run `aop migrate-results` to convert older run records"
            ) from error

    def path(self, run_id: str) -> Path:
        self._validate_run_id(run_id)
        return self.root / run_id

    @staticmethod
    def write_json(path: Path, value: dict[str, object]) -> None:
        _atomic_write(path, f"{json.dumps(value, indent=2, sort_keys=True)}\n")

    def write_result(self, run_dir: Path, result: RunResult) -> RunResult:
        """Write result.json and its copy in the user-level results archive."""
        result = replace(result, state_root=os.fspath(self.root.parent.resolve()))
        value = result.to_dict()
        self.write_json(run_dir / "result.json", value)
        self.archive_result(value)
        return result

    @classmethod
    def archive_result(cls, value: dict[str, object]) -> Path:
        archive = results_archive_dir()
        archive.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = archive / f"{value['run_id']}.json"
        cls.write_json(path, value)
        return path

    def _load_json(self, run_id: str, name: str) -> dict[str, object]:
        path = self.path(run_id) / name
        try:
            value = json.loads(path.read_text())
        except FileNotFoundError as error:
            raise AOPError(f"run artifact not found: {path}") from error
        except json.JSONDecodeError as error:
            raise AOPError(f"invalid run artifact: {path}: {error}") from error
        if not isinstance(value, dict):
            raise AOPError(f"invalid run artifact: {path}: expected an object")
        return value

    @staticmethod
    def _validate_run_id(run_id: str) -> None:
        try:
            parsed = uuid.UUID(run_id)
        except ValueError as error:
            raise AOPError(f"invalid run id: {run_id}") from error
        if str(parsed) != run_id:
            raise AOPError(f"invalid run id: {run_id}")


class AgentAdapter(Protocol):
    provider: str
    modes: frozenset[str]

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]: ...

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult: ...


_CODEX_NO_WEB_PERMISSION_PROFILE = "aop-no-web"
_CODEX_PROTECTED_METADATA_NAMES = (".git", ".agents", ".codex")
_CODEX_GUEST_WRITABLE_ROOTS = ("/output", "/scratch", "/state", "/cache", "/tmp")


def _codex_no_web_config(
    profile: str, cwd: str, writable_roots: list[str]
) -> dict[str, Any]:
    if profile == "host":
        filesystem = {":root": "write"}
    else:
        filesystem = {
            ":root": "read",
            cwd: "write" if profile == "edit" else "read",
        }
        for root in writable_roots:
            filesystem[root] = "write"
            for name in _CODEX_PROTECTED_METADATA_NAMES:
                filesystem[f"{root.rstrip('/')}/{name}"] = "write"
        if profile == "edit":
            for name in _CODEX_PROTECTED_METADATA_NAMES:
                filesystem[f"{cwd.rstrip('/')}/{name}"] = "write"
            filesystem[f"{cwd.rstrip('/')}/.git"] = "read"
    return {
        "web_search": "disabled",
        # Codex rebuilds retained config during workspace routing without the
        # thread's permissions override, so the config must select its profile.
        "default_permissions": _CODEX_NO_WEB_PERMISSION_PROFILE,
        "permissions": {
            _CODEX_NO_WEB_PERMISSION_PROFILE: {
                "filesystem": filesystem,
                "network": {"enabled": False},
            }
        },
    }


def codex_quota(output: str) -> dict[str, Any] | None:
    """The ChatGPT plan's usage limits during a Codex run, and the part of its
    usage paid with credits, from its token-usage and
    account/rateLimits/updated notifications; None without limit reports.

    Codex reports the limits after each model request's token usage. A
    request is credit-paid when its own report, the one that follows it,
    shows a window at 100% or a reached limit with credits available, and
    the report before it also showed a limit reached, or there is none: the
    request that fills a window is the plan's, and the first one after a
    window resets is the plan's again. The credit balance is the whole
    account's, shared with concurrent sessions, so it is not kept.
    """
    events = []
    turn_id = None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)
        result = event.get("result")
        turn = result.get("turn") if event.get("id") == 3 and isinstance(result, dict) else None
        if isinstance(turn, dict) and isinstance(turn.get("id"), str):
            turn_id = turn["id"]
    snapshots: list[dict[str, Any]] = []
    # Each model request of this run's turn: its own token usage, and the
    # limit reports before and after it.
    requests: list[dict[str, Any]] = []
    total = None
    for event in events:
        params = event.get("params")
        if event.get("method") == "thread/tokenUsage/updated":
            # A resumed thread also reports its earlier turns' usage.
            if not isinstance(params, dict) or params.get("turnId") != turn_id:
                continue
            usage = params.get("tokenUsage")
            current = usage.get("total") if isinstance(usage, dict) else None
            # Codex can repeat an update with an unchanged running total.
            if current is None or current != total:
                last = usage.get("last") if isinstance(usage, dict) else None
                requests.append({
                    "at_ms": event.get("emittedAtMs"),
                    "usage": last if isinstance(last, dict) else {},
                    "before": snapshots[-1] if snapshots else None,
                    "after": None,
                })
            if current is not None:
                total = current
            continue
        if event.get("method") != "account/rateLimits/updated":
            continue
        limits = params.get("rateLimits") if isinstance(params, dict) else None
        if isinstance(limits, dict):
            limits = {**limits, "emittedAtMs": event.get("emittedAtMs")}
            snapshots.append(limits)
            # The last report before the next request, which judges that one.
            if requests:
                requests[-1]["after"] = limits
    if not snapshots:
        return None
    first, last = snapshots[0], snapshots[-1]

    def used(snapshot: dict[str, Any], name: str) -> float | None:
        window = snapshot.get(name)
        value = window.get("usedPercent") if isinstance(window, dict) else None
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    def reached(snapshot: dict[str, Any]) -> bool:
        return snapshot.get("rateLimitReachedType") is not None or any(
            (used(snapshot, name) or 0) >= 100 for name in ("primary", "secondary")
        )

    def can_pay(snapshot: dict[str, Any]) -> bool:
        credits = snapshot.get("credits")
        return isinstance(credits, dict) and (
            credits.get("hasCredits") is True or credits.get("unlimited") is True
        )

    def credit_paid(request: dict[str, Any]) -> bool:
        own = request["after"] or request["before"]
        return (
            own is not None
            and reached(own)
            and can_pay(own)
            and (request["before"] is None or reached(request["before"]))
        )

    paid = [request for request in requests if credit_paid(request)]

    def report(snapshot: dict[str, Any] | None) -> dict[str, Any] | None:
        """One limit report as recorded facts."""
        if snapshot is None:
            return None
        fact: dict[str, Any] = {
            "at_ms": snapshot.get("emittedAtMs"),
            "limit_id": snapshot.get("limitId"),
        }
        for name in ("primary", "secondary"):
            window = snapshot.get(name)
            fact[name] = (
                {
                    "used_percent": used(snapshot, name),
                    "window_minutes": window.get("windowDurationMins"),
                    "resets_at": window.get("resetsAt"),
                }
                if isinstance(window, dict)
                else None
            )
        credits = snapshot.get("credits")
        credits = credits if isinstance(credits, dict) else {}
        fact["rate_limit_reached_type"] = snapshot.get("rateLimitReachedType")
        fact["has_credits"] = credits.get("hasCredits") is True
        fact["unlimited_credits"] = credits.get("unlimited") is True
        return fact

    def request_tokens(usage: dict[str, Any]) -> dict[str, int]:
        return {
            "input_tokens": nonnegative_int(usage.get("inputTokens")),
            "cached_input_tokens": nonnegative_int(usage.get("cachedInputTokens")),
            "cache_write_input_tokens": nonnegative_int(usage.get("cacheWriteInputTokens")),
            "output_tokens": nonnegative_int(usage.get("outputTokens")),
            "reasoning_output_tokens": nonnegative_int(usage.get("reasoningOutputTokens")),
        }

    def tokens(name: str) -> int:
        return sum(nonnegative_int(request["usage"].get(name)) for request in paid)

    windows = []
    for name in ("primary", "secondary"):
        window = first.get(name) if isinstance(first.get(name), dict) else last.get(name)
        if isinstance(window, dict):
            windows.append({
                "name": name,
                "window_minutes": window.get("windowDurationMins"),
                "used_percent_start": used(first, name),
                "used_percent_end": used(last, name),
            })
    types = [
        snapshot["rateLimitReachedType"]
        for snapshot in snapshots
        if snapshot.get("rateLimitReachedType") is not None
    ]
    return {
        "source": "Codex account/rateLimits/updated",
        "turn_id": turn_id,
        "plan_type": last.get("planType"),
        "windows": windows,
        # Facts: each model request's time, tokens, and the limit report
        # that followed it, and any report before the first request.
        "limits_before_first": report(requests[0]["before"] if requests else first),
        "request_facts": [
            {
                "at_ms": request["at_ms"],
                "tokens": request_tokens(request["usage"]),
                "limits_after": report(request["after"]),
            }
            for request in requests
        ],
        # Derived from the facts by AOP's credit rule, for callers that do
        # not apply the rule themselves.
        "requests": len(requests),
        "requests_past_limit": len(paid),
        "usage_past_limit": {
            "input_tokens": tokens("inputTokens"),
            "cached_input_tokens": tokens("cachedInputTokens"),
            "cache_write_input_tokens": tokens("cacheWriteInputTokens"),
            "output_tokens": tokens("outputTokens"),
            "reasoning_output_tokens": tokens("reasoningOutputTokens"),
        },
        "limit_reached": any(reached(snapshot) for snapshot in snapshots),
        "rate_limit_reached_type": types[-1] if types else None,
        "has_credits": any(can_pay(snapshot) for snapshot in snapshots),
    }


def codex_quota_billing(billing: BillingProvenance, output: str) -> BillingProvenance:
    """Billing with the run's plan limits and credit-paid usage, moved to
    credits when every model request was credit-paid. A run with only some
    credit-paid requests keeps its route; its quota's requests_past_limit
    and usage_past_limit give the credit-paid part."""
    quota = codex_quota(output)
    if quota is None:
        return billing
    if billing.route == "subscription" and 0 < quota["requests_past_limit"] == quota["requests"]:
        return replace(
            billing,
            route="provider-credits",
            detected_by="; ".join(
                filter(None, [billing.detected_by, "Codex rate limits: every request past a plan limit"])
            ),
            quota=quota,
        )
    return replace(billing, quota=quota)


class CodexAdapter:
    provider = "codex"
    modes = frozenset({"agent"})
    _SHUTDOWN_GRACE_SECONDS = 5.0

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_CODEX_BIN", "codex")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        return model, effort

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        started_at = _now()
        started = time.monotonic()
        auth_source = None
        access_token = None
        source = _codex_source_home(environment)
        binding = (
            codex_auth.source_binding(source)
            if request.inference_route is None
            and not (
                request.profile == "host"
                and environment.get("CODEX_ACCESS_TOKEN")
            )
            else None
        )
        if request.parent_run_id:
            parent = RunStore(run_dir.parent).load_request(request.parent_run_id)
            expected = parent.effective_policy.get("codex_auth", {}).get(
                "account_binding"
            )
            if expected is not None and expected != binding:
                raise AOPError("Codex resume requires the original source account")
            if binding and expected is None:
                # Legacy runs recorded no binding. Check their original account,
                # but never adopt access or refresh tokens from task state.
                legacy_home = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "codex/home"
                if codex_auth.source_binding(legacy_home) != binding:
                    raise AOPError("Cannot establish the original Codex resume account")
        if binding is not None:
            assert source is not None
            if source.is_relative_to(
                Path(environment["AOP_PROVIDER_STATE_DIR"]).resolve()
            ):
                raise AOPError(
                    "Codex credential source must be outside this task's writable provider state"
                )
            auth_source = codex_auth.CredentialSource(
                self.binary, source, environment.copy(), binding
            )
            access_token = auth_source.read(
                deadline=(
                    started + request.timeout_seconds
                    if request.timeout_seconds is not None
                    else None
                )
            )
            request.effective_policy["codex_auth"] = {
                "mode": "native-source-refresh",
                "account_binding": binding,
                "task_credentials": "access-token-only",
            }
        _prepare_codex_environment(
            request, environment, external_auth=auth_source is not None
        )
        if (
            auth_source is None
            and request.inference_route is None
            and not (request.profile == "host" and environment.get("CODEX_ACCESS_TOKEN"))
            and codex_auth.source_binding(Path(environment["CODEX_HOME"])) is not None
        ):
            raise AOPError(
                "Codex task has copied OAuth credentials but no current source login; refusing private refresh"
            )
        if auth_source is not None:
            archive = (
                run_dir.parent.parent / "retired-credentials"
                / request.run_id / "codex-auth.json"
            )
            if codex_auth.retire_task_copy(Path(environment["CODEX_HOME"]), archive):
                request.effective_policy["codex_auth"]["retired_credential_copy"] = (
                    os.fspath(archive)
                )
            _atomic_write(
                run_dir / "request.json", json.dumps(request.to_dict(), indent=2) + "\n"
            )
        # Codex clones its plugin marketplace (about 100 MB) into every fresh
        # home unless plugins are disabled; sealed homes receive no extensions.
        plugins = (
            ["--disable", "plugins"] if _sealed(environment) or request.no_web else []
        )
        command = _provider_command(
            [self.binary, "app-server", *plugins, "--stdio"],
            request,
            worktree,
            environment,
        )
        protocol_cwd = (
            os.fspath(worktree.path) if request.profile == "host" else "/workspace"
        )
        codex_writable_roots = (
            [
                environment["AOP_OUTPUT_DIR"],
                environment["AOP_SCRATCH_DIR"],
                environment["AOP_PROVIDER_STATE_DIR"],
                environment["AOP_CACHE_DIR"],
                "/tmp",
            ]
            if request.profile == "host"
            else list(_CODEX_GUEST_WRITABLE_ROOTS)
        )

        try:
            process = sandbox_launch.popen(
                command,
                cwd=worktree.path,
                env=_launch_environment(command, environment),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
            )
        except FileNotFoundError:
            capture = _ProcessCapture(
                stdout="",
                stderr=f"command not found: {self.binary}\n",
                exit_code=127,
                timed_out=False,
                duration_seconds=round(time.monotonic() - started, 6),
                first_event_seconds=None,
                first_response_seconds=None,
            )
        else:
            try:
                capture = self._run_app_server(
                    process,
                    request=request,
                    cwd=protocol_cwd,
                    writable_roots=codex_writable_roots,
                    started=started,
                    auth_source=auth_source,
                    access_token=access_token,
                )
            except KeyboardInterrupt:
                self._stop_process(process)
                raise
            finally:
                sandbox_launch.close(process)

        parsed = self._parse_events(capture.stdout)
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        reported_session_id = parsed["session_id"]
        event_error = parsed["error"]
        usage = parsed["usage"]
        completed = parsed["completed"]
        usage_observed = parsed["usage_observed"]
        effective_model = request.model or parsed["model"]
        session_id, resume_error = _check_resumed_session(
            "Codex", "thread", request.session_id, reported_session_id
        )
        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
            if parsed["provider_error"]:
                error += f"; Codex's last provider error: {parsed['provider_error']}"
        elif capture.protocol_error:
            error = capture.protocol_error
        elif event_error:
            error = event_error
        elif capture.exit_code != 0:
            error = (
                capture.stderr.strip()
                or f"Codex exited with status {capture.exit_code}"
            )
        elif resume_error:
            error = resume_error
        elif reported_session_id is None:
            error = "Codex did not return a thread identity"
        elif not completed:
            error = "Codex did not emit a terminal turn/completed notification"
        else:
            error = None

        billing = codex_quota_billing(
            BillingProvenance(
                route="subscription",
                credential_source="chatgpt-oauth",
                detected_by="Codex source getAuthStatus",
            )
            if auth_source is not None
            else self._billing_provenance(request, worktree.path, environment),
            capture.stdout,
        )
        finished_at = _now()
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=usage,
            usage_observed=usage_observed,
            calculated_cost=estimate_api_cost(
                effective_model,
                usage,
                provider="zai" if request.inference_route else "openai",
                started_at=started_at,
                finished_at=finished_at,
                requests=[(value, None) for value in parsed["request_usages"]],
            ),
        )

        return _build_run_result(
            request,
            capture,
            model=effective_model,
            session_id=session_id,
            command=command,
            secret_names=(
                {request.inference_route.credential_env}
                if request.inference_route is not None
                else None
            ),
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=billing,
            provider_duration_seconds=parsed["provider_duration_seconds"],
            provider_status=parsed["provider_status"],
        )

    def _billing_provenance(
        self, request: RunRequest, cwd: Path, environment: dict[str, str]
    ) -> BillingProvenance:
        if request.inference_route is not None:
            return BillingProvenance(
                route="subscription",
                credential_source=request.inference_route.credential_env,
                detected_by="validated Z.AI Coding Plan route",
            )
        status = _billing_probe([self.binary, "login", "status"], cwd, environment)
        if status is None:
            return BillingProvenance()
        output = f"{status.stdout}\n{status.stderr}"
        if "Logged in using ChatGPT" in output:
            return BillingProvenance(
                route="subscription",
                credential_source="chatgpt-oauth",
                detected_by="codex login status",
            )
        if "Logged in using an API key" in output:
            return BillingProvenance(
                route="metered-api",
                credential_source="openai-api-key",
                detected_by="codex login status",
            )
        return BillingProvenance(detected_by="codex login status")

    def _run_app_server(
        self,
        process: subprocess.Popen[str],
        *,
        request: RunRequest,
        cwd: str,
        writable_roots: list[str],
        started: float,
        auth_source: codex_auth.CredentialSource | None = None,
        access_token: codex_auth.AccessToken | None = None,
    ) -> _ProcessCapture:
        assert process.stdin is not None
        assert process.stdout is not None
        assert process.stderr is not None
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        capture_lock = threading.Lock()
        lines: queue.Queue[str | None] = queue.Queue()
        first_event_seconds = None
        first_response_seconds = None

        def read_stdout() -> None:
            nonlocal first_event_seconds, first_response_seconds
            for line in process.stdout:
                elapsed = time.monotonic() - started
                if first_event_seconds is None:
                    first_event_seconds = elapsed
                if first_response_seconds is None and self._is_agent_message(line):
                    first_response_seconds = elapsed
                with capture_lock:
                    stdout_parts.append(line)
                lines.put(line)
            lines.put(None)

        def read_stderr() -> None:
            stderr_parts.extend(process.stderr)

        stdout_reader = threading.Thread(target=read_stdout, daemon=True)
        stderr_reader = threading.Thread(target=read_stderr, daemon=True)
        stdout_reader.start()
        stderr_reader.start()
        deadline = (
            started + request.timeout_seconds
            if request.timeout_seconds is not None
            else None
        )
        responses: dict[int, dict[str, Any]] = {}
        thread_id: str | None = None
        turn_id: str | None = None
        terminal_turn_ids: set[str] = set()
        timed_out = False
        interrupt_completed = False
        protocol_error = None
        secret_values = [access_token.value] if access_token is not None else []

        def send(
            method: str,
            request_id: int | None,
            params: dict[str, Any],
            *,
            sensitive: bool = False,
        ) -> bool:
            value: dict[str, Any] = {"method": method, "params": params}
            if request_id is not None:
                value["id"] = request_id
            serialized = f"{json.dumps(value)}\n"
            with capture_lock:
                stdout_parts.append(
                    json.dumps({**value, "params": "<redacted>"}) + "\n"
                    if sensitive
                    else serialized
                )
            try:
                process.stdin.write(serialized)
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                return False
            return True

        def receive(until: float | None) -> bool:
            nonlocal thread_id, turn_id, access_token, protocol_error
            timeout = None if until is None else max(until - time.monotonic(), 0)
            try:
                line = lines.get(timeout=timeout)
            except queue.Empty:
                return False
            if line is None:
                return False
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                return True
            if not isinstance(value, dict):
                return True
            response_id = value.get("id")
            if (
                value.get("method") == "account/chatgptAuthTokens/refresh"
                and response_id is not None
            ):
                params = value.get("params", {})
                try:
                    if (
                        auth_source is None
                        or access_token is None
                        or not isinstance(params, dict)
                        or params.get("previousAccountId") != access_token.account
                        or params.get("reason") != "unauthorized"
                    ):
                        raise AOPError(
                            "Codex requested refresh for an unexpected account"
                        )
                    access_token = auth_source.read(
                        previous=access_token, deadline=until
                    )
                    secret_values.append(access_token.value)
                    response = {"id": response_id, "result": access_token.parameters()}
                except AOPError as error:
                    protocol_error = str(error)
                    response = {
                        "id": response_id,
                        "error": {"code": -32000, "message": protocol_error},
                    }
                try:
                    with capture_lock:
                        stdout_parts.append(
                            json.dumps(
                                {"id": response_id, "result": "<redacted>"}
                                if "result" in response else response
                            ) + "\n"
                        )
                    process.stdin.write(json.dumps(response) + "\n")
                    process.stdin.flush()
                except (BrokenPipeError, OSError):
                    return False
                return protocol_error is None
            if isinstance(response_id, int):
                responses[response_id] = value
                result = value.get("result")
                if response_id == 2 and isinstance(result, dict):
                    thread = result.get("thread")
                    if isinstance(thread, dict) and isinstance(thread.get("id"), str):
                        thread_id = thread["id"]
                elif response_id == 3 and isinstance(result, dict):
                    turn = result.get("turn")
                    if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                        turn_id = turn["id"]
            if value.get("method") == "turn/completed":
                params = value.get("params")
                turn = params.get("turn") if isinstance(params, dict) else None
                if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                    terminal_turn_ids.add(turn["id"])
            return True

        def wait_for(predicate: Callable[[], bool], until: float | None) -> bool:
            while not predicate():
                if until is not None and time.monotonic() >= until:
                    return False
                if not receive(until):
                    return predicate()
            return True

        def response_ok(response_id: int) -> bool:
            response = responses.get(response_id)
            return response is not None and "error" not in response

        try:
            send(
                "initialize",
                1,
                {
                    "clientInfo": {
                        "name": "aop",
                        "title": "AOP",
                        "version": "0.1.0",
                    },
                    **(
                        {"capabilities": {"experimentalApi": True}}
                        if request.no_web or auth_source is not None
                        else {}
                    ),
                },
            )
            if not wait_for(lambda: 1 in responses, deadline) or not response_ok(1):
                timed_out = deadline is not None and time.monotonic() >= deadline
            else:
                send("initialized", None, {})
                if access_token is not None:
                    send(
                        "account/login/start",
                        5,
                        {"type": "chatgptAuthTokens", **access_token.parameters()},
                        sensitive=True,
                    )
                    accepted = wait_for(lambda: 5 in responses, deadline)
                    login_result = responses.get(5, {}).get("result")
                    if not (
                        accepted
                        and response_ok(5)
                        and isinstance(login_result, dict)
                        and login_result.get("type") == "chatgptAuthTokens"
                    ):
                        raise AOPError(
                            "Codex did not accept source-managed access-token authentication"
                        )
                thread_params: dict[str, Any] = {
                    "cwd": cwd,
                    "approvalPolicy": "never",
                }
                if request.no_web:
                    thread_params["permissions"] = _CODEX_NO_WEB_PERMISSION_PROFILE
                else:
                    thread_params["sandbox"] = "danger-full-access"
                if request.session_id:
                    thread_method = "thread/resume"
                    thread_params["threadId"] = request.session_id
                else:
                    thread_method = "thread/start"
                    if request.model:
                        thread_params["model"] = request.model
                if request.no_web:
                    thread_params["config"] = _codex_no_web_config(
                        request.profile, cwd, writable_roots
                    )
                send(thread_method, 2, thread_params)
                if not wait_for(lambda: 2 in responses, deadline) or not response_ok(2):
                    timed_out = deadline is not None and time.monotonic() >= deadline
                else:
                    if request.no_web:
                        result = responses[2].get("result")
                        active_profile = (
                            result.get("activePermissionProfile")
                            if isinstance(result, dict)
                            else None
                        )
                        active_profile_id = (
                            active_profile.get("id")
                            if isinstance(active_profile, dict)
                            else None
                        )
                        if active_profile_id != _CODEX_NO_WEB_PERMISSION_PROFILE:
                            protocol_error = (
                                "Codex did not activate the requested no-web permission "
                                f"profile {_CODEX_NO_WEB_PERMISSION_PROFILE}"
                            )
                if protocol_error is None and thread_id is not None:
                    turn_params: dict[str, Any] = {
                        "threadId": thread_id,
                        "input": [{"type": "text", "text": request.prompt}],
                    }
                    if request.effort and not request.session_id:
                        turn_params["effort"] = request.effort
                    send("turn/start", 3, turn_params)
                    if not wait_for(
                        lambda: 3 in responses, deadline
                    ) or not response_ok(3):
                        timed_out = (
                            deadline is not None and time.monotonic() >= deadline
                        )
                    elif turn_id is not None and not wait_for(
                        lambda: turn_id in terminal_turn_ids, deadline
                    ):
                        timed_out = (
                            deadline is not None and time.monotonic() >= deadline
                        )

            if timed_out and thread_id is not None and turn_id is not None:
                send(
                    "turn/interrupt",
                    4,
                    {"threadId": thread_id, "turnId": turn_id},
                )
                interrupt_completed = wait_for(
                    lambda: turn_id in terminal_turn_ids,
                    time.monotonic() + self._SHUTDOWN_GRACE_SECONDS,
                )
        except AOPError as error:
            protocol_error = str(error)
            timed_out = deadline is not None and time.monotonic() >= deadline
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass
            if process.poll() is None:
                if timed_out and not interrupt_completed:
                    self._stop_process(process)
                else:
                    try:
                        process.wait(timeout=self._SHUTDOWN_GRACE_SECONDS)
                    except subprocess.TimeoutExpired:
                        self._stop_process(process)
            stdout_reader.join(timeout=self._SHUTDOWN_GRACE_SECONDS)
            stderr_reader.join(timeout=self._SHUTDOWN_GRACE_SECONDS)
            _close_finished_streams(
                (stdout_reader, process.stdout), (stderr_reader, process.stderr)
            )

        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_parts)
        for secret in secret_values:
            stdout = stdout.replace(secret, "<redacted>")
            stderr = stderr.replace(secret, "<redacted>")
        return _ProcessCapture(
            stdout=stdout,
            stderr=stderr,
            exit_code=process.returncode,
            timed_out=timed_out,
            duration_seconds=round(time.monotonic() - started, 6),
            first_event_seconds=_rounded(first_event_seconds),
            first_response_seconds=_rounded(first_response_seconds),
            protocol_error=protocol_error,
        )

    @staticmethod
    def _provider_error(payload: dict[str, Any]) -> str | None:
        """A Codex retry error as one line: its details without request IDs
        and URLs, or its message, with the HTTP status when Codex gives one."""
        details = payload.get("additionalDetails")
        text = details if isinstance(details, str) and details else payload.get("message")
        if not isinstance(text, str) or not text:
            return None
        text = re.split(r",\s*(?:request id|url|cf-ray)\b", text, maxsplit=1)[0].strip()
        info = payload.get("codexErrorInfo")
        status = next(
            (
                value.get("httpStatusCode")
                for value in (info.values() if isinstance(info, dict) else [])
                if isinstance(value, dict) and isinstance(value.get("httpStatusCode"), int)
            ),
            None,
        )
        if status is not None and str(status) not in text:
            text = f"HTTP {status}: {text}"
        return text[:200]

    @staticmethod
    def _parse_events(output: str) -> dict[str, Any]:
        session_id = None
        turn_id = None
        model = None
        error = None
        usage = TokenUsage()
        request_usages = []
        completed = False
        usage_observed = False
        final_message = None
        provider_duration_seconds = None
        provider_status = None
        provider_error = None
        events = []
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            events.append(event)
            response_id = event.get("id")
            result = event.get("result")
            if response_id == 2 and isinstance(result, dict):
                thread = result.get("thread")
                if isinstance(thread, dict) and isinstance(thread.get("id"), str):
                    session_id = thread["id"]
                if isinstance(result.get("model"), str):
                    model = result["model"]
            elif response_id == 3 and isinstance(result, dict):
                turn = result.get("turn")
                if isinstance(turn, dict) and isinstance(turn.get("id"), str):
                    turn_id = turn["id"]
            if "error" in event and isinstance(response_id, int):
                payload = event["error"]
                if isinstance(payload, dict) and isinstance(
                    payload.get("message"), str
                ):
                    error = payload["message"]
                elif error is None:
                    error = "Codex app-server request failed"

        running_total = None
        for event in events:
            method = event.get("method")
            params = event.get("params")
            if not isinstance(params, dict):
                continue
            if (
                method == "thread/tokenUsage/updated"
                and params.get("turnId") == turn_id
            ):
                token_usage = params.get("tokenUsage")
                last = (
                    token_usage.get("last") if isinstance(token_usage, dict) else None
                )
                total = token_usage.get("total") if isinstance(token_usage, dict) else None
                # Codex can send an update again with an unchanged running
                # total; its last usage is then the earlier request's.
                if total is not None and total == running_total:
                    continue
                if total is not None:
                    running_total = total
                if isinstance(last, dict):
                    usage_observed = True
                    request_usage = TokenUsage(
                        input_tokens=nonnegative_int(last.get("inputTokens")),
                        cached_input_tokens=nonnegative_int(
                            last.get("cachedInputTokens")
                        ),
                        output_tokens=nonnegative_int(last.get("outputTokens")),
                        reasoning_output_tokens=nonnegative_int(
                            last.get("reasoningOutputTokens")
                        ),
                    )
                    request_usages.append(request_usage)
                    usage = sum_usage(request_usages)
            elif method == "item/completed" and params.get("turnId") == turn_id:
                item = params.get("item")
                if (
                    isinstance(item, dict)
                    and item.get("type") == "agentMessage"
                    and isinstance(item.get("text"), str)
                ):
                    final_message = item["text"]
            elif method == "turn/completed":
                turn = params.get("turn")
                if isinstance(turn, dict) and turn.get("id") == turn_id:
                    completed = True
                    status = turn.get("status")
                    if isinstance(status, str):
                        provider_status = status
                    duration_ms = turn.get("durationMs")
                    if isinstance(duration_ms, int) and not isinstance(
                        duration_ms, bool
                    ):
                        provider_duration_seconds = round(duration_ms / 1000, 6)
                    if status == "failed":
                        payload = turn.get("error")
                        if isinstance(payload, dict) and isinstance(
                            payload.get("message"), str
                        ):
                            error = payload["message"]
                        else:
                            error = "Codex turn failed"
                    elif status == "interrupted" and error is None:
                        error = "Codex turn was interrupted"
            elif method == "error" and isinstance(params.get("message"), str):
                error = params["message"]
            elif method == "error" and isinstance(params.get("error"), dict):
                # A retry Codex reports while it keeps trying, such as a
                # throttled request; the last one explains a run that stalls.
                provider_error = CodexAdapter._provider_error(params["error"]) or provider_error
        return {
            "session_id": session_id,
            "model": model,
            "error": error,
            "provider_error": provider_error,
            "usage": usage,
            "request_usages": request_usages,
            "completed": completed,
            "usage_observed": usage_observed,
            "final_message": final_message,
            "provider_duration_seconds": provider_duration_seconds,
            "provider_status": provider_status,
        }

    @staticmethod
    def _is_agent_message(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        return isinstance(event, dict) and (
            event.get("method") == "item/agentMessage/delta"
            or (
                event.get("method") in {"item/started", "item/completed"}
                and isinstance(event.get("params"), dict)
                and isinstance(event["params"].get("item"), dict)
                and event["params"]["item"].get("type") == "agentMessage"
            )
        )

    @classmethod
    def _stop_process(cls, process: subprocess.Popen[str]) -> None:
        sandbox_launch.stop(process, cls._SHUTDOWN_GRACE_SECONDS)


@dataclass(frozen=True)
class _ProcessCapture:
    stdout: str
    stderr: str
    exit_code: int
    timed_out: bool
    duration_seconds: float
    first_event_seconds: float | None
    first_response_seconds: float | None
    protocol_error: str | None = None
    # Why AOP stopped a harness that had not exited, when a stop_when check did.
    stopped_reason: str | None = None
    # The signal that made AOP stop the harness, when one did.
    interrupted: str | None = None


def _capture_process(
    command: list[str],
    *,
    cwd: Path,
    environment: dict[str, str],
    prompt: str | None,
    timeout_seconds: float | None,
    is_response: Callable[[str], bool],
    live_dir: Path | None = None,
    live_append: bool = False,
    stop_when: Callable[[list[str], list[str]], str | None] | None = None,
) -> _ProcessCapture:
    """Run a harness to completion; with `live_dir`, its stdout and stderr also
    grow in live_dir/events.jsonl and live_dir/stderr.log while it runs, after
    any earlier attempt's output when `live_append` is set. `stop_when` is
    asked every few seconds with the stdout and stderr lines so far; a reason
    it returns
    stops the harness as if its deadline had passed, without timing out."""
    started = time.monotonic()
    timed_out = False
    first_event_seconds = None
    first_response_seconds = None
    try:
        with prompt_transport.prompt_stream(prompt) as input_stream:
            process = sandbox_launch.popen(
                command,
                cwd=cwd,
                env=_launch_environment(command, environment),
                stdin=input_stream if input_stream is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                start_new_session=True,
            )
    except FileNotFoundError:
        return _ProcessCapture(
            stdout="",
            stderr=f"command not found: {command[0]}\n",
            exit_code=127,
            timed_out=False,
            duration_seconds=round(time.monotonic() - started, 6),
            first_event_seconds=None,
            first_response_seconds=None,
        )

    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    live = contextlib.ExitStack()
    live_stdout = live_stderr = None
    if live_dir is not None:
        mode = "a" if live_append else "w"
        live_stdout = live.enter_context((live_dir / "events.jsonl").open(mode))
        live_stderr = live.enter_context((live_dir / "stderr.log").open(mode))

    def read_stdout() -> None:
        nonlocal first_event_seconds, first_response_seconds
        assert process.stdout is not None
        for line in process.stdout:
            elapsed = time.monotonic() - started
            if first_event_seconds is None:
                first_event_seconds = elapsed
            if first_response_seconds is None and is_response(line):
                first_response_seconds = elapsed
            stdout_parts.append(line)
            if live_stdout is not None:
                live_stdout.write(line)
                live_stdout.flush()

    def read_stderr() -> None:
        assert process.stderr is not None
        for line in process.stderr:
            stderr_parts.append(line)
            if live_stderr is not None:
                live_stderr.write(line)
                live_stderr.flush()

    stdout_reader = threading.Thread(target=read_stdout, daemon=True)
    stderr_reader = threading.Thread(target=read_stderr, daemon=True)
    stdout_reader.start()
    stderr_reader.start()
    stopped_reason = None
    interrupted = None
    try:
        if stop_when is None:
            process.wait(timeout=timeout_seconds)
        else:
            deadline = None if timeout_seconds is None else started + timeout_seconds
            while process.poll() is None:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout_seconds)
                try:
                    process.wait(timeout=min(_STOP_CHECK_SECONDS, remaining or _STOP_CHECK_SECONDS))
                except subprocess.TimeoutExpired:
                    stopped_reason = stop_when(list(stdout_parts), list(stderr_parts))
                    if stopped_reason is not None:
                        sandbox_launch.stop(process, CodexAdapter._SHUTDOWN_GRACE_SECONDS)
                        break
    except subprocess.TimeoutExpired:
        timed_out = True
        sandbox_launch.stop(process, CodexAdapter._SHUTDOWN_GRACE_SECONDS)
    except KeyboardInterrupt as error:
        sandbox_launch.stop(process, CodexAdapter._SHUTDOWN_GRACE_SECONDS)
        if not isinstance(error, RunInterrupted):
            raise
        # Stopped like a deadline, so the output so far still makes a result.
        interrupted = error.signal_name
    finally:
        sandbox_launch.close(process)
        stdout_reader.join(timeout=5)
        stderr_reader.join(timeout=5)
        _close_finished_streams(
            (stdout_reader, process.stdout), (stderr_reader, process.stderr)
        )
        if not (stdout_reader.is_alive() or stderr_reader.is_alive()):
            live.close()
    return _ProcessCapture(
        stdout="".join(stdout_parts),
        stderr="".join(stderr_parts),
        exit_code=process.returncode,
        timed_out=timed_out,
        duration_seconds=round(time.monotonic() - started, 6),
        first_event_seconds=_rounded(first_event_seconds),
        first_response_seconds=_rounded(first_response_seconds),
        stopped_reason=stopped_reason,
        interrupted=interrupted,
    )


_STOP_CHECK_SECONDS = 5.0


class RunInterrupted(KeyboardInterrupt):
    """A signal asked AOP to stop the run it is executing."""

    def __init__(self, signal_name: str):
        super().__init__(signal_name)
        self.signal_name = signal_name


_interrupted_by: str | None = None


def handle_interrupts() -> None:
    """Make SIGTERM, SIGHUP, and SIGINT stop the current run the way its
    deadline would, so it still records and archives a result.

    The first signal interrupts the run; later ones are only noted, so the
    result can still be written.
    """
    import signal

    def interrupt(number: int, _frame: object) -> None:
        global _interrupted_by
        if _interrupted_by is not None:
            return
        _interrupted_by = signal.Signals(number).name
        raise RunInterrupted(_interrupted_by)

    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(number, interrupt)


def interrupted_by() -> str | None:
    """The signal that interrupted this process's run, if one did."""
    return _interrupted_by


def _joined_captures(first: _ProcessCapture, then: _ProcessCapture) -> _ProcessCapture:
    """One capture for consecutive attempts of the same run, ending as the last one."""
    return replace(
        then,
        stdout=first.stdout + then.stdout,
        stderr=first.stderr + then.stderr,
        first_event_seconds=first.first_event_seconds
        if first.first_event_seconds is not None
        else then.first_event_seconds,
        first_response_seconds=first.first_response_seconds
        if first.first_response_seconds is not None
        else then.first_response_seconds,
    )


def _close_finished_streams(*pairs: tuple[threading.Thread, Any]) -> None:
    """Close each pipe whose reader thread finished.

    A reader still blocked on a pipe that an orphaned child holds open keeps
    the stream locked, so closing it then could hang.
    """
    for reader, stream in pairs:
        if stream is not None and not reader.is_alive():
            stream.close()


def _launch_environment(
    command: list[str], environment: dict[str, str]
) -> dict[str, str]:
    if "--clearenv" not in command or "--unshare-pid" not in command:
        return environment
    selected = {
        key: environment[key]
        for key in ("LANG", "LC_ALL", "LC_CTYPE", "TERM", "TZ")
        if key in environment
    }
    selected["PATH"] = "/usr/local/bin:/usr/bin:/bin"
    return selected


class ClaudeAdapter:
    provider = "claude"
    modes = frozenset({"agent"})
    EFFORTS = {"low", "medium", "high", "xhigh", "max"}

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_CLAUDE_BIN", "claude")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None and effort not in self.EFFORTS:
            raise AOPError(
                f"Claude effort must be one of: {', '.join(sorted(self.EFFORTS))}"
            )
        return model, effort

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        login = None
        if not request.native_state:
            source_config, _ = _claude_source(environment)
            credentials = Path(
                environment.get("CLAUDE_SECURESTORAGE_CONFIG_DIR") or source_config
            )
            _prepare_claude_environment(environment)
            if request.profile != "host":
                # A sandboxed run cannot share the user's store, so its private
                # copy is kept in step with it.
                login = _ClaudeLogin(
                    credentials,
                    Path(environment["AOP_PROVIDER_STATE_DIR"])
                    / "claude" / "home" / ".claude",
                )
                login.start()
        if request.provider_base_url is not None:
            environment["ANTHROPIC_BASE_URL"] = request.provider_base_url
            environment["AOP_PROVIDER_BASE_URL_ENV"] = "ANTHROPIC_BASE_URL"
        command = _provider_command(
            self._command(request, worktree), request, worktree, environment
        )
        started_at = _now()
        with login.watching() if login is not None else contextlib.nullcontext():
            capture = _capture_process(
                command,
                cwd=worktree.path,
                environment=environment,
                prompt=(
                    prompt_transport.claude_message(request.prompt, request.prompt_parts)
                    if request.prompt_parts is not None
                    else prompt_transport.stdin_prompt(self.provider, request.prompt)
                ),
                timeout_seconds=request.timeout_seconds,
                is_response=self._is_response,
                live_dir=run_dir,
            )
        previous_total_cost_usd = (
            self._reported_total_cost_usd(
                run_dir.parent / request.parent_run_id / "events.jsonl"
            )
            if request.session_id and request.parent_run_id
            else None
        )
        parsed = self._parse(
            capture.stdout,
            resumed=bool(request.session_id),
            previous_total_cost_usd=previous_total_cost_usd,
        )
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "Claude", "session", request.session_id, reported_session_id
        )
        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif parsed["error"]:
            error = parsed["error"]
        elif capture.exit_code:
            error = (
                capture.stderr.strip()
                or f"Claude exited with status {capture.exit_code}"
            )
        elif resume_error:
            error = resume_error
        elif reported_session_id is None:
            error = "Claude did not report a session ID"
        elif not parsed["has_result"]:
            error = "Claude did not emit a terminal result event"
        else:
            error = None
        effective_model = parsed["model"] or request.model
        finished_at = _now()
        calculated_cost = parsed["cost"]
        if calculated_cost is None and parsed["usage_observed"]:
            calculated_cost = estimate_api_cost(
                effective_model,
                parsed["usage"],
                provider="anthropic",
                started_at=started_at,
                finished_at=finished_at,
            )
        billing = self._billing_provenance(worktree.path, environment)
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=parsed["usage"],
            usage_observed=parsed["usage_observed"],
            calculated_cost=calculated_cost,
        )
        return _build_run_result(
            request,
            capture,
            model=effective_model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=billing,
            refusal=parsed["refusal"],
        )

    def _billing_provenance(
        self, cwd: Path, environment: dict[str, str]
    ) -> BillingProvenance:
        status = _billing_probe(
            [self.binary, "auth", "status", "--json"], cwd, environment
        )
        if status is not None:
            try:
                value = json.loads(status.stdout)
            except json.JSONDecodeError:
                value = None
            if isinstance(value, dict):
                method = value.get("authMethod")
                provider = value.get("apiProvider")
                normalized = (
                    method.lower().replace("_", "").replace(".", "")
                    if isinstance(method, str)
                    else ""
                )
                if normalized == "claudeai":
                    return BillingProvenance(
                        route="subscription",
                        credential_source="claude-oauth",
                        detected_by="claude auth status",
                    )
                if normalized in {"apikey", "console"}:
                    return BillingProvenance(
                        route="metered-api",
                        credential_source=(
                            "anthropic-api-key"
                            if normalized == "apikey"
                            else "anthropic-console"
                        ),
                        detected_by="claude auth status",
                    )
                if isinstance(provider, str) and provider.lower() in {
                    "bedrock",
                    "vertex",
                }:
                    return BillingProvenance(
                        route="metered-api",
                        credential_source=provider.lower(),
                        detected_by="claude auth status",
                    )
                return BillingProvenance(detected_by="claude auth status")
        if environment.get("CLAUDE_CODE_USE_BEDROCK"):
            return BillingProvenance(
                route="metered-api",
                credential_source="bedrock",
                detected_by="environment",
            )
        if environment.get("CLAUDE_CODE_USE_VERTEX"):
            return BillingProvenance(
                route="metered-api",
                credential_source="vertex",
                detected_by="environment",
            )
        if environment.get("ANTHROPIC_API_KEY"):
            return BillingProvenance(
                route="metered-api",
                credential_source="anthropic-api-key",
                detected_by="environment",
            )
        return BillingProvenance()

    def _command(self, request: RunRequest, worktree: Worktree) -> list[str]:
        command = [
            self.binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--permission-mode",
            "bypassPermissions",
            "--dangerously-skip-permissions",
            "--add-dir",
            os.fspath(worktree.path),
        ]
        if request.no_web or request.profile == "sealed":
            # Safe mode and an empty strict MCP config keep out skills, MCP
            # servers, and the account's claude.ai connectors and synced skills,
            # which arrive with the login rather than from local files.
            command.extend(
                [
                    "--safe-mode",
                    "--strict-mcp-config",
                    "--mcp-config",
                    '{"mcpServers":{}}',
                ]
            )
        if request.no_web:
            command.append("--no-chrome")
        tools = CLAUDE_NO_WEB_TOOLS if request.no_web else None
        if request.tools is not None:
            tools = request.tools
        if tools is not None:
            # An empty list is Claude's spelling for no built-in tools.
            command.extend(["--tools", ",".join(tools)])
        if request.system_prompt is not None:
            command.extend(["--system-prompt", request.system_prompt])
        if request.thinking_display is not None:
            command.extend(["--thinking-display", request.thinking_display])
        if request.claude_settings is not None:
            command.extend(["--settings", json.dumps(request.claude_settings)])
        if request.prompt_parts is not None:
            command.extend(["--input-format", "stream-json"])
        if request.session_id:
            command.extend(["--resume", request.session_id])
        else:
            command.extend(["--session-id", str(uuid.uuid4())])
            if request.model:
                command.extend(["--model", request.model])
            if request.effort:
                command.extend(["--effort", request.effort])
        return command

    @staticmethod
    def _is_response(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        if event.get("type") != "assistant":
            return False
        content = event.get("message", {}).get("content", [])
        return any(
            item.get("type") == "text" for item in content if isinstance(item, dict)
        )

    @staticmethod
    def _reported_total_cost_usd(events_path: Path) -> float | None:
        try:
            lines = events_path.read_text().splitlines()
        except OSError:
            return None
        amount = None
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("type") != "result":
                continue
            raw_amount = event.get("total_cost_usd")
            if isinstance(raw_amount, (int, float)) and not isinstance(
                raw_amount, bool
            ):
                amount = float(raw_amount)
        return amount

    @staticmethod
    def _is_cumulative_model_usage(
        model_usage: object,
        model: str | None,
        *,
        uncached: int,
        cached: int,
        created: int,
        output: int,
    ) -> bool:
        if not isinstance(model_usage, dict):
            return False
        entry = model_usage.get(model) if isinstance(model, str) else None
        if not isinstance(entry, dict) and len(model_usage) == 1:
            only = next(iter(model_usage.values()))
            if isinstance(only, dict):
                entry = only
        if not isinstance(entry, dict):
            return False
        return (
            nonnegative_int(entry.get("inputTokens")) > uncached
            or nonnegative_int(entry.get("cacheReadInputTokens")) > cached
            or nonnegative_int(entry.get("cacheCreationInputTokens")) > created
            or nonnegative_int(entry.get("outputTokens")) > output
        )

    @staticmethod
    def _refusal(events: list[tuple[int, dict[str, object]]]) -> dict[str, object]:
        """The refusal record, from Claude Code's model_refusal events.

        The turn's thinking, tool calls and text before the refusal stay in
        events.jsonl, before `event_line`; `retracted_messages` names the
        assistant messages Claude Code withdrew from the session.
        """

        def text(value: object) -> str | None:
            return value if isinstance(value, str) and value else None

        details = [event for _, event in events]
        models = [
            model
            for model in (text(event.get("original_model")) for event in details)
            if model is not None
        ]
        retracted = [
            message
            for event in details
            for message in event.get("retracted_message_uuids") or []
            if isinstance(message, str)
        ]
        last = details[-1]
        return {
            "category": text(last.get("api_refusal_category")),
            "explanation": text(last.get("api_refusal_explanation")),
            "models": list(dict.fromkeys(models)),
            "retracted_messages": retracted,
            "event_line": events[0][0],
        }

    @staticmethod
    def _parse(
        output: str,
        *,
        resumed: bool = False,
        previous_total_cost_usd: float | None = None,
    ) -> dict[str, object]:
        """Parse a Claude Code run.

        On a resumed session Claude Code reports the session's running cost,
        recognized by modelUsage exceeding this run's usage, so the parent
        run's reported total is subtracted. A fresh run's modelUsage can also
        exceed its usage, through another model such as a subagent's, and its
        reported cost is already its own.
        """
        session_id = None
        model = None
        final_message = None
        error = None
        usage = TokenUsage()
        cost = None
        cost_is_cumulative = False
        has_result = False
        usage_observed = False
        refusal_events: list[tuple[int, dict[str, object]]] = []
        refused = False
        blocked = None
        message_usage: dict[str, dict[str, object]] = {}
        # Each turn of the run ends in a result event whose usage is that
        # turn's alone, while total_cost_usd is the running total.
        turns = {"uncached": 0, "cached": 0, "created": 0, "created_1h": 0, "output": 0}
        for line_number, line in enumerate(output.splitlines(), start=1):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            session_id = event.get("session_id") or session_id
            if event.get("type") == "system" and event.get("subtype") == "init":
                model = event.get("model") or model
            if event.get("type") == "system" and str(
                event.get("subtype", "")
            ).startswith("model_refusal"):
                refusal_events.append((line_number, event))
            outcome = event.get("prompt_submit_outcome")
            if isinstance(outcome, dict) and outcome.get("kind") == "blocked_by_hook":
                # The prompt never reached the model, though the result that
                # follows does not report an error.
                content = event.get("content")
                blocked = content if isinstance(content, str) and content else (
                    "UserPromptSubmit operation blocked by hook"
                )
            message = event.get("message")
            if (
                event.get("type") == "assistant"
                and isinstance(message, dict)
                and isinstance(message.get("id"), str)
                and isinstance(message.get("usage"), dict)
            ):
                # A message's last event holds its final counts.
                message_usage[message["id"]] = message["usage"]
            if event.get("type") != "result":
                continue
            has_result = True
            refused = event.get("stop_reason") == "refusal"
            if refused and not refusal_events:
                refusal_events.append((line_number, event))
            final_message = (
                event.get("result") if isinstance(event.get("result"), str) else None
            )
            if event.get("is_error"):
                error = final_message or "Claude turn failed"
            elif blocked is not None:
                error = blocked
            raw_usage = event.get("usage")
            usage_observed = usage_observed or isinstance(raw_usage, dict)
            raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
            cache_creation = raw_usage.get("cache_creation")
            turns["uncached"] += nonnegative_int(raw_usage.get("input_tokens"))
            turns["cached"] += nonnegative_int(raw_usage.get("cache_read_input_tokens"))
            turns["created"] += nonnegative_int(raw_usage.get("cache_creation_input_tokens"))
            turns["created_1h"] += nonnegative_int(
                cache_creation.get("ephemeral_1h_input_tokens")
                if isinstance(cache_creation, dict)
                else 0
            )
            turns["output"] += nonnegative_int(raw_usage.get("output_tokens"))
            usage = TokenUsage.from_disjoint(
                uncached_input_tokens=turns["uncached"],
                cached_input_tokens=turns["cached"],
                cache_write_input_tokens=turns["created"],
                cache_write_1h_input_tokens=turns["created_1h"],
                output_tokens=turns["output"],
            )
            cost_is_cumulative = resumed and ClaudeAdapter._is_cumulative_model_usage(
                event.get("modelUsage"),
                model,
                uncached=turns["uncached"],
                cached=turns["cached"],
                created=turns["created"],
                output=turns["output"],
            )
            turn_amount = nonnegative_float(event.get("total_cost_usd"))
            if turn_amount is not None:
                if cost_is_cumulative:
                    turn_amount = (
                        max(turn_amount - previous_total_cost_usd, 0.0)
                        if previous_total_cost_usd is not None
                        else None
                    )
                if turn_amount is not None:
                    priced_as = model or "claude"
                    cost = CalculatedCost(
                        amount_usd=round(turn_amount, 8),
                        currency="USD",
                        model=priced_as,
                        priced_as=priced_as,
                        pricing_version="claude-cli-reported",
                        pricing_source="Claude Code result event",
                        long_context_pricing=False,
                    )
                else:
                    cost = None
        calls_corrected = False
        if (
            has_result
            and turns["cached"] == turns["created"] == 0
            and message_usage
            and all(
                nonnegative_int(raw.get(name)) == 0
                for raw in message_usage.values()
                for name in ("cache_read_input_tokens", "cache_creation_input_tokens")
            )
        ):
            # With prompt caching off, Claude Code 2.1.330's result summary
            # counts each call's input twice, and prices it twice; the calls'
            # own usage in the stream is the API's. The stream can miss calls,
            # so only that exact doubling is corrected.
            called = sum(nonnegative_int(raw.get("input_tokens")) for raw in message_usage.values())
            if called and turns["uncached"] == 2 * called:
                calls_corrected = True
                usage = TokenUsage.from_disjoint(
                    uncached_input_tokens=called,
                    cached_input_tokens=0,
                    cache_write_input_tokens=0,
                    output_tokens=turns["output"],
                )
                # Priced again from the corrected counts.
                cost = None
                cost_is_cumulative = False
        if not has_result and message_usage:
            # A run stopped before its result event, by a deadline or a
            # signal, still reported each model call's usage as it went.
            usage = sum_usage(
                TokenUsage.from_disjoint(
                    uncached_input_tokens=raw.get("input_tokens"),
                    cached_input_tokens=raw.get("cache_read_input_tokens"),
                    cache_write_input_tokens=raw.get("cache_creation_input_tokens"),
                    cache_write_1h_input_tokens=(
                        raw["cache_creation"].get("ephemeral_1h_input_tokens")
                        if isinstance(raw.get("cache_creation"), dict)
                        else 0
                    ),
                    output_tokens=raw.get("output_tokens"),
                )
                for raw in message_usage.values()
            )
            usage_observed = True
        return {
            "session_id": session_id,
            "model": model,
            "final_message": final_message,
            "error": error,
            "usage": usage,
            "cost": cost,
            "cost_is_cumulative": cost_is_cumulative,
            "has_result": has_result,
            "refusal": ClaudeAdapter._refusal(refusal_events) if refused else None,
            "usage_observed": usage_observed,
            "calls_corrected": calls_corrected,
        }


class ZcodeAdapter:
    provider = "zcode"
    modes = frozenset({"agent"})

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_ZCODE_BIN", "zcode")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if model is not None and ("/" not in model or not all(model.split("/", 1))):
            raise AOPError("Zcode model must be provider/model")
        return model, effort

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        pinned = None
        if request.session_id:
            if not request.parent_run_id:
                raise AOPError("Zcode resume is missing its controller record")
            parent = RunStore(run_dir.parent).load_request(request.parent_run_id)
            pinned = parent.effective_policy.get("zcode")
        model, credential_names = _prepare_zcode_environment(
            request, worktree, environment, pinned=pinned
        )
        config_path = Path(environment["HOME"]) / ".zcode" / "cli" / "config.json"
        config = zcode.read_config(config_path)
        native_config = zcode.protocol_config(config, environment)
        provider_path = Path(environment["HOME"]) / ".zcode/v2/provider_config.json"
        provider_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        encoded = json.dumps(native_config) + "\n"
        provider_hash = hashlib.sha256(
            json.dumps(native_config, sort_keys=True).encode()
        ).hexdigest()
        if request.session_id:
            if (
                not provider_path.is_file()
                or zcode.read_config(provider_path) != native_config
                or pinned.get("provider_config_sha256") != provider_hash
            ):
                raise AOPError(
                    "Zcode resume provider configuration differs from the pinned selection"
                )
        _atomic_write_private(provider_path, encoded)
        provider = model.split("/", 1)[0]
        definition = config["provider"][provider]
        canonical_zai = (
            definition.get("kind") == "anthropic"
            and definition.get("options", {}).get("baseURL")
            == "https://api.z.ai/api/anthropic"
        )
        inference_provider = "zai-coding-plan" if canonical_zai else provider
        credential_source = (
            "native-config"
            if definition.get("options", {}).get("apiKey")
            else next(iter(credential_names), None)
        )
        billing = BillingProvenance(
            route="subscription" if canonical_zai and credential_source else "unknown",
            credential_source=credential_source,
            detected_by="zcode-native-provider-config",
        )
        request = replace(request, model=model, inference_provider=inference_provider)
        request.effective_policy["zcode"] = {
            "selection_sha256": zcode.selection_fingerprint(config),
            "model": model,
            "permission_mode": "yolo",
            "transport": "app-server-v4",
            "provider_config_sha256": provider_hash,
            "requested_effort": request.effort,
            "state": "task-private",
            "credential_environment_names": credential_names,
            "config_sha256": hashlib.sha256(
                (
                    Path(environment["HOME"]) / ".zcode" / "cli" / "config.json"
                ).read_bytes()
            ).hexdigest(),
        }
        if request.profile != "host":
            request.effective_policy["environment"]["credential_names"] = (
                credential_names
            )
        command = [self.binary, "app-server", "--cwd", os.fspath(worktree.path)]
        command = _provider_command(command, request, worktree, environment)
        if request.profile != "host":
            names = {
                command[index + 1]
                for index, argument in enumerate(command[:-2])
                if argument == "--setenv"
            }
            request.effective_policy["environment"]["allowed_names"] = sorted(names)
            inherited = set(request.effective_policy["environment"]["inherited_names"])
            request.effective_policy["environment"]["inherited_names"] = sorted(
                inherited & names
            )
        _atomic_write(
            run_dir / "request.json", json.dumps(request.to_dict(), indent=2) + "\n"
        )

        def record_selection(effective_effort: str | None) -> None:
            nonlocal request
            request = replace(request, effort=effective_effort)
            request.effective_policy["zcode"]["effective_effort"] = effective_effort
            _atomic_write(
                run_dir / "request.json", json.dumps(request.to_dict(), indent=2) + "\n"
            )

        started_at = _now()
        capture = zcode_protocol.run(
            command,
            cwd=worktree.path,
            environment=environment,
            workspace=command[-1],
            prompt=request.prompt,
            model=model,
            effort=request.effort,
            session_id=request.session_id,
            timeout_seconds=request.timeout_seconds,
            on_selection=record_selection,
        )
        parsed = zcode.parse_protocol(capture.stdout)
        session_id = parsed["session_id"]
        error = capture.error or parsed["error"]
        if request.session_id and session_id != request.session_id:
            session_id = None
            error = "Zcode did not resume the requested session ID"
        if parsed["model"] != model:
            error = error or "Zcode did not confirm the selected model identity"
        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.exit_code:
            error = error or f"Zcode exited with status {capture.exit_code}"
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        usage = parsed["usage"]
        finished_at = _now()
        accounting = _Accounting(
            usage=usage,
            calculated_cost=(
                zcode.calculate_cost(
                    model, usage, parsed["requests"], started_at, finished_at
                )
                if canonical_zai
                and all(
                    name.split("/", 1)[0] == provider
                    for name, _, _ in parsed["requests"]
                )
                else None
            ),
            provider_reported_cost=None,
            status=(
                "partial"
                if capture.timed_out and usage is not None
                else parsed["accounting_status"]
            ),
        )
        return _build_run_result(
            request,
            capture,
            model=parsed["model"] or model,
            session_id=session_id,
            command=command,
            secret_names=set(credential_names),
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=billing,
            inference_provider=inference_provider,
            provider_duration_seconds=parsed["duration_seconds"],
            provider_error=parsed["provider_error"],
            provider_status=parsed["status"],
        )


def _prepare_zcode_environment(
    request: RunRequest,
    worktree: Worktree,
    environment: dict[str, str],
    *,
    pinned: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    if any(
        environment.get(name)
        for name in (
            "ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", "ZCODE_BUILTIN_PROVIDER_CONFIG_FILE"
        )
    ):
        raise AOPError(
            "Zcode provider-file overrides cannot bypass task-private provider projection"
        )
    source = zcode.source_home(environment)
    home = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "zcode" / "home"
    config_path = home / ".zcode" / "cli" / "config.json"
    config_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if request.session_id:
        if not config_path.is_file():
            raise AOPError("Zcode resume is missing its private configuration")
        config = zcode.read_config(config_path)
        if not isinstance(pinned, dict) or not isinstance(pinned.get("model"), str):
            raise AOPError("Zcode resume is missing its pinned model and configuration")
        if config.get("model", {}).get("main") != pinned["model"] or (
            request.model is not None and request.model != pinned["model"]
        ):
            raise AOPError("Zcode resume model differs from the pinned selection")
        if "selection_sha256" in pinned:
            unchanged = (
                zcode.selection_fingerprint(config) == pinned["selection_sha256"]
            )
        else:
            unchanged = hashlib.sha256(
                config_path.read_bytes()
            ).hexdigest() == pinned.get("config_sha256")
        if not unchanged:
            raise AOPError(
                "Zcode resume provider configuration differs from the pinned selection"
            )
        projected, model, candidates = zcode.project_config(
            config, None, sealed=request.profile == "sealed"
        )
    else:
        config = zcode.read_config(source / "cli" / "config.json")
        # Native project configuration merges provider and model maps. Other
        # project customizations remain visible through the workspace mount.
        if request.profile != "sealed":
            for path in (
                worktree.path / "zcode.json",
                worktree.path / ".zcode" / "config.json",
            ):
                local = zcode.read_config(path)
                for key in ("provider", "model"):
                    if key in local:
                        config[key] = {**config.get(key, {}), **local[key]}
        native_model = environment.get("ZCODE_MODEL")
        if native_model:
            if "/" not in native_model:
                native_model = "anthropic/" + native_model
            native_provider, native_id = native_model.split("/", 1)
            if native_provider not in config.get("provider", {}):
                options = {}
                if environment.get("ZCODE_BASE_URL"):
                    options["baseURL"] = environment["ZCODE_BASE_URL"]
                config.setdefault("provider", {})[native_provider] = {
                    "kind": "anthropic",
                    "options": options,
                    "models": {native_id: {}},
                }
        projected, model, candidates = zcode.project_config(
            config, request.model or native_model, sealed=request.profile == "sealed"
        )
        # Persist selected configuration once; exact resumes retain it.
        projected["storage"] = {
            "dir": "~/.zcode",
            "sessionDbPath": "~/.zcode/cli/db/db.sqlite",
        }
        _atomic_write_private(config_path, json.dumps(projected) + "\n")
        if request.profile != "sealed":
            for name in ("AGENTS.md", "skills", "commands", "plugins", "workflows"):
                entry, target = source / name, home / ".zcode" / name
                if entry.is_dir() and not target.exists():
                    shutil.copytree(entry, target, symlinks=True)
                elif entry.is_file() and not target.exists():
                    shutil.copy2(entry, target)
    provider = model.split("/", 1)[0]
    definition = projected["provider"][provider]
    configured_key = definition.get("options", {}).get("apiKey")
    selected_credential = (
        None
        if configured_key
        else next((key for key in candidates if environment.get(key)), None)
    )
    allowed = [selected_credential] if selected_credential else []
    environment["AOP_ZCODE_ALLOWED_AUTH_ENV"] = ",".join(allowed)
    environment["HOME"] = os.fspath(home)
    environment["ZCODE_STORAGE_DIR"] = os.fspath(home / ".zcode")
    environment["ZCODE_DATA_BASE_DIR"] = os.fspath(home)
    environment["ZCODE_SESSION_DB_PATH"] = os.fspath(
        home / ".zcode" / "cli" / "db" / "db.sqlite"
    )
    environment["ZCODE_MODEL_TELEMETRY_ENABLED"] = "0"
    # Native ZCODE_MODEL replaces the entire provider definition, including
    # its credential and wire format. Select through the private native config.
    environment.pop("ZCODE_MODEL", None)
    if request.profile != "sealed":
        for path in (
            worktree.path / "zcode.json",
            worktree.path / ".zcode" / "config.json",
        ):
            local = zcode.read_config(path)
            project_model = local.get("model", {}).get("main")
            if project_model is not None and project_model != model:
                raise AOPError(
                    "Zcode project model conflicts with the pinned selection; update native project configuration"
                )
            project_lite = local.get("model", {}).get("lite")
            if (
                project_lite is not None
                and project_lite != projected["model"].get("lite")
            ):
                raise AOPError(
                    "Zcode project lite model conflicts with the pinned selection"
                )
            project_provider = local.get("provider", {}).get(provider)
            if project_provider is not None and project_provider != definition:
                raise AOPError(
                    "Zcode project provider differs from the pinned configuration"
                )
    return model, allowed


class GrokAdapter:
    provider = "grok"
    modes = frozenset({"agent"})
    EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_GROK_BIN", "grok")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None and effort not in self.EFFORTS:
            raise AOPError(
                f"Grok effort must be one of: {', '.join(sorted(self.EFFORTS))}"
            )
        # Grok's events do not name the model, so record the CLI's own default.
        return model or self.native_default_model(), effort

    def native_default_model(self) -> str:
        try:
            output = subprocess.run(
                [self.binary, "models"],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            ).stdout
        except (OSError, subprocess.SubprocessError) as error:
            raise AOPError(f"could not read Grok's default model: {error}") from error
        found = re.search(r"^Default model:\s*(\S+)", output, re.MULTILINE)
        if found is None:
            raise AOPError("`grok models` did not report a default model; pass --model")
        return found.group(1)

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        _prepare_grok_environment(environment, no_web=request.no_web)
        prompt_path = prompt_transport.stage_prompt(
            Path(environment["AOP_SCRATCH_DIR"]), request.run_id, request.prompt
        )
        command = _provider_command(
            self._command(request, worktree, prompt_path),
            request,
            worktree,
            environment,
        )
        started_at = _now()
        capture = _capture_process(
            command,
            cwd=worktree.path,
            environment=environment,
            prompt=None,
            timeout_seconds=request.timeout_seconds,
            is_response=self._is_response,
            live_dir=run_dir,
        )
        parsed = self._parse(capture.stdout, request.model)
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)

        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "Grok", "session", request.session_id, reported_session_id
        )

        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.exit_code:
            error = (
                capture.stderr.strip()
                or parsed["error"]
                or f"Grok exited with status {capture.exit_code}"
            )
        elif resume_error:
            error = resume_error
        elif reported_session_id is None:
            error = "Grok did not report a session ID"
        elif not parsed["completed"]:
            error = "Grok did not emit a terminal end event"
        elif final_message is None:
            error = "Grok did not emit a final response"
        else:
            error = None

        model = parsed["model"] or request.model
        usage = parsed["usage"]
        billing = self._billing_provenance(environment)
        reported_cost = (
            parsed["reported_cost"]
            if billing.route in {"metered-api", "provider-credits"}
            else None
        )
        finished_at = _now()
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=usage,
            usage_observed=parsed["usage_observed"],
            calculated_cost=estimate_api_cost(
                model,
                usage,
                provider="xai",
                started_at=started_at,
                finished_at=finished_at,
            ),
            provider_reported_cost=reported_cost,
        )
        return _build_run_result(
            request,
            capture,
            model=model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=billing,
            provider_status=parsed["status"],
            provider_error=parsed["error"],
        )

    def _command(
        self,
        request: RunRequest,
        worktree: Worktree,
        prompt_path: Path,
    ) -> list[str]:
        command = [
            self.binary,
            "--cwd",
            os.fspath(worktree.path),
            "--output-format",
            "streaming-json",
            "--always-approve",
            "--no-plan",
            "--no-leader",
            "--no-auto-update",
            "--verbatim",
            "--sandbox",
            "off",
            "--prompt-file",
            os.fspath(prompt_path),
        ]
        if request.model:
            command.extend(["--model", request.model])
        if request.effort:
            command.extend(["--reasoning-effort", request.effort])
        if request.no_web:
            command.extend(
                [
                    "--disable-web-search",
                    "--no-subagents",
                    "--tools",
                    "read_file,search_replace,grep,list_dir,todo_write",
                    # Grok 1.0.60 adds search_tool and use_tool, which find and
                    # call MCP servers' tools, outside the --tools allowlist.
                    "--disallowed-tools",
                    "search_tool,use_tool",
                    "--deny",
                    "Bash",
                    "--deny",
                    "WebFetch",
                    "--deny",
                    "MCPTool",
                ]
            )
        if request.session_id:
            command.extend(["--resume", request.session_id])
        return command

    @staticmethod
    def _is_response(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        return (
            isinstance(event, dict)
            and event.get("type") == "text"
            and isinstance(event.get("data"), str)
            and bool(event["data"])
        )

    @staticmethod
    def _parse(output: str, requested_model: str | None) -> dict[str, object]:
        session_id = None
        final_message = None
        response_parts: list[str] = []
        error = None
        status = None
        completed = False
        usage = TokenUsage()
        reported_cost = None
        model = None
        usage_observed = False

        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            event_type = event.get("type")
            if event_type == "text" and isinstance(event.get("data"), str):
                response_parts.append(event["data"])
                continue
            if event_type == "usage":
                if response_parts:
                    final_message = "".join(response_parts)
                    response_parts = []
                continue
            if event_type not in {"end", "error"}:
                continue

            raw_usage = event.get("usage")
            if isinstance(raw_usage, dict):
                usage_observed = True
                cache_creation = raw_usage.get("cache_creation")
                usage = TokenUsage.from_disjoint(
                    uncached_input_tokens=raw_usage.get("input_tokens"),
                    cached_input_tokens=raw_usage.get("cache_read_input_tokens"),
                    cache_write_input_tokens=raw_usage.get(
                        "cache_creation_input_tokens"
                    ),
                    cache_write_1h_input_tokens=(
                        cache_creation.get("ephemeral_1h_input_tokens")
                        if isinstance(cache_creation, dict)
                        else 0
                    ),
                    output_tokens=raw_usage.get("output_tokens"),
                    reasoning_output_tokens=raw_usage.get("reasoning_tokens"),
                )
            event_session_id = event.get("sessionId")
            if isinstance(event_session_id, str) and event_session_id:
                session_id = event_session_id
            model_usage = event.get("modelUsage")
            if isinstance(model_usage, dict):
                if requested_model in model_usage:
                    model = requested_model
                elif len(model_usage) == 1:
                    only_model = next(iter(model_usage))
                    if isinstance(only_model, str) and only_model:
                        model = only_model
            amount = nonnegative_float(event.get("total_cost_usd"))
            if amount is not None:
                reported_cost = ProviderReportedCost(
                    amount_usd=round(amount, 8),
                    currency="USD",
                    source="Grok headless terminal usage",
                )
            if event_type == "end":
                completed = True
                stop_reason = event.get("stopReason")
                status = stop_reason if isinstance(stop_reason, str) else None
                if stop_reason != "end_turn":
                    error = (
                        f"Grok stopped with reason {stop_reason}"
                        if isinstance(stop_reason, str) and stop_reason
                        else "Grok terminal event did not report a stop reason"
                    )
            elif isinstance(event.get("message"), str):
                status = "error"
                error = event["message"]
            else:
                status = "error"
                error = "Grok turn failed"

        if response_parts:
            final_message = "".join(response_parts)
        return {
            "session_id": session_id,
            "model": model,
            "final_message": final_message,
            "usage": usage,
            "reported_cost": reported_cost,
            "completed": completed,
            "error": error,
            "status": status,
            "usage_observed": usage_observed,
        }

    @staticmethod
    def _billing_provenance(environment: dict[str, str]) -> BillingProvenance:
        auth_path = Path(environment["GROK_HOME"]) / "auth.json"
        try:
            raw_auth = json.loads(auth_path.read_text())
        except (OSError, json.JSONDecodeError):
            raw_auth = None
        modes = (
            {
                value.get("auth_mode")
                for value in raw_auth.values()
                if isinstance(value, dict) and isinstance(value.get("auth_mode"), str)
            }
            if isinstance(raw_auth, dict)
            else set()
        )
        if modes and "api_key" not in modes and modes <= {"oidc", "web_login"}:
            # Grok Build 2 signs in with Cursor under an entry keyed
            # "cursor::session", and uses that sign-in whenever it holds one;
            # it bills the Cursor account as Cursor Agent runs do.
            if isinstance(raw_auth, dict) and any(
                key.partition("::")[0] == "cursor" and isinstance(value, dict)
                for key, value in raw_auth.items()
            ):
                return BillingProvenance(
                    route="provider-credits",
                    credential_source="cursor-account",
                    detected_by="Grok authentication metadata",
                )
            return BillingProvenance(
                route="subscription",
                credential_source="xai-oauth",
                detected_by="Grok authentication metadata",
            )
        if modes == {"api_key"} or (not modes and environment.get("XAI_API_KEY")):
            return BillingProvenance(
                route="metered-api",
                credential_source="xai-api-key",
                detected_by=(
                    "Grok authentication metadata"
                    if modes == {"api_key"}
                    else "environment"
                ),
            )
        return BillingProvenance(
            credential_source="external-auth" if modes == {"external"} else None,
            detected_by="Grok authentication metadata" if modes else None,
        )


class _CursorTurnEnd:
    """Notice a Cursor turn that ended without Cursor exiting.

    When background shell tasks finish late in a turn, Cursor Agent 2026.10
    can answer them in a follow-up turn that its stream-json output never
    shows, and then stay running. Its own transcript still records the answer
    and a turn_ended line, so a run stops once that line appears for this run
    and stdout has stayed silent for `grace` seconds. A turn that is still
    working, such as a long silent build, has no new turn_ended line.
    """

    def __init__(
        self, projects: Sequence[Path], session_id: str | None, grace: float
    ):
        self.projects = projects
        self.grace = grace
        self.session_id = session_id
        self.transcript = self._find(session_id)
        # A resumed chat's transcript already holds its earlier turns' ends.
        self.ended_before = self._ends() if self.transcript else 0
        self.noticed: tuple[float, int] | None = None

    def __call__(self, lines: list[str], _stderr: list[str]) -> str | None:
        for line in lines:
            if '"type":"result"' in line.replace(" ", ""):
                return None  # Cursor is exiting normally.
        if self.transcript is None:
            self.session_id = self.session_id or self._session(lines)
            self.transcript = self._find(self.session_id)
            if self.transcript is None or self._ends() <= self.ended_before:
                return None
        elif self._ends() <= self.ended_before:
            return None
        now = time.monotonic()
        if self.noticed is None or self.noticed[1] != len(lines):
            self.noticed = (now, len(lines))
            return None
        if now - self.noticed[0] < self.grace:
            return None
        return (
            "Cursor Agent ended its turn but neither reported a result nor "
            f"exited; AOP stopped it after {self.grace:g} silent seconds. Its "
            "answer is from Cursor's transcript, and its usage is unavailable"
        )

    def final_message(self) -> str | None:
        """The last assistant text in the transcript, without redaction marks."""
        found = None
        for record in self._records():
            if record.get("role") != "assistant":
                continue
            message = record.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            text = "".join(
                item["text"]
                for item in content
                if isinstance(item, dict)
                and item.get("type") == "text"
                and isinstance(item.get("text"), str)
            )
            text = re.sub(r"\s*\[REDACTED\]\s*", "\n\n", text).strip()
            if text:
                found = text
        return found

    @staticmethod
    def _session(lines: list[str]) -> str | None:
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and isinstance(event.get("session_id"), str):
                return event["session_id"]
        return None

    def _find(self, session_id: str | None) -> Path | None:
        if not session_id:
            return None
        found = [
            path
            for root in self.projects
            for path in root.glob(f"*/agent-transcripts/{session_id}/{session_id}.jsonl")
        ]
        return found[0] if len(found) == 1 else None

    def _records(self) -> list[dict[str, object]]:
        try:
            lines = self.transcript.read_text().splitlines() if self.transcript else []
        except OSError:
            return []
        records = []
        for line in lines:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
        return records

    def _ends(self) -> int:
        return sum(1 for record in self._records() if record.get("type") == "turn_ended")


def cursor_agent_binary(environment: Mapping[str, str] = os.environ) -> str:
    """The Cursor Agent executable: AOP_CURSOR_BIN, else `agent`.

    Cursor's updater can switch `agent`, `grok` and `cursor-agent` to the Grok
    agent host, which reports a `[unified]` version and rejects Cursor
    Agent's options. The Cursor Agent build it replaced stays installed and
    is used instead.
    """
    configured = environment.get("AOP_CURSOR_BIN")
    if configured:
        return configured
    agent = shutil.which("agent", path=environment.get("PATH"))
    if agent is None:
        return "agent"
    try:
        version = subprocess.run(
            [agent, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return "agent"
    if "[unified]" not in version:
        return "agent"
    home = Path(environment.get("HOME") or Path.home())
    try:
        switch = json.loads((home / ".cursor" / "grok-switch.json").read_text())
        previous = switch["previous"]["agentTarget"]
    except (OSError, ValueError, TypeError, KeyError):
        previous = None
    builds = sorted(
        (home / ".local" / "share" / "cursor-agent" / "versions").glob("*/cursor-agent")
    )
    for candidate in (previous, *reversed([str(build) for build in builds])):
        if isinstance(candidate, str) and os.access(candidate, os.X_OK):
            return candidate
    raise AOPError(
        "`agent` runs the Grok agent host, which does not accept Cursor Agent's "
        "options, and no Cursor Agent build is installed; restore one with "
        "`cursor-agent update --channel cursor`, or set AOP_CURSOR_BIN"
    )


class CursorAdapter:
    provider = "cursor"
    modes = frozenset({"agent"})
    DEFAULT_MODEL = "composer-2.5"
    # How long Cursor may stay running and silent after its transcript says
    # the turn ended before AOP stops it.
    TURN_END_GRACE_SECONDS = 60.0

    def __init__(self, binary: str | None = None):
        self.binary = binary or cursor_agent_binary()

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None:
            raise AOPError(
                "Cursor Agent does not accept a separate effort; choose a model ID "
                "with the desired effort"
            )
        return model or self.DEFAULT_MODEL, None

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        command = _provider_command(
            self._command(request, worktree), request, worktree, environment
        )
        # Transcripts are in ~/.cursor/projects on the host and in the private
        # home's own projects directory in the sandboxed profiles.
        home = Path(environment["HOME"])
        watch = _CursorTurnEnd(
            (home / ".cursor" / "projects", home / "projects"),
            request.session_id,
            self.TURN_END_GRACE_SECONDS,
        )
        started_at = _now()
        capture = _capture_process(
            command,
            cwd=worktree.path,
            environment=environment,
            prompt=prompt_transport.stdin_prompt(self.provider, request.prompt),
            timeout_seconds=request.timeout_seconds,
            is_response=self._is_response,
            live_dir=run_dir,
            stop_when=watch,
        )
        parsed = self._parse(capture.stdout)
        if capture.stopped_reason is not None:
            parsed["final_message"] = parsed["final_message"] or watch.final_message()
        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "Cursor Agent", "chat", request.session_id, reported_session_id
        )
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)

        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.stopped_reason is not None:
            error = capture.stopped_reason
        elif capture.exit_code:
            error = (
                capture.stderr.strip()
                or f"Cursor Agent exited with status {capture.exit_code}"
            )
        elif not parsed["has_result"]:
            error = "Cursor Agent did not emit a terminal result"
        elif resume_error:
            error = resume_error
        elif reported_session_id is None:
            error = "Cursor Agent result did not report a chat ID"
        elif final_message is None:
            error = "Cursor Agent did not emit a final response"
        else:
            error = None

        finished_at = _now()
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=parsed["usage"],
            usage_observed=parsed["usage_observed"],
            calculated_cost=price_result_usage(
                self.provider, request.model, parsed["usage"], started_at, finished_at
            ),
            # Cursor reports usage only in its terminal result.
            require_observed=not parsed["has_result"],
        )
        return _build_run_result(
            request,
            capture,
            model=request.model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=BillingProvenance(
                route="provider-credits",
                credential_source=(
                    "cursor-api-key"
                    if environment.get("CURSOR_API_KEY")
                    else "cursor-account"
                ),
                detected_by="Cursor Agent billing contract",
            ),
            provider_duration_seconds=parsed["duration_seconds"],
            provider_status=parsed["status"],
            provider_error=parsed["error"],
        )

    def _command(self, request: RunRequest, worktree: Worktree) -> list[str]:
        command = [
            self.binary,
            "-p",
            "--output-format",
            "stream-json",
            "--force",
            "--sandbox",
            "disabled",
            "--trust",
            "--workspace",
            os.fspath(worktree.path),
        ]
        if request.session_id:
            command.extend(["--resume", request.session_id])
        elif request.model:
            command.extend(["--model", request.model])
        command.extend(["--", request.prompt])
        return command

    @staticmethod
    def _is_response(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not isinstance(event, dict) or event.get("type") != "assistant":
            return False
        content = event.get("message", {}).get("content", [])
        return any(
            item.get("type") == "text" for item in content if isinstance(item, dict)
        )

    @staticmethod
    def _parse(output: str) -> dict[str, object]:
        session_id = None
        final_message = None
        error = None
        status = None
        duration_seconds = None
        usage = TokenUsage()
        has_result = False
        usage_observed = False
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            event_session_id = event.get("session_id")
            if isinstance(event_session_id, str) and event_session_id:
                session_id = event_session_id
            if event.get("type") != "result":
                continue
            has_result = True
            result = event.get("result")
            final_message = result if isinstance(result, str) else None
            if event.get("is_error") or event.get("subtype") != "success":
                subtype = event.get("subtype")
                status = subtype if isinstance(subtype, str) else "error"
                detail = event.get("error")
                error = (
                    detail
                    if isinstance(detail, str) and detail
                    else final_message or "Cursor Agent turn failed"
                )
            raw_usage = event.get("usage")
            usage_observed = isinstance(raw_usage, dict)
            raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
            usage = TokenUsage.from_disjoint(
                uncached_input_tokens=raw_usage.get("inputTokens"),
                cached_input_tokens=raw_usage.get("cacheReadTokens"),
                cache_write_input_tokens=raw_usage.get("cacheWriteTokens"),
                output_tokens=raw_usage.get("outputTokens"),
            )
            duration_ms = event.get("duration_api_ms")
            if isinstance(duration_ms, (int, float)) and not isinstance(
                duration_ms, bool
            ):
                duration_seconds = round(float(duration_ms) / 1000, 6)
        return {
            "session_id": session_id,
            "final_message": final_message,
            "error": error,
            "status": status,
            "duration_seconds": duration_seconds,
            "usage": usage,
            "has_result": has_result,
            "usage_observed": usage_observed,
        }


class DevinAdapter:
    provider = "devin"
    modes = frozenset({"agent"})
    DEFAULT_MODEL = "swe-1-7"
    # Devin gives up on a usage limit after three retries within a second, even
    # when its error names a reset minutes away. AOP waits for that reset and
    # continues the same session, as long as the run's deadline allows.
    # "Your limit will reset in 2 minutes (at 12:21 UTC)", or with a date when
    # the reset is further off, "(at Nov 6 00:01 UTC)".
    _LIMIT_RESET = re.compile(
        r"will reset in (\d+) (second|minute|hour)s?"
        r"(?: \(at (?:([A-Z][a-z]{2}) (\d{1,2}) )?(\d{1,2}):(\d{2}) UTC\))?"
    )
    _LIMIT_MARGIN_SECONDS = 30.0
    _MAX_LIMIT_WAITS = 10
    CONTINUE_PROMPT = (
        "Your previous turn stopped at a usage limit, which has now reset. "
        "Continue the task from where you stopped."
    )

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_DEVIN_BIN", "devin")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None:
            raise AOPError(
                "Devin does not accept a separate effort; choose a model ID with "
                "the desired reasoning level"
            )
        return model or self.DEFAULT_MODEL, None

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        _prepare_devin_environment(environment, no_web=request.no_web)
        export_path = (
            Path(environment["AOP_SCRATCH_DIR"])
            / f".devin-export-{request.run_id}.json"
        )
        command = _provider_command(
            self._command(request, export_path), request, worktree, environment
        )
        started_at = _now()
        started = time.monotonic()
        deadline = (
            None if request.timeout_seconds is None else started + request.timeout_seconds
        )
        turn, turn_command = request, command
        capture = None
        waits = 0
        while True:
            # Each attempt's export, if any, describes the session so far.
            export_path.unlink(missing_ok=True)
            attempt = _capture_process(
                turn_command,
                cwd=worktree.path,
                environment=environment,
                prompt=None,
                timeout_seconds=None if deadline is None else deadline - time.monotonic(),
                is_response=lambda line: bool(line.strip()),
                live_dir=run_dir,
                live_append=capture is not None,
            )
            capture = attempt if capture is None else _joined_captures(capture, attempt)
            wait = self._limit_wait(attempt)
            # A deadline bounds the waiting; without one, the count does.
            if wait is None or (deadline is None and waits == self._MAX_LIMIT_WAITS):
                break
            session = request.session_id or _devin_session_for_prompt(
                environment, request.prompt
            )
            if session is None or (
                deadline is not None and time.monotonic() + wait >= deadline
            ):
                break
            print(
                f"aop: Devin reached a usage limit; waiting {wait:.0f}s for its "
                f"reset to continue session {session}",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait)
            waits += 1
            turn = replace(request, session_id=session, prompt=self.CONTINUE_PROMPT)
            turn_command = _provider_command(
                self._command(turn, export_path), turn, worktree, environment
            )
        capture = replace(
            capture, duration_seconds=round(time.monotonic() - started, 6)
        )
        parsed = self._parse_export(
            export_path,
            request.prompt,
            allow_missing_prompt=request.session_id is None,
        )
        if parsed["error"] and turn is not request:
            # An export that starts at the continuation still holds its answer.
            parsed = self._parse_export(export_path, turn.prompt)
        if parsed["session_id"] is None and not export_path.is_file():
            # Devin writes no export when a turn fails, but its session can
            # still be resumed from the task's private state.
            parsed["session_id"] = request.session_id or _devin_session_for_prompt(
                environment, request.prompt
            )
        if export_path.is_file():
            _atomic_write(run_dir / "provider-result.json", export_path.read_text())
            export_path.unlink()
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "Devin", "session", request.session_id, reported_session_id
        )

        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.exit_code:
            error = (
                capture.stderr.strip()
                or f"Devin exited with status {capture.exit_code}"
            )
        elif parsed["error"]:
            error = parsed["error"]
        elif resume_error:
            error = resume_error
        elif reported_session_id is None:
            error = "Devin did not report a session ID"
        elif final_message is None:
            error = "Devin did not emit a final response"
        else:
            error = None

        finished_at = _now()
        usage = devin_session_usage(
            Path(environment["AOP_PROVIDER_STATE_DIR"]), session_id, started_at, finished_at
        )
        usage_observed = usage is not None or parsed["usage_observed"]
        usage = parsed["usage"] if usage is None else usage
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=usage,
            usage_observed=usage_observed,
            calculated_cost=price_result_usage(
                self.provider, parsed["model"] or request.model, usage, started_at, finished_at
            ),
            # Without its session database, Devin reports usage only in its
            # export, which a turn that ends in an error does not write.
            require_observed=True,
        )
        return _build_run_result(
            request,
            capture,
            model=parsed["model"] or request.model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=BillingProvenance(
                route="provider-credits",
                credential_source="devin-account",
                detected_by="Devin authenticated account",
            ),
        )

    @classmethod
    def _limit_wait(cls, capture: _ProcessCapture) -> float | None:
        """Seconds until the usage limit Devin stopped at resets, if it did."""
        if not capture.exit_code or capture.timed_out:
            return None
        matches = list(cls._LIMIT_RESET.finditer(capture.stderr))
        if not matches:
            return None
        amount, unit, month, day, hour, minute = matches[-1].groups()
        now = datetime.now(UTC)
        if hour is None:
            reset = now + timedelta(
                seconds=int(amount) * {"second": 1, "minute": 60, "hour": 3600}[unit]
            )
        elif month is not None:
            reset = datetime.strptime(
                f"{now.year} {month} {day} {hour}:{minute}", "%Y %b %d %H:%M"
            ).replace(tzinfo=UTC)
            # The date carries no year: take the one nearest to now.
            if reset < now - timedelta(days=180):
                reset = reset.replace(year=now.year + 1)
            elif reset > now + timedelta(days=180):
                reset = reset.replace(year=now.year - 1)
        else:
            reset = now.replace(
                hour=int(hour), minute=int(minute), second=0, microsecond=0
            )
            # A time of day alone: take the one nearest to now.
            if reset < now - timedelta(hours=12):
                reset += timedelta(days=1)
            elif reset > now + timedelta(hours=12):
                reset -= timedelta(days=1)
        return max(0.0, (reset - now).total_seconds()) + cls._LIMIT_MARGIN_SECONDS

    def _command(self, request: RunRequest, export_path: Path) -> list[str]:
        command = [
            self.binary,
            "--permission-mode",
            "dangerous",
            "--respect-workspace-trust",
            "false",
            "--export",
            os.fspath(export_path),
        ]
        if request.session_id:
            command.extend(["--resume", request.session_id])
        # A resumed session can come back on Devin's default model, so the
        # run's model is passed every time; Devin switches the session to it.
        if request.model:
            command.extend(["--model", request.model])
        command.extend(["-p", request.prompt])
        return command

    @staticmethod
    def _parse_export(
        path: Path, prompt: str, *, allow_missing_prompt: bool = False
    ) -> dict[str, object]:
        try:
            value = json.loads(path.read_text())
        except FileNotFoundError:
            return DevinAdapter._invalid_export(
                "Devin did not write a trajectory export"
            )
        except (OSError, json.JSONDecodeError) as error:
            return DevinAdapter._invalid_export(
                f"Devin wrote an invalid trajectory export: {error}"
            )
        if not isinstance(value, dict) or not str(
            value.get("schema_version", "")
        ).startswith("ATIF-"):
            return DevinAdapter._invalid_export(
                "Devin wrote an invalid trajectory export"
            )
        steps = value.get("steps")
        if not isinstance(steps, list):
            return DevinAdapter._invalid_export(
                "Devin trajectory export did not contain steps"
            )
        turn_start = None
        has_user_step = False
        for index, step in enumerate(steps):
            if isinstance(step, dict) and step.get("source") == "user":
                has_user_step = True
                # Devin records the prompt without its surrounding whitespace.
                message = step.get("message")
                if isinstance(message, str) and message.strip() == prompt.strip():
                    turn_start = index
        if turn_start is None:
            if has_user_step or not allow_missing_prompt:
                return DevinAdapter._invalid_export(
                    "Devin trajectory export did not contain the current prompt"
                )
            # A fresh run owns both its empty private session state and export path.
            # Devin can omit the user step while retaining the current agent steps.
            turn_start = -1
        agent_steps = [
            step
            for step in steps[turn_start + 1 :]
            if isinstance(step, dict) and step.get("source") == "agent"
        ]
        final_message = next(
            (
                step["message"]
                for step in reversed(agent_steps)
                if isinstance(step.get("message"), str) and step["message"]
            ),
            None,
        )
        model = next(
            (
                extra["generation_model"]
                for step in reversed(agent_steps)
                if isinstance((extra := step.get("extra")), dict)
                and isinstance(extra.get("generation_model"), str)
            ),
            None,
        )
        usage = TokenUsage(
            input_tokens=sum(
                DevinAdapter._metric(step, "prompt_tokens") for step in agent_steps
            ),
            cached_input_tokens=sum(
                DevinAdapter._metric(step, "cached_tokens") for step in agent_steps
            ),
            output_tokens=sum(
                DevinAdapter._metric(step, "completion_tokens") for step in agent_steps
            ),
        )
        usage_observed = any(
            isinstance((metrics := step.get("metrics")), dict)
            and any(
                name in metrics
                for name in ("prompt_tokens", "cached_tokens", "completion_tokens")
            )
            for step in agent_steps
        )
        session_id = value.get("session_id")
        return {
            "session_id": session_id
            if isinstance(session_id, str) and session_id
            else None,
            "model": model,
            "final_message": final_message,
            "usage": usage,
            "usage_observed": usage_observed,
            "error": None,
        }

    @staticmethod
    def _metric(step: dict[str, object], name: str) -> int:
        metrics = step.get("metrics")
        return nonnegative_int(metrics.get(name) if isinstance(metrics, dict) else None)

    @staticmethod
    def _invalid_export(error: str) -> dict[str, object]:
        return {
            "session_id": None,
            "model": None,
            "final_message": None,
            "usage": TokenUsage(),
            "usage_observed": False,
            "error": error,
        }


class MuseAdapter:
    provider = "muse"
    modes = frozenset({"agent"})
    EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}
    # Muse's goal, verify, and skill reminders run on its background model.
    # Their usage records name no model; Muse 1.4.12's requests for them all
    # asked for this one.
    REMINDER_MODEL = "muse-spark-1.3"

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_MUSE_BIN", "muse")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None and effort not in self.EFFORTS:
            raise AOPError(
                f"Muse effort must be one of: {', '.join(sorted(self.EFFORTS))}"
            )
        return model or self.native_default_model(dict(os.environ)), effort

    @staticmethod
    def native_default_model(environment: dict[str, str]) -> str | None:
        """The model Muse uses without --model: its settings' model, or else
        the default in the model catalog it last fetched."""
        settings = _muse_source_config(environment) / "settings.json"
        try:
            model = json.loads(settings.read_text()).get("model")
        except (OSError, json.JSONDecodeError, AttributeError):
            model = None
        if isinstance(model, str) and model:
            return model
        for row in _muse_catalog_rows(environment):
            if row.get("is_default") is True and isinstance(row.get("model_id"), str):
                return row["model_id"]
        # With neither, the result records the model Muse reports using.
        return None

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        billing = _prepare_muse_environment(environment, no_web=request.no_web)
        prompt_path = prompt_transport.stage_prompt(
            Path(environment["AOP_SCRATCH_DIR"]), request.run_id, request.prompt
        )
        command = _provider_command(
            self._command(request, worktree, prompt_path, environment),
            request,
            worktree,
            environment,
        )
        started_at = _now()
        capture = _capture_process(
            command,
            cwd=worktree.path,
            environment=environment,
            prompt=None,
            timeout_seconds=request.timeout_seconds,
            is_response=self._is_response,
            live_dir=run_dir,
        )
        parsed = self._parse(capture.stdout)
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "Muse", "session", request.session_id, reported_session_id
        )

        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.exit_code:
            error = (
                parsed["error"]
                or capture.stderr.strip()
                or f"Muse exited with status {capture.exit_code}"
            )
        elif resume_error:
            error = resume_error
        elif reported_session_id is None:
            error = "Muse did not report a session ID"
        elif parsed["terminal"] is None:
            error = "Muse did not emit a terminal run event"
        elif parsed["error"]:
            error = parsed["error"]
        else:
            error = None

        model = parsed["model"] or request.model
        finished_at = _now()
        accounting = self._accounting(
            parsed, model, environment, capture.timed_out, started_at, finished_at
        )
        return _build_run_result(
            request,
            capture,
            model=model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=billing,
            provider_status=parsed["terminal"],
        )

    def _accounting(
        self,
        parsed: dict[str, object],
        model: str | None,
        environment: dict[str, str],
        timed_out: bool,
        started_at: str,
        finished_at: str,
    ) -> _Accounting:
        """Usage of every model call the run made, reminders included.

        `muse exec --json` reports only the main agent's calls. Muse's session
        log also records each reminder call, so the run's total comes from
        there when its main-agent records add up to what the JSON reported;
        otherwise the result keeps the JSON's usage and says it is partial.
        """
        reported = parsed["usage"]
        ledger = (
            _muse_run_usage(environment, parsed["session_id"], parsed["run_ids"])
            if parsed["usage_observed"] and not timed_out
            else None
        )
        main = (
            [(usage, at) for owner, usage, at in ledger if owner == "main_root"]
            if ledger is not None
            else None
        )
        if not main or sum_usage(usage for usage, _ in main) != reported:
            accounting = _finalize_accounting(
                timed_out=timed_out,
                usage=reported,
                usage_observed=parsed["usage_observed"],
                calculated_cost=None,
                require_observed=True,
            )
            if accounting.status == "complete":
                accounting = replace(accounting, status="partial")
            return accounting
        requests = [
            (model if owner == "main_root" else self.REMINDER_MODEL, usage, at)
            if owner in {"main_root", "reminder_child"}
            else (None, usage, at)
            for owner, usage, at in ledger
        ]
        return _finalize_accounting(
            timed_out=False,
            usage=sum_usage(usage for _, usage, _ in requests),
            usage_observed=True,
            # Muse Wonder Full is sold only by subscription, with no
            # per-token price; model-prices estimates it from a stand-in.
            calculated_cost=_priced_requests(
                model, requests, "meta", started_at, finished_at, estimate=True
            ),
        )

    def _command(
        self,
        request: RunRequest,
        worktree: Worktree,
        prompt_path: Path,
        environment: dict[str, str],
    ) -> list[str]:
        # --yolo turns off Muse's approvals and its own command sandbox; the
        # AOP profile is the boundary, as for every harness.
        command = [
            self.binary,
            "exec",
            "--json",
            "--yolo",
            "--workspace",
            os.fspath(worktree.path),
            "--prompt-file",
            os.fspath(prompt_path),
        ]
        if _sealed(environment) or request.no_web:
            command.append("--no-foreign-personal-context")
        if request.no_web:
            # web_search runs on Meta's servers through api.meta.ai, which the
            # network sandbox must allow and a shell could call directly.
            command.extend(["--disable-web-tools", "--disable-shell"])
        if request.model:
            command.extend(["--model", request.model])
        if request.effort:
            command.extend(["--reasoning-effort", request.effort])
        if request.session_id:
            command.extend(["--session-id", request.session_id])
        if request.reminders == "none":
            command.append("--disable-reminders")
        elif request.reminders is not None:
            command.extend(["-c", _muse_reminder_setting(request.reminders, environment)])
        return command

    @staticmethod
    def _is_response(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        return (
            isinstance(event, dict)
            and event.get("payload_type") == "run.output.delta"
            and isinstance(event.get("payload"), dict)
            and bool(event["payload"].get("text"))
        )

    @staticmethod
    def _parse(output: str) -> dict[str, object]:
        """Read Muse's `exec --json` records.

        The session's own stream carries each turn's terminal record; reminder
        and model tasks run on streams of their own. One exec can run several
        turns, since Muse may continue on its own after a turn ends, so usage
        covers every turn and the answer is the last turn's.
        """
        session_id = None
        terminal = None
        final_message = None
        error = None
        usage_by_command: dict[object, dict[str, object]] = {}
        run_ids: list[str] = []
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or not isinstance(
                payload := event.get("payload"), dict
            ):
                continue
            stream = event.get("stream")
            on_session = isinstance(stream, dict) and stream.get("kind") == "session"
            if on_session and session_id is None and isinstance(stream.get("id"), str):
                session_id = stream["id"] or None
            payload_type = event.get("payload_type")
            if payload_type == "run.usage":
                usage_by_command[payload.get("command_id")] = payload
            elif (
                on_session
                and isinstance(payload_type, str)
                and payload_type.startswith("run.terminal.")
            ):
                terminal = payload.get("terminal")
                terminal = terminal if isinstance(terminal, str) else payload_type
                command_id = payload.get("command_id")
                if isinstance(command_id, str) and command_id not in run_ids:
                    run_ids.append(command_id)
                text = payload.get("text")
                final_message = text if isinstance(text, str) and text else None
                reason = payload.get("reason")
                error = (
                    None
                    if terminal == "completed"
                    else f"Muse run ended {terminal}"
                    + (f": {reason}" if isinstance(reason, str) and reason else "")
                )
        reported = [usage_by_command[run] for run in run_ids if run in usage_by_command]
        models = [
            item
            for record in reported
            if isinstance(record.get("models"), list)
            for item in record["models"]
            if isinstance(item, dict)
        ]
        usage = TokenUsage(
            input_tokens=sum(nonnegative_int(item.get("input_tokens")) for item in models),
            cached_input_tokens=sum(
                nonnegative_int(item.get("cached_tokens")) for item in models
            ),
            output_tokens=sum(nonnegative_int(item.get("output_tokens")) for item in models),
            reasoning_output_tokens=sum(
                nonnegative_int(item.get("reasoning_tokens")) for item in models
            ),
        )
        named = {item["model"] for item in models if isinstance(item.get("model"), str)}
        return {
            "session_id": session_id,
            "run_ids": tuple(run_ids),
            "terminal": terminal,
            "final_message": final_message,
            "error": error,
            "usage": usage,
            "usage_observed": bool(reported),
            "model": next(iter(named)) if len(named) == 1 else None,
        }


_OPENCODE_LOG_ERROR = re.compile(r'error\.error="((?:[^"\\]|\\.)*)"')
_OPENCODE_RESET = re.compile(r"resets in ((?:\d+\s*[dhms]\b\s*)+)", re.IGNORECASE)


def _opencode_log_time(line: str) -> datetime | None:
    match = re.match(r"timestamp=(\S+)", line)
    try:
        return datetime.fromisoformat(match.group(1)) if match else None
    except ValueError:
        return None


def _opencode_stderr_error(stderr: str) -> str:
    """OpenCode's own error output without the log lines AOP asks it to
    print, or its last logged error when it wrote nothing else."""
    lines = stderr.splitlines()
    plain = "\n".join(line for line in lines if not line.startswith("timestamp="))
    if plain.strip():
        return plain.strip()
    for line in reversed(lines):
        if " level=ERROR " in line:
            match = _OPENCODE_LOG_ERROR.search(line)
            return match.group(1) if match else line
    return ""


class _OpenCodeStall:
    """Stop OpenCode once it has been silent for `grace` seconds after logging
    a provider stream error, naming the error and any reset time it gives."""

    def __init__(self, grace: float):
        self.grace = grace

    def __call__(self, stdout: list[str], stderr: list[str]) -> str | None:
        failure = next(
            (
                line
                for line in reversed(stderr)
                if " level=ERROR " in line and 'message="stream error"' in line
            ),
            None,
        )
        failed_at = _opencode_log_time(failure) if failure else None
        if failure is None or failed_at is None:
            return None
        for line in reversed(stdout):
            try:
                timestamp = json.loads(line).get("timestamp")
            except (ValueError, AttributeError):
                continue
            if isinstance(timestamp, (int, float)):
                if timestamp > failed_at.timestamp() * 1000:
                    return None  # OpenCode carried on after the error.
                break
        if (datetime.now(UTC) - failed_at).total_seconds() < self.grace:
            return None
        match = _OPENCODE_LOG_ERROR.search(failure)
        reason = (
            f"OpenCode stopped responding after a provider error at "
            f"{failed_at:%Y-%m-%dT%H:%M:%SZ}: "
            + (match.group(1) if match else "the error was not logged")
        )
        reset = _OPENCODE_RESET.search(reason)
        if reset:
            units = {"d": 86400, "h": 3600, "m": 60, "s": 1}
            seconds = sum(
                int(amount) * units[unit.lower()]
                for amount, unit in re.findall(r"(\d+)\s*([dhms])", reset.group(1), re.I)
            )
            reason += f" (resets around {failed_at + timedelta(seconds=seconds):%Y-%m-%dT%H:%MZ})"
        return reason


# OpenCode ends a step with reason "length" when the model reaches its output
# limit, and its answer is then cut off.
OPENCODE_OUTPUT_LIMIT_ERROR = (
    "OpenCode stopped at the model's output-token limit before finishing its answer; "
    "OpenCode's default limit is 32,000 tokens, and OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX "
    "raises it"
)


class OpenCodeAdapter:
    provider = "opencode"
    modes = frozenset({"agent"})
    # How long OpenCode may stay silent after logging a provider error before
    # AOP stops it: OpenCode 1.19 can log one, such as a spent usage quota,
    # and then neither retry nor exit.
    STALL_GRACE_SECONDS = 30.0

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_OPENCODE_BIN", "opencode")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        # OpenCode's events do not name the model, so record its configured default.
        selected = model or self.configured_model()
        if "/" not in selected:
            selected = f"opencode/{selected}"
        return selected, effort

    def configured_model(self) -> str:
        try:
            output = subprocess.run(
                [self.binary, "debug", "config"],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            ).stdout
            model = json.loads(output).get("model")
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError) as error:
            raise AOPError(f"could not read OpenCode's configuration: {error}") from error
        if not isinstance(model, str) or not model:
            raise AOPError("OpenCode has no configured default model; pass --model")
        return model

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        if request.no_web:
            environment["OPENCODE_PERMISSION"] = json.dumps({"*": "deny"})
        command = _provider_command(
            self._command(request, worktree), request, worktree, environment
        )
        started_at = _now()
        capture = _capture_process(
            command,
            cwd=worktree.path,
            environment=environment,
            prompt=prompt_transport.stdin_prompt(self.provider, request.prompt),
            timeout_seconds=request.timeout_seconds,
            is_response=self._is_response,
            live_dir=run_dir,
            stop_when=_OpenCodeStall(self.STALL_GRACE_SECONDS),
        )
        parsed = self._parse(capture.stdout, request.model)
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "OpenCode", "session", request.session_id, reported_session_id
        )

        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.stopped_reason is not None:
            error = capture.stopped_reason
        elif capture.exit_code:
            error = (
                _opencode_stderr_error(capture.stderr)
                or parsed["error"]
                or f"OpenCode exited with status {capture.exit_code}"
            )
        elif resume_error:
            error = resume_error
        elif parsed["finish_reason"] == "length":
            error = OPENCODE_OUTPUT_LIMIT_ERROR
        elif not parsed["has_finish"]:
            error = (
                parsed["error"] or "OpenCode did not emit a terminal step_finish event"
            )
        elif reported_session_id is None:
            error = "OpenCode result did not report a session ID"
        elif final_message is None:
            error = "OpenCode did not emit a final response"
        else:
            error = None
        billing = self._billing_provenance(request.model, environment)
        usage = parsed["usage"]
        reported_cost = (
            parsed["reported_cost"]
            if billing.route in {"metered-api", "provider-credits"}
            else None
        )
        finished_at = _now()
        calculated_cost = self._calculated_cost(
            request.model, usage, parsed["requests"], started_at, finished_at
        )
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=usage,
            usage_observed=parsed["usage_observed"],
            calculated_cost=calculated_cost,
            provider_reported_cost=reported_cost,
        )

        return _build_run_result(
            request,
            capture,
            model=request.model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=billing,
            provider_duration_seconds=parsed["duration_seconds"],
            provider_status=parsed["status"],
            provider_error=parsed["error"],
        )

    @staticmethod
    def _billing_provenance(
        model: str | None,
        environment: dict[str, str],
    ) -> BillingProvenance:
        provider = model.partition("/")[0] if model else ""
        route = "unknown"
        credential_source = None
        detected_by = None
        if provider == "opencode":
            route = "provider-credits"
            credential_source = "opencode-api-key"
            detected_by = "OpenCode model provider"
        elif provider in {"ollama", "lmstudio"}:
            route = "local"
            credential_source = provider
            detected_by = "OpenCode model provider"
        else:
            source_data = _opencode_source_data(environment)
            auth_path = source_data / "auth.json" if source_data else None
            try:
                auth = json.loads(auth_path.read_text()) if auth_path else None
            except (OSError, json.JSONDecodeError):
                auth = None
            entry = auth.get(provider) if isinstance(auth, dict) else None
            auth_type = entry.get("type") if isinstance(entry, dict) else None
            if auth_type == "oauth" and provider in {"openai", "xai"}:
                route = "subscription"
                credential_source = f"{provider}-oauth"
                detected_by = "OpenCode authentication metadata"
            elif auth_type in {"api", "api-key"}:
                route = "metered-api"
                credential_source = f"{provider}-api-key"
                detected_by = "OpenCode authentication metadata"
        return BillingProvenance(
            route=route,
            credential_source=credential_source,
            detected_by=detected_by,
        )

    @staticmethod
    def _calculated_cost(
        model: str | None,
        usage: TokenUsage,
        requests: list[tuple[TokenUsage, str | None]],
        started_at: str,
        finished_at: str,
    ) -> CalculatedCost | None:
        provider = model.partition("/")[0] if model else ""
        if provider in {"ollama", "lmstudio"}:
            return None
        return estimate_api_cost(
            model,
            usage,
            provider=None,
            started_at=started_at,
            finished_at=finished_at,
            requests=requests,
        )

    def _command(self, request: RunRequest, worktree: Worktree) -> list[str]:
        command = [
            self.binary,
            "run",
            "--format",
            "json",
            # Provider errors reach only OpenCode's log; this sends it to stderr.
            "--print-logs",
            "--log-level",
            "WARN",
            "--auto",
            "--dir",
            os.fspath(worktree.path),
        ]
        if request.no_web:
            command.append("--pure")
        if request.model:
            command.extend(["--model", request.model])
        if request.effort:
            command.extend(["--variant", request.effort])
        if request.session_id:
            command.extend(["--session", request.session_id])
        return command

    @staticmethod
    def _is_response(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not isinstance(event, dict) or event.get("type") != "text":
            return False
        part = event.get("part")
        return isinstance(part, dict) and bool(part.get("text"))

    @staticmethod
    def _parse(output: str, model: str | None) -> dict[str, object]:
        session_id = None
        final_message = None
        current_message_parts: list[str] = []
        error = None
        status = None
        has_finish = False
        finish_reason = None
        usage_observed = False
        requests = []
        cost_usd = 0.0
        has_reported_cost = False
        first_timestamp = None
        last_timestamp = None

        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            event_session_id = event.get("sessionID")
            if isinstance(event_session_id, str) and event_session_id:
                session_id = event_session_id
            timestamp = event.get("timestamp")
            if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
                first_timestamp = (
                    float(timestamp)
                    if first_timestamp is None
                    else min(first_timestamp, float(timestamp))
                )
                last_timestamp = (
                    float(timestamp)
                    if last_timestamp is None
                    else max(last_timestamp, float(timestamp))
                )
            event_type = event.get("type")
            part = event.get("part")
            if event_type == "step_start":
                current_message_parts = []
            elif event_type == "text" and isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str) and text:
                    current_message_parts.append(text)
            elif event_type == "error":
                status = "error"
                error = OpenCodeAdapter._error_message(event.get("error"))
            elif event_type == "step_finish" and isinstance(part, dict):
                has_finish = True
                finish_reason = part.get("reason")
                final_message = "".join(current_message_parts) or None
                tokens = part.get("tokens")
                if isinstance(tokens, dict):
                    usage_observed = True
                    cache = tokens.get("cache")
                    cache = cache if isinstance(cache, dict) else {}
                    step_usage = TokenUsage.from_disjoint(
                        uncached_input_tokens=tokens.get("input"),
                        cached_input_tokens=cache.get("read"),
                        cache_write_input_tokens=cache.get("write"),
                        output_tokens=tokens.get("output"),
                        reasoning_output_tokens=tokens.get("reasoning"),
                        reasoning_in_output=False,
                    )
                    finished = (
                        datetime.fromtimestamp(timestamp / 1000, UTC).isoformat()
                        if isinstance(timestamp, (int, float))
                        and not isinstance(timestamp, bool)
                        else None
                    )
                    requests.append((step_usage, finished))
                amount = nonnegative_float(part.get("cost"))
                if amount is not None:
                    cost_usd += amount
                    has_reported_cost = True

        usage = sum_usage(step_usage for step_usage, _ in requests)
        reported_cost = None
        if has_finish and has_reported_cost:
            reported_cost = ProviderReportedCost(
                amount_usd=round(cost_usd, 8),
                currency="USD",
                source="OpenCode step_finish events",
            )
        duration_seconds = None
        if first_timestamp is not None and last_timestamp is not None:
            duration_seconds = round((last_timestamp - first_timestamp) / 1000, 6)
        return {
            "session_id": session_id,
            "final_message": final_message,
            "error": error,
            "status": status,
            "has_finish": has_finish,
            "finish_reason": finish_reason,
            "usage": usage,
            "requests": requests,
            "reported_cost": reported_cost,
            "duration_seconds": duration_seconds,
            "usage_observed": usage_observed,
        }

    @staticmethod
    def _error_message(value: object) -> str:
        if isinstance(value, str) and value:
            return value
        if isinstance(value, dict):
            data = value.get("data")
            for candidate in (
                value.get("message"),
                data.get("message") if isinstance(data, dict) else None,
                value.get("name"),
            ):
                if isinstance(candidate, str) and candidate:
                    return candidate
            return json.dumps(value, sort_keys=True)
        return "OpenCode turn failed"


class AgyAdapter:
    provider = "agy"
    modes = frozenset({"agent"})
    EFFORTS = {"low", "medium", "high"}

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_AGY_BIN", "agy")

    def validate_installation(self) -> None:
        require_supported_agy(self.binary)

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None and effort not in self.EFFORTS:
            raise AOPError(
                f"agy effort must be one of: {', '.join(sorted(self.EFFORTS))}"
            )
        return model, effort

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        gemini_dir = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "agy" / "gemini"
        command = _provider_command(
            self._command(request, gemini_dir), request, worktree, environment
        )
        started_at = _now()
        capture = _capture_process(
            command,
            cwd=worktree.path,
            environment=environment,
            prompt=prompt_transport.stdin_prompt(self.provider, request.prompt),
            timeout_seconds=request.timeout_seconds,
            is_response=self._is_response,
            live_dir=run_dir,
        )
        parsed = self._parse(capture.stdout)
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "agy", "conversation", request.session_id, reported_session_id
        )
        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.exit_code:
            error = (
                capture.stderr.strip() or f"agy exited with status {capture.exit_code}"
            )
        elif not parsed["has_result"]:
            error = "agy did not emit a terminal result"
        elif resume_error:
            error = resume_error
        elif reported_session_id is None:
            error = "agy result did not report a conversation ID"
        elif final_message is None:
            error = "agy terminal result did not include a response"
        else:
            error = None
        model = parsed["model"] or request.model
        usage = parsed["usage"]
        finished_at = _now()
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=usage,
            usage_observed=parsed["usage_observed"],
            calculated_cost=estimate_api_cost(
                model,
                usage,
                provider="google",
                started_at=started_at,
                finished_at=finished_at,
            ),
        )
        return _build_run_result(
            request,
            capture,
            model=model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=self._billing_provenance(gemini_dir, environment),
            provider_duration_seconds=parsed["duration_seconds"],
            provider_status=parsed["status"],
            provider_error=parsed["error"],
        )

    @staticmethod
    def _billing_provenance(
        gemini_dir: Path, environment: dict[str, str]
    ) -> BillingProvenance:
        if _agy_model_provider(gemini_dir) == "gemini":
            return BillingProvenance(
                route="metered-api",
                credential_source=(
                    "gemini-api-key" if environment.get("GEMINI_API_KEY") else None
                ),
                detected_by="Agy private settings and environment",
            )
        return BillingProvenance(
            route="subscription",
            credential_source="google-oauth",
            detected_by="Antigravity authenticated profile",
        )

    def _command(self, request: RunRequest, gemini_dir: Path) -> list[str]:
        command = [
            self.binary,
            "--gemini_dir",
            os.fspath(gemini_dir),
            "--mode",
            "accept-edits",
            "--dangerously-skip-permissions",
            "--output-format",
            "stream-json",
            "--print-timeout",
            "24h",
        ]
        if request.session_id:
            command.extend(["--conversation", request.session_id])
        else:
            if request.model:
                command.extend(["--model", request.model])
            if request.effort:
                command.extend(["--effort", request.effort])
        command.extend(["-p", request.prompt])
        return command

    @staticmethod
    def _is_response(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not isinstance(event, dict):
            return False
        event_type = event.get("event")
        payload = event.get(event_type)
        if not isinstance(payload, dict):
            return False
        if event_type == "result":
            return bool(payload.get("response"))
        return (
            event_type == "step_update"
            and payload.get("step_type") == "agent_response"
            and bool(payload.get("text_delta"))
        )

    @staticmethod
    def _parse(output: str) -> dict[str, object]:
        result_session_id = None
        model = None
        final_message = None
        error = None
        status = None
        duration_seconds = None
        usage, usage_observed = _agy_invocation_usage(output)
        has_result = False
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            event_type = event.get("event")
            payload = event.get(event_type)
            if not isinstance(payload, dict):
                continue
            if event_type == "init" and isinstance(payload.get("model"), str):
                model = payload["model"]
            if event_type != "result":
                continue
            has_result = True
            conversation_id = payload.get("conversation_id")
            if isinstance(conversation_id, str) and conversation_id:
                result_session_id = conversation_id
            response = payload.get("response")
            final_message = response if isinstance(response, str) else None
            status = payload.get("status")
            if status != "SUCCESS":
                detail = payload.get("error")
                error = (
                    detail
                    if isinstance(detail, str) and detail
                    else f"agy ended with status {status or 'unknown'}"
                )
            duration = payload.get("duration_seconds")
            if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                duration_seconds = round(float(duration), 6)
            # The result's usage is the conversation's running total, which
            # includes earlier invocations; usage comes from this run's steps.
            usage_observed = usage_observed or isinstance(payload.get("usage"), dict)
        return {
            "session_id": result_session_id,
            "model": model,
            "final_message": final_message,
            "error": error,
            "status": status if isinstance(status, str) else None,
            "duration_seconds": duration_seconds,
            "usage": usage,
            "has_result": has_result,
            "usage_observed": usage_observed,
        }


def _agy_invocation_usage(output: str) -> tuple[TokenUsage, bool]:
    """Sum the usage Agy reports on each step of this invocation."""
    steps: list[TokenUsage] = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        step = event.get("step_update") if isinstance(event, dict) else None
        raw = step.get("usage") if isinstance(step, dict) else None
        if not isinstance(raw, dict):
            continue
        steps.append(
            TokenUsage.from_disjoint(
                uncached_input_tokens=raw.get("input_tokens"),
                cached_input_tokens=raw.get("cache_read_tokens"),
                output_tokens=raw.get("output_tokens"),
                reasoning_output_tokens=raw.get("thinking_tokens"),
            )
        )
    return sum_usage(steps), bool(steps)


@dataclass(frozen=True)
class _HermesSession:
    model: str | None
    billing_provider: str | None
    final_message: str | None
    last_assistant_id: str | None
    usage: TokenUsage
    cost_usd: float | None
    cost_estimated: bool
    cost_source: str
    pricing_version: str


class HermesAdapter:
    provider = "hermes"
    modes = frozenset({"agent", "participant"})
    EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"}

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_HERMES_BIN", "hermes")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None and effort not in self.EFFORTS:
            raise AOPError(
                f"Hermes effort must be one of: {', '.join(sorted(self.EFFORTS))}"
            )
        # Without --model, Hermes uses its configured default and its session
        # export records the model it ran.
        return model, effort

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        with _hermes_runtime_environment(environment) as runtime_environment:
            return self._execute(request, worktree, run_dir, runtime_environment)

    def _execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        before = self._session(request.session_id, request, worktree, environment)
        command = _provider_command(
            self._command(request), request, worktree, environment
        )
        started_at = _now()
        capture = _capture_process(
            command,
            cwd=worktree.path,
            environment=environment,
            prompt=None,
            timeout_seconds=request.timeout_seconds,
            is_response=lambda line: bool(line.strip()),
            live_dir=run_dir,
        )
        reported_session_id = self._session_id(capture.stderr)
        session_id = reported_session_id or request.session_id
        after = self._session(session_id, request, worktree, environment)
        final_message = self._final_message(before, after)
        _write_run_logs(run_dir, capture, final_message)
        baseline = before if request.session_id == session_id else None
        usage = self._usage_delta(baseline, after)
        finished_at = _now()
        calculated_cost, reported_cost = self._cost_delta(
            baseline,
            after,
            request.model,
            usage,
            started_at=started_at,
            finished_at=finished_at,
        )
        billing = self._billing_provenance(after)
        if billing.route not in {"metered-api", "provider-credits"}:
            reported_cost = None
        usage_observed = after is not None and (
            baseline is None or after.usage != baseline.usage
        )
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=usage,
            usage_observed=usage_observed,
            calculated_cost=calculated_cost,
            provider_reported_cost=reported_cost,
        )

        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif capture.exit_code:
            error = self._exit_error(capture.stdout, capture.stderr, capture.exit_code)
        elif session_id is None:
            error = "Hermes did not report a session ID"
        elif final_message is None:
            error = "Hermes did not emit a final response"
        else:
            error = None
        return _build_run_result(
            request,
            capture,
            model=(after.model if after else None) or request.model,
            session_id=session_id,
            command=command,
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=billing,
        )

    @staticmethod
    def _billing_provenance(session: _HermesSession | None) -> BillingProvenance:
        provider = session.billing_provider if session else None
        routes = {
            "nous": ("subscription", "nous-oauth"),
            "xai-oauth": ("subscription", "xai-oauth"),
            "openai-codex": ("subscription", "chatgpt-oauth"),
            "copilot": ("subscription", "github-copilot"),
            "copilot-acp": ("subscription", "github-copilot"),
            "ollama": ("local", "ollama"),
            "vllm": ("local", "vllm"),
            "openai": ("metered-api", "openai-api-key"),
            "xai": ("metered-api", "xai-api-key"),
            "openrouter": ("metered-api", "openrouter-api-key"),
        }
        route, credential_source = routes.get(provider, ("unknown", None))
        return BillingProvenance(
            route=route,
            credential_source=credential_source,
            detected_by="Hermes session billing provider" if provider else None,
        )

    def _command(self, request: RunRequest) -> list[str]:
        command = [self.binary, "chat", "-Q"]
        if request.mode == "participant":
            command.extend(
                [
                    "--safe-mode",
                    "--toolsets",
                    "__aop_no_tools__",
                    "--max-turns",
                    "1",
                ]
            )
        elif request.no_web:
            command.extend(["--safe-mode", "--toolsets", "file,todo", "--yolo"])
        else:
            command.extend(["--yolo", "--accept-hooks"])
        command.extend(["--source", "tool"])
        if request.session_id:
            command.extend(["--resume", request.session_id, "--no-restore-cwd"])
        if request.inference_provider:
            command.extend(["--provider", request.inference_provider])
        if request.model:
            command.extend(["--model", request.model])
        if request.effort:
            command.extend(["--reasoning", request.effort])
        command.extend(["-q", request.prompt])
        return command

    def _session(
        self,
        session_id: str | None,
        request: RunRequest,
        worktree: Worktree,
        environment: dict[str, str],
    ) -> _HermesSession | None:
        if session_id is None:
            return None
        try:
            command = _provider_command(
                [
                    self.binary,
                    "sessions",
                    "export",
                    "-",
                    "--format",
                    "jsonl",
                    "--session-id",
                    session_id,
                ],
                request,
                worktree,
                environment,
                transport_prompt=False,
            )
            exported = subprocess.run(
                command,
                cwd=worktree.path,
                env=environment,
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return None
        if exported.returncode:
            return None
        try:
            raw = json.loads(exported.stdout)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, dict) or raw.get("id") != session_id:
            return None

        actual_cost = nonnegative_float(raw.get("actual_cost_usd"))
        estimated_cost = nonnegative_float(raw.get("estimated_cost_usd"))
        source = raw.get("cost_source")
        billing_provider = raw.get("billing_provider")
        version = raw.get("pricing_version")
        model = raw.get("model")
        final_message = None
        last_assistant_id = None
        messages = raw.get("messages")
        if isinstance(messages, list):
            for message in reversed(messages):
                if not isinstance(message, dict) or message.get("role") != "assistant":
                    continue
                content = message.get("content")
                if isinstance(content, str) and content.strip():
                    final_message = content.rstrip()
                    # Hermes 0.22 numbers messages with integers, earlier
                    # versions with strings.
                    message_id = message.get("id")
                    last_assistant_id = (
                        str(message_id)
                        if isinstance(message_id, (str, int))
                        and not isinstance(message_id, bool)
                        else None
                    )
                    break
        return _HermesSession(
            model=model if isinstance(model, str) else None,
            billing_provider=(
                billing_provider if isinstance(billing_provider, str) else None
            ),
            final_message=final_message,
            last_assistant_id=last_assistant_id,
            usage=TokenUsage.from_disjoint(
                uncached_input_tokens=raw.get("input_tokens"),
                cached_input_tokens=raw.get("cache_read_tokens"),
                cache_write_input_tokens=raw.get("cache_write_tokens"),
                output_tokens=raw.get("output_tokens"),
                reasoning_output_tokens=raw.get("reasoning_tokens"),
                reasoning_in_output=False,
            ),
            cost_usd=actual_cost if actual_cost is not None else estimated_cost,
            cost_estimated=actual_cost is None,
            cost_source=source if isinstance(source, str) else "session_accounting",
            pricing_version=(
                version if isinstance(version, str) else "hermes-cli-reported"
            ),
        )

    @staticmethod
    def _final_message(
        before: _HermesSession | None,
        after: _HermesSession | None,
    ) -> str | None:
        if after is None or after.final_message is None:
            return None
        if before is None:
            return after.final_message
        if before.last_assistant_id and after.last_assistant_id:
            is_new = before.last_assistant_id != after.last_assistant_id
        else:
            is_new = before.final_message != after.final_message
        return after.final_message if is_new else None

    @staticmethod
    def _session_id(stderr: str) -> str | None:
        for line in reversed(stderr.splitlines()):
            key, separator, value = line.strip().partition(":")
            if separator and key == "session_id" and value.strip():
                return value.strip()
        return None

    @staticmethod
    def _exit_error(stdout: str, stderr: str, exit_code: int) -> str:
        provider_error_prefixes = (
            "API call failed",
            "Authentication failed",
            "Error:",
            "No access token",
            "✗",
        )
        for line in reversed(stdout.splitlines()):
            detail = line.strip()
            if detail.startswith(provider_error_prefixes):
                return detail
        detail = "\n".join(
            line
            for line in stderr.splitlines()
            if line.strip()
            and not line.strip().startswith(("session_id:", "↻ Resumed session "))
        ).strip()
        return detail or f"Hermes exited with status {exit_code}"

    @staticmethod
    def _usage_delta(
        before: _HermesSession | None, after: _HermesSession | None
    ) -> TokenUsage:
        if after is None:
            return TokenUsage()
        previous = before.usage if before else TokenUsage()
        return TokenUsage(
            input_tokens=max(after.usage.input_tokens - previous.input_tokens, 0),
            cached_input_tokens=max(
                after.usage.cached_input_tokens - previous.cached_input_tokens, 0
            ),
            cache_write_input_tokens=max(
                after.usage.cache_write_input_tokens
                - previous.cache_write_input_tokens,
                0,
            ),
            output_tokens=max(after.usage.output_tokens - previous.output_tokens, 0),
            reasoning_output_tokens=max(
                after.usage.reasoning_output_tokens - previous.reasoning_output_tokens,
                0,
            ),
        )

    @staticmethod
    def _cost_delta(
        before: _HermesSession | None,
        after: _HermesSession | None,
        requested_model: str | None,
        usage: TokenUsage,
        *,
        started_at: str,
        finished_at: str,
    ) -> tuple[CalculatedCost | None, ProviderReportedCost | None]:
        if after is None:
            return None, None
        model = after.model or requested_model or "hermes"
        provider = HermesAdapter._catalog_provider(after.billing_provider)
        if after.cost_source == "none":
            if provider is None or usage.total_tokens == 0:
                return None, None
            return (
                estimate_api_cost(
                    model,
                    usage,
                    provider=provider,
                    started_at=started_at,
                    finished_at=finished_at,
                ),
                None,
            )
        if after.cost_usd is None:
            return None, None
        previous = before.cost_usd if before and before.cost_usd is not None else 0.0
        amount = max(after.cost_usd - previous, 0.0)
        source = f"Hermes CLI session accounting ({after.cost_source})"
        if after.cost_estimated:
            return (
                CalculatedCost(
                    amount_usd=round(amount, 8),
                    currency="USD",
                    model=model,
                    priced_as=model,
                    pricing_version=after.pricing_version,
                    pricing_source=source,
                    long_context_pricing=False,
                ),
                None,
            )
        calculated = (
            estimate_api_cost(
                model,
                usage,
                provider=provider,
                started_at=started_at,
                finished_at=finished_at,
            )
            if provider is not None
            else None
        )
        return calculated, ProviderReportedCost(
            amount_usd=round(amount, 8),
            currency="USD",
            source=source,
        )

    @staticmethod
    def _catalog_provider(provider: str | None) -> str | None:
        return {
            "anthropic": "anthropic",
            "gemini": "google",
            "google": "google",
            "openai": "openai",
            "openai-codex": "openai",
            "xai": "xai",
            "xai-oauth": "xai",
        }.get(provider or "")


class DeepSeekHarnessAdapter:
    provider = "dsh"
    modes = frozenset({"agent"})
    DEFAULT_MODEL = "deepseek-flash"
    EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}

    def __init__(self, binary: str | None = None):
        self.binary = binary or os.environ.get("AOP_DSH_BIN", "dsh")

    def normalize_options(
        self, model: str | None, effort: str | None
    ) -> tuple[str | None, str | None]:
        if effort is not None and effort not in self.EFFORTS:
            raise AOPError(
                "dsh effort must be one of: " + ", ".join(sorted(self.EFFORTS))
            )
        return model or self.DEFAULT_MODEL, effort

    def execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        run_dir: Path,
        environment: dict[str, str],
    ) -> RunResult:
        executable = shutil.which(self.binary)
        if (
            request.profile == "host"
            and executable
            and Path(executable).resolve().suffix == ".js"
        ):
            node = shutil.which("node", path=environment.get("PATH"))
            if node is None:
                raise AOPError("dsh requires Node.js on PATH")
            version = subprocess.run(
                [node, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            ).stdout.strip()
            match = re.fullmatch(r"v(\d+)\.(\d+)\.(\d+)", version)
            if not match or not (
                int(match[1]) >= 24 or (int(match[1]) == 22 and int(match[2]) >= 19)
            ):
                raise AOPError(
                    f"dsh requires Node.js 22.19+ (22.x) or 24+; PATH selects {node} ({version}). "
                    "Select a supported Node.js before using the host profile."
                )
        if request.inference_provider in {
            None,
            "deepseek-official",
        } and request.effort not in {None, "none", "low", "high", "max"}:
            raise AOPError("DeepSeek effort must be one of: none, low, high, max")
        patch = _prepare_dsh_environment(request, environment)
        request.effective_policy["dsh"] = {
            "harness_sandbox": "danger-full-access",
            "approval_policy": "never",
            "filesystem_enforcement": "host" if request.profile == "host" else "aop",
            "plugin_package_inventory": False,
        }
        _atomic_write(
            run_dir / "request.json", json.dumps(request.to_dict(), indent=2) + "\n"
        )

        command = _provider_command(
            [
                self.binary,
                "--profile",
                "headless",
                "--patch",
                os.fspath(patch),
                "AOP task",
            ],
            request,
            worktree,
            environment,
        )
        started_at = _now()
        capture = _capture_process(
            command,
            cwd=worktree.path,
            environment=environment,
            prompt=None,
            timeout_seconds=request.timeout_seconds,
            is_response=self._is_response,
            live_dir=run_dir,
        )
        parsed = self._parse(capture.stdout)
        final_message = parsed["final_message"]
        _write_run_logs(run_dir, capture, final_message)
        reported_session_id = parsed["session_id"]
        session_id, resume_error = _check_resumed_session(
            "dsh", "session", request.session_id, reported_session_id
        )
        if capture.timed_out:
            error = f"timed out after {request.timeout_seconds:g} seconds"
        elif resume_error:
            error = resume_error
        elif capture.exit_code:
            error = (
                capture.stderr.strip()
                or parsed["error"]
                or f"dsh exited with status {capture.exit_code}"
            )
        elif reported_session_id is None:
            error = "dsh did not report a session ID"
        elif not parsed["completed"]:
            error = "dsh did not emit a terminal completed result"
        elif final_message is None:
            error = "dsh did not emit a final response"
        else:
            error = None
        model = parsed["model"] or request.model
        usage = parsed["usage"]
        finished_at = _now()
        accounting = _finalize_accounting(
            timed_out=capture.timed_out,
            usage=usage,
            usage_observed=parsed["usage_observed"],
            calculated_cost=(
                self._estimate_cost(request, model, usage, started_at, finished_at)
                if parsed["usage_observed"]
                else None
            ),
            require_observed=True,
        )
        return _build_run_result(
            request,
            capture,
            model=model,
            session_id=session_id,
            command=command,
            secret_names={environment.get("AOP_DSH_CREDENTIAL_REF", "")},
            started_at=started_at,
            finished_at=finished_at,
            error=error,
            final_message=final_message,
            accounting=accounting,
            billing=BillingProvenance(
                route="metered-api",
                credential_source=(
                    environment["AOP_DSH_CREDENTIAL_REF"].lower().replace("_", "-")
                    if "AOP_DSH_CREDENTIAL_REF" in environment
                    else "provider-native"
                ),
                detected_by="DeepSeek Harness provider contract",
            ),
            provider_error=parsed["error"],
        )

    @staticmethod
    def pricing_provider(inference_provider: str | None) -> str | None:
        return {
            "deepseek-official": "deepseek",
            "anthropic": "anthropic",
            "google": "google",
            "gemini": "google",
            "openai": "openai",
            "xai": "xai",
        }.get(inference_provider or "deepseek-official")

    @staticmethod
    def _estimate_cost(
        request: RunRequest,
        model: str | None,
        usage: TokenUsage,
        started_at: str,
        finished_at: str,
    ) -> CalculatedCost | None:
        catalog_provider = DeepSeekHarnessAdapter.pricing_provider(
            request.inference_provider
        )
        if catalog_provider is None:
            return None
        return estimate_api_cost(
            model,
            usage,
            provider=catalog_provider,
            started_at=started_at,
            finished_at=finished_at,
        )

    @staticmethod
    def _is_response(line: str) -> bool:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        return isinstance(event, dict) and event.get("type") == "aop.dsh.result"

    @staticmethod
    def _parse(output: str) -> dict[str, object]:
        result: dict[str, object] | None = None
        for line in output.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("type") == "aop.dsh.result":
                result = event
        if result is None:
            return {
                "session_id": None,
                "model": None,
                "final_message": None,
                "usage": TokenUsage(),
                "usage_observed": False,
                "completed": False,
                "error": None,
            }
        raw_usage = result.get("usage")
        usage_observed = isinstance(raw_usage, dict) and bool(raw_usage)
        raw_usage = raw_usage if isinstance(raw_usage, dict) else {}
        usage = TokenUsage.from_disjoint(
            uncached_input_tokens=raw_usage.get("input_tokens"),
            cached_input_tokens=raw_usage.get("cached_input_tokens"),
            cache_write_input_tokens=raw_usage.get("cache_write_input_tokens"),
            output_tokens=raw_usage.get("output_tokens"),
            reasoning_output_tokens=raw_usage.get("reasoning_output_tokens"),
        )
        return {
            "session_id": (
                result.get("session_id")
                if isinstance(result.get("session_id"), str)
                else None
            ),
            "model": result.get("model")
            if isinstance(result.get("model"), str)
            else None,
            "final_message": (
                result.get("final_message")
                if isinstance(result.get("final_message"), str)
                else None
            ),
            "usage": usage,
            "usage_observed": usage_observed,
            "completed": result.get("completed") is True,
            "error": result.get("error")
            if isinstance(result.get("error"), str)
            else None,
        }


def _provider_command(
    command: list[str],
    request: RunRequest,
    worktree: Worktree,
    environment: dict[str, str],
    *,
    transport_prompt: bool = True,
) -> list[str]:
    if transport_prompt:
        if request.provider == "cursor":
            command = command[:-2]  # native stdin, no positional prompt
        elif request.provider == "agy":
            command = [*command[:-2], "--input-format", "stream-json", "-p", ""]
        elif request.provider in {"devin", "dsh", "hermes"}:
            path = prompt_transport.stage_prompt(
                Path(environment["AOP_SCRATCH_DIR"]), request.run_id, request.prompt
            )
            if request.provider == "devin":
                command = [*command[:-2], "-p", "--prompt-file", os.fspath(path)]
            elif request.provider == "dsh":
                command[-1] = os.fspath(path)
            else:
                flag = "-q"
                command[command.index(flag) + 1] = os.fspath(path)
    if request.profile == "host":
        return (
            _prompt_runtime_command(command, request, environment)
            if transport_prompt
            else command
        )
    root = Path(environment["AOP_ROOT"])
    cache = Path(environment["AOP_CACHE_DIR"])
    provider_state = Path(environment["AOP_PROVIDER_STATE_DIR"])
    bwrap = os.environ.get("AOP_BWRAP_BIN", "bwrap")
    scratch = Path(environment["AOP_SCRATCH_DIR"])
    output = Path(environment["AOP_OUTPUT_DIR"])
    input_root = Path(environment["AOP_INPUT_DIR"])
    # /tmp lasts as long as the task's scratch directory: agents build and
    # test there and expect the files on resume.
    tmp = Path(environment["AOP_TMP_DIR"])
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    wrapped = _isolated_root_command(bwrap, tmp)
    if request.profile in {"edit", "review"}:
        wrapped.extend(["--ro-bind", os.fspath(root), "/repository"])
        if (root / ".aop").is_dir():
            wrapped.extend(["--tmpfs", "/repository/.aop"])
        git_directory = root / ".git"
        _add_guest_parent_directories(wrapped, git_directory)
        wrapped.extend(
            ["--ro-bind", os.fspath(git_directory), os.fspath(git_directory)]
        )
    if request.profile == "edit":
        wrapped.extend(["--bind", os.fspath(worktree.path), "/workspace"])
        git_marker = worktree.path / ".git"
        if git_marker.exists():
            wrapped.extend(["--ro-bind", os.fspath(git_marker), "/workspace/.git"])
        common_git_directory = _git_common_directory(worktree.path)
        wrapped.extend(["--ro-bind", os.fspath(common_git_directory), "/git"])
    elif request.profile == "review" or not request.writable_workspace:
        wrapped.extend(["--ro-bind", os.fspath(worktree.path), "/workspace"])
    else:
        wrapped.extend(["--bind", os.fspath(worktree.path), "/workspace"])
    wrapped.extend(
        [
            "--bind",
            os.fspath(scratch),
            "/scratch",
            "--bind",
            os.fspath(cache),
            "/cache",
            "--bind",
            os.fspath(output),
            "/output",
            "--ro-bind",
            os.fspath(input_root),
            "/inputs",
        ]
    )
    if request.provider in {
        "agy",
        "claude",
        "codex",
        "cursor",
        "devin",
        "dsh",
        "grok",
        "hermes",
        "muse",
        "opencode",
        "zcode",
    }:
        wrapped.extend(["--bind", os.fspath(provider_state), "/state"])
    if request.provider == "cursor":
        source_home = _cursor_source_home(environment)
        source_auth = _cursor_source_auth(environment)
        isolated_state = provider_state / "cursor"
        _prepare_cursor_state(
            source_home, source_auth, isolated_state, sealed=_sealed(environment)
        )
        cursor_cache = cache / "cursor"
        cursor_cache.mkdir(parents=True, exist_ok=True)
        environment["HOME"] = os.fspath(isolated_state / "home")
        environment["XDG_CONFIG_HOME"] = os.fspath(isolated_state / "config")
        environment["XDG_CACHE_HOME"] = os.fspath(cursor_cache)
    if request.provider == "hermes":
        isolated_home = Path(environment["HERMES_HOME"])
        if isolated_home != provider_state / _HERMES_TASK_HOME:
            raise AOPError("Hermes runtime home is outside its task-private state")
        environment["HERMES_REAL_HOME"] = os.fspath(isolated_home)
        tools = (provider_state / "hermes" / "tools").resolve()
        if tools.is_dir():
            # Hermes's managed Python, Node.js, ripgrep and ffmpeg.
            _add_guest_parent_directories(wrapped, tools)
            wrapped.extend(["--ro-bind", os.fspath(tools), os.fspath(tools)])
        store = (provider_state / "hermes" / "installs").resolve()
        if store.is_dir():
            # Hermes takes a lock and leases its dependency generation at every
            # start. A temporary overlay lets it, without writing the store.
            _add_guest_parent_directories(wrapped, store)
            wrapped.extend(
                ["--overlay-src", os.fspath(store), "--tmp-overlay", os.fspath(store)]
            )
    if request.provider == "opencode":
        source_config = _opencode_source_config(environment)
        source_data = _opencode_source_data(environment)
        isolated_state = provider_state / "opencode"
        _prepare_opencode_state(
            source_config,
            source_data,
            isolated_state,
            sealed=_sealed(environment),
        )
        opencode_cache = cache / "opencode"
        opencode_cache.mkdir(parents=True, exist_ok=True)
        environment["XDG_CONFIG_HOME"] = os.fspath(isolated_state / "config")
        environment["XDG_DATA_HOME"] = os.fspath(isolated_state / "data")
        environment["XDG_STATE_HOME"] = os.fspath(isolated_state / "state")
        environment["XDG_CACHE_HOME"] = os.fspath(cache)
        environment["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
    mappings = (
        (output, Path("/output")),
        (input_root, Path("/inputs")),
        (provider_state, Path("/state")),
        (cache, Path("/cache")),
        (scratch, Path("/scratch")),
        (worktree.path, Path("/workspace")),
        (root, Path("/repository")),
    )
    command = [_guest_path(argument, mappings) for argument in command]
    native_command = command.copy()
    command, runtime_mounts = _provider_runtime(command, provider=request.provider)
    if transport_prompt:
        command = _prompt_runtime_command(command, request, environment, native_command)
    for source, destination in runtime_mounts:
        _add_guest_parent_directories(wrapped, Path(destination))
        wrapped.extend(["--ro-bind", source, destination])
    for key, value in _guest_environment(environment, mappings).items():
        wrapped.extend(["--setenv", key, value])
    if "AOP_EGRESS_SOCKET" in environment:
        command = _egress_command(wrapped, command, environment)
    wrapped.extend(["--chdir", "/workspace", "--", *command])
    return wrapped


def _egress_command(
    wrapped: list[str], command: list[str], environment: dict[str, str]
) -> list[str]:
    """Give the sandbox only loopback, with egress through the AOP proxy."""
    python = Path("/usr/bin/python3")
    if not python.is_file():
        raise AOPError("sandboxed --no-web needs /usr/bin/python3 for its egress bridge")
    _add_guest_parent_directories(wrapped, Path(egress.GUEST_SOCKET))
    wrapped.extend(
        [
            "--unshare-net",
            "--bind",
            environment["AOP_EGRESS_SOCKET"],
            egress.GUEST_SOCKET,
            "--ro-bind",
            os.fspath(egress.BRIDGE_SOURCE),
            egress.GUEST_BRIDGE,
        ]
    )
    proxy = f"http://127.0.0.1:{egress.PROXY_PORT}"
    forwards = [item for item in environment["AOP_EGRESS_FORWARDS"].split(",") if item]
    no_proxy = ",".join(sorted({item.rpartition(":")[0] for item in forwards}))
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        wrapped.extend(["--setenv", name, proxy])
    for name in ("NO_PROXY", "no_proxy"):
        wrapped.extend(["--setenv", name, no_proxy])
    return [
        os.fspath(python),
        "-I",
        egress.GUEST_BRIDGE,
        egress.GUEST_SOCKET,
        str(egress.PROXY_PORT),
        *forwards,
        "--",
        *command,
    ]


def _socket_parent() -> str | None:
    """A short private directory, since Unix socket paths are limited to 108 bytes."""
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if runtime and os.path.isdir(runtime) and os.access(runtime, os.W_OK):
        return runtime
    return None


def _prompt_runtime_command(
    command: list[str],
    request: RunRequest,
    environment: dict[str, str],
    native_command: list[str] | None = None,
) -> list[str]:
    if prompt_transport.TRANSPORTS[request.provider] != "runtime-file":
        return command
    native = native_command or command
    executable = shutil.which(native[0])
    if executable is None:
        return command
    resolved = Path(executable).resolve()
    with resolved.open("rb") as handle:
        header = handle.readline(4096).decode(errors="replace").strip()
    if request.provider == "hermes" and request.profile == "host":
        runtime = _hermes_runtime(resolved, command[1:])
        if runtime is not None:
            command = runtime[0]
            environment.pop("PYTHONPATH", None)
            environment.pop("PYTHONHOME", None)
    if "python" in Path(command[0]).name:
        if "-c" in command:
            # python [options] -c CODE ARGS runs the loader, which runs CODE.
            split = command.index("-c")
            return [
                *command[:split],
                "-c",
                prompt_transport.PYTHON_ARGV_LOADER,
                *command[split:],
            ]
        return [command[0], "-c", prompt_transport.PYTHON_ARGV_LOADER, *command[1:]]
    if header.startswith("#!") and "python" in header:
        parts = header[2:].split()
        interpreter = parts[0]
        if Path(interpreter).name == "env":
            interpreter = (
                shutil.which(parts[1])
                if request.profile == "host"
                else f"/usr/bin/{parts[1]}"
            )
        if interpreter:
            return [interpreter, "-c", prompt_transport.PYTHON_ARGV_LOADER, *command]
    raise AOPError(
        f"{request.provider} prompt transport requires its native Python entrypoint"
    )


def _isolated_root_command(bwrap: str, tmp: Path) -> list[str]:
    """The sandbox's root: no host filesystem but the runtime allowlist, and
    `tmp` as /tmp, so files there outlive the process."""
    command = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--clearenv",
        "--cap-drop",
        "ALL",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--bind",
        os.fspath(tmp),
        "/tmp",
    ]
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64"):
        source = Path(path)
        if source.exists():
            command.extend(["--ro-bind", path, path])
    for path in (
        "/etc/alternatives",
        "/etc/ca-certificates",
        "/etc/crypto-policies",
        "/etc/hosts",
        # The dynamic linker finds libraries in folders registered under
        # /etc/ld.so.conf.d only through this cache.
        "/etc/ld.so.cache",
        "/etc/localtime",
        "/etc/nsswitch.conf",
        "/etc/pki",
        "/etc/resolv.conf",
        "/etc/ssl",
    ):
        source = Path(path)
        if source.exists():
            command.extend(["--ro-bind", path, path])
    return command


def _add_guest_parent_directories(command: list[str], path: Path) -> None:
    parents = list(path.parents)[:-1]
    for parent in reversed(parents):
        if parent != Path("/"):
            command.extend(["--dir", os.fspath(parent)])


def _provider_runtime(
    command: list[str], *, provider: str | None = None
) -> tuple[list[str], list[tuple[str, str]]]:
    executable = shutil.which(command[0])
    if executable is None:
        return command, []
    resolved = Path(executable).resolve()
    if resolved.is_relative_to(Path("/usr")) or resolved.is_relative_to(Path("/bin")):
        return command, []
    brew = Path("/home/linuxbrew/.linuxbrew")
    if resolved.is_relative_to(brew):
        command[0] = os.fspath(resolved)
        return command, [(os.fspath(brew), os.fspath(brew))]
    if provider == "hermes":
        hermes_runtime = _hermes_runtime(resolved, command[1:])
        if hermes_runtime is not None:
            return hermes_runtime
    if provider == "dsh":
        node_modules = next(
            (parent for parent in resolved.parents if parent.name == "node_modules"),
            None,
        )
        if node_modules is not None:
            command[0] = os.fspath(resolved)
            return command, [(os.fspath(node_modules), os.fspath(node_modules))]
    guest = Path("/runtime/provider")
    provider_guest = guest / resolved.name
    command[0] = os.fspath(provider_guest)
    if provider == "cursor":
        mounts = [(os.fspath(resolved.parent), os.fspath(guest))]
    else:
        mounts = [(os.fspath(resolved), os.fspath(provider_guest))]
    if provider == "zcode":
        for name in ("packages", ".node-bundle-meta.json"):
            sibling = resolved.parent / name
            if sibling.exists():
                mounts.append((os.fspath(sibling), os.fspath(guest / name)))
    try:
        with resolved.open("rb") as handle:
            first_line = handle.readline(4096).decode(errors="ignore").strip()
    except OSError:
        first_line = ""
    if first_line.startswith("#!"):
        interpreter_name = first_line[2:].split(maxsplit=1)[0]
        interpreter = Path(interpreter_name)
        if interpreter.is_absolute() and not interpreter.is_relative_to(Path("/usr")):
            resolved_interpreter = interpreter.resolve()
            runtime_root = resolved_interpreter.parent.parent
            interpreter_guest = Path("/runtime/interpreter")
            mounts.append((os.fspath(runtime_root), os.fspath(interpreter_guest)))
            command = [
                os.fspath(interpreter_guest / "bin" / resolved_interpreter.name),
                os.fspath(provider_guest),
                *command[1:],
            ]
    return command, mounts


def _hermes_launcher(path: Path) -> Path | None:
    """The Hermes launcher behind `path`, through one-line `exec` wrappers."""
    for _ in range(4):
        try:
            text = path.read_text()
        except (OSError, UnicodeDecodeError):
            return None
        if "--print-runtime-command" in text:
            return path
        match = re.fullmatch(r'#!/bin/(?:ba)?sh\n\s*exec\s+"?(/[^"\s]+)"?\s+"\$@"\s*', text)
        if match is None:
            return None
        path = Path(match.group(1)).resolve()
    return None


def _hermes_runtime(
    executable: Path, arguments: list[str]
) -> tuple[list[str], list[tuple[str, str]]] | None:
    """Hermes's own launch command and the read-only trees it runs from."""
    launcher = _hermes_launcher(executable)
    if launcher is None:
        return None
    try:
        reported = subprocess.run(
            [os.fspath(launcher), "--print-runtime-command", "--", *arguments],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        ).stdout
        command = json.loads(reported)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        raise AOPError(f"could not resolve the Hermes launch command: {error}") from error
    if not (
        isinstance(command, list)
        and len(command) >= 4
        and all(isinstance(part, str) for part in command)
        and "-c" in command
    ):
        raise AOPError("Hermes reported an unrecognized launch command")
    code = command[command.index("-c") + 1]
    root = re.search(r"sys\.path\.insert\(0, '([^']+)'\)", code)
    python = Path(command[0])
    if root is None or not python.is_absolute() or not Path(root.group(1)).is_dir():
        raise AOPError("Hermes reported a launch command without its installation")
    # Mount each tree at the path Hermes reported, which may run through a
    # symlink, from its resolved location.
    trees = {python.parent.parent, Path(root.group(1))}
    return command, sorted((os.fspath(tree.resolve()), os.fspath(tree)) for tree in trees)


def _guest_path(value: str, mappings: tuple[tuple[Path, Path], ...]) -> str:
    candidate = Path(value)
    if not candidate.is_absolute():
        return value
    for host, guest in mappings:
        try:
            relative = candidate.relative_to(host)
        except ValueError:
            continue
        return os.fspath(guest / relative)
    return value


def _guest_environment(
    environment: dict[str, str], mappings: tuple[tuple[Path, Path], ...]
) -> dict[str, str]:
    selected = _filtered_environment(environment)
    if "AOP_ZCODE_ALLOWED_AUTH_ENV" in environment:
        for name in _AUTH_ENV_NAMES:
            selected.pop(name, None)
        for name in filter(None, environment["AOP_ZCODE_ALLOWED_AUTH_ENV"].split(",")):
            if name in environment:
                selected[name] = environment[name]
        for name in ("ZCODE_MODEL", "ZCODE_MODEL_TELEMETRY_ENABLED", "ZCODE_BASE_URL"):
            if name in environment:
                selected[name] = environment[name]
    base_url_variable = environment.get("AOP_PROVIDER_BASE_URL_ENV")
    if base_url_variable is not None:
        selected[base_url_variable] = environment[base_url_variable]
    codex_credential_ref = environment.get("AOP_CODEX_CREDENTIAL_REF")
    if codex_credential_ref is not None:
        for name in _AUTH_ENV_NAMES:
            selected.pop(name, None)
        if codex_credential_ref in environment:
            selected[codex_credential_ref] = environment[codex_credential_ref]
    allowed_dsh_auth = environment.get("AOP_DSH_ALLOWED_AUTH_ENV")
    if allowed_dsh_auth is not None:
        allowed = set(allowed_dsh_auth.split(",")) if allowed_dsh_auth else set()
        for name in _DSH_AUTH_ENV_NAMES - allowed:
            selected.pop(name, None)
    credential_ref = environment.get("AOP_DSH_CREDENTIAL_REF")
    if credential_ref and credential_ref in environment:
        selected[credential_ref] = environment[credential_ref]
    for key in (
        "AOP_CACHE_DIR",
        "AOP_DSH_RESUME",
        "AOP_DSH_SESSION_ID",
        "AOP_PROVIDER_STATE_DIR",
        "AOP_SCRATCH_DIR",
        "AOP_INPUT_DIR",
        "AOP_OUTPUT_DIR",
        "ZCODE_STORAGE_DIR",
        "ZCODE_DATA_BASE_DIR",
        "ZCODE_SESSION_DB_PATH",
        "CODEX_HOME",
        "DSH_HOME",
        "GROK_HOME",
        "HERMES_HOME",
        "HERMES_REAL_HOME",
        "OPENCODE_PERMISSION",
        "AOP_INPUT_MANIFEST",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CACHE_HOME",
    ):
        if key in environment:
            selected[key] = _guest_path(environment[key], mappings)
    selected["HOME"] = _guest_path(
        environment.get(
            "HOME", os.fspath(Path(environment["AOP_PROVIDER_STATE_DIR"]) / "home")
        ),
        mappings,
    )
    selected["PWD"] = "/workspace"
    selected["PATH"] = "/home/linuxbrew/.linuxbrew/bin:/usr/local/bin:/usr/bin:/bin"
    selected.pop("OLDPWD", None)
    return selected


_DSH_AMBIENT_AUTH_ENV = {
    "amazon-bedrock": {
        "AWS_ACCESS_KEY_ID",
        "AWS_DEFAULT_REGION",
        "AWS_REGION",
        "AWS_ROLE_ARN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    },
    "anthropic": {"ANTHROPIC_API_KEY"},
    "deepseek": {"DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"},
    "gemini": {"GEMINI_API_KEY", "GOOGLE_API_KEY"},
    "google": {"GEMINI_API_KEY", "GOOGLE_API_KEY"},
    "openai": {"OPENAI_API_KEY", "OPENAI_BASE_URL"},
    "xai": {"XAI_API_KEY"},
}

_DSH_AUTH_ENV_NAMES = {
    "ANTHROPIC_API_KEY",
    "AWS_ACCESS_KEY_ID",
    "AWS_DEFAULT_REGION",
    "AWS_PROFILE",
    "AWS_REGION",
    "AWS_ROLE_ARN",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AZURE_OPENAI_API_KEY",
    "AZURE_OPENAI_ENDPOINT",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "XAI_API_KEY",
}

_AUTH_ENV_NAMES = _DSH_AUTH_ENV_NAMES | {
    "CURSOR_API_KEY",
    "DEVIN_API_KEY",
    "NOUS_API_KEY",
    "OPENCODE_API_KEY",
    "ZAI_API_KEY",
}


def _filtered_environment(environment: dict[str, str]) -> dict[str, str]:
    names = {
        "ANTHROPIC_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_DEFAULT_REGION",
        "AWS_PROFILE",
        "AWS_REGION",
        "AWS_ROLE_ARN",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_ENDPOINT",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CURSOR_API_KEY",
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_BASE_URL",
        "DEEPSEEK_SEARCH_BASE_URL",
        "DSH_TELEMETRY_DISABLED",
        "DEVIN_API_KEY",
        # Claude Code's prompt-caching switches, which a caller sets per run.
        "DISABLE_PROMPT_CACHING",
        "DISABLE_PROMPT_CACHING_FABLE",
        "DISABLE_PROMPT_CACHING_HAIKU",
        "DISABLE_PROMPT_CACHING_MYTHOS",
        "DISABLE_PROMPT_CACHING_OPUS",
        "DISABLE_PROMPT_CACHING_SONNET",
        "FORCE_PROMPT_CACHING_5M",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GROK_STORAGE_MODE",
        "HERMES_DISABLE_LAZY_INSTALLS",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "NOUS_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENCODE_API_KEY",
        "PATH",
        "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX",
        "SSL_CERT_DIR",
        "SSL_CERT_FILE",
        "TERM",
        "TZ",
        "NODE_USE_ENV_PROXY",
        "XAI_API_KEY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
    return {key: value for key, value in environment.items() if key in names}


def _recorded_command(
    command: list[str], *, secret_names: set[str] | None = None
) -> list[str]:
    recorded = list(command)
    exact_secret_names = {name.upper() for name in secret_names or set() if name}
    for index in range(len(recorded) - 2):
        if recorded[index] != "--setenv":
            continue
        name = recorded[index + 1].upper()
        if name in exact_secret_names or any(
            marker in name
            for marker in (
                "KEY",
                "TOKEN",
                "SECRET",
                "PASSWORD",
                "CREDENTIAL",
                "PROXY",
            )
        ):
            recorded[index + 2] = "<redacted>"
    return recorded


def _sealed(environment: dict[str, str]) -> bool:
    return environment.get("AOP_PROFILE") == "sealed"


def _git_common_directory(worktree: Path) -> Path:
    result = subprocess.run(
        (
            "git",
            "-C",
            os.fspath(worktree),
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        detail = (
            result.stderr.strip() or result.stdout.strip() or "git rev-parse failed"
        )
        raise AOPError(f"Could not resolve candidate Git metadata: {detail}")
    path = Path(result.stdout.strip())
    if not path.is_absolute() or path.is_symlink() or not path.is_dir():
        raise AOPError("Candidate Git common directory is invalid")
    return path.resolve(strict=True)


_AGY_SEED_DIRECTORIES = {"config"}
_AGY_NESTED_SEED_FILES = {
    "antigravity": {
        "browserAllowlist.txt",
        "mcp_config.json",
        "user_settings.pb",
    },
    "antigravity-cli": {
        "antigravity-oauth-token",
        "settings.json",
    },
}
_AGY_SEALED_SEED_FILES = {"google_accounts.json", "oauth_creds.json"}
_AGY_SEALED_NESTED_SEED_FILES = {
    "antigravity-cli": {"antigravity-oauth-token"},
}
_AGY_OAUTH_SEED_FILES = {"google_accounts.json", "oauth_creds.json"}
_AGY_OAUTH_NESTED_SEED_FILES = {
    ("antigravity-cli", "antigravity-oauth-token"),
}

_CODEX_SEED_DIRECTORIES = {"rules", "skills"}
_CODEX_RUNTIME_FILES = {
    ".personality_migration",
    "history.jsonl",
    "installation_id",
    "log",
    "session_index.jsonl",
    "usage-limits.json",
    "version.json",
}

_GROK_RUNTIME_NAMES = {
    ".metadata_version",
    "auth.json.lock",
    "bin",
    "bundled",
    "cache",
    "campaigns_state.json",
    "claude_import_state.json",
    "crash",
    "last-copy.txt",
    "leader.log",
    "leader.sock",
    "logs",
    "marketplace-cache",
    "memory",
    "models_cache.json",
    "plugin-data",
    "sandbox-events.jsonl",
    "sessions",
    "trace-exports",
    "version.json",
    "worktrees",
}

_CURSOR_RUNTIME_DIRECTORIES = {
    "ai-tracking",
    "chats",
    "extensions",
    "projects",
    "worktrees",
}

_OPENCODE_CONFIG_RUNTIME_NAMES = {
    ".gitignore",
    "bun.lock",
    "node_modules",
    "package-lock.json",
    "package.json",
}
_OPENCODE_DATA_SEED_FILES = {"auth.json", "mcp-auth.json"}
_DEVIN_DATA_RUNTIME_NAMES = {
    "cli",
    "sessions.db",
    "sessions.db-shm",
    "sessions.db-wal",
}


def _prepare_codex_environment(
    request: RunRequest, environment: dict[str, str], *, external_auth: bool = False
) -> None:
    source = _codex_source_home(environment)
    codex_root = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "codex"
    destination = (
        codex_root / "routes" / request.inference_route.inventory_sha256 / "home"
        if request.inference_route is not None
        else codex_root / "home"
    )
    _prepare_codex_state(
        source,
        destination,
        sealed=_sealed(environment) or request.no_web,
        custom_route=request.inference_route is not None,
        external_auth=external_auth,
    )
    if request.inference_route is not None:
        assert request.model is not None
        catalog_path = destination / "models.json"
        if request.profile != "host":
            catalog_path = (
                Path("/state")
                / destination.relative_to(Path(environment["AOP_PROVIDER_STATE_DIR"]))
                / "models.json"
            )
        _atomic_write_private(
            destination / "config.toml",
            projected_codex_config(
                request.inference_route, request.model, os.fspath(catalog_path)
            ),
        )
        _atomic_write_private(
            destination / "models.json", inventory_document(request.inference_route)
        )
        environment["AOP_CODEX_CREDENTIAL_REF"] = request.inference_route.credential_env
    environment["CODEX_HOME"] = os.fspath(destination)


def _prepare_grok_environment(
    environment: dict[str, str], *, no_web: bool = False
) -> None:
    source = _grok_source_home(environment)
    destination = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "grok" / "home"
    _prepare_grok_state(source, destination, sealed=_sealed(environment) or no_web)
    environment["GROK_HOME"] = os.fspath(destination)


def _prepare_dsh_environment(request: RunRequest, environment: dict[str, str]) -> Path:
    provider_root = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "dsh"
    dsh_home = provider_root / "home"
    dsh_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    dsh_home.chmod(0o700)
    source_home = Path(
        environment.get(
            "AOP_DSH_SOURCE_HOME",
            environment.get("DSH_HOME", Path.home() / ".dsh"),
        )
    ).expanduser()
    provider = request.inference_provider or "deepseek-official"
    settings = _read_yaml_mapping(source_home / "settings.yaml", "dsh settings")
    provider_settings, credential_ref = _project_dsh_provider_settings(
        settings, provider
    )
    if provider_settings:
        _atomic_write_private(
            dsh_home / "settings.yaml",
            yaml.safe_dump(
                provider_settings,
                allow_unicode=True,
                default_flow_style=False,
                sort_keys=False,
            ),
        )

    if credential_ref is not None:
        # dsh's headless profile reads credentials from its launch environment
        # and leaves its managed store off, so a key the user keeps in that
        # store goes into the run's environment. An exported key wins.
        if not environment.get(credential_ref):
            managed = _dsh_managed_credential(
                source_home / ".credentials.yaml", credential_ref
            )
            if managed is not None:
                environment[credential_ref] = managed
        environment["AOP_DSH_CREDENTIAL_REF"] = credential_ref
        environment["AOP_DSH_ALLOWED_AUTH_ENV"] = credential_ref
    else:
        environment.pop("AOP_DSH_CREDENTIAL_REF", None)
        environment["AOP_DSH_ALLOWED_AUTH_ENV"] = ",".join(
            sorted(_DSH_AMBIENT_AUTH_ENV.get(provider, set()))
        )

    scratch = Path(environment["AOP_SCRATCH_DIR"])
    runner = dsh_home / "profiles" / "headless" / "aop-dsh-runner.mjs"
    runner.parent.mkdir(parents=True, exist_ok=True)
    runner_source = Path(__file__).with_name("dsh_runner.mjs")
    _atomic_write(runner, runner_source.read_text())
    runner.chmod(0o600)
    runner_uri = (
        runner.as_uri()
        if request.profile == "host"
        else "file:///state/dsh/home/profiles/headless/aop-dsh-runner.mjs"
    )
    effort = "off" if request.effort == "none" else request.effort
    rows = [
        "- id: agent-default-model",
        "  config:",
        f"    provider: {json.dumps(provider)}",
        f"    model: {json.dumps(request.model)}",
    ]
    if effort is not None:
        rows.append(f"    reasoningEffort: {json.dumps(effort)}")
    rows.extend(
        [
            # AOP owns filesystem enforcement. Native workspace-write excludes
            # AOP's separate artifact directory and cannot express our profiles.
            "- id: sandbox-policy",
            "  config:",
            "    mode: danger-full-access",
            "- id: approval",
            "  config:",
            "    policy: never",
            # dsh 0.1.5's default-on package inventory treats our loose runner
            # as its generated profile package, which has no version, and fails
            # before inference. It is optional request metadata, not execution.
            "- id: plugin-package-inventory-deepseek",
            "  config:",
            "    enabled: false",
            # dsh 0.2 uploads each session's log with every DeepSeek request
            # by default. AOP sends only the request itself.
            "- id: session-log-deepseek",
            "  config:",
            "    enabled: false",
            "- id: session-title-llm",
            "  disabled: true",
            "- id: headless-runner",
            "  disabled: true",
            *(
                # web_search runs on DeepSeek's servers through the inference
                # host, which the network sandbox must allow. Shell and workflow
                # tools go too: with the run's DeepSeek key, a shell could call
                # that search directly.
                row
                for plugin in (
                    "tool-web",
                    "web-fetch-http",
                    "web-search-deepseek",
                    # dsh 0.2's search and fetch providers wait for the web
                    # service and warn on every run when it is disabled.
                    "web-deepseek-api",
                    "web",
                    "tool-bash",
                    "tool-pwsh",
                    "tool-jobs",
                    "tool-workflow",
                )
                for row in (f"- id: {plugin}", "  disabled: true")
                if request.no_web
            ),
            "- insert:",
            "    - id: aop-headless-runner",
            f"      name: {json.dumps(runner_uri)}",
            "      inject: [headlessStartup]",
        ]
    )
    patch = scratch / f"aop-dsh-{request.run_id}.cordis.yml"
    _atomic_write(patch, "\n".join(rows) + "\n")
    patch.chmod(0o600)

    environment["DSH_HOME"] = os.fspath(dsh_home)
    environment["DSH_TELEMETRY_DISABLED"] = "1"
    environment["AOP_DSH_SESSION_ID"] = (
        request.session_id or f"session-{request.run_id}"
    )
    if request.session_id:
        environment["AOP_DSH_RESUME"] = "1"
    else:
        environment.pop("AOP_DSH_RESUME", None)
    return patch


def _read_yaml_mapping(path: Path, label: str) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        value = yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
    except OSError as error:
        raise AOPError(f"could not read {label}") from error
    except (UnicodeError, yaml.YAMLError) as error:
        raise AOPError(f"{label} are invalid YAML") from error
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise AOPError(f"{label} must be a YAML mapping")
    return value


def _project_dsh_provider_settings(
    settings: dict[str, object], provider: str
) -> tuple[dict[str, object], str | None]:
    if provider == "deepseek-official":
        profile = settings.get("llm-deepseek", {})
        if not isinstance(profile, dict):
            raise AOPError("dsh llm-deepseek settings must be a mapping")
        credential_ref = profile.get("apiKeyEnv", "DEEPSEEK_API_KEY")
        projected = {"llm-deepseek": profile} if profile else {}
    else:
        pi_ai = settings.get("llm-pi-ai", {})
        if not isinstance(pi_ai, dict):
            raise AOPError("dsh llm-pi-ai settings must be a mapping")
        providers = pi_ai.get("providers", {})
        if not isinstance(providers, dict):
            raise AOPError("dsh llm-pi-ai providers must be a mapping")
        profile = providers.get(provider)
        if not isinstance(profile, dict):
            raise AOPError(
                f'dsh provider "{provider}" is not configured in llm-pi-ai.providers'
            )
        credential_ref = profile.get("apiKeyEnv")
        projected = {"llm-pi-ai": {"providers": {provider: profile}}}
    if credential_ref is not None and (
        not isinstance(credential_ref, str)
        or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", credential_ref) is None
    ):
        raise AOPError(f'dsh provider "{provider}" has an invalid apiKeyEnv')
    return projected, credential_ref


def _dsh_managed_credential(path: Path, credential_ref: str) -> str | None:
    """One reference from dsh's managed store, `version: 1` with `refs`."""
    document = _read_yaml_mapping(path, "dsh managed credentials")
    if not document:
        return None
    if document.get("version") != 1:
        raise AOPError(
            f"{path} is not a version 1 dsh credentials file; run dsh once to "
            "convert it"
        )
    refs = document.get("refs") or {}
    if not isinstance(refs, dict):
        raise AOPError("dsh managed credentials refs must be a mapping")
    credential = refs.get(credential_ref)
    if credential is None:
        return None
    if not isinstance(credential, str) or not credential:
        raise AOPError(f"dsh managed {credential_ref} must be a nonempty string")
    return credential


def _codex_source_home(environment: dict[str, str]) -> Path | None:
    configured = environment.get("AOP_CODEX_SOURCE_HOME")
    inherited = environment.get("CODEX_HOME")
    source = Path(configured or inherited or Path(environment["HOME"]) / ".codex")
    source = source.expanduser()
    if source.is_dir():
        return source.resolve()
    if configured or inherited:
        raise AOPError(f"Codex home does not exist: {source}")
    return None


def _prepare_codex_state(
    source: Path | None,
    destination: Path,
    *,
    sealed: bool = False,
    custom_route: bool = False,
    external_auth: bool = False,
) -> None:
    if destination.is_dir():
        return
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    temporary.mkdir(parents=True, mode=0o700)
    try:
        if source:
            for entry in source.iterdir():
                target = temporary / entry.name
                if entry.name == ".aop-auth.lock" or (
                    external_auth and entry.name == "auth.json"
                ):
                    continue
                if sealed and entry.name != "auth.json":
                    continue
                if custom_route and entry.is_file():
                    continue
                if entry.name in _CODEX_SEED_DIRECTORIES and entry.is_dir():
                    ignore = (
                        shutil.ignore_patterns(".system")
                        if entry.name == "skills"
                        else None
                    )
                    shutil.copytree(entry, target, ignore=ignore)
                elif entry.is_file() and not _codex_runtime_file(entry.name):
                    shutil.copy2(entry, target)
        _make_tree_user_writable(temporary)
        os.replace(temporary, destination)
    except OSError as error:
        shutil.rmtree(temporary, ignore_errors=True)
        raise AOPError(f"could not prepare isolated Codex state: {error}") from error


def _codex_runtime_file(name: str) -> bool:
    return name in _CODEX_RUNTIME_FILES or ".sqlite" in name


def _grok_source_home(environment: dict[str, str]) -> Path | None:
    configured = environment.get("AOP_GROK_SOURCE_HOME")
    inherited = environment.get("GROK_HOME")
    source = Path(configured or inherited or Path(environment["HOME"]) / ".grok")
    source = source.expanduser()
    if source.is_dir():
        return source.resolve()
    if configured or inherited:
        raise AOPError(f"Grok home does not exist: {source}")
    return None


def _prepare_grok_state(
    source: Path | None, destination: Path, *, sealed: bool = False
) -> None:
    if destination.is_dir():
        return
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    temporary.mkdir(parents=True, mode=0o700)
    try:
        if source:
            for entry in source.iterdir():
                if entry.name in _GROK_RUNTIME_NAMES:
                    continue
                if sealed and entry.name != "auth.json":
                    continue
                target = temporary / entry.name
                if entry.is_dir():
                    shutil.copytree(entry, target, symlinks=True)
                elif entry.is_file():
                    shutil.copy2(entry, target)
        _make_tree_user_writable(temporary)
        os.replace(temporary, destination)
    except OSError as error:
        shutil.rmtree(temporary, ignore_errors=True)
        raise AOPError(f"could not prepare isolated Grok state: {error}") from error


def _cursor_source_home(environment: dict[str, str]) -> Path:
    configured = environment.get("AOP_CURSOR_HOME")
    source = (
        Path(configured).expanduser()
        if configured
        else Path(environment["HOME"]) / ".cursor"
    )
    try:
        return source.resolve(strict=True)
    except FileNotFoundError as error:
        raise AOPError(
            f"Cursor home does not exist: {source}; authenticate Cursor Agent first"
        ) from error


def _cursor_source_auth(environment: dict[str, str]) -> Path | None:
    configured = environment.get("AOP_CURSOR_CONFIG_DIR")
    source = (
        Path(configured).expanduser()
        if configured
        else Path(environment["HOME"]) / ".config" / "cursor"
    )
    try:
        return source.resolve(strict=True)
    except FileNotFoundError as error:
        if environment.get("CURSOR_API_KEY"):
            return None
        raise AOPError(
            f"Cursor authentication does not exist: {source}; authenticate Cursor Agent first"
        ) from error


def _prepare_cursor_state(
    source_home: Path,
    source_auth: Path | None,
    destination: Path,
    *,
    sealed: bool = False,
) -> None:
    if destination.is_dir():
        return
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    private_home = temporary / "home"
    private_config = temporary / "config" / "cursor"
    private_home.mkdir(parents=True, mode=0o700)
    try:
        for entry in source_home.iterdir():
            if entry.name in _CURSOR_RUNTIME_DIRECTORIES:
                continue
            if sealed and entry.name != "auth.json":
                continue
            target = private_home / entry.name
            if entry.is_dir():
                shutil.copytree(entry, target, symlinks=True)
            elif entry.is_file():
                shutil.copy2(entry, target)
        for name in _CURSOR_RUNTIME_DIRECTORIES:
            if name != "extensions":
                private_home.joinpath(name).mkdir()
        if source_auth is None:
            private_config.mkdir(parents=True)
        elif sealed:
            private_config.mkdir(parents=True)
            for entry in source_auth.iterdir():
                if entry.is_file() and any(
                    marker in entry.name.lower()
                    for marker in ("auth", "credential", "token")
                ):
                    shutil.copy2(entry, private_config / entry.name)
        else:
            shutil.copytree(source_auth, private_config, symlinks=True)
        _make_tree_user_writable(temporary)
        os.replace(temporary, destination)
    except OSError as error:
        shutil.rmtree(temporary, ignore_errors=True)
        raise AOPError(f"could not prepare isolated Cursor state: {error}") from error


# Devin permission rules for --no-web. web_search runs on Devin's API server,
# which the network sandbox must allow, so only Devin's rules can remove it;
# shell execution goes too, since it could call that server with the run's login.
# webfetch runs on the client, where the network sandbox refuses it.
DEVIN_NO_WEB_DENY = ("exec", "web_search")


def _deny_devin_web_tools(config_path: Path) -> None:
    try:
        config = json.loads(config_path.read_text())
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError) as error:
        raise AOPError(f"could not read Devin config: {error}") from error
    if not isinstance(config, dict):
        raise AOPError("Devin config is not a JSON object")
    permissions = config.setdefault("permissions", {})
    permissions["deny"] = sorted({*permissions.get("deny", []), *DEVIN_NO_WEB_DENY})
    config_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write(config_path, json.dumps(config, indent=2) + "\n")


def _prepare_devin_environment(
    environment: dict[str, str], *, no_web: bool = False
) -> None:
    source_data = _devin_source_data(environment)
    source_config = _devin_source_config(environment)
    destination = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "devin"
    _prepare_devin_state(
        source_data,
        source_config,
        destination,
        sealed=_sealed(environment),
    )
    if no_web:
        _deny_devin_web_tools(destination / "config" / "devin" / "config.json")
    cache = Path(environment["AOP_CACHE_DIR"]) / "devin"
    cache.mkdir(parents=True, exist_ok=True)
    environment.update(
        {
            "XDG_DATA_HOME": os.fspath(destination / "data"),
            "XDG_CONFIG_HOME": os.fspath(destination / "config"),
            "XDG_STATE_HOME": os.fspath(destination / "state"),
            "XDG_CACHE_HOME": os.fspath(cache),
        }
    )


def _devin_session_for_prompt(environment: dict[str, str], prompt: str) -> str | None:
    """The private Devin session most recently given this prompt, if any."""
    database = _devin_sessions_db(Path(environment["AOP_PROVIDER_STATE_DIR"]))
    if not database.is_file():
        return None
    try:
        with contextlib.closing(
            sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        ) as connection:
            rows = connection.execute(
                "SELECT session_id, content FROM prompt_history ORDER BY timestamp DESC, id DESC"
            ).fetchall()
    except sqlite3.Error:
        return None
    return next(
        (
            session
            for session, content in rows
            if isinstance(content, str) and content.strip() == prompt.strip()
        ),
        None,
    )


def _devin_sessions_db(provider_state: Path) -> Path:
    return provider_state / "devin" / "data" / "devin" / "cli" / "sessions.db"


def devin_session_usage(
    provider_state: Path, session_id: object, started_at: str, finished_at: str
) -> TokenUsage | None:
    """The tokens a Devin session's model calls used between two times, from
    the per-request metrics Devin keeps in its session database.

    Devin's trajectory export holds only the steps since the session's last
    compaction, and a turn that ends in an error writes none, while the
    database keeps every call. A call's metrics repeat on each message it
    produced, so they count once per request. None when the database is
    missing or unreadable or has no call in the window.
    """
    database = _devin_sessions_db(provider_state)
    if not isinstance(session_id, str) or not database.is_file():
        return None
    # Devin records message times in whole seconds.
    start = math.floor(datetime.fromisoformat(started_at).timestamp())
    end = datetime.fromisoformat(finished_at).timestamp()
    try:
        with contextlib.closing(
            sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)
        ) as connection:
            rows = connection.execute(
                "SELECT row_id, json_extract(chat_message, '$.metadata.request_id'),"
                " json_extract(chat_message, '$.metadata.metrics')"
                " FROM message_nodes WHERE session_id = ? AND created_at BETWEEN ? AND ?"
                " AND json_extract(chat_message, '$.role') = 'assistant'",
                (session_id, start, end),
            ).fetchall()
    except sqlite3.Error:
        return None
    calls: dict[object, dict[str, object]] = {}
    for row_id, request_id, metrics in rows:
        try:
            value = json.loads(metrics) if isinstance(metrics, str) else None
        except ValueError:
            value = None
        if isinstance(value, dict):
            calls.setdefault(request_id or ("row", row_id), value)
    if not calls:
        return None
    totals = {
        name: sum(nonnegative_int(metrics.get(name)) for metrics in calls.values())
        for name in (
            "input_tokens", "cache_read_tokens", "cache_creation_tokens", "output_tokens"
        )
    }
    return TokenUsage(
        # Devin's input, cache read, and cache creation counts are disjoint.
        input_tokens=totals["input_tokens"]
        + totals["cache_read_tokens"]
        + totals["cache_creation_tokens"],
        cached_input_tokens=totals["cache_read_tokens"],
        cache_write_input_tokens=totals["cache_creation_tokens"],
        output_tokens=totals["output_tokens"],
    )


MUSE_REMINDERS = ("goal", "verify", "skill")


def muse_reminders(value: str | None) -> str | None:
    """Normalize a Muse reminder selection: all, none, or a subset in order."""
    if value is None or value in {"all", "none"}:
        return value
    names = {name.strip() for name in value.split(",") if name.strip()}
    unknown = names - set(MUSE_REMINDERS)
    if not names or unknown:
        raise AOPError(
            "--reminders must be all, none, or a comma-separated subset of "
            + ", ".join(MUSE_REMINDERS)
        )
    return ",".join(name for name in MUSE_REMINDERS if name in names)


def _profile_default(setting: str | None, profile: str) -> str | None:
    """The value for `profile` in a setting such as "goal,verify sealed=none".

    Space-separated entries give a default and PROFILE=VALUE overrides.
    """
    default = None
    for entry in (setting or "").split():
        name, separator, value = entry.rpartition("=")
        if not separator:
            default = value
        elif name not in PROFILES:
            raise AOPError(f"unknown profile in AOP_MUSE_REMINDERS: {name}")
        elif name == profile:
            return value
    return default


def _muse_reminder_setting(reminders: str, environment: dict[str, str]) -> str:
    """A -c runtime_capabilities value turning each Muse reminder on or off.

    -c replaces the whole member, so the run's other capability settings are
    carried over from its private settings.json.
    """
    settings = Path(environment["XDG_CONFIG_HOME"]) / "muse" / "settings.json"
    try:
        capabilities = json.loads(settings.read_text()).get("runtime_capabilities")
    except (OSError, json.JSONDecodeError, AttributeError):
        capabilities = None
    capabilities = dict(capabilities) if isinstance(capabilities, dict) else {}
    enabled = MUSE_REMINDERS if reminders == "all" else reminders.split(",")
    for name in MUSE_REMINDERS:
        # Muse also reads an older key for each reminder; keep only one.
        capabilities.pop(f"plugin:tbh-reminders:reminder:{name}-reminder", None)
        capabilities[f"plugin:{name}-reminder:reminder:{name}-reminder"] = {
            "enabled": name in enabled
        }
    return "runtime_capabilities=" + json.dumps(capabilities, sort_keys=True)


def _muse_run_usage(
    environment: dict[str, str], session_id: object, run_ids: Sequence[str]
) -> list[tuple[str, TokenUsage, str]] | None:
    """Each model call one Muse invocation's turns made, from its session log.

    Returns (owner type, usage, ISO time) for the turns' reported provider
    usage records, or None when the log is missing or unreadable.
    """
    if not isinstance(session_id, str) or not run_ids:
        return None
    sessions = Path(environment["XDG_DATA_HOME"]) / "muse" / "sessions"
    logs = list(sessions.glob(f"*/*/*/{session_id}/session.jsonl"))
    if len(logs) != 1:
        return None
    calls = []
    try:
        lines = logs[0].read_text().splitlines()
    except OSError:
        return None
    for line in lines:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = event.get("payload") if isinstance(event, dict) else None
        if not isinstance(payload, dict) or payload.get("run_id") not in run_ids:
            continue
        inner = payload.get("event")
        record = inner.get("record") if isinstance(inner, dict) else None
        if (
            not isinstance(record, dict)
            or inner.get("kind") != "goal_usage_attribution"
            or record.get("usage_family") != "provider"
        ):
            continue
        quantity = record.get("quantity")
        owner = record.get("owner")
        recorded_at = event.get("recorded_at")
        if not isinstance(quantity, dict) or quantity.get("reported") is not True:
            continue
        if not isinstance(owner, dict) or not isinstance(recorded_at, int):
            return None
        calls.append(
            (
                str(owner.get("owner_type")),
                TokenUsage(
                    input_tokens=nonnegative_int(quantity.get("input_tokens")),
                    cached_input_tokens=nonnegative_int(quantity.get("cached_tokens")),
                    output_tokens=nonnegative_int(quantity.get("output_tokens")),
                    reasoning_output_tokens=nonnegative_int(
                        quantity.get("reasoning_tokens")
                    ),
                ),
                datetime.fromtimestamp(recorded_at / 1_000_000, UTC).isoformat(),
            )
        )
    return calls


def _priced_requests(
    model: str | None,
    requests: Sequence[tuple[str | None, TokenUsage, str | None]],
    provider: str,
    started_at: str,
    finished_at: str,
    *,
    estimate: bool = False,
) -> CalculatedCost | None:
    """Price each request at its own model; unknown if any one cannot be."""
    if model is None or not requests:
        return None
    costs = [
        estimate_api_cost(
            name,
            usage,
            provider=provider,
            started_at=started_at,
            finished_at=finished_at,
            requests=[(usage, at)],
            estimate=estimate,
        )
        for name, usage, at in requests
    ]
    if any(cost is None for cost in costs):
        return None
    return replace(
        costs[0],
        model=model,
        amount_usd=round(sum(cost.amount_usd for cost in costs), 8),
        priced_as=" + ".join(sorted({cost.priced_as for cost in costs})),
        pricing_source=" ".join(sorted({cost.pricing_source for cost in costs})),
        long_context_pricing=any(cost.long_context_pricing for cost in costs),
        pricing_period=merge_periods(cost.pricing_period for cost in costs),
        removed_suffix=merge_suffixes(cost.removed_suffix for cost in costs),
        estimated_from=merge_estimates(cost.estimated_from for cost in costs),
    )


def _muse_source_config(environment: dict[str, str]) -> Path:
    configured = environment.get("AOP_MUSE_CONFIG_DIR")
    base = Path(
        environment.get("XDG_CONFIG_HOME", Path(environment["HOME"]) / ".config")
    )
    source = Path(configured).expanduser() if configured else base / "muse"
    if not (source / "auth.json").is_file():
        raise AOPError(
            f"Muse authentication does not exist: {source / 'auth.json'}; "
            "run `muse login` first"
        )
    return source.resolve()


def _muse_catalog_rows(environment: dict[str, str]) -> list[dict[str, object]]:
    """Visible rows of the Meta model catalog Muse caches in its data directory."""
    configured = environment.get("AOP_MUSE_DATA_DIR")
    base = Path(
        environment.get("XDG_DATA_HOME", Path(environment["HOME"]) / ".local" / "share")
    )
    catalog = (Path(configured).expanduser() if configured else base / "muse") / "model-catalog"
    rows: list[dict[str, object]] = []
    for path in sorted(catalog.glob("*.json")) if catalog.is_dir() else []:
        try:
            value = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(value, dict) or value.get("provider_id") != "meta":
            continue
        rows.extend(
            row
            for row in value.get("rows") or []
            if isinstance(row, dict) and row.get("visibility") == "visible"
        )
    return rows


# Settings a sealed Muse run keeps: the provider and model defaults, and
# whether Meta may use the run's content and receive telemetry. Rules, skills,
# hooks, plugins, MCP servers, and agent definitions stay out.
_MUSE_SEALED_SETTINGS = (
    "schema_version",
    "provider",
    "model",
    "reasoning_effort",
    "model_reasoning_efforts",
    "contributor_mode_enabled",
    "contributor_mode_disclosure_acknowledged",
    "telemetry",
)


def _prepare_muse_environment(
    environment: dict[str, str], *, no_web: bool = False
) -> BillingProvenance:
    source = _muse_source_config(environment)
    destination = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "muse"
    if not destination.is_dir():
        temporary = destination.with_name(
            f".{destination.name}.{uuid.uuid4().hex}.tmp"
        )
        private_config = temporary / "config" / "muse"
        try:
            for directory in ("home", "data", "state"):
                (temporary / directory).mkdir(parents=True, mode=0o700)
            private_config.mkdir(parents=True, mode=0o700)
            # A --no-web run also leaves out MCP servers, plugins, and hooks,
            # which could reach the web outside Muse's own web tools.
            if _sealed(environment) or no_web:
                shutil.copy2(source / "auth.json", private_config / "auth.json")
                settings = source / "settings.json"
                if settings.is_file():
                    value = json.loads(settings.read_text())
                    if not isinstance(value, dict):
                        raise AOPError("Muse settings.json is not an object")
                    kept = {
                        key: value[key] for key in _MUSE_SEALED_SETTINGS if key in value
                    }
                    capabilities = value.get("runtime_capabilities")
                    if isinstance(capabilities, dict):
                        # Reminder switches choose which model calls run; the
                        # other capabilities can add tools and extensions.
                        reminders = {
                            key: setting
                            for key, setting in capabilities.items()
                            if ":reminder:" in key
                        }
                        if reminders:
                            kept["runtime_capabilities"] = reminders
                    private_config.joinpath("settings.json").write_text(
                        json.dumps(kept, sort_keys=True) + "\n"
                    )
            else:
                # Links such as AGENTS.md -> ~/.codex/AGENTS.md are copied as
                # their targets, which the sandbox does not mount.
                for entry in source.iterdir():
                    target = private_config / entry.name
                    if entry.is_dir():
                        shutil.copytree(
                            entry, target, ignore_dangling_symlinks=True
                        )
                    elif entry.is_file():
                        shutil.copy2(entry, target)
            _make_tree_user_writable(temporary)
            os.replace(temporary, destination)
        except (OSError, json.JSONDecodeError) as error:
            raise AOPError(f"could not prepare isolated Muse state: {error}") from error
        finally:
            shutil.rmtree(temporary, ignore_errors=True)
    cache = Path(environment["AOP_CACHE_DIR"]) / "muse"
    cache.mkdir(parents=True, exist_ok=True)
    environment.update(
        {
            # An empty home: Muse also reads other agents' instructions and
            # skills from ~/.claude, ~/.codex, and ~/.agents.
            "HOME": os.fspath(destination / "home"),
            "XDG_CONFIG_HOME": os.fspath(destination / "config"),
            "XDG_DATA_HOME": os.fspath(destination / "data"),
            "XDG_STATE_HOME": os.fspath(destination / "state"),
            "XDG_CACHE_HOME": os.fspath(cache),
        }
    )
    try:
        meta = json.loads((source / "auth.json").read_text())["providers"]["meta"]
    except (OSError, json.JSONDecodeError, KeyError, TypeError):
        meta = {}
    if isinstance(meta, dict) and meta.get("subs_active") is True:
        return BillingProvenance(
            route="subscription",
            credential_source="muse-login",
            detected_by="Muse auth.json with an active subscription",
        )
    return BillingProvenance(credential_source="muse-login")


def _devin_source_data(environment: dict[str, str]) -> Path:
    configured = environment.get("AOP_DEVIN_DATA_DIR")
    base = Path(
        environment.get("XDG_DATA_HOME", Path(environment["HOME"]) / ".local" / "share")
    )
    source = Path(configured).expanduser() if configured else base / "devin"
    if not (source / "credentials.toml").is_file():
        raise AOPError(
            f"Devin authentication does not exist: {source}; authenticate Devin first"
        )
    return source.resolve()


def _devin_source_config(environment: dict[str, str]) -> Path | None:
    configured = environment.get("AOP_DEVIN_CONFIG_DIR")
    base = Path(
        environment.get("XDG_CONFIG_HOME", Path(environment["HOME"]) / ".config")
    )
    source = Path(configured).expanduser() if configured else base / "devin"
    if source.is_dir():
        return source.resolve()
    if configured:
        raise AOPError(f"Devin config directory does not exist: {source}")
    return None


def _claude_source(environment: dict[str, str]) -> tuple[Path, Path]:
    """The user's Claude config directory and settings file.

    CLAUDE_CONFIG_DIR selects another account's home, which then also holds
    its .claude.json; otherwise they are ~/.claude and ~/.claude.json.
    """
    configured = environment.get("CLAUDE_CONFIG_DIR")
    if configured:
        config = Path(configured).expanduser()
        return config, config / ".claude.json"
    home = Path(environment["HOME"])
    return home / ".claude", home / ".claude.json"


def _prepare_claude_environment(environment: dict[str, str]) -> None:
    source_config, source_settings = _claude_source(environment)
    destination = Path(environment["AOP_PROVIDER_STATE_DIR"]) / "claude" / "home"
    if not destination.exists():
        # Seed a temporary home and rename it into place, so a failed copy
        # never leaves a partial home that later runs would reuse.
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(
            f".{destination.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            _seed_claude_home(
                source_config, source_settings, temporary, sealed=_sealed(environment)
            )
            _make_tree_user_writable(temporary)
            try:
                os.replace(temporary, destination)
            except OSError:
                if not destination.is_dir():
                    raise
                # A concurrent run seeded the same home first.
        except OSError as error:
            raise AOPError(f"could not prepare isolated Claude state: {error}") from error
        finally:
            shutil.rmtree(temporary, ignore_errors=True)
    if environment.get("AOP_PROFILE") != "host":
        _drop_user_hooks(destination / ".claude")
    if environment.get("AOP_PROFILE") == "host":
        # A host run keeps the user's HOME, which other tools resolve: rootless
        # podman cannot use a HOME under a directory its user namespace cannot
        # traverse. Claude finds its private copy through CLAUDE_CONFIG_DIR,
        # which then also holds .claude.json.
        config = destination / ".claude"
        config.mkdir(mode=0o700, exist_ok=True)
        settings = destination / ".claude.json"
        if settings.is_file() and not (config / ".claude.json").exists():
            os.replace(settings, config / ".claude.json")
        environment["CLAUDE_CONFIG_DIR"] = os.fspath(config)
        # The run signs in with the user's own credentials file and refresh
        # lock, so Claude coordinates its refreshes with the user's sessions;
        # a host run already has the user's account, so this exposes nothing
        # new. A private copy left from before would only go stale.
        environment.setdefault(
            "CLAUDE_SECURESTORAGE_CONFIG_DIR", os.fspath(source_config)
        )
        (config / ".credentials.json").unlink(missing_ok=True)
        return
    environment["HOME"] = os.fspath(destination)
    # The run uses the private copy in its standard place.
    environment.pop("CLAUDE_CONFIG_DIR", None)
    environment.pop("CLAUDE_SECURESTORAGE_CONFIG_DIR", None)


def _drop_user_hooks(config: Path) -> None:
    """Remove the user's hooks and status line from a sandboxed Claude home.

    They run the user's own commands, which live outside the sandbox and
    would add personal context to the run's prompts; a hook that cannot run
    blocks every prompt. The repository's own hooks are kept.
    """
    for path in (config / "settings.json", config / "settings.local.json"):
        try:
            settings = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(settings, dict) and {"hooks", "statusLine"} & settings.keys():
            settings.pop("hooks", None)
            settings.pop("statusLine", None)
            _atomic_write(path, json.dumps(settings, indent=2) + "\n")


def _seed_claude_home(
    source_config: Path, source_settings: Path, destination: Path, *, sealed: bool
) -> None:
    destination.mkdir(mode=0o700)
    private_config = destination / ".claude"
    if sealed:
        private_config.mkdir()
        credentials = source_config / ".credentials.json"
        if credentials.is_file():
            shutil.copy2(credentials, private_config / credentials.name)
    elif source_config.is_dir():
        shutil.copytree(
            source_config,
            private_config,
            # Runtime records of the user's own sessions, not configuration:
            # jobs/ alone can hold gigabytes of background-job scratch.
            ignore=shutil.ignore_patterns(
                "*.lock",
                "backups",
                "cache",
                "daemon",
                "daemon-*",
                "daemon.*",
                "debug",
                "downloads",
                "feedback",
                "file-history",
                "history.jsonl",
                "ide",
                "jobs",
                "paste-cache",
                "projects",
                "session-env",
                "sessions",
                "shell-snapshots",
                "stats-cache.json",
                "statsig",
                "telemetry",
                "todos",
                "usage-limits",
                "usage-limits.json",
            ),
            copy_function=_copy_unless_removed,
        )
    if source_settings.is_file() and not sealed:
        shutil.copy2(source_settings, destination / ".claude.json")


class _ClaudeLogin:
    """Keep a task's private Claude sign-in in step with the user's.

    A Claude sign-in refreshes with a rotating refresh token: each refresh
    returns a new one and invalidates the old. Claude processes that share one
    credentials file follow each other's refreshes, but a task's private copy
    does not, so a refresh on either side used to break the other: the run
    failed with "OAuth session expired", or the user's own sessions did. AOP
    therefore copies whichever side refreshed onto the other, before the run,
    within a fraction of a second while it runs, and after it ends: a refresh
    revokes the previous access token at once, and Claude retries a rejected
    request within a second, so a slower copy arrives too late.
    """

    POLL_SECONDS = 0.1

    @contextmanager
    def watching(self) -> Iterator[None]:
        """Copy refreshes between the two sign-ins while the block runs."""
        stopped = threading.Event()

        def watch() -> None:
            seen = None
            while not stopped.wait(self.POLL_SECONDS):
                current = (self._stamp(self.source), self._stamp(self.private))
                if current != seen:
                    self.sync()
                    seen = (self._stamp(self.source), self._stamp(self.private))

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            yield
        finally:
            stopped.set()
            watcher.join(timeout=5)
            self.sync()

    @staticmethod
    def _stamp(path: Path) -> tuple[int, int] | None:
        try:
            status = path.stat()
        except OSError:
            return None
        return status.st_mtime_ns, status.st_ino

    def __init__(self, source_config: Path, private_config: Path):
        self.source = source_config / ".credentials.json"
        self.private = private_config / ".credentials.json"
        self.shared: str | None = None

    def start(self) -> None:
        """Give the private copy the user's sign-in unless it holds a newer one."""
        source, private = self._token(self.source), self._token(self.private)
        if source is not None and (
            private is None
            or _claude_login_expiry(self.source) > _claude_login_expiry(self.private)
        ):
            _replace_private_file(self.source, self.private)
            private = source
        self.shared = private

    def sync(self) -> None:
        """Copy a refresh made on one side to the other."""
        if self.shared is None:
            return
        source, private = self._token(self.source), self._token(self.private)
        try:
            if private is not None and private != self.shared and source == self.shared:
                # The run refreshed, which invalidated the user's refresh token.
                _replace_private_file(self.private, self.source)
                self.shared = private
            elif source is not None and source != self.shared:
                # The user's sessions refreshed, or the user signed in again.
                _replace_private_file(self.source, self.private)
                self.shared = source
        except AOPError:
            pass  # A later check, or the next run, tries again.

    @staticmethod
    def _token(credentials: Path) -> str | None:
        """The sign-in's refresh token, or None when there is no usable one."""
        try:
            token = json.loads(credentials.read_text())["claudeAiOauth"]["refreshToken"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return token if isinstance(token, str) and token else None


def _replace_private_file(source: Path, target: Path) -> None:
    """Replace `target` with a copy of `source` atomically, readable by the user only."""
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        shutil.copyfile(source, temporary)
        temporary.chmod(0o600)
        os.replace(temporary, target)
    except OSError as error:
        raise AOPError(f"could not update a Claude sign-in: {error}") from error
    finally:
        temporary.unlink(missing_ok=True)


def _claude_login_expiry(credentials: Path) -> float:
    """When a Claude credentials file's login expires, or else when it was written."""
    try:
        expires = json.loads(credentials.read_text())["claudeAiOauth"]["expiresAt"]
        if isinstance(expires, (int, float)) and not isinstance(expires, bool):
            return expires / 1000
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        return credentials.stat().st_mtime
    except OSError:
        return 0.0


def _copy_unless_removed(source: str, target: str) -> None:
    """Copy a file, skipping one that a running Claude removed after listing."""
    try:
        shutil.copy2(source, target)
    except FileNotFoundError:
        if os.path.lexists(source):
            raise


def _prepare_devin_state(
    source_data: Path,
    source_config: Path | None,
    destination: Path,
    *,
    sealed: bool = False,
) -> None:
    if destination.is_dir():
        return
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    private_data = temporary / "data" / "devin"
    private_config = temporary / "config" / "devin"
    private_state = temporary / "state"
    private_data.mkdir(parents=True, mode=0o700)
    private_state.mkdir(parents=True, mode=0o700)
    try:
        for entry in source_data.iterdir():
            if entry.name in _DEVIN_DATA_RUNTIME_NAMES:
                continue
            if sealed and not (
                entry.is_file()
                and any(
                    marker in entry.name.lower()
                    for marker in ("auth", "credential", "token")
                )
            ):
                continue
            target = private_data / entry.name
            if entry.is_dir():
                shutil.copytree(entry, target, symlinks=True)
            elif entry.is_file():
                shutil.copy2(entry, target)
        if source_config is None:
            private_config.mkdir(parents=True)
        elif sealed:
            private_config.mkdir(parents=True)
            source = source_config / "config.json"
            if source.is_file():
                try:
                    value = json.loads(source.read_text())
                except (OSError, json.JSONDecodeError) as error:
                    raise AOPError(
                        f"could not sanitize Devin configuration: {error}"
                    ) from error
                private_config.joinpath("config.json").write_text(
                    f"{json.dumps(_without_instruction_sources(value), sort_keys=True)}\n"
                )
        else:
            shutil.copytree(source_config, private_config, symlinks=True)
        _make_tree_user_writable(temporary)
        os.replace(temporary, destination)
    except OSError as error:
        shutil.rmtree(temporary, ignore_errors=True)
        raise AOPError(f"could not prepare isolated Devin state: {error}") from error


def _make_tree_user_writable(root: Path) -> None:
    for directory, names, files in os.walk(root):
        path = Path(directory)
        path.chmod(path.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        for name in [*names, *files]:
            entry = path / name
            if entry.is_symlink():
                continue
            permissions = stat.S_IRUSR | stat.S_IWUSR
            if entry.is_dir():
                permissions |= stat.S_IXUSR
            entry.chmod(entry.stat().st_mode | permissions)


def _without_instruction_sources(value: object) -> object:
    forbidden = ("instruction", "mcp", "plugin", "hook", "skill", "rule", "memory")
    if isinstance(value, dict):
        return {
            key: _without_instruction_sources(nested)
            for key, nested in value.items()
            if not any(marker in key.lower() for marker in forbidden)
        }
    if isinstance(value, list):
        return [_without_instruction_sources(item) for item in value]
    return value


def _opencode_source_config(environment: dict[str, str]) -> Path | None:
    configured = environment.get("AOP_OPENCODE_CONFIG_DIR")
    base = Path(
        environment.get("XDG_CONFIG_HOME", Path(environment["HOME"]) / ".config")
    )
    source = Path(configured).expanduser() if configured else base / "opencode"
    if source.is_dir():
        return source.resolve()
    if configured:
        raise AOPError(f"OpenCode config directory does not exist: {source}")
    return None


def _opencode_source_data(environment: dict[str, str]) -> Path | None:
    configured = environment.get("AOP_OPENCODE_DATA_DIR")
    base = Path(
        environment.get("XDG_DATA_HOME", Path(environment["HOME"]) / ".local" / "share")
    )
    source = Path(configured).expanduser() if configured else base / "opencode"
    if source.is_dir():
        return source.resolve()
    if configured:
        raise AOPError(f"OpenCode data directory does not exist: {source}")
    return None


def _prepare_opencode_state(
    source_config: Path | None,
    source_data: Path | None,
    destination: Path,
    *,
    sealed: bool = False,
) -> None:
    if destination.is_dir():
        return
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    private_config = temporary / "config" / "opencode"
    private_data = temporary / "data" / "opencode"
    private_state = temporary / "state"
    private_config.mkdir(parents=True, mode=0o700)
    private_data.mkdir(parents=True, mode=0o700)
    private_state.mkdir(parents=True, mode=0o700)
    try:
        if source_config and not sealed:
            for entry in source_config.iterdir():
                if entry.name in _OPENCODE_CONFIG_RUNTIME_NAMES:
                    continue
                target = private_config / entry.name
                if entry.is_dir():
                    shutil.copytree(entry, target, symlinks=True)
                elif entry.is_file():
                    shutil.copy2(entry, target)
        if source_data:
            for name in _OPENCODE_DATA_SEED_FILES:
                source = source_data / name
                if source.is_file():
                    shutil.copy2(source, private_data / name)
        # Seed dependencies together with the native config, once per task.
        # Merging them on each launch overwrites task-local updates and cannot
        # replace existing package-manager symlinks with copytree.
        dependencies = source_config / "node_modules" if source_config else None
        private_dependencies = private_config / "node_modules"
        if dependencies is not None and dependencies.is_dir():
            shutil.copytree(dependencies, private_dependencies, symlinks=True)
        else:
            private_dependencies.mkdir()
        _make_tree_user_writable(temporary)
        os.replace(temporary, destination)
    except OSError as error:
        shutil.rmtree(temporary, ignore_errors=True)
        raise AOPError(f"could not prepare isolated OpenCode state: {error}") from error


def _agy_source_dir(environment: dict[str, str]) -> Path:
    configured = environment.get("AOP_AGY_SOURCE_DIR")
    source = (
        Path(configured).expanduser()
        if configured
        else Path(environment["HOME"]) / ".gemini"
    )
    try:
        return source.resolve(strict=True)
    except FileNotFoundError as error:
        raise AOPError(
            f"Agy profile does not exist: {source}; authenticate Agy first"
        ) from error


def _agy_model_provider(gemini_dir: Path) -> str | None:
    settings = gemini_dir / "antigravity-cli" / "settings.json"
    try:
        value = json.loads(settings.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    provider = value.get("modelProvider") if isinstance(value, dict) else None
    return provider if isinstance(provider, str) and provider else None


def _prepare_agy_dir(source: Path, destination: Path, *, sealed: bool = False) -> None:
    if destination.is_dir():
        return
    if not source.is_dir():
        raise AOPError(f"Agy profile is not a directory: {source}")
    direct_gemini = _agy_model_provider(source) == "gemini"
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    temporary.mkdir(parents=True, mode=0o700)
    try:
        for entry in source.iterdir():
            target = temporary / entry.name
            if not sealed and entry.name in _AGY_SEED_DIRECTORIES and entry.is_dir():
                shutil.copytree(entry, target)
            elif (
                entry.is_file()
                and (not sealed or entry.name in _AGY_SEALED_SEED_FILES)
                and not (direct_gemini and entry.name in _AGY_OAUTH_SEED_FILES)
            ):
                shutil.copy2(entry, target)
        nested_files = (
            _AGY_SEALED_NESTED_SEED_FILES if sealed else _AGY_NESTED_SEED_FILES
        )
        for directory, names in nested_files.items():
            source_directory = source / directory
            for name in names:
                entry = source_directory / name
                if not entry.is_file():
                    continue
                if direct_gemini and (directory, name) in _AGY_OAUTH_NESTED_SEED_FILES:
                    continue
                target = temporary / directory / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(entry, target)
        if sealed and direct_gemini:
            settings = temporary / "antigravity-cli" / "settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(json.dumps({"modelProvider": "gemini"}) + "\n")
        os.replace(temporary, destination)
    except OSError as error:
        shutil.rmtree(temporary, ignore_errors=True)
        raise AOPError(f"could not prepare isolated Agy profile: {error}") from error


# A home at <root>/profiles/<name> gives Hermes <root> as its data root, where it
# finds the dependency store it installed under <root>/installs.
_HERMES_TASK_HOME = Path("hermes", "profiles", "aop")


def _link_hermes_dependency_store(source_home: Path, root: Path) -> None:
    """Point the task root's installs and tools at what the user's Hermes installed."""
    source_root = (
        source_home.parent.parent
        if source_home.parent.name == "profiles"
        else source_home
    )
    for name in ("installs", "tools"):
        store = source_root / name
        link = root / name
        if store.is_dir() and not (link.is_symlink() or link.exists()):
            link.symlink_to(store.resolve())


# Harnesses that can run with their own home and state under --native-state.
NATIVE_STATE_PROVIDERS = frozenset({"claude"})


_HERMES_SEED_DIRECTORIES = {
    "cron",
    "hooks",
    "local",
    "memories",
    "optional-mcps",
    "optional-skills",
    "plugins",
    "shared",
    "skills",
}
_HERMES_RUNTIME_FILES = {
    ".hermes_history",
    ".update_check",
    "active_profile",
    "auth.lock",
    "gateway.pid",
    "gateway_state.json",
    "hermes_state.db",
    "hermes_state.db-shm",
    "hermes_state.db-wal",
    "processes.json",
    "response_store.db",
    "response_store.db-shm",
    "response_store.db-wal",
    "state.db",
    "state.db-shm",
    "state.db-wal",
}


def _hermes_inference_provider(request: RunRequest) -> str | None:
    """The provider a Hermes run infers through: its override, else Hermes config."""
    if request.inference_provider is not None:
        return request.inference_provider
    model = _hermes_model_config(_hermes_source_home(dict(os.environ)))
    provider = model.get("provider") if model is not None else None
    return provider if isinstance(provider, str) else None


def _hermes_model_config(home: Path) -> dict[str, Any] | None:
    """The `model` section of a Hermes home's config: provider, default, base URL."""
    try:
        config = yaml.safe_load((home / "config.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return None
    model = config.get("model") if isinstance(config, dict) else None
    return model if isinstance(model, dict) else None


def _hermes_source_home(environment: dict[str, str]) -> Path:
    configured = environment.get("HERMES_HOME")
    if configured:
        return Path(configured).expanduser().resolve()
    default = Path(environment["HOME"]) / ".hermes"
    active_profile = default / "active_profile"
    try:
        active = active_profile.read_text().strip()
    except OSError:
        active = ""
    if active and active != "default":
        profile = default / "profiles" / active
        if profile.is_dir():
            return profile
    return default


def _prepare_hermes_home(
    source: Path, destination: Path, *, sealed: bool = False
) -> None:
    if destination.is_dir():
        return
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    temporary.mkdir(parents=True, mode=0o700)
    try:
        for entry in source.iterdir():
            target = temporary / entry.name
            if not sealed and entry.name in _HERMES_SEED_DIRECTORIES and entry.is_dir():
                shutil.copytree(entry, target, symlinks=True)
            elif (
                entry.is_file()
                and entry.name not in _HERMES_RUNTIME_FILES
                and (not sealed or entry.name == "auth.json")
            ):
                shutil.copy2(entry, target)
        if sealed:
            # Provider selection only, so the credentials reach their provider.
            model = _hermes_model_config(source)
            if model is not None:
                (temporary / "config.yaml").write_text(
                    yaml.safe_dump({"model": model}, sort_keys=True)
                )
        os.replace(temporary, destination)
    except OSError as error:
        shutil.rmtree(temporary, ignore_errors=True)
        raise AOPError(f"could not prepare isolated Hermes home: {error}") from error


def _parse_hermes_timestamp(value: object) -> float:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        timestamp = float(value)
        return timestamp / 1000 if timestamp > 10_000_000_000 else timestamp
    if not isinstance(value, str) or not value.strip():
        return 0.0
    try:
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _hermes_value_freshness(
    value: object, store_updated_at: float
) -> tuple[float, float]:
    # A failed request can update the store after copying an already-consumed
    # refresh token. Token lifecycle timestamps must therefore win first.
    refresh_times: list[float] = []
    obtained_times: list[float] = []

    def visit(item: object) -> None:
        if isinstance(item, dict):
            for key, nested in item.items():
                if key == "last_refresh":
                    refresh_times.append(_parse_hermes_timestamp(nested))
                elif key in {"obtained_at", "agent_key_obtained_at"}:
                    obtained_times.append(_parse_hermes_timestamp(nested))
                elif isinstance(nested, (dict, list)):
                    visit(nested)
        elif isinstance(item, list):
            for nested in item:
                visit(nested)

    visit(value)
    lifecycle_time = max(refresh_times or obtained_times or [0.0])
    return lifecycle_time, store_updated_at


def _hermes_entry_identity(entry: dict[str, object]) -> tuple[str, str, str]:
    identifier = entry.get("id")
    if isinstance(identifier, str) and identifier:
        return "id", identifier, ""
    source = entry.get("source")
    label = entry.get("label")
    return "source-label", str(source or ""), str(label or "")


def _merge_hermes_auth_stores(
    stores: Sequence[dict[str, object]],
) -> dict[str, object] | None:
    if not stores:
        return None
    ordered = sorted(
        stores,
        key=lambda store: _parse_hermes_timestamp(store.get("updated_at")),
    )
    merged: dict[str, object] = {}
    provider_freshness: dict[str, tuple[float, float]] = {}
    entry_freshness: dict[tuple[str, tuple[str, str, str]], tuple[float, float]] = {}

    for store in ordered:
        store_updated_at = _parse_hermes_timestamp(store.get("updated_at"))
        for key, value in store.items():
            if key not in {"providers", "credential_pool"}:
                merged[key] = value

        providers = store.get("providers")
        if isinstance(providers, dict):
            merged_providers = merged.setdefault("providers", {})
            if isinstance(merged_providers, dict):
                for provider, state in providers.items():
                    freshness = _hermes_value_freshness(state, store_updated_at)
                    if freshness >= provider_freshness.get(provider, (0.0, 0.0)):
                        merged_providers[provider] = state
                        provider_freshness[provider] = freshness

        pool = store.get("credential_pool")
        if not isinstance(pool, dict):
            continue
        merged_pool = merged.setdefault("credential_pool", {})
        if not isinstance(merged_pool, dict):
            continue
        for provider, entries in pool.items():
            if not isinstance(entries, list):
                continue
            merged_entries = merged_pool.setdefault(provider, [])
            if not isinstance(merged_entries, list):
                continue
            positions = {
                _hermes_entry_identity(entry): index
                for index, entry in enumerate(merged_entries)
                if isinstance(entry, dict)
            }
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                identity = _hermes_entry_identity(entry)
                key = provider, identity
                freshness = _hermes_value_freshness(entry, store_updated_at)
                position = positions.get(identity)
                if position is None:
                    positions[identity] = len(merged_entries)
                    merged_entries.append(entry)
                    entry_freshness[key] = freshness
                elif freshness >= entry_freshness.get(key, (0.0, 0.0)):
                    merged_entries[position] = entry
                    entry_freshness[key] = freshness
    return merged


def _load_hermes_auth(path: Path) -> dict[str, object] | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_hermes_auth(path: Path, value: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(f"{json.dumps(value, indent=2, sort_keys=True)}\n")
        temporary.chmod(0o600)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _reconcile_hermes_credentials(
    source_home: Path,
    task_home: Path,
    state_dir: Path,
) -> Path:
    shared_auth = state_dir / "shared-provider-state" / "hermes" / "auth.json"
    candidates = [source_home / "auth.json", shared_auth]
    # Recover a rotation even if AOP was interrupted before committing it.
    candidates.extend(state_dir.glob("provider-state/*/hermes/home/auth.json"))
    candidates.extend(state_dir.glob(f"provider-state/*/{_HERMES_TASK_HOME}/auth.json"))
    stores = []
    for path in candidates:
        store = _load_hermes_auth(path)
        if store is not None:
            stores.append(store)
    merged = _merge_hermes_auth_stores(stores)
    if merged is not None:
        _write_hermes_auth(shared_auth, merged)
        _write_hermes_auth(task_home / "auth.json", merged)
    return shared_auth


@contextmanager
def _hermes_runtime_environment(
    environment: dict[str, str],
) -> Iterator[dict[str, str]]:
    source_home = _hermes_source_home(environment)
    if not source_home.is_dir():
        raise AOPError(
            f"Hermes home does not exist: {source_home}; authenticate Hermes first"
        )
    provider_state = Path(environment["AOP_PROVIDER_STATE_DIR"])
    task_home = provider_state / _HERMES_TASK_HOME
    previous_home = provider_state / "hermes" / "home"
    if previous_home.is_dir() and not task_home.exists():
        task_home.parent.mkdir(parents=True, exist_ok=True)
        previous_home.rename(task_home)
    _prepare_hermes_home(source_home, task_home, sealed=_sealed(environment))
    _link_hermes_dependency_store(source_home, task_home.parent.parent)
    configured_state = environment.get("AOP_HERMES_SHARED_STATE_DIR")
    state_dir = (
        Path(configured_state) if configured_state else provider_state.parent.parent
    )
    lock_path = state_dir / "locks" / "hermes-credentials.lock"
    runtime_environment = environment.copy()
    runtime_environment["HERMES_HOME"] = os.fspath(task_home)
    # The task root shares the user's dependency store, so Hermes would treat
    # it as the installation's owner: finish pending updates, republish the
    # checkout's launchers through the task root, and restart. A task installs
    # and publishes nothing.
    runtime_environment["HERMES_DISABLE_LAZY_INSTALLS"] = "1"

    # Hermes has no separate auth path. Hold the lock for the complete turn so
    # two task-private homes cannot consume the same single-use refresh token.
    with exclusive_lock(lock_path, "Hermes credential state", blocking=True):
        shared_auth = _reconcile_hermes_credentials(source_home, task_home, state_dir)
        try:
            yield runtime_environment
        finally:
            task_auth = _load_hermes_auth(task_home / "auth.json")
            if task_auth is not None:
                _write_hermes_auth(shared_auth, task_auth)


ADMIT_TIMEOUT_SECONDS = 60.0


def admission_config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "aop" / "config.toml"


def _admit_command(explicit: str | None) -> tuple[str | None, str | None]:
    """The admission command and where it was set, most specific first.

    --admit-command, then AOP_ADMIT_COMMAND, then admit_command in the user's
    AOP config. An empty value at any level turns admission off from there.
    """
    if explicit is not None:
        return explicit, "--admit-command"
    if "AOP_ADMIT_COMMAND" in os.environ:
        return os.environ["AOP_ADMIT_COMMAND"], "AOP_ADMIT_COMMAND"
    path = admission_config_path()
    try:
        config = tomllib.loads(path.read_text())
    except FileNotFoundError:
        return None, None
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise AdmissionRefused(
            f"admission refused: could not read {path}: {error}",
            {"by": os.fspath(path), "exit_code": None},
        ) from error
    unknown = set(config) - {"admit_command"}
    command = config.get("admit_command")
    if unknown or (command is not None and not isinstance(command, str)):
        raise AdmissionRefused(
            f"admission refused: {path} may set only admit_command, as a string",
            {"by": os.fspath(path), "exit_code": None},
        )
    return command, (None if command is None else os.fspath(path))


def _backend(request: RunRequest) -> str | None:
    """The inference provider a run will spend, where AOP can tell."""
    if request.provider == "hermes":
        try:
            return _hermes_inference_provider(request)
        except AOPError:
            return None
    if request.provider == "opencode":
        prefix, separator, _ = (request.model or "").partition("/")
        return prefix if separator else None
    if request.provider == "dsh":
        return request.inference_provider or "deepseek-official"
    return request.inference_provider


def _credential_home(provider: str, environment: dict[str, str]) -> str | None:
    """The harness home a run's credentials come from, for admission commands."""
    homes: dict[str, Callable[[], Path | None]] = {
        "claude": lambda: _claude_source(environment)[0],
        "codex": lambda: _codex_source_home(environment),
        "cursor": lambda: _cursor_source_home(environment),
        "devin": lambda: _devin_source_data(environment),
        "grok": lambda: _grok_source_home(environment),
        "agy": lambda: _agy_source_dir(environment),
        "hermes": lambda: _hermes_source_home(environment),
        "muse": lambda: _muse_source_config(environment),
        "opencode": lambda: _opencode_source_config(environment),
        "zcode": lambda: zcode.source_home(environment),
    }
    try:
        home = homes[provider]() if provider in homes else None
    except (AOPError, OSError):
        return None
    return None if home is None else os.fspath(home)


def adapter_for(agent: str) -> AgentAdapter:
    if agent == "codex":
        return CodexAdapter()
    if agent == "claude":
        return ClaudeAdapter()
    if agent == "cursor":
        return CursorAdapter()
    if agent == "devin":
        return DevinAdapter()
    if agent == "dsh":
        return DeepSeekHarnessAdapter()
    if agent == "zcode":
        return ZcodeAdapter()
    if agent == "grok":
        return GrokAdapter()
    if agent == "opencode":
        return OpenCodeAdapter()
    if agent == "agy":
        return AgyAdapter()
    if agent == "hermes":
        return HermesAdapter()
    if agent == "muse":
        return MuseAdapter()
    raise AOPError(f"unknown agent: {agent}")


class AgentRunner:
    """Coordinate worktree selection, adapter execution, and durable records."""

    def __init__(
        self,
        manager: WorktreeManager,
        adapter: AgentAdapter | None = None,
    ):
        self.manager = manager
        self.adapter = adapter or CodexAdapter()
        self._adapter_was_explicit = adapter is not None
        self.store = RunStore(manager.state_dir / "runs")

    def run(
        self,
        *,
        task: str,
        prompt: str,
        base: str = "HEAD",
        model: str | None = None,
        inference_provider: str | None = None,
        effort: str | None = None,
        mode: str = "agent",
        profile: str = "edit",
        no_web: bool = False,
        timeout_seconds: float | None = None,
        artifacts: Sequence[str] = (),
        input_paths: Sequence[str | os.PathLike[str]] = (),
        system_prompt: str | None = None,
        tools: Sequence[str] | None = None,
        provider_base_url: str | None = None,
        allowed_urls: Sequence[str] = (),
        writable_workspace: bool = False,
        thinking_display: str | None = None,
        claude_settings: dict[str, Any] | None = None,
        prompt_parts: Sequence[PromptPart] | None = None,
        input_excludes: Sequence[str] = (),
        skip_external_links: bool = False,
        workdir: str | os.PathLike[str] | None = None,
        native_state: bool = False,
        reminders: str | None = None,
        admit_command: str | None = None,
    ) -> RunResult:
        self._validate_mode(mode)
        workdir = self._validated_workdir(workdir, profile)
        if native_state:
            if profile != "host":
                raise AOPError("--native-state applies only to the host profile")
            if self.adapter.provider not in NATIVE_STATE_PROVIDERS:
                raise AOPError(f"{self.adapter.provider} does not support --native-state")
        prompt_parts = self._validated_prompt_parts(prompt, prompt_parts)
        input_excludes = tuple(input_excludes)
        # Every input problem fails here, before any state is created.
        plan_inputs(
            input_paths,
            excludes=input_excludes,
            skip_external_links=skip_external_links,
            protected=self._state_roots(),
        )
        if writable_workspace and profile != "sealed":
            raise AOPError("--writable-workspace applies only to the sealed profile")
        if thinking_display is not None:
            if self.adapter.provider != "claude":
                raise AOPError(
                    f"{self.adapter.provider} does not support --thinking-display"
                )
            if thinking_display not in CLAUDE_THINKING_DISPLAYS:
                raise AOPError(
                    "--thinking-display must be one of: "
                    + ", ".join(CLAUDE_THINKING_DISPLAYS)
                )
        if claude_settings is not None:
            if self.adapter.provider != "claude":
                raise AOPError(
                    f"{self.adapter.provider} does not support --claude-settings"
                )
            if not isinstance(claude_settings, dict):
                raise AOPError("--claude-settings must be a JSON object")
        if self.adapter.provider == "muse":
            reminders = muse_reminders(
                reminders
                if reminders is not None
                else _profile_default(os.environ.get("AOP_MUSE_REMINDERS"), profile)
            )
        elif reminders is not None:
            raise AOPError(f"{self.adapter.provider} does not support --reminders")
        tools = self._validated_framing(system_prompt, tools, no_web)
        self._validate_provider_base_url(provider_base_url, profile)
        allowed_urls = tuple(allowed_urls)
        if allowed_urls and not no_web:
            raise AOPError("--allow-url requires --no-web; other runs are not filtered")
        if allowed_urls and profile == "host":
            raise AOPError("--allow-url needs a sandboxed profile, not host")
        for url in allowed_urls:
            egress.endpoint(url)
        self._validate_inference_provider(inference_provider, model)
        if profile not in PROFILES:
            raise AOPError(f"unknown execution profile: {profile}")
        self._validate_no_web(no_web, mode, profile)
        self._validate_adapter_installation()
        model, effort = self.adapter.normalize_options(model, effort)
        request = self._request(
            task=task,
            prompt=prompt,
            base=base,
            model=model,
            inference_provider=inference_provider,
            effort=effort,
            mode=mode,
            profile=profile,
            no_web=no_web,
            timeout_seconds=timeout_seconds,
            artifacts=artifacts,
            system_prompt=system_prompt,
            tools=tools,
            provider_base_url=provider_base_url,
            allowed_urls=allowed_urls,
            writable_workspace=writable_workspace,
            thinking_display=thinking_display,
            claude_settings=claude_settings,
            prompt_parts=prompt_parts,
            input_excludes=input_excludes,
            skip_external_links=skip_external_links,
            workdir=workdir,
            native_state=native_state,
            reminders=reminders,
        )
        request = self._admitted(request, admit_command)
        worktree = (
            Worktree(task=task, path=Path(workdir), head="")
            if workdir is not None
            else self._create_sealed_workspace(request.run_id)
            if profile == "sealed"
            else self._get_or_create_worktree(task, base)
        )
        if self.adapter.provider == "codex":
            source_home = _codex_source_home(os.environ)
            inference_provider, model, route = resolve_codex_route(
                self.adapter.binary,
                source_home,
                worktree.path,
                inference_provider,
                model,
                os.environ,
            )
            request = replace(
                request,
                model=model,
                inference_provider=inference_provider,
                inference_route=route,
            )
        return self._execute(request, worktree, input_paths=input_paths)

    def resume(
        self,
        *,
        run_id: str,
        prompt: str,
        timeout_seconds: float | None = None,
        artifacts: Sequence[str] = (),
        input_paths: Sequence[str | os.PathLike[str]] | None = None,
        prompt_parts: Sequence[PromptPart] | None = None,
        admit_command: str | None = None,
        _task_lock_held: bool = False,
    ) -> RunResult:
        parent_request = self.store.load_request(run_id)
        parent_result = self.store.load_result(run_id)
        if parent_request.provider != self.adapter.provider:
            if self._adapter_was_explicit:
                raise AOPError(
                    f"run uses {parent_request.provider}, not {self.adapter.provider}"
                )
            self.adapter = adapter_for(parent_request.provider)
        self._validate_mode(parent_request.mode)
        prompt_parts = self._validated_prompt_parts(prompt, prompt_parts)
        self._validate_no_web(
            parent_request.no_web, parent_request.mode, parent_request.profile
        )
        self._validate_provider_base_url(
            parent_request.provider_base_url, parent_request.profile
        )
        self._validate_adapter_installation()
        if not parent_result.session_id:
            raise AOPError(f"run has no resumable agent session: {run_id}")
        _task_lock_held = _task_lock_held or (
            os.environ.get("AOP_TASK_LOCK_HELD") == parent_request.task
        )
        if parent_request.profile == "sealed":
            workspace_record = parent_request.effective_policy.get("workspace", {})
            workspace_path = workspace_record.get("controller_path")
            if not isinstance(workspace_path, str):
                raise AOPError("sealed run is missing its controller workspace path")
            path = Path(workspace_path).resolve()
            sealed_root = (self.manager.sealed_runtime_dir / "sealed").resolve()
            if not path.is_relative_to(sealed_root) or not path.is_dir():
                raise AOPError("sealed run workspace is missing or outside AOP state")
            worktree = Worktree(task=parent_request.run_id, path=path, head="")
        elif parent_request.workdir is not None:
            path = Path(self._validated_workdir(parent_request.workdir, "host"))
            worktree = Worktree(task=parent_request.task, path=path, head="")
        else:
            worktree = self.manager.get(parent_request.task)
        if parent_request.profile == "sealed" and input_paths is None:
            snapshot_root = parent_request.effective_policy.get("controller", {}).get(
                "input_snapshot"
            )
            if not isinstance(snapshot_root, str):
                raise AOPError("sealed run is missing its controller input snapshot")
            resolved_snapshot = Path(snapshot_root).resolve()
            snapshots_root = (self.manager.state_dir / "snapshots").resolve()
            if (
                not resolved_snapshot.is_relative_to(snapshots_root)
                or not resolved_snapshot.is_dir()
            ):
                raise AOPError(
                    "sealed run input snapshot is missing or outside AOP state"
                )
            inherited_inputs = tuple(
                os.fspath(resolved_snapshot / Path(item.mounted_path).name)
                for item in parent_request.inputs
            )
            for item, inherited in zip(
                parent_request.inputs, inherited_inputs, strict=True
            ):
                kind, files = _inspect_read_path(Path(inherited))
                if kind != item.kind or _read_path_digest(kind, files) != item.sha256:
                    raise AOPError(
                        f"sealed input snapshot changed since run {parent_request.run_id}"
                    )
            input_provenance = tuple(item.source_path for item in parent_request.inputs)
        else:
            inherited_inputs = tuple(item.source_path for item in parent_request.inputs)
            input_provenance = None
        selected_inputs = (
            inherited_inputs if input_paths is None else tuple(input_paths)
        )
        if parent_request.inference_route is not None:
            verify_codex_route(
                parent_request.inference_route, parent_request.model, os.environ
            )
        request = self._request(
            task=parent_request.task,
            prompt=prompt,
            base=parent_request.base,
            model=parent_request.model,
            inference_provider=parent_request.inference_provider,
            inference_route=parent_request.inference_route,
            effort=parent_request.effort,
            mode=parent_request.mode,
            profile=parent_request.profile,
            no_web=parent_request.no_web,
            timeout_seconds=(
                timeout_seconds
                if timeout_seconds is not None
                else parent_request.timeout_seconds
            ),
            session_id=parent_result.session_id,
            parent_run_id=run_id,
            artifacts=artifacts,
            system_prompt=parent_request.system_prompt,
            tools=parent_request.tools,
            provider_base_url=parent_request.provider_base_url,
            allowed_urls=parent_request.allowed_urls,
            writable_workspace=parent_request.writable_workspace,
            thinking_display=parent_request.thinking_display,
            claude_settings=parent_request.claude_settings,
            prompt_parts=prompt_parts,
            input_excludes=parent_request.input_excludes,
            skip_external_links=parent_request.skip_external_links,
            workdir=parent_request.workdir,
            native_state=parent_request.native_state,
            reminders=parent_request.reminders,
        )
        request = self._admitted(request, admit_command)
        return self._execute(
            request,
            worktree,
            input_paths=selected_inputs,
            input_provenance=input_provenance,
            task_lock_held=_task_lock_held,
        )

    def _admitted(self, request: RunRequest, command: str | None) -> RunRequest:
        """Ask the admission command whether this run may start.

        The command comes from --admit-command or AOP_ADMIT_COMMAND; an empty
        value means no admission. It receives the run as JSON on stdin and as
        AOP_ADMIT_* variables, and exit status 0 admits the run. Anything
        else, including a command that cannot run or does not finish in time,
        refuses it before any task state exists.
        """
        command, source = _admit_command(command)
        if command is None:
            return request
        if not command.strip():
            # An explicit opt-out stays visible in the run's records.
            return replace(request, admission={"skipped": True, "by": source})
        route = {
            "run_id": request.run_id,
            "parent_run_id": request.parent_run_id,
            "session_id": request.session_id,
            "agent": request.provider,
            "model": request.model,
            "effort": request.effort,
            "inference_provider": request.inference_provider,
            "profile": request.profile,
            "task": request.task,
            "workdir": request.workdir,
            # The run's environment is a copy of this one, and its credentials
            # are seeded from this home.
            "credential_home": _credential_home(request.provider, dict(os.environ)),
            "backend": _backend(request),
            "timeout_seconds": request.timeout_seconds,
        }
        environment = {
            **os.environ,
            # stdin carries every field in full; the variables are a
            # convenience, bounded so no value can exceed the exec limits.
            **{
                f"AOP_ADMIT_{key.upper()}": "" if value is None else str(value)[:4096]
                for key, value in route.items()
            },
        }
        try:
            argv = shlex.split(command)
            completed = subprocess.run(
                argv,
                input=json.dumps(route),
                capture_output=True,
                text=True,
                env=environment,
                timeout=ADMIT_TIMEOUT_SECONDS,
            )
            exit_code, stdout, stderr = (
                completed.returncode, completed.stdout, completed.stderr
            )
        except (OSError, ValueError) as error:
            exit_code, stdout, stderr = None, "", str(error)
        except subprocess.TimeoutExpired:
            exit_code, stdout = None, ""
            stderr = f"did not finish within {ADMIT_TIMEOUT_SECONDS:g} seconds"
        decision = {
            "by": source,
            "command": command,
            "exit_code": exit_code,
            "stdout": stdout.strip()[-4000:],
            "stderr": stderr.strip()[-4000:],
        }
        if exit_code != 0:
            reason = decision["stdout"] or decision["stderr"] or f"exit status {exit_code}"
            raise AdmissionRefused(
                f"admission refused by {command!r}: {reason.splitlines()[-1]}", decision
            )
        return replace(request, admission=decision)

    def _execute(
        self,
        request: RunRequest,
        worktree: Worktree,
        *,
        input_paths: Sequence[str | os.PathLike[str]],
        input_provenance: Sequence[str] | None = None,
        task_lock_held: bool = False,
    ) -> RunResult:
        if task_lock_held:
            return self._execute_unlocked(
                request, worktree, input_paths, input_provenance=input_provenance
            )
        with exclusive_lock(
            task_lock_path(self.manager.state_dir, request.task),
            f"task {request.task}",
        ):
            return self._execute_unlocked(
                request, worktree, input_paths, input_provenance=input_provenance
            )

    def _execute_unlocked(
        self,
        request: RunRequest,
        worktree: Worktree,
        input_paths: Sequence[str | os.PathLike[str]],
        *,
        input_provenance: Sequence[str] | None = None,
    ) -> RunResult:
        parent_controller: dict[str, object] = {}
        if (request.profile == "sealed" or request.no_web) and request.parent_run_id:
            parent = self.store.load_request(request.parent_run_id)
            parent_controller = parent.effective_policy.get("controller", {})
        state_key = (
            request.run_id
            if request.profile == "sealed"
            else f"{request.task}/no-web"
            if request.no_web
            else request.task
        )
        runtime_dir = (
            self.manager.sealed_runtime_dir
            if request.profile == "sealed"
            else self.manager.state_dir
        )
        runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        runtime_dir.parent.chmod(0o700)
        runtime_dir.chmod(0o700)
        recorded_scratch = parent_controller.get("scratch")
        scratch_dir = (
            Path(recorded_scratch)
            if isinstance(recorded_scratch, str)
            else runtime_dir / "scratch" / state_key
        )
        scratch_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        scratch_dir.parent.chmod(0o700)
        scratch_dir.chmod(0o700)
        snapshots_root = self.manager.state_dir / "snapshots"
        snapshots_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        snapshots_root.chmod(0o700)
        input_dir = snapshots_root / request.run_id
        input_dir.mkdir(mode=0o700)
        input_dir.chmod(0o700)
        input_projection_root: Path | None = None
        if request.profile == "sealed":
            projections_root = (runtime_dir / "input-projections").resolve()
            recorded_projection_root = parent_controller.get("input_projection_root")
            if isinstance(recorded_projection_root, str):
                input_projection_root = Path(recorded_projection_root).resolve()
                if (
                    not input_projection_root.is_relative_to(projections_root)
                    or not input_projection_root.is_dir()
                ):
                    raise AOPError(
                        "sealed run input projection is missing or outside AOP runtime"
                    )
            else:
                input_projection_root = projections_root / state_key
            input_projection = input_projection_root / request.run_id
        else:
            input_projection = input_dir
        output_dir = scratch_dir / "outputs" / request.run_id
        output_dir.mkdir(parents=True, exist_ok=False)
        if parent_controller:
            recorded_state = parent_controller.get("provider_state")
            if not isinstance(recorded_state, str):
                raise AOPError("sealed run is missing its controller state path")
            provider_state = Path(recorded_state)
        else:
            provider_state = runtime_dir / "provider-state" / state_key
        provider_state.mkdir(parents=True, exist_ok=True, mode=0o700)
        provider_state.chmod(0o700)
        (provider_state / "home").mkdir(exist_ok=True, mode=0o700)
        recorded_cache = parent_controller.get("cache")
        if request.profile == "sealed":
            cache_dir = (
                Path(recorded_cache)
                if isinstance(recorded_cache, str)
                else runtime_dir / "sealed-cache" / state_key
            )
            cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            cache_dir.parent.chmod(0o700)
            cache_dir.chmod(0o700)
        else:
            cache_dir = self.manager.cache_dir
            cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        declared_inputs = _prepare_inputs(
            plan_inputs(
                input_paths,
                excludes=request.input_excludes,
                skip_external_links=request.skip_external_links,
                protected=self._state_roots() if input_provenance is None else (),
            ),
            input_dir,
            guest_paths=request.profile != "host",
            provenance=input_provenance,
        )
        effective_policy = resolve_policy(
            request.profile,
            provider=request.provider,
            no_web=request.no_web,
            workspace_host_path=(
                worktree.path if request.profile in {"edit", "review", "host"} else None
            ),
            input_names=tuple(Path(item.mounted_path).name for item in declared_inputs),
        ).to_dict()
        effective_policy["workspace"]["controller_path"] = os.fspath(worktree.path)
        if request.workdir is not None:
            # The harness runs in the caller's directory, not a task worktree.
            effective_policy["workspace"]["content"] = "caller-directory"
            effective_policy["working_directory"] = request.workdir
        if request.native_state:
            effective_policy["state"] = "harness-native"
        if request.writable_workspace:
            effective_policy["workspace"]["writable"] = True
            effective_policy["writable_paths"] = [
                "/workspace",
                *effective_policy["writable_paths"],
            ]
            effective_policy["writable_path_scopes"]["/workspace"] = "session-private"
        controller_policy = {
            "provider_state": os.fspath(provider_state),
            "scratch": os.fspath(scratch_dir),
            "cache": os.fspath(cache_dir),
            "input_snapshot": os.fspath(input_dir),
        }
        if input_projection_root is not None:
            controller_policy["input_projection"] = os.fspath(input_projection)
            controller_policy["input_projection_root"] = os.fspath(
                input_projection_root
            )
        effective_policy["controller"] = controller_policy
        effective_policy["provider_runtime"] = provider_runtime_record(self.adapter)
        if request.provider == "codex" and request.no_web:
            codex_cwd = (
                os.fspath(worktree.path) if request.profile == "host" else "/workspace"
            )
            codex_writable_roots = (
                [] if request.profile == "host" else list(_CODEX_GUEST_WRITABLE_ROOTS)
            )
            codex_config = _codex_no_web_config(
                request.profile, codex_cwd, codex_writable_roots
            )
            effective_policy["model_capabilities"]["permission_profile"] = {
                "id": _CODEX_NO_WEB_PERMISSION_PROFILE,
                **codex_config["permissions"][_CODEX_NO_WEB_PERMISSION_PROFILE],
                "active_profile_validation": "required",
            }
        effective_policy["instruction_sources"] = (
            []
            if effective_policy["instructions"]["inherited_local"] == "none"
            else _instruction_sources(request, worktree, os.environ)
        )
        effective_policy["environment"]["inherited_names"] = sorted(
            (
                os.environ.keys()
                if request.profile == "host"
                else _filtered_environment(os.environ).keys()
            )
        )
        if request.inference_route is not None:
            credential = request.inference_route.credential_env
            if request.profile != "host":
                effective_policy["environment"]["credential_names"] = [credential]
                allowed = set(effective_policy["environment"]["allowed_names"])
                allowed.difference_update(_AUTH_ENV_NAMES)
                allowed.add(credential)
                effective_policy["environment"]["allowed_names"] = sorted(allowed)
                inherited = set(effective_policy["environment"]["inherited_names"])
                inherited.difference_update(_AUTH_ENV_NAMES)
                inherited.add(credential)
                effective_policy["environment"]["inherited_names"] = sorted(inherited)
            if request.no_web:
                capabilities = effective_policy["model_capabilities"]
                enforcement = capabilities.get("enforcement", [])
                capabilities["enforcement"] = [
                    "AOP projected provider-only Codex config"
                    if item == "codex --ignore-user-config"
                    else item
                    for item in enforcement
                ]
        egress_endpoints = None
        if request.no_web and request.profile != "host":
            egress_endpoints = egress.allowed_endpoints(
                request.provider,
                [
                    *request.allowed_urls,
                    *filter(None, [request.provider_base_url]),
                ],
                _hermes_inference_provider(request)
                if request.provider == "hermes"
                else request.inference_provider or "deepseek-official"
                if request.provider == "dsh"
                else None,
            )
            effective_policy["network"] = {
                "mode": "allowlist",
                "isolation": "network-namespace",
                "allowed_endpoints": egress_endpoints,
                "forwarded_loopback_endpoints": egress.forwarded_endpoints(
                    egress_endpoints
                ),
                "log": "network.jsonl",
                "possible_context_channels": [
                    "allowed-endpoints",
                    "provider-account-state",
                ],
            }
            effective_policy["model_capabilities"]["enforcement"] = [
                *effective_policy["model_capabilities"].get("enforcement", []),
                "AOP network namespace with an allowlisted egress proxy",
            ]
        request = replace(
            request,
            prompt=_run_prompt(
                request.prompt,
                declared_inputs,
                request.artifacts,
                Path("/output") if request.profile != "host" else output_dir,
                inputs_read_only=request.profile != "host",
            ),
            inputs=declared_inputs,
            effective_policy=effective_policy,
        )
        environment = os.environ.copy()
        environment.update(
            {
                "AOP_ROOT": os.fspath(self.manager.root),
                "AOP_TASK": (
                    request.run_id if request.profile == "sealed" else request.task
                ),
                "AOP_WORKTREE": os.fspath(worktree.path),
                "AOP_CACHE_DIR": os.fspath(cache_dir),
                "AOP_PROVIDER_STATE_DIR": os.fspath(provider_state),
                "AOP_SCRATCH_DIR": os.fspath(scratch_dir),
                "AOP_TMP_DIR": os.fspath(
                    scratch_dir / "tmp"
                    if request.profile == "sealed"
                    else self.manager.task_tmp_dir(state_key)
                ),
                "AOP_INPUT_DIR": os.fspath(input_projection),
                "AOP_OUTPUT_DIR": os.fspath(output_dir),
                "AOP_RUN_ID": request.run_id,
                "AOP_PROFILE": request.profile,
            }
        )
        if request.provider == "hermes":
            environment["AOP_HERMES_SHARED_STATE_DIR"] = os.fspath(
                self.manager.state_dir
            )
            environment.pop("HERMES_NO_TOOLS", None)
            if request.mode == "participant":
                environment.pop("HERMES_KANBAN_TASK", None)
        if request.provider == "agy":
            _prepare_agy_dir(
                _agy_source_dir(environment),
                provider_state / "agy" / "gemini",
                sealed=request.profile == "sealed",
            )
        request.effective_policy["prompt_transport"] = prompt_transport.TRANSPORTS[
            request.provider
        ]
        run_dir = self.store.create(request)
        # Printed at once, so a caller can link the run to its task even if
        # AOP is killed before it reports.
        print(
            f"aop: run_id={request.run_id} started task={request.task}",
            file=sys.stderr,
            flush=True,
        )
        if request.inputs:
            input_manifest = input_dir / "manifest.json"
            guest_manifest = {
                "schema_version": 1,
                "inputs": [
                    {key: value for key, value in item.items() if key != "source_path"}
                    for item in request.to_dict()["inputs"]
                ],
            }
            self.store.write_json(
                run_dir / "input-manifest.json",
                {"schema_version": 1, "inputs": request.to_dict()["inputs"]},
            )
            self.store.write_json(input_manifest, guest_manifest)
        _make_snapshot_private(input_dir)
        if input_projection != input_dir:
            input_projection_root.mkdir(parents=True, exist_ok=True, mode=0o700)
            input_projection_root.parent.chmod(0o700)
            input_projection_root.chmod(0o700)
            shutil.copytree(input_dir, input_projection)
            _make_snapshot_private(input_projection)
        if request.inputs:
            environment["AOP_INPUT_MANIFEST"] = os.fspath(
                input_projection / "manifest.json"
            )
        try:
            with contextlib.ExitStack() as stack:
                if egress_endpoints is not None:
                    socket_dir = Path(
                        tempfile.mkdtemp(prefix="aop-egress-", dir=_socket_parent())
                    )
                    stack.callback(shutil.rmtree, socket_dir, ignore_errors=True)
                    socket_path = socket_dir / "egress.sock"
                    stack.enter_context(
                        egress.EgressProxy(
                            socket_path, egress_endpoints, run_dir / "network.jsonl"
                        )
                    )
                    environment["AOP_EGRESS_SOCKET"] = os.fspath(socket_path)
                    environment["AOP_EGRESS_FORWARDS"] = ",".join(
                        egress.forwarded_endpoints(egress_endpoints)
                    )
                started_at = _now()
                try:
                    result = self.adapter.execute(
                        request, worktree, run_dir, environment
                    )
                except RunInterrupted as interruption:
                    # An adapter with its own protocol loop stopped the harness
                    # and passed the interruption on, so nothing was parsed.
                    result = _interrupted_result(
                        request, run_dir, started_at, interruption.signal_name
                    )
        finally:
            if input_projection != input_dir:
                shutil.rmtree(input_projection)
        result = replace(
            result,
            inference_provider=request.inference_provider or result.inference_provider,
            inference_route=request.inference_route,
            inputs=request.inputs,
            interrupted=_interrupted_by,
            project_dir=(
                request.workdir
                if request.workdir is not None
                else None
                if request.profile == "sealed"
                else os.fspath(self.manager.root)
            ),
        )
        if _interrupted_by is not None:
            result = replace(
                result,
                error=f"interrupted by {_interrupted_by}",
                # What the run used before the signal is a lower bound.
                accounting_status=(
                    "partial" if result.usage is not None else "unavailable"
                ),
            )
        if result.succeeded and request.artifacts:
            result = _archive_artifacts(result, request.artifacts, output_dir, run_dir)
        return self.store.write_result(run_dir, result)

    def _request(
        self,
        *,
        task: str,
        prompt: str,
        base: str,
        model: str | None,
        inference_provider: str | None,
        effort: str | None,
        mode: str,
        profile: str,
        no_web: bool,
        timeout_seconds: float | None,
        inference_route: InferenceRoute | None = None,
        session_id: str | None = None,
        parent_run_id: str | None = None,
        artifacts: Sequence[str] = (),
        system_prompt: str | None = None,
        tools: tuple[str, ...] | None = None,
        provider_base_url: str | None = None,
        allowed_urls: tuple[str, ...] = (),
        writable_workspace: bool = False,
        thinking_display: str | None = None,
        claude_settings: dict[str, Any] | None = None,
        prompt_parts: tuple[PromptPart, ...] | None = None,
        input_excludes: tuple[str, ...] = (),
        skip_external_links: bool = False,
        workdir: str | None = None,
        native_state: bool = False,
        reminders: str | None = None,
    ) -> RunRequest:
        return RunRequest(
            run_id=str(uuid.uuid4()),
            provider=self.adapter.provider,
            mode=mode,
            task=task,
            prompt=prompt,
            base=base,
            model=model,
            inference_provider=inference_provider,
            inference_route=inference_route,
            effort=effort,
            profile=profile,
            no_web=no_web,
            effective_policy={},
            timeout_seconds=timeout_seconds,
            session_id=session_id,
            parent_run_id=parent_run_id,
            artifacts=normalize_artifacts(artifacts),
            inputs=(),
            created_at=_now(),
            system_prompt=system_prompt,
            tools=tools,
            provider_base_url=provider_base_url,
            allowed_urls=allowed_urls,
            writable_workspace=writable_workspace,
            thinking_display=thinking_display,
            claude_settings=claude_settings,
            prompt_parts=prompt_parts,
            input_excludes=input_excludes,
            skip_external_links=skip_external_links,
            workdir=workdir,
            native_state=native_state,
            reminders=reminders,
        )

    @staticmethod
    def _validated_workdir(
        workdir: str | os.PathLike[str] | None, profile: str
    ) -> str | None:
        if workdir is None:
            return None
        if profile != "host":
            raise AOPError("--workdir applies only to the host profile")
        path = Path(workdir).expanduser().resolve()
        if not path.is_dir():
            raise AOPError(f"--workdir is not a directory: {path}")
        return os.fspath(path)

    def _state_roots(self) -> tuple[Path, ...]:
        """AOP's own state, which no input snapshot may copy into itself."""
        return (self.manager.state_dir, self.manager.sealed_runtime_dir)

    def _validate_provider_base_url(self, url: str | None, profile: str) -> None:
        variable = PROVIDER_BASE_URL_VARIABLES.get(self.adapter.provider)
        if url is None:
            # A base URL the run would silently drop is ambiguous: the caller
            # may believe the run cannot reach the default endpoint.
            if variable and profile != "host" and os.environ.get(variable):
                raise AOPError(
                    f"{variable} is set but AOP does not pass it to {profile} runs; "
                    "pass --provider-base-url to use it, or unset it"
                )
            return
        if variable is None:
            raise AOPError(
                f"{self.adapter.provider} does not support --provider-base-url"
            )
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise AOPError(f"--provider-base-url must be an http(s) URL: {url!r}")

    def _validated_prompt_parts(
        self, prompt: str, parts: Sequence[PromptPart] | None
    ) -> tuple[PromptPart, ...] | None:
        if self.adapter.provider == "devin" and prompt.lstrip().startswith("/"):
            # Devin's ACP server runs such a prompt as a slash command and ends
            # the session at once, with no model request and no export.
            raise AOPError(
                "Devin reads a prompt that starts with '/' as a slash command and "
                "ends the session without sending it to the model; start the "
                "prompt with other text"
            )
        if parts is None:
            return None
        if self.adapter.provider != "claude":
            raise AOPError(f"{self.adapter.provider} does not support --prompt-parts")
        parts = tuple(parts)
        if not parts or any(part.chars <= 0 for part in parts):
            raise AOPError("--prompt-parts needs at least one part, none of them empty")
        if sum(part.chars for part in parts) != len(prompt):
            raise AOPError("prompt parts do not add up to the prompt")
        # Anthropic accepts four cache marks per request, and Claude Code
        # places three: two on its system prompt and one on the context it
        # appends after the prompt.
        if sum(part.cache for part in parts) > 1:
            raise AOPError(
                "Claude allows one cached prompt part; Claude Code uses the other marks"
            )
        return parts

    def _validated_framing(
        self, system_prompt: str | None, tools: Sequence[str] | None, no_web: bool
    ) -> tuple[str, ...] | None:
        if system_prompt is None and tools is None:
            return None
        if self.adapter.provider != "claude":
            raise AOPError(
                f"{self.adapter.provider} does not support --system-prompt or --tools"
            )
        if tools is None:
            return None
        tools = tuple(tools)
        if any(not tool or "," in tool or tool != tool.strip() for tool in tools):
            raise AOPError(f"invalid tool list: {', '.join(tools)!r}")
        outside = set(tools) - set(CLAUDE_NO_WEB_TOOLS)
        if no_web and outside:
            raise AOPError(
                "--no-web allows only these Claude tools: "
                f"{', '.join(CLAUDE_NO_WEB_TOOLS)}; got {', '.join(sorted(outside))}"
            )
        return tools

    def _validate_mode(self, mode: str) -> None:
        if mode not in {"agent", "participant"}:
            raise AOPError(f"unknown agent mode: {mode}")
        if mode not in self.adapter.modes:
            raise AOPError(f"{self.adapter.provider} does not support {mode} mode")

    def _validate_adapter_installation(self) -> None:
        validate = getattr(self.adapter, "validate_installation", None)
        if callable(validate):
            validate()

    def _validate_no_web(self, no_web: bool, mode: str, profile: str) -> None:
        if no_web and mode == "participant":
            raise AOPError("--no-web is not supported with participant mode")
        resolve_policy(profile, provider=self.adapter.provider, no_web=no_web)

    def _validate_inference_provider(
        self, inference_provider: str | None, model: str | None
    ) -> None:
        if inference_provider is None:
            return
        if self.adapter.provider not in {"codex", "hermes", "dsh"}:
            raise AOPError(
                f"{self.adapter.provider} does not support --provider overrides"
            )
        if model is None:
            raise AOPError(
                f"{self.adapter.provider} --provider requires an explicit --model"
            )

    def _get_or_create_worktree(self, task: str, base: str) -> Worktree:
        for worktree in self.manager.list():
            if worktree.task == task:
                return worktree
        return self.manager.create(task, base)

    def _create_sealed_workspace(self, run_id: str) -> Worktree:
        path = self.manager.sealed_runtime_dir / "sealed" / run_id / "workspace"
        path.mkdir(parents=True, mode=0o700)
        self.manager.sealed_runtime_dir.chmod(0o700)
        (self.manager.sealed_runtime_dir / "sealed").chmod(0o700)
        path.parent.chmod(0o700)
        return Worktree(task=run_id, path=path, head="")


def provider_runtime_record(adapter: AgentAdapter) -> dict[str, object]:
    binary = getattr(adapter, "binary", None)
    if not isinstance(binary, str):
        return {"executable": None, "sha256": None}
    resolved_name = shutil.which(binary)
    if resolved_name is None:
        return {"executable": binary, "sha256": None}
    executable = Path(resolved_name).resolve()
    try:
        with executable.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        digest = None
    return {
        "executable": os.fspath(executable),
        "guest_root": "/runtime/provider",
        "sha256": digest,
    }


def _instruction_sources(
    request: RunRequest,
    worktree: Worktree,
    environment: dict[str, str],
) -> list[dict[str, object]]:
    if request.profile == "sealed":
        return []
    candidates: list[Path] = []
    if request.provider == "codex":
        source = _codex_source_home(environment)
        if source:
            candidates.extend(
                source / name for name in ("config.toml", "rules", "skills")
            )
    elif request.provider == "claude":
        config, settings = _claude_source(environment)
        candidates.extend([settings, config / "settings.json"])
    elif request.provider == "cursor":
        home = _cursor_source_home(environment)
        candidates.extend(
            home / name for name in ("skills", "skills-cursor", "plugins", "policies")
        )
    elif request.provider == "devin":
        config = _devin_source_config(environment)
        if config:
            candidates.append(config)
    elif request.provider == "opencode":
        config = _opencode_source_config(environment)
        if config:
            candidates.extend(
                entry
                for entry in config.iterdir()
                if entry.name not in _OPENCODE_CONFIG_RUNTIME_NAMES
            )
    elif request.provider == "agy":
        candidates.append(_agy_source_dir(environment) / "config")
    elif request.provider == "grok":
        source = _grok_source_home(environment)
        if source:
            candidates.extend(
                source / name
                for name in (
                    "AGENTS.md",
                    "agents",
                    "commands",
                    "config.toml",
                    "hooks",
                    "personas",
                    "plugins",
                    "rules",
                    "settings.json",
                    "skills",
                    "workflows",
                )
            )
    elif request.provider == "zcode":
        source = zcode.source_home(environment)
        candidates.extend(source / name for name in ("AGENTS.md", "skills", "commands", "plugins", "workflows"))
        candidates.extend(worktree.path / name for name in ("zcode.json", ".zcode/config.json"))
    elif request.provider == "hermes":
        home = _hermes_source_home(environment)
        candidates.extend(home / name for name in sorted(_HERMES_SEED_DIRECTORIES))
    elif request.provider == "muse":
        config = _muse_source_config(environment)
        candidates.extend(
            config / name
            for name in ("AGENTS.md", "CLAUDE.md", "settings.json", "skills", "workflows")
        )
    candidates.extend(worktree.path / name for name in ("AGENTS.md", "CLAUDE.md"))
    records = []
    for candidate in candidates:
        record = _path_provenance(candidate)
        if record is not None:
            records.append(record)
    return sorted(records, key=lambda record: str(record["source_path"]))


def _path_provenance(path: Path) -> dict[str, object] | None:
    try:
        status = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(status.st_mode):
        target = os.readlink(path).encode()
        return {
            "source_path": os.fspath(path),
            "kind": "symlink",
            "sha256": hashlib.sha256(target).hexdigest(),
        }
    if stat.S_ISREG(status.st_mode):
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        return {"source_path": os.fspath(path), "kind": "file", "sha256": digest}
    if not stat.S_ISDIR(status.st_mode):
        return None
    digest = hashlib.sha256(b"aop-instruction-directory-v1\0")
    files = 0
    for directory, names, filenames in os.walk(path):
        names[:] = sorted(
            name for name in names if not (Path(directory) / name).is_symlink()
        )
        for name in sorted(filenames):
            source = Path(directory) / name
            if source.is_symlink() or not source.is_file():
                continue
            relative = source.relative_to(path).as_posix().encode()
            digest.update(len(relative).to_bytes(8, "big"))
            digest.update(relative)
            with source.open("rb") as handle:
                digest.update(hashlib.file_digest(handle, "sha256").digest())
            files += 1
    return {
        "source_path": os.fspath(path),
        "kind": "directory",
        "files": files,
        "sha256": digest.hexdigest(),
    }


ARTIFACT_ALTERNATIVES = "|"


def artifact_alternatives(declaration: str) -> tuple[str, ...]:
    """The paths a declaration accepts: one, or alternatives such as "a.svg|a.png"."""
    return tuple(declaration.split(ARTIFACT_ALTERNATIVES))


def normalize_artifacts(artifacts: Sequence[str]) -> tuple[str, ...]:
    """Validate artifact declarations; "a|b" declares alternatives, of which at
    least one must be written."""
    normalized: list[str] = []
    paths: list[str] = []
    for declaration in artifacts:
        alternatives = []
        for value in artifact_alternatives(declaration):
            if not value:
                raise AOPError("artifact path must not be empty")
            if "\0" in value:
                raise AOPError("artifact path must not contain a null byte")
            path = PurePosixPath(value)
            if path.is_absolute() or path == PurePosixPath(".") or ".." in path.parts:
                raise AOPError(f"artifact path must be relative and contained: {value}")
            logical_path = path.as_posix()
            if logical_path in paths:
                raise AOPError(f"duplicate artifact path: {logical_path}")
            for existing in map(PurePosixPath, paths):
                if path in existing.parents or existing in path.parents:
                    raise AOPError(
                        f"overlapping artifact paths: {existing.as_posix()} and {logical_path}"
                    )
            paths.append(logical_path)
            alternatives.append(logical_path)
        normalized.append(ARTIFACT_ALTERNATIVES.join(alternatives))
    return tuple(normalized)


@dataclass(frozen=True)
class InputPlan:
    """One declared input, checked and resolved before anything is copied."""

    source: Path
    alias: str
    # (path relative to the input, host file to copy); empty for a file input.
    entries: tuple[tuple[str, Path], ...]
    excluded: tuple[str, ...]
    links: tuple[dict[str, str], ...]


def plan_inputs(
    values: Sequence[str | os.PathLike[str]],
    *,
    excludes: Sequence[str] = (),
    skip_external_links: bool = False,
    protected: Sequence[Path] = (),
) -> tuple[InputPlan, ...]:
    """Check every input as a run would, without copying.

    Directories under `protected` (AOP's own state) are left out of any input
    that contains them. A symlink whose target lies inside its input is copied
    as the target's contents; one that leaves the input, or is dangling, fails
    the run unless `skip_external_links` is set.
    """
    for pattern in excludes:
        if not pattern or "\0" in pattern or pattern.startswith("/"):
            raise AOPError(f"input exclude must be a relative glob pattern: {pattern!r}")
    protected = tuple(path.resolve() for path in protected)
    plans: list[InputPlan] = []
    aliases: set[str] = set()
    for value in values:
        raw = os.fspath(value)
        if not raw or "\0" in raw:
            raise AOPError("input path must be a non-empty filesystem path")
        candidate = Path(raw).expanduser()
        try:
            initial_status = candidate.lstat()
            source = candidate.resolve(strict=True)
        except OSError as error:
            raise AOPError(
                f"could not inspect input path {candidate}: {error}"
            ) from error
        if stat.S_ISLNK(initial_status.st_mode):
            raise AOPError(f"input path may not be a symlink: {candidate}")
        alias = source.name
        if not alias:
            raise AOPError(f"input path must have a basename: {source}")
        if alias in aliases:
            raise AOPError(f"input paths have the same basename: {alias}")
        aliases.add(alias)
        if any(source == root or source.is_relative_to(root) for root in protected):
            raise AOPError(f"input path is inside AOP's state directory: {source}")
        if source.is_dir():
            plans.append(
                _plan_directory(source, alias, excludes, skip_external_links, protected)
            )
        elif source.is_file():
            plans.append(InputPlan(source, alias, (), (), ()))
        else:
            raise AOPError(f"input path is not a regular file or directory: {source}")
    return tuple(plans)


def _plan_directory(
    root: Path,
    alias: str,
    excludes: Sequence[str],
    skip_external_links: bool,
    protected: tuple[Path, ...],
) -> InputPlan:
    entries: list[tuple[str, Path]] = []
    excluded: list[str] = []
    links: list[dict[str, str]] = []

    def is_excluded(relative: str) -> bool:
        name = relative.rsplit("/", 1)[-1]
        return any(
            fnmatch.fnmatchcase(relative, pattern)
            or ("/" not in pattern and fnmatch.fnmatchcase(name, pattern))
            for pattern in excludes
        )

    def is_protected(path: Path) -> bool:
        return any(path == item or path.is_relative_to(item) for item in protected)

    def walk(directory: Path, relative: PurePosixPath, chain: tuple[Path, ...]) -> None:
        try:
            children = sorted(directory.iterdir(), key=lambda child: child.name)
        except OSError as error:
            raise AOPError(
                f"could not read input directory {directory}: {error}"
            ) from error
        for child in children:
            logical = (relative / child.name).as_posix()
            if is_excluded(logical):
                excluded.append(logical)
                continue
            status = child.lstat()
            path = child
            if stat.S_ISLNK(status.st_mode):
                target = child.resolve()
                inside = target.is_relative_to(root) and target.exists()
                if not inside:
                    if not skip_external_links:
                        raise AOPError(
                            f"input contains a symlink that leaves it: {child} -> "
                            f"{os.readlink(child)}; pass --skip-external-links "
                            "to leave such links out, or --input-exclude to "
                            "exclude them"
                        )
                    links.append(
                        {"path": logical, "target": os.readlink(child), "action": "skipped"}
                    )
                    continue
                if target in chain:
                    raise AOPError(f"input contains a symlink loop: {child}")
                links.append(
                    {"path": logical, "target": os.readlink(child), "action": "followed"}
                )
                path = target
                status = target.stat()
            if stat.S_ISDIR(status.st_mode):
                resolved = path.resolve()
                if is_protected(resolved):
                    excluded.append(logical)
                elif resolved in chain:
                    raise AOPError(f"input contains a symlink loop: {child}")
                else:
                    walk(path, PurePosixPath(logical), (*chain, resolved))
            elif stat.S_ISREG(status.st_mode):
                entries.append((logical, path))
            else:
                raise AOPError(f"read path contains a special file: {child}")

    walk(root, PurePosixPath(), (root,))
    return InputPlan(root, alias, tuple(entries), tuple(excluded), tuple(links))


def _prepare_inputs(
    plans: Sequence[InputPlan],
    input_dir: Path,
    *,
    guest_paths: bool = True,
    provenance: Sequence[str] | None = None,
) -> tuple[InputSnapshot, ...]:
    if provenance is not None and len(provenance) != len(plans):
        raise AOPError("input provenance does not match the input snapshot set")
    prepared: list[InputSnapshot] = []
    for index, plan in enumerate(plans):
        mounted = input_dir / plan.alias
        if plan.source.is_dir():
            mounted.mkdir()
            for relative, path in plan.entries:
                target = mounted / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        else:
            shutil.copyfile(plan.source, mounted)
        kind, files = _inspect_read_path(mounted)
        prepared.append(
            InputSnapshot(
                source_path=(
                    provenance[index]
                    if provenance is not None
                    else os.fspath(plan.source)
                ),
                mounted_path=(
                    f"/inputs/{plan.alias}" if guest_paths else os.fspath(mounted)
                ),
                kind=kind,
                size_bytes=sum(item.size_bytes for item in files),
                sha256=_read_path_digest(kind, files),
                files=files,
                excluded=plan.excluded,
                links=plan.links,
            )
        )
    return tuple(prepared)


def _make_snapshot_private(root: Path) -> None:
    for directory, names, files in os.walk(root):
        path = Path(directory)
        path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        for name in files:
            entry = path / name
            entry.chmod(stat.S_IRUSR | stat.S_IWUSR)
        for name in names:
            entry = path / name
            if entry.is_dir() and not entry.is_symlink():
                entry.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)


def _inspect_read_path(source: Path) -> tuple[str, tuple[InputFile, ...]]:
    status = source.lstat()
    if stat.S_ISLNK(status.st_mode):
        raise AOPError(f"read path may not be a symlink: {source}")
    if stat.S_ISREG(status.st_mode):
        return "file", (_read_path_file(source, source.name),)
    if not stat.S_ISDIR(status.st_mode):
        raise AOPError(f"read path is not a regular file or directory: {source}")

    files: list[InputFile] = []

    def collect(directory: Path, relative: PurePosixPath) -> None:
        try:
            children = sorted(directory.iterdir(), key=lambda child: child.name)
        except OSError as error:
            raise AOPError(
                f"could not read input directory {directory}: {error}"
            ) from error
        for child in children:
            logical = relative / child.name
            child_status = child.lstat()
            if stat.S_ISLNK(child_status.st_mode):
                raise AOPError(f"read path contains a symlink: {child}")
            if stat.S_ISDIR(child_status.st_mode):
                collect(child, logical)
            elif stat.S_ISREG(child_status.st_mode):
                files.append(_read_path_file(child, logical.as_posix()))
            else:
                raise AOPError(f"read path contains a special file: {child}")

    collect(source, PurePosixPath())
    return "directory", tuple(files)


def _read_path_file(source: Path, relative_path: str) -> InputFile:
    try:
        size_bytes = source.stat().st_size
        with source.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as error:
        raise AOPError(f"could not hash read path file {source}: {error}") from error
    return InputFile(
        relative_path=relative_path,
        size_bytes=size_bytes,
        sha256=digest,
    )


def _read_path_digest(kind: str, files: tuple[InputFile, ...]) -> str:
    if kind == "file":
        return files[0].sha256
    digest = hashlib.sha256(b"aop-read-directory-v1\0")
    for item in files:
        path = item.relative_path.encode()
        digest.update(len(path).to_bytes(8, "big"))
        digest.update(path)
        digest.update(item.size_bytes.to_bytes(8, "big"))
        digest.update(bytes.fromhex(item.sha256))
    return digest.hexdigest()


def _run_prompt(
    prompt: str,
    inputs: tuple[InputSnapshot, ...],
    artifacts: tuple[str, ...],
    output_dir: Path,
    *,
    inputs_read_only: bool,
) -> str:
    if inputs:
        paths = "\n".join(
            f"- Path: {json.dumps(item.mounted_path)}\n"
            f"  SHA-256: {item.sha256} ({item.size_bytes} bytes, {item.kind})"
            for item in inputs
        )
        access = "read-only " if inputs_read_only else ""
        boundary = (
            "The paths above are read-only snapshots."
            if inputs_read_only
            else "The host profile does not enforce read-only access to these snapshots."
        )
        prompt = (
            f"{prompt.rstrip()}\n\n"
            f"AOP snapshotted {access}inputs:\n"
            f"{paths}\n"
            f"{boundary} Source host paths are not exposed."
        )
    return _artifact_prompt(prompt, artifacts, output_dir)


def _artifact_prompt(prompt: str, artifacts: tuple[str, ...], output_dir: Path) -> str:
    if not artifacts:
        return prompt
    paths = "\n".join(
        f"- {artifact}"
        if len(artifact_alternatives(artifact)) == 1
        else "- at least one of: " + ", ".join(artifact_alternatives(artifact))
        for artifact in artifacts
    )
    return (
        f"{prompt.rstrip()}\n\n"
        "AOP artifact contract:\n"
        f"Write the following deliverables beneath {output_dir}:\n"
        f"{paths}\n"
        "Declared paths may be files or directories; directories are collected recursively. "
        "Stdout and stderr are logs, not deliverables. AOP will reject missing, empty, or "
        "unsafe files. Write text deliverables with your file-writing tool, not through "
        "a shell command: shell quoting and expansion change text, such as `$1` inside "
        "double quotes."
    )


def _archive_artifacts(
    result: RunResult,
    declarations: tuple[str, ...],
    output_dir: Path,
    run_dir: Path,
) -> RunResult:
    """Archive each declared artifact that was written correctly.

    One missing or invalid artifact fails the run but does not discard the
    others. A declaration with alternatives is satisfied by any of them, and
    every alternative that was written is archived.
    """
    artifacts: list[RunArtifact] = []
    problems: list[str] = []
    for declaration in declarations:
        alternatives = artifact_alternatives(declaration)
        missing = []
        for logical_path in alternatives:
            try:
                sources = _collect_artifact(logical_path, output_dir)
                artifacts.extend(
                    _archive_artifact(path, source, run_dir) for path, source in sources
                )
            except AOPError as error:
                if str(error) == f"artifact {logical_path}: missing":
                    missing.append(logical_path)
                else:
                    problems.append(str(error))
            except OSError as error:
                problems.append(f"artifact {logical_path}: could not archive: {error}")
        if len(missing) == len(alternatives):
            problems.append(
                f"artifact {missing[0]}: missing"
                if len(missing) == 1
                else f"artifact {declaration}: missing (none of {', '.join(missing)})"
            )
    if problems and result.error is None:
        result = replace(result, error="; ".join(problems))
    return replace(result, artifacts=tuple(artifacts))


def _collect_artifact(
    logical_path: str, output_dir: Path
) -> tuple[tuple[str, Path], ...]:
    scratch_dir = output_dir.parent.parent
    for directory in (scratch_dir, output_dir.parent, output_dir):
        try:
            status = directory.lstat()
        except FileNotFoundError as error:
            raise AOPError(
                f"artifact {logical_path}: output directory is missing"
            ) from error
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISDIR(status.st_mode):
            raise AOPError(f"artifact {logical_path}: unsafe output directory")

    source = output_dir.joinpath(*PurePosixPath(logical_path).parts)
    current = output_dir
    for part in PurePosixPath(logical_path).parts:
        current /= part
        try:
            status = current.lstat()
        except (FileNotFoundError, NotADirectoryError) as error:
            raise AOPError(f"artifact {logical_path}: missing") from error
        if stat.S_ISLNK(status.st_mode):
            raise AOPError(f"artifact {logical_path}: symlinks are not allowed")
    if stat.S_ISDIR(status.st_mode):
        return _collect_artifact_directory(
            source, PurePosixPath(logical_path), output_dir
        )
    return (
        (
            logical_path,
            _validate_artifact_file(logical_path, source, status, output_dir),
        ),
    )


def _collect_artifact_directory(
    directory: Path,
    logical_directory: PurePosixPath,
    output_dir: Path,
) -> tuple[tuple[str, Path], ...]:
    collected: list[tuple[str, Path]] = []
    for child in sorted(directory.iterdir(), key=lambda path: path.name):
        logical_path = (logical_directory / child.name).as_posix()
        status = child.lstat()
        if stat.S_ISLNK(status.st_mode):
            raise AOPError(f"artifact {logical_path}: symlinks are not allowed")
        if stat.S_ISDIR(status.st_mode):
            collected.extend(
                _collect_artifact_directory(
                    child, PurePosixPath(logical_path), output_dir
                )
            )
            continue
        collected.append(
            (
                logical_path,
                _validate_artifact_file(logical_path, child, status, output_dir),
            )
        )
    return tuple(collected)


def _validate_artifact_file(
    logical_path: str,
    source: Path,
    status: os.stat_result,
    output_dir: Path,
) -> Path:
    if not stat.S_ISREG(status.st_mode):
        raise AOPError(f"artifact {logical_path}: not a regular file")
    if status.st_size == 0:
        raise AOPError(f"artifact {logical_path}: empty")
    try:
        source.resolve(strict=True).relative_to(output_dir.resolve(strict=True))
    except ValueError as error:
        raise AOPError(
            f"artifact {logical_path}: escapes the output directory"
        ) from error
    return source


def _archive_artifact(logical_path: str, source: Path, run_dir: Path) -> RunArtifact:
    archive_path = PurePosixPath("artifacts") / logical_path
    destination = run_dir.joinpath(*archive_path.parts)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}.tmp")
    shutil.copyfile(source, temporary)
    os.replace(temporary, destination)
    size_bytes = destination.stat().st_size
    with destination.open("rb") as artifact:
        digest = hashlib.file_digest(artifact, "sha256").hexdigest()
    return RunArtifact(
        logical_path=logical_path,
        archive_path=archive_path.as_posix(),
        size_bytes=size_bytes,
        sha256=digest,
    )
