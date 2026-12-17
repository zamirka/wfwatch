# Changelog

All notable changes to wfwatch are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.7.0] - 2026-12-17

### Added

- Browse recorded requests for Codex, Claude Code and OpenCode in the session tree or from the
  overview. The local archive keeps plan revisions and agent graphs available after a restart.
- Select a request, plan revision or individual step to see the matching agent graph. Claude
  workflow phases also use recorded agent assignments.
- Highlight active work independently of keyboard selection. The orange connector points from
  the selected step to its graph in a wide terminal; `h` opens the tree in a narrow terminal.

### Fixed

- Recover explicit Codex plan revisions from successful recorded `wfwatch plan set` and
  `wfwatch plan step` commands, including runs made with a CLI that stored only the latest plan.
- Keep pending steps clear of work from earlier attempts and show newly observed activity on
  the active step. Mark explicit steps completed ahead of preceding steps with an amber check.

## [0.6.1] - 2026-11-21

### Fixed

- Group Codex-launched Codex and OpenCode CLI sessions beneath their parent using exact
  start-event IDs, including delayed and redirected output.
- Resolve Orca-created Codex chats through the local read-only native-session mapping.
- Keep unrelated sessions separate; handle repeated scans, child completion, transcript
  replacement, missing parents and unavailable Orca mappings without stale grouping.
- Decode redirected-output file URIs correctly on Windows, including escaped paths.

### Tests

- Add regression coverage for CLI/native nesting, lifecycle transitions, conflicting owners,
  cycles, stale output and database schema drift, using isolated synthetic provider stores.

## [0.6.0] - 2026-11-21

### Added

- Optional Codex setup/status/remove commands with preview, backups, conflict detection and
  bundled skill. Strict pre-tool plan approval is an explicit opt-in mode.
- Missing/invalid plan explanations and setup help inside the monitor.
- Clean-wheel integration lifecycle checks in CI.

- Explicit Codex plans through `wfwatch plan set/show/step`, with session identity, approval
  references, revision checks and live rendering in the existing plan views.
- Companion skill for recording and updating user-approved plans without native `update_plan`.

### Fixed

- Session diagram titles wrap in both the phase column and selected-step node. Variable-height
  entries stay fully visible as selection moves; oversized diagrams fall back to scrollable cards.

- Codex/OpenCode session plan arrows now select diagram steps; full-plan reading mode (`p`)
  and wrapped, line-scrollable cards make long steps reachable in small terminals.

- Starting an empty monitor no longer pins the last historical Claude workflow indefinitely in
  the overview. Explicit selection with `--run` still opens historical workflows.
- OpenCode job rows left as `running` no longer act as fresh heartbeats on each poll; stale
  commands and inactive child sessions stop keeping an idle root visible.
- Re-reading an older OpenCode message no longer replaces a newer `todowrite` plan.

## [0.5.1] - 2026-11-18

### Added

- OpenCode: a session's experimental `todowrite` checklist is shown as its plan – progress in the
  overview, the full list in cards view. Cancelled items are left out, and a later call replaces it.

## [0.5.0] - 2026-11-17

### Added

- OpenCode sessions beside Claude Code and Codex sessions. The local OpenCode database
  (`~/.local/share/opencode/opencode.db`, `XDG_DATA_HOME` and `WFWATCH_OPENCODE_DB` are honoured)
  is read in SQLite read-only mode: model, tokens, tool calls, a shared activity log, child
  sessions grouped under their root, subagent reports and background shells with their output file,
  last line, exit code and – on macOS and Linux – the process that writes it.
- `scripts/demo_data.py --opencode` writes a small OpenCode database for trying wfwatch without
  sessions of your own.
- Session output-file policy is parameterised, so a reader can keep its own root and suffix without
  loosening the Claude Code one.

### Fixed

- OpenCode trees: background commands of child sessions are shown on the root card, the report of a
  deeply nested agent is read from the parent that wrote it, the newest session trees survive the
  session cap, and a session or child that stopped writing for an hour no longer counts as working.

## [0.4.1] - 2026-11-17

### Added

- Codex checklist plans from `update_plan` calls and `plan_update` events: recorded step statuses
  in the workflow phase column, completed/total progress and the current step in the overview. Long plans
  remain reachable in cards view; each thread keeps its own plan. No progress is inferred from
  command activity or turn completion.

## [0.4.0] - 2026-11-12

### Added

- Native Windows support: the full-screen mode reads keys from the Windows console instead of
  asking for WSL. Process details of background commands stay macOS/Linux only.

