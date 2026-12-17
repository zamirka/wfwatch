"""Recorded requests and the evidence behind their plans and agent graphs."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from . import model as m


@dataclass(frozen=True)
class Revision:
    key: str
    at: datetime
    steps: list[m.PlanStep]
    explicit: bool = False
    baseline: bool = False  # a recovered checklist with no preceding revisions


@dataclass
class Work:
    key: str
    child: str
    label: str
    started: datetime
    ended: datetime | None = None
    status: str = ""
    observed: datetime | None = None
    model: str = ""
    tools: list[datetime] = field(default_factory=list)
    phase: str = ""

    def finish(self, at: datetime, status: str) -> bool:
        if at < self.started or (self.ended is not None and self.ended <= at):
            return False
        self.ended, self.status = at, status
        return True


@dataclass
class Request:
    key: str
    started: datetime
    title: str = ""
    ended: datetime | None = None
    outcome: str = ""
    revisions: dict[str, Revision] = field(default_factory=dict)
    work: dict[str, Work] = field(default_factory=dict)
    plan_unknown: bool = False

    def plans(self) -> list[Revision]:
        ordered = sorted(self.revisions.values(), key=lambda p: p.at)
        # Once an explicit plan exists for this request it takes precedence over native updates.
        explicit = False
        visible = []
        for plan in ordered:
            if plan.explicit or not explicit:
                visible.append(plan)
                explicit |= plan.explicit
        return visible

    def close(self, at: datetime, outcome: str) -> None:
        if at >= self.started and (self.ended is None or self.outcome == "unknown"):
            self.ended, self.outcome = at, outcome

    def merge(self, other: Request) -> None:
        """Combine independently observed evidence without dropping history already on disk."""
        self.title = other.title or self.title
        self.plan_unknown |= other.plan_unknown
        if other.ended is not None:
            self.close(other.ended, other.outcome)
        for revision in other.revisions.values():
            self.save_revision(revision)
        for key, work in other.work.items():
            previous = self.work.get(key)
            if previous is None:
                self.work[key] = work
                continue
            if work.label != work.child:
                previous.label = work.label
            if work.ended is not None:
                previous.finish(work.ended, work.status)
            if work.observed and (previous.observed is None or work.observed > previous.observed):
                previous.observed = work.observed
            previous.model = work.model or previous.model
            previous.phase = work.phase or previous.phase
            previous.tools = _tool_times(previous.tools, work.tools)

    def save_revision(self, revision: Revision) -> bool:
        previous = self.revisions.get(revision.key)
        if previous == revision or (previous is not None and not previous.baseline and revision.baseline):
            return False
        self.revisions[revision.key] = revision
        return True


class Timeline:
    """One provider session. Adapters only add evidence to its requests."""

    def __init__(self) -> None:
        self.requests: dict[str, Request] = {}
        self.current: Request | None = None
        self.dirty: set[str] = set()
        self.by_child: dict[str, list[tuple[Request, Work]]] = {}
        self.agent_ends: list[tuple[datetime, str]] = []
        self.running: set[str] = set()

    def start(self, key: str, at: datetime, title: str = "") -> Request:
        if self.current and self.current.key != key and self.current.ended is None:
            self.close(self.current, at, "unknown")
        self.current = self.requests.setdefault(key, Request(key, at))
        self.title(self.current, title)
        self.dirty.add(key)
        return self.current

    def title(self, request: Request, title: str) -> None:
        if title and not request.title:
            request.title = m.first_line(title, 100)
            self.dirty.add(request.key)

    def close(self, request: Request, at: datetime, outcome: str = "done") -> None:
        before = (request.ended, request.outcome)
        request.close(at, outcome)
        if before != (request.ended, request.outcome):
            self.dirty.add(request.key)

    def request_at(self, at: datetime) -> Request | None:
        return next(
            (r for r in reversed(self.requests.values()) if r.started <= at and (r.ended is None or at <= r.ended)),
            None,
        )

    def plan(self, request: Request, revision: Revision) -> None:
        if request.save_revision(revision):
            self.dirty.add(request.key)

    def launch(self, request: Request, key: str, child: str, at: datetime, label: str = "", *, phase: str = "") -> None:
        if key in request.work or not child:
            return
        work = Work(key, child, m.first_line(label, 100) or child, at, phase=phase)
        request.work[key] = work
        self.by_child.setdefault(child, []).append((request, work))
        self.dirty.add(request.key)

    def describe_agent(self, child: str, title: str) -> None:
        title = m.first_line(title, 100)
        for request, work in self.by_child.get(child, ()):
            if title and work.label == work.child:
                work.label = title
                self.dirty.add(request.key)

    def finish_agent(self, child: str, at: datetime, status: str) -> None:
        matching = [(r, w) for r, w in self.by_child.get(child, ()) if w.started <= at]
        if matching:
            request, work = max(matching, key=lambda pair: pair[1].started)
            if work.finish(at, status):
                self.dirty.add(request.key)

    def observe_agent(self, child: str, agent: m.Agent, ends=()) -> None:
        jobs = sorted(self.by_child.get(child, ()), key=lambda pair: pair[1].started)
        if not jobs:
            return
        if agent.status == m.RUNNING:
            self.running.add(child)
        else:
            self.running.discard(child)
        # A child can service several requests. Its own events are clipped to each assignment.
        for at, status in ends:
            self.finish_agent(child, at, status)
        self.describe_agent(child, agent.label)
        for i, (request, work) in enumerate(jobs):
            following = jobs[i + 1][1].started if i + 1 < len(jobs) else None
            until = min(at for at in (work.ended, following, m.now()) if at is not None)
            times = _tool_times(work.tools, (at for at in agent.tool_ts if work.started <= at < until))
            seen = max(
                (at for at in (work.observed, agent.last_ts, *times) if at and work.started <= at <= until),
                default=work.observed,
            )
            model = agent.model or work.model
            if (times, seen, model) != (work.tools, work.observed, work.model):
                work.tools, work.observed, work.model = times, seen, model
                self.dirty.add(request.key)

    def include_children(self, child: str, delegated: Timeline) -> set[str]:
        assignments = sorted(self.by_child.get(child, ()), key=lambda pair: pair[1].started)
        discovered = set()
        for i, (root, parent) in enumerate(assignments):
            following = assignments[i + 1][1].started if i + 1 < len(assignments) else None
            for request in delegated.requests.values():
                for work in request.work.values():
                    if (
                        work.child == child
                        or work.started < parent.started
                        or parent.ended is not None
                        and work.started > parent.ended
                        or following is not None
                        and work.started >= following
                    ):
                        continue
                    key = f"{parent.key}/{work.key}"
                    self.launch(root, key, work.child, work.started, work.label)
                    if work.ended is not None and root.work[key].finish(work.ended, work.status):
                        self.dirty.add(root.key)
                    discovered.add(work.child)
        return discovered


def _tool_times(existing, new) -> list[datetime]:
    return sorted(set(existing).union(new))[-512:]


def _dt(value: str | None) -> datetime | None:
    return m.parse_ts(value)


def _decode(raw: str) -> Request:
    data = json.loads(raw)
    request = Request(
        data["key"],
        _dt(data["started"]),
        data["title"],
        _dt(data["ended"]),
        data["outcome"],
        plan_unknown=data.get("plan_unknown", False),
    )
    explicit_seen = False
    for k, item in data["revisions"].items():
        steps = [m.PlanStep(**row) for row in item["steps"]]
        baseline = item.get("baseline", item["explicit"] and not explicit_seen)
        request.revisions[k] = Revision(k, _dt(item["at"]), steps, item["explicit"], baseline)
        explicit_seen |= item["explicit"]
    for k, item in data["work"].items():
        request.work[k] = Work(
            k,
            item["child"],
            item["label"],
            _dt(item["started"]),
            _dt(item["ended"]),
            item["status"],
            _dt(item.get("observed")),
            item.get("model", ""),
            [_dt(at) for at in item.get("tools", [])],
            item.get("phase", ""),
        )
    return request


def database_path() -> Path:
    path = os.environ.get("WFWATCH_HISTORY_DB") or Path.home() / ".local/share/wfwatch/history.sqlite3"
    return Path(path).expanduser()


class Archive:
    """Local request archive. Each write merges evidence inside a single transaction."""

    def __init__(self, path: Path | None = None):
        self.path = path or database_path()

    def save(self, session: str, title: str, project: str, timeline: Timeline) -> None:
        if not timeline.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # SQLite inherits the main file mode for its rollback journal.
        fd = os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=1.5)) as db, db:
            db.execute("begin immediate")
            db.execute(
                "create table if not exists request ("
                "session text, id text, title text, project text, started text, data text,"
                "primary key (session,id))"
            )
            for key in timeline.dirty:
                request = timeline.requests[key]
                row = db.execute("select data from request where session=? and id=?", (session, key)).fetchone()
                if row:
                    stored = _decode(row[0])
                    stored.merge(request)
                    request = stored
                db.execute(
                    "insert or replace into request values (?, ?, ?, ?, ?, ?)",
                    (
                        session,
                        key,
                        title,
                        project,
                        request.started.isoformat(),
                        json.dumps(asdict(request), ensure_ascii=False, default=datetime.isoformat),
                    ),
                )
        timeline.dirty.clear()

    def requests(self, session: str) -> list[Request]:
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.5)) as db:
            rows = db.execute("select data from request where session=? order by started, id", (session,))
            return [_decode(row[0]) for row in rows]

    def sessions(self) -> list[tuple[str, str, str]]:
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.5)) as db:
            return list(db.execute("select session, max(title), max(project) from request group by session"))
