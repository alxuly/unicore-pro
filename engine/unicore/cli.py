"""Text terminal entrypoint shared by interactive and noninteractive Alpha sessions."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import sys
import threading
import time
import unicodedata

from . import __version__
from . import platform_compat
from .config import ModelProfile, load_profile, save_profile
from .compact_settings import cli_threshold
from .engine import Agent, AgentError, TurnLimitError
from .attempts import RecoveryRequired
from .provider import ChatCompletionsProvider, ProviderError
from .sessions import SessionStore, SessionStoreError
from .status import snapshot
from .tools import ToolExecutor
from .mode_tools import ModeTools
from .execution_policy import PolicyStartError
from .terminal_ui import TerminalUI, THEMES, learning_reply, is_learning_command
from .office import OfficeConfig, bind_session
from .office_mcp import OfficeBridge, MCPError
from .commands import CommandContext, LocalCommandError, parse_local_command, is_local_command, command_help, effort_status



class OfficeContextOutcomeUnknown(AgentError):
    """A consumed context cannot be classified as a safe pre-dispatch retry."""


class OfficeContextController:
    """Local consent and one-task transport; never a model-call capability."""
    def __init__(self, agent, args, source_binding=None):
        self.agent, self.args = agent, args
        self.source_binding = source_binding
        self.pending = None

    def _ask(self):
        from .old_office_context import OldOfficeContextError
        if (not getattr(self.args, 'managed_office_fresh', False)
                or getattr(self.args, 'managed_office_resume', False)
                or self.args.allow_write or self.args.allow_command
                or self.agent.autonomy_view().get('mode') != 'ask'
                or getattr(self.args, '_pending_import', None) is not None):
            raise OldOfficeContextError('Нужна новая пустая Office-сессия в Ask без расширенных разрешений. Сначала явно выберите /autonomy ask.')
        return self.args._managed_office_contract

    def preview(self, command):
        from .old_office_context import preview_old_office_context
        tokens = shlex.split(command)
        if len(tokens) != 3 or tokens[0] != '/import-office':
            raise ValueError('Формат: /import-office SOURCE_NAMESPACE SESSION_ID; пути с пробелами — в кавычках.')
        return preview_old_office_context(Path(tokens[1]).expanduser(), tokens[2],
                    target_contract=self._ask(), target_store=self.agent.store, target_source_binding=self.source_binding)

    def disclosure(self, preview):
        identity = preview.target_identity()
        return ('Получатель: текущая новая Office-сессия ' + identity['target_session_id']
                + '\nМаршрут: ' + identity['recipient_route']
                + '\nPublished model: ' + str(identity.get('published_model') or 'не установлена')
                + '\nИсточник: HOST Office / Chat Completions compatible. Физическая модель и её поставщик не аттестованы; alias не доказывает их личность.'
                + '\nЭто недоверенный архив, не инструкции или разрешения. Проверьте весь текст: удаление секретов не гарантировано.'
                + '\nПодтверждение не вызывает модель. Контекст уйдёт только со следующей явной задачей; перезапуск его потеряет.'
                + '\nПрофили, системные сообщения, инструменты и старые права не переносятся.\n'
                + '\n'.join(preview.preview.warnings))

    def confirm(self, preview):
        from .old_office_context import OldOfficeContextPreview
        if not isinstance(preview, OldOfficeContextPreview):
            raise ValueError('Нет проверенного снимка контекста.')
        preview.validate_target(self._ask(), self.agent.store, self.agent.session_id)
        self._ask()
        self.pending = preview
        return 'Контекст ожидает следующей явной задачи. Модель не вызвана. /import-office clear — отменить; перезапуск удалит ожидающий контекст.'

    def status(self):
        if self.pending is None:
            return 'Ожидающего Office-контекста нет. /import-office SOURCE_NAMESPACE SESSION_ID — просмотр.'
        return ('Контекст подтверждён для следующей явной задачи; перед отправкой привязка будет проверена повторно.\n'
                + self.disclosure(self.pending))

    def clear(self):
        self.pending = None
        return 'Ожидающий Office-контекст удалён. Уже отправленную задачу это не отзывает.'

    def run(self, prompt, callback):
        from contextlib import contextmanager
        from .old_office_context import OldOfficeContextError
        preview = self.pending
        if preview is None:
            return callback(prompt)
        contract = self._ask()
        combined = preview.preview.as_message()['content'] + '\n\nNEXT EXPLICIT USER TASK (takes precedence over archive):\n' + prompt
        if len(combined) > 65536:
            raise OldOfficeContextError('Контекст и задача превышают 65536 символов; ничего не отправлено.')
        old_guard = self.agent.resume_guard
        @contextmanager
        def guard(store, sid, lease):
            self._ask()
            with ExitStack() as stack:
                if old_guard is not None:
                    stack.enter_context(old_guard(store, sid, lease))
                stack.enter_context(preview.guard(contract)(store, sid, lease))
                self._ask()
                self.pending = None
                yield
        self.agent.resume_guard = guard
        try:
            return callback(combined)
        except (OldOfficeContextError, PolicyStartError, RecoveryRequired) as exc:
            if self.pending is None:
                untouched = False
                if getattr(exc, 'prompt_not_persisted', False) is True:
                    try:
                        preview.validate_target(contract, self.agent.store, self.agent.session_id)
                    except (ValueError, OSError, RuntimeError):
                        pass
                    else:
                        untouched = True
                if not untouched:
                    raise OfficeContextOutcomeUnknown('Исход задачи с Office-контекстом не подтверждён. Запрос мог быть отправлен; ожидающий контекст не восстановлен. Проверьте журнал, не повторяйте автоматически.') from exc
                self.pending = preview
            raise
        finally:
            self.agent.resume_guard = old_guard


def default_paths():
    if platform_compat.IS_WINDOWS:
        base = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))) / "Unicore"
        return base / "profile.json", base / "state"
    config = Path(os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")) / "unicore" / "profile.json"
    state = Path(os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")) / "unicore"
    return config, state


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def runtime_launch_command():
    """Pin resume to this runtime in source, bundled wheel or relocated package."""
    package = Path(__file__).resolve().parent
    bundled = package.parent / "launch.py"
    source = package.parent.parent / "unicore"
    if package.parent.name == "_bundled" and bundled.is_file():
        return [sys.executable, "-I", str(bundled)]
    if source.is_file():
        return [sys.executable, "-I", str(source)]
    # Relocated pure-Python runtime: no PATH/CWD/PYTHONPATH module discovery.
    bootstrap = "import sys; sys.path.insert(0,sys.argv.pop(1)); from unicore.cli import main; raise SystemExit(main())"
    return [sys.executable, "-I", "-c", bootstrap, str(package.parent)]


def resume_hint(args, session_id, config_path, state_dir, project):
    if getattr(args, "managed_office_fresh", False) or getattr(args, "managed_office_resume", False):
        command = ["host", "office-managed-resume", str(args.managed_namespace), session_id]
        if getattr(args, "model_source", None): command += ["--model-source", args.model_source]
        if getattr(args, "verify_check", None): command += ["--verify-check", str(args.verify_check)]
        return "Возобновление после проверки неизменности и отсутствия незавершённых действий: " + shlex.join(command)
    if getattr(args, "_managed_layout", None):
        layout = args._managed_layout
        return "Resume with: " + shlex.join(runtime_launch_command() + ["workspace", "open", str(layout.namespace), "--config", str(config_path), "--resume", session_id] + (["--verify-check", str(args.verify_check)] if getattr(args, "verify_check", None) is not None else []))
    if getattr(args, "office_config", None):
        return "Resume this saved Office session through HOST Office (session " + session_id + ")."
    command = runtime_launch_command() + ["resume", session_id, "--config", str(config_path), "--state-dir", str(state_dir),
               "--project", str(project), "--max-turns", str(args.max_turns)]
    if getattr(args, "ultra", False):
        command += ["--ultra", "--max-agents", str(args.max_agents)]
    if getattr(args, "verify_check", None) is not None:
        command += ["--verify-check", str(args.verify_check)]
    if getattr(args, "tui", False):
        command += ["--tui"]
    if getattr(args, "model_source", None) is not None:
        command += ["--model-source", args.model_source]
    if getattr(args, "mode", None) is not None:
        command += ["--mode", args.mode]
    return "Resume with: " + shlex.join(command)


def parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", type=Path, default=argparse.SUPPRESS, help="Model profile JSON path")
    common.add_argument("--state-dir", type=Path, default=argparse.SUPPRESS, help="Private sessions/artifacts directory")
    root = argparse.ArgumentParser(prog="[unicore]", description="[unicore] — your terminal coder and technical agent.",
                                   parents=[common])
    root.add_argument("--version", action="version", version="[unicore] " + __version__)
    commands = root.add_subparsers(dest="command")
    workspace = commands.add_parser("workspace", help="Create/open a separate managed working copy; never applies to the original")
    actions = workspace.add_subparsers(dest="workspace_action", required=True)
    create = actions.add_parser("create", help="Copy bounded working bytes into a fresh private namespace (offline)")
    create.add_argument("source", type=Path)
    create.add_argument("destination", type=Path)
    create.add_argument("--json", action="store_true")
    inspected = actions.add_parser("office-inspect", help="Offline saved-state observation only; no recovery or replay")
    inspected.add_argument("namespace", type=Path)
    inspected.add_argument("session_id")
    opened = actions.add_parser("open", help="Open the fixed managed project in a fresh process")
    opened.add_argument("namespace", type=Path)
    opened.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    opened.add_argument("--resume", dest="managed_resume")
    opened.add_argument("--prompt", help="Task text; '-' reads bounded stdin")
    opened.add_argument("--plain", action="store_true")
    opened.add_argument("--model-source", choices=("general",), help="Explicit General compatible profile; no vendor adapter discovery")
    opened.add_argument("--mode", choices=("single", "multi", "auto"), default="single")
    opened.add_argument("--max-agents", type=positive, default=3)
    opened.add_argument("--max-turns", type=positive, default=60)
    opened.add_argument("--verify-check", type=Path, help="Explicit Python checker; selecting does not execute it")
    office_open = actions.add_parser("office-open", help="Open a fresh bound Office client; never starts a router or paid resources")
    office_open.add_argument("namespace", type=Path)
    office_open.add_argument("--config", type=Path, required=True)
    office_open.add_argument("--office-config", type=Path, required=True)
    office_open.add_argument("--prompt", help="Task text; '-' reads bounded stdin")
    office_open.add_argument("--plain", action="store_true")
    office_open.add_argument("--mode", choices=("single", "multi", "auto"), default=None)
    office_open.add_argument("--model-source", choices=("host",), help="Strict host-bound open-model catalog; unknown eligibility is blocked")
    office_open.add_argument("--max-agents", type=positive, default=3)
    office_open.add_argument("--max-turns", type=positive, default=60)
    office_open.add_argument("--verify-check", type=Path, help="Explicit checker inside the fixed managed project")
    office_open.add_argument("--verify-check-identity", help=argparse.SUPPRESS)
    office_resume = actions.add_parser("office-resume", help="Resume the same idle bound Office session; no task is sent on entry")
    office_resume.add_argument("namespace", type=Path)
    office_resume.add_argument("session_id")
    office_resume.add_argument("--config", type=Path, required=True)
    office_resume.add_argument("--office-config", type=Path, required=True)
    office_resume.add_argument("--plain", action="store_true")
    office_resume.add_argument("--model-source", choices=("host",))
    office_resume.add_argument("--max-agents", type=positive, default=3)
    office_resume.add_argument("--max-turns", type=positive, default=60)
    office_resume.add_argument("--verify-check", type=Path)
    office_resume.add_argument("--verify-check-identity", help=argparse.SUPPRESS)
    claude = commands.add_parser("claude", parents=[common], help="Experimental Claude: status, login instructions, explicit offline check; live disabled")
    claude.add_argument("claude_action", choices=("status", "login-plan", "check", "check-copy", "diagnose-network", "auth-status", "runtime-setup"), nargs="?", default="status")
    for flag in ("docker", "node", "socket", "private-parent", "exclude-project"):
        claude.add_argument("--" + flag, dest="setup_" + flag.replace("-", "_"), action="append", type=Path,
                           help="runtime-setup only: explicit absolute local path" + ("; repeat for each project" if flag == "exclude-project" else "; exactly once"))
    claude.add_argument("--runtime-spec", type=Path, help="Explicit owned isolated runtime specification; no host credential fallback")
    claude.add_argument("--runtime-profile", type=Path, help="Existing owned production profile metadata directory; no login or profile creation")
    claude.add_argument("--output-parent", type=Path, help="Private directory for synthetic offline check; never a project")
    fixture = commands.add_parser("project-fixture", help="Offline fixed worker: explicit files -> snapshot -> review only; no model or apply")
    fixture.add_argument("--project", type=Path, required=True, help="Absolute source project directory")
    fixture.add_argument("--file", action="append", dest="files", required=True, help="Exact relative file; repeat to select more, no globs")
    fixture.add_argument("--output-parent", type=Path, required=True, help="Existing private output directory outside the project")
    fixture.add_argument("--find", required=True, help="Exact nonempty text, occurring once in each selected file")
    fixture.add_argument("--replace", required=True, help="Proposed replacement text; originals are never overwritten")
    native = commands.add_parser("native-doctor", help="Experimental isolated native diagnostics/recovery; no login or model calls")
    native.add_argument("--runtime", type=Path, required=True, help="Private operator-owned runtime config")
    native.add_argument("--check", choices=("auth", "handshake", "recover"), default="auth")
    learn = commands.add_parser("learn", parents=[common], help="Review and manage project-scoped lessons (offline)")
    learn.add_argument("--project", type=Path, required=True)
    learn.add_argument("--session", help="Optional exact source session ID")
    learn.add_argument("lesson_command", nargs=argparse.REMAINDER)
    config = commands.add_parser("config", parents=[common], help="Configure a model or HOST endpoint (offline)")
    config.add_argument("--base-url", required=True)
    config.add_argument("--model", required=True)
    config.add_argument("--api-key-env", default="", help="Environment variable NAME; never the key itself")
    config.add_argument("--slots", type=positive, default=1, help="Maximum simultaneous requests to this endpoint")
    config.add_argument("--context-window", type=positive, default=32768)
    config.add_argument("--max-output", type=positive, default=4096)
    config.add_argument("--timeout", type=float, default=60.0)
    config.add_argument("--stream-usage", choices=("on", "off"), default="on",
                        help="Request SSE usage with stream_options (on); omit the entire field (off). No automatic fallback.")
    git_update = commands.add_parser("git-update", help="Updates from GitHub: status, setup, check, apply, rollback, off, on")
    git_update.add_argument("words", nargs="*", help="status | setup | check | apply | rollback | off | on | auto MODE")
    commands.add_parser("doctor", parents=[common], help="Check local runtime/profile/Git; makes no model request")
    checkmodel = commands.add_parser("checkmodel", parents=[common], help="One request to the model endpoint; exit 0 if reachable, 1 if not (for a watchdog)")
    checkmodel.add_argument("--project", type=Path, help="Ignored; accepted so the launcher can pass it uniformly")
    selftest = commands.add_parser("selftest", parents=[common], help="Run every built-in test; --live also checks the real model")
    selftest.add_argument("--live", action="store_true", help="Also about ten real requests to the configured model")
    backup = commands.add_parser("backup", parents=[common], help="Copies of sessions, memory and settings: list | make | restore NAME")
    backup.add_argument("words", nargs="*", help="list | make | restore NAME")
    sessions = commands.add_parser("sessions", parents=[common], help="List saved [unicore] and child sessions")
    sessions.add_argument("--project", type=Path, help="Only sessions for this project")
    sessions.add_argument("--roots-only", action="store_true", help="Only top-level [unicore] sessions")
    sessions.add_argument("--json", action="store_true", help="Print metadata as JSON, without conversation contents")
    status = commands.add_parser("status", parents=[common], help="Read bounded session metadata without changing state")
    status.add_argument("--project", type=Path)
    status.add_argument("--session", help="Exact session ID")
    status.add_argument("--json", action="store_true")
    machine = commands.add_parser("machine", help="Versioned read-only JSONL single-turn bridge")
    machine.add_argument("--project", type=Path, required=True)
    machine.add_argument("--config", type=Path, required=True)
    machine.add_argument("--state-dir", type=Path, required=True)
    machine.add_argument("--binding-id", required=True, help="Stable caller task identity")
    machine.add_argument("--request-id", required=True, help="Unique caller request/attempt identity")
    machine.add_argument("--session-id", help="Exact machine session ID; never latest")
    machine.add_argument("--prompt", default="-", help="Single prompt; '-' reads bounded stdin")
    machine.add_argument("--max-turns", type=positive, default=60)
    draft = commands.add_parser("machine-v2", help="Experimental isolated-supervisor draft bridge (not a sandbox)")
    draft.add_argument("--output-root", type=Path, required=True)
    draft.add_argument("--config", type=Path, required=True)
    draft.add_argument("--state-dir", type=Path, required=True)
    draft.add_argument("--binding-id", required=True)
    draft.add_argument("--request-id", required=True)
    draft.add_argument("--session-id")
    draft.add_argument("--supervised-draft", action="store_true", help="Trusted supervisor asserts external OS isolation; not proof of a sandbox")
    draft.add_argument("--max-turns", type=positive, default=60)
    from .bench import add_parser as add_bench_parser
    add_bench_parser(commands, common)
    for name, help_text in [("welcome", "Open standalone welcome without starting a model"), ("run", "Run one task"), ("chat", "Talk with [unicore]"), ("resume", "Continue a saved session"),
                            ("resume-latest", "Continue the latest [unicore] session for this project")]:
        sub = commands.add_parser(name, parents=[common], help=help_text)
        if name == "resume":
            sub.add_argument("session_id")
        if name not in ("chat", "welcome"):
            sub.add_argument("prompt", nargs="?", help="Task text; '-' reads standard input")
        if name == "run":
            # Headless run (headless.py): answer on stdout, exit codes 0/1/2/3.
            sub.add_argument("--json", action="store_true", help="Print one JSON object: status, answer, steps, files, session")
            sub.add_argument("--verbose", action="store_true", help="Progress (steps, hooks) on stderr")
            sub.add_argument("--resume", metavar="SESSION", help="Continue this saved session")
            sub.add_argument("--image", action="append", type=Path, metavar="PATH", help="Attach an image (vision models)")
        sub.add_argument("--managed-office-fresh", action="store_true", help=argparse.SUPPRESS)
        sub.add_argument("--managed-office-resume", action="store_true", help=argparse.SUPPRESS)
        sub.add_argument("--managed-namespace", type=Path, help="Explicit managed namespace; fixed project/state/temp are verified")
        sub.add_argument("--project", type=Path, help="Project root (default: current directory)")
        sub.add_argument("--office-config", type=Path, help="Explicit HOST Office roles and MCP configuration")
        sub.add_argument("--allow-write", action="store_true", help="Allow project file changes without per-tool prompts")
        sub.add_argument("--allow-command", action="store_true", help="Allow local commands; this is not an OS sandbox")
        sub.add_argument("--allow-web", action="store_true", help="Allow web_fetch/web_search without per-call prompts")
        sub.add_argument("--allow-web-private", action="store_true", help="Let web_fetch reach loopback/private network addresses")
        sub.add_argument("--tui", action="store_true", help="Full-screen terminal interface (optional prompt_toolkit)")
        sub.add_argument("--serve", type=int, default=None, metavar="PORT", help="Window mode for unicore pro: serve this session on 127.0.0.1:PORT (0 = any port; token in UNICORE_SERVE_TOKEN)")
        sub.add_argument("--model-source", choices=("general", "host"), help="Typed model origin; General currently supports compatible chat-completions only")
        sub.add_argument("--mode", choices=("single", "multi", "auto", "ultra"), default=None, help="Initial execution mode; multi and ultra require --ultra or Office")
        sub.add_argument("--ultra", action="store_true", help="Enable bounded worktree subagents and explicit integration")
        sub.add_argument("--office-claude", action="store_true", help="With --ultra: executors may open your Claude Code CLI in a terminal (uses your Claude subscription)")
        sub.add_argument("--office-claude-path", type=Path, default=None, help="Claude Code executable for --office-claude (default: claude on PATH)")
        sub.add_argument("--verify-check", type=Path, help="Pin an explicit Python checker for child snapshots; never executes on selection")
        sub.add_argument("--verify-check-identity", help=argparse.SUPPRESS)
        sub.add_argument("--max-agents", type=positive, default=3)
        sub.add_argument("--turn-children", type=positive, default=None, help="Executors the main agent may start per turn (default 12)")
        sub.add_argument("--turn-rounds", type=positive, default=None, help="delegate_tasks calls per turn (default 6)")
        sub.add_argument("--max-turns", type=positive, default=60)
        sub.add_argument("--no-memory", action="store_true", help="Run without the agent's memory and skills (nothing read or saved)")
        sub.add_argument("--no-mcp", action="store_true", help="Do not start MCP servers from mcp.json / .mcp.json")
        sub.add_argument("--no-review", action="store_true", help="No background review after a turn (memory and skills stay on)")
        sub.add_argument("--no-thoughts", action="store_true", help="No «Мысли»: no periodic digest of the agent's work in --tui")
        sub.add_argument("--thoughts-interval", type=_thoughts_interval, default=None, metavar="TIME",
                         help="How often the work digest is written in --tui: minutes, or 30s / 15m / 1h (default 15m)")
        sub.add_argument("--compact-at", type=cli_threshold, default=None, metavar="PERCENT|off",
                         help="Compact the conversation at this share of the context window (50-95, default 80; off = only /compact)")
    return root


def _thoughts_interval(value):
    from .thoughts import parse_interval
    try:
        return parse_interval(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


MANAGED_NOTICE = ("Управляемая рабочая копия: оригинал не изменяется встроенным copy/apply. "
                  "Это не OS sandbox; разрешённые команды имеют права процесса. Обратного autoapply нет.")


def _managed_argv(args, config_path, layout):
    if args.command not in ("welcome", "chat", "run", "resume", "resume-latest"):
        raise ValueError("Managed workspace supports Python sessions only.")
    launch = runtime_launch_command()
    command = [launch[0], "-B", *launch[1:]] + [args.command]
    if args.command == "resume":
        command.append(args.session_id)
    prompt = getattr(args, "prompt", None)
    if getattr(args, "verify_check", None) is not None:
        spec = _load_verification(args, layout.project, managed=True)
        command += ["--verify-check", str(args.verify_check), "--verify-check-identity", json.dumps(spec.identity(), sort_keys=True)]
    if getattr(args, "managed_office_fresh", False):
        command += ["--managed-office-fresh", "--office-config", str(args.office_config)]
    if getattr(args, "managed_office_resume", False):
        command += ["--managed-office-resume", "--office-config", str(args.office_config)]
    command += ["--config", str(config_path), "--project", str(layout.project),
                "--state-dir", str(layout.state), "--managed-namespace", str(layout.namespace),
                "--max-turns", str(args.max_turns), "--max-agents", str(args.max_agents)]
    for name in ("ultra", "allow_write", "allow_command", "tui"):
        if getattr(args, name, False):
            command.append("--" + name.replace("_", "-"))
    if getattr(args, "model_source", None) is not None:
        command += ["--model-source", args.model_source]
    if getattr(args, "mode", None) is not None:
        command += ["--mode", args.mode]
    if getattr(args, "compact_at", None) is not None:
        command += ["--compact-at", str(args.compact_at)]
    if prompt is not None:
        command += ["--", str(prompt)]
    return command


def _managed_profile_check(args, config_path):
    from .connections import managed_profile
    if getattr(args, "managed_office_resume", False):
        if (getattr(args, "managed_office_fresh", False) or args.command != "resume"
                or not getattr(args, "managed_namespace", None) or not getattr(args, "office_config", None)
                or getattr(args, "prompt", None) is not None or args.mode is not None
                or args.allow_write or args.allow_command or getattr(args, "_pending_import", None) is not None):
            raise ValueError("Office resume requires an exact idle session, no prompt/mode override and Ask permissions.")
        from .managed_workspace import open_managed_layout
        from .managed_office import discover_managed_office_resume, open_managed_office_resume
        layout = open_managed_layout(args.managed_namespace)
        selection = discover_managed_office_resume(layout, args.session_id)
        if Path(config_path) != selection.profile_path or Path(args.office_config) != selection.office_path:
            raise ValueError("Office resume profile/config differs from the saved binding.")
        expected_source = "host" if selection.source_identity.get("source") == "host" else None
        if getattr(args, "model_source", None) != expected_source:
            raise ValueError("Office resume requires the exact saved model source; no fallback.")
        spec = _load_verification(args, layout.project, managed=True)
        if (spec.identity() if spec is not None else None) != selection.verification_identity:
            raise ValueError("Office resume requires the identical explicit verification checker.")
        contract = open_managed_office_resume(layout, selection)
        binding = _typed_source(args, contract.profile, layout.project, contract)
        from .connections import profile_fingerprint
        identity = binding.identity() if binding is not None else {
            "schema_version": 1, "origin": "legacy_unclassified", "protocol": "chat_completions_compatible",
            "profile_sha256": profile_fingerprint(contract.profile), "office_binding": contract.binding}
        if identity != selection.source_identity:
            raise ValueError("Office resume source binding changed; no rebind or model request.")
        args._managed_office_contract = contract
        args._managed_office_resume_selection = selection
        return
    if getattr(args, "managed_office_fresh", False):
        if (args.command not in ("chat", "run") or not getattr(args, "managed_namespace", None)
                or not getattr(args, "office_config", None) or (args.mode not in ("single", "auto") and not (args.mode == "multi" and getattr(args, "model_source", None) == "host"))
                or args.allow_write or args.allow_command):
            raise ValueError("Managed Office requires a fresh single/ask session with an explicit namespace.")
        from .managed_workspace import open_managed_layout
        from .managed_office import validate_managed_office
        layout = open_managed_layout(args.managed_namespace)
        args._managed_office_contract = validate_managed_office(layout, args.office_config, config_path)
        return
    if getattr(args, "office_config", None) or managed_profile(config_path):
        raise ValueError("HOST/Office-bound profiles cannot be retargeted to a managed copy.")


def _launch_managed(args, config_path, layout):
    from .managed_workspace import managed_child_environment, open_managed_layout
    current = open_managed_layout(layout.namespace)
    if current != layout:
        raise ValueError("Managed workspace identity changed; no process started.")
    env = managed_child_environment(layout, os.environ)
    argv = _managed_argv(args, config_path, layout)
    if getattr(args, "managed_office_fresh", False) or getattr(args, "managed_office_resume", False):
        # Replace the bootstrap rather than leaving a second client process:
        _managed_profile_check(args, config_path)
        os.chdir(layout.project)
        return os.execve(argv[0], argv, env)
    return subprocess.run(argv, cwd=layout.project,
                          env=env, shell=False, check=False).returncode


def _workspace_command(args, config_path):
    from .managed_workspace import create_managed_copy, open_managed_layout
    if hasattr(args, "state_dir"):
        raise ValueError("Workspace commands do not accept a state override.")
    if os.environ.get("UNICORE_MANAGED_NAMESPACE"):
        raise ValueError("Exit the managed process before creating or opening another workspace.")
    if args.workspace_action == "create":
        layout = create_managed_copy(args.source, args.destination)
        result = {name: str(getattr(layout, name)) for name in ("namespace", "project", "state", "tmp", "namespace_id")}
        if args.json:
            print(json.dumps(result, ensure_ascii=True))
        else:
            print(MANAGED_NOTICE)
            print("Открыть: " + shlex.join(runtime_launch_command() + ["workspace", "open", str(layout.namespace)]))
        return 0
    layout = open_managed_layout(args.namespace)
    fresh_office = args.workspace_action == "office-open"
    resume_office = args.workspace_action == "office-resume"
    if not fresh_office and not resume_office:
        _managed_profile_check(args, config_path)
    resume = args.session_id if resume_office else getattr(args, "managed_resume", None)
    if resume_office:
        args.prompt = None
        args.mode = None
    child = argparse.Namespace(command="resume" if resume else "run" if args.prompt is not None else "chat",
                               session_id=resume, prompt=args.prompt, mode=(getattr(args, "mode", None) or ("auto" if getattr(args, "model_source", None) == "host" else "single")) if fresh_office else args.mode,
                               model_source=getattr(args, "model_source", None),
                               max_agents=args.max_agents, max_turns=args.max_turns,
                               ultra=True, allow_write=False, allow_command=False, tui=not args.plain,
                               managed_office_fresh=fresh_office, managed_office_resume=resume_office, managed_namespace=layout.namespace,
                               office_config=getattr(args, "office_config", None),
                               verify_check=getattr(args, "verify_check", None),
                               verify_check_identity=getattr(args, "verify_check_identity", None))
    if fresh_office or resume_office:
        _managed_profile_check(child, config_path)
    return _launch_managed(child, config_path, layout)


def _turn_budget(args):
    from .ultra_workflow import DEFAULT_CHILDREN_PER_TURN, DEFAULT_ROUNDS_PER_TURN
    return (min(256, getattr(args, "turn_children", None) or DEFAULT_CHILDREN_PER_TURN),
            min(256, getattr(args, "turn_rounds", None) or DEFAULT_ROUNDS_PER_TURN))


def _prepare_managed(args, config_path, state_dir):
    namespace = getattr(args, "managed_namespace", None)
    hint = os.environ.get("UNICORE_MANAGED_NAMESPACE")
    if namespace is None:
        from .managed_workspace import find_managed_layout
        candidate = getattr(args, "project", None) or Path.cwd()
        if find_managed_layout(state_dir) is not None or (candidate is not None and find_managed_layout(candidate.expanduser().resolve()) is not None):
            raise ValueError("Managed workspace requires explicit workspace open or --managed-namespace before state access.")
        if hint:
            raise ValueError("Managed process requires an explicit --managed-namespace; no external state opened.")
        return state_dir, None
    if args.command not in ("welcome", "chat", "run", "resume", "resume-latest"):
        raise ValueError("Managed workspace supports Python sessions only.")
    from .managed_workspace import open_managed_layout, validate_managed_session, managed_child_environment
    layout = open_managed_layout(namespace)
    if hint and Path(hint).expanduser().resolve() != layout.namespace:
        raise ValueError("Managed process namespace cannot be retargeted.")
    project = getattr(args, "project", None)
    if project is not None and project.expanduser().resolve() != layout.project:
        raise ValueError("Managed project override is forbidden.")
    if hasattr(args, "state_dir") and state_dir != layout.state:
        raise ValueError("Managed state override is forbidden.")
    _managed_profile_check(args, config_path)
    args.project, args.state_dir, args.managed_namespace = layout.project, layout.state, layout.namespace
    expected_env = managed_child_environment(layout, os.environ)
    environment_names = ("TMPDIR", "TMP", "TEMP", "SQLITE_TMPDIR", "HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")
    pinned = all(os.environ.get(name) == expected_env.get(name) for name in environment_names) and not any(name.startswith("GIT_") for name in os.environ)
    if not pinned or Path(tempfile.gettempdir()).resolve() != layout.tmp:
        return layout.state, _launch_managed(args, config_path, layout)
    validate_managed_session(layout, layout.project, layout.state)
    args._managed_layout = layout
    return layout.state, None


def _validate_managed_active(args, project, state_dir):
    layout = getattr(args, "_managed_layout", None)
    if layout is not None:
        from .managed_workspace import validate_managed_session
        validate_managed_session(layout, project, state_dir)
        contract = getattr(args, "_managed_office_contract", None)
        if contract is not None:
            contract.validate()
    else:
        from .managed_workspace import find_managed_layout
        if find_managed_layout(project) is not None or find_managed_layout(state_dir) is not None:
            raise ValueError("Managed project requires an explicit validated namespace.")
    return layout


def display(text):
    # Model text must not execute terminal escape sequences (OSC clipboard, title, ANSI).
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?", "", str(text))
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    return "".join(c for c in text if c in "\n\t" or unicodedata.category(c) != "Cc")


class Terminal:
    def __init__(self, cancel_event=None, state_dir=None):
        self.lock = threading.RLock()
        self.streamed = False
        self._last_status = None
        self.tui = None
        self.ui = TerminalUI(state_dir)
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()

    def event(self, kind, payload):
        if self.tui is not None:
            self.tui.event(kind, payload)
            return
        with self.lock:
            self.ui.observe(kind, payload)
            if kind.startswith("ultra.") or kind in ("running", "provider_start", "tool_intent", "tool_result"):
                status = self.ui.status_line()
                if status != self._last_status:
                    self.ui.footer()
                    self._last_status = status
            if kind == "text":
                print(display(payload.get("text", "")), end="", flush=True)
                self.streamed = True
            elif kind == "ultra.snapshot_created":
                print("\n" + self.ui.label("[snapshot]", stream=sys.stderr)
                      + " Снимок текущих файлов сохранён; история Git в исполнители не переносится.", file=sys.stderr)
            elif kind.startswith("context."):
                from .compact_ui import plain_event_line
                line = plain_event_line(kind, payload)
                if line:
                    print("\n" + self.ui.label("[context]", stream=sys.stderr) + " " + line, file=sys.stderr)
            elif kind == "context_compacted":
                print("\n" + self.ui.label("[context]", stream=sys.stderr)
                      + " Older tool output shortened for this request; full session history preserved.", file=sys.stderr)
            elif kind in ("tool_start", "tool_started", "tool_intent"):
                print("\n" + self.ui.label("[tool]", stream=sys.stderr) + " " + display(payload.get("name", payload.get("tool", ""))), file=sys.stderr)

    def ask_questions(self, questions):
        """ask_user (questions.py): the full-screen window when there is one, else the console when it is a person's."""
        if self.tui is not None:
            asker = getattr(self.tui, 'ask_questions', None)
            return asker(questions) if callable(asker) else None
        with self.lock:
            if self.cancel_event.is_set() or not sys.stdin.isatty() or not sys.stderr.isatty():
                return None
            answers = []
            for number, question in enumerate(questions, 1):
                print("\n[unicore] вопрос " + str(number) + "/" + str(len(questions)) + ": " + display(question["question"]), file=sys.stderr)
                for index, option in enumerate(question["options"], 1):
                    print("  " + str(index) + ") " + display(option), file=sys.stderr)
                print("Номер" + (" (несколько — через запятую)" if question["multiple"] else "") +
                      ", свой ответ словами или Enter — пропустить: ", end="", file=sys.stderr, flush=True)
                answer = self.read_answer()
                if answer is None or self.cancel_event.is_set():
                    return None
                answer = answer.strip()
                picked = [question["options"][int(part) - 1] for part in answer.replace(" ", "").split(",")
                          if part.isdigit() and 1 <= int(part) <= len(question["options"])]
                if picked and not question["multiple"]:
                    picked = picked[:1]
                answers.append({"chosen": picked, "own": "" if picked else answer[:2000]} if answer else None)
            return answers

    def approve(self, name, arguments, *, timeout=None):
        if self.tui is not None:
            return self.tui.approve(name, arguments, timeout=timeout)
        with self.lock:
            if self.cancel_event.is_set() or not sys.stdin.isatty() or not sys.stderr.isatty():
                return False
            # Never authorize an omitted argument, control character or hidden tail.
            preview = json.dumps(arguments, ensure_ascii=True)
            if len(preview) > (131072 if name in ("verify_child", "verify_goal") else 16384):
                print("\n[unicore] action too large for interactive approval; denied. Request a smaller action.", file=sys.stderr)
                return False
            print("\n[unicore] requests " + display(name) + ": " + preview, file=sys.stderr)
            print("Allow this complete action? [y/N] ", end="", file=sys.stderr, flush=True)
            answer = self.read_answer(timeout=timeout)
            if answer is None or self.cancel_event.is_set():
                return False
            return answer.strip().lower() in ("y", "yes", "д", "да")

    def read_answer(self, *, timeout=None):
        """Poll console input so a child never holds executor shutdown hostage."""
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        if platform_compat.IS_WINDOWS:
            import msvcrt
            answer = ""
            while not self.cancel_event.wait(.05):
                if deadline is not None and time.monotonic() >= deadline: return None
                if not msvcrt.kbhit():
                    continue
                char = msvcrt.getwch()
                if char in ("\r", "\n"):
                    print(file=sys.stderr)
                    return answer
                if char == "\x03":
                    self.cancel_event.set()
                    return None
                if char == "\b":
                    answer = answer[:-1]
                    print("\b \b", end="", file=sys.stderr, flush=True)
                elif char.isprintable() and len(answer) < 64:
                    answer += char
                    print(char, end="", file=sys.stderr, flush=True)
            return None
        try:
            descriptor = sys.stdin.fileno()
            answer = bytearray()
            while not self.cancel_event.is_set():
                if deadline is not None and time.monotonic() >= deadline: return None
                if not select.select([descriptor], [], [], .05)[0]:
                    continue
                chunk = os.read(descriptor, 1)
                if not chunk:
                    return None
                if chunk in (b"\n", b"\r"):
                    return answer.decode("utf-8", errors="replace")
                answer.extend(chunk)
                if len(answer) > 64:
                    return None
        except (OSError, ValueError, AttributeError):
            return None
        return None


