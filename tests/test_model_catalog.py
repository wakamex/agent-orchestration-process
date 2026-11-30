from __future__ import annotations

import json
import time
from pathlib import Path

import model_prices
from support import AOPTestCase, Capture, MonkeyPatch, fail, parametrize, raises

from agent_orchestration_process import cli, model_catalog, model_listing
from agent_orchestration_process.models import InferenceRoute
from agent_orchestration_process.model_catalog import ModelCatalog, ensure_catalog_fresh
from agent_orchestration_process.worktrees import AOPError


class ModelCatalogTest(AOPTestCase):
    def test_fresh_catalog_does_not_contact_network(
        self,
        monkeypatch: MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            model_catalog,
            "_download_catalog",
            lambda: fail("fresh cache should not be refreshed"),
        )

        catalog = ensure_catalog_fresh()

        assert catalog.model("openai", "gpt-5.6-sol") is not None

    def test_stale_catalog_is_refreshed_and_persisted(
        self,
        fresh_model_catalog: Path, monkeypatch: MonkeyPatch
    ) -> None:
        cached = json.loads(fresh_model_catalog.read_text())
        cached["fetched_at"] = time.time() - model_catalog.CATALOG_TTL_SECONDS - 1
        fresh_model_catalog.write_text(json.dumps(cached))
        replacement = ModelCatalog(
            providers={"new": {"models": {}}},
            fetched_at=time.time(),
            source=model_catalog.CATALOG_URL,
            sha256=model_catalog._catalog_hash({"new": {"models": {}}}),
        )
        monkeypatch.setattr(model_catalog, "_download_catalog", lambda: replacement)

        actual = ensure_catalog_fresh()

        assert actual == replacement
        assert json.loads(fresh_model_catalog.read_text())["providers"] == {
            "new": {"models": {}}
        }

    def test_stale_catalog_fails_closed_when_refresh_fails(
        self,
        fresh_model_catalog: Path, monkeypatch: MonkeyPatch
    ) -> None:
        cached = json.loads(fresh_model_catalog.read_text())
        cached["fetched_at"] = time.time() - model_catalog.CATALOG_TTL_SECONDS - 1
        fresh_model_catalog.write_text(json.dumps(cached))

        def fail() -> ModelCatalog:
            raise OSError("offline")

        monkeypatch.setattr(model_catalog, "_download_catalog", fail)

        with raises(AOPError, match="cached data is 24.0 hours old: offline"):
            ensure_catalog_fresh()

    def test_non_dispatch_cli_commands_skip_the_catalog_preflight(
        self,
        monkeypatch: MonkeyPatch,
    ) -> None:
        calls = []
        monkeypatch.setattr(
            cli,
            "ensure_catalog_fresh",
            lambda **options: calls.append(options) or object(),
        )

        with raises(SystemExit) as exit_info:
            cli.main(["--version"])

        assert exit_info.value.code == 0
        assert calls == []

        assert cli.main(["profile", "explain", "sealed", "--json"]) == 0
        assert calls == []

    def test_native_model_parsers_and_pricing(
        self,
        fresh_model_catalog: Path, monkeypatch: MonkeyPatch
    ) -> None:
        catalog = ensure_catalog_fresh()
        commands = []
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        # The installed `agent` may be the Grok agent host; the stub answers `agent`.
        monkeypatch.setenv("AOP_CURSOR_BIN", "agent")
        monkeypatch.setattr(model_listing, "require_supported_agy", lambda binary: None)
        monkeypatch.setattr(
            model_listing,
            "resolve_codex_route",
            lambda *args, **kwargs: (None, None, None),
        )

        monkeypatch.setattr(
            model_listing,
            "_codex_model_response",
            lambda binary: {
                "id": 2,
                "result": {
                    "data": [{"model": "gpt-5.6-sol", "displayName": "GPT-5.6 Sol"}]
                },
            },
        )

        def run(command: list[str], *, input: str | None = None) -> str:
            commands.append(command)
            if command[0] == "agent":
                return "Available models\n\ngpt-5.6-sol-high - Sol High\n"
            if command[0] == "agy":
                return json.dumps(
                    {
                        "status": "SUCCESS",
                        "command": {
                            "name": "models",
                            "data": {
                                "models": [
                                    {
                                        "id": "gemini-3.5-flash-low",
                                        "label": "Gemini Flash",
                                    }
                                ]
                            },
                        },
                    }
                )
            if command[0] == "opencode":
                return "opencode/deepseek-v4-flash\n"
            if command[0] == "grok":
                return "Available models:\n  * grok-build (default)\n  * grok-4.5\n"
            if command[0] == "devin":
                return json.dumps(
                    {
                        "families": [
                            {
                                "family_label": "SWE-1.7",
                                "variants": [
                                    {
                                        "model_uid": "swe-1-7",
                                        "label": "SWE-1.7 Max",
                                        "cost_tier": "Free",
                                    },
                                    {
                                        "model_uid": "swe-1-7-lightning",
                                        "label": "SWE-1.7 Lightning Max",
                                        "cost_tier": "Med cost",
                                        "cost_summary": (
                                            "$2.5 / MTok In · $12.5 / MTok Out"
                                        ),
                                    },
                                ],
                            }
                        ]
                    }
                )
            raise AssertionError(command)

        monkeypatch.setattr(model_listing, "_run", run)

        codex = model_listing.list_models("codex", catalog)[0]
        cursor = model_listing.list_models("cursor", catalog)[0]
        agy = model_listing.list_models("agy", catalog)[0]
        devin = model_listing.list_models("devin", catalog)
        opencode = model_listing.list_models("opencode", catalog)[0]
        grok = model_listing.list_models("grok", catalog)
        dsh = model_listing.list_models("dsh", catalog)

        sol = model_prices.rates("gpt-5.6-sol", provider="openai")
        assert codex.input_per_million_usd == sol.input
        assert codex.price_scope == "api-equivalent"
        assert cursor.input_per_million_usd == sol.input
        assert agy.availability == "account"
        assert ["agy", "--output-format", "json", "models"] in commands
        assert devin[0].model == "swe-1-7"
        assert devin[0].input_per_million_usd == 0
        assert devin[0].output_per_million_usd == 0
        assert devin[1].input_per_million_usd == 2.5
        assert devin[1].output_per_million_usd == 12.5
        assert devin[1].pricing_source == "Devin CLI account model inventory"
        assert opencode.availability == "account"
        assert [item.model for item in grok] == ["grok-build", "grok-4.5"]
        assert grok[0].price_scope == "unknown"
        grok_rates = model_prices.rates("grok-4.5", provider="xai")
        assert grok[1].input_per_million_usd == grok_rates.input
        assert grok[1].output_per_million_usd == grok_rates.output
        assert [item.model for item in dsh] == [
            "deepseek-flash",
            "deepseek-v4-flash",
            "deepseek-v4-pro",
        ]
        assert dsh[0].availability == "installed-default"
        flash = model_prices.rates("deepseek-flash", provider="deepseek")
        assert dsh[0].input_per_million_usd == flash.input
        assert dsh[0].price_scope == (
            f"api-equivalent-{flash.period.replace('_', '-')}"
        )
        assert dsh[1].input_per_million_usd == (
            model_prices.rates("deepseek-v4-flash", provider="deepseek").input
        )

    def test_agy_model_inventory_rejects_an_invalid_structured_response(
        self,
        fresh_model_catalog: Path, monkeypatch: MonkeyPatch
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        monkeypatch.setattr(model_listing, "require_supported_agy", lambda binary: None)
        monkeypatch.setattr(model_listing, "_run", lambda command: '{"status":"SUCCESS"}')

        with raises(AOPError, match="agy returned an invalid model catalog"):
            model_listing.list_models("agy", ensure_catalog_fresh())

    def test_models_json_reports_catalog_provenance(
        self,
        capsys: Capture, monkeypatch: MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            cli,
            "list_models",
            lambda agent, catalog, provider=None, **options: [
                model_listing.AvailableModel(
                    agent=agent,
                    model="example",
                    name="Example",
                    availability="account",
                    price_scope="unknown",
                )
            ],
        )

        assert cli.main(["models", "--agent", "codex", "--json"]) == 0

        output = json.loads(capsys.readouterr().out)
        assert output["models"][0]["model"] == "example"
        assert output["catalog"]["source"] == model_catalog.CATALOG_URL
        assert len(output["catalog"]["sha256"]) == 64

    def test_codex_provider_inventory_reports_route_and_authenticated_snapshot(
        self,
        capsys: Capture, monkeypatch: MonkeyPatch
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        route = InferenceRoute(
            provider="zai-coding-plan",
            native_provider="zai",
            endpoint="https://api.z.ai/api/v1",
            wire_api="responses",
            credential_env="ZAI_API_KEY",
            authenticated=True,
            inventory_retrieved_at="2026-08-28T00:00:00+00:00",
            inventory_sha256="b" * 64,
            inventory_models=({"slug": "glm-5.3-flash", "display_name": "GLM-5.3 Flash"},),
        )
        monkeypatch.setattr(
            model_listing,
            "resolve_codex_route",
            lambda *args, **kwargs: ("zai-coding-plan", None, route),
        )

        assert (
            cli.main(
                [
                    "models",
                    "--agent",
                    "codex",
                    "--provider",
                    "zai-coding-plan",
                    "--json",
                ]
            )
            == 0
        )

        output = json.loads(capsys.readouterr().out)
        model = output["models"][0]
        assert model["model"] == "glm-5.3-flash"
        assert model["inference_provider"] == "zai-coding-plan"
        assert model["authenticated"] is True
        assert model["inventory_sha256"] == "b" * 64
        assert model["input_per_million_usd"] == (
            model_prices.rates("glm-5.3-flash", provider="zai").input
        )

    def test_hermes_uses_live_provider_prices(
        self,
        monkeypatch: MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        monkeypatch.setattr(
            model_listing, "_run", lambda command, **options: '{"provider":"nous"}\n'
        )
        monkeypatch.setattr(
            model_listing,
            "_fetch_nous_models",
            lambda: [
                {
                    "id": "deepseek/deepseek-v4-flash-0731",
                    "name": "DeepSeek V4 Flash 0731",
                    "pricing": {
                        "prompt": "0.000000009",
                        "completion": "0.000000018",
                        "input_cache_read": "0.0000000018",
                    },
                }
            ],
        )

        model = model_listing.list_models("hermes", ensure_catalog_fresh())[0]

        assert model.availability == "account-endpoint"
        assert model.price_scope == "provider"
        assert model.input_per_million_usd == 0.009
        assert model.output_per_million_usd == 0.018
        assert model.pricing_source == model_listing.NOUS_MODELS_URL

    def test_hermes_catalog_follows_the_configured_provider(
        self,
        monkeypatch: MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        monkeypatch.setattr(
            model_listing, "_run", lambda command, **options: '{"provider":"xai-oauth"}\n'
        )

        model = model_listing.list_models("hermes", ensure_catalog_fresh())[0]

        assert model.model == "grok-4.5"
        assert model.availability == "catalog"
        assert model.price_scope == "api-equivalent"
        assert model.input_per_million_usd == 2
        assert model.output_per_million_usd == 6

    @parametrize("with_catalog", [True, False])
    def test_hermes_lists_configured_model_missing_from_catalog(
        self,
        monkeypatch: MonkeyPatch,
        with_catalog: bool,
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)

        def run(command: list[str], **options: object) -> str:
            assert command == ["hermes", "config", "get", "model", "--json"]
            return json.dumps({"provider": "xai-oauth", "default": "grok-launch"})

        monkeypatch.setattr(model_listing, "_run", run)
        catalog = ensure_catalog_fresh() if with_catalog else ModelCatalog({}, 0, "", "")
        rows = {row.model: row for row in model_listing.list_models("hermes", catalog)}
        selected = rows["grok-launch"]
        assert selected.availability == "configured"
        assert selected.inference_provider == "xai-oauth"
        assert selected.inventory_source == "hermes config get model --json"
        assert selected.inventory_retrieved_at
        assert selected.authenticated is False
        assert selected.price_scope == "unknown"
        assert selected.input_per_million_usd is None
        if with_catalog:
            assert rows["grok-4.5"].availability == "catalog"

    def test_hermes_configured_model_uses_exact_provider_prices_without_duplicates(
        self,
        monkeypatch: MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        monkeypatch.setattr(
            model_listing,
            "_run",
            lambda command: json.dumps(
                {
                    "provider": "xai-oauth",
                    "default": "grok-4.5",
                }
            ),
        )
        rows = model_listing.list_models("hermes", ensure_catalog_fresh())
        selected = [row for row in rows if row.model == "grok-4.5"]
        assert len(selected) == 1
        assert selected[0].availability == "configured"
        assert selected[0].input_per_million_usd == 2

    @parametrize("config", [[], {"provider": "xai-oauth", "default": 123}])
    def test_hermes_rejects_malformed_native_model_configuration(
        self,
        monkeypatch: MonkeyPatch,
        config: object,
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        monkeypatch.setattr(model_listing, "_run", lambda command: json.dumps(config))
        with raises(AOPError, match="Hermes model configuration"):
            model_listing.list_models("hermes", ensure_catalog_fresh())

    @parametrize("refresh", [True, False])
    def test_opencode_refresh_reaches_native_inventory(
        self,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
        refresh: bool,
    ) -> None:
        monkeypatch.setattr(model_listing, "_require_binary", lambda binary: None)
        commands = []

        def run(command: list[str], **options: object) -> str:
            commands.append(command)
            return "opencode/claude-launch\n"

        monkeypatch.setattr(model_listing, "_run", run)
        catalog = ensure_catalog_fresh()

        def fresh(**options: object) -> ModelCatalog:
            assert options == {"force": refresh}
            return catalog

        monkeypatch.setattr(cli, "ensure_catalog_fresh", fresh)
        args = ["models", "--agent", "opencode", "--json"] + (
            ["--refresh"] if refresh else []
        )
        assert cli.main(args) == 0
        assert commands == [["opencode", "models"] + (["--refresh"] if refresh else [])]
        output = json.loads(capsys.readouterr().out)
        assert output["models"][0]["model"] == "opencode/claude-launch"
        assert output["models"][0]["price_scope"] == "unknown"

    def test_model_discovery_overlaps_harnesses_and_preserves_results(
        self,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        from threading import Barrier

        ready = Barrier(3, timeout=5)
        calls = []

        def discover(agent, catalog, provider=None, *, refresh=False):
            calls.append(agent)
            assert refresh is True
            # Every query must start before any can complete. Serial dispatch breaks
            # this contract without relying on wall-clock speed assertions.
            ready.wait()
            if agent == "cursor":
                raise AOPError("native inventory unavailable")
            return [
                model_listing.AvailableModel(
                    agent=agent,
                    model="new-model",
                    name="New model",
                    availability="native-advertised",
                    price_scope="unknown",
                )
            ]

        monkeypatch.setattr(cli, "list_models", discover)
        result = cli._report_models(
            ["codex", "cursor", "claude", "codex"],
            ensure_catalog_fresh(),
            json_output=True,
            refresh=True,
        )
        output = json.loads(capsys.readouterr().out)
        assert result == 1
        assert sorted(calls) == ["claude", "codex", "cursor"]
        assert [row["agent"] for row in output["models"]] == ["claude", "codex"]
        assert output["errors"] == {"cursor": "native inventory unavailable"}
