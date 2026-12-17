"""Archived plans and agent work through the normal tracker and app paths."""

import json
from datetime import timedelta
from io import StringIO

from rich.console import Console
from test_codex import append, rollout, row
from test_codex_plan import text

from wfwatch import cli, codex, model, plans, theme
from wfwatch.history_tree import HistoryTree
from wfwatch.history_view import RequestView

SID = "12345678-1234-4234-8234-123456789abc"


def codex_event(kind, key, at, **extra):
    return row("event_msg", {"type": kind, "turn_id": key, **extra}, at)


def collab(key, at, child, nickname, *, action="spawn_agent", state="running"):
    item = {
        "type": "CollabAgentToolCall",
        "tool": action,
        "id": f"{action}-{child}",
        "status": "completed",
        "receiver_thread_ids": [child],
        "receiver_agents": [{"thread_id": child, "agent_nickname": nickname}],
        "agents_states": {child: state},
    }
    return codex_event("item_completed", key, at, item=item)


def test_codex_two_requests_and_revisions_in_tui(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "CODEX_DIR", tmp_path)
    root = rollout(tmp_path, SID)
    at = model.now() - timedelta(seconds=20)
    before, during, after = [at + timedelta(seconds=n) for n in (1, 3, 5)]
    append(
        root,
        codex_event("task_started", "first", at),
        codex_event("user_message", "first", at, message="Review schema"),
        codex_event("plan_update", "first", before, plan=[{"step": "First plan", "status": "pending"}]),
        collab("first", during, "child-a", "Schema reviewer"),
        codex_event("plan_update", "first", after, plan=[{"step": "Updated plan", "status": "completed"}]),
        codex_event("task_complete", "first", at + timedelta(seconds=6)),
        codex_event("task_started", "second", at + timedelta(seconds=7)),
        codex_event("user_message", "second", at + timedelta(seconds=7), message="Run tests"),
        collab("second", at + timedelta(seconds=8), "child-b", "Test runner"),
        collab("second", at + timedelta(seconds=9), "child-a", "Schema reviewer", action="wait", state="completed"),
    )
    tracker = model.Tracker()
    tracker.scan()
    app = cli.App(tracker, False)
    app.open("codex:" + SID)
    painter = app.current_session()
    assert isinstance(painter.s, RequestView)
    assert [a.label for a in painter.s.subagents.values()] == ["Test runner"]
    assert not painter.s.plan_steps

    app.on_key("h")
    assert "Review schema" in text(app.frame(24), width=80)
    app.on_key("down")
    app.on_key("enter")
    assert painter.request_id == "first"
    assert [p.step for p in painter.s.plan_steps] == ["Updated plan"]
    assert [a.label for a in painter.s.subagents.values()] == ["Schema reviewer"]
    assert next(iter(painter.s.subagents.values())).status == model.RUNNING  # as of parent completion
    assert "later" in next(iter(painter.s.subagents.values())).history_note
    app.on_key("[")
    app.on_key("[")
    assert [p.step for p in painter.s.plan_steps] == ["First plan"]
    assert not painter.s.subagents  # launch happened after this revision
    app.on_key("right")
    app.on_key("down")
    tracker.poll()
    assert painter.request_id == "first"
    for width, height in ((42, 12), (130, 32)):
        output = text(app.frame(height), width=width)
        assert "First plan" in output and "Revision" in output
    app.on_key("p")
    assert painter.plan_open
    app.on_key("esc")
    assert not painter.plan_open
    app.on_key("f")
    assert painter.request_id is None and painter.s.request.key == "second"

    root.unlink()
    reopened = model.Tracker()
    reopened.scan()
    archive_app = cli.App(reopened, False)
    archive_app.on_key("h")
    archive_app.on_key("enter")
    archive_app.on_key("down")
    archive_app.on_key("enter")
    archive_app.on_key("right")
    assert "Updated plan" in text(archive_app.frame(32), width=120)
    assert archive_app.current_session().s.request.key == "first"


