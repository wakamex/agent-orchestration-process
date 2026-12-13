from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import shutil
import socket
import subprocess
import sys
import time
import threading
from pathlib import Path

import model_prices
from support import AOPTestCase, Capture, MonkeyPatch, fail, parametrize, raises, skip
from shared_fixtures import api_cost

from agent_orchestration_process import __version__
from agent_orchestration_process import runner as runner_module
from agent_orchestration_process.cli import build_parser, main
from agent_orchestration_process.locks import exclusive_lock, task_lock_path
from agent_orchestration_process.models import RunRequest
from agent_orchestration_process.runner import (
    RunStore,
    normalize_artifacts,
    AgentRunner,
    CodexAdapter,
    ClaudeAdapter,
    CursorAdapter,
    _capture_process,
    _codex_no_web_config,
    _filtered_environment,
    _isolated_root_command,
    _launch_environment,
    _provider_command,
    _provider_runtime,
)
from agent_orchestration_process.worktrees import (
    AdmissionRefused,
    AOPError,
    WorktreeManager,
    git,
    results_archive_dir,
)


SESSION_ID = "019f4da1-342f-7670-8aac-25999973b294"


class RunnerTest(AOPTestCase):
    @parametrize("explicit_selection", [True, False])
    def test_installed_codex_accepts_no_web_permission_profile_without_a_turn(
        self,
        tmp_path: Path,
        explicit_selection: bool,
    ) -> None:
        binary = shutil.which("codex")
        if binary is None:
            skip("Codex is not installed")

        codex_home = tmp_path / "codex-home"
        worktree = tmp_path / "worktree"
        codex_home.mkdir()
        worktree.mkdir()
        codex_home.joinpath("config.toml").write_text(
            'model_provider = "contract-check"\n'
            "[model_providers.contract-check]\n"
            'name = "Contract check"\n'
            'base_url = "http://127.0.0.1:9/v1"\n'
            'wire_api = "responses"\n'
            "requires_openai_auth = false\n"
        )
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.endswith("_API_KEY")
        }
        environment["CODEX_HOME"] = os.fspath(codex_home)
        process = subprocess.Popen(
            [binary, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=environment,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        buffered = b""

        def send(value: dict[str, object]) -> None:
            process.stdin.write(json.dumps(value).encode() + b"\n")
            process.stdin.flush()

        def response(response_id: int) -> dict[str, object]:
            nonlocal buffered
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                for _key, _events in selector.select(deadline - time.monotonic()):
                    chunk = os.read(process.stdout.fileno(), 65536)
                    if not chunk:
                        fail("Codex app-server exited before responding")
                    buffered += chunk
                    while b"\n" in buffered:
                        line, buffered = buffered.split(b"\n", 1)
                        value = json.loads(line)
                        if value.get("id") == response_id:
                            return value
            fail(f"Codex app-server did not respond to request {response_id}")

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {
                            "name": "aop-contract-check",
                            "title": "AOP contract check",
                            "version": "0",
                        },
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            assert "error" not in response(1)
            send({"method": "initialized", "params": {}})
            send(
                {
                    "id": 2,
                    "method": "thread/start",
                    "params": {
                        "cwd": os.fspath(worktree),
                        "approvalPolicy": "never",
                        # Workspace routing rebuilds retained config without this
                        # thread-only override. The config must select its profile too.
                        **({"permissions": "aop-no-web"} if explicit_selection else {}),
                        "ephemeral": True,
                        "config": _codex_no_web_config(
                            "edit", os.fspath(worktree), [os.fspath(worktree)]
                        ),
                    },
                }
            )
            result = response(2)
            assert "error" not in result
            assert result["result"]["activePermissionProfile"]["id"] == "aop-no-web"
        finally:
            selector.close()
            process.stdin.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()

    @parametrize(
        ("profile", "workspace_access", "root_access"),
        [
            ("edit", "write", "read"),
            ("review", "read", "read"),
            ("sealed", "read", "read"),
            ("host", None, "write"),
        ],
    )
    def test_codex_no_web_permission_profile_matches_aop_filesystem_contract(
        self,
        profile: str, workspace_access: str | None, root_access: str
    ) -> None:
        writable_roots = ["/output", "/scratch", "/state", "/cache", "/tmp"]
        config = _codex_no_web_config(profile, "/workspace", writable_roots)
        assert config["default_permissions"] == "aop-no-web"
        permission = config["permissions"]["aop-no-web"]
        filesystem = permission["filesystem"]

        assert config["web_search"] == "disabled"
        assert permission["network"] == {"enabled": False}
        assert filesystem[":root"] == root_access
        if workspace_access is None:
            assert "/workspace" not in filesystem
            assert set(filesystem) == {":root"}
        else:
            assert filesystem["/workspace"] == workspace_access
            for root in writable_roots:
                assert filesystem[root] == "write"
                for name in (".git", ".agents", ".codex"):
                    assert filesystem[f"{root}/{name}"] == "write"
        if profile == "edit":
            assert filesystem["/workspace/.git"] == "read"
            assert filesystem["/workspace/.agents"] == "write"
            assert filesystem["/workspace/.codex"] == "write"

    def test_codex_no_web_fails_closed_for_wrong_active_permission_profile(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        result = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        ).run(
            task="wrong-codex-permission-profile",
            prompt="test",
            model="wrong-active-profile",
            no_web=True,
        )

        assert not result.succeeded
        assert result.error == (
            "Codex did not activate the requested no-web permission profile aop-no-web"
        )

    def test_isolated_root_sees_the_host_library_cache(self, tmp_path: Path) -> None:
        bwrap = shutil.which("bwrap")
        ldconfig = shutil.which("ldconfig") or shutil.which("ldconfig", path="/usr/sbin:/sbin")
        if bwrap is None:
            skip("bwrap is not installed")
        if ldconfig is None or not Path("/etc/ld.so.cache").exists():
            skip("this host has no ldconfig or library cache")
        ldconfig = os.fspath(Path(ldconfig).resolve())

        # Libraries in folders registered under /etc/ld.so.conf.d, such as
        # PipeWire's libjack.so.0 on Fedora, load only through this cache.
        host = subprocess.run([ldconfig, "-p"], capture_output=True, text=True, check=True)
        sandbox = subprocess.run(
            [*_isolated_root_command(bwrap, tmp_path), ldconfig, "-p"],
            capture_output=True,
            text=True,
            check=True,
        )

        assert sandbox.stdout == host.stdout

    @parametrize("profile", ["edit", "review", "sealed", "host"])
    def test_installed_codex_executes_no_web_profile_inside_aop_filesystem_contract(
        self,
        repository: Path, tmp_path: Path, profile: str
    ) -> None:
        binary = shutil.which("codex")
        bwrap = shutil.which("bwrap")
        if binary is None:
            skip("Codex is not installed")
        if profile != "host" and bwrap is None:
            skip("bwrap is not installed")

        manager = WorktreeManager.discover(repository)
        worktree = manager.create(f"codex-{profile}")
        provider_state = tmp_path / "state"
        codex_home = provider_state / "codex" / "home"
        scratch = tmp_path / "scratch"
        cache = tmp_path / "cache"
        output = tmp_path / "output"
        inputs = tmp_path / "inputs"
        for path in (codex_home, scratch, cache, output, inputs):
            path.mkdir(parents=True)

        protocol_cwd = os.fspath(worktree.path) if profile == "host" else "/workspace"
        writable_roots = (
            [] if profile == "host" else ["/output", "/scratch", "/state", "/cache", "/tmp"]
        )
        config = _codex_no_web_config(profile, protocol_cwd, writable_roots)
        permission = config["permissions"]["aop-no-web"]
        config_lines = [
            'default_permissions = "aop-no-web"',
            'web_search = "disabled"',
            "",
            "[permissions.aop-no-web.filesystem]",
        ]
        config_lines.extend(
            f"{json.dumps(path)} = {json.dumps(access)}"
            for path, access in permission["filesystem"].items()
        )
        config_lines.extend(["", "[permissions.aop-no-web.network]", "enabled = false", ""])
        codex_home.joinpath("config.toml").write_text("\n".join(config_lines))

        request = RunRequest(
            run_id="019f4da1-342f-7670-8aac-25999973b296",
            provider="codex",
            mode="agent",
            task=f"codex-{profile}",
            prompt="unused",
            base="HEAD",
            model=None,
            inference_provider=None,
            inference_route=None,
            effort=None,
            profile=profile,
            no_web=True,
            effective_policy={},
            timeout_seconds=10,
            session_id=None,
            parent_run_id=None,
            artifacts=(),
            inputs=(),
            created_at="2026-09-02T00:00:00+00:00",
        )
        environment = {
            **os.environ,
            "AOP_ROOT": os.fspath(repository),
            "AOP_CACHE_DIR": os.fspath(cache),
            "AOP_PROVIDER_STATE_DIR": os.fspath(provider_state),
            "AOP_SCRATCH_DIR": os.fspath(scratch),
            "AOP_TMP_DIR": os.fspath(tmp_path / "task-tmp"),
            "AOP_OUTPUT_DIR": os.fspath(output),
            "AOP_INPUT_DIR": os.fspath(inputs),
            "AOP_PROFILE": profile,
            "CODEX_HOME": os.fspath(codex_home),
        }
        command = _provider_command(
            [binary, "app-server", "--stdio"], request, worktree, environment
        )
        process = subprocess.Popen(
            command,
            cwd=worktree.path,
            env=_launch_environment(command, environment),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)

        def send(value: dict[str, object]) -> None:
            process.stdin.write(json.dumps(value) + "\n")
            process.stdin.flush()

        def response(response_id: int) -> dict[str, object]:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                for _key, _events in selector.select(deadline - time.monotonic()):
                    line = process.stdout.readline()
                    if not line:
                        stderr = process.stderr.read() if process.stderr is not None else ""
                        fail(f"Codex app-server exited before responding: {stderr}")
                    value = json.loads(line)
                    if value.get("id") == response_id:
                        return value
            fail(f"Codex app-server did not respond to request {response_id}")

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(0.1)
        port = listener.getsockname()[1]
        output_target = (
            os.fspath(output / "probe") if profile == "host" else "/output/probe"
        )
        workspace_target = (
            os.fspath(worktree.path / "probe") if profile == "host" else "/workspace/probe"
        )
        script = (
            'printf aux > "$1"; '
            'if printf workspace > "$2"; then workspace=writable; else workspace=readonly; fi; '
            f"if exec 3<>/dev/tcp/127.0.0.1/{port}; then network=allowed; else network=blocked; fi; "
            'printf "%s|%s" "$workspace" "$network"'
        )

        try:
            send(
                {
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "clientInfo": {
                            "name": "aop-contract-check",
                            "title": "AOP contract check",
                            "version": "0",
                        },
                        "capabilities": {"experimentalApi": True},
                    },
                }
            )
            assert "error" not in response(1)
            send({"method": "initialized", "params": {}})
            send(
                {
                    "id": 2,
                    "method": "command/exec",
                    "params": {
                        "command": [
                            "/bin/bash",
                            "-c",
                            script,
                            "aop-contract-check",
                            output_target,
                            workspace_target,
                        ],
                        "cwd": protocol_cwd,
                        "timeoutMs": 5000,
                        "permissionProfile": "aop-no-web",
                    },
                }
            )
            result = response(2)
            assert "error" not in result, result
            expected_workspace = "writable" if profile in {"edit", "host"} else "readonly"
            assert result["result"]["exitCode"] == 0
            assert result["result"]["stdout"] == f"{expected_workspace}|blocked"
            assert output.joinpath("probe").read_text() == "aux"
            assert worktree.path.joinpath("probe").exists() is (profile in {"edit", "host"})
            with raises(TimeoutError):
                listener.accept()
        finally:
            listener.close()
            selector.close()
            process.stdin.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            process.stdout.close()
            process.stderr.close()

    def test_filtered_environment_allows_optional_grok_storage_mode(self) -> None:
        assert _filtered_environment(
            {"GROK_STORAGE_MODE": "local", "AOP_INTERNAL_SECRET": "hidden"}
        ) == {"GROK_STORAGE_MODE": "local"}
        assert _filtered_environment({"AOP_INTERNAL_SECRET": "hidden"}) == {}

    def test_filtered_environment_preserves_native_opencode_output_limit(self) -> None:
        assert _filtered_environment(
            {
                "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": "64000",
                "UNRELATED_SECRET": "hidden",
            }
        ) == {"OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX": "64000"}

    def test_dsh_runtime_preserves_a_user_npm_installation(
        self,
        tmp_path: Path, monkeypatch: MonkeyPatch
    ) -> None:
        prefix = tmp_path / "npm"
        package = prefix / "lib" / "node_modules" / "@deepseek-ai" / "dsh"
        binary = package / "lib" / "bin.js"
        binary.parent.mkdir(parents=True)
        binary.write_text("#!/usr/bin/env node\n")
        binary.chmod(0o755)
        executable = prefix / "bin" / "dsh"
        executable.parent.mkdir(parents=True)
        executable.symlink_to(binary)
        monkeypatch.setenv("PATH", f"{executable.parent}:{os.environ['PATH']}")

        command, mounts = _provider_runtime(["dsh", "--version"], provider="dsh")

        node_modules = prefix / "lib" / "node_modules"
        assert command == [os.fspath(binary), "--version"]
        assert mounts == [(os.fspath(node_modules), os.fspath(node_modules))]

    def test_cursor_runtime_projects_wrapper_siblings_read_only(
        self,
        repository: Path,
        fake_cursor: Path,
        tmp_path: Path,
    ) -> None:
        version = tmp_path / "cursor-agent" / "versions" / "2026.08.11-test"
        version.mkdir(parents=True)
        wrapper = version / "cursor-agent"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'script_dir="$(dirname "$(realpath "$0")")"\n'
            'exec "$script_dir/node" "$script_dir/index.js" "$@"\n'
        )
        wrapper.chmod(0o755)
        node = version / "node"
        node.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'script_dir="$(dirname "$(realpath "$0")")"\n'
            'test -f "$script_dir/runtime-chunk.js"\n'
            'if touch "$script_dir/runtime-write" 2>/dev/null; then\n'
            "  exit 91\n"
            "fi\n"
            'exec /usr/bin/python3 "$@"\n'
        )
        node.chmod(0o755)
        version.joinpath("index.js").write_text(fake_cursor.read_text())
        version.joinpath("runtime-chunk.js").write_text("runtime chunk\n")

        result = AgentRunner(
            WorktreeManager.discover(repository),
            CursorAdapter(os.fspath(wrapper)),
        ).run(task="cursor-sibling-runtime", prompt="test", timeout_seconds=5)

        assert result.succeeded
        assert result.final_message == "answer:test"
        assert not version.joinpath("runtime-write").exists()
        assert ["--ro-bind", os.fspath(version), "/runtime/provider"] in [
            result.command[index : index + 3] for index in range(len(result.command) - 2)
        ]
        request = json.loads(
            repository.joinpath(".aop", "runs", result.run_id, "request.json").read_text()
        )
        assert request["effective_policy"]["provider_runtime"]["executable"] == (
            os.fspath(wrapper)
        )
        assert request["effective_policy"]["provider_runtime"]["sha256"]

    def test_hermes_runtime_comes_from_its_launcher_through_a_wrapper(
        self,
        tmp_path: Path, monkeypatch: MonkeyPatch
    ) -> None:
        agent_root = tmp_path / "hermes-agent"
        runtime_root = tmp_path / "tools" / "python-3.14"
        python = runtime_root / "bin" / "python3"
        launcher = agent_root / ".hermes" / "bin" / "hermes"
        wrapper = tmp_path / "bin" / "hermes"
        for directory in (python.parent, launcher.parent, wrapper.parent):
            directory.mkdir(parents=True)
        python.write_text("runtime\n")
        code = f"import sys; sys.path.insert(0, '{agent_root}'); import hermes_cli"
        # The shape of Hermes's published launcher: a machine flag that prints
        # the command to run, as JSON, for the arguments after --.
        launcher.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1:2] == ['--print-runtime-command']:\n"
            f"    print(json.dumps([{os.fspath(python)!r}, '-I', '-c', {code!r}, *sys.argv[3:]]))\n"
        )
        launcher.chmod(0o755)
        wrapper.write_text(f'#!/bin/sh\nexec {launcher} "$@"\n')
        wrapper.chmod(0o755)
        monkeypatch.setenv("PATH", f"{wrapper.parent}:{os.environ['PATH']}")

        command, mounts = _provider_runtime(
            ["hermes", "chat", "-q", "test"], provider="hermes"
        )

        assert command == [os.fspath(python), "-I", "-c", code, "chat", "-q", "test"]
        assert sorted(mounts) == sorted(
            (os.fspath(path), os.fspath(path)) for path in (agent_root, runtime_root)
        )

    def test_cli_reports_version_and_provider_neutral_resume_help(
        self,
        capsys: Capture,
    ) -> None:
        parser = build_parser()

        with raises(SystemExit) as exit_info:
            parser.parse_args(["--version"])

        assert exit_info.value.code == 0
        assert capsys.readouterr().out == f"aop {__version__}\n"
        help_text = parser.format_help()
        assert "resume an agent session from a run" in help_text
        assert "resume the Codex session" not in help_text
        args = parser.parse_args(
            [
                "run",
                "player",
                "--agent",
                "hermes",
                "--mode",
                "participant",
                "--prompt",
                "play",
            ]
        )
        assert args.mode == "participant"
        provider_args = parser.parse_args(
            [
                "run",
                "routed",
                "--agent",
                "hermes",
                "--provider",
                "xai-oauth",
                "--model",
                "grok-build-0.1",
                "--prompt",
                "test",
            ]
        )
        assert provider_args.inference_provider == "xai-oauth"
        assert (
            parser.parse_args(
                ["run", "worker", "--agent", "opencode", "--prompt", "fix"]
            ).agent
            == "opencode"
        )
        read_args = parser.parse_args(
            [
                "run",
                "reader",
                "--input",
                "/sources/one",
                "--input",
                "/sources/two",
                "--prompt",
                "inspect",
            ]
        )
        assert read_args.input_paths == ["/sources/one", "/sources/two"]

        with raises(SystemExit) as help_exit:
            parser.parse_args(["resume", "--help"])
        assert help_exit.value.code == 0
        resume_help = capsys.readouterr().out
        assert "replace inherited input snapshots" in resume_help

    def test_each_result_names_its_state_root_and_is_archived(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(task="archived", prompt="go")

        assert result.state_root == os.fspath(manager.state_dir.resolve())
        written = (manager.state_dir / "runs" / result.run_id / "result.json").read_text()
        assert json.loads(written)["state_root"] == result.state_root
        archived = results_archive_dir() / f"{result.run_id}.json"
        assert archived.read_text() == written

    def test_artifact_contract_asks_for_a_file_tool_rather_than_the_shell(self) -> None:
        from agent_orchestration_process.runner import _artifact_prompt

        prompt = _artifact_prompt("task", ("paper.md",), Path("/output"))

        assert "- paper.md" in prompt
        assert "file-writing tool, not through a shell command" in prompt

    def test_run_persists_structured_codex_artifacts(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(
            task="implement",
            prompt="make the change",
            model="gpt-5.6-sol",
            effort="high",
            timeout_seconds=5,
        )

        assert result.succeeded
        assert result.session_id == SESSION_ID
        assert result.model == "gpt-5.6-sol"
        assert result.effort == "high"
        assert result.final_message == "answer:make the change"
        assert result.usage.input_tokens == 1
        assert result.usage.output_tokens == 1
        assert result.usage.reasoning_output_tokens == 0
        expected_cost = api_cost(
            "gpt-5.6-sol", result.started_at, input_tokens=1, output_tokens=1
        )
        assert result.calculated_cost is not None
        assert result.calculated_cost.amount_usd == expected_cost
        assert result.provider_reported_cost is None
        assert result.billing.route == "subscription"
        assert result.billing.credential_source == "chatgpt-oauth"
        assert result.billing.detected_by == "codex login status"
        assert result.time_to_first_event_seconds is not None
        assert result.time_to_first_response_seconds is not None
        assert result.provider_duration_seconds is None
        assert result.provider_status == "completed"
        assert result.command[0] == "bwrap"
        assert result.command[-2:] == ["app-server", "--stdio"]

        run_dir = repository / ".aop" / "runs" / result.run_id
        assert (repository / ".aop" / "runs").stat().st_mode & 0o777 == 0o700
        assert run_dir.stat().st_mode & 0o777 == 0o700
        request = json.loads((run_dir / "request.json").read_text())
        persisted_result = json.loads((run_dir / "result.json").read_text())
        events = (run_dir / "events.jsonl").read_text()

        assert request["prompt"] == "make the change"
        assert request["model"] == "gpt-5.6-sol"
        assert request["inference_provider"] is None
        assert request["artifacts"] == []
        assert request["inputs"] == []
        assert persisted_result["succeeded"] is True
        assert persisted_result["usage_schema"] == "aop-token-usage-v3"
        assert persisted_result["accounting_status"] == "complete"
        assert persisted_result["artifacts"] == []
        assert persisted_result["inference_provider"] is None
        assert persisted_result["inputs"] == []
        assert not (run_dir / "input-manifest.json").exists()
        assert persisted_result["billing"] == {
            "route": "subscription",
            "credential_source": "chatgpt-oauth",
            "detected_by": "codex login status",
            "quota": None,
        }
        assert persisted_result["calculated_cost"]["pricing_basis"] == (
            model_prices.pricing_basis()
        )
        assert persisted_result["provider_reported_cost"] is None

        assert '"method": "thread/start"' in events
        assert '"approvalPolicy": "never"' in events
        assert '"sandbox": "danger-full-access"' in events
        assert (run_dir / "stderr.log").read_text() == ""

    @parametrize("profile", ["review", "edit"])
    def test_declared_inputs_are_snapshotted_hashed_and_recorded(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
        profile: str,
    ) -> None:
        sources = tmp_path / "sources"
        transcripts = sources / "transcripts"
        transcripts.mkdir(parents=True)
        day_four = transcripts / "day-4.md"
        day_four.write_text("Day four\n")
        nested = transcripts / "nested"
        nested.mkdir()
        day_five = nested / "day-5.md"
        day_five.write_text("Day five\n")
        ledger = sources / "ledger.json"
        ledger.write_text('{"status":"verified"}\n')
        manager = WorktreeManager.discover(repository)

        result = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="reader",
            prompt="CHECK_READ_PATHS",
            profile=profile,
            input_paths=[transcripts, ledger],
        )

        assert result.succeeded
        assert [Path(item.mounted_path).name for item in result.inputs] == [
            "transcripts",
            "ledger.json",
        ]
        transcript_input, ledger_input = result.inputs
        assert transcript_input.source_path == os.fspath(transcripts.resolve())
        assert transcript_input.kind == "directory"
        assert transcript_input.size_bytes == len(b"Day four\nDay five\n")
        assert [item.relative_path for item in transcript_input.files] == [
            "day-4.md",
            "nested/day-5.md",
        ]
        assert transcript_input.files[0].sha256 == hashlib.sha256(b"Day four\n").hexdigest()
        assert ledger_input.kind == "file"
        assert ledger_input.sha256 == hashlib.sha256(ledger.read_bytes()).hexdigest()
        assert ledger_input.files[0].relative_path == "ledger.json"
        assert not (transcripts / "forbidden").exists()
        assert ledger.read_text() == '{"status":"verified"}\n'

        assert [
            "--ro-bind",
            os.fspath(manager.state_dir / "snapshots" / result.run_id),
            "/inputs",
        ] in [result.command[index : index + 3] for index in range(len(result.command) - 2)]
        assert all(item.source_path not in result.command for item in result.inputs)

        run_dir = manager.state_dir / "runs" / result.run_id
        request = json.loads((run_dir / "request.json").read_text())
        persisted_result = json.loads((run_dir / "result.json").read_text())
        manifest = json.loads((run_dir / "input-manifest.json").read_text())
        assert request["inputs"] == persisted_result["inputs"]
        assert manifest == {"schema_version": 1, "inputs": request["inputs"]}
        assert transcript_input.mounted_path in request["prompt"]
        assert transcript_input.source_path not in request["prompt"]
        snapshot_root = manager.state_dir / "snapshots" / result.run_id
        assert (snapshot_root / "transcripts" / "day-4.md").read_text() == "Day four\n"
        assert (snapshot_root / "ledger.json").read_bytes() == ledger.read_bytes()
        assert snapshot_root.stat().st_mode & 0o777 == 0o700
        assert (snapshot_root / "transcripts").stat().st_mode & 0o777 == 0o700
        assert (snapshot_root / "ledger.json").stat().st_mode & 0o777 == 0o600

    def test_resume_inherits_input_sources_and_refreshes_snapshots(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
    ) -> None:
        source = tmp_path / "source.md"
        source.write_text("first\n")
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        first = runner.run(task="reader-resume", prompt="first", input_paths=[source])
        source.write_text("second\n")
        resumed = runner.resume(run_id=first.run_id, prompt="second")

        assert first.succeeded
        assert resumed.succeeded
        assert resumed.session_id == first.session_id
        assert resumed.inputs[0].source_path == first.inputs[0].source_path
        assert resumed.inputs[0].sha256 == hashlib.sha256(b"second\n").hexdigest()
        assert resumed.inputs[0].sha256 != first.inputs[0].sha256
        assert resumed.inputs[0].mounted_path == first.inputs[0].mounted_path

    def test_declared_inputs_reject_unsafe_or_ambiguous_sources(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
    ) -> None:
        first = tmp_path / "first" / "source.md"
        second = tmp_path / "second" / "source.md"
        first.parent.mkdir()
        second.parent.mkdir()
        first.write_text("one\n")
        second.write_text("two\n")
        linked = tmp_path / "linked.md"
        linked.symlink_to(first)
        directory = tmp_path / "directory"
        directory.mkdir()
        (directory / "linked.md").symlink_to(first)
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        with raises(AOPError, match="same basename"):
            runner.run(task="duplicate-read", prompt="unused", input_paths=[first, second])
        with raises(AOPError, match="may not be a symlink"):
            runner.run(task="linked-read", prompt="unused", input_paths=[linked])
        with raises(AOPError, match="contains a symlink"):
            runner.run(task="nested-linked-read", prompt="unused", input_paths=[directory])
        host_result = runner.run(
            task="host-input",
            prompt="unused",
            profile="host",
            input_paths=[first],
        )
        assert host_result.inputs

    def test_directory_input_follows_inside_links_and_skips_external_ones(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
    ) -> None:
        project = tmp_path / "source-project"
        (project / "sub").mkdir(parents=True)
        (project / "big").mkdir()
        (project / "AGENTS.md").write_text("rules\n")
        (project / "CLAUDE.md").symlink_to("AGENTS.md")
        (project / "sub" / "keep.txt").write_text("keep\n")
        (project / "big" / "net.pt").write_text("weights\n")
        outside = tmp_path / "toolchain"
        outside.mkdir()
        (outside / "lib.zig").write_text("lib\n")
        (project / "sub" / "runtime").symlink_to(outside)
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        with raises(AOPError, match="symlink that leaves it.*--skip-external-links"):
            runner.run(task="links", prompt="read", input_paths=[project])
        # The check runs before any run state is created.
        assert not (manager.state_dir / "runs").exists() or not any(
            (manager.state_dir / "runs").iterdir()
        )

        result = runner.run(
            task="links",
            prompt="read",
            input_paths=[project],
            input_excludes=["*.pt"],
            skip_external_links=True,
        )

        assert result.succeeded, result.error
        snapshot = result.inputs[0]
        assert [item.relative_path for item in snapshot.files] == [
            "AGENTS.md",
            "CLAUDE.md",
            "sub/keep.txt",
        ]
        assert snapshot.excluded == ("big/net.pt",)
        assert snapshot.links == (
            {"path": "CLAUDE.md", "target": "AGENTS.md", "action": "followed"},
            {"path": "sub/runtime", "target": os.fspath(outside), "action": "skipped"},
        )
        request = runner.store.load_request(result.run_id)
        assert request.input_excludes == ("*.pt",)
        assert request.skip_external_links
        resumed = runner.resume(run_id=result.run_id, prompt="again")
        assert resumed.succeeded, resumed.error
        assert resumed.inputs[0].excluded == ("big/net.pt",)

    def test_input_containing_aop_state_leaves_that_state_out(
        self,
        fake_codex: Path,
        tmp_path: Path,
        monkeypatch: MonkeyPatch,
    ) -> None:
        project = tmp_path / "source-project"
        project.mkdir()
        (project / "notes.md").write_text("notes\n")
        monkeypatch.chdir(project)
        manager = WorktreeManager.standalone(project)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(
            task="self", prompt="read", profile="sealed", input_paths=[project]
        )

        assert result.succeeded, result.error
        assert ".aop" in result.inputs[0].excluded
        assert [item.relative_path for item in result.inputs[0].files] == ["notes.md"]
        with raises(AOPError, match="inside AOP's state directory"):
            runner.run(
                task="state",
                prompt="read",
                profile="sealed",
                input_paths=[manager.state_dir],
            )

    def test_dry_run_reports_the_input_plan_and_its_errors(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        project = tmp_path / "source-project"
        project.mkdir()
        (project / "notes.md").write_text("notes\n")
        (project / "outside").symlink_to(tmp_path)
        monkeypatch.chdir(repository)
        monkeypatch.setenv("AOP_CODEX_BIN", os.fspath(fake_codex))
        command = ["run", "dry", "--input", os.fspath(project), "--prompt", "x", "--dry-run"]

        assert main(command) == 2
        assert "symlink that leaves it" in capsys.readouterr().err
        assert main([*command, "--skip-external-links", "--json"]) == 0
        planned = json.loads(capsys.readouterr().out)["inputs"]["planned"]
        assert planned == [
            {
                "name": "source-project",
                "source": os.fspath(project.resolve()),
                "files": 1,
                "size_bytes": 6,
                "excluded": [],
                "links": [
                    {"path": "outside", "target": os.fspath(tmp_path), "action": "skipped"}
                ],
            }
        ]

    def test_harness_output_grows_in_the_run_directory_while_it_runs(
        self, tmp_path: Path
    ) -> None:
        release = tmp_path / "release"
        script = (
            "import pathlib, sys, time\n"
            "print('first', flush=True)\n"
            "print('warming up', file=sys.stderr, flush=True)\n"
            f"while not pathlib.Path({os.fspath(release)!r}).exists():\n"
            "    time.sleep(0.01)\n"
            "print('second', flush=True)\n"
        )
        seen: list[str] = []

        def watch() -> None:
            # stdout and stderr are copied by separate threads, so wait for
            # both while the harness is still blocked.
            deadline = time.monotonic() + 10
            events = tmp_path / "events.jsonl"
            stderr = tmp_path / "stderr.log"
            while time.monotonic() < deadline:
                if (
                    events.exists()
                    and stderr.exists()
                    and events.read_text() == "first\n"
                    and stderr.read_text() == "warming up\n"
                ):
                    seen.append(stderr.read_text())
                    break
                time.sleep(0.01)
            release.touch()

        watcher = threading.Thread(target=watch)
        watcher.start()
        capture = _capture_process(
            [sys.executable, "-c", script],
            cwd=tmp_path,
            environment=dict(os.environ),
            prompt=None,
            timeout_seconds=10,
            is_response=lambda line: True,
            live_dir=tmp_path,
        )
        watcher.join()

        assert seen == ["warming up\n"]
        assert capture.stdout == "first\nsecond\n"
        assert (tmp_path / "events.jsonl").read_text() == "first\nsecond\n"

    @parametrize("profile", ["review", "edit", "host"])
    def test_codex_uses_private_runtime_state_with_read_only_global_profile(
        self,
        repository: Path,
        fake_codex: Path,
        profile: str,
    ) -> None:
        source_home = Path(os.environ["AOP_CODEX_SOURCE_HOME"])
        for path in source_home.rglob("*"):
            path.chmod(0o555 if path.is_dir() else 0o444)
        source_home.chmod(0o555)
        task = f"managed-codex-{profile}"
        manager = WorktreeManager.discover(repository)

        try:
            runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
            first = runner.run(task=task, prompt="first", profile=profile)
            resumed = runner.resume(run_id=first.run_id, prompt="second")
        finally:
            source_home.chmod(0o755)
            for path in source_home.rglob("*"):
                path.chmod(0o755 if path.is_dir() else 0o644)

        private_home = manager.state_dir / "provider-state" / task / "codex" / "home"
        worktree = manager.get(task).path
        assert first.succeeded
        assert resumed.succeeded
        assert resumed.session_id == first.session_id
        assert private_home.joinpath("auth.json").is_file()
        assert private_home.joinpath("config.toml").is_file()
        assert private_home.joinpath("models_cache.json").is_file()
        assert private_home.joinpath("rules", "default.rules").is_file()
        assert private_home.joinpath("skills", "user-skill", "SKILL.md").is_file()
        assert not private_home.joinpath("skills", ".system", "generated").exists()
        assert private_home.joinpath("sessions", SESSION_ID).is_file()
        assert private_home.joinpath("history.jsonl").read_text() == "first\nsecond\n"
        assert source_home.joinpath("history.jsonl").read_text() == "global history\n"
        assert source_home.joinpath("state_5.sqlite").read_text() == "global database\n"
        assert source_home.joinpath("sessions", "global-session").is_file()
        assert not list(worktree.rglob("auth.json"))

        manager.remove(task)
        assert not private_home.exists()
        assert (manager.state_dir / "runs" / first.run_id / "result.json").is_file()
        assert (manager.state_dir / "runs" / resumed.run_id / "result.json").is_file()

    def test_codex_records_metered_api_authentication_without_credentials(
        self,
        repository: Path,
        fake_codex: Path,
        monkeypatch: MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("AOP_FAKE_CODEX_AUTH", "api-key")
        monkeypatch.setenv("OPENAI_API_KEY", "must-not-be-persisted")
        result = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        ).run(task="codex-api-billing", prompt="test")

        assert result.succeeded
        assert result.billing.route == "metered-api"
        assert result.billing.credential_source == "openai-api-key"
        persisted = repository / ".aop" / "runs" / result.run_id / "result.json"
        assert "must-not-be-persisted" not in persisted.read_text()

    def test_safe_profile_does_not_mount_unrelated_control_directories(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
        monkeypatch: MonkeyPatch,
    ) -> None:
        control = tmp_path / "control"
        control.mkdir()
        manager = WorktreeManager.discover(repository)
        result = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="hidden-control", prompt="make the change", timeout_seconds=5
        )

        assert os.fspath(control) not in result.command
        assert ["--dev-bind", "/", "/"] not in [
            result.command[index : index + 3] for index in range(len(result.command) - 2)
        ]
        assert result.succeeded

    def test_workspace_sandbox_mounts_shared_git_metadata_read_only(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        result = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="read-only-git", prompt="make the change", timeout_seconds=5
        )
        worktree = manager.get("read-only-git").path
        common = Path(
            subprocess.run(
                (
                    "git",
                    "-C",
                    os.fspath(worktree),
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-common-dir",
                ),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
        )

        triplets = [
            result.command[index : index + 3] for index in range(len(result.command) - 2)
        ]
        assert ["--ro-bind", os.fspath(common), os.fspath(common)] in triplets
        assert ["--ro-bind", os.fspath(common), "/git"] in triplets
        assert result.succeeded

    def test_declared_artifact_is_validated_and_archived(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(
            task="extract",
            prompt="WRITE_ARTIFACT",
            profile="review",
            artifacts=["paper.md"],
        )

        assert result.succeeded
        assert len(result.artifacts) == 1
        artifact = result.artifacts[0]
        content = b"# Extracted\n"
        assert artifact.logical_path == "paper.md"
        assert artifact.archive_path == "artifacts/paper.md"
        assert artifact.size_bytes == len(content)
        assert artifact.sha256 == hashlib.sha256(content).hexdigest()

        run_dir = manager.state_dir / "runs" / result.run_id
        assert (run_dir / artifact.archive_path).read_bytes() == content
        assert "narrating before writing" in (run_dir / "events.jsonl").read_text()
        request = json.loads((run_dir / "request.json").read_text())
        assert "/output" in request["prompt"]
        assert request["artifacts"] == ["paper.md"]

    def test_a_missing_artifact_keeps_the_others(
        self, repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(
            task="partial", prompt="WRITE_ARTIFACT", profile="review",
            artifacts=["paper.md", "report.txt"],
        )

        assert not result.succeeded
        assert result.error == "artifact report.txt: missing"
        assert [item.logical_path for item in result.artifacts] == ["paper.md"]
        run_dir = manager.state_dir / "runs" / result.run_id
        assert (run_dir / "artifacts" / "paper.md").read_text() == "# Extracted\n"

    def test_artifact_alternatives_need_only_one(
        self, repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        either = runner.run(
            task="either", prompt="WRITE_ARTIFACT", profile="review",
            artifacts=["paper.svg|paper.md"],
        )
        neither = runner.run(
            task="neither", prompt="WRITE_ARTIFACT", profile="review",
            artifacts=["icon.svg|icon.png", "paper.md"],
        )

        assert either.succeeded, either.error
        assert [item.logical_path for item in either.artifacts] == ["paper.md"]
        request = json.loads(
            (manager.state_dir / "runs" / either.run_id / "request.json").read_text()
        )
        assert "at least one of: paper.svg, paper.md" in request["prompt"]
        assert neither.error == "artifact icon.svg|icon.png: missing (none of icon.svg, icon.png)"
        assert [item.logical_path for item in neither.artifacts] == ["paper.md"]
        with raises(AOPError, match="duplicate artifact path"):
            normalize_artifacts(["a.md|b.md", "b.md"])

    def test_declared_artifact_directory_is_recursively_archived(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(
            task="linked-extract",
            prompt="WRITE_ARTIFACT_TREE",
            profile="review",
            artifacts=["paper.md", "assets"],
        )

        assert result.succeeded
        assert [artifact.logical_path for artifact in result.artifacts] == [
            "paper.md",
            "assets/figure-1.png",
            "assets/nested/figure-2.svg",
        ]
        expected = {
            "paper.md": b"# Extracted\n\n![Figure](assets/figure-1.png)\n",
            "assets/figure-1.png": b"PNG figure 1",
            "assets/nested/figure-2.svg": b"<svg>figure 2</svg>\n",
        }
        run_dir = manager.state_dir / "runs" / result.run_id
        for artifact in result.artifacts:
            content = expected[artifact.logical_path]
            assert (run_dir / artifact.archive_path).read_bytes() == content
            assert artifact.size_bytes == len(content)
            assert artifact.sha256 == hashlib.sha256(content).hexdigest()

    def test_declared_empty_artifact_directory_is_valid(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        result = runner.run(
            task="empty-assets",
            prompt="WRITE_EMPTY_ARTIFACT_DIRECTORY",
            profile="review",
            artifacts=["assets"],
        )

        assert result.succeeded
        assert result.artifacts == ()

    @parametrize(
        ("prompt", "diagnostic"),
        [
            ("WRITE_ARTIFACT_TREE_SYMLINK", "symlinks are not allowed"),
            ("WRITE_ARTIFACT_TREE_EMPTY_FILE", "empty"),
            ("WRITE_ARTIFACT_TREE_SPECIAL_FILE", "not a regular file"),
        ],
    )
    def test_unsafe_file_in_declared_artifact_directory_fails_the_run(
        self,
        repository: Path,
        fake_codex: Path,
        prompt: str,
        diagnostic: str,
    ) -> None:
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        result = runner.run(
            task=f"unsafe-tree-{diagnostic.split()[0]}",
            prompt=prompt,
            profile="review",
            artifacts=["assets"],
        )

        assert not result.succeeded
        assert result.error == f"artifact assets/figure-1.png: {diagnostic}"
        assert result.artifacts == ()

    def test_overlapping_artifact_declarations_fail_before_launch(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        with raises(
            AOPError,
            match="overlapping artifact paths: assets and assets/figure-1.png",
        ):
            runner.run(
                task="overlapping-artifacts",
                prompt="WRITE_ARTIFACT_TREE",
                profile="review",
                artifacts=["assets", "assets/figure-1.png"],
            )

    @parametrize(
        ("prompt", "diagnostic"),
        [
            ("MISSING_ARTIFACT", "missing"),
            ("EMPTY_ARTIFACT", "empty"),
            ("SYMLINK_ARTIFACT", "symlinks are not allowed"),
        ],
    )
    def test_invalid_declared_artifact_fails(
        self,
        repository: Path,
        fake_codex: Path,
        prompt: str,
        diagnostic: str,
    ) -> None:
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        result = runner.run(
            task=f"invalid-{diagnostic.split()[0]}",
            prompt=prompt,
            profile="review",
            artifacts=["paper.md"],
        )

        assert not result.succeeded
        assert result.exit_code == 0
        assert result.error == f"artifact paper.md: {diagnostic}"
        assert result.artifacts == ()
        run_dir = repository / ".aop" / "runs" / result.run_id
        assert not (run_dir / "artifacts" / "paper.md").exists()

    def test_previous_run_artifact_cannot_satisfy_a_new_run(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )
        first = runner.run(
            task="repeat-extract",
            prompt="WRITE_ARTIFACT",
            profile="review",
            artifacts=["paper.md"],
        )

        second = runner.run(
            task="repeat-extract",
            prompt="MISSING_ARTIFACT",
            profile="review",
            artifacts=["paper.md"],
        )

        assert first.succeeded
        assert not second.succeeded
        assert second.error == "artifact paper.md: missing"
        assert first.run_id != second.run_id

    @parametrize("path", ["../paper.md", "/tmp/paper.md", "."])
    def test_unsafe_artifact_declarations_fail_before_launch(
        self,
        repository: Path, fake_codex: Path, path: str
    ) -> None:
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        with raises(AOPError, match="relative and contained"):
            runner.run(task="unsafe-path", prompt="unused", artifacts=[path])

        assert not (repository / ".aop" / "worktrees" / "unsafe-path").exists()

    def test_resume_uses_recorded_session_and_links_runs(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        first = runner.run(
            task="review",
            prompt="first",
            model="gpt-5.6-terra",
            effort="medium",
            timeout_seconds=5,
        )

        resumed = runner.resume(run_id=first.run_id, prompt="second")

        assert resumed.succeeded
        assert resumed.session_id == SESSION_ID
        assert resumed.model == "gpt-5.6-terra"
        assert resumed.effort == "medium"
        assert resumed.calculated_cost is not None
        assert resumed.final_message == "answer:second"
        assert resumed.command[-2:] == ["app-server", "--stdio"]
        first_events = [
            json.loads(line)
            for line in (manager.state_dir / "runs" / first.run_id / "events.jsonl")
            .read_text()
            .splitlines()
        ]
        resumed_events = [
            json.loads(line)
            for line in (manager.state_dir / "runs" / resumed.run_id / "events.jsonl")
            .read_text()
            .splitlines()
        ]
        first_start = next(
            event for event in first_events if event.get("method") == "thread/start"
        )
        first_turn = next(
            event for event in first_events if event.get("method") == "turn/start"
        )
        resume = next(
            event for event in resumed_events if event.get("method") == "thread/resume"
        )
        resumed_turn = next(
            event for event in resumed_events if event.get("method") == "turn/start"
        )
        assert first_start["params"]["model"] == "gpt-5.6-terra"
        assert first_turn["params"]["effort"] == "medium"
        assert resume["params"]["threadId"] == SESSION_ID
        assert "model" not in resume["params"]
        assert "effort" not in resumed_turn["params"]

        request_path = repository / ".aop" / "runs" / resumed.run_id / "request.json"
        request = json.loads(request_path.read_text())
        assert request["parent_run_id"] == first.run_id
        assert request["session_id"] == SESSION_ID
        assert request["timeout_seconds"] == 5

    def test_resume_uses_a_fresh_explicit_artifact_contract(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        first = runner.run(
            task="artifact-resume",
            prompt="WRITE_ARTIFACT",
            profile="review",
            artifacts=["paper.md"],
        )

        resumed = runner.resume(run_id=first.run_id, prompt="MISSING_ARTIFACT")

        assert first.succeeded
        assert resumed.succeeded
        assert resumed.session_id == first.session_id
        assert resumed.artifacts == ()
        request = json.loads(
            (manager.state_dir / "runs" / resumed.run_id / "request.json").read_text()
        )
        assert request["artifacts"] == []
        assert request["parent_run_id"] == first.run_id

    def test_resume_reuses_lock_held_by_aop_exec(
        self,
        repository: Path, fake_codex: Path, monkeypatch: MonkeyPatch
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        first = runner.run(task="nested-resume", prompt="first", timeout_seconds=5)
        monkeypatch.setenv("AOP_TASK_LOCK_HELD", "nested-resume")

        with exclusive_lock(
            task_lock_path(manager.state_dir, "nested-resume"), "task nested-resume"
        ):
            resumed = runner.resume(run_id=first.run_id, prompt="inside exec")

        assert resumed.succeeded
        assert resumed.final_message == "answer:inside exec"

    def test_timeout_terminates_process_and_records_result(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(task="slow", prompt="SLEEP", timeout_seconds=1)

        assert not result.succeeded
        assert result.timed_out
        assert result.error == "timed out after 1 seconds"
        assert result.accounting_status == "partial"
        assert result.usage is not None
        assert result.usage.input_tokens == 10
        assert result.usage.cached_input_tokens == 4
        assert result.usage.output_tokens == 2
        assert result.usage.reasoning_output_tokens == 1
        assert result.calculated_cost is not None
        assert result.calculated_cost.amount_usd == api_cost(
            "gpt-5.6-sol",
            result.started_at,
            input_tokens=10,
            cached_input_tokens=4,
            output_tokens=2,
        )
        assert result.provider_status == "interrupted"
        assert result.provider_reported_cost is None
        result_path = repository / ".aop" / "runs" / result.run_id / "result.json"
        persisted = json.loads(result_path.read_text())
        assert persisted["timed_out"] is True
        assert persisted["usage"] == {
            "input_tokens": 10,
            "cached_input_tokens": 4,
            "cache_write_input_tokens": 0,
            "cache_write_1h_input_tokens": 0,
            "output_tokens": 2,
            "reasoning_output_tokens": 1,
        }
        assert persisted["accounting_status"] == "partial"

    def test_codex_timeout_falls_back_to_process_termination_when_interrupt_hangs(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        adapter = CodexAdapter(os.fspath(fake_codex))
        adapter._SHUTDOWN_GRACE_SECONDS = 0.05

        result = AgentRunner(manager, adapter).run(
            task="hung-interrupt",
            prompt="HANG_INTERRUPT",
            timeout_seconds=1,
        )

        assert result.timed_out
        assert result.accounting_status == "unavailable"
        assert result.usage is None
        events = (manager.state_dir / "runs" / result.run_id / "events.jsonl").read_text()
        assert '"method": "turn/interrupt"' in events

    def test_turn_failure_is_not_reported_as_success(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(task="failure", prompt="FAIL")

        assert not result.succeeded
        assert result.exit_code == 1
        assert result.error == "synthetic failure"
        assert result.final_message is None

    def test_codex_requires_a_terminal_completion_event(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))

        result = runner.run(task="incomplete", prompt="INCOMPLETE")

        assert not result.succeeded
        assert result.exit_code == 0
        assert result.session_id == SESSION_ID
        assert result.final_message == "answer:INCOMPLETE"
        assert result.error == "Codex did not emit a terminal turn/completed notification"

    def test_codex_rejects_a_changed_resume_thread(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        first = runner.run(task="codex-resume-identity", prompt="first")
        private_home = (
            manager.state_dir
            / "provider-state"
            / "codex-resume-identity"
            / "codex"
            / "home"
        )
        private_home.joinpath("fake-resume-id").write_text("different-codex-thread")

        resumed = runner.resume(run_id=first.run_id, prompt="second")

        assert not resumed.succeeded
        assert resumed.exit_code == 0
        assert resumed.session_id is None
        assert resumed.error == (
            "Codex resumed as thread different-codex-thread instead of the requested "
            f"thread {first.session_id}"
        )

    def test_cli_runs_codex_and_reports_resumable_ids(
        self,
        repository: Path,
        fake_codex: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        monkeypatch.chdir(repository)
        monkeypatch.setenv("AOP_CODEX_BIN", os.fspath(fake_codex))

        exit_code = main(["run", "cli-task", "--prompt", "from cli"])

        captured = capsys.readouterr()
        assert exit_code == 0
        assert captured.out == "answer:from cli\n"
        assert f"session_id={SESSION_ID}" in captured.err
        run_id = re.search(r"run_id=([0-9a-f-]+)", captured.err)
        assert run_id is not None
        assert (repository / ".aop" / "runs" / run_id.group(1) / "result.json").exists()

    def test_cli_prints_machine_readable_run_and_resume_results(
        self,
        repository: Path,
        fake_codex: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        monkeypatch.chdir(repository)
        monkeypatch.setenv("AOP_CODEX_BIN", os.fspath(fake_codex))

        assert main(["run", "json-task", "--prompt", "first", "--json"]) == 0
        first_output = capsys.readouterr()
        first = json.loads(first_output.out)

        # Only the line naming the run as it starts.
        assert first_output.err == (
            f"aop: run_id={first['run_id']} started task=json-task\n"
        ), first_output.err
        assert first["succeeded"] is True
        assert first["task"] == "json-task"
        assert first["final_message"] == "answer:first"

        assert main(["resume", first["run_id"], "--prompt", "second", "--json"]) == 0
        resumed_output = capsys.readouterr()
        resumed = json.loads(resumed_output.out)

        assert resumed_output.err == (
            f"aop: run_id={resumed['run_id']} started task=json-task\n"
        )
        assert resumed["succeeded"] is True
        assert resumed["session_id"] == first["session_id"]
        assert resumed["final_message"] == "answer:second"

    def test_cli_cleanup_discards_a_run_worktree_but_keeps_run_records(
        self,
        repository: Path,
        fake_codex: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        monkeypatch.chdir(repository)
        monkeypatch.setenv("AOP_CODEX_BIN", os.fspath(fake_codex))
        manager = WorktreeManager.discover(repository)
        result = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="disposable", prompt="first"
        )
        run_dir = manager.state_dir / "runs" / result.run_id

        assert main(["cleanup", result.run_id]) == 0
        assert capsys.readouterr().out == "disposable\n"
        assert not any(item.task == "disposable" for item in manager.list())
        assert (run_dir / "request.json").exists()
        assert (run_dir / "result.json").exists()

        assert main(["cleanup", result.run_id]) == 0
        assert capsys.readouterr().out == "disposable\n"

    def test_cleanup_keeps_a_task_commit_no_branch_contains(
        self, repository: Path, capsys: Capture
    ) -> None:
        manager = WorktreeManager.discover(repository)
        merged = manager.create("merged")
        unmerged = manager.create("unmerged")
        (unmerged.path / "work.txt").write_text("work\n")
        git(unmerged.path, "add", "work.txt")
        git(unmerged.path, "commit", "-m", "Task work")
        head = git(unmerged.path, "rev-parse", "HEAD").stdout.strip()

        assert manager.remove("merged") is None
        archived = manager.remove("unmerged")

        assert archived == f"refs/aop-archive/unmerged/{head[:12]}"
        assert git(repository, "rev-parse", archived).stdout.strip() == head
        assert not merged.path.exists() and not unmerged.path.exists()

    def test_cli_cleanup_all_removes_idle_tasks_and_skips_busy_ones(
        self,
        repository: Path,
        fake_codex: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        monkeypatch.chdir(repository)
        manager = WorktreeManager.discover(repository)
        AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="recorded", prompt="first"
        )
        manager.create("unrecorded")
        manager.create("busy")

        assert main(["cleanup", "--all", "--dry-run"]) == 0
        assert capsys.readouterr().out.splitlines() == [
            "would remove task busy",
            "would remove task recorded",
            "would remove task unrecorded",
        ]
        assert len(manager.list()) == 3

        with exclusive_lock(task_lock_path(manager.state_dir, "busy"), "task busy"):
            assert main(["cleanup", "--all"]) == 1
        output = capsys.readouterr()
        assert output.out.splitlines() == [
            "removed task recorded",
            "removed task unrecorded",
        ]
        assert "skipped task busy: task busy is busy" in output.err
        assert [item.task for item in manager.list()] == ["busy"]

        assert main(["cleanup", "--all"]) == 0
        assert manager.list() == []
        assert main(["cleanup", "--dry-run", "x"]) == 2

    @parametrize("legacy_field", ["sandbox", "read_paths"])
    def test_requests_from_before_profiles_and_inputs_migrate_for_cleanup(
        self,
        repository: Path,
        fake_codex: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
        legacy_field: str,
    ) -> None:
        monkeypatch.chdir(repository)
        monkeypatch.setenv("AOP_CODEX_BIN", os.fspath(fake_codex))
        manager = WorktreeManager.discover(repository)
        result = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="legacy", prompt="first"
        )
        request_path = manager.state_dir / "runs" / result.run_id / "request.json"
        request = json.loads(request_path.read_text())
        # Requests before execution profiles recorded Codex's sandbox mode, and
        # requests before input snapshots recorded the same records as read_paths.
        if legacy_field == "sandbox":
            del request["profile"]
            request["sandbox"] = "scratch-write"
        else:
            request["read_paths"] = request.pop("inputs")
        request_path.write_text(json.dumps(request))

        store = RunStore(manager.state_dir / "runs")
        with raises(AOPError, match="aop migrate-results"):
            store.load_request(result.run_id)
        assert main(["cleanup", result.run_id]) == 2
        assert "aop migrate-results" in capsys.readouterr().err
        assert main(["migrate-results"]) == 0
        capsys.readouterr()

        loaded = store.load_request(result.run_id)
        assert loaded.profile == (
            "scratch-write" if legacy_field == "sandbox" else request["profile"]
        )
        assert main(["cleanup", result.run_id]) == 0
        assert capsys.readouterr().out == "legacy\n"
        assert not any(item.task == "legacy" for item in manager.list())

    def test_cli_accepts_artifact_declarations(
        self,
        repository: Path,
        fake_codex: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        monkeypatch.chdir(repository)
        monkeypatch.setenv("AOP_CODEX_BIN", os.fspath(fake_codex))

        exit_code = main(
            [
                "run",
                "cli-artifact",
                "--profile",
                "review",
                "--artifact",
                "paper.md",
                "--prompt",
                "WRITE_ARTIFACT",
            ]
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        run_id = re.search(r"run_id=([0-9a-f-]+)", captured.err)
        assert run_id is not None
        result = json.loads(
            (repository / ".aop" / "runs" / run_id.group(1) / "result.json").read_text()
        )
        assert result["artifacts"][0]["logical_path"] == "paper.md"

    def test_codex_run_without_model_records_and_prices_the_default(
        self,
        repository: Path, fake_codex: Path
    ) -> None:
        runner = AgentRunner(
            WorktreeManager.discover(repository), CodexAdapter(os.fspath(fake_codex))
        )

        result = runner.run(task="default-model", prompt="hello", timeout_seconds=5)

        assert result.succeeded, result.error
        assert result.model == "gpt-5.6-sol"
        assert result.calculated_cost is not None
        persisted = runner.store.load_result(result.run_id)
        assert persisted.model == "gpt-5.6-sol"

    @parametrize(
        ("value", "expected"), [("", ()), ("Bash, Read,Write", ("Bash", "Read", "Write"))]
    )
    def test_cli_parses_tool_lists(self, value: str, expected: tuple[str, ...]) -> None:
        args = build_parser().parse_args(
            ["run", "--agent", "claude", "--tools", value, "--prompt", "hi", "task"]
        )

        assert args.tools == expected


class AdmissionTest(AOPTestCase):
    def _hook(self, tmp_path: Path, exit_code: int, answer: str = "") -> Path:
        hook = tmp_path / f"admit-{exit_code}"
        hook.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "route = json.load(sys.stdin)\n"
            f"pathlib.Path({os.fspath(tmp_path / 'seen.jsonl')!r}).open('a').write(\n"
            "    json.dumps({**route, 'env_agent': os.environ['AOP_ADMIT_AGENT']}) + '\\n'\n"
            ")\n"
            f"print({answer!r})\n"
            f"raise SystemExit({exit_code})\n"
        )
        hook.chmod(0o755)
        return hook

    def _seen(self, tmp_path: Path) -> list[dict[str, object]]:
        path = tmp_path / "seen.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_admitted_run_and_resume_record_the_decision(
        self, repository: Path, fake_codex: Path, tmp_path: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        admit = os.fspath(self._hook(tmp_path, 0, '{"admitted": true}'))

        first = runner.run(task="admitted", prompt="first", admit_command=admit)
        resumed = runner.resume(run_id=first.run_id, prompt="second", admit_command=admit)

        assert first.succeeded and resumed.succeeded
        seen = self._seen(tmp_path)
        assert [item["run_id"] for item in seen] == [first.run_id, resumed.run_id]
        assert seen[0]["agent"] == seen[0]["env_agent"] == "codex"
        assert seen[0]["profile"] == "edit" and seen[0]["parent_run_id"] is None
        assert seen[1]["parent_run_id"] == first.run_id
        assert seen[1]["session_id"] == first.session_id
        request = RunStore(manager.state_dir / "runs").load_request(first.run_id)
        assert request.admission["exit_code"] == 0
        assert request.admission["by"] == "--admit-command"
        assert request.admission["stdout"] == '{"admitted": true}'
        assert first.admission == request.admission

    def test_refused_run_starts_nothing_and_says_why(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
        monkeypatch: MonkeyPatch,
        capsys: Capture,
    ) -> None:
        monkeypatch.chdir(repository)
        monkeypatch.setenv("AOP_CODEX_BIN", os.fspath(fake_codex))
        monkeypatch.setenv(
            "AOP_ADMIT_COMMAND",
            os.fspath(self._hook(tmp_path, 1, '{"admitted": false, "why": "over pace"}')),
        )
        manager = WorktreeManager.discover(repository)

        assert main(["run", "refused", "--agent", "codex", "--prompt", "x"]) == 2
        output = capsys.readouterr()
        refusal = json.loads(output.out)
        assert refusal["admitted"] is False
        assert refusal["exit_code"] == 1
        assert "over pace" in refusal["reason"]
        assert "admission refused" in output.err
        assert not any(item.task == "refused" for item in manager.list())
        runs = manager.state_dir / "runs"
        assert not runs.exists() or not any(runs.iterdir())

        # An empty --admit-command turns the default off for one run.
        assert main(["run", "free", "--agent", "codex", "--prompt", "x", "--admit-command", ""]) == 0

    def test_user_config_admits_every_run_and_records_opt_outs(
        self,
        repository: Path,
        fake_codex: Path,
        tmp_path: Path,
        monkeypatch: MonkeyPatch,
        private_aop_config: Path,
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        private_aop_config.parent.mkdir()
        private_aop_config.write_text(
            f"admit_command = {json.dumps(os.fspath(self._hook(tmp_path, 1, 'no quota')))}\n"
        )

        with raises(AdmissionRefused, match="no quota"):
            runner.run(task="configured", prompt="x")
        monkeypatch.setenv("AOP_ADMIT_COMMAND", "")
        skipped = runner.run(task="opted-out", prompt="x")

        assert skipped.succeeded
        assert skipped.admission == {"skipped": True, "by": "AOP_ADMIT_COMMAND"}
        archived = json.loads(
            (results_archive_dir() / f"{skipped.run_id}.json").read_text()
        )
        assert archived["admission"] == {"skipped": True, "by": "AOP_ADMIT_COMMAND"}

        private_aop_config.write_text("admit = 'typo'\n")
        monkeypatch.delenv("AOP_ADMIT_COMMAND")
        with raises(AdmissionRefused, match="may set only admit_command"):
            runner.run(task="bad-config", prompt="x")

    def test_admission_reports_the_backend_a_run_spends(self) -> None:
        def request(provider: str, model: str | None, inference: str | None = None):
            return RunRequest(
                run_id="r", provider=provider, mode="agent", task="t", prompt="p",
                base="HEAD", model=model, effort=None, profile="edit", no_web=False,
                effective_policy={}, timeout_seconds=None, session_id=None,
                parent_run_id=None, artifacts=(), inputs=(), created_at="now",
                inference_provider=inference, inference_route=None,
            )

        assert runner_module._backend(request("opencode", "opencode-go/glm-5.3")) == "opencode-go"
        assert runner_module._backend(request("dsh", "deepseek-flash")) == "deepseek-official"
        assert runner_module._backend(request("codex", "glm-5.3", "zai-coding-plan")) == "zai-coding-plan"
        assert runner_module._backend(request("claude", "claude-opus-5-5")) is None

    def test_admission_fails_closed_when_the_command_cannot_answer(
        self, repository: Path, fake_codex: Path, tmp_path: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        first = runner.run(task="resume-refused", prompt="first")

        with raises(AdmissionRefused, match="admission refused"):
            runner.run(task="missing", prompt="x", admit_command=os.fspath(tmp_path / "absent"))
        with raises(AdmissionRefused, match="over pace"):
            runner.resume(
                run_id=first.run_id,
                prompt="second",
                admit_command=os.fspath(self._hook(tmp_path, 1, "over pace")),
            )


class ProjectDirTest(AOPTestCase):
    def test_results_name_the_directory_whose_work_the_run_did(
        self, repository: Path, fake_codex: Path, tmp_path: Path
    ) -> None:
        manager = WorktreeManager.discover(repository)
        runner = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex)))
        checkout = tmp_path / "checkout"
        checkout.mkdir()

        in_worktree = runner.run(task="worktree", prompt="x")
        in_place = AgentRunner(
            WorktreeManager.standalone(tmp_path / "records"),
            CodexAdapter(os.fspath(fake_codex)),
        ).run(task="in-place", prompt="x", profile="host", workdir=checkout)
        sealed = AgentRunner(
            WorktreeManager.standalone(tmp_path / "sealed"),
            CodexAdapter(os.fspath(fake_codex)),
        ).run(task="sealed", prompt="x", profile="sealed")
        resumed = runner.resume(run_id=in_worktree.run_id, prompt="y")

        assert in_worktree.project_dir == os.fspath(repository.resolve())
        assert in_place.project_dir == os.fspath(checkout.resolve())
        assert sealed.project_dir is None
        assert resumed.project_dir == in_worktree.project_dir
        archived = json.loads(
            (results_archive_dir() / f"{in_place.run_id}.json").read_text()
        )
        assert archived["project_dir"] == os.fspath(checkout.resolve())

    def test_migration_gives_older_in_place_results_their_project_dir(
        self, fake_codex: Path, tmp_path: Path
    ) -> None:
        from agent_orchestration_process.migration import migrate_runs

        checkout = tmp_path / "checkout"
        checkout.mkdir()
        manager = WorktreeManager.standalone(tmp_path / "records")
        run = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="in-place", prompt="x", profile="host", workdir=checkout
        )
        runs = manager.state_dir / "runs"
        path = runs / run.run_id / "result.json"
        older = json.loads(path.read_text())
        del older["project_dir"]  # as written before results had the field
        path.write_text(json.dumps(older))

        counts = migrate_runs(runs)
        migrated = json.loads(path.read_text())
        archived = json.loads((results_archive_dir() / f"{run.run_id}.json").read_text())

        assert counts["result.json: project-dir"] == 1
        assert migrated["project_dir"] == os.fspath(checkout.resolve())
        assert migrated["migration"]["conversions"] == ["project-dir"]
        assert archived["project_dir"] == migrated["project_dir"]
        assert (runs / run.run_id / "result.pre-v3.json").is_file()
        assert migrate_runs(runs)["result.json: current"] == 1


class InterruptTest(AOPTestCase):
    def test_terminated_run_archives_a_partial_result(
        self, repository: Path, fake_claude: Path, tmp_path: Path
    ) -> None:
        import signal

        environment = {
            **os.environ,
            "AOP_CLAUDE_BIN": os.fspath(fake_claude),
            "AOP_ADMIT_COMMAND": "",  # keep the user's admission config out
        }
        process = subprocess.Popen(
            [sys.executable, "-m", "agent_orchestration_process", "run", "slow",
             "--agent", "claude", "--prompt", "SLOW_WORK", "--timeout", "120"],
            cwd=repository, env=environment, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        runs = repository / ".aop" / "runs"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            events = list(runs.glob("*/events.jsonl")) if runs.is_dir() else []
            if events and "msg_1" in events[0].read_text():
                break
            time.sleep(0.1)
        else:
            process.kill()
            raise AssertionError("the run never reached its first model call")
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=60)

        assert process.returncode == 128 + signal.SIGTERM
        result = json.loads(next(runs.glob("*/result.json")).read_text())
        assert result["interrupted"] == "SIGTERM"
        assert result["error"] == "interrupted by SIGTERM"
        assert result["timed_out"] is False
        assert result["accounting_status"] == "partial"
        assert result["usage"]["input_tokens"] == 112
        assert result["usage"]["output_tokens"] == 3
        assert result["session_id"]
        assert f"aop: run_id={result['run_id']}" in stderr
        archived = json.loads(
            (results_archive_dir() / f"{result['run_id']}.json").read_text()
        )
        assert archived["interrupted"] == "SIGTERM"


class LostAndUnpricedResultTest(AOPTestCase):
    def test_migration_rebuilds_a_killed_runs_result_from_its_events(
        self, repository: Path, fake_claude: Path
    ) -> None:
        from agent_orchestration_process.locks import exclusive_lock, task_lock_path
        from agent_orchestration_process.migration import migrate_runs

        manager = WorktreeManager.discover(repository)
        run = AgentRunner(manager, ClaudeAdapter(os.fspath(fake_claude))).run(
            task="killed", prompt="first"
        )
        runs = manager.state_dir / "runs"
        run_dir = runs / run.run_id
        # As left by an AOP process killed outright: events but no result,
        # the stream cut before Claude's final result event.
        events = [
            line for line in (run_dir / "events.jsonl").read_text().splitlines()
            if '"type": "result"' not in line
        ]
        events.append(json.dumps({
            "type": "assistant", "session_id": run.session_id,
            "message": {"id": "msg_1", "content": [], "usage": {
                "input_tokens": 5, "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 7, "output_tokens": 3,
            }},
        }))
        (run_dir / "events.jsonl").write_text("\n".join(events) + "\n")
        (run_dir / "result.json").unlink()
        (results_archive_dir() / f"{run.run_id}.json").unlink()

        with exclusive_lock(task_lock_path(manager.state_dir, "killed"), "task killed"):
            busy = migrate_runs(runs)
        counts = migrate_runs(runs)

        assert busy["result.json: running"] == 1
        assert counts["result.json: recovered"] == 1
        recovered = json.loads((run_dir / "result.json").read_text())
        assert recovered["accounting_status"] == "partial"
        assert recovered["usage"]["input_tokens"] == 112
        assert recovered["session_id"] == run.session_id
        assert "recovered from the run's events" in recovered["error"]
        assert recovered["migration"]["conversions"] == ["recovered"]
        archived = results_archive_dir() / f"{run.run_id}.json"
        assert json.loads(archived.read_text())["usage"] == recovered["usage"]
        again = migrate_runs(runs)
        assert again["result.json: current"] == 1, again

    def test_a_recovered_codex_run_gets_its_plan_limits_once(
        self, repository: Path, fake_codex: Path
    ) -> None:
        from agent_orchestration_process.migration import migrate_runs

        manager = WorktreeManager.discover(repository)
        run = AgentRunner(manager, CodexAdapter(os.fspath(fake_codex))).run(
            task="killed-codex", prompt="first"
        )
        runs = manager.state_dir / "runs"
        run_dir = runs / run.run_id
        events = (run_dir / "events.jsonl").read_text()
        (run_dir / "events.jsonl").write_text(events + json.dumps({
            "method": "account/rateLimits/updated", "emittedAtMs": 1, "params": {"rateLimits": {
                "limitId": "codex",
                "primary": {"usedPercent": 10, "windowDurationMins": 300, "resetsAt": 2},
                "secondary": {"usedPercent": 40, "windowDurationMins": 10080, "resetsAt": 3},
                "credits": {"hasCredits": True, "unlimited": False, "balance": "1"},
                "planType": "plus", "rateLimitReachedType": None,
            }},
        }) + "\n")
        (run_dir / "result.json").unlink()
        (results_archive_dir() / f"{run.run_id}.json").unlink()

        counts = migrate_runs(runs)
        recovered = json.loads((run_dir / "result.json").read_text())
        again = migrate_runs(runs)

        assert counts["result.json: recovered"] == 1
        assert recovered["billing"]["quota"]["plan_type"] == "plus"
        assert recovered["migration"]["conversions"] == ["recovered"]
        # The second pass finds nothing left to add.
        assert again["result.json: current"] == 1, again

    def test_migration_prices_a_result_whose_model_gained_a_rate(
        self, repository: Path, fake_cursor: Path
    ) -> None:
        from agent_orchestration_process.migration import migrate_runs

        manager = WorktreeManager.discover(repository)
        run = AgentRunner(manager, CursorAdapter(os.fspath(fake_cursor))).run(
            task="unpriced", prompt="first"
        )
        runs = manager.state_dir / "runs"
        path = runs / run.run_id / "result.json"
        older = json.loads(path.read_text())
        older["calculated_cost"] = None  # as recorded before Cursor runs were priced
        path.write_text(json.dumps(older))

        counts = migrate_runs(runs)
        migrated = json.loads(path.read_text())

        assert counts["result.json: priced"] == 1
        assert migrated["calculated_cost"]["amount_usd"] > 0
        assert migrated["migration"]["conversions"] == ["priced"]
        assert migrate_runs(runs)["result.json: current"] == 1