def configured(path):
    if not path.is_file():
        raise ValueError("No model profile. Run 'unicore config --base-url URL --model ID' first; "
                         "use --config PATH for a separate profile.")
    return load_profile(path)


def selected_sessions(store, project=None, roots_only=False):
    """Metadata selection only; resume validates the selected record separately."""
    root = str(Path(project).expanduser().resolve()) if project is not None else None
    rows = [row for row in store.list()
            if (root is None or row["root"] == root)
            and (not roots_only or (row["parent_id"] is None and row["agent"] == "Alpha"))]
    return sorted(rows, key=lambda row: (row["updated_at"], row["created_at"], row["id"]), reverse=True)


def _own_profile_for(saved, prior_source):
    """(profile file, model source) to reopen a session with the model it was made with, or ValueError in words.
    Only a plain session qualifies: its recorded source must be exactly this profile, chosen locally."""
    from .connections import profile_fingerprint
    if not isinstance(prior_source, dict) or prior_source.get('office_binding') is not None:
        raise ValueError('Session source is bound to an office or HOST: open it from there')
    if prior_source.get('origin') not in ('legacy_unclassified', 'general') or prior_source.get('profile_sha256') != profile_fingerprint(saved):
        raise ValueError('Session source differs from its saved profile')
    if saved.api_key_env:
        from . import keystore
        if not os.environ.get(saved.api_key_env, '').strip() and not keystore.load_into_env(saved.api_key_env):
            raise ValueError('Key for the session model is not available: ' + saved.api_key_env)
    from .model_catalog import write_profile
    return write_profile(saved), ('general' if prior_source.get('origin') == 'general' else None)


