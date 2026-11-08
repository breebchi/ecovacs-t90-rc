"""Unit tests for tools/mcp_clients.py: snippet rendering, config merges, CLI argv.

Hermetic: no network, no real client configs, no subprocess. The real clients are verified
separately in isolated HOME directories (see docs/mcp-clients.md#verification); this suite
pins the contract the guide and the script promise:

* the same command/args/env triple reaches every client, in that client's native file format;
* JSON config files are merged, backed up, never clobbered, and an identical install is a no-op;
* the client CLIs are only referenced by argv (a dry run executes nothing);
* status/verify stay read-only and the handshake uses exactly the configured triple.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
MODULE_PATH = REPO_ROOT / "tools" / "mcp_clients.py"
LAUNCHER = REPO_ROOT / "tools" / "mcp_server.py"

_SPEC = importlib.util.spec_from_file_location("mcp_clients_under_test", MODULE_PATH)
assert _SPEC is not None and _SPEC.loader is not None
mcp = importlib.util.module_from_spec(_SPEC)
# Register before exec: dataclasses look the module up in sys.modules.
sys.modules[_SPEC.name] = mcp
_SPEC.loader.exec_module(mcp)


def server(
    python: str = "/repo/.venv/bin/python",
    launcher: str = str(LAUNCHER),
    gateway: str = "http://127.0.0.1:8766",
    http: str = "http://127.0.0.1:8767/mcp",
    env: dict[str, str] | None = None,
) -> "mcp.Server":
    return mcp.Server(
        name="ecovacs-robot",
        python=python,
        launcher=launcher,
        gateway_url=gateway,
        http_url=http,
        env=env or {"ROBOT_MCP_GATEWAY_URL": gateway},
    )


def config(tmp: Path, **overrides) -> "mcp.Config":
    kwargs = dict(server=server(), home=tmp, project_dir=tmp / "project")
    kwargs.update(overrides)
    return mcp.Config(**kwargs)


class RenderTests(unittest.TestCase):
    def test_registry_covers_the_documented_clients(self) -> None:
        self.assertEqual(
            set(mcp.CLIENTS),
            {
                "claude-desktop",
                "cursor",
                "vscode",
                "opencode",
                "gemini-cli",
                "claude-code",
                "codex",
                "generic",
            },
        )

    def test_json_file_clients_share_the_stdio_triple(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            for client_id in ("claude-desktop", "cursor", "gemini-cli"):
                with self.subTest(client=client_id):
                    cfg = config(tmp)
                    document = json.loads(mcp._render(mcp.CLIENTS[client_id], cfg, "json"))
                    entry = document["mcpServers"]["ecovacs-robot"]
                    self.assertEqual(entry["command"], cfg.server.python)
                    self.assertEqual(entry["args"], [cfg.server.launcher])
                    self.assertEqual(entry["env"], {"ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"})

    def test_cursor_http_snippet_is_a_url(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cfg = config(Path(raw), transport="http")
            entry = json.loads(mcp._render(mcp.CLIENTS["cursor"], cfg, "json"))["mcpServers"][
                "ecovacs-robot"
            ]
            self.assertEqual(entry, {"url": "http://127.0.0.1:8767/mcp"})

    def test_vscode_entries_need_their_type(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            stdio = json.loads(mcp._render(mcp.CLIENTS["vscode"], config(tmp), "json"))["servers"][
                "ecovacs-robot"
            ]
            self.assertEqual(stdio["type"], "stdio")
            self.assertEqual(stdio["command"], "/repo/.venv/bin/python")
            http = json.loads(
                mcp._render(mcp.CLIENTS["vscode"], config(tmp, transport="http"), "json")
            )["servers"]["ecovacs-robot"]
            self.assertEqual(http, {"type": "http", "url": "http://127.0.0.1:8767/mcp"})

    def test_opencode_uses_the_v2_nested_shape(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            local = json.loads(mcp._render(mcp.CLIENTS["opencode"], config(tmp), "json"))["mcp"][
                "servers"
            ]["ecovacs-robot"]
            self.assertEqual(local["type"], "local")
            self.assertEqual(local["command"], ["/repo/.venv/bin/python", str(LAUNCHER)])
            self.assertEqual(local["environment"], {"ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"})
            self.assertNotIn("enabled", local)
            remote = json.loads(
                mcp._render(mcp.CLIENTS["opencode"], config(tmp, transport="http"), "json")
            )["mcp"]["servers"]["ecovacs-robot"]
            self.assertEqual(remote, {"type": "remote", "url": "http://127.0.0.1:8767/mcp"})

    def test_generic_snippet_matches_the_print_config_shape(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cfg = config(Path(raw))
            document = json.loads(mcp._render(mcp.CLIENTS["generic"], cfg, "native"))
            self.assertEqual(list(document), ["mcpServers"])
            entry = document["mcpServers"]["ecovacs-robot"]
            self.assertEqual(entry["command"], cfg.server.python)
            self.assertEqual(entry["args"], [cfg.server.launcher])
            http_document = json.loads(
                mcp._render(mcp.CLIENTS["generic"], config(Path(raw), transport="http"), "native")
            )
            self.assertEqual(
                http_document["mcpServers"]["ecovacs-robot"], {"url": "http://127.0.0.1:8767/mcp"}
            )

    def test_codex_toml_parses_and_carries_the_triple(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            cfg = config(Path(raw))
            text = mcp._render(mcp.CLIENTS["codex"], cfg, "toml")
            data = tomllib.loads(text)
            table = data["mcp_servers"]["ecovacs-robot"]
            self.assertEqual(table["command"], cfg.server.python)
            self.assertEqual(table["args"], [cfg.server.launcher])
            self.assertEqual(table["env"], {"ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"})
            self.assertIn("[mcp_servers.ecovacs-robot.env]", text)

    def test_codex_http_toml_is_a_url(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            table = tomllib.loads(
                mcp._render(mcp.CLIENTS["codex"], config(Path(raw), transport="http"), "toml")
            )["mcp_servers"]["ecovacs-robot"]
            self.assertEqual(table, {"url": "http://127.0.0.1:8767/mcp"})

    def test_claude_code_cli_puts_env_before_the_command_separator(self) -> None:
        argv = mcp._claude_cli(server(), "stdio", "user")
        self.assertEqual(argv[:4], ["claude", "mcp", "add", "--scope"])
        self.assertIn("user", argv)
        self.assertIn("-e", argv)
        self.assertIn("ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8766", argv)
        separator = argv.index("--")
        self.assertEqual(argv[separator + 1 :], ["/repo/.venv/bin/python", str(LAUNCHER)])
        self.assertIn("ecovacs-robot", argv[:separator])
        self.assertLess(argv.index("ecovacs-robot"), argv.index("-e"))

    def test_claude_code_http_transport(self) -> None:
        argv = mcp._claude_cli(server(), "http", "user")
        self.assertEqual(argv[-2:], ["ecovacs-robot", "http://127.0.0.1:8767/mcp"])
        self.assertIn("--transport", argv)
        self.assertIn("http", argv)

    def test_codex_cli_uses_env_flags_before_the_separator(self) -> None:
        argv = mcp._codex_cli(server(), "stdio", "user")
        self.assertEqual(argv[:3], ["codex", "mcp", "add"])
        self.assertIn("--env", argv)
        self.assertIn("ROBOT_MCP_GATEWAY_URL=http://127.0.0.1:8766", argv)
        separator = argv.index("--")
        self.assertEqual(argv[separator + 1 :], ["/repo/.venv/bin/python", str(LAUNCHER)])
        self.assertEqual(argv[3], "ecovacs-robot")

    def test_codex_cli_http_transport(self) -> None:
        self.assertEqual(
            mcp._codex_cli(server(), "http", "user"),
            ["codex", "mcp", "add", "ecovacs-robot", "--url", "http://127.0.0.1:8767/mcp"],
        )

    def test_unsupported_transport_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            with self.assertRaises(mcp.ClientConfigError):
                mcp._render(mcp.CLIENTS["claude-desktop"], config(Path(raw), transport="http"), "json")

    def test_cli_client_json_format_is_a_plain_document(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            document = json.loads(
                mcp._render(mcp.CLIENTS["claude-code"], config(Path(raw)), "json")
            )
            entry = document["mcpServers"]["ecovacs-robot"]
            self.assertEqual(entry["type"], "stdio")
            self.assertEqual(entry["command"], "/repo/.venv/bin/python")
            http_entry = json.loads(
                mcp._render(mcp.CLIENTS["claude-code"], config(Path(raw), transport="http"), "json")
            )["mcpServers"]["ecovacs-robot"]
            self.assertEqual(http_entry, {"type": "http", "url": "http://127.0.0.1:8767/mcp"})


class PathTests(unittest.TestCase):
    def test_claude_desktop_path_per_platform(self) -> None:
        self.assertEqual(
            mcp.claude_desktop_config_template("darwin"),
            "{home}/Library/Application Support/Claude/claude_desktop_config.json",
        )
        self.assertEqual(
            mcp.claude_desktop_config_template("linux"),
            "{home}/.config/Claude/claude_desktop_config.json",
        )
        self.assertEqual(
            mcp.claude_desktop_config_template("win32"),
            "{appdata}/Claude/claude_desktop_config.json",
        )

    def test_vscode_user_path_per_platform(self) -> None:
        self.assertEqual(
            mcp.vscode_user_config_template("darwin"),
            "{home}/Library/Application Support/Code/User/mcp.json",
        )
        self.assertEqual(
            mcp.vscode_user_config_template("linux"),
            "{home}/.config/Code/User/mcp.json",
        )
        self.assertEqual(
            mcp.vscode_user_config_template("win32"),
            "{appdata}/Code/User/mcp.json",
        )

    def test_user_and_project_paths_follow_the_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            cfg = config(tmp)
            self.assertEqual(
                mcp.config_path(mcp.CLIENTS["cursor"], cfg, "user"), tmp / ".cursor" / "mcp.json"
            )
            self.assertEqual(
                mcp.config_path(mcp.CLIENTS["cursor"], cfg, "project"),
                tmp / "project" / ".cursor" / "mcp.json",
            )
            self.assertEqual(
                mcp.config_path(mcp.CLIENTS["gemini-cli"], cfg, "project"),
                tmp / "project" / ".gemini" / "settings.json",
            )
            vscode_user = mcp.config_path(mcp.CLIENTS["vscode"], cfg, "user")
            self.assertIsNotNone(vscode_user)
            self.assertEqual(vscode_user.name, "mcp.json")
            self.assertEqual(vscode_user.parent.name, "User")

    def test_vscode_defaults_to_project_scope(self) -> None:
        self.assertEqual(mcp._default_scope(mcp.CLIENTS["vscode"]), "project")
        self.assertEqual(mcp._default_scope(mcp.CLIENTS["cursor"]), "user")
        self.assertEqual(mcp._default_scope(mcp.CLIENTS["codex"]), "user")


class JsonConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.cfg = config(self.home)
        self.cursor = mcp.CLIENTS["cursor"]
        self.path = self.home / ".cursor" / "mcp.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _install(self, cfg=None, spec=None) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mcp.cmd_install(cfg or self.cfg, spec or self.cursor)
        return code, out.getvalue() + err.getvalue()

    def test_install_creates_the_file(self) -> None:
        code, text = self._install(config(self.home, apply=True))
        self.assertEqual(code, 0, text)
        data = json.loads(self.path.read_text())
        self.assertIn("ecovacs-robot", data["mcpServers"])

    def test_install_preserves_other_entries_and_backs_up(self) -> None:
        self.path.parent.mkdir(parents=True)
        original = {"mcpServers": {"other": {"command": "keep-me"}}, "unrelated": 1}
        self.path.write_text(json.dumps(original, indent=2) + "\n")
        code, text = self._install(config(self.home, apply=True))
        self.assertEqual(code, 0, text)
        data = json.loads(self.path.read_text())
        self.assertEqual(data["mcpServers"]["other"], {"command": "keep-me"})
        self.assertEqual(data["unrelated"], 1)
        self.assertIn("ecovacs-robot", data["mcpServers"])
        backups = list(self.path.parent.glob("mcp.json.bak-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(json.loads(backups[0].read_text()), original)

    def test_second_install_is_a_noop(self) -> None:
        self.assertEqual(self._install(config(self.home, apply=True))[0], 0)
        before = self.path.read_text()
        code, text = self._install(config(self.home, apply=True))
        self.assertEqual(code, 0)
        self.assertIn("already configured", text)
        self.assertEqual(self.path.read_text(), before)
        self.assertEqual(len(list(self.path.parent.glob("mcp.json.bak-*"))), 0)

    def test_dry_run_writes_nothing(self) -> None:
        code, text = self._install()
        self.assertEqual(code, 0)
        self.assertFalse(self.path.exists())
        self.assertIn("--apply", text)

    def test_uninstall_removes_only_our_entry(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "other": {"command": "keep-me"},
                        "ecovacs-robot": {"command": "ours"},
                    }
                }
            )
            + "\n"
        )
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = mcp.cmd_uninstall(config(self.home, apply=True), self.cursor)
        self.assertEqual(code, 0, out.getvalue())
        data = json.loads(self.path.read_text())
        self.assertEqual(data["mcpServers"], {"other": {"command": "keep-me"}})

    def test_invalid_json_is_refused_untouched(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{ this is not json\n")
        code, text = self._install(config(self.home, apply=True))
        self.assertEqual(code, 1)
        self.assertIn("not valid JSON", text)
        self.assertEqual(self.path.read_text(), "{ this is not json\n")

    def test_root_container_must_be_an_object(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text(json.dumps({"mcpServers": []}))
        code, text = self._install(config(self.home, apply=True))
        self.assertEqual(code, 1)
        self.assertIn("must be a JSON object", text)
        self.assertEqual(json.loads(self.path.read_text()), {"mcpServers": []})

    def test_opencode_keeps_its_other_keys(self) -> None:
        path = self.home / ".config" / "opencode" / "opencode.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"$schema": "https://opencode.ai/config.json", "theme": "dark"}))
        code, text = self._install(config(self.home, apply=True), mcp.CLIENTS["opencode"])
        self.assertEqual(code, 0, text)
        data = json.loads(path.read_text())
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["mcp"]["servers"]["ecovacs-robot"]["type"], "local")

    def test_gemini_project_scope_writes_the_project_settings(self) -> None:
        spec = mcp.CLIENTS["gemini-cli"]
        cfg = config(self.home, scope="project", apply=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = mcp.cmd_install(cfg, spec)
        self.assertEqual(code, 0)
        path = self.home / "project" / ".gemini" / "settings.json"
        self.assertIn("ecovacs-robot", json.loads(path.read_text())["mcpServers"])

    def test_vscode_default_scope_writes_the_workspace_file(self) -> None:
        spec = mcp.CLIENTS["vscode"]
        cfg = config(self.home, scope="project", apply=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = mcp.cmd_install(cfg, spec)
        self.assertEqual(code, 0)
        path = self.home / "project" / ".vscode" / "mcp.json"
        self.assertIn("ecovacs-robot", json.loads(path.read_text())["servers"])


class CliConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.cfg = config(self.home, apply=False)
        self.spec = mcp.CLIENTS["claude-code"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_dry_run_prints_the_command_and_runs_nothing(self) -> None:
        with mock.patch.object(mcp.shutil, "which", return_value="/fake/claude"):
            with mock.patch.object(mcp.subprocess, "run") as run:
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    code = mcp.cmd_install(self.cfg, self.spec)
        self.assertEqual(code, 0)
        self.assertIn("claude mcp add", out.getvalue())
        run.assert_not_called()

    def test_apply_runs_the_client_cli_with_home_override(self) -> None:
        completed = subprocess.CompletedProcess(args=["claude"], returncode=0, stdout="", stderr="")
        with mock.patch.object(mcp.shutil, "which", return_value="/fake/claude"):
            with mock.patch.object(mcp.subprocess, "run", return_value=completed) as run:
                with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    code = mcp.cmd_install(config(self.home, apply=True), self.spec)
        self.assertEqual(code, 0)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "claude")
        env = run.call_args.kwargs["env"]
        self.assertEqual(env["HOME"], str(self.home))

    def test_missing_cli_is_an_error(self) -> None:
        with mock.patch.object(mcp.shutil, "which", return_value=None):
            err = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(err):
                code = mcp.cmd_install(config(self.home, apply=True), self.spec)
        self.assertEqual(code, 1)
        self.assertIn("not found on PATH", err.getvalue())

    def test_uninstall_dry_run_names_the_remove_command(self) -> None:
        with mock.patch.object(mcp.shutil, "which", return_value="/fake/claude"):
            with mock.patch.object(mcp.subprocess, "run") as run:
                out = io.StringIO()
                with redirect_stdout(out), redirect_stderr(io.StringIO()):
                    code = mcp.cmd_uninstall(self.cfg, self.spec)
        self.assertEqual(code, 0)
        self.assertIn("claude mcp remove", out.getvalue())
        run.assert_not_called()

    def test_codex_uninstall_uses_its_own_remove_command(self) -> None:
        argv = mcp._codex_cli_remove(server(), "stdio", "user")
        self.assertEqual(argv, ["codex", "mcp", "remove", "ecovacs-robot"])


class StatusAndVerifyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.cfg = config(self.home)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_status_json_is_machine_readable_and_read_only(self) -> None:
        reachable = {"url": "http://127.0.0.1:8766", "reachable": False, "connected": False}
        out = io.StringIO()
        with mock.patch.object(mcp, "probe_gateway", return_value=reachable):
            with redirect_stdout(out), redirect_stderr(io.StringIO()):
                code = mcp.cmd_status(self.cfg, as_json=True)
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["tools"], len(mcp.TOOL_NAMES))
        self.assertEqual(payload["server"], "ecovacs-robot")
        self.assertTrue(payload["python"].endswith("python"))
        self.assertEqual(len(payload["clients"]), len(mcp.CLIENTS))
        self.assertEqual({row["id"] for row in payload["clients"]}, set(mcp.CLIENTS))

    def test_status_detects_a_configured_entry(self) -> None:
        path = self.home / ".cursor" / "mcp.json"
        path.parent.mkdir(parents=True)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            mcp.cmd_install(config(self.home, apply=True), mcp.CLIENTS["cursor"])
        state, detail = mcp.configured_state(mcp.CLIENTS["cursor"], self.cfg)
        self.assertEqual(state, "yes")
        self.assertIn("user:", detail)

    def test_status_detects_codex_toml(self) -> None:
        codex_home = self.home / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            "\n".join(
                [
                    "[mcp_servers.ecovacs-robot]",
                    'command = "/repo/.venv/bin/python"',
                    'args = ["/repo/tools/mcp_server.py"]',
                    "",
                ]
            )
        )
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}):
            state, detail = mcp.configured_state(mcp.CLIENTS["codex"], self.cfg)
        self.assertEqual(state, "yes")
        self.assertIn("codex-home", detail)

    def test_handshake_params_are_the_configured_triple(self) -> None:
        python = self.home / "python"
        python.write_text("#!/bin/sh\n")
        cfg = config(self.home, server=server(python=str(python)))
        command, args, env = mcp.handshake_params(cfg)
        self.assertEqual(command, str(python))
        self.assertEqual(args, [str(LAUNCHER)])
        self.assertEqual(env, {"ROBOT_MCP_GATEWAY_URL": "http://127.0.0.1:8766"})

    def test_handshake_rejects_a_missing_interpreter(self) -> None:
        cfg = config(self.home, server=server(python=str(self.home / "missing-python")))
        with self.assertRaises(mcp.ClientConfigError):
            mcp.handshake_params(cfg)

    def test_server_dry_run_flag_reaches_the_configured_env(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = mcp.main(["print", "cursor", "--home", str(self.home), "--server-dry-run"])
        self.assertEqual(code, 0)
        entry = json.loads(out.getvalue())["mcpServers"]["ecovacs-robot"]
        self.assertEqual(entry["env"]["ROBOT_MCP_DRY_RUN"], "1")


class MainTests(unittest.TestCase):
    def _run(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mcp.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_print_requires_a_client(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            self._run(["print"])
        self.assertNotEqual(caught.exception.code, 0)

    def test_unknown_client_exits_nonzero(self) -> None:
        with self.assertRaises(SystemExit) as caught:
            self._run(["print", "does-not-exist"])
        self.assertNotEqual(caught.exception.code, 0)

    def test_install_generic_returns_usage_error(self) -> None:
        code, _, err = self._run(["install", "generic", "--apply"])
        self.assertEqual(code, 2)
        self.assertIn("no config file", err)

    def test_print_unsupported_transport_returns_usage_error(self) -> None:
        code, _, err = self._run(["print", "claude-desktop", "--transport", "http"])
        self.assertEqual(code, 2)
        self.assertIn("does not support the http transport", err)

    def test_status_does_not_accept_a_client(self) -> None:
        code, _, err = self._run(["status", "cursor"])
        self.assertEqual(code, 2)
        self.assertIn("takes no client id", err)

    def test_print_codex_toml_round_trips(self) -> None:
        code, out, _ = self._run(["print", "codex", "--format", "toml"])
        self.assertEqual(code, 0)
        self.assertIn("ecovacs-robot", tomllib.loads(out)["mcp_servers"])


if __name__ == "__main__":
    unittest.main()