def test_explicit_revisions_written_without_monitor_are_imported(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "CODEX_DIR", tmp_path)
    monkeypatch.setenv("CODEX_THREAD_ID", SID)
    root = rollout(tmp_path, SID)
    first = model.now() - timedelta(seconds=2)
    append(root, codex_event("task_started", "turn", first))
    assert cli.main(["plan", "set", "--approval", "go", "--step", "Check A"]) == 0
    assert cli.main(["plan", "step", "1", "in_progress", "--revision", "1"]) == 0
    assert cli.main(["plan", "step", "1", "completed", "--revision", "2"]) == 0
    append(root, codex_event("task_complete", "turn", model.now()))
    tracker = model.Tracker()
    tracker.scan()
    archive = tracker.archive.requests("codex:" + SID)
    assert [plan.steps[0].status for plan in archive[-1].plans()] == ["pending", "in_progress", "completed"]
    assert plans.read(SID)["revision"] == 3
    tracker.poll()
    assert len(tracker.archive.requests("codex:" + SID)[-1].plans()) == 3


def test_codex_nested_agents_stay_with_their_parent_request(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "CODEX_DIR", tmp_path)
    root = rollout(tmp_path, SID)
    child = rollout(tmp_path, "delegated", parent=SID)
    at = model.now() - timedelta(seconds=20)
    append(
        root,
        codex_event("task_started", "old", at),
        collab("old", at + timedelta(seconds=1), "delegated", "Lead"),
        codex_event("task_complete", "old", at + timedelta(seconds=4)),
        codex_event("task_started", "latest", at + timedelta(seconds=5)),
    )
    append(
        child,
        codex_event("task_started", "child-turn", at + timedelta(seconds=1)),
        collab("child-turn", at + timedelta(seconds=2), "nested", "Specialist"),
        codex_event("task_complete", "child-turn", at + timedelta(seconds=3)),
    )
    tracker = model.Tracker()
    tracker.scan()
    tracker.poll()
    old, latest = tracker.archive.requests("codex:" + SID)
    assert {work.label for work in old.work.values()} == {"Lead", "Specialist"}
    assert len(old.work) == 2 and not latest.work


def test_claude_links_delayed_tool_result_to_calling_request(claude_home):
    h = claude_home
    at = h.at(seconds=20)

    def event(kind, key, seconds, **fields):
        return {"type": kind, "uuid": key, "timestamp": h.iso(at + timedelta(seconds=seconds)), **fields}

    def user(key, content, seconds, **fields):
        return event("user", key, seconds, message={"role": "user", "content": content}, **fields)

    path = h.transcript(
        "claude-story",
        user("old", "Check first", 0),
        event(
            "assistant",
            "a",
            1,
            parentUuid="old",
            message={
                "content": [
                    h.tool("Agent", "agent1", description="First reviewer"),
                    h.tool("TodoWrite", "todo1", todos=[{"content": "Check first", "status": "completed"}]),
                ]
            },
        ),
        user("todo-result", [{"type": "tool_result", "tool_use_id": "todo1"}], 2, parentUuid="a"),
        event("system", "old-end", 3, subtype="turn_duration", parentUuid="todo-result"),
        user("new", "Check second", 4),
        user(
            "agent-result",
            [{"type": "tool_result", "tool_use_id": "agent1"}],
            5,
            parentUuid="new",
            toolUseResult={"agentId": "a1", "isAsync": True},
        ),
        h.notify("a1", "completed", h.iso(at + timedelta(seconds=6)), summary='Agent "First reviewer" finished'),
    )
    tracker = model.Tracker()
    tracker.watches["claude-story"] = model.SessionWatch(
        "claude-story",
        path,
        model.SessionInfo("claude-story", alive=True, status=model.BUSY),
    )
    tracker.poll()
    old, new = tracker.archive.requests("claude-story")
    assert old.key == "old" and new.key == "new"
    assert not new.work and not new.revisions
    agent = old.work["agent1"]
    assert agent.ended and old.ended and agent.ended > old.ended and agent.status == model.DONE
    assert old.plans()[0].steps[0].step == "Check first"