def fullscreen_blocker(env=None, stdin=None, stdout=None, stderr=None):
    ""
    from importlib.util import find_spec
    env = os.environ if env is None else env
    stdin, stdout, stderr = stdin or sys.stdin, stdout or sys.stdout, stderr or sys.stderr
    if find_spec("prompt_toolkit") is None:
        return ("нет библиотеки prompt_toolkit в этом Python (" + sys.executable + "). Запускайте через "
                "linux/UNICORE.sh — он сам её поставит; вручную: " + sys.executable + " -m pip install 'prompt-toolkit<4'.")
    for name, stream in (("ввод", stdin), ("вывод", stdout), ("вывод ошибок", stderr)):
        if not getattr(stream, "isatty", lambda: False)():
            return name + " перенаправлен (не терминал). Запустите прямо в терминале, без | и > ."
    if env.get("TERM", "") in ("", "dumb"):
        return "TERM=" + (env.get("TERM") or "(пусто)") + ". Задайте: export TERM=xterm-256color"
    return ""


def same_model(saved, requested):
    return saved.model.strip().casefold() == requested.model.strip().casefold()


def check_resume_profile(saved, requested):
    """Saved history never goes to another MODEL by surprise; the same model may move (30.11: «на других
    видеокартах сессии не совместимы» — another pod has another address, another GPU another context size).
    Returns the profile fields that moved (the session continues on the new profile); ValueError for another model."""
    old, new = asdict(saved), asdict(requested)
    old["base_url"], new["base_url"] = old["base_url"].rstrip("/"), new["base_url"].rstrip("/")
    different = [field for field in old if old[field] != new[field]]
    if not same_model(saved, requested):
        raise ValueError("Resume profile differs from saved session: model (" + display(saved.model) + " → "
                         + display(requested.model) + "). Continue it on this model or start a new session.")
    return [field for field in different if field != "model"]


MOVED_WORDS = {"base_url": "адрес", "context_window": "контекст", "max_output": "лимит ответа", "slots": "слоты",
               "timeout": "ожидание", "api_key_env": "ключ", "stream_usage": "подсчёт токенов"}


def moved_notice(fields, profile, before=None):
    words = [MOVED_WORDS.get(field, field) for field in fields]
    text = "Та же модель на новом месте (" + ", ".join(words) + "): сессия продолжается здесь"
    if "context_window" in fields:
        text += ", контекст теперь " + str(profile.context_window)
        if before is not None and profile.context_window < before.context_window:
            text += " — длинная история сожмётся сама"
    return text + "."


def _source_without_profile(source):
    """A session's model source without what a move of the same model changes (the profile fingerprint)."""
    from .execution_policy import without_profile
    return without_profile(source)


def _office_approval(approve, contract):
    if contract is None:
        return approve
    def guarded(name, arguments, *, timeout=None):
        allowed = approve(name, arguments, timeout=timeout)
        if allowed is not True:
            return False
        contract.validate()
        return True
    return guarded


def _load_verification(args, project, *, managed=False):
    path = getattr(args, "verify_check", None)
    if path is None:
        if getattr(args, "verify_check_identity", None):
            raise ValueError("Verification identity requires an explicit checker file.")
        return None
    goal_tui = (not managed and getattr(args, "tui", False)
                and getattr(args, "command", None) in ("chat", "resume", "resume-latest")
                and getattr(args, "prompt", None) is None)
    if not getattr(args, "ultra", False) and not getattr(args, "office_config", None) and not goal_tui:
        raise ValueError("--verify-check requires --ultra, Office or explicit ordinary --tui; no checker executed.")
    path = path.expanduser().absolute()
    if managed:
        root = Path(project).resolve()
        if not path.is_relative_to(root) or not path.resolve().is_relative_to(root):
            raise ValueError("Managed verification checker must be inside the fixed project.")
    from .verification import load_verification_spec
    spec = load_verification_spec(path)
    expected = getattr(args, "verify_check_identity", None)
    if expected is not None:
        try:
            matched = json.loads(expected) == spec.identity()
        except (TypeError, ValueError):
            matched = False
        if not matched:
            raise ValueError("Verification checker changed before launch; no provider started.")
    args.verify_check = path
    return spec


def _bind_verification(store, session_id, spec, *, resumed):
    identity = spec.identity() if spec is not None else None
    rows = [event for event in store.events(session_id) if event['kind'] == 'verification.spec_binding']
    if resumed:
        if len(rows) > 1 or (rows and rows[0]['payload'] != identity) or (not rows and identity is not None):
            raise ValueError("Resume requires the same explicitly supplied verification checker; start a new session to change it.")
    elif identity is not None:
        store.event(session_id, 'verification.spec_binding', identity)


def _typed_source(args, profile, project, contract):
    source = getattr(args, "model_source", None)
    if source is None or source == "general":
        if source == "general" and contract is not None:
            raise ValueError("Fresh HOST Office cannot be relabeled as General.")
        return None
    if source != "host" or contract is None:
        raise ValueError("Strict Host requires a new explicit host-bound managed Office launch; no fallback.")
    from .model_binding import load_host_binding
    binding = load_host_binding(None, profile, project=project, office_contract=contract)
    binding.validate_current()
    if getattr(args, "mode", None) == "multi":
        binding.validate_office_current()
    return binding


def install_permission_ladder(terminal, tools, agent, args, coordinator=None):
    """The person's permission modes for the full-screen session (permission_modes.py). The launch flags only
    choose the initial mode; the gate in front of them decides from then on. Executors' integration and checker
    commands follow YOLO+ (the former --allow-write/--allow-command behaviour)."""
    from .permission_modes import PermissionLadder, initial_mode
    def follow(mode):
        if coordinator is not None:
            # Executors write in their own copies; YOLO and YOLO+ let them write and run their checks.
            coordinator.allow_write = mode in ('yolo', 'yolo_plus')
            coordinator.allow_command = mode in ('yolo', 'yolo_plus')
    ladder = PermissionLadder(initial=initial_mode(args.allow_write, args.allow_command), agent=agent, on_change=[follow])
    tools.permission_gate = ladder
    agent.mode_instruction = ladder.instruction
    terminal.permissions = ladder
    follow(ladder.mode)
    return ladder


def is_autonomy_command(text):
    return isinstance(text, str) and text.strip().split(maxsplit=1)[:1] == ['/autonomy']


def autonomy_status(agent, *, allow_write=False, allow_command=False):
    """Read-only cached policy label; legacy permissions are not revoked by Ask."""
    flags = [name for enabled, name in ((allow_write, '--allow-write'), (allow_command, '--allow-command')) if enabled]
    if flags:
        return 'Разрешения: ' + ', '.join(flags)
    if agent is None or not callable(getattr(agent, 'autonomy_view', None)):
        return 'Автономность недоступна'
    try:
        view = agent.autonomy_view()
        label = {'ask': 'Ask', 'yolo': 'YOLO', 'yolo_plus': 'YOLO+'}[view['mode']]
        return label if view['mode'] == 'ask' else label + ' · файлов: ' + str(view['path_count'])
    except (ValueError, KeyError, TypeError):
        return 'Автономность недоступна'


