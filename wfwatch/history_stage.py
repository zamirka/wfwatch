"""Find the observed windows of a checklist step without guessing identity across edits."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from .history import Revision
from .model import PlanStep

StepKey = tuple[str, str]
Window = tuple[datetime, datetime]


def step_keys(revision: Revision) -> list[StepKey]:
    keys = [("id", step.key) if step.key else ("text", step.step) for step in revision.steps]
    counts = Counter(keys)
    return [key if counts[key] == 1 else ("row", f"{revision.key}:{i}") for i, key in enumerate(keys)]


def early_completions(revision: Revision) -> set[StepKey]:
    """Explicit wfwatch plans are ordered. Keep the recorded outcome and flag the ordering."""
    completed = set()
    if revision.explicit:
        unfinished = False
        for key, step in zip(step_keys(revision), revision.steps, strict=True):
            if step.status == "completed":
                if unfinished:
                    completed.add(key)
            else:
                unfinished = True
    return completed


@dataclass(frozen=True)
class Stage:
    step: PlanStep
    windows: tuple[Window, ...]
    state: str
    phase: str = ""
    observed_since: datetime | None = None


def stage_at(plans: list[Revision], key: StepKey, cutoff: datetime) -> Stage | None:
    available = [plan for plan in plans if plan.at <= cutoff]
    if not available:
        return None
    latest = available[-1]
    current = dict(zip(step_keys(latest), latest.steps, strict=True)).get(key)
    if current is None:
        return None
    present = [dict(zip(step_keys(plan), plan.steps, strict=True)).get(key) for plan in available]
    if current.status == "pending":
        prior = False
        for step in present:
            if step is None:
                prior = False
            elif step.status != "pending":
                prior = True
        return Stage(current, (), "history.stage_paused" if prior else "history.stage_pending")
    if key[0] == "id" and current.key.startswith("workflow:"):
        return Stage(current, (), "history.stage_phase", current.key)
    if key[0] == "row":
        return Stage(current, (), "history.stage_unknown")
    windows = []
    opened = None
    observed = None
    for revision, step in zip(available, present, strict=True):
        if step is None:
            # In a new plan the same wording may denote new work.
            windows.clear()
            opened = None
            observed = None
        elif step.status == "in_progress":
            if observed is None:
                observed = revision.at
                if not revision.baseline:
                    opened = revision.at
        else:
            if opened is not None:
                windows.append((opened, revision.at))
                opened = None
            observed = None
    if opened is not None:
        windows.append((opened, cutoff))
    if windows:
        return Stage(current, tuple(windows), "history.stage_interval")
    return Stage(current, (), "history.stage_unknown", observed_since=observed)