### Fixed

- `--list` and `--once` written to a file or a pipe on Windows no longer fail on the first box
  drawing character: they write UTF-8.
- A process id out of range is no longer reported as a running process on Windows.

## [0.3.2] - 2026-11-06

### Fixed

- Codex commands polled through sequential `text(await tools.write_stdin(...))` calls now receive
  their own output and exit result, including batches with multiple commands and code cells that
  yield and later resume through `functions.wait`. Quoted object keys are supported; JavaScript
  strings and comments are kept separate from actual calls. Scripts are never executed by wfwatch.
- Printed source code and command output mentioning task protocol phrases no longer invent code
  cells or process sessions. Lifecycle headers are read only from their protocol position.
- An open rollout writer no longer keeps unobserved commands running for days. A command without
  output or positively associated process evidence becomes stale after an hour, with no invented
  exit code. Verified long-running child commands remain visible, including on the first scan.
- Malformed command records without timestamps cannot crash discovery or imply live work.

## [0.3.1] - 2026-11-01

### Fixed

- Completed Codex code cells no longer leave phantom background tasks. Cell identifiers such as
  `g5:26` are kept intact: previously the colon and suffix were dropped, merging distinct cells
  and preventing their `functions.wait` completion from matching the original task.

## [0.3.0] - 2026-11-01

### Added

- Local OpenAI Codex CLI/app sessions alongside Claude Code, with model, tool activity, tokens,
  a shared log and nested agents grouped under their root session. Supports both top-level and
  thread-spawn ancestry metadata.
- Codex background commands, code-mode result blocks and yielded code cells: output, elapsed
  time, completion/exit codes and Ctrl+C results remain visible independently of agent turns.
- Codex writer/process discovery on macOS and Linux: long silent agents remain visible while
  their rollout is open for writing. Associated child processes show CPU and redirected logs.
  Matching uses thread identity or a unique command/launch-time match; ambiguous processes are
  left unassigned. Tool session IDs are never used as operating-system PIDs.
- A historical parity audit and Codex regression/e2e coverage, including a real writer, shell
  process, redirected output and CLI subprocess.

### Fixed

- Codex commands launched before the activity tail are recovered on startup; partial, damaged,
  replaced and large-image transcripts do not lose recent actions or preserve replaced tasks.
- Native completion arriving before a tool result cannot resurrect a finished command.
- Completed parents keep running nested agents and their commands/processes visible; old parent
  objects are retained between scans. Process reuse does not keep a lost command running.
- Codex MCP calls show their server and tool while retaining meaningful arguments; command output
  strips ANSI sequences and preserves the last progress line.

### Notes

- Codex rollouts do not supply Claude Workflow phase journals or reliable live approval states.
  Web-only ChatGPT conversations do not produce local rollouts. Without OS evidence, unfinished
  work becomes stale after an hour of silence. See the README and parity audit for these boundaries.

## [0.2.2] - 2026-10-30

### Fixed

- A session running a background command that wfwatch does not find in its transcript, such as a
  Monitor, no longer vanishes from the overview. Claude Code gives such a session the status
  `shell`, which wfwatch did not know: the session looked idle and was not listed at all. It now
  shows as "◐ background task" while the status holds, only without the command.

## [0.2.1] - 2026-10-30

### Fixed

- A background agent no longer vanishes from its session while it is silent. Subagents were judged
  by their transcript alone: one that wrote nothing for 90 seconds (a long tool call, a long model
  reply) counted as done, and if wfwatch was started at that moment it was not listed at all. A
  background agent now runs from its launch to the notification of its end, as a background command
  does. An agent waiting on a background command of its own still runs: Claude Code moves a
  subagent's Bash call to the background after 180 seconds and reports "completed" for it. An agent
  resumed after a notification runs again. It is marked done when the notification comes, not 90
  seconds later, and its time counts from the launch, however long its transcript is.
- A session with a running background agent stays in the overview, however long it has been silent.
- A live session no longer looks closed after the host slept. On WSL2 `ps` then says a process
  started hours later than it did, which looked like a reused process id. On Linux the process is
  now recognized by its start in clock ticks, the same in `/proc` and in the session record, and
  the times are compared only when these two differ or are not there.

## [0.2.0] - 2026-10-28

### Added

- A background command that sends its output to a file of its own
  (`blender -b scene.blend -a > render.log 2>&1`) shows the last line of that file: Claude Code's
  output file stays empty then. The file is the one the running process writes its stdout or
  stderr to, as the system tells (`lsof` on macOS, `/proc` on Linux), not a path from the
  transcript. Whichever of the two files was written last gives the line.