def test_opencode_history_survives_rewrite_of_earlier_assistant_row(opencode_home):
    h = opencode_home
    root = h.session("ses_story", busy=h.at(seconds=10), updated=h.at(seconds=1))
    oldest = h.at(seconds=18)
    next_turn = oldest + timedelta(seconds=8)
    first = h.message(root, kind="user", text="First", created=oldest)
    before = h.tool("todowrite", "todo-a", input={"todos": [{"content": "First plan", "status": "pending"}]})
    call = h.tool("subagent", "sub-a", input={"agent": "Reviewer"})
    call["state"]["metadata"] = {"sessionID": "ses_reviewer"}
    assistant = h.message(root, parts=[before, call], created=oldest + timedelta(seconds=1))
    h.message(root, kind="idle", outcome="succeeded", created=oldest + timedelta(seconds=2))
    second = h.message(root, kind="user", text="Second", created=next_turn)
    after = h.tool("todowrite", "todo-b", input={"todos": [{"content": "Second plan", "status": "pending"}]})
    h.message(root, parts=[after], created=next_turn + timedelta(seconds=1))
    tracking = model.Tracker()
    tracking.scan()
    replacement = h.tool("todowrite", "todo-a", input={"todos": [{"content": "First plan", "status": "completed"}]})
    h.update_message(root, assistant, parts=[replacement, call], updated=h.at(seconds=1))
    h.message(
        root,
        kind="synthetic",
        metadata={"source": "subagent", "childID": "ses_reviewer", "state": "completed"},
        created=next_turn + timedelta(seconds=2),
    )
    tracking.poll()
    old, new = tracking.archive.requests("opencode:" + root)
    assert [old.key, new.key] == [first, second]
    assert len(old.plans()) == 1
    assert old.plans()[0].steps[0].status == "completed" and new.plans()[0].steps[0].step == "Second plan"
    assert old.work["opencode:ses_reviewer"].status == model.DONE and not new.work


def test_sidebar_stage_switch_clips_work_and_keeps_scope_on_refresh(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "CODEX_DIR", tmp_path)
    root = rollout(tmp_path, SID)
    start = model.now() - timedelta(seconds=30)

    def at(sec):
        return start + timedelta(seconds=sec)

    def revision(sec, before, after):
        return codex_event(
            "plan_update",
            "request",
            at(sec),
            plan=[
                {"step": "First step", "status": before, "id": "step-1"},
                {"step": "Second step", "status": after, "id": "step-2"},
            ],
        )

    append(
        root,
        codex_event("task_started", "request", at(0)),
        codex_event("user_message", "request", at(0), message="Run two steps"),
        revision(1, "in_progress", "pending"),
        collab("request", at(2), "ends-early", "Early task"),
        collab("request", at(3), "straddles", "Shared task"),
        collab("request", at(4), "ends-early", "Early task", action="wait", state="completed"),
        revision(5, "completed", "in_progress"),
        collab("request", at(6), "starts-late", "Late task"),
        collab("request", at(7), "straddles", "Shared task", action="wait", state="completed"),
    )
    tracker = model.Tracker()
    tracker.scan()
    app = cli.App(tracker, False)
    app.open("codex:" + SID)
    painter = app.current_session()
    assert painter.s.stage.step.step == "Second step"
    assert {a.label for a in painter.s.subagents.values()} == {"Shared task", "Late task"}
    frame = text(app.frame(34), width=132)
    assert all(value in frame for value in ("Request history", "Run two steps", "First step", "Second step"))
    app.on_key("up")
    assert painter.s.stage.step.step == "First step"
    work = {a.label: a for a in painter.s.subagents.values()}
    assert work["Early task"].status == model.DONE
    assert work["Shared task"].elapsed(painter.s.at) == 2
    assert "Late task" not in work
    append(root, revision(10, "completed", "completed"))
    tracker.poll()
    assert app.current_session().s.stage.step.step == "First step"
    app.on_key("left")
    assert painter.s.stage is None and len(painter.s.subagents) == 3
    app.on_key("h")
    narrow = text(app.frame(16), width=44)
    assert "Request history" in narrow and "First step" in narrow
    app.on_key("down")
    app.on_key("enter")
    assert not app.history_panel and painter.s.stage.step.step == "First step"
    app.on_key("esc")
    assert app.history_panel == "requests"


