"""Turn boundaries and launch identities recorded by the three supported clients."""

from __future__ import annotations

import re
from bisect import bisect_right
from datetime import datetime
from pathlib import Path

from . import model as m
from .history import Request, Revision, Timeline


def outcome(value) -> str:
    if isinstance(value, dict):
        value = next(iter(value), "")
    value = m._s(value).lower()
    if value in ("completed", "succeeded", "done"):
        return m.DONE
    if value in ("failed", "error"):
        return m.FAILED
    if value in ("aborted", "interrupted", "shutdown", "cancelled", "killed"):
        return m.STALE
    return ""


def text_content(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return next(
            (
                part["text"]
                for part in content
                if isinstance(part, dict)
                and part.get("type") in ("text", "input_text")
                and isinstance(part.get("text"), str)
            ),
            "",
        )
    return ""


class CodexHistory(Timeline):
    def event(self, payload: dict, at: datetime) -> None:
        kind, key = payload.get("type"), m._s(payload.get("turn_id"))
        if kind in ("task_started", "turn_started") and key:
            self.start(key, at)
        elif kind in ("task_complete", "turn_complete", "turn_aborted"):
            state = m.STALE if kind == "turn_aborted" else m.DONE
            self.agent_ends.append((at, state))
            request = self.requests.get(key) if key else self.current
            if request is not None:
                self.close(request, at, state)
        elif kind == "user_message" and self.current:
            self.title(self.current, m._s(payload.get("message")))
        elif kind == "item_completed" and isinstance(item := payload.get("item"), dict):
            if item.get("type") == "UserMessage" and self.current:
                self.title(self.current, text_content(item.get("content")))
            if item.get("type") == "CollabAgentToolCall":
                self._collab(item, self.requests.get(key) if key else self.request_at(at), at)

    def _collab(self, item: dict, request: Request | None, at: datetime) -> None:
        name, call = item.get("tool"), m._s(item.get("id"))
        receivers = item.get("receiver_thread_ids")
        agents = item.get("receiver_agents")
        labels = (
            {
                m._s(agent.get("thread_id")): m._s(agent.get("agent_nickname"))
                for agent in agents
                if isinstance(agent, dict)
            }
            if isinstance(agents, list)
            else {}
        )
        if (
            request
            and call
            and isinstance(receivers, list)
            and item.get("status") == "completed"
            and name in ("spawn_agent", "send_input", "resume_agent")
        ):
            for child in receivers:
                if isinstance(child, str):
                    self.launch(request, f"{call}:{child}", "codex:" + child, at, labels.get(child, ""))
        states = item.get("agents_states")
        if isinstance(states, dict):
            for child, value in states.items():
                if status := outcome(value):
                    self.finish_agent("codex:" + child, at, status)

    def cli(self, children: set[str], at: datetime | None) -> None:
        if at is not None and (request := self.request_at(at)) is not None:
            for child in sorted(children):
                self.launch(request, "cli:" + child, child, at)


class ClaudeHistory(Timeline):
    def __init__(self, path: Path):
        super().__init__()
        self.tail = m.Tail(
            path,
            needles=(b'"user"', b'"assistant"', b'"turn_duration"', b"<task-notification>"),
            skip_prefixes=m._API_LINES,
        )
        self.chains: dict[str, Request] = {}
        self.calls: dict[str, tuple[Request, datetime, str, dict]] = {}
        self.workflows: dict[str, dict[str, Request]] = {}
        self._ends: dict[str, tuple[datetime, str]] = {}
        self._agent_logs: dict[str, m.Agent] = {}
        self._workflow_logs: dict[str, m.Run] = {}

    def poll(self) -> None:
        records = self.tail.read()
        if self.tail.reset:
            tail = self.tail
            tail.reset = False
            self.__init__(tail.path)
            self.tail = tail
        for record in records:
            try:
                self._record(record)
            except m.RECORD_ERRORS:
                continue

    def _record(self, record: dict) -> None:
        at = m.parse_ts(record.get("timestamp"))
        if at is None or record.get("isSidechain"):
            return
        kind, key = record.get("type"), m._s(record.get("uuid"))
        parts = m._content(record)
        notice = m._notice_text(record)
        if notice:
            if (block := m._BLOCK.match(notice)) is not None:
                body = block[1]
                summary = m._TAG["summary"].search(body)
                status, child = m._TAG["status"].search(body), m._TAG["task-id"].search(body)
                if (
                    child
                    and status
                    and not (summary and m._WAITS_ON_WORK.search(summary[1]))
                    and (state := outcome(status[1].strip()))
                ):
                    task = child[1].strip()
                    self._ends.setdefault(task, (at, state))
                    self.finish_agent(task, at, state)
            return
        inherited = self.chains.get(m._s(record.get("parentUuid")))
        request = inherited or self.request_at(at)
        if kind == "user":
            results = [p for p in parts if isinstance(p, dict) and p.get("type") == "tool_result"]
            if results:
                self._results(record, results, at)
            elif key and self._is_prompt(record):
                message = record.get("message") or {}
                request = self.start(key, at, text_content(message.get("content")))
        elif kind == "assistant" and request is not None:
            for part in parts:
                if isinstance(part, dict) and part.get("type") == "tool_use" and (call := m._s(part.get("id"))):
                    inp = part.get("input")
                    self.calls[call] = (request, at, m._s(part.get("name")), inp if isinstance(inp, dict) else {})
        elif kind == "system" and record.get("subtype") == "turn_duration" and request is not None:
            self.close(request, at)
        if request is not None and key:
            self.chains[key] = request

    @staticmethod
    def _is_prompt(record: dict) -> bool:
        if record.get("isMeta") or record.get("isCompactSummary") or "toolUseResult" in record:
            return False
        msg = record.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "user":
            return False
        origin = record.get("origin")
        if isinstance(origin, dict) and origin.get("kind") in ("task-notification", "agent", "system"):
            return False
        content = msg.get("content")
        text = text_content(content).lstrip()
        if text.startswith(("<system-reminder>", "<task-notification>", "<local-command-", "<command-")):
            return False
        return bool(text or isinstance(content, list) and content)

    def _results(self, record: dict, parts: list[dict], at: datetime) -> None:
        metadata = record.get("toolUseResult")
        metadata = metadata if isinstance(metadata, dict) and len(parts) == 1 else {}
        for part in parts:
            call = m._s(part.get("tool_use_id"))
            linked = self.calls.pop(call, None)
            if linked is None or part.get("is_error"):
                continue
            request, started, tool, inp = linked
            if tool in ("Agent", "Task") and (child := m._s(metadata.get("agentId"))):
                label = m._s(metadata.get("description") or inp.get("description"))
                self.launch(request, call, child, started, label)
                if child in self._ends:
                    self.finish_agent(child, *self._ends[child])
                if metadata.get("isAsync") is not True:
                    self.finish_agent(child, at, outcome(metadata.get("status")) or m.DONE)
            if metadata.get("taskType") == "local_workflow":
                run_id, task_id = m._s(metadata.get("runId")), m._s(metadata.get("taskId"))
                if run_id and task_id:
                    self.workflows.setdefault(run_id, {})[task_id] = request
            if tool == "TodoWrite" and isinstance(items := inp.get("todos"), list):
                steps = [
                    m.PlanStep(m.first_line(item["content"], 500), item["status"], m._s(item.get("id")))
                    for item in items
                    if isinstance(item, dict)
                    and isinstance(item.get("content"), str)
                    and item.get("status") in ("pending", "in_progress", "completed")
                ]
                if len(steps) == len(items):
                    self.plan(request, Revision(call, at, steps))

    def archived_agents(self, live_agents: dict[str, m.Agent]) -> None:
        root = self.tail.path.with_suffix("") / "subagents"
        for child in self.by_child:
            if child in live_agents:
                self.observe_agent(child, live_agents[child])
                continue
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", child):
                continue
            path = root / f"agent-{child}.jsonl"
            if child not in self._agent_logs:
                if not path.is_file():
                    continue
                label = self.by_child[child][0][1].label
                self._agent_logs[child] = m.Agent(child, label, "", m.Tail(path), status=m.DONE)
            agent = self._agent_logs[child]
            entries = agent.tail.read()
            if agent.tail.reset:
                agent.tail.reset = False
                agent.reset_stats()
            m.feed_agent(agent, entries)
            self.observe_agent(child, agent)

    def archived_workflows(self, live_runs: dict[str, m.Run], log: m.SessionLog) -> None:
        root = self.tail.path.with_suffix("") / "subagents" / "workflows"
        for key in self.workflows:
            if key in live_runs:
                self.workflow(live_runs[key])
                continue
            if not re.fullmatch(r"wf_[a-zA-Z0-9_-]+", key):
                continue
            if key not in self._workflow_logs:
                if not (root / key / "journal.jsonl").is_file():
                    continue
                self._workflow_logs[key] = m.Run(root / key, log=log)
            run = self._workflow_logs[key]
            run.poll()
            self.workflow(run)

    def workflow(self, run: m.Run) -> None:
        requests = self.workflows.get(run.run_id)
        if not requests or not run.launches:
            return
        starts = [at for at, _ in run.launches]
        for agent in run.agents.values():
            if agent.started is None:
                continue
            i = max(0, bisect_right(starts, agent.started) - 1)
            request = requests.get(run.launches[i][1])
            if request is None:
                continue
            child = f"{run.run_id}:{agent.agent_id}"
            phase = f"workflow:{task_id}:{agent.phase}" if agent.phase and (task_id := run.launches[i][1]) else ""
            self.launch(request, child, child, agent.started, agent.label, phase=phase)
            if agent.last_ts and agent.journal_status in (m.DONE, m.FAILED):
                self.finish_agent(child, agent.last_ts, agent.journal_status)
            self.observe_agent(child, agent)
        for task_id, request in requests.items():
            peers = [a for a in run.agents.values() if f"{run.run_id}:{a.agent_id}" in request.work]
            marks = sorted({at for a in peers for at in (a.started, a.last_ts) if at is not None})
            if (end := run.notices.get(task_id)) is not None:
                marks.append(end[0])
            phases = list(dict.fromkeys(run.script_phases + [a.phase for a in peers if a.phase]))
            previous = None
            for at in sorted(set(marks)):
                if request.ended and at > request.ended:
                    break
                steps = []
                for phase in phases:
                    group = [a for a in peers if a.phase == phase and a.started and a.started <= at]
                    status = "pending"
                    if group:
                        finished = all(a.journal_status == m.DONE and a.last_ts and a.last_ts <= at for a in group)
                        status = "completed" if finished else "in_progress"
                    steps.append(m.PlanStep(phase, status, f"workflow:{task_id}:{phase}"))
                if steps and steps != previous:
                    self.plan(request, Revision(f"{task_id}:{at.isoformat()}", at, steps))
                    previous = steps


class OpenCodeHistory(Timeline):
    def __init__(self):
        super().__init__()
        self._user_keys: list[tuple[int, str]] = []
        self._digest: dict[str, int] = {}
        self._ends: dict[str, tuple[datetime, str]] = {}
        self._agent_calls: dict[tuple[str, str], str] = {}
        self._confirmed: set[tuple[str, str]] = set()

    def apply(self, rows, todo_steps, part_time) -> None:
        for row in rows:
            if not row.created or self._digest.get(row.id) == row.digest:
                continue
            self._digest[row.id] = row.digest
            try:
                self._row(row, todo_steps, part_time)
            except m.RECORD_ERRORS:
                continue

    def _row(self, row, todo_steps, part_time) -> None:
        at = row.created
        if row.type == "user":
            if row.id not in self.requests:
                self.start(row.id, at, m._s(row.data.get("text")))
                self._user_keys.append((row.seq, row.id))
                self._user_keys.sort()
            return
        i = bisect_right(self._user_keys, (row.seq, "")) - 1
        request = self.requests.get(self._user_keys[i][1]) if i >= 0 else None
        if row.type == "idle":
            state = outcome(row.data.get("outcome")) or m.DONE
            self.agent_ends.append((at, state))
            if request:
                self.close(request, at, state)
        elif row.type == "assistant" and request:
            self._assistant(request, row, todo_steps, part_time)
        elif row.type == "synthetic" and isinstance(metadata := row.data.get("metadata"), dict):
            if metadata.get("source") == "subagent" and (child := m._s(metadata.get("childID"))):
                state = outcome(metadata.get("state"))
                if state:
                    self._ends[child] = (at, state)
                    self.finish_agent("opencode:" + child, at, state)

    def _assistant(self, request: Request, row, todo_steps, part_time) -> None:
        parts = row.data.get("content")
        if not isinstance(parts, list):
            return
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "tool":
                continue
            state = part.get("state")
            call = m._s(part.get("id"))
            if not isinstance(state, dict) or not call or state.get("status") in ("streaming", "error", "failed"):
                continue
            inp, metadata = state.get("input"), state.get("metadata")
            inp = inp if isinstance(inp, dict) else {}
            if part.get("name") == "todowrite" and state.get("status") == "completed":
                steps = todo_steps(inp.get("todos"))
                if steps is not None:
                    applied = part_time(part, "completed") or part_time(part, "ran") or row.created
                    self.plan(request, Revision(call, max(row.created, applied), steps))
            if (
                part.get("name") in ("subagent", "task")
                and isinstance(metadata, dict)
                and (child := m._s(metadata.get("sessionID")))
            ):
                label = m._s(inp.get("description") or inp.get("agent"))
                self.subagent(request, child, row.created, label, call)
                if child in self._ends:
                    self.finish_agent("opencode:" + child, *self._ends[child])

    def subagent(self, request: Request, child: str, at: datetime, label: str, call: str = "") -> None:
        identity = "opencode:" + child
        key = identity
        if call:
            request_child = (request.key, child)
            assigned = identity if request_child not in self._confirmed else call
            key = self._agent_calls.setdefault((request.key, call), assigned)
            self._confirmed.add(request_child)
        self.launch(request, key, identity, at, label)
