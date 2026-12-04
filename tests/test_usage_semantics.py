from __future__ import annotations

import json
from pathlib import Path

from support import AOPTestCase, raises

from agent_orchestration_process.models import TOKEN_USAGE_SCHEMA, RunResult
from agent_orchestration_process.pricing import TokenUsage
from agent_orchestration_process.runner import (
    AgyAdapter,
    ClaudeAdapter,
    CodexAdapter,
    CursorAdapter,
    DeepSeekHarnessAdapter,
    DevinAdapter,
    GrokAdapter,
    OpenCodeAdapter,
)


def _usage_tuple(usage: TokenUsage) -> tuple[int, int, int, int]:
    return (
        usage.input_tokens,
        usage.cached_input_tokens,
        usage.output_tokens,
        usage.reasoning_output_tokens,
    )


def _result_dict(
    provider: str,
    usage: dict[str, int],
    *,
    inference_provider: str | None = None,
) -> dict[str, object]:
    return {
        "run_id": "run",
        "provider": provider,
        "mode": "agent",
        "task": "task",
        "model": "model",
        "effort": None,
        "session_id": "session",
        "command": [],
        "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:00:01+00:00",
        "duration_seconds": 1.0,
        "time_to_first_event_seconds": None,
        "time_to_first_response_seconds": None,
        "exit_code": 0,
        "timed_out": False,
        "error": None,
        "final_message": "answer",
        "usage": usage,
        "calculated_cost": None,
        "inference_provider": inference_provider,
    }