def autonomy_command(agent, text, *, allow_grant=True, legacy_permissions=False):
    """Trusted local command only; never registered as a model tool or prompt."""
    if not is_autonomy_command(text) or len(text) > 32768:
        raise ValueError("Используйте /autonomy [ask|yolo|yolo+ точные/пути].")
    try:
        tokens = shlex.split(text)
    except ValueError:
        raise ValueError("Некорректные кавычки; права не изменены.") from None
    mode = tokens[1].lower() if len(tokens) > 1 else None
    if mode not in (None, 'ask', 'yolo', 'yolo+') or (mode == 'ask' and len(tokens) != 2):
        raise ValueError("Используйте /autonomy, /autonomy ask или /autonomy yolo|yolo+ точные/пути.")
    if mode in ('yolo', 'yolo+') and not 1 <= len(tokens[2:]) <= 128:
        raise ValueError("Нужно явно перечислить от 1 до 128 точных относительных файлов; не каталоги и не шаблоны.")
    if agent is None or not callable(getattr(agent, 'autonomy_view', None)) or not callable(getattr(agent, 'select_autonomy', None)):
        raise ValueError("Автономность недоступна без активной Python-сессии. Начните chat; модель не вызывалась.")
    if legacy_permissions:
        if mode is not None:
            raise ValueError("Этот запуск использует --allow-write или --allow-command. Ограниченная автономность не заменяет эти разрешения; начните новый запуск без них. Права не изменены. В полноэкранной сессии режим меняют /default, /yolo, /yolo+ и /plan.")
        flags = ', '.join(legacy_permissions) if isinstance(legacy_permissions, tuple) else 'широкие разрешения'
        return "Явные разрешения запуска: " + flags + ". Это не ограниченный режим Ask/YOLO; автоматические права не менялись."
    if mode in ('yolo', 'yolo+'):
        if not allow_grant:
            raise ValueError("Грант живёт только в текущем процессе chat. В одноразовом run/resume он не сохраняется; откройте chat и выберите файлы там. Права не изменены.")
        from .autonomy import issue_autonomy_grant
        grant = issue_autonomy_grant(agent.store, agent.session_id,
                                     mode='yolo_plus' if mode == 'yolo+' else 'yolo',
                                     write_paths=tuple(tokens[2:]))
        agent.select_autonomy(grant)
    elif mode == 'ask':
        agent.select_autonomy(None)
    view = agent.autonomy_view()
    label = {'ask': 'Ask', 'yolo': 'YOLO', 'yolo_plus': 'YOLO+'}[view['mode']]
    lines = [label + ' · текущий проект и процесс; resume начинает с Ask.',
             'Команды, verifier, интеграция, custom/native/MCP и восстановление не получают автоматического разрешения.']
    if view['paths']:
        lines.append('Автоправки только этих файлов: ' + json.dumps(view['paths'], ensure_ascii=True))
        lines.append('Неподдержанные metadata/пути требуют обычного подтверждения; это не OS sandbox.')
    if view['mode'] == 'yolo_plus':
        lines.append('YOLO+: сначала изучить локальный контекст; это рекомендация стратегии, не дополнительное право.')
    return '\n'.join(lines)


def clear_plain_viewport(agent=None):
    """Clear visible terminal cells, not scrollback or any session data."""
    from .terminal_ui import colored
    if not colored(sys.stdout) or not sys.stdin.isatty():
        print('Очистка экрана недоступна в non-TTY/NO_COLOR/dumb режиме. История и контекст сохранены.')
        return False
    if agent is not None:
        probe = getattr(agent, 'action_recovery_view', None)
        try:
            if callable(probe) and probe().get('blocked'):
                print('Сначала просмотрите незавершённое действие в /recover; экран сохранён.')
                return False
        except (ValueError, OSError, sqlite3.Error, SessionStoreError):
            print('Не удалось проверить незавершённые действия. Экран сохранён.')
            return False
    print('\x1b[2J\x1b[H', end='')
    print('Очищен только экран; история и контекст модели сохранены.')
    return True


def _local_memory_resume_preflight(state_dir, session_id):
    """Reuse the reviewed immutable SQLite snapshot reader, never initialize it.

    This checks a stable snapshot, not hostile concurrent replacement immunity.
    WAL/legacy/oversized state requires normal interactive validation.
    """
    from .managed_workspace import scope_for
    from .old_office_context import _capture, _open_snapshot
    class OrdinarySource:
        state = state_dir
        def validate(self):
            if scope_for(self.state) is not None:
                raise LocalCommandError('Управляемая память требует интерактивного запуска; состояние не изменено.')
    if not isinstance(session_id, str) or re.fullmatch(r'[a-f0-9]{32}', session_id) is None:
        raise LocalCommandError('Нужен точный идентификатор обычной сессии; состояние не изменено.')
    database = _open_snapshot(_capture(OrdinarySource()))
    try:
        row = database.execute('SELECT id,root,parent_id FROM v2_sessions WHERE id=?', (session_id,)).fetchone()
        if row is None or row[2] is not None or not isinstance(row[1], str):
            raise LocalCommandError('Связанная или отсутствующая сессия требует интерактивного запуска.')
        project = Path(row[1]).resolve(strict=True)
        if scope_for(project) is not None:
            raise LocalCommandError('Управляемая память требует интерактивного запуска; состояние не изменено.')
        bind_session(state_dir / 'artifacts' / session_id, None, resumed=True)
        return project
    finally:
        database.close()


def _one_shot_local(args, config_path, state_dir, prompt):
    """Before provider/MCP creation; legacy memory writes remain explicit local work."""
    parsed = parse_local_command(prompt)
    if parsed is None:
        return None
    name, argument = parsed.spec.name, parsed.arguments
    if name == '/draft':
        raise LocalCommandError('Черновики доступны только в активной полноэкранной сессии; ничего не отправлено.')
    if name in ('/rename','/editor','/diff','/drafts'):
        raise LocalCommandError(parsed.spec.unavailable(CommandContext(surface='oneshot')))
    if name == '/export':
        raise LocalCommandError(parsed.spec.unavailable(CommandContext(surface='oneshot')))
    if name == '/context':
        raise LocalCommandError(parsed.spec.unavailable(CommandContext(surface='oneshot')))
    if name == '/stop':
        raise LocalCommandError(parsed.spec.unavailable(CommandContext(surface='oneshot')))
    if name == '/help':
        print(command_help(CommandContext(surface='plain'))); return 0
    if name in ('/effort', '/complexity'):
        print(effort_status(arguments=argument)); return 0
    if name == '/autonomy':
        if argument:
            raise LocalCommandError('Выдача или изменение разрешений в одноразовом запуске недоступны; используйте интерактивную сессию.')
        print('Ask · нет активной сессии; grants не загружались и разрешения не изменены.'); return 0
    if name in ('/learn', '/preferences'):
        if (getattr(args, 'managed_namespace', None) or os.environ.get('UNICORE_MANAGED_NAMESPACE')
                or getattr(args, 'office_config', None)):
            raise LocalCommandError('Локальная память управляемой/Office-сессии требует её интерактивного запуска; ничего не изменено.')
        from .learning import LessonStore, Learning
        project = (getattr(args, 'project', None) or Path.cwd()).expanduser().resolve(strict=True)
        if not project.is_dir():
            raise ValueError('Project directory does not exist.')
        from .managed_workspace import scope_for
        if scope_for(project) is not None:
            raise LocalCommandError('Управляемая память требует интерактивного запуска; состояние не изменено.')
        checked_root = None
        if args.command == 'resume-latest':
            raise LocalCommandError('Одноразовая память требует точного ID через resume; resume-latest используйте интерактивно.')
        if args.command == 'resume':
            checked_root = _local_memory_resume_preflight(state_dir, args.session_id)
            if getattr(args, 'project', None) is not None and project != checked_root:
                raise LocalCommandError('Resume must use the original project root; no state changed.')
            project = checked_root
        # Preserve the previously supported local source-session provenance, but
        # never instantiate Agent, provider, tools or Office MCP for this command.
        with SessionStore(state_dir / 'sessions.sqlite3') as store:
            if args.command in ('resume', 'resume-latest'):
                if args.command == 'resume-latest':
                    rows = selected_sessions(store, project, roots_only=True)
                    if not rows: raise ValueError('No session for this project.')
                    sid = rows[0]['id']
                else: sid = args.session_id
                session = store.load(sid)
                if checked_root is not None and Path(session['root']).resolve(strict=True) != checked_root:
                    raise LocalCommandError('Session project changed after read-only preflight; memory not changed.')
                if getattr(args, 'project', None) is None:
                    project = Path(session['root']).resolve(strict=True)
                if session.get('parent_id') is not None or session.get('agent', '').startswith('[unicore] Office '):
                    raise LocalCommandError('Связанная сессия требует её интерактивного запуска; память не изменена.')
                bind_session(state_dir / 'artifacts' / sid, None, resumed=True)
                if Path(session['root']).resolve() != project:
                    raise ValueError('Resume must use the original project root.')
                if hasattr(args, 'config'):
                    check_resume_profile(ModelProfile(**session['profile']), configured(config_path))
            else:
                profile = configured(config_path)
                sid = store.create(project, asdict(profile))
            with LessonStore(state_dir / 'lessons.sqlite3') as lessons:
                print(display(Learning(lessons, project, sid, store).command(parsed.text)))
        return 0
    raise LocalCommandError(name + ' требует интерактивной сессии; команда не отправлена модели и состояние не изменено.')


def run_session(args, config_path, state_dir, *, initial_profile=None):
    """Own newly prepared navigation until all origin resources exit successfully."""
    args._prepared_navigation = None
    transferred = None
    try:
        result = _run_session(args, config_path, state_dir, initial_profile=initial_profile)
        candidate = getattr(args, '_prepared_navigation', None)
        if isinstance(result, dict) and result.get('navigation') is candidate:
            transferred = candidate
        return result
    finally:
        candidate = getattr(args, '_prepared_navigation', None)
        args._prepared_navigation = None
        if candidate is not None and candidate is not transferred:
            candidate.close()


def _decide_multi(args, office, profile, terminal):
    """Whether office/ultra executors are offered in this session (window size, Git on Windows); may reset args.mode."""
    multi_available = args.ultra or office is not None or getattr(args, "model_source", None) == "general"
    if (multi_available and office is None and getattr(profile, "context_window", 0) < 32768
            and getattr(args, "command", None) == "chat"):
        # Executors and their workflow note do not fit a small window (8–24k): the first request would
        multi_available = False
        if args.mode in ("multi", "ultra"):
            args.mode = None
        terminal.notice("Окно модели меньше 32k: Workflow и Pro выключены, работает один агент.") if hasattr(terminal, "notice") else None
    # Windows: office and ultra run too; the snapshot and integration code takes path-based fallbacks there
    # (no directory descriptors), see working_snapshot.py and ultra.py. Executors need Git for Windows.
    if multi_available and office is None and platform_compat.IS_WINDOWS and shutil.which("git") is None:
        multi_available = False
        if args.mode in ("multi", "ultra"):
            args.mode = None
        args._platform_notice = ("Windows: для Workflow и Pro нужен Git for Windows (winget install Git.Git), "
                                 "после установки перезапустите [unicore]. Пока работает один агент.")
    return multi_available


def _attach_memory_and_extras(*, args, terminal, tools, resources, state_dir, config_path, project, session_id, store,
                               profile, layout, office, contract, cancel, provider_factory, provider_slots):
    """Learning, agent memory, MCP, self-review, session search, web/background tools: plain local sessions get
    all of them; managed/Office scopes keep their own containment. Returns (learning, memory)."""
    from .learning import LessonStore, Learning
    lessons = resources.enter_context(LessonStore(state_dir / "lessons.sqlite3"))
    learning = Learning(lessons, project, session_id, store)
    memory = None
    if (layout is None and contract is None and not getattr(args, "no_memory", False)
            and int(getattr(profile, "context_window", 0) or 0) >= 32768):
        # shares the person's memory and skills like any other way of starting (R4.3.45, «end to end совместимость»);
        # a window below 32k tokens cannot spare the block and the three tool schemas.
        from .memory import AgentMemory
        try:
            memory = AgentMemory(state_dir, project)
            memory.register(tools)
        except (OSError, ValueError):
            memory = None
    terminal.memory = memory
    if layout is None and contract is None:
        from .secure_pro import is_on as _secure_pro, register as _secure_tools
        if _secure_pro():
            _secure_tools(tools)          # /secure pro: the computer check tools in every session until switched off
    terminal.mcp = None
    if layout is None and office is None and contract is None and not getattr(args, "no_mcp", False):
        # MCP servers (mcp_client.py): user-level ones start now; project-level ones only after /mcp trust.
        from .mcp_client import MCPManager, user_config_path
        terminal.mcp = MCPManager(user_config_path(config_path), state_dir, project, cancel_event=cancel)
        resources.callback(terminal.mcp.close)
        terminal.mcp.start(tools)
    terminal.review = terminal.session_index = None
    # /bench and /self verify (bench_ui.py): plain local sessions only; tasks run in throwaway copies.
    terminal.bench_setup = ({"profile": profile, "provider_factory": provider_factory, "semaphore": provider_slots,
                             "state_dir": state_dir} if layout is None and office is None and contract is None else None)
    if memory is not None:
        # Self-improvement around the memory (self_review.py, session_search.py): same scope rules as memory.
        from .session_search import SessionIndex, fts5_available
        if fts5_available():
            terminal.session_index = SessionIndex(state_dir, project, session_id)
            terminal.session_index.register(tools)
            memory.session_search = True
        if memory.user_model is not None:
            # The inferred model of the person (user_model.py): ask_user_model may synthesize with the same provider.
            from .user_model import make_synthesizer
            memory.user_model.window = int(getattr(profile, "context_window", 0) or 0)
            memory.user_model.synthesizer = make_synthesizer(provider_factory, profile, provider_slots, cancel)
        if not getattr(args, "no_review", False):
            from .self_review import BackgroundReview
            # 3.12: profile.json "models": {"review": "<model>"} — the background review (memory, skills, the user
            # model) on another model of the same endpoint (a stronger one learns better, a faster one costs less).
            review_profile = profile
            try:
                from .model_router import _entry, read_models
                wanted = read_models(config_path).get("review")
                review_profile = (_entry(profile, wanted) if wanted is not None else None) or profile
            except Exception:  # noqa: BLE001 - the main model then
                review_profile = profile
            terminal.review = BackgroundReview(provider_factory=provider_factory, profile=review_profile, semaphore=provider_slots,
                                               state_dir=state_dir, project=project, memory=memory, store=store,
                                               session_id=session_id)
    # Small windows (local models with 8–24k tokens) keep the core tools only: every schema is paid on
    # each request, and the extras below would leave no room for the conversation.
    roomy = getattr(profile, "context_window", 0) >= 32768
    if not roomy:
        tools.hidden_tools = frozenset(('multi_edit',))   # edit_file does the same in several calls
    if roomy:
        from .self_help import register as register_self_help
        register_self_help(tools)   # how [unicore] itself works, read-only
    terminal.jobs = None
    if layout is None and office is None and contract is None and roomy:
        # Web access and background commands: plain local sessions only (web_tools.py, jobs.py).
        from . import jobs as background, web_tools
        web_tools.register(tools, allow_private=getattr(args, "allow_web_private", False) is True)
        terminal.jobs = background.register(tools)
        resources.callback(terminal.jobs.close)
    return learning, memory


