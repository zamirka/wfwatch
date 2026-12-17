"""Read-only Codex CLI/app rollout adapter. No hooks, API access or credentials required.

Rollouts are an internal format. Busy/idle is inferred from turn events, with a one-hour
silence cutoff for crashed/interrupted writers that did not record a completion event.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import url2pathname

from . import model as m
from . import plans
from .history import Revision
from .history_sources import CodexHistory

CODEX_DIR = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
ORCA_DB = Path.home() / "Library/Application Support/Orca/agent-session-domain.db"


def _plan_receipt(command, output, exit_code, session):
    """Recover a committed local wfwatch write, from an exact, successful CLI invocation."""
    if exit_code != 0 or not isinstance(output, str) or len(output) > plans.MAX_BYTES:
        return None
    if not output.lstrip().startswith("{"):
        return None
    if isinstance(command, list) and len(command) == 3 and command[1] in ("-c", "-lc"):
        command = command[2]
    if isinstance(command, str) and "wfwatch" in command:
        try:
            parser = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
            parser.whitespace = " \t\r"
            parser.whitespace_split = True
            command = list(parser)
        except ValueError:
            return None
    if not isinstance(command, list) or len(command) < 3 or not all(isinstance(arg, str) for arg in command):
        return None
    if Path(command[0]).name not in ("wfwatch", "wfwatch.exe") or command[1:3] not in (
        ["plan", "set"],
        ["plan", "step"],
    ):
        return None
    if any(arg and all(c in ";&|()<>\n" for c in arg) for arg in command[3:]):
        return None
    try:
        return plans.validate(json.loads(output), session)
    except (ValueError, TypeError, RecursionError):
        return None


# A deliberately small, non-executing reader for sequential code-mode prints.
# Anything outside this grammar keeps explicit result IDs but is not guessed.
_JS_TOKEN = re.compile(
    r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|"""
    r"(//[^\n]*|/\*.*?\*/)|([\w$]+|[^\s])",
    re.DOTALL,
)


def code_mode_calls(source: str) -> list[tuple[str, dict]] | None:
    tokens = [match[1] or match[3] for match in _JS_TOKEN.finditer(source) if not match[2]]
    calls, i = [], 0
    while i < len(tokens):
        if tokens[i] == ";":
            i += 1
            continue
        if tokens[i : i + 5] != ["text", "(", "await", "tools", "."]:
            return None
        i += 5
        if i + 2 >= len(tokens) or tokens[i + 1 : i + 3] != ["(", "{"]:
            return None
        name, args = tokens[i], {}
        i += 3
        depth = 1
        while i < len(tokens) and depth:
            token = tokens[i]
            if depth == 1 and i + 3 < len(tokens) and tokens[i + 1] == ":" and tokens[i + 3] in (",", "}"):
                try:
                    key = ast.literal_eval(token) if token.startswith(("'", '"')) else token
                    value = ast.literal_eval(tokens[i + 2])
                except (ValueError, SyntaxError):
                    pass
                else:
                    if key in ("cmd", "session_id", "cell_id") and isinstance(value, (str, int)):
                        args[key] = value
            if token in ("{", "[", "("):
                depth += 1
            elif token in ("}", "]", ")"):
                depth -= 1
            i += 1
        if depth or tokens[i : i + 2] != [")", ")"]:
            return None
        i += 2
        calls.append((name, args))
    return calls or None


def process_threads(pids: list[int]) -> dict[int, str]:
    """Read only the thread identity from candidate command environments; never display them."""
    if not pids:
        return {}
    out = {}
    if sys.platform.startswith("linux"):
        for pid in pids:
            try:
                fields = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
            except OSError:
                continue
            for field in fields:
                if field.startswith(b"CODEX_THREAD_ID="):
                    out[pid] = field.split(b"=", 1)[1].decode("utf-8", "replace")
    elif sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["ps", "eww", "-p", ",".join(map(str, pids)), "-o", "pid=,command="],
                capture_output=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return {}
        text = result.stdout.decode("utf-8", "replace")
        records = list(re.finditer(r"(?m)^\s*(\d+)\s+", text))
        for i, record in enumerate(records):
            end = records[i + 1].start() if i + 1 < len(records) else len(text)
            match = re.search(r"(?:^|\s)CODEX_THREAD_ID=([^\s]+)", text[record.end() : end])
            if match:
                out[int(record[1])] = match[1]
    return out