### Changed

- An MCP tool call shows its server: `blender · execute_blender_code`, `playwright · browser_click`
  instead of the bare tool name.

### Fixed

- An output file that is not a regular file (a named pipe) is not read: opening it could block.
- The recent actions of a session no longer vanish behind a screenshot. Of a long transcript only
  its last 512 KB are read at first; a tool that returns an image (blender-mcp `look`, a browser
  screenshot) writes a line of a megabyte, which filled that window alone. Lines over 64 KB no
  longer count toward it, and it reaches 8 MB back at most.

## [0.1.1] - 2026-10-28

### Fixed

- A background command or a workflow stopped with the TaskStop tool no longer shows as running
  forever. Claude Code sends no notification for such a task; the successful result of the
  TaskStop call is now taken as its end ("killed").

## [0.1.0] - 2026-10-27

First public release. wfwatch reads files that Claude Code writes for its own use; their format is
not documented and may change with any Claude Code update. This release was checked against
Claude Code 2.1.311.

### Added

- Overview of everything that is going on: workflow runs (running, or finished in the last
  30 minutes) and Claude Code sessions without a workflow (working, waiting for you, running a
  background command, or idle for less than 15 minutes), numbered for quick switching, with a
  shared log.
- Workflow diagram: a phase timeline, the current phase with its agents fanned out as cards
  (model, status, time, rhythm of tool calls, calls, context, last action), neighbouring phases,
  a log and a status line. The layout adapts to the terminal, from 80x24 to wide screens.
- Cards view (`v` or `--cards`): agents of each phase as cards, scrolled with PgUp/PgDn and
  Home/End; `a` expands every phase.
- Session view: recent actions, subagents fanned out like workflow agents, the session log and
  background commands.
- Background commands (Bash with `run_in_background`): a session that is quiet while one runs
  is shown as "background task", not as idle, with the command, how long it runs, the process
  it is running now (CPU %) and the last line of its output.
- Agents replaced after a workflow resume are dimmed and left out of the counts.
- `--list` of recent runs; `--once` prints one frame to stdout; a run id, its beginning or a part
  of the workflow name opens that run.
- Keys: `1`–`9` (two digits in a row for 10 and above), Tab/Shift+Tab and ←/→, ↑/↓, `o`/`0`/Esc,
  `f`, `v`, `a`, `q`. Letter keys also work in the Russian keyboard layout.
- English and Russian interface: `--lang`, `WFWATCH_LANG` or the locale (`LC_ALL`, `LC_MESSAGES`,
  `LANG`).
- Dark and light themes: `--theme auto|dark|light` (auto follows `COLORFGBG`); `NO_COLOR` is
  respected.
- Text from transcripts (names, labels, tool arguments, messages, output lines) is shown as plain
  text: control characters are dropped and line breaks become spaces, so it can neither drive the
  terminal nor break the layout. Task notifications are taken only from Claude Code's own records,
  and a background command's output is read only under `/tmp/claude-<uid>/` or `CLAUDE_CONFIG_DIR`.
- Resilience: unexpected or malformed lines in transcripts are skipped; a read or render failure
  shows in the status line instead of closing the program (`--debug` re-raises it); the terminal
  is restored after `q`, Ctrl+C, SIGTERM and SIGHUP.
- `--version` and `python -m wfwatch`.

[Unreleased]: https://github.com/zamirka/wfwatch/compare/v0.7.0...HEAD
[0.7.0]: https://github.com/zamirka/wfwatch/compare/v0.6.1...v0.7.0
[0.6.1]: https://github.com/zamirka/wfwatch/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/zamirka/wfwatch/compare/v0.5.1...v0.6.0
[0.4.1]: https://github.com/zamirka/wfwatch/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/zamirka/wfwatch/compare/v0.3.2...v0.4.0
[0.3.2]: https://github.com/zamirka/wfwatch/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/zamirka/wfwatch/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/zamirka/wfwatch/compare/v0.2.2...v0.3.0
[0.2.2]: https://github.com/zamirka/wfwatch/compare/v0.2.1...v0.2.2
[0.2.1]: https://github.com/zamirka/wfwatch/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/zamirka/wfwatch/compare/v0.1.1...v0.2.0
[0.1.1]: https://github.com/zamirka/wfwatch/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/zamirka/wfwatch/releases/tag/v0.1.0