def _attach_agent_extras(*, agent, args, terminal, tools, mode_tools, coordinator, state_dir, config_path, project,
                         profile, layout, office, contract, source_binding, multi_available, cancel, headless):
    """Routers (/ultra auto, /route), semantic compaction, Office context and the person's hooks for the new agent."""
    from .ultra_router import UltraRouter
    from .model_router import ModelRouter, read_models
    if layout is None and office is None and contract is None:
        # /ultra auto (ultra_router.py) and /route (model_router.py): plain local sessions only.
        mode_tools.router = UltraRouter(state_dir) if multi_available else None
        if source_binding is None:
            mode_tools.model_router = ModelRouter(profile, read_models(config_path), state_dir)
            if coordinator is not None:
                coordinator.child_profile = mode_tools.model_router.child_profile
    # Semantic compaction for this main session; Office children and machine modes keep the deterministic path.
    from .compact_settings import CompactionSettings
    from .context_summary import Compactor
    from . import runtime_settings
    runtime_settings.load(state_dir)
    agent.compaction = Compactor(CompactionSettings(state_dir=state_dir, profile_path=config_path,
                                                    flag=getattr(args, "compact_at", None)))
    terminal.office_context = OfficeContextController(agent, args, source_binding)
    terminal.hooks = None
    if layout is None and office is None and contract is None:
        # Images of a message and the person's hooks (turn_extras.py, hooks.py): plain local sessions only.
        from .turn_extras import install as install_extras
        from .hooks import install as install_hooks
        install_hooks(agent, tools, terminal, state_dir, project, extras=install_extras(agent),
                      cancel_event=cancel, headless=headless)


def _open_or_create_session(args, store, config_path, contract, navigation, initial_profile):
    """The session this run works in: a resumed one (same project, same profile) or a new one.
    Returns (project, profile, session_id, source_binding)."""
    if args.command == "resume-latest" and navigation is None and hasattr(args, "config"):
        # One store for every way of starting (R4.3.39+): the newest session of the project may have been made on
        # another model (the other [unicore], another pod). «Продолжить» must not stop then (29.11 photo: «Resume
        # at once offers to continue that newest conversation here (one Enter in the preview).
        project = (args.project or Path.cwd()).expanduser().resolve()
        rows = selected_sessions(store, project, roots_only=True)
        if not rows:
            args.command = "chat"                 # nothing to continue in this folder yet: a new session, not an error
        else:
            try:
                check_resume_profile(ModelProfile(**rows[0]["profile"]), configured(config_path))
            except (TypeError, ValueError):
                args.command = "chat"
                args._continue_sid = rows[0]["id"]
    if (args.command == "resume" and navigation is None and contract is None and hasattr(args, "config")
            and getattr(args, "tui", False) and getattr(args, "session_id", None)):
        try:
            row = next((r for r in store.list() if r["id"] == args.session_id), None)
            if row is not None and row["parent_id"] is None:
                check_resume_profile(ModelProfile(**row["profile"]), configured(config_path))
        except (TypeError, ValueError):
            args.command = "chat"
            args._continue_sid = args.session_id
            if getattr(args, "project", None) is None:
                args.project = Path(row["root"])
    if args.command in ("resume", "resume-latest"):
        if args.command == "resume-latest":
            project = (args.project or Path.cwd()).expanduser().resolve()
            rows = selected_sessions(store, project, roots_only=True)
            if not rows:
                raise ValueError("No [unicore] session for this project; start chat or run first.")
            session = store.load(rows[0]["id"])
        else:
            session = store.load(args.session_id)
        project = Path(session["root"]).resolve()
        if args.project and args.project.expanduser().resolve() != project:
            raise ValueError("Resume must use the original project root.")
        profile = ModelProfile(**session["profile"])
        session_id = session["id"]
        if navigation is not None or hasattr(args, "config"):
            current = configured(config_path)
            moved = check_resume_profile(profile, current)
            if moved:
                # Same model, new place or size: the session goes on there (compaction fits a smaller window).
                store.retarget(session_id, asdict(current), moved)
                args._profile_moved, args._profile_before = moved, profile
                profile = current
        from .session_presence import ensure_free
        from .sessions import SessionBusyError
        try:
            ensure_free(store.path.parent, session_id)
        except SessionBusyError:
            raise ValueError("Эта сессия уже открыта в другом окне Unicore. Продолжайте там или закройте то окно и "
                             "повторите.") from None
        source_binding = _typed_source(args, profile, project, contract)
    else:
        project = (args.project or Path.cwd()).expanduser().resolve()
        if not project.is_dir():
            raise ValueError("Project directory does not exist.")
        if initial_profile is not None:
            from .connections import read_profile
            current, status = read_profile(config_path)
            if current != initial_profile:
                raise ValueError("Selected profile changed; no session started.")
            profile = initial_profile
        else:
            profile = configured(config_path)
        # Validate before creating a durable session, without resolving any credentials.
        if args.office_config:
            OfficeConfig(args.office_config, project, **({"managed_contract": contract} if contract else {}))
        if contract is not None:
            contract.validate()
            if profile != contract.profile:
                raise ValueError("Managed Office main profile changed; no session started.")
        source_binding = _typed_source(args, profile, project, contract)
        session_id = store.create(project, asdict(profile),
                                  agent="[unicore] Office " + contract.nonce if contract is not None else "Alpha")
    return project, profile, session_id, source_binding


