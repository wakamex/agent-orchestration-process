"""One-time migration of derived run records to their current formats.

Raw provider artifacts such as events.jsonl are never changed. Each rewritten
record keeps its original beside it and records the conversions applied.
"""

from __future__ import annotations

import json
import shutil
from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .models import TOKEN_USAGE_SCHEMA, RunRequest, RunResult
from .pricing import TokenUsage, estimate_api_cost, nonnegative_int
from .runner import (
    AgyAdapter,
    ClaudeAdapter,
    CursorAdapter,
    DeepSeekHarnessAdapter,
    GrokAdapter,
    OpenCodeAdapter,
    RunStore,
)
from .worktrees import AOPError, results_archive_dir

ORIGINAL_SUFFIX = ".pre-v3.json"
LEGACY_TOKEN_USAGE_SCHEMA = "aop-token-usage-v1"
# v2 is v3's convention, except that Agy runs recorded Agy's result usage, the
# conversation's running total across every invocation that resumed it.
PREVIOUS_TOKEN_USAGE_SCHEMA = "aop-token-usage-v2"
_CACHE_WRITE_EVENT_PROVIDERS = frozenset(
    {"claude", "cursor", "dsh", "grok", "opencode"}
)
_DERIVED_RESULT_FIELDS = (
    "execution_completed",
    "response_available",
    "status",
    "succeeded",
)


def migrate_runs(runs_dir: Path, *, dry_run: bool = False) -> Counter[str]:
    """Bring every run record under runs_dir to the current formats, and copy
    each current result into the results archive."""
    counts: Counter[str] = Counter()
    for run_dir in sorted(path for path in runs_dir.iterdir() if path.is_dir()):
        for name, upgrade in (
            ("request.json", _upgraded_request),
            ("result.json", _upgraded_result_current),
        ):
            path = run_dir / name
            if name == "result.json" and not path.exists():
                value = _recovered(run_dir, counts, dry_run)
            else:
                value = _migrate_file(path, run_dir, upgrade, name, counts, dry_run)
            if name == "result.json" and value is not None:
                _archive(value, counts, dry_run)
    return counts


def migrate_archive(*, dry_run: bool = False) -> Counter[str]:
    """Bring archived results whose run directory is gone to the current format.

    A result whose run directory still exists is migrated there and copied
    here by migrate_runs, so the two stay identical.
    """
    counts: Counter[str] = Counter()
    archive = results_archive_dir()
    if not archive.is_dir():
        return counts
    for path in sorted(archive.glob("*.json")):
        try:
            raw = json.loads(path.read_text())
            run_dir = Path(raw["state_root"]) / "runs" / raw["run_id"]
        except (OSError, ValueError, TypeError, KeyError) as error:
            counts["archive: error"] += 1
            print(f"aop: could not read archived result {path}: {error}", flush=True)
            continue
        if (run_dir / "result.json").is_file():
            continue
        _migrate_file(path, run_dir, _upgraded_result_current, "archive", counts, dry_run)
    return counts


def _migrate_file(
    path: Path,
    run_dir: Path,
    upgrade: Any,
    label: str,
    counts: Counter[str],
    dry_run: bool,
) -> dict[str, Any] | None:
    """Upgrade one record in place, keeping its original; return the current value."""
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text())
        upgraded = upgrade(raw, run_dir)
    except (OSError, ValueError, TypeError, KeyError) as error:
        counts[f"{label}: error"] += 1
        print(f"aop: could not migrate {path}: {error}", flush=True)
        return None
    if upgraded is None:
        counts[f"{label}: current"] += 1
        return raw
    value, outcome = upgraded
    counts[f"{label}: {outcome}"] += 1
    if not dry_run:
        # Archived originals go in a subdirectory, so the archive's top level
        # holds exactly one current record per run.
        folder = path.parent / "originals" if label == "archive" else path.parent
        original = folder / (path.name.removesuffix(".json") + ORIGINAL_SUFFIX)
        if not original.exists():
            folder.mkdir(exist_ok=True)
            shutil.copy2(path, original)
            migration = value.get("migration")
            # A recovered result had no original; this upgrade keeps one now.
            if isinstance(migration, dict) and migration.get("original") is None:
                value["migration"] = {**migration, "original": original.name}
        RunStore.write_json(path, value)
    return value