def command_matches(command: str, process: m.Proc) -> bool:
    try:
        expected, actual = shlex.split(command), shlex.split(process.args)
    except ValueError:
        return False
    if not expected or not actual:
        return False
    if "-c" in actual or "-lc" in actual:
        return actual[-1] == command or any(process.args.partition(flag)[2] == command for flag in (" -c ", " -lc "))
    if os.path.basename(expected[0]) == os.path.basename(actual[0]) and expected[1:] == actual[1:]:
        return True
    # POSIX shells can replace themselves with the final simple command. For
    # `cd dir; sleep 60`, ps then contains `sleep 60`, not the original shell.
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return False
    start = max((i + 1 for i, token in enumerate(tokens) if token in (";", "&&", "||", "|")), default=0)
    tail = tokens[start:]
    stop = next((i for i, token in enumerate(tail) if token in (">", ">>", "<", "2>")), len(tail))
    tail = tail[:stop]
    return bool(tail) and os.path.basename(tail[0]) == os.path.basename(actual[0]) and tail[1:] == actual[1:]


def cli_children(command, output, *, cwd="", completed=None, duration=0) -> set[str]:
    """Read identities only from JSON output of a direct CLI launch, never prompt text."""
    if isinstance(command, list):
        if len(command) != 3 or command[1] not in ("-c", "-lc"):
            return set()
        command = command[2]
    if not isinstance(command, str) or not isinstance(output, str):
        return set()
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        args = list(lexer)
        if any(a in (";", "&&", "\n") for a in args):
            # For a batch, stdout cannot be attributed to a particular command.
            # Only explicit redirected files with verified start times are usable.
            if not cwd or not completed or any(a in ("||", "|", "&", "(", ")") for a in args):
                return set()
            found, segment = set(), []
            for token in [*args, ";"]:
                if token in (";", "&&", "\n"):
                    if ">" in segment:
                        found.update(
                            cli_children(shlex.join(segment), "", cwd=cwd, completed=completed, duration=duration)
                        )
                    segment = []
                else:
                    segment.append(token)
            return found
        if any("\n" in a or a in ("||", "|", "&", "(", ")") for a in args):
            return set()
    except ValueError:
        return set()
    if len(args) < 3:
        return set()
    binary = Path(args[0]).name
    if binary == "orca" and args[1:3] == ["agent", "launch"]:
        if not any(args[i : i + 2] == ["--agent", "codex"] for i in range(len(args) - 1)):
            return set()
        receipt = m._loads(output.encode("utf-8"))
        if not isinstance(receipt, dict) or receipt.get("ok") is not True:
            return set()
        result = receipt.get("result")
        outcome = result.get("outcome") if isinstance(result, dict) else None
        if isinstance(outcome, dict) and outcome.get("kind") == "structured":
            sid = m._s(outcome.get("sessionId"))
            if re.fullmatch(r"codex_[a-f0-9_]+", sid):
                return {"orca:" + sid}
        return set()
    codex = binary == "codex" and args[1] == "exec" and "--json" in args
    opencode = (
        binary == "opencode"
        and args[1] == "run"
        and any(args[i : i + 2] == ["--format", "json"] for i in range(len(args) - 1))
    )
    if not (codex or opencode) or any(a in args for a in ("resume", "--session", "-s", "--continue", "-c")):
        return set()
    # A launch may redirect JSON to a file. Read only the explicit destination,
    # bounded, and require a start timestamp within this execution interval.
    if ">" in args and cwd and completed:
        index = args.index(">")
        if index == len(args) - 2 and args.count(">") == 1:
            target = args[-1]
            if not any(c in target for c in ("$", "`", "~")):
                directory = url2pathname(urlparse(cwd).path) if cwd.startswith("file://") else cwd
                path = Path(directory) / target
                try:
                    if path.is_file():
                        with path.open("rb") as stream:
                            first = stream.readline(128 * 1024)
                        record = m._loads(first)
                        stamp = record.get("timestamp") if isinstance(record, dict) else None
                        if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
                            age = completed.timestamp() - stamp / 1000
                            if -2 <= age <= duration + 5:
                                output += "\n" + first.decode("utf-8", "replace")
                except (OSError, ValueError):
                    pass
    found = set()
    for line in output.splitlines():
        item = m._loads(line.encode("utf-8"))
        if not isinstance(item, dict):
            continue
        if codex and item.get("type") == "thread.started":
            sid = m._s(item.get("thread_id"))
            if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", sid):
                found.add("codex:" + sid)
        if opencode and item.get("type") == "step_start":
            sid = m._s(item.get("sessionID"))
            if re.fullmatch(r"ses_[A-Za-z0-9]+", sid):
                found.add("opencode:" + sid)
    return found


