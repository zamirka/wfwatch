"""Read-only views of a selected request for the existing graph and cards."""

from __future__ import annotations

from copy import copy
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from . import model as m
from .history import Request, Revision
from .history_stage import StepKey, stage_at
from .i18n import t as tr

ALL_AGENTS = ":all-agents:"


class RequestView(m.SessionWatch):
    def __init__(
        self,
        source: m.SessionWatch,
        request: Request,
        plan: Revision | None,
        *,
        live: bool,
        stage_key: StepKey | None = None,
    ):
        at = m.now()
        if plan is not None:
            at = plan.at
        elif request.ended is not None:
            at = request.ended
        elif not live:
            at = max(
                [
                    request.started,
                    *(p.at for p in request.revisions.values()),
                    *((w.ended or w.observed or w.started) for w in request.work.values()),
                ],
            )
        plans = []
        for revision in request.plans():
            if revision.at > at:
                break
            plans.append(revision)
            if revision is plan:
                break
        self.plan = plans[-1] if plans else None
        self.stage = stage_at(plans, stage_key, at) if stage_key is not None else None
        if self.stage is not None:
            live &= self.stage.step.status == "in_progress"
            if live and self.stage.observed_since is not None:
                self.stage = replace(
                    self.stage,
                    windows=((self.stage.observed_since, at),),
                    state="history.stage_live_partial",
                )
        self.at = at
        info = copy(source.info)
        info.started_at = request.started
        info.since = request.started
        info.status = source.status if live else m.IDLE
        super().__init__(source.session_id, source.transcript, info)
        self.cwd = source.cwd
        self.request = request
        self.live = live
        self.plan_steps = list(self.plan.steps if self.plan else ())
        self.plan_read_error = getattr(source, "plan_read_error", False) if live else False
        self.plan_missing = "history.plan_unavailable" if request.plan_unknown else "history.no_plan"
        self._background = {}
        self.main.started = request.started
        self.main.last_ts = at
        self._own_work(source)
        running = source.history.running if live and source.history is not None else set()
        for work, start, end in self._work_periods(running):
            ended = work.ended is not None and work.ended <= end
            still_working = (work.ended is not None and work.ended > end) or (
                work.observed is not None and work.observed >= end
            )
            if live and end == at and not ended:
                still_working = (
                    work.child in running
                    or work.observed is not None
                    and (at - work.observed).total_seconds() < source.SUB_ACTIVE_SEC
                )
            tools = [stamp for stamp in work.tools if start <= stamp <= end]
            last_seen = end if still_working else max(start, work.observed or start)
            agent = m.Agent(
                work.child,
                work.label,
                "",
                self.main.tail,
                status=work.status if ended else m.RUNNING if still_working else "unknown",
                started=start,
                last_ts=work.ended if ended else last_seen,
                model=work.model,
                tool_calls=len(tools),
                tool_ts=tools,
            )
            agent.history_cutoff = end if self.stage is not None else None
            if work.ended is not None and not ended:
                agent.history_note = tr(
                    "history.late",
                    status=tr(f"status.{work.status}"),
                    time=work.ended.astimezone().strftime("%H:%M"),
                )
            elif not ended and not still_working:
                agent.history_note = tr("history.outcome_unknown")
            self.subagents[Path(str(len(self.subagents)))] = agent
        # An archived running node shows its recorded state, even though its view never animates.
        self.bg_agents = self.running_subagents() if live else []

    @property
    def stage_waiting(self) -> bool:
        return self.stage is not None and self.stage.step.status == "pending"

    def _own_work(self, source: m.SessionWatch) -> None:
        if self.stage_waiting:
            return
        windows = self.stage.windows if self.stage is not None else ((self.request.started, self.at),)
        if not windows:
            return

        def contains(at: datetime) -> bool:
            return any(start <= at < end for start, end in windows)

        self.events = [event for event in source.own_events() if contains(event.ts)]
        if self.live:
            self.main = copy(source.main)
            self.procs, self.redirects = source.procs, source.redirects
            self._background = {
                task.task_id: task for task in source.bg_map().values() if task.started and contains(task.started)
            }
        self.main.started = windows[0][0]
        self.main.tool_ts = [stamp for stamp in source.main.tool_ts if contains(stamp)]
        self.main.tool_calls = len(self.main.tool_ts)
        if self.main.last_ts is None or not contains(self.main.last_ts):
            last = self.events[-1] if self.events else None
            self.main.last_ts = last.ts if last is not None else self.main.started
            self.main.last_action = last.action if last is not None else None

    def _work_periods(self, running: set[str]):
        stage = self.stage
        for work in self.request.work.values():
            if work.started > self.at:
                continue
            if stage is None or (stage.phase and work.phase == stage.phase):
                yield work, work.started, self.at
            elif stage is not None:
                witnessed = max(at for at in (work.started, work.observed, work.ended, *work.tools) if at is not None)
                if work.ended is None and work.child in running:
                    witnessed = self.at
                for start, end in stage.windows:
                    if start < end and work.started < end and (work.started >= start or witnessed > start):
                        yield work, max(start, work.started), end

    def bg_map(self):
        return self._background


def recorded_session(session: str, title: str, project: str) -> m.SessionWatch:
    client, separator, _ = session.partition(":")
    info = m.SessionInfo(session, name=title, cwd=project, entrypoint=client if separator else "Claude Code")
    return m.SessionWatch(session, Path("."), info)