class UsageSemanticsTest(AOPTestCase):
    def test_codex_retained_terminal_usage_is_already_normalized(self) -> None:
        events = [
            {
                "id": 2,
                "result": {
                    "thread": {"id": "thread", "turns": []},
                    "model": "gpt-5.6-sol",
                },
            },
            {
                "id": 3,
                "result": {"turn": {"id": "turn", "items": [], "status": "inProgress"}},
            },
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": "thread",
                    "turnId": "turn",
                    "tokenUsage": {
                        "last": {
                            "inputTokens": 34_709,
                            "cachedInputTokens": 13_056,
                            "outputTokens": 397,
                            "reasoningOutputTokens": 135,
                            "totalTokens": 35_106,
                        },
                        "total": {
                            "inputTokens": 34_709,
                            "cachedInputTokens": 13_056,
                            "outputTokens": 397,
                            "reasoningOutputTokens": 135,
                            "totalTokens": 35_106,
                        },
                    },
                },
            },
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread",
                    "turn": {"id": "turn", "items": [], "status": "completed"},
                },
            },
        ]

        parsed = CodexAdapter._parse_events("\n".join(map(json.dumps, events)))

        assert parsed["completed"]
        assert parsed["usage_observed"]
        assert _usage_tuple(parsed["usage"]) == (34_709, 13_056, 397, 135)
        assert [_usage_tuple(usage) for usage in parsed["request_usages"]] == [
            (34_709, 13_056, 397, 135)
        ]

    def test_codex_sums_current_turn_updates_without_resumed_thread_history(self) -> None:
        def usage_event(turn_id: str, input_tokens: int, output_tokens: int) -> dict:
            breakdown = {
                "inputTokens": input_tokens,
                "cachedInputTokens": 0,
                "outputTokens": output_tokens,
                "reasoningOutputTokens": 0,
                "totalTokens": input_tokens + output_tokens,
            }
            return {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": "thread",
                    "turnId": turn_id,
                    "tokenUsage": {"last": breakdown, "total": breakdown},
                },
            }

        events = [
            usage_event("previous-turn", 1000, 100),
            {
                "id": 2,
                "result": {
                    "thread": {"id": "thread", "turns": []},
                    "model": "gpt-5.6-sol",
                },
            },
            {
                "id": 3,
                "result": {
                    "turn": {"id": "current-turn", "items": [], "status": "inProgress"}
                },
            },
            usage_event("current-turn", 10, 2),
            usage_event("current-turn", 20, 3),
            usage_event("other-turn", 2000, 200),
            {
                "method": "turn/completed",
                "params": {
                    "threadId": "thread",
                    "turn": {
                        "id": "current-turn",
                        "items": [],
                        "status": "completed",
                    },
                },
            },
        ]

        parsed = CodexAdapter._parse_events("\n".join(map(json.dumps, events)))

        assert parsed["usage_observed"]
        assert _usage_tuple(parsed["usage"]) == (30, 0, 5, 0)
        assert [_usage_tuple(usage) for usage in parsed["request_usages"]] == [
            (10, 0, 2, 0),
            (20, 0, 3, 0),
        ]

    def test_claude_retained_result_adds_cache_creation_and_read_to_input(self) -> None:
        event = {
            "type": "result",
            "subtype": "success",
            "session_id": "session",
            "result": "answer",
            "usage": {
                "input_tokens": 2,
                "cache_creation_input_tokens": 11_802,
                "cache_read_input_tokens": 15_190,
                "output_tokens": 58,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": 10_000,
                    "ephemeral_5m_input_tokens": 1_802,
                },
            },
        }

        usage = ClaudeAdapter._parse(json.dumps(event))["usage"]

        assert isinstance(usage, TokenUsage)
        assert _usage_tuple(usage) == (26_994, 15_190, 58, 0)
        assert usage.cache_write_input_tokens == 11_802
        assert usage.cache_write_1h_input_tokens == 10_000

    def test_codex_names_its_last_retry_error(self) -> None:
        from agent_orchestration_process.runner import CodexAdapter

        def retry(status: int, details: str) -> str:
            return json.dumps({"method": "error", "params": {"error": {
                "message": "Reconnecting... 1/5",
                "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": status}},
                "additionalDetails": details}}})

        parsed = CodexAdapter._parse_events("\n".join([
            retry(403, "unexpected status 403 Forbidden: Unknown error, url: wss://example.invalid/x"),
            retry(429, "exceeded retry limit, last status: 429 Too Many Requests, request id: abc"),
        ]))

        assert parsed["provider_error"] == "exceeded retry limit, last status: 429 Too Many Requests"
        assert CodexAdapter._provider_error({"message": "Reconnecting... 2/5", "codexErrorInfo": {
            "responseStreamDisconnected": {"httpStatusCode": 503}}}) == "HTTP 503: Reconnecting... 2/5"

    def test_codex_usage_and_facts_cover_only_this_turn_counted_once(self) -> None:
        from agent_orchestration_process.runner import CodexAdapter, codex_quota

        def update(turn: str, total: int, last: int) -> str:
            return json.dumps({"method": "thread/tokenUsage/updated", "emittedAtMs": total,
                               "params": {"turnId": turn, "tokenUsage": {
                                   "total": {"inputTokens": total}, "last": {"inputTokens": last}}}})

        def limits(weekly: int) -> str:
            return json.dumps({"method": "account/rateLimits/updated", "emittedAtMs": 0,
                               "params": {"rateLimits": {
                                   "limitId": "codex",
                                   "primary": {"usedPercent": 1, "windowDurationMins": 300},
                                   "secondary": {"usedPercent": weekly, "windowDurationMins": 10080},
                                   "credits": {"hasCredits": True}, "planType": "plus"}}})

        output = "\n".join([
            json.dumps({"id": 3, "result": {"turn": {"id": "now"}}}),
            # A resumed thread's earlier turn, then this turn's two requests,
            # one update repeated, and two limit reports after the second.
            update("before", 500, 500), limits(50),
            update("now", 600, 100), limits(60),
            update("now", 600, 100),
            update("now", 650, 50), limits(99), limits(100),
        ])

        usage = CodexAdapter._parse_events(output)["usage"]
        quota = codex_quota(output)

        assert usage.input_tokens == 150
        assert quota["turn_id"] == "now"
        assert [fact["tokens"]["input_tokens"] for fact in quota["request_facts"]] == [100, 50]
        assert quota["request_facts"][1]["limits_after"]["secondary"]["used_percent"] == 100
        assert quota["request_facts"][0]["limits_after"]["limit_id"] == "codex"

    def test_codex_runs_past_a_plan_limit_are_billed_to_credits(self) -> None:
        from agent_orchestration_process.models import BillingProvenance
        from agent_orchestration_process.runner import codex_quota_billing

        counter = iter(range(1, 100))

        def request() -> str:
            return json.dumps({"method": "thread/tokenUsage/updated", "params": {
                "tokenUsage": {"total": {"totalTokens": next(counter) * 100},
                               "last": {"inputTokens": 90, "cachedInputTokens": 40,
                                        "outputTokens": 10, "reasoningOutputTokens": 3}}}})

        def limits(five_hour: int, weekly: int, credits: bool = True) -> str:
            return json.dumps({"method": "account/rateLimits/updated", "params": {"rateLimits": {
                "primary": {"usedPercent": five_hour, "windowDurationMins": 300},
                "secondary": {"usedPercent": weekly, "windowDurationMins": 10080},
                "credits": {"hasCredits": credits, "unlimited": False, "balance": "9.5"},
                "planType": "plus", "rateLimitReachedType": None,
            }}})

        def billed(*events: str) -> BillingProvenance:
            plan = BillingProvenance(
                route="subscription", credential_source="chatgpt-oauth", detected_by="test"
            )
            return codex_quota_billing(plan, "\n".join(events))

        # Codex reports the limits after each request's usage.
        within = billed(request(), limits(10, 40), request(), limits(11, 41))
        weekly = billed(request(), limits(10, 100), request(), limits(11, 100))
        five_hour = billed(request(), limits(100, 60))
        crossing = billed(request(), limits(90, 99), request(), limits(100, 100), request())
        refused = billed(request(), limits(10, 100, credits=False))
        # The weekly window resets after the first request.
        reset = billed(request(), limits(10, 100), request(), limits(5, 3))

        assert within.route == "subscription"
        assert (within.quota["requests"], within.quota["requests_past_limit"]) == (2, 0)
        assert weekly.route == five_hour.route == "provider-credits"
        assert (weekly.quota["requests"], weekly.quota["requests_past_limit"]) == (2, 2)
        assert weekly.quota["usage_past_limit"] == {
            "input_tokens": 180, "cached_input_tokens": 80, "cache_write_input_tokens": 0,
            "output_tokens": 20, "reasoning_output_tokens": 6,
        }
        assert weekly.credential_source == "chatgpt-oauth"
        assert weekly.quota["windows"][1] == {
            "name": "secondary", "window_minutes": 10080,
            "used_percent_start": 100, "used_percent_end": 100,
        }
        assert "credits_balance_start" not in weekly.quota
        # Each request's facts: its time, tokens and the report after it.
        fact = weekly.quota["request_facts"][0]
        assert fact["tokens"] == {
            "input_tokens": 90, "cached_input_tokens": 40, "cache_write_input_tokens": 0,
            "output_tokens": 10, "reasoning_output_tokens": 3,
        }
        assert fact["limits_after"]["secondary"] == {
            "used_percent": 100, "window_minutes": 10080, "resets_at": None,
        }
        assert (fact["limits_after"]["has_credits"], fact["limits_after"]["unlimited_credits"]) == (
            True, False,
        )
        assert len(crossing.quota["request_facts"]) == 3
        assert crossing.quota["request_facts"][2]["limits_after"] is None
        # The request that fills the window is the plan's; only the next is credits.
        assert crossing.route == "subscription"
        assert (crossing.quota["requests"], crossing.quota["requests_past_limit"]) == (3, 1)
        assert crossing.quota["usage_past_limit"]["input_tokens"] == 90
        assert refused.route == "subscription"
        assert refused.quota["requests_past_limit"] == 0
        # The first request after a window reset is the plan's again.
        assert reset.route == "subscription"
        assert (reset.quota["requests"], reset.quota["requests_past_limit"]) == (2, 1)
        # An update that repeats the running total is not another request.
        repeat = json.dumps({"method": "thread/tokenUsage/updated", "params": {
            "tokenUsage": {"total": {"totalTokens": 9999}}}})
        assert billed(repeat, repeat, limits(10, 40)).quota["requests"] == 1
        assert billed() == BillingProvenance(
            route="subscription", credential_source="chatgpt-oauth", detected_by="test"
        )

    def test_claude_run_of_several_turns_counts_every_turn(self) -> None:
        # Each turn ends in a result event with that turn's usage alone, and
        # total_cost_usd and modelUsage are running totals.
        def result(read: int, output: int, cost: float, total_read: int) -> str:
            return json.dumps({
                "type": "result", "subtype": "success", "session_id": "session",
                "result": "answer", "total_cost_usd": cost,
                "usage": {"input_tokens": 1, "cache_read_input_tokens": read,
                          "cache_creation_input_tokens": 0, "output_tokens": output},
                "modelUsage": {"claude-haiku-5-5": {
                    "inputTokens": 2, "cacheReadInputTokens": total_read,
                    "cacheCreationInputTokens": 0, "outputTokens": 30}},
            })

        parsed = ClaudeAdapter._parse("\n".join([
            result(1_000, 20, 0.5, 1_000),
            result(300, 10, 0.6, 1_300),
        ]))

        assert _usage_tuple(parsed["usage"]) == (1_302, 1_300, 30, 0)
        assert parsed["cost"].amount_usd == 0.6
        assert parsed["cost_is_cumulative"] is False

    def test_claude_uncached_input_counts_each_call_once(self) -> None:
        # With prompt caching off, Claude Code 2.1.330's result summary counts
        # the input twice, and its cost with it; the call's own usage is right.
        call = {"input_tokens": 40_618, "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0, "output_tokens": 1}
        events = [
            {"type": "assistant", "session_id": "session",
             "message": {"id": "msg_1", "content": [], "usage": call}},
            {"type": "result", "subtype": "success", "session_id": "session",
             "result": "answer", "total_cost_usd": 0.0081256,
             "usage": {**call, "input_tokens": 81_236, "output_tokens": 4}},
        ]

        parsed = ClaudeAdapter._parse("\n".join(json.dumps(event) for event in events))

        assert _usage_tuple(parsed["usage"]) == (40_618, 0, 4, 0)
        assert parsed["calls_corrected"] is True
        assert parsed["cost"] is None  # priced again from the corrected counts

    def test_claude_resumed_cumulative_model_usage_subtracts_parent_cost(self) -> None:
        events = [
            {"type": "system", "subtype": "init", "model": "claude-haiku-5-5"},
            {
                "type": "result",
                "subtype": "success",
                "session_id": "session",
                "result": "answer",
                "total_cost_usd": 0.45,
                "usage": {
                    "input_tokens": 10,
                    "cache_creation_input_tokens": 200,
                    "cache_read_input_tokens": 500,
                    "output_tokens": 40,
                },
                "modelUsage": {
                    "claude-haiku-5-5": {
                        "inputTokens": 20,
                        "cacheCreationInputTokens": 400,
                        "cacheReadInputTokens": 500,
                        "outputTokens": 90,
                        "costUSD": 0.45,
                    }
                },
            },
        ]
        raw = "\n".join(map(json.dumps, events))

        with_parent = ClaudeAdapter._parse(
            raw, resumed=True, previous_total_cost_usd=0.30
        )
        without_parent = ClaudeAdapter._parse(raw, resumed=True)
        fresh = ClaudeAdapter._parse(raw)

        assert with_parent["cost_is_cumulative"] is True
        assert with_parent["cost"].amount_usd == 0.15
        assert without_parent["cost_is_cumulative"] is True
        assert without_parent["cost"] is None
        # A fresh run's modelUsage can exceed its usage through another model,
        # such as a subagent's, and its reported cost is already its own.
        assert fresh["cost_is_cumulative"] is False
        assert fresh["cost"].amount_usd == 0.45

    def test_agy_usage_is_this_invocations_steps_with_disjoint_cache(self) -> None:
        def step(input_tokens: int, cache_read: int, output: int, thinking: int) -> dict:
            return {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conversation",
                    "usage": {
                        "input_tokens": input_tokens,
                        "cache_read_tokens": cache_read,
                        "output_tokens": output,
                        "thinking_tokens": thinking,
                    },
                },
            }

        events = [
            step(200_000, 390_699, 40_000, 30_000),
            step(16_004, 0, 1_309, 165),
            {
                "event": "result",
                "result": {
                    "conversation_id": "conversation",
                    "status": "SUCCESS",
                    "response": "answer",
                    # A resumed conversation's running total, from earlier runs too.
                    "usage": {
                        "input_tokens": 5_127_032,
                        "cache_read_tokens": 142_567_888,
                        "output_tokens": 1_603_877,
                    },
                },
            },
        ]

        usage = AgyAdapter._parse("\n".join(map(json.dumps, events)))["usage"]

        assert isinstance(usage, TokenUsage)
        assert _usage_tuple(usage) == (606_703, 390_699, 41_309, 30_165)

    def test_cursor_retained_result_adds_cache_read_and_write_to_input(self) -> None:
        event = {
            "type": "result",
            "subtype": "success",
            "session_id": "session",
            "result": "answer",
            "usage": {
                "inputTokens": 8_125,
                "cacheReadTokens": 66_529,
                "cacheWriteTokens": 11,
                "outputTokens": 2_294,
            },
        }

        usage = CursorAdapter._parse(json.dumps(event))["usage"]

        assert isinstance(usage, TokenUsage)
        assert _usage_tuple(usage) == (74_665, 66_529, 2_294, 0)
        assert usage.cache_write_input_tokens == 11

    def test_devin_retained_atif_metrics_use_prompt_total_and_cached_subset(
        self,
        tmp_path: Path,
    ) -> None:
        export = tmp_path / "trajectory.json"
        export.write_text(
            json.dumps(
                {
                    "schema_version": "ATIF-v1.6",
                    "session_id": "session",
                    "steps": [
                        {"source": "user", "message": "prompt"},
                        {
                            "source": "agent",
                            "message": "answer",
                            "metrics": {
                                "prompt_tokens": 15_356,
                                "cached_tokens": 292,
                                "completion_tokens": 758,
                            },
                        },
                    ],
                }
            )
        )

        usage = DevinAdapter._parse_export(export, "prompt")["usage"]

        assert isinstance(usage, TokenUsage)
        assert _usage_tuple(usage) == (15_356, 292, 758, 0)

    def test_devin_fresh_export_rejects_a_foreign_user_prompt(self, tmp_path: Path) -> None:
        export = tmp_path / "trajectory.json"
        export.write_text(
            json.dumps(
                {
                    "schema_version": "ATIF-v1.6",
                    "session_id": "foreign-session",
                    "steps": [
                        {"source": "user", "message": "another run"},
                        {"source": "agent", "message": "foreign answer"},
                    ],
                }
            )
        )

        parsed = DevinAdapter._parse_export(
            export,
            "current run",
            allow_missing_prompt=True,
        )

        assert parsed["error"] == (
            "Devin trajectory export did not contain the current prompt"
        )

    def test_opencode_retained_step_adds_cache_to_input_and_reasoning_to_output(self) -> None:
        event = {
            "type": "step_finish",
            "sessionID": "session",
            "part": {
                "type": "step-finish",
                "tokens": {
                    "total": 30_560,
                    "input": 6_498,
                    "cache": {"read": 18_891, "write": 0},
                    "output": 5_160,
                    "reasoning": 11,
                },
            },
        }

        usage = OpenCodeAdapter._parse(json.dumps(event), "model")["usage"]

        assert isinstance(usage, TokenUsage)
        assert _usage_tuple(usage) == (25_389, 18_891, 5_171, 11)

    def test_opencode_steps_are_separate_timed_requests(self) -> None:
        def step(timestamp: int, tokens: dict[str, object]) -> str:
            return json.dumps(
                {
                    "type": "step_finish",
                    "timestamp": timestamp,
                    "sessionID": "session",
                    "part": {"type": "step-finish", "tokens": tokens},
                }
            )

        first = {"input": 1, "output": 2, "reasoning": 1, "cache": {"read": 3, "write": 4}}
        second = {"input": 40, "output": 5, "reasoning": 1, "cache": {"read": 7}}
        parsed = OpenCodeAdapter._parse(
            "\n".join([step(1_789_000_000_000, first), step(1_789_000_000_500, second)]),
            "model",
        )

        assert parsed["requests"] == [
            (
                TokenUsage(8, 3, 3, 1, cache_write_input_tokens=4),
                "2026-09-10T00:26:40+00:00",
            ),
            (TokenUsage(47, 7, 6, 1), "2026-09-10T00:26:40.500000+00:00"),
        ]
        assert parsed["usage"] == TokenUsage(55, 10, 9, 2, cache_write_input_tokens=4)
        assert parsed["duration_seconds"] == 0.5

    def test_grok_terminal_usage_has_total_output_and_disjoint_input_cache(self) -> None:
        event = {
            "type": "end",
            "sessionId": "session",
            "usage": {
                "input_tokens": 40,
                "cache_read_input_tokens": 10,
                "cache_creation_input_tokens": 5,
                "output_tokens": 20,
                "reasoning_tokens": 7,
                "total_tokens": 75,
            },
        }

        usage = GrokAdapter._parse(json.dumps(event), "grok-4.5")["usage"]

        assert isinstance(usage, TokenUsage)
        assert _usage_tuple(usage) == (55, 10, 20, 7)
        assert usage.cache_write_input_tokens == 5

    def test_dsh_disjoint_harness_usage_is_normalized(self) -> None:
        event = {
            "type": "aop.dsh.result",
            "session_id": "session",
            "model": "model",
            "final_message": "answer",
            "usage": {
                "input_tokens": 64,
                "cached_input_tokens": 7_424,
                "cache_write_input_tokens": 3,
                "output_tokens": 4,
                "reasoning_output_tokens": 2,
            },
        }

        usage = DeepSeekHarnessAdapter._parse(json.dumps(event))["usage"]

        assert isinstance(usage, TokenUsage)
        assert _usage_tuple(usage) == (7_491, 7_424, 4, 2)
        assert usage.cache_write_input_tokens == 3

    def test_versioned_result_round_trips_without_renormalization(self) -> None:
        raw = _result_dict(
            "agy",
            {
                "input_tokens": 40,
                "cached_input_tokens": 30,
                "cache_write_input_tokens": 5,
                "cache_write_1h_input_tokens": 2,
                "output_tokens": 20,
                "reasoning_output_tokens": 7,
            },
        )
        raw["usage_schema"] = TOKEN_USAGE_SCHEMA
        raw["state_root"] = "/project/.aop"
        raw["accounting_status"] = "complete"

        result = RunResult.from_dict(raw)
        serialized = result.to_dict()
        round_tripped = RunResult.from_dict(serialized)

        assert serialized["usage_schema"] == TOKEN_USAGE_SCHEMA
        assert round_tripped == result
        assert _usage_tuple(round_tripped.usage) == (40, 30, 20, 7)
        assert round_tripped.usage.cache_write_input_tokens == 5
        assert round_tripped.usage.cache_write_1h_input_tokens == 2

    def test_versioned_complete_result_preserves_measured_zero_usage(self) -> None:
        raw = _result_dict("codex", {})
        raw["usage_schema"] = TOKEN_USAGE_SCHEMA
        raw["state_root"] = "/project/.aop"
        raw["accounting_status"] = "complete"

        result = RunResult.from_dict(raw)

        assert result.accounting_status == "complete"
        assert result.usage == TokenUsage()
        assert result.to_dict()["usage"] == {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "cache_write_input_tokens": 0,
            "cache_write_1h_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_output_tokens": 0,
        }

    def test_unknown_usage_schema_is_rejected(self) -> None:
        raw = _result_dict("codex", {})
        raw["usage_schema"] = "future"

        with raises(ValueError, match="unsupported token usage schema"):
            RunResult.from_dict(raw)