def test_stage_windows_use_identity_and_skip_missing_boundaries():
    from wfwatch.history import Revision
    from wfwatch.history_stage import stage_at, step_keys

    start = model.now() - timedelta(minutes=1)

    def rev(i, status, title="Stage", key=""):
        return Revision(str(i), start + timedelta(seconds=i), [model.PlanStep(title, status, key)])

    plans = [
        rev(0, "in_progress", key="id"),
        rev(1, "pending", key="id"),
        rev(2, "in_progress", title="Renamed", key="id"),
        rev(3, "completed", title="Renamed", key="id"),
    ]
    stage = stage_at(plans, ("id", "id"), model.now())
    assert stage.windows == ((plans[0].at, plans[1].at), (plans[2].at, plans[3].at))
    duplicate = Revision("duplicated", model.now(), [model.PlanStep("Same", "completed")] * 2)
    assert len(set(step_keys(duplicate))) == 2
    for key in step_keys(duplicate):
        assert stage_at([duplicate], key, model.now()).state == "history.stage_unknown"
    old = rev(4, "completed", title="Already finished")
    assert stage_at([old], step_keys(old)[0], model.now()).state == "history.stage_unknown"
    baseline = Revision("explicit:386", start, [model.PlanStep("Already running", "in_progress")], True, True)
    repeat = Revision("explicit:387", model.now(), baseline.steps, True)
    assert stage_at([baseline, repeat], step_keys(repeat)[0], model.now()).state == "history.stage_unknown"


def test_claude_workflow_graph_uses_recorded_phase_membership(claude_home):
    from wfwatch.history_sources import ClaudeHistory
    from wfwatch.history_stage import step_keys

    h = claude_home
    at = h.at(seconds=15)
    path = h.transcript("workflow-owner")
    history = ClaudeHistory(path)
    request = history.start("prompt", at)
    run = model.Run(path.with_suffix("") / "subagents" / "workflows" / "wf_test")
    run.launches = [(at, "task-a")]
    history.workflows[run.run_id] = {"task-a": request}
    for i, phase in enumerate(("Review", "Tests"), 1):
        run.agents[phase] = model.Agent(
            phase,
            phase + " agent",
            phase,
            model.Tail(path),
            started=at + timedelta(seconds=i),
        )
    history.workflow(run)
    source = model.SessionWatch("workflow-owner", path, model.SessionInfo("workflow-owner"))
    plan = request.plans()[-1]
    key = step_keys(plan)[0]
    snap = RequestView(source, request, plan, live=False, stage_key=key)
    assert snap.stage.state == "history.stage_phase"
    assert [a.label for a in snap.subagents.values()] == ["Review agent"]


def test_opencode_stage_uses_tool_completion_and_matches_step_id(opencode_home):
    from wfwatch.history_stage import step_keys

    h = opencode_home
    start = h.at(seconds=24)
    root = h.session("ses_phase", busy=start, updated=h.at(seconds=2))
    h.message(root, kind="user", text="Review", created=start)

    def todo(call, text, status, seconds):
        part = h.tool("todowrite", call, input={"todos": [{"content": text, "status": status, "id": "review"}]})
        part["time"] = {"completed": int((start + timedelta(seconds=seconds)).timestamp() * 1000)}
        return part

    h.message(root, created=start + timedelta(seconds=1), parts=[todo("first", "Review", "in_progress", 4)])
    agent = h.tool("subagent", "a", input={"agent": "Reviewer"})
    agent["state"]["metadata"] = {"sessionID": "ses_worker"}
    h.message(root, created=start + timedelta(seconds=6), parts=[agent])
    h.message(root, created=start + timedelta(seconds=8), parts=[todo("final", "Review revised", "completed", 11)])
    tracker = model.Tracker()
    tracker.scan()
    watch = tracker.watches["opencode:" + root]
    request = tracker.archive.requests(watch.session_id)[0]
    plan = request.plans()[-1]
    scope = RequestView(watch, request, plan, live=False, stage_key=step_keys(plan)[0])
    assert scope.stage.step.step == "Review revised"
    low, high = scope.stage.windows[0]
    assert (high - low).total_seconds() == 7
    assert [a.label for a in scope.subagents.values()] == ["Reviewer"]


