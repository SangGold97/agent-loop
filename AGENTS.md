## Commands

```bash
make setup                                   # .venv + editable install with dev extras (pytest, httpx)
make serve                                   # control plane + web UI on http://127.0.0.1:8765
make start / stop / logs                     # same, as the agentloop user service (installed by remote/server-finish.sh)
make test                                    # all tests; a scripted fake agent stands in for the CLIs (no API cost)
.venv/bin/python -m pytest -q tests/test_units.py::test_guard_rules   # a single test
.venv/bin/agentloop init <name> [--repo URL] # create a workspace; `agentloop smoke` runs one tiny turn per CLI
.venv/bin/agentloop retro <ws> <goal>        # read-only review of a goal: tokens by kind, context, limits, jobs
```

No linter or formatter is configured. The web UI (`agentloop/web/`) is vanilla JS served as is, with no build step.

## Architecture

agent-loop wraps the headless Claude Code, Codex and Antigravity (`agy`) CLIs. Per goal, a meta-work session plans, spawns worker
sessions, merges their work and closes the goal; the human steers from the web UI. README.md explains the concepts
(workspace, goal, meta-work, meta-chat, worker, digest) and the guardrails.

- **Control plane**: `server.py` (FastAPI) serves the UI and `/api/agent/<cmd>`, which the `loop` CLI (`cli.py`)
  calls from meta sessions using the `LOOP_API` / `LOOP_TOKEN` env vars. `engine.py` holds the logic; state is SQLite
  (`db.py`, under `state/`).
- **Event loop per goal**: everything for the meta-work (kickoff, worker digests, advice, notes, budget, system messages)
  goes into the goal's `inbox` table. `Engine.meta_loop` drains it into one meta-work turn; items stay in flight
  (`consumed=2`) until the turn ends and go back to the queue on crash or restart. When all its agents have been
  idle for `idle_checkin_min`, `Engine.check_in` (infra loop) queues a `[Check-in]`, whose turn alone costs no meta turn.
  With `meta_work.pursue` (Claude only), the meta layer's Stop hook (`agentloop/pursue.py`, wired in
  `workspace.claude_settings_doc`, active with `$LOOP_PURSUE`) asks `Engine.pursue` whether a turn about to end
  goes on: while work is in flight it gets the `PURSUE_TEXTS` in turn, quoting its own line (`- own:` in plan.md,
  `digest.own_line`), reset by each event taken mid-turn. `Engine.challenge` opens a `[Challenge]` consultation
  after `CHALLENGE_TURNS` quick turns in a row that used them all.
- **Mid-turn delivery** (`goal.yaml → mid_turn`, off by default): `Engine.offer` hands a session in a turn what
  waits for it. Claude takes it on stdin (stream-json input kept open until the CLI is at rest, `Runner.write`);
  Codex and agy through the `agentloop/mailbox.py` hook, which runs while the session's `$LOOP_MAILBOX` flag
  exists. Meta-work events taken mid-turn stay in flight with that turn; messages for a worker, advisor or
  meta-chat (`loop send` / `--follow-up` while it runs, chat input) wait in the `mail` table and start its next
  turn when its running turn does not take them (`Engine.wake_for_jobs`, `_meta_chat_turn`).
- **Advisor**: `loop advise` queues a question in the same inbox and at once dispatches a new `meta-advisor`
  session for one turn, alongside the asking meta-work turn; its final text returns as `[Advice]`.
  `--follow-up <sid>` resumes an idle consultation for one more turn instead (a running one gets it as mail), unless `meta_advisor` now
  names another CLI (`Engine.check_agent_current`, which also refuses to resume a worker of a disabled CLI). Consultations
  share `max_meta_turns` and take no worker slot. An advisor builds in its own worktree `wt/<sid>` on
  `loop/<goal>/advisor-<sid>` (`Engine.advisor_tree`, snapshot after each turn, `loop merge`/`retire` by the
  meta-work) and may `loop run`: a job still running when its turn ends resumes the consultation, one that
  ended during the turn joins that turn's advice; elsewhere it is read-only like a
  meta-chat (guard, `loop` API without steering commands, change report after the turn).
- **Worker turn**: runs in its own worktree on `loop/<goal>/<role>-<sid>`, is snapshot-committed, and its final
  reply becomes a digest (`digest.py`) pushed to the inbox. `loop merge` merges into
  `loop/<goal>/integration`, checked out at `wt/<goal>` (`gitops.py`). The meta-work may also change code
  there; `Engine.checkpoint` commits those changes before a spawn, merge or `loop done` and after each turn.