def resolve_orca_children(ids: set[str]) -> dict[str, str]:
    """Resolve only explicitly launched Orca IDs; absence/schema drift leaves rows separate."""
    wanted = sorted(sid for sid in ids if sid.startswith("orca:"))
    if not wanted or not ORCA_DB.is_file():
        return {}
    found = {}
    try:
        connection = sqlite3.connect(ORCA_DB.as_uri() + "?mode=ro", uri=True, timeout=0.1)
        try:
            for sid in wanted:
                row = connection.execute(
                    "SELECT adopted_native_id FROM agent_session_records WHERE session_id=?", (sid[5:],)
                ).fetchone()
                if (
                    row
                    and isinstance(row[0], str)
                    and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", row[0])
                ):
                    found[sid] = "codex:" + row[0]
        finally:
            connection.close()
    except (sqlite3.Error, OSError, ValueError):
        pass
    return found


class CodexWatch(m.SessionWatch):
    def __init__(self, path: Path):
        # A fork can contain its parent's session_meta later in the transcript.
        # Only the first record identifies the owner of this rollout.
        with path.open("rb") as f:
            record = m._loads(f.readline(2 << 20)) or {}
            header = f.read(self.TAIL_BYTES)
        meta = record.get("payload")
        if record.get("type") != "session_meta" or not isinstance(meta, dict) or not m._s(meta.get("id")):
            raise ValueError("missing Codex session metadata")
        sid = "codex:" + m._s(meta["id"])
        source = meta.get("source")
        subagent = source.get("subagent") if isinstance(source, dict) else None
        spawn = subagent.get("thread_spawn") if isinstance(subagent, dict) else None
        spawn = spawn if isinstance(spawn, dict) else {}
        label = m._s(
            meta.get("agent_path")
            or meta.get("agent_nickname")
            or spawn.get("agent_path")
            or spawn.get("agent_nickname")
        )
        cwd = m._s(meta.get("cwd"))
        info = m.SessionInfo(
            sid,
            name="Codex · " + (label or sid[-8:]),
            cwd=cwd,
            entrypoint="codex · " + m._s(meta.get("originator")),
            alive=True,
            status=m.IDLE,
        )
        super().__init__(sid, path, info)
        # Lifecycles can start hours before the activity window. Replay relevant
        # records once, then read only appended bytes; keep display history bounded.
        self.main.tail = m.Tail(path, needles=(b'"turn_context"', b'"event_msg"', b'"response_item"'))
        parent = m._s(meta.get("parent_thread_id") or spawn.get("parent_thread_id"))
        self.parent_id = "codex:" + parent if parent else ""
        self._own_events: list[m.Event] = []
        self.children: list[CodexWatch] = []
        self._calls: dict[str, tuple[str, dict, datetime | None]] = {}
        self._tasks: dict[str, m.BgTask] = {}
        self._task_pids: dict[str, dict[int, tuple[int | None, float]]] = {}
        self._commands: dict[str, str] = {}
        self._completed_commands: dict[str, tuple[dict, object]] = {}
        self._cells: dict[str, list[tuple[str, dict]]] = {}
        self._cell_started: dict[str, datetime] = {}
        self._observed: dict[str, datetime] = {}
        self.cli_child_ids: set[str] = set()
        self.writer_alive = False
        self.plan_steps: list[m.PlanStep] = []
        self.plan_explanation = ""
        self._native_plan = ([], "")
        self.plan_read_error = False
        self.history = CodexHistory()
        self._plan_revision = 0
        self._unscoped_plans: dict[str, Revision] = {}
        self._history_seq = 0
        self.main.label = label or info.name
        # A long turn can push turn_context out of the activity tail. Seed its model
        # from a bounded header; later context records still override it normally.
        for line in header.splitlines():
            if b'"turn_context"' in line:
                entry = m._loads(line)
                context = entry.get("payload") if entry and entry.get("type") == "turn_context" else None
                if isinstance(context, dict):
                    self.main.model = m._s(context.get("model")) or self.main.model

    def poll(self, info=None, *, expire=True) -> None:
        self.plan_steps, self.plan_explanation = self._native_plan
        entries = self.main.tail.read()
        if self.main.tail.reset:
            self.main.tail.reset = False
            self.main.reset_stats()
            self._own_events.clear()
            self.events.clear()
            self.info.status = m.IDLE
            self._calls.clear()
            self._tasks.clear()
            self._task_pids.clear()
            self._commands.clear()
            self.cli_child_ids.clear()
            self._completed_commands.clear()
            self._cells.clear()
            self._cell_started.clear()
            self._observed.clear()
            self.plan_steps.clear()
            self.plan_explanation = ""
            self.history = CodexHistory()
            self._plan_revision = 0
            self._unscoped_plans.clear()
            self._history_seq = 0
        for entry in entries:
            try:
                self._feed(entry)
            except m.RECORD_ERRORS:
                continue
        self._native_plan = (list(self.plan_steps), self.plan_explanation)
        self.plan_read_error = False
        try:
            explicit = plans.read(self.session_id)
        except (OSError, ValueError, TypeError, RecursionError):
            explicit = None
            self.plan_read_error = True
        if explicit is not None:
            self._plan_update(explicit)
        if explicit is not None and explicit["revision"] != self._plan_revision:
            for record in plans.revisions(self.session_id, explicit, self._plan_revision):
                at = m.parse_ts(record.get("updated_at"))
                baseline = not self._plan_revision and record["revision"] > 1
                if at is not None and baseline:
                    for prior in self.history.requests.values():
                        if prior.ended and prior.ended < at and not prior.plan_unknown:
                            prior.plan_unknown = True
                            self.history.dirty.add(prior.key)
                self._record_explicit(record, baseline=baseline)
                self._plan_revision = record["revision"]
            self._plan_revision = explicit["revision"]
        for key, revision in list(self._unscoped_plans.items()):
            if self._assign_explicit(revision):
                del self._unscoped_plans[key]
        at = m.now()
        if expire:
            self.expire_tasks(at)
        # File activity is not proof that an old turn is still working.
        self.info.alive = self.writer_alive or self.quiet_sec(at) < m.QUIET_MAX[m.BUSY]
        self.main.status = (
            m.RUNNING if (self.info.status == m.BUSY and self.info.alive) or self._running_own() else m.DONE
        )
        for child in self.children:
            child.poll(expire=expire)
        self.bg_agents = [child.main for child in self.children if child.main.status == m.RUNNING]
        self.merge_events()

    def expire_tasks(self, at: datetime) -> None:
        for task in self._running_own():
            last = max(
                (t for t in (task.output_mtime, task.started, self._observed.get(task.task_id)) if t is not None),
                default=None,
            )
            if last is None or (at - last).total_seconds() >= m.QUIET_MAX[m.BUSY]:
                task.status = "stale"
                task.ended = last + timedelta(seconds=m.QUIET_MAX[m.BUSY]) if last else at
                task.log_path, task.log_line, task.log_mtime = "", "", None

    def _running_own(self) -> list[m.BgTask]:
        return [t for t in self._tasks.values() if t.status == m.RUNNING]

    def bg_map(self) -> dict[str, m.BgTask]:
        return self._tasks

    def own_events(self) -> list[m.Event]:
        return self._own_events

    def shown(self, at=None) -> bool:
        return (self.writer_alive and self.status in m.ACTIVE_STATUSES) or super().shown(at)

    @property
    def bg_tasks(self) -> list[m.BgTask]:
        return list(self._tasks.values()) + [t for child in self.children for t in child._tasks.values()]

    def running_bg_tasks(self) -> list[m.BgTask]:
        return [t for t in self.bg_tasks if t.status == m.RUNNING]

    def recent_bg_tasks(self, at=None, within=m.IDLE_KEEP_SEC) -> list[m.BgTask]:
        at = at or m.now()
        return [
            t for t in self.bg_tasks if t.status == m.RUNNING or (t.ended and (at - t.ended).total_seconds() < within)
        ]

    def poll_bg(self) -> None:
        # Output is embedded in Codex records, not in Claude's task output directory.
        pass

    def _command_result(self, payload, ts) -> None:
        name, args, started = self._calls.pop(m._s(payload.get("call_id")), ("", {}, None))
        if name not in ("exec_command", "write_stdin", "exec", "wait"):
            return
        output = payload.get("output")
        blocks = output if isinstance(output, list) else [{"text": output}]
        plan = list(args.get("_code_calls") or []) if name == "exec" else self._cells.get(m._s(args.get("cell_id")), [])
        cell_id = ""
        for index, block in enumerate(blocks):
            text = block.get("text") if isinstance(block, dict) else None
            if not isinstance(text, str):
                continue
            if index == 0 and name in ("exec", "wait"):
                running = re.match(r"\AScript running with cell ID (\S+)(?:\n|$)", text)
                finished = re.match(r"\AScript (completed|terminated)(?:\n|$)", text)
                if running:
                    cell_id = running[1]
                    self._cells[cell_id] = plan
                    if started is not None:
                        self._cell_started[cell_id] = started
                    self._apply_command(
                        {"session_id": "cell:" + cell_id, "output": text.partition("Output:\n")[2]},
                        name,
                        args,
                        started,
                        ts,
                    )
                    continue
                if finished:
                    cell_id = m._s(args.get("cell_id"))
                    if name == "wait" and cell_id:
                        self._apply_command(
                            {
                                "session_id": "cell:" + cell_id,
                                "exit_code": 0 if finished[1] == "completed" else 130,
                                "output": text.partition("Output:\n")[2],
                            },
                            name,
                            args,
                            started,
                            ts,
                        )
                    continue
            result_name, result_args = plan.pop(0) if plan else (name, args)
            data = m._loads(text.encode("utf-8"))
            if not isinstance(data, dict):
                data = {}
                header = text.partition("Output:\n")[0]
                if match := re.search(r"(?m)^Process running with session ID (\d+)", header):
                    data["session_id"] = match[1]
                if match := re.search(r"(?m)^Process exited with code (-?\d+)", header):
                    data["exit_code"] = int(match[1])
                if data:
                    data["output"] = text.partition("Output:\n")[2]
            origin = self._cell_started.get(m._s(args.get("cell_id")), started) if name == "wait" else started
            self._apply_command(data, result_name, result_args, origin, ts)
        if name == "wait" and cell_id and not re.match(r"\AScript running", m._s(blocks[0].get("text"))):
            self._cells.pop(cell_id, None)
            self._cell_started.pop(cell_id, None)

    def _apply_command(self, data, name, args, started, ts) -> None:
        if name not in ("exec", "exec_command", "write_stdin", "wait"):
            return
        sid = str(data.get("session_id") or args.get("session_id") or "")
        command = args.get("cmd") or self._commands.get(sid)
        self._recover_plan(command, data.get("output"), data.get("exit_code"), ts)
        children = cli_children(command, data.get("output"))
        self.cli_child_ids.update(children)
        task = self._tasks.get(sid)
        self.history.cli(children, task.started if task is not None else started)
        if not sid or not ("session_id" in data or "exit_code" in data):
            return
        if task is None:
            if "session_id" not in data:
                return
            task = self._tasks[sid] = m.BgTask(sid, m.first_line(args.get("cmd") or name, 120), started or ts)
            self._commands[sid] = m._s(args.get("cmd"))
        self._update_task(task, data.get("output"), data.get("exit_code"), ts)
        if finished := self._completed_commands.pop(sid, None):
            self._command_completed(*finished)

    @staticmethod
    def _update_task(task, output, exit_code, ts) -> None:
        if isinstance(output, str):
            lines = [m.clean(s).strip() for s in m._ANSI.sub("", output).splitlines() if m.clean(s).strip()]
            if lines:
                task.last_line = lines[-1][:500]
            task.output_size += len(output.encode("utf-8"))
            task.output_mtime = ts
        if isinstance(exit_code, int) and not isinstance(exit_code, bool):
            task.exit_code = exit_code
            task.status = "completed" if exit_code == 0 else "failed"
            task.ended = ts
            task.log_path, task.log_line, task.log_mtime = "", "", None

    def _command_completed(self, item, ts) -> None:
        if not isinstance(item, dict) or item.get("type") != "CommandExecution":
            return
        self._recover_plan(item.get("command"), item.get("aggregated_output"), item.get("exit_code"), ts)
        duration = item.get("duration") or {}
        seconds = duration.get("secs") if isinstance(duration, dict) else None
        nanos = duration.get("nanos", 0) if isinstance(duration, dict) else 0
        children = cli_children(
            item.get("command"),
            item.get("aggregated_output"),
            cwd=m._s(item.get("cwd")),
            completed=ts,
            duration=seconds or 0,
        )
        self.cli_child_ids.update(children)
        sid = str(item.get("process_id") or "")
        task = self._tasks.get(sid)
        started = task.started if task is not None else None
        if started is None and ts is not None and isinstance(seconds, (int, float)) and 0 <= seconds < 86400:
            subsecond = nanos / 1e9 if isinstance(nanos, int) and 0 <= nanos < 1e9 else 0
            started = ts - timedelta(seconds=seconds + subsecond)
        self.history.cli(children, started)
        if task is not None:
            task.description = m.first_line(item.get("command"), 120) or task.description
            self._update_task(task, item.get("aggregated_output"), item.get("exit_code"), ts)
        elif sid:
            self._completed_commands[sid] = (item, ts)

    def _recover_plan(self, command, output, exit_code, at) -> None:
        record = _plan_receipt(command, output, exit_code, self.session_id)
        if record is not None and at is not None:
            updated = m.parse_ts(record.get("updated_at"))
            if updated is not None and updated <= at:
                self._record_explicit(record, baseline=False)

    def _record_explicit(self, record, *, baseline: bool) -> None:
        at = m.parse_ts(record.get("updated_at"))
        if at is None:
            return
        steps = [m.PlanStep(item["step"], item["status"], m._s(item.get("id"))) for item in record["plan"]]
        revision = Revision(f"explicit:{record['revision']}", at, steps, explicit=True, baseline=baseline)
        if not self._assign_explicit(revision):
            pending = self._unscoped_plans
            if revision.key not in pending or not baseline:
                pending[revision.key] = revision
            if len(pending) > 100:
                del pending[next(iter(pending))]

    def _assign_explicit(self, revision: Revision) -> bool:
        request = self.history.request_at(revision.at)
        if request is None:
            return False
        self.history.plan(request, revision)
        return True

    def merge_events(self) -> None:
        events = self._own_events + [e for child in self.children for e in child._own_events]
        self.events = sorted(events, key=lambda e: e.ts)[-300:]

    def _plan_update(self, args: object) -> list[m.PlanStep] | None:
        if not isinstance(args, dict) or not isinstance(args.get("plan"), list):
            return
        steps = []
        for item in args["plan"]:
            if not isinstance(item, dict) or not isinstance(item.get("step"), str):
                return
            if item.get("status") not in ("pending", "in_progress", "completed"):
                return
            step = m.first_line(item["step"], 500)
            if not step:
                return
            steps.append(m.PlanStep(step, item["status"], m._s(item.get("id"))))
        self.plan_steps = steps
        self.plan_explanation = m.first_line(args.get("explanation"), 500)
        return steps

    def _native_update(self, args: object, ts: datetime | None, key: str) -> None:
        steps = self._plan_update(args)
        if steps is not None and ts is not None and (request := self.history.request_at(ts)) is not None:
            self.history.plan(request, Revision(key or f"{ts.isoformat()}:{self._history_seq}", ts, steps))

    def _feed(self, entry: dict) -> None:
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return
        kind, typ = entry.get("type"), payload.get("type")
        ts = m.parse_ts(entry.get("timestamp"))
        if kind not in ("turn_context", "event_msg", "response_item"):
            return
        self._history_seq += 1
        # Token/service records must not keep an otherwise silent session alive.
        activity = (
            kind == "turn_context"
            or (
                kind == "event_msg"
                and typ
                in (
                    "task_started",
                    "turn_started",
                    "task_complete",
                    "turn_complete",
                    "turn_aborted",
                    "agent_message",
                    "user_message",
                    "plan_update",
                )
            )
            or (
                kind == "response_item"
                and typ
                in ("function_call", "custom_tool_call", "function_call_output", "custom_tool_call_output", "message")
            )
        )
        if ts and activity:
            self.main.started = self.main.started or ts
            self.main.last_ts = ts
        if kind == "turn_context":
            self.main.model = m._s(payload.get("model")) or self.main.model
            self.info.cwd = m._s(payload.get("cwd")) or self.info.cwd
        elif kind == "event_msg":
            if ts is not None:
                self.history.event(payload, ts)
            if typ == "plan_update":
                self._native_update(payload, ts, m._s(payload.get("id")))
            if typ == "item_completed":
                self._command_completed(payload.get("item"), ts)
            if typ in ("task_started", "turn_started", "user_message"):
                self.info.status, self.info.since = m.BUSY, ts
            elif typ in ("task_complete", "turn_complete", "turn_aborted"):
                self.info.status, self.info.since = m.IDLE, ts
                text = m.first_line(payload.get("last_agent_message"), 120)
                if text:
                    self.main.last_action = m.Action("", text)
            elif typ == "agent_message":
                self.main.last_action = m.Action("", m.first_line(payload.get("message"), 120))
            elif typ == "token_count":
                info = payload.get("info")
                if isinstance(info, dict):
                    last, total = info.get("last_token_usage"), info.get("total_token_usage")
                    if isinstance(last, dict):
                        self.main.context_tokens = m._int(last.get("input_tokens"))
                    if isinstance(total, dict):
                        self.main.output_by_msg["codex"] = m._int(total.get("output_tokens"))
        elif kind == "response_item":
            if typ in ("function_call", "custom_tool_call"):
                self.info.status, self.info.since = m.BUSY, ts
                name = m._s(payload.get("name")) or "?"
                raw = payload.get("arguments") if typ == "function_call" else payload.get("input")
                try:
                    args = json.loads(raw) if isinstance(raw, str) else raw
                except (ValueError, RecursionError):
                    args = None
                short_name = name.rsplit(".", 1)[-1]
                if name in ("update_plan", "functions.update_plan"):
                    self._native_update(args, ts, m._s(payload.get("call_id")))
                if short_name in ("exec_command", "write_stdin", "exec", "wait"):
                    command_args = args if isinstance(args, dict) else {}
                    if short_name == "exec" and isinstance(raw, str):
                        command_args = {"_code_calls": code_mode_calls(raw)}
                    self._calls[m._s(payload.get("call_id"))] = (short_name, command_args, ts)
                if isinstance(args, dict):
                    text = next(
                        (
                            args[k]
                            for k in ("description", "cmd", "command", "file_path", "path", "query", "title", "target")
                            if args.get(k)
                        ),
                        "",
                    )
                else:
                    text = raw if typ == "custom_tool_call" else ""
                action = m.Action(name, m.first_line(text, 120))
                if name.startswith("mcp__"):
                    action = m.Action(m.describe_tool(name, args).tool, action.arg)
                self.main.tool_calls += 1
                self.main.last_action = action
                if ts:
                    self.main.tool_ts.append(ts)
                self._own_events.append(m.Event(ts or m.now(), self.main.label, "tool", action=action))
                self._own_events = self._own_events[-300:]
            elif typ in ("function_call_output", "custom_tool_call_output"):
                self._command_result(payload, ts)
            elif typ == "message" and payload.get("role") == "assistant":
                content = payload.get("content")
                if isinstance(content, list):
                    text = " ".join(m._raw(c.get("text")) for c in content if isinstance(c, dict))
                    if text:
                        self.main.last_action = m.Action("", m.first_line(text, 120))