def test_history_highlights_live_work_separately_from_keyboard_selection(tmp_path):
    from wfwatch.history import Revision, Timeline

    now = model.now()
    timeline = Timeline()
    historic = timeline.start("past", now - timedelta(minutes=10), "Older request")
    title = "Normalize identifier fields for participants and verify indexes against the complete reference dataset"
    timeline.plan(historic, Revision("past-plan", historic.started, [model.PlanStep(title, "in_progress", "old")]))
    timeline.close(historic, now - timedelta(minutes=5))
    current = timeline.start("live", now - timedelta(minutes=4), "Current request")
    steps = [model.PlanStep("Prepare", "completed", "prepare"), model.PlanStep("Working step", "in_progress", "work")]
    timeline.plan(current, Revision("live-first", current.started, steps))
    timeline.plan(current, Revision("live-latest", now - timedelta(minutes=1), steps))
    source = model.SessionWatch(
        "codex:colors",
        tmp_path / "source.jsonl",
        model.SessionInfo(
            "codex:colors",
            alive=True,
            status=model.BUSY,
        ),
    )
    source.history = timeline
    app = cli.App(model.Tracker(), False)
    app.tracker.watches[source.session_id] = source
    app.open(source.session_id)
    p = app.current_session()
    p.expanded.update(("live", "past"))
    p.select_request("past")
    p.stage_key = ("id", "old")
    p.prepare()
    rows, selected = p.tree_rows()
    assert rows[selected].label == title and not rows[selected].active
    assert [r.label for r in rows if r.active] == ["Working step"]

    def render_tree(palette, *, no_color=False):
        stream = StringIO()
        console = Console(
            file=stream,
            width=38,
            height=16,
            force_terminal=True,
            color_system="truecolor",
            no_color=no_color,
        )
        previous = theme.current()
        try:
            theme.use_theme(palette)
            console.print(HistoryTree(rows, selected))
        finally:
            theme.use_theme(previous)
        return stream.getvalue()

    dark = render_tree("dark")
    light = render_tree("light")
    assert "48;2;23;60;54" in dark and "48;2;223;239;231" in light
    mono = render_tree("dark", no_color=True)
    assert "48;2" not in mono and "▏" in mono and "›" in mono and "…" in mono
    assert "complete reference dataset" in " ".join(text(app.frame(27), width=48).split())

    p.expanded.remove("live")
    assert [r.label for r in p.tree_rows()[0] if r.active] == ["Current request"]
    app.on_key("f")
    rows, selected = p.tree_rows()
    assert rows[selected].label == "Working step" and rows[selected].active

    app.on_key("[")
    rows, selected = p.tree_rows()
    assert [r.label for r in rows if r.active] == ["Current request"]
    assert rows[selected].label == "Working step" and not rows[selected].active