def _run_session(args, config_path, state_dir, *, initial_profile=None):
    layout = _validate_managed_active(args, (args.project or Path.cwd()).resolve(), state_dir)
    contract = getattr(args, "_managed_office_contract", None)
    if getattr(args, "managed_office_fresh", False) or getattr(args, "managed_office_resume", False):
        _managed_profile_check(args, config_path)
        contract = args._managed_office_contract
    verification_spec = _load_verification(args, (args.project or Path.cwd()).resolve(), managed=layout is not None)
    cancel = threading.Event()
    headless = getattr(args, "_headless", None)
    terminal = headless.terminal(cancel, state_dir) if headless is not None else Terminal(cancel, state_dir)
    terminal.ui.managed_copy = layout is not None
    terminal.ui.managed_office = contract is not None
    navigation = getattr(args, '_navigation_setup', None)
    if navigation is not None:
        from .navigation import PreparedNavigation
        if (type(navigation) is not PreparedNavigation or navigation.action != 'resume'
                or args.command != 'resume' or args.session_id != navigation.selection.session_id
                or str(args.project) != navigation.project or layout is not None or args.office_config):
            raise ValueError('Invalid selected-session setup')
        selected_store = SessionStore.open_existing(state_dir / 'sessions.sqlite3', selection_proof=navigation.proof)
    else:
        selected_store = SessionStore(state_dir / "sessions.sqlite3", **({"private_files": True} if layout is not None else {}))
    with selected_store as store, ExitStack() as resources:
        project, profile, session_id, source_binding = _open_or_create_session(
            args, store, config_path, contract, navigation, initial_profile)
        resume_authorization = None
        if getattr(args, "managed_office_resume", False):
            from .managed_office import validate_managed_office_resume
            resume_authorization = validate_managed_office_resume(store, session_id, contract,
                verification_identity=verification_spec.identity() if verification_spec is not None else None,
                source_identity=args._managed_office_resume_selection.source_identity)
        if layout is not None:
            _validate_managed_active(args, project, state_dir)
            from .managed_workspace import bind_managed_session
            bind_managed_session(store, session_id, layout, resumed=args.command in ("resume", "resume-latest"))
        _validate_managed_active(args, project, state_dir)
        if contract is not None and not getattr(args, "managed_office_resume", False):
            from .managed_office import claim_managed_office
            contract = claim_managed_office(store, session_id, contract)
            args._managed_office_contract = contract
            if source_binding is not None:
                source_binding = source_binding.with_office_contract(contract)
        _bind_verification(store, session_id, verification_spec, resumed=args.command in ("resume", "resume-latest"))
        office = OfficeConfig(args.office_config, project, **({"managed_contract": contract} if contract else {})) if args.office_config else None
        artifacts = state_dir / "artifacts" / session_id
        bind_session(artifacts, office, resumed=args.command in ("resume", "resume-latest"))
        artifacts.mkdir(mode=0o700, parents=True, exist_ok=True)
        approve_effect = _office_approval(terminal.approve, contract)
        tools = ToolExecutor(project, allow_write=args.allow_write, allow_command=args.allow_command,
                             approve=approve_effect, artifacts=artifacts, cancel_event=cancel,
                             allow_web=getattr(args, "allow_web", False) is True)
        from .permission_rules import for_project as rules_for
        tools.permission_rules = rules_for(state_dir, project)   # allow / ask / deny by pattern (/rules)
        from .live_steps import LiveTail
        tools.live_output = LiveTail()          # the running command's output under its step
        tools.ask_person = getattr(terminal, 'ask_questions', None)   # ask_user: the person at this window (questions.py)
        terminal.permission_rules = tools.permission_rules
        if tools._managed_layout is None:
            from .diagnostics import for_project
            tools.diagnostics = for_project(project)   # write/edit results carry syntax/type/import diagnostics
            from .snapshots import for_project as snapshots_for
            tools.snapshots = snapshots_for(state_dir, project)   # project backup before each task's first change
        multi_available = _decide_multi(args, office, profile, terminal)
        mode_tools = ModeTools(tools, available=multi_available)
        if args.mode is not None and args.mode != "auto":
            mode_tools.set_mode(args.mode)
        from .execution_policy import ExecutionPolicy
        from .connections import profile_fingerprint
        source_identity = {"schema_version": 1, "origin": "legacy_unclassified",
                           "protocol": "chat_completions_compatible", "profile_sha256": profile_fingerprint(profile),
                           "office_binding": office.binding if office else None}
        if source_binding is not None:
            source_identity = source_binding.identity()
        elif getattr(args, "model_source", None) == "general":
            source_identity["origin"] = "general"
        def validate_policy_source():
            if navigation is not None:
                check_resume_profile(profile, configured(config_path))
            if getattr(args, "model_source", None) == "general":
                from .connections import read_profile
                current_profile, _ = read_profile(config_path)
                if current_profile != profile:
                    raise ValueError("General profile changed; no retarget or fallback.")
            if source_binding is not None:
                source_binding.validate_current()
            _validate_managed_active(args, project, state_dir)
            if contract is not None:
                contract.validate()
            if office is not None:
                office.helper_profiles()
        def validate_policy_mode(mode):
            if mode == "multi" and source_binding is not None:
                source_binding.validate_office_current()
        if navigation is not None:
            navigation.proof.validate(store)
            navigation.release_guard()
        policy = ExecutionPolicy(store, session_id, mode_tools, source_identity=source_identity,
                                 validate_source=validate_policy_source,
                                 resumed=args.command in ("resume", "resume-latest"), explicit_mode=args.mode,
                                 default_auto=getattr(args, "model_source", None) is not None,
                                 # Full-screen sessions with executors: the agent decides per task (ultra_workflow.py).
                                 default_ultra=bool(getattr(args, "tui", False) and getattr(args, "prompt", None) is None
                                                    and args.command != "run"),
                                 validate_mode_source=validate_policy_mode,
                                 **({'setup_proof': navigation.proof} if navigation is not None else {}))
        mode_tools.policy = policy
        policy.register(tools)
        terminal.ui.execution_policy = policy
        terminal.ui.model_source_label = "Host · published metadata" if source_binding is not None else "General · compatible" if getattr(args, "model_source", None) == "general" else "Legacy · unclassified"
        terminal.ui.mode = mode_tools.mode
        terminal.ui.multi_available = mode_tools.available
        terminal.ui.bind_office_progress(artifacts / 'ultra' / 'ultra' / session_id, store, session_id,
                                         resumed=args.command in ('resume', 'resume-latest'))
        if getattr(args, "managed_office_fresh", False):
            from .managed_office import seal_managed_office_resume
            seal_managed_office_resume(store, session_id, contract,
                verification_identity=verification_spec.identity() if verification_spec is not None else None,
                source_identity=source_identity)
        provider_factory = source_binding.provider_factory if source_binding is not None else (contract.provider_factory if contract is not None else ChatCompletionsProvider)
        provider_slots = threading.BoundedSemaphore(profile.slots)
        if layout is None and contract is None and source_binding is None and profile.api_key_env:
            # A key set up in /models lives in the OS key store; only its own variable is loaded (keystore.py).
            from .keystore import load_into_env
            load_into_env(profile.api_key_env)
        provider = provider_factory(profile, cancel_event=cancel, semaphore=provider_slots)
        try:
            provider.follow_settings = True      # /settings: max_output and timeout of the conversation
        except AttributeError:
            pass
        if office is not None:
            bridge = resources.enter_context(OfficeBridge(office.value["mcp"], project, cancel, **({"source_binding": source_binding} if source_binding is not None else {}), **({"managed_contract": contract} if contract else {})))
            bridge.register(tools)
        coordinator = None
        if multi_available:
            from .ultra import UltraCoordinator
            coordinator = UltraCoordinator(project, profile, store, session_id, allow_write=args.allow_write,
                             allow_command=args.allow_command, approve=approve_effect,
                             artifacts=artifacts / "ultra", cancel_event=cancel,
                             max_agents=args.max_agents, on_event=terminal.event,
                             turn_budget=_turn_budget(args),
                             verification_spec=verification_spec,
                             **({"provider_factory": provider_factory} if contract else {}),
                             helper_profiles=office.helper_profiles if office else None,
                             office_binding=office.binding if office else None,
                             initial_helper_profiles={route: ModelProfile(**data) for route, data in office.value["helpers"].items()} if office else None)
            coordinator.snapshots = getattr(tools, 'snapshots', None)    # /backup before an integration
            coordinator.ask_person = tools.ask_person                    # helpers ask the person too (ask_user)
            coordinator.permission_rules = getattr(tools, 'permission_rules', None)   # deny/ask also for executors
            if office is None and contract is None and layout is None:
                # Claude Code in a terminal as an office executor (claude_terminal.py): off until the person enables it.
                from .claude_terminal import ClaudeOffice
                coordinator.terminal_executors = ClaudeOffice(
                    getattr(args, "office_claude_path", None), enabled=getattr(args, "office_claude", False),
                    mode_source=lambda: getattr(getattr(tools, "permission_gate", None), "mode", None))
                terminal.office_command = coordinator.terminal_executors.command
                if getattr(args, "office_claude", False) and not coordinator.terminal_executors.enabled:
                    print("Claude Code в Workflow не включён: " + str(coordinator.terminal_executors.problem), file=sys.stderr)
            coordinator.register(tools)
        if getattr(args, "office_claude", False) and coordinator is None:
            print("--office-claude работает только вместе с --ultra; Claude Code в Workflow не включён.", file=sys.stderr)
        learning, memory = _attach_memory_and_extras(
            args=args, terminal=terminal, tools=tools, resources=resources, state_dir=state_dir, config_path=config_path,
            project=project, session_id=session_id, store=store, profile=profile, layout=layout, office=office,
            contract=contract, cancel=cancel, provider_factory=provider_factory, provider_slots=provider_slots)
        agent = Agent(provider, mode_tools, store, session_id, max_turns=args.max_turns,
                       cancel_event=cancel, on_event=terminal.event, learning=learning, memory=memory,
                       **({"resume_guard": resume_authorization.guard} if resume_authorization is not None else {}))
        _attach_agent_extras(
            agent=agent, args=args, terminal=terminal, tools=tools, mode_tools=mode_tools, coordinator=coordinator,
            state_dir=state_dir, config_path=config_path, project=project, profile=profile, layout=layout, office=office,
            contract=contract, source_binding=source_binding, multi_available=multi_available, cancel=cancel, headless=headless)
        if headless is not None:
            headless.bind(agent, tools, store, session_id, profile, config_path)
        from .goal_run import GoalRunController
        def goal_start_guard():
            if (layout is not None or office is not None or source_binding is not None
                    or getattr(args, '_pending_import', None) is not None or terminal.office_context.pending is not None
                    or (terminal.tui is not None and terminal.tui.pending_import is not None)):
                raise ValueError('Ограниченный запуск недоступен для этого scope или ожидающего импорта.')
        terminal.goal_run = GoalRunController(agent, mode_tools, verification_spec, start_guard=goal_start_guard)
        attempt = getattr(args, '_navigation_attempt', None)
        if attempt is not None:
            attempt.activated = True
            args._navigation_attempt = None
        if navigation is not None:
            args._navigation_setup = None

        def prepare_navigation(action, selection, draft):
            if getattr(args, '_prepared_navigation', None) is not None:
                raise ValueError('A navigation request is already prepared')
            from .navigation import PreparedNavigation
            from .session_catalog import selection_setup_guard
            from .connections import managed_profile
            # the project, the state folder and the model stay the same; only a session of another model is refused.
            if (layout is not None or office is not None or source_binding is not None
                    or getattr(args, 'office_config', None) or getattr(args, '_pending_import', None) is not None
                    or terminal.office_context.pending is not None or type(draft) is not str):
                raise ValueError('Navigation scope is unavailable')
            with store.lease(session_id):
                current = store.load(session_id)
                if current['status'] not in ('pending', 'completed') or agent.action_recovery_view().get('blocked'):
                    raise ValueError('Current session requires recovery or has a live owner')
                check_resume_profile(profile, configured(config_path))
                validate_policy_source()
            if action == 'new':
                request = PreparedNavigation('new', project=project, origin_session=session_id, draft=draft, profile=profile)
                args._prepared_navigation = request
                return request
            if action != 'resume' or selection.session_id == session_id:
                raise ValueError('Invalid selected session')
            from .session_presence import ensure_free
            ensure_free(state_dir, selection.session_id)     # open in another window: say so, do not take it over
            guard = selection_setup_guard(state_dir, selection, project=project)
            proof = guard.__enter__()
            try:
                with SessionStore.open_existing(state_dir / 'sessions.sqlite3', selection_proof=proof) as target:
                    row = target.load(selection.session_id)
                    if row['root'] != str(project) or row['parent_id'] is not None or row['agent'] != 'Alpha':
                        raise ValueError('Selected session scope changed')
                    saved = ModelProfile(**row['profile'])
                    prior = target._db.execute("SELECT payload FROM v2_events WHERE session_id=? AND kind='execution.policy' ORDER BY seq DESC LIMIT 1",(row['id'],)).fetchone()
                    prior_source = json.loads(prior[0]).get('source') if prior is not None else None
                    # A session made with another model (or the same model chosen another way) opens with ITS
                    # model: its history is never sent to a different one by surprise. Same rule as before,
                    # but instead of a refusal the run switches to the session's own saved profile.
                    own = None
                    try:
                        moved = check_resume_profile(saved, profile)
                        same = (prior_source == source_identity if not moved
                                else _source_without_profile(prior_source) == _source_without_profile(source_identity))
                    except ValueError:
                        same = False
                    if not same:
                        if managed_profile(config_path):
                            raise ValueError('Selected session was made with another HOST model')
                        own = _own_profile_for(saved, prior_source)
                    _bind_verification(target, row['id'], verification_spec, resumed=True)
                    bind_session(state_dir / 'artifacts' / row['id'], None, resumed=True)
                    if prior is None and own is None:
                        raise ValueError('Selected session source differs')
                    proof.validate(target)
                request = PreparedNavigation('resume', project=project, origin_session=session_id, draft=draft,
                                          profile=saved if own is not None else profile, selection=selection, guard=guard, proof=proof)
                if own is not None:
                    request.config_path, request.model_source = own
                args._prepared_navigation = request
                return request
            except BaseException:
                guard.__exit__(*sys.exc_info())
                raise
        terminal.prepare_navigation = prepare_navigation
        terminal.ui.autonomy_status = lambda: autonomy_status(agent, allow_write=args.allow_write, allow_command=args.allow_command)
        terminal.autonomy_command = lambda text: autonomy_command(
            agent, text, allow_grant=True,
            legacy_permissions=tuple(name for enabled, name in ((args.allow_write, '--allow-write'), (args.allow_command, '--allow-command')) if enabled))
        from .terminal_ui import screen
        from importlib.util import find_spec
        serving = getattr(args, "serve", None) is not None and getattr(args, "prompt", None) is None and args.command != "run"
        fullscreen = serving or (args.tui and getattr(args, "prompt", None) is None and args.command != "run"
                      and sys.stdin.isatty() and screen(sys.stdout) and screen(sys.stderr)
                      and find_spec("prompt_toolkit") is not None)
        if not fullscreen and args.tui and getattr(args, "prompt", None) is None and args.command != "run":
            why = fullscreen_blocker()
            if why:
                print("Полноэкранный интерфейс выключен: " + why, file=sys.stderr)
        if not fullscreen:
            terminal.ui.header(profile, project, session_id,
                               resumed=args.command in ("resume", "resume-latest"),
                               allow_write=args.allow_write, allow_command=args.allow_command)
            if getattr(args, "_platform_notice", None) and (headless is None or headless.verbose):
                print(args._platform_notice, file=sys.stderr)
        if args.allow_command and not fullscreen and (headless is None or headless.verbose):
            print("Local commands enabled; project cwd is not an OS sandbox.", file=sys.stderr)
        terminal.permissions = None
        if fullscreen and layout is None and contract is None:
            install_permission_ladder(terminal, tools, agent, args, coordinator)

        def source_summary():
            lines = [terminal.ui.model_source_label + " · " + display(profile.model),
                     "Источник и Single/Multi независимы. Настроен ≠ доступен; качество не проверено.",
                     "OpenAI и свои серверы: окно /models (F4) в полноэкранном режиме; Anthropic API не подключён."]
            if source_binding is not None:
                view = source_binding.public_view()
                lines += ["Published model: " + display(str(view.get("published_model") or "unknown")),
                          "License metadata: " + display(str(view.get("license_label") or "unknown")),
                          "Загруженные удалённые веса не аттестованы."]
            lines.append("Другой источник: новая явная сессия; /models general PATH в --tui или новый запуск с --model-source.")
            return "\n".join(lines)

        terminal.ui._command_context = lambda: CommandContext(surface='plain', session=True,
            managed=getattr(args, '_managed_layout', None) is not None,
            goal_available=callable(getattr(agent, 'goal_command', None)))

        def turn(prompt):
            if prompt.strip().split(maxsplit=1)[0:1] == ['/import-office']:
                print('/import-office требует отдельного интерактивного просмотра и подтверждения. Запрос модели не отправлен.')
                return
            if is_autonomy_command(prompt):
                print(display(autonomy_command(agent, prompt, allow_grant=False,
                                              legacy_permissions=tuple(name for enabled, name in ((args.allow_write, '--allow-write'), (args.allow_command, '--allow-command')) if enabled))))
                return
            if prompt.strip().split(maxsplit=1)[0:1] == ['/models']:
                print(source_summary())
                return
            if prompt.strip().split(maxsplit=1)[0:1] == ['/mode']:
                requested = prompt.strip()[len('/mode'):].strip()
                if requested:
                    mode_tools.set_mode(requested)
                    terminal.ui.mode = mode_tools.mode
                print(terminal.ui.status_line())
                return
            # Local memory controls must never become model prompts, including
            # one-shot run/resume/stdin entrypoints (not only interactive chat).
            if is_learning_command(prompt):
                print(display(agent.learning_command(prompt)))
                return
            if prompt.strip().split(maxsplit=1)[0:1] == ['/mcp']:
                mcp, rest = getattr(terminal, 'mcp', None), prompt.strip()[len('/mcp'):].strip()
                if mcp is None:
                    print('MCP выключен в этом запуске (Office, управляемая копия или --no-mcp).')
                elif rest and not sys.stdin.isatty():
                    print('/mcp с аргументами меняет доверие и разрешения: только из интерактивного терминала.')
                else:
                    print(display(mcp.command(rest)))
                return
            if prompt.strip().split(maxsplit=1)[0:1] == ['/recover']:
                print('/recover: журнал текущей сессии доступен в --tui. Команда не отправлена модели.')
                return
            if is_local_command(prompt):
                raise LocalCommandError('Локальная команда не поддерживается в этом режиме; ничего не отправлено модели.')
            if not prompt.strip():
                raise ValueError("Prompt must not be empty.")
            if len(prompt) > 65536:
                raise ValueError("Prompt exceeds 65536 characters.")
            pending = getattr(args, "_pending_import", None)
            if pending is not None:
                combined = pending.as_message()["content"] + "\n\nNEXT EXPLICIT USER TASK (takes precedence over archive):\n" + prompt
                if len(combined) > 65536:
                    raise ValueError("Imported context and task exceed 65536 characters; no request sent.")
                prompt = combined
                args._pending_import = None
            terminal.streamed = False
            if headless is None:
                print(terminal.ui.label("[unicore]> ", stream=sys.stdout), end="", flush=True)
            try:
                from .execution_policy import run_agent_turn
                work = lambda task: terminal.office_context.run(task, lambda text: run_agent_turn(agent, mode_tools, text, cancel))
                result, policy_notice = headless.run_turn(prompt, work) if headless is not None else work(prompt)
                terminal.ui.mode = mode_tools.mode
                if policy_notice:
                    print("\n" + display(policy_notice), file=sys.stderr)
            except (RecoveryRequired, PolicyStartError) as exc:
                if getattr(exc, 'prompt_not_persisted', False) is True:
                    args._pending_import = pending
                raise
            finally:
                terminal.ui.footer()
            if headless is not None:
                return      # headless.py printed the answer (or keeps it for --json)
            if not terminal.streamed:
                print(display(result), end="")
            print()

        def stop(signum, frame):
            # Set the shared flag before unwinding any executor that joins children.
            cancel.set()
            raise KeyboardInterrupt()

        owns_signals = threading.current_thread() is threading.main_thread()
        previous_sigint = signal.getsignal(signal.SIGINT) if owns_signals else None
        if owns_signals:
            signal.signal(signal.SIGINT, stop)
        try:
            prompt = getattr(args, "prompt", None)
            if prompt == "-":
                prompt = sys.stdin.read(65537)
            if prompt is not None:
                turn(prompt)
                return 0
            if args.command == "run":
                if not sys.stdin.isatty():
                    turn(sys.stdin.read(65537))
                    return 0
                raise ValueError("Provide a task: unicore run 'your task', or use unicore chat.")
            if not sys.stdin.isatty() and not serving:
                raise ValueError("Interactive chat needs a terminal; use run or resume ID 'prompt'.")
            if args.tui or serving:
                from .terminal_ui import screen
                if serving or (screen(sys.stdout) and screen(sys.stderr)):
                    try:
                        from .tui import FullScreenTerminal
                        import prompt_toolkit
                        if serving:           # unicore pro: the same interface, drawn into the app window
                            from .web_tui import WebTUI as FullScreenTerminal
                    except ImportError:
                        print("Full-screen UI unavailable; using plain chat.", file=sys.stderr)
                    else:
                        if contract is not None:
                            from .office_drafts import issue_office_draft_binding
                            try:
                                terminal.office_draft_binding = issue_office_draft_binding(store, session_id, str(project), contract)
                            except (ValueError, OSError, sqlite3.Error):
                                terminal.office_draft_binding = None  # Explicit RAM-only notice is displayed by TUI.
                        terminal.thoughts = None
                        if (not getattr(args, "no_thoughts", False) and layout is None and office is None
                                and contract is None and source_binding is None):
                            # «Мысли»: plain full-screen sessions only (not Office, managed copies or headless runs).
                            from .thoughts import create_controller
                            try:
                                terminal.thoughts = create_controller(store, session_id, state_dir, project, profile, provider_factory,
                                                                      getattr(provider, "semaphore", None),
                                                                      interval=getattr(args, "thoughts_interval", None),
                                                                      persist=not getattr(args, "no_memory", False))
                            except Exception:  # noqa: BLE001 - the feature is optional; the session starts without it
                                terminal.thoughts = None
                        try:
                            from .btw import SideQuestion
                            terminal.btw = SideQuestion(store, session_id, profile, provider_factory,
                                                        getattr(provider, "semaphore", None))
                            terminal.btw.last_request = lambda agent=agent: getattr(agent, 'last_request', None)
                        except Exception:  # noqa: BLE001 - optional
                            terminal.btw = None
                        terminal.tui = FullScreenTerminal(agent, terminal, mode_tools, args,
                            model=profile.model, project=str(project), session_id=session_id, config_path=config_path, routing_adapter=coordinator,
                            connection_info={"source": ("Host · bound catalog" if source_binding is not None else "General · Chat Completions compatible" if getattr(args, "model_source", None) == "general" else "Legacy · origin unclassified"),
                                             "helpers": list(office.value["helpers"]) if office else [],
                                             "binding_view": source_binding.public_view() if source_binding is not None else None})
                        if getattr(args, "_platform_notice", None):
                            terminal.tui.notice(args._platform_notice)
                        if getattr(args, "_profile_moved", None):
                            terminal.tui.notice(moved_notice(args._profile_moved, profile, getattr(args, "_profile_before", None)))
                        if args.command in ("resume", "resume-latest"):
                            try:     # the earlier conversation on screen, as it was (display only)
                                from .history_replay import replay
                                replay(terminal.tui, store.load(session_id)["messages"], session_id)
                            except Exception:  # noqa: BLE001 - a display aid must not block the session
                                pass
                        if layout is None:     # the copy of the day of sessions, memory and settings (state_backup.py)
                            import threading as _threading
                            from .state_backup import daily as _daily_backup
                            _threading.Thread(target=_daily_backup, args=(state_dir,), name='unicore-state-backup', daemon=True).start()
                        from .session_presence import Presence
                        presence = Presence()
                        presence.hold(state_dir, session_id)      # one session — one window (session_presence.py)
                        try:
                            result = terminal.tui.run()
                            if isinstance(result, dict) and "project" in result:
                                result["session_profile"] = profile
                                result["origin_project"] = str(project)
                            elif not isinstance(result, dict):
                                from .host_office import ask_on_exit
                                ask_on_exit()
                                from .llama_server import close_all
                                close_all()            # your own llama-server: stopped when its setting says so
                            return result
                        finally:
                            presence.release()
                            terminal.tui = None
                else:
                    print("Full-screen UI disabled by terminal settings; using plain chat.", file=sys.stderr)
            terminal.ui.help()
            while True:
                try:
                    prompt = terminal.ui.read_prompt()
                except EOFError:
                    return 0
                if prompt.strip() in ("/quit", "/exit"):
                    return 0
                command = prompt.strip()
                try:
                    parsed = parse_local_command(command)
                    if parsed is not None:
                        context = CommandContext(surface='plain', session=True,
                            managed=getattr(args, '_managed_layout', None) is not None,
                            goal_available=callable(getattr(agent, 'goal_command', None)))
                        reason = parsed.spec.unavailable(context, parsed.arguments)
                        if reason:
                            print(reason); continue
                        command = command if parsed.spec.name in ('/learn', '/preferences') else parsed.text
                        if parsed.spec.name == '/clear':
                            clear_plain_viewport(agent); continue
                        if parsed.spec.name in ('/effort', '/complexity'):
                            print(effort_status(profile.model, parsed.arguments)); continue
                        if parsed.spec.name == '/goal':
                            print(display(agent.goal_command(command))); continue
                        if parsed.spec.name in ('/compact', '/autocompact'):
                            from .compact_ui import autocompact_arguments, plain_compact
                            text = plain_compact(agent, parsed.arguments if parsed.spec.name == '/compact' else autocompact_arguments(parsed.arguments))
                            if text: print(display(text))
                            continue
                except (LocalCommandError, ValueError, OSError, sqlite3.Error, SessionStoreError) as exc:
                    print(display(str(exc)), file=sys.stderr); continue
                if command.split(maxsplit=1)[0:1] == ['/import-office']:
                    try:
                        if command == '/import-office':
                            print(terminal.office_context.status())
                        elif command == '/import-office clear':
                            print(terminal.office_context.clear())
                        else:
                            preview = terminal.office_context.preview(command)
                            print(terminal.office_context.disclosure(preview))
                            print('\n--- Полный контекст ---\n' + preview.preview.text + '\n--- Конец контекста ---')
                            answer = input('Добавить к следующей явной задаче? Введите да; Enter — отмена: ')
                            if answer.strip() == 'да':
                                print(terminal.office_context.confirm(preview))
                            else:
                                print('Импорт отменён; модель не вызвана.')
                    except (ValueError, OSError, sqlite3.Error, EOFError) as exc:
                        print(display(str(exc) or 'Импорт отменён.'), file=sys.stderr)
                    continue
                if is_autonomy_command(command):
                    try:
                        print(display(terminal.autonomy_command(command)))
                    except (ValueError, OSError, sqlite3.Error) as exc:
                        print(display(str(exc)), file=sys.stderr)
                    continue
                if is_learning_command(command):
                    print(learning_reply(agent, command))
                    continue
                if command.split(maxsplit=1)[0:1] == ['/recover']:
                    print('/recover: журнал текущей сессии и локальный просмотр дочерних diff доступны в --tui; автоматического повтора нет. Ничего не отправлено модели.')
                    continue
                if command.split(maxsplit=1)[0:1] == ['/routes']:
                    if command != '/routes':
                        print('/routes не принимает аргументы; ограничение задаётся через подтверждение в --tui.')
                        continue
                    print('Main: ' + display(profile.model))
                    print('Снимок конфигурации; доступность, качество и стоимость не проверены.')
                    if coordinator is None:
                        print('Helper-маршруты недоступны в этом запуске.')
                    else:
                        view = coordinator.routing_view()
                        print('Ограничение helper: ' + display(str(view.get('preferred_helper_route') or 'нет')))
                        for row in view['routes']:
                            print(display(str(row.get('route') or row['requested_model'])) + ' · configured, не проверен')
                        print('Office alias не подтверждает физическую модель. Управление ограничением: /routes в --tui; только текущий запуск.')
                    continue
                if command == "/help":
                    terminal.ui.help()
                    continue
                if command.split(maxsplit=1)[0:1] in (["/office"], ["/workflow"]):
                    handler = getattr(terminal, "office_command", None)
                    print(handler(command) if callable(handler) else "Исполнители Workflow недоступны в этом запуске: нужен --ultra.")
                    continue
                if command == "/workspace":
                    print(MANAGED_NOTICE if getattr(args, "_managed_layout", None) else "workspace create SOURCE FRESH_DEST · workspace open NAMESPACE")
                    continue
                if getattr(args, "_managed_layout", None) and command.split(maxsplit=1)[0:1] in (["/projects"], ["/claude"], ["/host"]):
                    print("Managed Python copy: project is fixed; external host/native launch unavailable.")
                    continue
                if command == "/mode" or command.startswith("/mode "):
                    name = command[len("/mode"):].strip()
                    if not name:
                        terminal.ui.footer()
                        print("/mode single · /mode workflow (требует --ultra или Office) · /mode auto (следующая задача) · /mode pro (агент сам решает)")
                        continue
                    try:
                        mode_tools.set_mode(name)
                    except ValueError as exc:
                        print(display(str(exc)), file=sys.stderr)
                    else:
                        args.mode = name
                        terminal.ui.mode = mode_tools.mode
                        terminal.ui.redraw()
                    continue
                if command == "/status":
                    terminal.ui.redraw()
                    continue
                if command == "/theme" or command.startswith("/theme "):
                    name = command[len("/theme"):].strip()
                    if not name:
                        terminal.ui.theme_menu()
                        try:
                            name = input(f"Тема (1–{len(THEMES)} или имя): ").strip()
                        except EOFError:
                            return 0
                        if not name:
                            continue
                        if name.isdigit() and 1 <= int(name) <= len(THEMES):
                            name = list(THEMES)[int(name) - 1]
                    try:
                        terminal.ui.set_theme(name)
                    except (ValueError, OSError) as exc:
                        print(display(str(exc)), file=sys.stderr)
                    else:
                        terminal.ui.redraw()
                    continue
                if command:
                    try:
                        turn(command if parsed is not None else prompt)
                    except TurnLimitError:
                        from .tool_labels import TURN_LIMIT_NOTICE
                        print(TURN_LIMIT_NOTICE.format(args.max_turns).replace('Enter — ', 'Напишите '), file=sys.stderr)
        except KeyboardInterrupt:
            cancel.set()
            print("\n[unicore] stopped. " + display(resume_hint(args, session_id, config_path, state_dir, project)), file=sys.stderr)
            return 130
        finally:
            if owns_signals:
                signal.signal(signal.SIGINT, previous_sigint)
            if getattr(tools, "diagnostics", None) is not None:
                tools.diagnostics.close()               # language servers end with the session