def scan(cache: dict[Path, CodexWatch], within_sec: float, procs: m.ProcTable | None = None) -> dict[str, CodexWatch]:
    """Incrementally read recent rollouts and attach child threads to their parent session."""
    cutoff = m.now().timestamp() - within_sec
    files = []
    candidates = [p.pid for p in procs.procs.values() if p.name in ("codex", "codex.exe")] if procs else []
    opened = m.open_files(candidates) if candidates else {}
    writers = {os.path.realpath(path): pid for pid, fds in opened.items() for _, path in fds}
    all_paths = []
    try:
        all_paths = list((CODEX_DIR / "sessions").glob("*/*/*/rollout-*.jsonl"))
        for path in all_paths:
            if m._mtime(path) >= cutoff or os.path.realpath(path) in writers:
                files.append(path)
    except OSError:
        pass
    for path in files:
        try:
            if path not in cache:
                cache[path] = CodexWatch(path)
            watch = cache[path]
            watch.children.clear()
            watch.info.pid = writers.get(os.path.realpath(path), 0)
            watch.writer_alive = bool(watch.info.pid)
            m.Tracker.guard(watch, lambda watch=watch: watch.poll(expire=False))
            if watch.parent_id:
                parent = watch.parent_id.removeprefix("codex:")
                parent_path = next((p for p in all_paths if p.name.endswith(f"-{parent}.jsonl")), None)
                if parent_path and parent_path not in files:
                    files.append(parent_path)
        except (OSError, *m.RECORD_ERRORS):
            continue
    for path in set(cache) - set(files):
        del cache[path]
    refresh_processes(cache, procs)
    for watch in cache.values():
        watch.expire_tasks(m.now())
        watch.main.status = (
            m.RUNNING if (watch.status == m.BUSY and watch.info.alive) or watch._running_own() else m.DONE
        )
    watches = {w.session_id: w for w in cache.values()}
    for w in watches.values():
        w.subagents.clear()
        w.children.clear()
    roots = {}
    for sid, w in watches.items():
        root, seen = w, set()
        while root.parent_id in watches and root.parent_id not in seen:
            seen.add(root.session_id)
            root = watches[root.parent_id]
        if root is w or root.session_id in seen:
            roots[sid] = w
        else:
            root.subagents[w.transcript] = w.main
            root.children.append(w)
    # A parent may finish its own turn while a delegated thread continues.
    for w in roots.values():
        w.merge_events()
        w.procs = sorted([*w.procs, *(p for child in w.children for p in child.procs)], key=lambda p: -p.cpu)
        w.bg_agents = [a for a in w.subagents.values() if a.status == m.RUNNING]
        if w.bg_agents:
            w.info.alive = True
    return roots