def _archive(value: dict[str, Any], counts: Counter[str], dry_run: bool) -> None:
    path = results_archive_dir() / f"{value['run_id']}.json"
    try:
        current = json.loads(path.read_text()) == value
    except (OSError, ValueError):
        current = False
    if current:
        counts["archive: current"] += 1
        return
    counts["archive: copied"] += 1
    if not dry_run:
        RunStore.archive_result(value)


def _upgraded_request(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    try:
        RunRequest.from_dict(raw)
        return None
    except (TypeError, ValueError, KeyError):
        pass
    fields = dict(raw)
    conversions = []
    if "sandbox" in fields:
        # A Codex sandbox mode that no execution profile resolves, so a resume
        # of such a run fails instead of guessing a profile.
        fields.setdefault("profile", fields.pop("sandbox"))
        conversions.append("sandbox-to-profile")
    if "read_paths" in fields:
        fields.setdefault("inputs", fields.pop("read_paths"))
        conversions.append("read-paths-to-inputs")
    for key, default in (
        ("mode", "agent"),
        ("inference_provider", None),
        ("inference_route", None),
        ("no_web", False),
        ("effective_policy", {}),
        ("artifacts", []),
        ("inputs", []),
    ):
        if key not in fields:
            fields[key] = default
            conversions.append(f"default-{key.replace('_', '-')}")
    fields["migration"] = _record(None, conversions, "request.json")
    request = RunRequest.from_dict(fields)
    return request.to_dict(), "+".join(conversions) or "normalized"


def _recovered(run_dir: Path, counts: Counter[str], dry_run: bool) -> dict[str, Any] | None:
    """Write a result for a run whose AOP process died without one.

    A run whose task lock is held is still going, and is left alone.
    """
    from .locks import exclusive_lock, task_lock_path
    from .runner import recover_lost_result

    try:
        request = RunStore(run_dir.parent).load_request(run_dir.name)
    except (AOPError, OSError, ValueError, KeyError, TypeError):
        return None
    try:
        with exclusive_lock(
            task_lock_path(run_dir.parent.parent, request.task), f"task {request.task}"
        ):
            result = recover_lost_result(request, run_dir)
    except AOPError:
        counts["result.json: running"] += 1
        return None
    if result is None:
        counts["result.json: missing"] += 1
        return None
    if result.provider == "codex":
        # A later migration would otherwise add the plan limits.
        from .runner import codex_quota_billing

        try:
            events_text = (run_dir / "events.jsonl").read_text()
        except OSError:
            events_text = ""
        result = replace(result, billing=codex_quota_billing(result.billing, events_text))
    state_root = run_dir.parent.parent.resolve()
    value = replace(
        result,
        state_root=str(state_root),
        project_dir=(
            request.workdir
            if request.workdir is not None
            else None
            if request.profile == "sealed"
            else str(state_root.parent)
        ),
    ).to_dict()
    value["migration"] = _record(TOKEN_USAGE_SCHEMA, ["recovered"], "result.json")
    value["migration"]["original"] = None  # there was no result to keep
    counts["result.json: recovered"] += 1
    if not dry_run:
        RunStore.write_json(run_dir / "result.json", value)
    return value


def _upgraded_result_current(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    """Upgrade a result, then price it if it has usage but no cost and
    model-prices now has a rate for its model."""
    upgraded = _upgraded_opencode_limit(raw, run_dir)
    value, outcome = upgraded if upgraded is not None else (raw, None)
    if value.get("calculated_cost") is not None or value.get("usage") is None:
        return upgraded
    if value.get("accounting_status") not in {"complete", "partial"}:
        return upgraded
    from .runner import price_result_usage

    try:
        result = RunResult.from_dict(value)
    except (ValueError, TypeError, KeyError):
        return upgraded
    cost = price_result_usage(
        result.provider,
        result.model,
        result.usage,
        result.started_at,
        result.finished_at,
        inference_provider=result.inference_provider,
    )
    if cost is None:
        return upgraded
    return _noted({**value, "calculated_cost": cost.to_dict()}, outcome, "priced")


def _upgraded_opencode_limit(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    """Upgrade a result, and fail an OpenCode run whose answer was cut off at
    the model's output-token limit, which results recorded as succeeded or
    without a final response."""
    upgraded = _upgraded_codex_quota(raw, run_dir)
    value, outcome = upgraded if upgraded is not None else (raw, None)
    from .runner import OPENCODE_OUTPUT_LIMIT_ERROR, OpenCodeAdapter

    if value.get("provider") != "opencode" or value.get("error") == OPENCODE_OUTPUT_LIMIT_ERROR:
        return upgraded
    if value.get("timed_out") or value.get("interrupted"):
        return upgraded
    try:
        events_text = (run_dir / "events.jsonl").read_text()
        result = RunResult.from_dict(value)
    except (OSError, ValueError, TypeError, KeyError):
        return upgraded
    if OpenCodeAdapter._parse(events_text, result.model)["finish_reason"] != "length":
        return upgraded
    return _noted(
        replace(result, error=OPENCODE_OUTPUT_LIMIT_ERROR).to_dict(), outcome, "opencode-output-limit"
    )


def _upgraded_codex_quota(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    """Upgrade a result, and give a Codex run the usage and per-request facts
    of its own turn, with the plan limits and credit-paid usage derived from
    them, billed to credits when every request was credit-paid."""
    upgraded = _upgraded_claude_turns(raw, run_dir)
    value, outcome = upgraded if upgraded is not None else (raw, None)
    billing = value.get("billing")
    quota = billing.get("quota") if isinstance(billing, dict) else None
    if (
        value.get("provider") != "codex"
        or not isinstance(billing, dict)
        or (isinstance(quota, dict) and "turn_id" in quota)
    ):
        return upgraded
    from .runner import CodexAdapter, codex_quota_billing

    try:
        events_text = (run_dir / "events.jsonl").read_text()
        result = RunResult.from_dict(value)
    except (OSError, ValueError, TypeError, KeyError):
        return upgraded
    conversions = []
    if quota is not None:
        # Recorded before the turn's own facts: usage could count a repeated
        # update twice, and the facts could include earlier turns.
        parsed = CodexAdapter._parse_events(events_text)
        if parsed["usage_observed"] and parsed["usage"] != result.usage:
            result = replace(
                result,
                usage=parsed["usage"],
                calculated_cost=estimate_api_cost(
                    result.model,
                    parsed["usage"],
                    provider="zai" if result.inference_route else "openai",
                    started_at=result.started_at,
                    finished_at=result.finished_at,
                    requests=[(usage, None) for usage in parsed["request_usages"]],
                ),
            )
            conversions.append("codex-turn-usage")
        # Judge again from the route AOP detected before its credit verdict.
        detected = result.billing.detected_by or ""
        verdict = "Codex rate limits: every request past a plan limit"
        result = replace(
            result,
            billing=replace(
                result.billing,
                route=(
                    "subscription"
                    if result.billing.route == "provider-credits" and verdict in detected
                    else result.billing.route
                ),
                detected_by=detected.replace(f"; {verdict}", "").replace(verdict, "") or None,
                quota=None,
            ),
        )
    billed = codex_quota_billing(result.billing, events_text)
    if billed.quota is None and not conversions:
        return upgraded
    conversions.append("codex-quota" if quota is None else "codex-turn-facts")
    value = replace(result, billing=billed if billed.quota is not None else result.billing).to_dict()
    for conversion in conversions:
        value, outcome = _noted(value, outcome, conversion)
    return value, outcome


def _upgraded_claude_turns(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    """Upgrade a result, and give a Claude run the usage its events now give.

    A run of several turns ends each in a result event with that turn's usage
    alone, and results recorded the last one's; their cost, the running total,
    was already whole. A run without prompt caching had its input counted
    twice, in its usage and its cost, by Claude Code's result summary.
    """
    upgraded = _upgraded_devin_usage(raw, run_dir)
    value, outcome = upgraded if upgraded is not None else (raw, None)
    if value.get("provider") != "claude" or value.get("usage") is None:
        return upgraded
    try:
        events_text = (run_dir / "events.jsonl").read_text()
        result = RunResult.from_dict(value)
    except (OSError, ValueError, TypeError, KeyError):
        return upgraded
    parsed = ClaudeAdapter._parse(events_text)
    usage = parsed["usage"]
    if not parsed["has_result"] or usage == result.usage:
        return upgraded
    if parsed["calls_corrected"]:
        conversion = "claude-uncached-usage"
        result = replace(
            result,
            usage=usage,
            calculated_cost=estimate_api_cost(
                result.model,
                usage,
                provider="anthropic",
                started_at=result.started_at,
                finished_at=result.finished_at,
            ),
        )
    else:
        conversion = "claude-turn-usage"
        result = replace(result, usage=usage)
    return _noted(result.to_dict(), outcome, conversion, " (usage changed)")


def _upgraded_devin_usage(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    """Upgrade a result, and give a Devin run the usage its session database
    recorded for the run's time.

    Devin's export misses steps before a compaction, and a run whose turn
    failed recorded measured zeros. When the database is gone, such a
    zero-usage run without an export becomes unavailable instead.
    """
    upgraded = _upgraded_result_with_project(raw, run_dir)
    value, outcome = upgraded if upgraded is not None else (raw, None)
    if value.get("provider") != "devin":
        return upgraded
    from .runner import devin_session_usage, price_result_usage

    try:
        result = RunResult.from_dict(value)
        controller = json.loads((run_dir / "request.json").read_text())[
            "effective_policy"
        ]["controller"]
        provider_state = Path(controller["provider_state"])
    except (OSError, ValueError, TypeError, KeyError):
        return upgraded
    usage = devin_session_usage(
        provider_state, result.session_id, result.started_at, result.finished_at
    )
    if usage is not None:
        if usage == result.usage:
            return upgraded
        conversion = "devin-session-usage"
        result = replace(
            result,
            usage=usage,
            accounting_status="partial" if result.timed_out else "complete",
            calculated_cost=price_result_usage(
                result.provider,
                result.model,
                usage,
                result.started_at,
                result.finished_at,
                inference_provider=result.inference_provider,
            ),
        )
    elif (
        result.usage == TokenUsage()
        and result.accounting_status == "complete"
        and not (run_dir / "provider-result.json").exists()
    ):
        conversion = "devin-usage-unavailable"
        result = replace(
            result, usage=None, accounting_status="unavailable", calculated_cost=None
        )
    else:
        return upgraded
    return _noted(result.to_dict(), outcome, conversion, " (usage changed)")


def _upgraded_result_with_project(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    """Upgrade a result, and give a --workdir run recorded before results had
    project_dir the directory its request names."""
    upgraded = _upgraded_result(raw, run_dir)
    value, outcome = upgraded if upgraded is not None else (raw, None)
    if value.get("project_dir") is not None:
        return upgraded
    try:
        workdir = json.loads((run_dir / "request.json").read_text()).get("workdir")
    except (OSError, ValueError):
        workdir = None
    if not isinstance(workdir, str) or not workdir:
        return upgraded
    return _noted({**value, "project_dir": workdir}, outcome, "project-dir")


def _upgraded_result(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    if raw.get("state_root"):
        return _upgraded_result_fields(raw, run_dir)
    # Results recorded before state_root take it from where they are stored.
    raw = {**raw, "state_root": str(run_dir.parent.parent.resolve())}
    upgraded = _upgraded_result_fields(raw, run_dir)
    if upgraded is None:
        return _noted(RunResult.from_dict(raw).to_dict(), None, "state-root")
    value, outcome = upgraded
    return _noted(value, outcome, "state-root")


def _upgraded_result_fields(
    raw: dict[str, Any], run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    try:
        current = RunResult.from_dict(raw)
        return _upgraded_v3_result(raw, current, run_dir)
    except (TypeError, ValueError, KeyError):
        pass
    schema = raw.get("usage_schema")
    previous_usage = _raw_usage_counts(raw.get("usage"))
    fields = {
        key: value for key, value in raw.items() if key not in _DERIVED_RESULT_FIELDS
    }
    conversions = []
    for key in (
        "mode",
        "model",
        "effort",
        "time_to_first_event_seconds",
        "time_to_first_response_seconds",
        "provider_duration_seconds",
        "provider_status",
        "provider_error",
        "inference_provider",
        "provider_reported_cost",
    ):
        fields.setdefault(key, "agent" if key == "mode" else None)
    if "read_paths" in fields:
        fields.setdefault("inputs", fields.pop("read_paths"))
        conversions.append("read-paths-to-inputs")
    _fold_legacy_costs(fields, conversions)

    if schema is None:
        conversions.append("unversioned-usage")
        _legacy_accounting(fields, _legacy_usage(fields))
    elif schema == LEGACY_TOKEN_USAGE_SCHEMA:
        conversions.append("v1-accounting")
        _legacy_accounting(fields, TokenUsage.from_dict(fields.get("usage")))
    elif schema == PREVIOUS_TOKEN_USAGE_SCHEMA:
        conversions.append("v2-schema")
    elif schema != TOKEN_USAGE_SCHEMA:
        raise ValueError(f"unsupported token usage schema: {schema}")
    if fields.get("provider") == "agy" and schema != TOKEN_USAGE_SCHEMA:
        conversions.append("agy-step-usage")
        _agy_step_usage(fields, run_dir)
    if isinstance(fields.get("usage"), TokenUsage):
        fields["usage"] = fields["usage"].to_dict()

    fields["usage_schema"] = TOKEN_USAGE_SCHEMA
    fields["migration"] = _record(schema, conversions, "result.json")
    result = RunResult.from_dict(fields)
    recovered, event_conversions = _recover_event_accounting(result, run_dir)
    if event_conversions:
        conversions.extend(event_conversions)
        result = replace(
            recovered,
            migration=_record(schema, conversions, "result.json"),
        )
    outcome = "+".join(conversions) or "normalized"
    if result.usage != previous_usage:
        if "claude-resume-cost" not in event_conversions:
            result = _repriced(result)
        outcome += " (usage changed)"
    return result.to_dict(), outcome


def _upgraded_v3_result(
    raw: dict[str, Any], current: RunResult, run_dir: Path
) -> tuple[dict[str, Any], str] | None:
    raw_usage = raw.get("usage")
    if (
        current.usage is None
        or not isinstance(raw_usage, dict)
        or "cache_write_input_tokens" in raw_usage
        or current.provider not in _CACHE_WRITE_EVENT_PROVIDERS
    ):
        return None
    recovered, conversions = _recover_event_accounting(current, run_dir)
    if not conversions:
        return None
    usage_changed = recovered.usage != current.usage
    if usage_changed and "claude-resume-cost" not in conversions:
        recovered = _repriced(recovered)
    recovered = replace(
        recovered,
        migration=_record(TOKEN_USAGE_SCHEMA, conversions, "result.json"),
    )
    outcome = "+".join(conversions)
    if usage_changed:
        outcome += " (usage changed)"
    return recovered.to_dict(), outcome


def _recover_event_accounting(
    result: RunResult, run_dir: Path
) -> tuple[RunResult, list[str]]:
    if result.usage is None or result.provider not in _CACHE_WRITE_EVENT_PROVIDERS:
        return result, []
    try:
        events_text = (run_dir / "events.jsonl").read_text()
    except OSError:
        return result, []
    conversions: list[str] = []
    new_usage = result.usage
    new_cost = result.calculated_cost
    if result.provider == "claude":
        parent_run_id = _parent_run_id(run_dir)
        previous_total_cost_usd = (
            ClaudeAdapter._reported_total_cost_usd(
                run_dir.parent / parent_run_id / "events.jsonl"
            )
            if parent_run_id
            else None
        )
        parsed = ClaudeAdapter._parse(
            events_text,
            resumed=parent_run_id is not None,
            previous_total_cost_usd=previous_total_cost_usd,
        )
        if not parsed["usage_observed"]:
            return result, []
        event_usage = parsed["usage"]
        if (
            event_usage.cache_write_input_tokens > 0
            and result.usage.cached_input_tokens + event_usage.cache_write_input_tokens
            <= result.usage.input_tokens
        ):
            new_usage = replace(
                result.usage,
                cache_write_input_tokens=event_usage.cache_write_input_tokens,
                cache_write_1h_input_tokens=event_usage.cache_write_1h_input_tokens,
            )
        if parsed["cost_is_cumulative"]:
            new_cost = parsed["cost"]
            if new_cost is None and result.model:
                new_cost = estimate_api_cost(
                    result.model,
                    new_usage,
                    provider="anthropic",
                    started_at=result.started_at,
                    finished_at=result.finished_at,
                )
    else:
        if result.provider == "grok":
            parsed = GrokAdapter._parse(events_text, result.model)
        elif result.provider == "cursor":
            parsed = CursorAdapter._parse(events_text)
        elif result.provider == "opencode":
            parsed = OpenCodeAdapter._parse(events_text, result.model)
        else:
            parsed = DeepSeekHarnessAdapter._parse(events_text)
        if not parsed["usage_observed"]:
            return result, []
        event_usage = parsed["usage"]
        if (
            event_usage.cache_write_input_tokens > 0
            and result.usage.cached_input_tokens + event_usage.cache_write_input_tokens
            <= result.usage.input_tokens
        ):
            new_usage = replace(
                result.usage,
                cache_write_input_tokens=event_usage.cache_write_input_tokens,
                cache_write_1h_input_tokens=event_usage.cache_write_1h_input_tokens,
            )
    if new_usage != result.usage:
        conversions.append("cache-write-usage")
    if new_cost != result.calculated_cost:
        conversions.append("claude-resume-cost")
    if not conversions:
        return result, []
    return replace(result, usage=new_usage, calculated_cost=new_cost), conversions


def _parent_run_id(run_dir: Path) -> str | None:
    try:
        raw_request = json.loads((run_dir / "request.json").read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw_request, dict):
        return None
    parent_run_id = raw_request.get("parent_run_id")
    return parent_run_id if isinstance(parent_run_id, str) and parent_run_id else None


def _noted(
    value: dict[str, Any], outcome: str | None, conversion: str, note: str = ""
) -> tuple[dict[str, Any], str]:
    """Add a conversion to a result's migration record, after any it already
    lists, and return the result with its outcome label."""
    earlier = value.get("migration")
    if isinstance(earlier, dict) and isinstance(earlier.get("conversions"), list):
        value["migration"] = {
            **earlier,
            "conversions": [*earlier["conversions"], conversion],
            "migrated_at": datetime.now(UTC).isoformat(),
        }
    else:
        value["migration"] = _record(value.get("usage_schema"), [conversion], "result.json")
    if outcome is None:
        return value, conversion + note
    conversions, separator, rest = outcome.partition(" (")
    return value, f"{conversions}+{conversion}" + (f"{separator}{rest}" if separator else note)


def _record(schema: str | None, conversions: list[str], name: str) -> dict[str, Any]:
    return {
        "from_usage_schema": schema,
        "conversions": conversions,
        "original": name.removesuffix(".json") + ORIGINAL_SUFFIX,
        "migrated_at": datetime.now(UTC).isoformat(),
    }


def _fold_legacy_costs(fields: dict[str, Any], conversions: list[str]) -> None:
    legacy_cost = fields.pop("api_equivalent_cost", None)
    billing = fields.get("billing")
    reported = isinstance(billing, dict) and billing.get("actual_cost_known") is True
    if isinstance(billing, dict) and "actual_cost_known" in billing:
        fields["billing"] = {
            key: value for key, value in billing.items() if key != "actual_cost_known"
        }
    if legacy_cost is not None:
        conversions.append("api-equivalent-cost")
        if reported and fields.get("provider_reported_cost") is None:
            fields["provider_reported_cost"] = {
                "amount_usd": legacy_cost["amount_usd"],
                "currency": legacy_cost.get("currency", "USD"),
                "source": legacy_cost.get("pricing_source", "legacy run result"),
            }
        elif not reported:
            fields.setdefault("calculated_cost", legacy_cost)
    fields.setdefault("calculated_cost", None)
    cost = fields.get("calculated_cost")
    if isinstance(cost, dict) and "estimated" in cost:
        fields["calculated_cost"] = {
            key: value for key, value in cost.items() if key != "estimated"
        }


def _raw_usage_counts(raw: object) -> TokenUsage | None:
    if not isinstance(raw, dict):
        return None
    try:
        return TokenUsage.from_dict(raw)
    except ValueError:
        return None


def _legacy_usage(fields: dict[str, Any]) -> TokenUsage:
    raw = fields.get("usage") if isinstance(fields.get("usage"), dict) else {}
    counts = {
        key: nonnegative_int(raw.get(key))
        for key in (
            "input_tokens",
            "cached_input_tokens",
            "cache_write_input_tokens",
            "cache_write_1h_input_tokens",
            "output_tokens",
            "reasoning_output_tokens",
        )
    }
    # These adapters persisted their provider's disjoint uncached input
    # bucket; OpenCode persisted visible output without its reasoning.
    if fields.get("provider") in {"agy", "cursor", "dsh"}:
        counts["input_tokens"] += (
            counts["cached_input_tokens"] + counts["cache_write_input_tokens"]
        )
    if fields.get("provider") == "opencode":
        counts["output_tokens"] += counts["reasoning_output_tokens"]
    return TokenUsage(**counts)


def _legacy_accounting(fields: dict[str, Any], usage: TokenUsage) -> None:
    if not fields.get("timed_out"):
        fields["usage"] = usage
        fields["accounting_status"] = "complete"
        return
    observed = usage.total_tokens > 0
    if not observed:
        fields["calculated_cost"] = None
    fields["usage"] = usage if observed else None
    fields["accounting_status"] = (
        "partial"
        if observed or fields.get("provider_reported_cost") is not None
        else "unavailable"
    )


def _agy_step_usage(fields: dict[str, Any], run_dir: Path) -> None:
    try:
        parsed = AgyAdapter._parse((run_dir / "events.jsonl").read_text())
    except OSError:
        parsed = {"usage_observed": False}
    if parsed["usage_observed"]:
        fields["usage"] = parsed["usage"]
        if fields.get("accounting_status") == "unavailable":
            fields["accounting_status"] = "partial"
        return
    fields.update(
        usage=None,
        calculated_cost=None,
        provider_reported_cost=None,
        accounting_status="unavailable",
    )


def _repriced(result: RunResult) -> RunResult:
    """Price changed usage at the rates in effect when the run happened."""
    if (
        result.provider == "claude"
        and result.calculated_cost is not None
        and result.calculated_cost.pricing_version == "claude-cli-reported"
    ):
        return result
    provider = {
        "agy": "google",
        "claude": "anthropic",
        "dsh": DeepSeekHarnessAdapter.pricing_provider(result.inference_provider),
        "grok": "xai",
    }.get(result.provider)
    priced = result.provider in {"agy", "claude", "dsh", "grok", "opencode"}
    cost = (
        estimate_api_cost(
            result.model,
            result.usage,
            provider=provider,
            started_at=result.started_at,
            finished_at=result.finished_at,
        )
        if priced and result.usage is not None and result.model
        else None
    )
    return replace(result, calculated_cost=cost)


def migration_roots(registered: Iterable[Path], current: Path | None) -> list[Path]:
    roots = [root / "runs" for root in registered]
    if current is not None:
        roots.append(current / "runs")
    return [root for root in dict.fromkeys(roots) if root.is_dir()]


def print_counts(root: Path, counts: Counter[str]) -> None:
    print(root)
    for outcome, count in sorted(counts.items()):
        print(f"  {count:>7}  {outcome}")