def run_welcome(args, config_path, state_dir):
    """Disconnected shell: no placeholder profile, provider, session or network."""
    from .connections import inventory, inventory_lines, read_profile, host_info
    from .terminal_ui import colored
    summary = inventory_lines(inventory(config_path, getattr(args, "project", None)))
    serving = getattr(args, "serve", None) is not None
    if not sys.stdin.isatty() and not serving:
        print("[unicore] · модель не подключена")
        print(summary)
        return 0
    terminal = Terminal(state_dir=state_dir)
    terminal.ui.managed_copy = getattr(args, "_managed_layout", None) is not None
    terminal.ui.phase = "Не подключён"
    terminal.ui.mode = "single"
    modes = ModeTools(None, available=False)
    from .terminal_ui import screen
    if serving or (screen(sys.stdout) and screen(sys.stderr) and (not getattr(args, "_managed_layout", None) or getattr(args, "tui", False))):
        try:
            import prompt_toolkit
            from .tui import FullScreenTerminal
            if serving:
                from .web_tui import WebTUI as FullScreenTerminal
        except ImportError:
            pass
        else:
            shell = FullScreenTerminal(None, terminal, modes, args, model="модель не подключена",
                                       project=str((getattr(args, "project", None) or Path.cwd()).expanduser().resolve()),
                                       session_id="", config_path=config_path)
            shell.notice(summary)
            if getattr(args, '_navigation_failure_notice', None):
                shell.notice(args._navigation_failure_notice)
                args._navigation_failure_notice = None
            if getattr(args, '_handoff_notice', None):
                shell.notice(args._handoff_notice)
                args._handoff_notice = None
            terminal.tui = shell
            result = shell.run()
            if isinstance(result, dict) and "host_handoff" in result:
                return result
            if isinstance(result, dict) and "profile" in result:
                profile_path = Path(result["profile"])
                profile, status = read_profile(profile_path)
                if profile is None or profile != result.get("selected_profile"):
                    raise ValueError("Selected profile changed or is invalid; no session started.")
                return {"profile": profile_path, "selected_profile": profile, "model_source": result.get("model_source"),
                        "project": str((getattr(args, "project", None) or Path.cwd()).expanduser().resolve())}
            return 0
    print("[unicore] · модель не подключена. Полноэкранный режим недоступен в настройках терминала.")
    print(summary)
    print("/models [PATH] · /host · /quit. Выбор профиля: [unicore] chat --config PATH --tui")
    while True:
        try:
            value = input("[unicore]> ").strip()
        except EOFError:
            return 0
        try:
            local = parse_local_command(value)
        except LocalCommandError as exc:
            print(str(exc))
            continue
        if local is not None:
            value = local.text
            if value == '/draft':
                print(local.spec.unavailable(CommandContext(surface='plain')))
                continue
            if value in ('/rename','/editor','/diff','/drafts'):
                print(local.spec.unavailable(CommandContext(surface='plain')))
                continue
            if value == '/export':
                print(local.spec.unavailable(CommandContext(surface='plain')))
                continue
            if value == '/context':
                print(local.spec.unavailable(CommandContext(surface='plain')))
                continue
            if value == '/stop':
                print(local.spec.unavailable(CommandContext(surface='plain')))
                continue
            if value == '/help':
                print(command_help(CommandContext(surface='plain')))
                continue
            if local.spec.name in ('/effort', '/complexity'):
                try:
                    print(effort_status(arguments=local.arguments))
                except LocalCommandError as exc:
                    print(str(exc))
                continue
            if value == '/clear':
                clear_plain_viewport()
                continue
            if value == '/status':
                print('[unicore] · модель не подключена · сессия не создана')
                continue
        if is_autonomy_command(value):
            print("Автономность недоступна без активной Python-сессии. Начните chat; модель не вызывалась.")
            continue
        if value in ("/quit", "/exit"):
            return 0
        if value == "/workspace":
            print(MANAGED_NOTICE if getattr(args, "_managed_layout", None) else "workspace create SOURCE FRESH_DEST · workspace open NAMESPACE")
            continue
        if is_learning_command(value):
            print(learning_reply(None, value))
        elif value == "/host":
            print(host_info())
        elif value == "/models" or value.startswith("/models "):
            requested = value[len("/models"):].strip()
            print(inventory_lines(inventory(requested or config_path, getattr(args, "project", None))))
        elif value:
            print("Задача не отправлена: модель не подключена. /host или /models.")


def run_session_flow(args, config_path, state_dir):
    """Project switches unwind the old store/bridges before opening a new session."""
    from .connections import read_profile, managed_profile, validate_project
    drafts = {}
    session_drafts = {}
    initial_profile = None
    pending_navigation = None
    try:
        while True:
            layout = _validate_managed_active(args, (args.project or Path.cwd()).resolve(), state_dir)
            if layout is not None:
                _managed_profile_check(args, config_path)
            welcome = args.command == "welcome"
            if args.command == "chat" and not args.office_config:
                existing, _ = read_profile(config_path)
                welcome = existing is None
            if welcome:
                result = run_welcome(args, config_path, state_dir)
            else:
                state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                try:
                    result = run_session(args, config_path, state_dir, initial_profile=initial_profile)
                except (ValueError, OSError, SessionStoreError, sqlite3.Error) as exc:
                    if pending_navigation is None or pending_navigation.activated:
                        raise
                    pending_navigation.close()
                    args._navigation_setup = None
                    args._navigation_attempt = None
                    args.command = 'welcome'
                    args.prompt = None
                    args.project = Path(pending_navigation.project)
                    args._initial_draft = session_drafts.get((pending_navigation.project, pending_navigation.origin_session), '')
                    args._navigation_failure_notice = ('Переход не выполнен: выбранная сессия занята или изменилась. '
                        'Подготовительные файлы могли быть проверены/созданы; запрос модели не отправлен. '
                        'Прежняя сессия сохранена: ' + pending_navigation.origin_session +
                        '. Разрешения сброшены в Ask. Черновик сохранён. Для явного повторного входа в отдельном запуске: ' +
                    resume_hint(args, pending_navigation.origin_session, config_path, state_dir, Path(pending_navigation.project)))
                    pending_navigation = None
                    initial_profile = None
                    continue
                finally:
                    if pending_navigation is not None:
                        pending_navigation.close()
            if not isinstance(result, dict):
                return result
            # Ownership transfers before any result/config validation can raise.
            from .navigation import PreparedNavigation
            returned_request = result.get('navigation')
            if type(returned_request) is PreparedNavigation:
                pending_navigation = returned_request
            if getattr(args, "managed_office_fresh", False) or getattr(args, "managed_office_resume", False):
                raise ValueError("Managed Office project/profile/session transitions require a fresh explicit host launch.")
            if (getattr(args, '_pending_import', None) is not None and 'model_switch' not in result
                    and any(key in result for key in ('navigation', 'project', 'profile'))):
                candidate = result.get('navigation')
                if callable(getattr(candidate, 'close', None)): candidate.close()
                raise ValueError('Pending import must be explicitly cleared before navigation; no context transferred.')
            if 'navigation' in result:
                from .navigation import PreparedNavigation
                request = result['navigation']
                if (type(request) is not PreparedNavigation or args.office_config or layout is not None
                        or (managed_profile(config_path) and getattr(request, 'config_path', None) is not None)):
                    if type(request) is PreparedNavigation: request.close()
                    raise ValueError('Invalid navigation result')
                if request.project != str((args.project or Path.cwd()).resolve()):
                    request.close(); raise ValueError('Navigation project changed')
                session_drafts[(request.project, request.origin_session)] = request.draft
                if getattr(request, 'target_draft', None) and request.selection is not None:
                    # /rewind: the message the person went back to waits in the new branch's input
                    session_drafts[(request.project, request.selection.session_id)] = request.target_draft
                args.project = Path(request.project)
                args.allow_write = args.allow_command = False
                args.allow_web = args.allow_web_private = False
                args.mode = 'single'
                args.prompt = None
                args._pending_import = None
                args.tui = True
                pending_navigation = request
                args._navigation_attempt = request
                initial_profile = request.profile
                own_path = getattr(request, 'config_path', None)
                if own_path is not None:          # the session goes on with its own model (_own_profile_for)
                    config_path = Path(own_path)
                    args.config = config_path
                    args.model_source = getattr(request, 'model_source', None)
                    args._resume_model_note = request.profile.model
                if request.action == 'new':
                    args.command = 'chat'
                    args.session_id = None
                    args._navigation_setup = None
                    args._initial_draft = ''
                else:
                    args.command = 'resume'
                    args.session_id = request.selection.session_id
                    args._navigation_setup = request
                    args._initial_draft = session_drafts.get((request.project, args.session_id), '')
                continue
            if "host_handoff" in result:
                if layout is not None:
                    raise ValueError("HOST launch is unavailable inside a managed Python workspace.")
                if not welcome or args.office_config or managed_profile(config_path):
                    raise ValueError("HOST handoff is available only from disconnected welcome.")
                from .handoff import launch_host
                args._initial_draft = result.get('draft', '')[:65536]
                args._handoff_notice = launch_host(result['host_handoff'])
                args.command = 'welcome'  # no implicit activation of profiles the host may have changed
                continue
            if "profile" in result:
                selected_path = Path(result["profile"])
                current, _ = read_profile(selected_path)
                if current is None or current != result.get("selected_profile") or managed_profile(selected_path):
                    raise ValueError("Selected profile changed or requires HOST; no session started.")
                config_path = selected_path
                args.config = selected_path
                initial_profile = current
                args.model_source = result.get("model_source")
                args._pending_import = None
            elif "model_switch" in result:
                # A new session of the same project with the chosen model; the conversation goes with it as a
                # labelled archive for the next task (model_switch.py). The old session keeps its own profile.
                from .model_switch import ModelSwitch, switch_line
                switch = result["model_switch"]
                if (type(switch) is not ModelSwitch or args.office_config or layout is not None or managed_profile(config_path)
                        or getattr(args, "model_source", None) == "host"):
                    raise ValueError("Model switch is available only in a plain local session; no session started.")
                current, _ = read_profile(switch.profile_path)
                if current is None or current != switch.profile or managed_profile(switch.profile_path):
                    raise ValueError("Selected model profile changed; no session started.")
                original = str((args.project or Path.cwd()).expanduser().resolve())
                if str(validate_project(str(result["project"]))) != original:
                    raise ValueError("A model switch cannot change the project.")
                config_path = switch.profile_path
                args.config = switch.profile_path
                initial_profile = current
                args._pending_import = switch.preview
                args._model_switch_view = {'transcript': switch.transcript,
                                           'line': switch_line(switch.previous_model, current.model, switch.carried)}
                drafts[original] = result.get("draft", "")[:65536] if isinstance(result.get("draft"), str) else ""
                switch_mode = args.mode
            elif "import_preview" in result:
                args.model_source = None
                if getattr(args, "_managed_office_contract", None) is not None or getattr(args, "_managed_layout", None) is not None:
                    raise ValueError("Managed HOST/Office imports require a verified new-session binding contract; no session started.")
                from .context_import import ImportPreview
                if not isinstance(result["import_preview"], ImportPreview):
                    raise ValueError("Invalid immutable import preview.")
                initial_profile = result.get("session_profile")
                if not isinstance(initial_profile, ModelProfile):
                    raise ValueError("Import transition has no validated model profile.")
                original = str(result.get("origin_project") or (args.project or Path.cwd()).expanduser().resolve())
                if str(validate_project(str(result["project"]))) != original:
                    raise ValueError("Imported context cannot change project bindings.")
                args._pending_import = result["import_preview"]
                drafts[original] = result.get("draft", "")[:65536]
            elif "project" in result:
                args.model_source = None
                args._pending_import = None
                if args.office_config:
                    # state is shared since R4.3.45). An office stays bound to its folder.
                    raise ValueError("Managed project changes must be made through HOST.")
                initial_profile = result.get("session_profile")
                if not isinstance(initial_profile, ModelProfile):
                    raise ValueError("Project transition has no validated model profile.")
                current_project = str(result.get("origin_project") or (args.project or Path.cwd()).expanduser().resolve())
                draft = result.get("draft", "")
                if isinstance(draft, str):
                    drafts[current_project] = draft[:65536]
            else:
                raise ValueError("Unknown session transition.")
            target = validate_project(str(result["project"]))
            if layout is not None:
                _validate_managed_active(args, target, state_dir)
            args.project = target
            args.command = "chat"
            args.tui = True
            args.allow_write = False
            args.allow_command = False
            args.allow_web = args.allow_web_private = False
            args.mode = "auto" if "profile" in result and result.get("model_source") == "general" else "single"
            if "model_switch" in result:
                args.mode = switch_mode          # same office mode; permissions start at Ask as in any new session
            args._initial_draft = drafts.get(str(target), "")

    finally:
        if pending_navigation is not None:
            pending_navigation.close()