def refresh_processes(cache: dict[Path, CodexWatch], procs: m.ProcTable | None) -> None:
    if procs is None:
        return
    candidates = {p.pid for w in cache.values() if w.info.pid for p in procs.descendants(w.info.pid)}
    candidates -= {os.getpid(), *(p.pid for p in procs.descendants(os.getpid()))}
    threads = process_threads(sorted(candidates))
    mapped: dict[tuple[Path, str], tuple[m.Proc, list[m.Proc]]] = {}
    claims: dict[int, list[tuple[Path, str]]] = {}
    for path, w in cache.items():
        descendants = {p.pid for p in procs.descendants(w.info.pid)} if w.info.pid else set()
        for task in w._running_own():
            for pid in descendants & candidates:
                p = procs.get(pid)
                if not p or not command_matches(w._commands.get(task.task_id) or task.description, p):
                    continue
                if pid in threads:
                    eligible = threads[pid] == w.session_id.removeprefix("codex:")
                else:
                    # SIP hides environments of macOS system binaries. A matching
                    # launch under the verified writer is usable only when unique.
                    eligible = bool(task.started and abs(procs.taken - p.elapsed - task.started.timestamp()) < 60)
                if eligible:
                    claims.setdefault(pid, []).append((path, task.task_id))
    for path, w in cache.items():
        w.procs = []
        for task in w._running_own():
            matches = [procs.procs[pid] for pid, owners in claims.items() if owners == [(path, task.task_id)]]
            nested = {p.pid for match in matches for p in procs.descendants(match.pid)}
            matches = [p for p in matches if p.pid not in nested]
            if len(matches) == 1:
                shell = matches[0]
                live = [p for p in procs.descendants(shell.pid) if "<defunct>" not in p.args]
                parents = {p.ppid for p in live}
                leaves = [p for p in live if p.pid not in parents] or [shell]
                leaf = max(leaves, key=lambda p: p.cpu)
                w.procs.append(leaf)
                w._task_pids[task.task_id] = {
                    p.pid: (m.proc_start_ticks(p.pid), procs.taken - p.elapsed) for p in (shell, leaf)
                }
                w._observed[task.task_id] = m.now()
                mapped[path, task.task_id] = (leaf, [shell, *live])
            elif task.task_id in w._task_pids and not any(
                m.pid_alive(pid, datetime.fromtimestamp(started, timezone.utc), procs, ticks)
                for pid, (ticks, started) in w._task_pids[task.task_id].items()
            ):
                task.status, task.ended = "stale", m.now()
                task.log_path, task.log_line, task.log_mtime = "", "", None
        w.procs.sort(key=lambda p: -p.cpu)
    files = m.open_files({p.pid for _, group in mapped.values() for p in group}) if mapped else {}
    for (path, sid), (leaf, _) in mapped.items():
        task = cache[path]._tasks[sid]
        output = next((name for fd, name in files.get(leaf.pid, ()) if fd in (1, 2)), "")
        task.log_path, task.log_line, task.log_mtime = output, "", None
        if output and (got := m.last_output_line(Path(output))):
            task.log_line, _, task.log_mtime = got