def test_codex_recovers_plan_writes_and_shows_only_current_step_activity(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "CODEX_DIR", tmp_path)
    root = rollout(tmp_path, SID)
    start = model.now() - timedelta(seconds=40)

    def at(sec):
        return start + timedelta(seconds=sec)

    def receipt(n, states, sec, command, status=0):
        record = {
            "schema": 1,
            "session_id": SID,
            "approval": "approved",
            "revision": n,
            "updated_at": at(sec).isoformat(),
            "plan": [
                {"step": label, "status": state}
                for label, state in zip(
                    ("A paused step", "Current work", "Later validation"),
                    states,
                    strict=True,
                )
            ],
        }
        return codex_event(
            "item_completed",
            "turn",
            at(sec + 0.1),
            item={
                "type": "CommandExecution",
                "command": ["zsh", "-lc", command],
                "exit_code": status,
                "aggregated_output": json.dumps(record),
            },
        )

    def tool(key, title, sec):
        return row(
            "response_item",
            {
                "type": "function_call",
                "name": "check",
                "call_id": key,
                "arguments": json.dumps({"description": title}),
            },
            at(sec),
        )

    pending = "pending"
    active = "in_progress"
    done = "completed"
    append(
        root,
        codex_event("task_started", "turn", at(0)),
        receipt(30, (pending, pending, pending), 1, "wfwatch plan set --replace"),
        receipt(31, (active, pending, pending), 2, "wfwatch plan step 1 in_progress --revision 30"),
        tool("old", "Old operation", 3),
        collab("turn", at(4), "previous", "Earlier reviewer"),
        receipt(32, (pending, pending, pending), 5, "wfwatch plan step 1 pending --revision 31"),
        receipt(33, (pending, active, pending), 6, "wfwatch plan step 2 in_progress --revision 32"),
        tool("now", "Actual live operation", 7),
        collab("turn", at(8), "reviewer", "Live reviewer"),
        receipt(90, (done, done, done), 9, "wfwatch plan show"),
        receipt(91, (done, done, done), 10, "echo wfwatch plan set"),
        receipt(92, (done, done, done), 11, "wfwatch plan set | cat"),
        receipt(93, (done, done, done), 12, "wfwatch plan set", status=2),
    )
    tracker = model.Tracker()
    tracker.scan()
    app = cli.App(tracker, False)
    app.open("codex:" + SID)
    painter = app.current_session()
    assert [r.key for r in painter.s.request.plans()] == [f"explicit:{i}" for i in range(30, 34)]
    assert painter.s.stage.step.step == "Current work"
    assert [e.action.arg for e in painter.s.events] == ["Actual live operation"]
    assert painter.s.main.last_action.arg == "Actual live operation"
    app.on_key("up")
    assert painter.s.stage.state == "history.stage_paused"
    assert not painter.s.subagents and not painter.s.events and not painter.s.bg_tasks
    waiting = text(app.frame(34), width=132)
    assert "Step is waiting to resume" in waiting and "►" in waiting
    assert "Earlier reviewer" not in waiting and "Actual live operation" not in waiting

    app.on_key("down")
    assert app.animating()
    live = text(app.frame(34), width=132)
    assert "►" in live and "Actual live operation" in live
    assert any("›" in line and "┄" in line for line in live.splitlines())
    assert [row.label for row in painter.tree_rows()[0] if row.active] == ["Current work"]
    app.on_key("down")
    assert painter.s.stage.state == "history.stage_pending"
    assert not painter.s.subagents and not painter.s.events
    assert "Step has not started" in text(app.frame(34), width=132)
    append(root, receipt(34, (pending, active, done), 13, "wfwatch plan step 3 completed --revision 33"))
    tracker.poll()
    assert app.current_session().s.stage.step.status == "completed"
    assert any(row.status == "out_of_order" for row in painter.tree_rows()[0])
    assert "Marked complete before preceding steps" in text(app.frame(34), width=132)
    assert [row.label for row in painter.tree_rows()[0] if row.active] == ["Current work"]


def test_live_baseline_stage_shows_activity_since_observation(tmp_path):
    from wfwatch.history import Request, Revision

    now = model.now()
    request = Request("turn", now - timedelta(seconds=20))
    sample = now - timedelta(seconds=5)
    request.revisions["baseline"] = Revision(
        "baseline",
        sample,
        [model.PlanStep("Observed", "in_progress", "s")],
        explicit=True,
        baseline=True,
    )
    source = model.SessionWatch(
        "codex:example",
        tmp_path / "source.jsonl",
        model.SessionInfo(
            "codex:example",
            alive=True,
            status=model.BUSY,
        ),
    )
    source.events = [
        model.Event(sample - timedelta(seconds=1), source.main.label, "tool", action=model.Action("check", "Before")),
        model.Event(sample + timedelta(seconds=1), source.main.label, "tool", action=model.Action("check", "During")),
    ]
    scope = RequestView(source, request, None, live=True, stage_key=("id", "s"))
    assert scope.stage.state == "history.stage_live_partial"
    assert [event.action.arg for event in scope.events] == ["During"]
    saved = RequestView(source, request, None, live=False, stage_key=("id", "s"))
    assert saved.stage.state == "history.stage_unknown" and not saved.events