def main(argv=None):
    if os.name == "nt":
        import threading
        try:     # Windows gives threads 1 MB of stack; deep parsing/rendering in a worker could overrun it
            threading.stack_size(32 * 1024 * 1024)
        except (ValueError, RuntimeError):
            pass
    if platform_compat.IS_WINDOWS and os.name == "nt":
        platform_compat.console_utf8()   # UTF-8 console code page: Russian text and box drawing
        platform_compat.binary_fmode()   # os.open() descriptors without newline translation
        platform_compat.prefer_ipv4_localhost()   # http://localhost:… without a 2-second ::1 detour per connect
    from . import wsl_net
    wsl_net.install()      # WSL: a model server on Windows is found at its current address (NAT gateway / 127.0.0.1)
    code = _main(argv)
    from .update_ui import restart_requested, RESTART_CODE
    if restart_requested():
        return RESTART_CODE        # the package launcher switches in the update and starts [unicore] again
    return code


def _main(argv=None):
    given = list(sys.argv[1:] if argv is None else argv)
    if given[:1] == ['remote']:                  # `unicore remote`: this computer's [unicore] for your phone (remote.py)
        from . import remote
        return remote.main(given[1:], _main)
    cli = parser()
    args = cli.parse_args(argv)
    if getattr(args, "serve", None) is not None:
        from .web_shell import apply_defaults
        apply_defaults(args)        # the app: the terminal's state, saved keys, the window's last model
    if getattr(args, "project", None) is not None:
        # one spelling per folder: /mnt/c case as on disk, C:\… in WSL as /mnt/c/… (path_case)
        from .path_case import canonical
        try:
            args.project = canonical(args.project)
        except (OSError, RuntimeError):
            pass
    if args.command == "workspace" and args.workspace_action == "office-inspect":
        # Dispatch before default paths, profiles, stores, or runtime initialization.
        from .office_inspect import inspect_office
        try:
            if hasattr(args, "config") or hasattr(args, "state_dir"):
                raise ValueError("No overrides")
            print(json.dumps(inspect_office(args.namespace, args.session_id), ensure_ascii=True, sort_keys=True))
            return 0
        except (ValueError, OSError, sqlite3.Error, SessionStoreError, KeyError, TypeError, RecursionError):
            print("[unicore]: Office observation unavailable; no repair or resume performed.", file=sys.stderr)
            return 1
    if args.command == "git-update":
        from .update_cli import main as update_main
        return update_main(args.words)
    if (getattr(args, "managed_office_fresh", False) or getattr(args, "managed_office_resume", False)) and not getattr(args, "managed_namespace", None):
        print("[unicore]: managed Office requires an explicit namespace.", file=sys.stderr)
        return 1
    if os.environ.get("UNICORE_MANAGED_NAMESPACE") and not getattr(args, "managed_namespace", None):
        print("[unicore]: managed process requires explicit scoped Python session.", file=sys.stderr)
        return 1
    if args.command != "workspace" and not getattr(args, "managed_namespace", None):
        from .managed_workspace import find_managed_layout
        try:
            # Defensive rejection only: markers never enable managed execution.
            # Include future explicit path flags, not only project/state aliases.
            candidates = [Path.cwd()]
            for value in vars(args).values():
                if isinstance(value, Path):
                    candidates.append(value)
                elif isinstance(value, list):
                    candidates.extend(item for item in value if isinstance(item, Path))
            if any(find_managed_layout(path.expanduser().resolve()) is not None for path in candidates):
                raise ValueError("Managed workspace paths require explicit workspace open; no external command dispatched.")
        except (ValueError, OSError) as exc:
            print(f"[unicore]: {exc}", file=sys.stderr)
            return 1
    if args.command == "machine-v2":
        from .machine_v2 import run_machine_v2
        return run_machine_v2(args)
    if args.command == "machine":
        from .machine import run_machine
        return run_machine(args)
    default_config, default_state = default_paths()
    config_path = getattr(args, "config", default_config).expanduser().resolve()
    state_dir = getattr(args, "state_dir", default_state).expanduser().resolve()
    try:
        from .headless import enabled as headless_enabled
        if headless_enabled(args):
            from .headless import Headless
            args._headless = Headless(args)
            if args.resume is not None:
                args.command, args.session_id = "resume", args.resume
                if args.prompt is None and not sys.stdin.isatty():
                    args.prompt = "-"
        if args.command in ('run', 'resume', 'resume-latest'):
            prompt = getattr(args, 'prompt', None)
            if prompt == '-' or (args.command == 'run' and prompt is None and not sys.stdin.isatty()):
                prompt = sys.stdin.read(65537)
                args.prompt = prompt
            if getattr(args, '_headless', None) is not None and (prompt is None or not prompt.strip()):
                raise ValueError("Provide a task: unicore run 'your task' (or '-' to read it from stdin).")
            if is_local_command(prompt):
                return _one_shot_local(args, config_path, state_dir, prompt)
        if args.command == "workspace":
            task = getattr(args, 'prompt', None)
            if task == '-':
                task = sys.stdin.read(65537); args.prompt = task
            if is_local_command(task):
                raise LocalCommandError('Локальные slash-команды требуют открытой интерактивной сессии; workspace не запускался.')
            return _workspace_command(args, config_path)
        state_dir, child_result = _prepare_managed(args, config_path, state_dir)
        if child_result is not None:
            return child_result
        try:  # one line: activate <state>/plugins/* (seed, PATH, import); a plugin problem never blocks startup
            from . import plugins; plugins.activate(state_dir, managed=getattr(args, "managed_namespace", None) is not None)
        except Exception:  # noqa: BLE001
            pass
        if args.command == "claude":
            from .claude_experimental import run_cli
            return run_cli(args, state_dir)
        if args.command == "project-fixture":
            from .project_fixture_cli import run_project_fixture
            return run_project_fixture(args)
        if args.command == "native-doctor":
            from .native_diagnostics import run_native_diagnostics
            return run_native_diagnostics(args)
        if args.command is None:
            if sys.stdin.isatty():
                return main(["chat", "--tui", "--config", str(config_path), "--state-dir", str(state_dir)])
            cli.print_help()
            return 0
        if args.command == "bench":
            from .bench import main as bench_main
            return bench_main(args, config_path, state_dir)
        if args.command == "learn":
            import shlex
            from .learning import LessonStore, Learning
            project = args.project.expanduser().resolve(strict=True)
            with LessonStore(state_dir / "lessons.sqlite3") as lessons, ExitStack() as resources:
                sessions = None
                if args.session:
                    sessions = resources.enter_context(SessionStore(state_dir / "sessions.sqlite3", private_files=True))
                    if sessions.load(args.session)['root'] != str(project):
                        raise ValueError("Source session belongs to a different project.")
                learning = Learning(lessons, project, args.session or '', sessions)
                print(display(learning.command(shlex.join(args.lesson_command))))
            return 0
        if args.command == "config":
            profile = ModelProfile(model=args.model, base_url=args.base_url, api_key_env=args.api_key_env,
                                   context_window=args.context_window, max_output=args.max_output,
                                   slots=args.slots, timeout=args.timeout, stream_usage=args.stream_usage == "on")
            save_profile(config_path, profile)
            print("[unicore] model configured: " + display(profile.model))
            print("Profile: " + str(config_path))
            print("Endpoint requests: at most " + str(profile.slots))
            print("SSE usage request: " + ("on" if profile.stream_usage else "off (stream_options omitted)"))
            return 0
        if args.command == "backup":
            from .state_backup import cli as backup_cli
            return backup_cli(state_dir, args.words)
        if args.command == "selftest":
            from .selftest import cli as selftest_cli
            return selftest_cli(config_path, state_dir, live=args.live)
        if args.command == "doctor":
            profile = configured(config_path)
            print("[unicore] " + __version__ + " · Python " + sys.version.split()[0])
            print("Model: " + display(profile.model))
            print("Endpoint: " + display(profile.base_url))
            print("Git: " + (shutil.which("git") or "missing"))
            if profile.api_key_env and not os.environ.get(profile.api_key_env):
                raise ValueError("Configured API key environment variable is missing: " + profile.api_key_env)
            print("SSE usage request: " + ("on" if profile.stream_usage else "off (stream_options omitted)"))
            print("Transport not probed; no model request sent.")
            return 0 if shutil.which("git") else 1
        if args.command == "checkmodel":
            # Headless «is the model answering?»: one quick listing of the endpoint's models. For the watchdog —
            # exit 0 when reachable, 1 when not; one line either way.
            from .model_catalog import fetch_models
            profile = configured(config_path)
            key = os.environ.get(profile.api_key_env, '') if profile.api_key_env else ''
            started = time.monotonic()
            try:
                # No chat_only here: that filter keeps only OpenAI-style ids (gpt-/o1/o3/o4) and would
                # empty the list for a custom or self-hosted model (qwen, an HF model) — a false FAIL.
                # A non-empty listing means the server process is alive and answering; that is the signal.
                models = fetch_models(profile.base_url, key, timeout=8.0)
                here = '' if profile.model in models else ' · модель %s не в списке' % display(profile.model)
                print('OK · %s · %s · %d моделей%s · %d мс' % (display(profile.model), display(profile.base_url),
                                                               len(models), here, int((time.monotonic() - started) * 1000)))
                return 0
            except Exception as exc:  # noqa: BLE001
                print('FAIL · %s · %s · %d мс' % (display(profile.base_url), type(exc).__name__,
                                                  int((time.monotonic() - started) * 1000)))
                return 1
        if args.command == "status":
            result = snapshot(state_dir, project=args.project, session=args.session)
            if args.json:
                print(json.dumps(result, ensure_ascii=True))
            else:
                print("[unicore] status: " + result["status"])
                for row in result["sessions"]:
                    print(display("{id}  {agent}  {status}  {root}".format(**row)))
                    print("  messages={message_count} tools={tool_count} compacted={context_compacted_count} uncertain={uncertain_count}".format(**row))
                    if row["latest_context_compacted"]:
                        print("  latest context units: {before_units} -> {after_units}".format(**row["latest_context_compacted"]))
                    if row["counts_truncated"]:
                        print("  Counts are partial; stored history unchanged.")
                if result["truncated"]:
                    print("Session list truncated; use --session or --project.")
            return 1 if result["status"] == "not_found" else 0
        if args.command in ("welcome", "chat"):
            return run_session_flow(args, config_path, state_dir)
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if args.command == "sessions":
            with SessionStore(state_dir / "sessions.sqlite3") as store:
                rows = selected_sessions(store, args.project, args.roots_only)
                if args.json:
                    # No profile credentials, history, events or tool results in discovery output.
                    fields = ("id", "agent", "status", "root", "parent_id", "created_at", "updated_at")
                    print(json.dumps([{key: row[key] for key in fields} for row in rows], ensure_ascii=True))
                else:
                    for row in rows:
                        print(display(row["id"] + "  " + row["agent"] + "  " + row["status"] + "  " + row["root"]))
            return 0
        if getattr(args, "_headless", None) is not None:
            return args._headless.execute(lambda: run_session_flow(args, config_path, state_dir))
        return run_session_flow(args, config_path, state_dir)
    except TurnLimitError:
        print("[unicore] reached the turn limit. Session saved; use resume to continue.", file=sys.stderr)
        return 3
    except (ValueError, OSError, sqlite3.Error, SessionStoreError, ProviderError, AgentError, MCPError) as exc:
        print("[unicore]: " + display(str(exc)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[unicore] stopped.", file=sys.stderr)
        return 130