- **Search** (`goal.yaml → search`, a goal option like `mid_turn`): a worker the meta-work marks with
  `loop spawn|send --score` (`sessions.score_from`) has each turn that ended on its own with files changed since
  its last score scored (`Engine.score_turn`: `run_verify` in a detached checkout `wt/<sid>-score`, a row in
  `scores`, the ledger `goals/<goal>/scores.md`). The command is `search.score`, else the `- score:` line of
  plan.md (`Engine.score_command`). The worker keeps its slot and goes on from each score (`Engine.go_on`) until
  `SCORE_PATIENCE` scored turns in a row set no new best of its own (`Engine.stale`). Each scored turn's digest
  carries its score (`Engine.score_note`); while the worker goes on, it is pushed deferred and held out of the
  meta-work's turns in between (`Engine.held`), so the meta-work gets them all with the digest the worker reports with.
- **Jobs**: `loop run` runs its helper as a user service outside the turn's scope (`jobs`
  table); `Engine.wake_for_jobs` delivers the result as a worker turn or a meta-work event.
- **Usage limits**: a turn the CLI refuses for its usage limit is not counted. At the reset, `wake_at` resumes the
  meta-work and `Engine.resume_limited` gives cut-off workers and advisors their task again (`sessions.resume_at`).
- **Running a CLI**: `runner.py` starts each turn in `systemd-run --user --scope` (anything left in the scope when
  the CLI exits is killed and reported as `TurnResult.leftover`), inside the workspace's shared `.venv`
  (`workspace.ensure_venv`) and with its own `TMPDIR` under `runner.scratch_root()` that `Engine.run_turn` removes
  when the turn ends. It streams JSON lines through an adapter (`adapters/claude.py`, `codex.py`, `agy.py`) that maps
  vendor events to the normalized events listed in `adapters/base.py`. A new CLI means a new `Adapter` registered
  in `ADAPTERS`.
- **Guardrails**: `guard.py` is the PreToolUse hook for every CLI, wired through `templates/workspace/*/hooks.json`
  (`{{PY}}` is replaced by the venv Python); agy, which has no per-session settings, gets it from the plugin
  `workspace.agy_plugin` writes to `~/.gemini/config/plugins/agentloop/`. Claude gets it through `workspace.claude_settings`, which rebuilds
  `.loop/claude/<layer>-settings.json` each turn from `hooks.json` plus `claudeMdExcludes`, so agents never read
  instruction files above their own directory, and with auto memory off, so `memory/` is their only long-term memory. After every turn `workspace.enforce_protected` reverts edits to
  human-owned files.
- **Config layering** (`config.py`): `DEFAULTS` < workspace `loop.yaml` < goal `goal.yaml` (only `GOAL_KEYS`).
- **Prompts sent to agents** live in code as well as templates: `Engine.kickoff_text`, `mode_text`,
  `language_rule`, the inbox messages pushed in `engine.py` (`[System]`, `[Budget exhausted]`, `[Handoff]`) and its `SCORE_*`, `PURSUE_TEXTS` and `CHALLENGE_TEXT` texts,
  `digest.envelope`, and the `loop` help text in `cli.py`. `Engine.brief_text` quotes spec.md and goal.md in the
  kickoff, handoff, restart message and after a human edit of spec or goal.

### Templates and live data

- `templates/workspace/` is the harness copied into new workspaces (meta/worker `AGENTS.md`, hooks, skills). On
  server startup `workspace.sync_harness` pushes template changes into every existing workspace unless the human
  edited that file (hashes in `.loop/template.json`). Editing a template therefore changes live agents after the
  next restart.
- `workspaces/` and `state/` are live, gitignored data under `AGENTLOOP_HOME` (default: the repo root). Each workspace
  is its own git repo where every commit names its actor. Leave them alone when changing the platform.

### Tests

`tests/conftest.py` points `AGENTLOOP_HOME` at a temp dir, starts a real server on a free port and registers a
`fake` adapter that runs `tests/fake_agent.py`. That script emits Claude stream-json and drives the platform through
`loop`, so changes to the meta/worker protocol usually need a matching change there.

## Coding and editing rules

- Follow PEP 8 for Python, with lines up to about 88 characters. Before each blocks with substantial logic, add a short descriptive comment.
- When updating content, completely replace outdated parts without leaving obsolete details behind.
- Write code, comments, identifiers and commit messages in English, matching the repo.
- Before finishing, delete the temporary files, scratch scripts and debug output you created, only keep nessesary files. 
- Minimal code modifications for optimal efficiency. Edit files with your file-editing tool (such as `Edit` or `apply_patch`) rather than shell commands.

## Answers

- Provide concise answers and easy to understand inline chat in Vietnamese, clear explanations, and get straight to the point.
