# agent-loop

**A self-driving, human-on-the-loop platform that turns headless coding agents into a team that pursues a goal
until it is met.**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python](https://img.shields.io/badge/python-%E2%89%A53.10-blue)
![Version](https://img.shields.io/badge/version-0.1.0-green)
![Platform](https://img.shields.io/badge/platform-Linux%20%7C%20WSL2-lightgrey)

agent-loop wraps the headless CLIs of **Claude Code**, **Codex** and **Antigravity** (`agy`). You describe the
work in a `spec.md` and the success criteria in a `goal.md`; a **meta-agent** plans, delegates to parallel
**worker** agents, checks their evidence, merges what holds, consults an independent **advisor** when stuck, and
closes the goal only when the criteria are met with evidence. You watch from a web UI and steer with notes,
instead of prompting turn by turn.

- [Why agent-loop](#why-agent-loop)
- [Design principles](#design-principles)
- [Highlights](#highlights)
- [Architecture](#architecture)
- [Quick start](#quick-start)
- [Examples](#examples)
- [Core concepts](#core-concepts)
- [Guardrails](#guardrails)
- [Configuration](#configuration)
- [Repository guide](#repository-guide)
- [Contributing](#contributing)
- [Roadmap](#roadmap)
- [License](#license)

## Why agent-loop

A single coding-agent session is strong on a task that fits one context window and one sitting. Real projects
are not like that: a large refactor, a research question or a Kaggle competition runs for days, needs many
attempts in parallel, outlives any context window, hits usage limits and machine limits, and needs someone to
judge whether a result is real before building on it. Today that someone is you, prompting, copying results
between sessions, merging branches and restarting after every crash or quota reset.

agent-loop moves that loop onto a platform:

| Without it | With agent-loop |
|---|---|
| You split the work and prompt each session | A meta-agent plans and briefs workers, several at once, each in its own git worktree |
| You read every output to decide if it is true | Every result is treated as a claim and checked before it is relied on |
| Context fills up, sessions lose the thread | `plan.md`, curated memory and session rotation carry the state forward |
| A crash, quota reset or reboot stops the work | Events stay queued, failed turns retry, limited agents resume at the reset |
| Agents fight over RAM, GPUs and branches | A shared RAM pool, per-job VRAM grants and one branch per agent |
| "Done" means the agent said so | `goal.md` criteria, `verify:` commands and a criterion-by-criterion report |

You stay **on** the loop, not **in** it: you set the goal, the budget and the guardrails, approve notes,
review the report and merge the pull request.

## Design principles

1. **The goal, not the prompt, is the unit of work.** A goal is a spec, success criteria and a budget. The
   platform keeps working on it, turn after turn, until it closes as `success`, `partial` or `blocked`.
2. **One reasoner owns the outcome.** The meta-work session does the reasoning that needs the whole picture and
   delegates execution that would only fill its context. Workers extend its reach; they do not replace its
   judgment.
3. **Every result is a claim.** Digests, advice and the meta-agent's own conclusions are checked against a direct
   observation before they enter a plan, a brief or a report. Wrong negatives, which silently end a direction,
   get the hardest scrutiny.
4. **The human steers, the platform runs.** Human-owned files (spec, goal, config, hooks) cannot be changed by
   agents. Human intent arrives as notes; agent proposals to the human arrive as notes awaiting approval.
5. **Guardrails against mistakes, not adversaries.** Guards stop the errors capable agents actually make
   (pushing, editing the wrong tree, polling, hogging memory) and explain why, without boxing in the work.
6. **Event-driven and resumable.** Everything the meta-agent must react to is an inbox event. Nothing is lost on a
   crash, restart or usage limit; the goal goes on by itself.
7. **Lean context.** Agents receive only what they need: workers know nothing of the platform, meta turns carry
   their events and nothing else, and resources are reported only when they run low.
8. **Vendor-neutral.** Claude Code, Codex and agy sit behind one adapter interface and the same guard; the
   meta-agent chooses the CLI per worker, the human fixes models and effort.

## Highlights

### Layered, role-based agents
Four session kinds, each with its own instructions, permissions and context budget:

| Layer | Role | Can change |
|---|---|---|
| **meta-work** | Owns one goal: plans, delegates, merges, closes | The goal's integration worktree, `plan.md`, memory, skills |
| **meta-advisor** | Independent second opinion, forms its own view before reading the plan | Its own prototype worktree |
| **meta-chat** | Your conversational window onto a goal | Nothing in the project; proposes notes for your approval |
| **worker** | Executes one brief as a capable colleague, unaware of the platform | Its own worktree and branch |

The meta-agent decides which CLI each worker uses and how many run in parallel, within your budget.

### Self-critique with inverse-check
Every layer ships an `inverse-check` skill: before a conclusion is relied on (a verdict, a forecast, a diagnosis,
a comparison, a merge or a close), the agent argues its opposite, finds the one premise that decides between
them and observes it at its source. The guard reminds meta sessions to run it before `loop note`, `loop done`
and `loop stop`, and the advisor is asked to challenge any close short of success. After several quick turns in
a row, the platform itself opens a `[Challenge]` consultation.

### Customisable skills and harness
Each workspace carries its own harness: `meta/AGENTS.md`, `worker/AGENTS.md`, `skills/<name>/SKILL.md`,
`docs/` and `hooks.json`, editable in the UI or any editor. Skills are shared by all three CLIs (Claude plugin,
Codex skills dir, an index prepended for agy). Template improvements flow into existing workspaces on restart,
except files you have edited yourself.

### Curated long-term memory
`meta/memory/` holds cross-goal lessons for meta-agents, `worker/memory/` generic engineering notes for workers.
A `memory-curation` skill keeps memory **concise, current and accurate**: entries are revised or pruned on
evidence, tagged `[measured]` / `[model]` / `[paper]`, and indexed in a `README.md`. CLI auto-memory is
disabled, so nothing unreviewed leaks from one worker to the next.

### Mid-turn delivery
With `mid_turn` on, a message reaches a running agent after its current tool call instead of at the end of its
turn: worker digests, advice, urgent notes and job results reach the meta-work while it works, and `loop send`
reaches a running worker. Claude takes them on its stream-json stdin; Codex and agy through a mailbox hook.

### Pursue: turns that do not stop early
With `pursue` on (Claude meta-work), a turn about to end while work is still in flight is asked by a Stop hook to
keep going on its own question (`- own:` in `plan.md`): test the weakest assumption, let the last attempt pick
the next, audit its conclusions.

### Turns as long as the work
A turn has no time limit, so a meta-work can stay on a long-horizon task all day. Only silence counts as a hang:
after `stall_min` minutes without output the platform stops the command the agent is waiting for, and the turn
itself if it stays silent. A turn that was cut off resumes its session without repeating the events it had.

### Human on the loop through notes
You write notes from the UI (`now` notes interrupt mid-turn when enabled); they override the plan. A meta-chat
can draft a note for you, which reaches the meta-work only after you approve it. The UI shows plan progress, live
session logs, advice, the report, git history and infrastructure in real time.

### Professional git workflow
Every workspace is its own git repository where each commit names its actor (`human`, `meta-work(<sid>)`,
`control-plane`, …). Each worker gets a worktree on `loop/<goal>/<role>-<sid>`; accepted work is merged into
`loop/<goal>/integration`. Agents never push and never touch the base branch (git hooks enforce it). When you
accept a goal, **push** opens a pull request with your `gh` login; merging stays yours. New goals fast-forward
from `origin` first, so they build on merged PRs.

### Resource governance for long, heavy work
- `loop run -- <cmd>` runs heavy or long jobs as services outside the turn: they survive restarts, and their
  result comes back as an event instead of being polled.
- One shared RAM pool (a systemd slice) for all sessions: new work waits above 90%, and above 95% the newest heavy
  process is stopped first, so older jobs keep running.
- GPUs are hidden by default and granted per job (`loop run --vram 8 -- …`), with a reserve kept on each GPU.
- CPU is shared by weight; thread counts are set from the free cores.

### Resilience
Usage limits are not failures: a refused turn is not counted, other CLIs keep going, and cut-off workers resume
with the same task at the reset. Failed meta turns retry with exponential back-off for hours before pausing.
A meta-work session that compacted too often hands off to a fresh one with the brief and pending events.

### Verifiable completion and observability
`goal.md` lines of the form `` - verify: `make test` `` run on the committed integration branch before a
`success` close is accepted. The closing report maps each criterion to its evidence and verdict.
`agentloop retro <workspace> <goal>` shows where tokens and time went: by session kind, context size, cache,
usage limits, jobs and human interventions.

## Architecture

```mermaid
flowchart TB
    H([Human]) -->|goals, notes, approvals, review| UI[Web UI]
    UI <--> CP

    subgraph CP[Control plane - FastAPI + SQLite]
        ENG[Engine: per-goal event loop, budgets, scheduling]
        GUARD[Guard hook: PreToolUse for every CLI]
        GIT[gitops: worktrees, merges, PRs]
        INFRA[Infra: RAM pool, VRAM grants, jobs, usage limits]
    end

    ENG -->|inbox events| MW[meta-work]
    MW -->|loop spawn / send / merge / done| ENG
    MW -->|loop advise| ADV[meta-advisor]
    ADV -->|Advice| ENG
    UI <-->|chat| MC[meta-chat]
    MC -->|note for approval| ENG

    ENG --> W1[worker: Claude Code]
    ENG --> W2[worker: Codex]
    ENG --> W3[worker: agy]
    W1 & W2 & W3 -->|digest| ENG

    W1 --- WT1[(wt/sid: role branch)]
    W2 --- WT2[(wt/sid: role branch)]
    MW --- INT[(wt/goal: integration branch)]
    WT1 & WT2 -. loop merge .-> INT
    INT -. push: PR .-> BASE[(base branch on origin)]
```

**Lifecycle of a goal**

1. **Kickoff.** You create a goal (spec, criteria, config); the meta-work starts with a brief that quotes them.
2. **Event loop.** Everything the meta-work must react to (worker digests, advice, notes, job results, budget,
   resource alerts, check-ins) lands in the goal's inbox. Each meta turn drains it; events stay in flight until the
   turn ends and return to the queue on a crash.
3. **Work.** The meta-work reasons and prototypes in the integration worktree, spawns workers for execution,
   merges their branches and consults the advisor on hard calls. The platform commits its changes under its name.
4. **Close.** `loop done --status success|partial|blocked` writes `report.md`; `verify:` lines must pass for
   `success`. You review, accept, and push a PR.

Each turn runs in its own `systemd-run --user --scope` with a private `TMPDIR`, inside the workspace's shared
virtualenv. Adapters normalise each vendor's JSON stream into one event model, so the engine, UI and digests are
CLI-agnostic.

## Quick start

**Requirements:** Linux or WSL2 with systemd, Python ≥ 3.10, git, and at least one logged-in agent CLI
(`claude`, `codex` or `agy`). The platform uses your existing CLI logins and never asks for API keys. `gh` is
optional, for opening pull requests.

```bash
git clone https://github.com/SangGold97/agent-loop.git
cd agent-loop
make setup                     # .venv + editable install with dev extras
make test                      # unit + end-to-end tests with a scripted fake agent (no API cost)
.venv/bin/agentloop smoke      # one tiny real turn per CLI, to check your logins
make serve                     # control plane + web UI on http://127.0.0.1:8765
```

Then, in the UI (or from the shell):

```bash
.venv/bin/agentloop init myproject --repo https://github.com/you/yourrepo.git   # or omit --repo for an empty repo
```

1. Open the workspace and create a goal: a title, a `spec.md` (context, requirements, constraints) and a
   `goal.md` (success criteria, optionally with `verify:` commands).
2. Pick models, effort and budget in the goal's **Config** tab, then **Start**.
3. Follow **Overview** and **Plan & Advice**; open any session's live log; add notes; chat with a meta-chat.
4. When the goal closes, read **Human report & notes**, inspect **Git**, **Accept**, then **Push** to open a PR.

To keep the platform running in the background use `make start` / `make stop` / `make logs` (installed by
`remote/server-finish.sh`). To run it on a GPU workstation and use the UI from a laptop, see
[remote/README.md](remote/README.md).

## Examples

### A large code project

*Goal: migrate a service from a synchronous ORM to an async stack without breaking its API.*

`spec.md` describes the codebase, the target stack and the constraints (public API frozen, no new runtime
dependencies beyond the listed ones). `goal.md`:

```markdown
- All endpoints serve through the async stack; no sync DB calls remain in request paths.
- p95 latency of the load test is no worse than on the base branch.
- verify: `make test`
- verify: `python scripts/check_no_sync_db.py`
```

The meta-work maps the codebase itself, then fans out: one worker per module group migrates its slice in its own
worktree, another writes the load-test harness, a third hunts for sync calls the checker misses. Digests come back
as claims; the meta-work re-runs the key tests itself, merges what holds into the integration branch and re-briefs
what does not. Before declaring the latency criterion met, the inverse-check makes it compare runs under the same
data and settings. You add a note mid-way ("keep the old session factory for the admin CLI"), and it takes effect
on the next tool call with mid-turn on. At the end, `verify:` lines run on the integration branch, the report maps
each criterion to evidence, and you open the PR.

### A long-running Kaggle competition

*Goal: beat a public-leaderboard score on a tabular competition, over several days, on one GPU.*

`spec.md` gives the competition rules, data paths under `data/`, the submission limits and the validation scheme to
trust. `goal.md` sets measurable milestones:

```markdown
- A reproducible CV pipeline whose fold scores correlate with the public LB (report the correlation).
- CV score ≥ 0.9150 with the documented pipeline, from a clean checkout.
- verify: `python -m pipeline.check_reproducible`
```

The meta-work owns the central question (`- own: does target encoding leak across folds?`) while workers run
feature sweeps and model families in parallel through `loop run --vram 6 -- python train.py …`. Training jobs
outlive turns and restarts; their results come back as events, so no agent sits polling a log. The RAM pool and
VRAM grants keep five concurrent experiments from killing each other. When a direction looks dead, the advisor is
asked to challenge the negative before it is dropped. Lessons that hold across goals ("this CV scheme matches the
LB; random K-fold does not") are curated into `meta/memory/`, so the next goal starts from them. If a usage limit
hits overnight, the goal waits for the reset and resumes by itself.

## Core concepts

| Concept | What it is |
|---|---|
| **Workspace** (`workspaces/<name>/`) | One project, itself a git repo: `repo/` (the project), the `meta/` and `worker/` harnesses, `goals/`, `data/` (shared datasets and checkpoints), `wt/` (worktrees) and a shared `.venv/`. |
| **Goal** (`goals/<slug>/`) | `spec.md`, `goal.md`, `goal.yaml` (human-owned); `plan.md` (the meta-work's current state, including what was ruled out); `notes.md`; `report.md`; `runs/<sid>/` evidence. Branches are `loop/<slug>/*`. Goals can start or resume now or on a schedule. |
| **Meta-work** | The one session that owns a goal, driven by inbox events. Rotates to a fresh session after `rotate_at_compact` compactions, through a `[Handoff]`. |
| **Meta-advisor** | A consultation opened with `loop advise`, in its own worktree; returns `[Advice]`. `--follow-up` resumes it. Shares the meta turn budget. |
| **Meta-chat** | Your chat with a goal (agent, model and effort chosen per chat); reads anything, changes no project code, steers only through approved notes. |
| **Worker** | A Claude Code, Codex or agy session on its own branch, briefed in plain prose. Its final reply becomes a **digest**; `loop show W --log` shows what it ran. |
| **Job** | A `loop run` command, run as a user service outside the turn, with its own log, RAM accounting and optional VRAM grant. |
| **Note** | Human guidance for the meta-work; overrides the plan. |

The `loop` CLI is how meta-agents drive the platform: `spawn`, `send`, `advise`, `merge`, `retire`, `stop`,
`ls`, `show`, `run`, `infra`, `budget`, `note`, `status` and `done` (`loop -h` inside a session).

## Guardrails

| Area | What the platform enforces |
|---|---|
| **Files** | `spec.md`, `goal.md`, `goal.yaml`, `loop.yaml` and `hooks.json` are human-owned: the guard blocks edits, and any that slip through are reverted after the turn (kept in `.loop/reverted/`, with an alert). |
| **Scope** | Workers stay in their worktree and `data/`; the meta-work changes code only in its integration worktree; advisors only in their own; meta-chats nowhere. Extra deny regexes come from `loop.yaml → guard`. |
| **Git** | No agent push; no agent commit to protected branches; the base branch moves only through your PR or your explicit merge. |
| **Instructions** | Agents read only their own layer's instructions: parent `CLAUDE.md` / `AGENTS.md` files are excluded, CLI auto-memory is off, and only MCP servers listed in `loop.yaml → mcp_servers` connect. |
| **Budget** | Concurrent workers, worker turns and meta turns are capped per goal. On exhaustion the meta-work gets one final turn to close. Three idle turns in a row with no change to the integration branch pause the goal. |
| **Processes** | Each turn runs in its own systemd scope with a private `TMPDIR`; leftovers are stopped and reported. In-turn polling (sleep loops, `tail -f`) is blocked in favour of `loop run`. |
| **Resources** | Shared RAM pool with ordered stopping of the newest heavy process; VRAM granted per job; disk, RAM, CPU and usage-limit alerts reach the meta-work as events. |
| **Web API** | Writes are accepted only from the UI's origin or from tokened agent sessions; CLI updates are refused while sessions of that CLI run, and each update is smoke-tested. |

## Configuration

Settings are layered: platform `DEFAULTS` < workspace `loop.yaml` < goal `goal.yaml`.

```yaml
defaults:
  meta_work:    {agent: claude, model: opus, effort: high, autocompact: 200k, rotate_at_compact: null, pursue: false}
  meta_advisor: {agent: claude, model: opus, effort: high, autocompact: 500k}
  workers:
    claude: {enabled: true, model: opus, effort: high, autocompact: 250k}
    codex:  {enabled: true, model: gpt-6-astra, effort: high}
    agy:    {enabled: false, model: gemini-4-argon, effort: high}
  budget: {max_concurrent_workers: 3, max_worker_turns: 40, max_meta_turns: 80}
  language: English        # human-facing text: plan, report, chat, advice
  mid_turn: false          # deliver messages after the current tool call
  inverse_check: true      # remind meta sessions to check the premise of loop note/done/stop
infra: {pool_reserve_gb: 3, vram_reserve_gb: 1}
stall_min: 90              # turns have no time limit; one silent this long has its command, then itself, stopped
job_timeout_h: 9
idle_checkin_min: 30
mcp_servers: []
```

The full, commented file is [templates/workspace/loop.yaml](templates/workspace/loop.yaml). Models and efforts
offered in the UI follow the installed CLI versions (**Agent CLIs** page).

## Repository guide

```
agentloop/
  server.py        FastAPI app: web UI, REST API, /api/agent/<cmd> for the loop CLI, server-sent events
  engine.py        Core logic: per-goal event loop, turns, workers, advisor, budgets, limits, mid-turn, pursue
  runner.py        Runs one CLI turn in a systemd scope; streams and normalises its JSON output
  adapters/        One adapter per CLI (claude.py, codex.py, agy.py) mapping vendor events to base.py's model
  agents.py        CLI discovery, model catalogue, usage-window probes, smoke tests, updates
  cli.py           `loop`, the command line meta-agents and workers use to drive the platform
  __main__.py      `agentloop`: serve, init, smoke, retro
  workspace.py     Workspace and goal layout, harness sync, per-layer Claude/Codex/agy settings, protected files
  guard.py         PreToolUse guard shared by every CLI (scope, protected files, git, polling, nudges)
  gitops.py        Worktrees, checkpoints, merges, integration branch, push and PR
  digest.py        Turns a worker's final reply into the event the meta-work reads
  infra.py         Host sampling: RAM pool, CPU, disk, GPUs and VRAM grants
  mailbox.py       Mid-turn delivery hook for Codex and agy
  pursue.py        Stop hook for Claude meta-work (pursue)
  retro.py         `agentloop retro`: read-only cost and behaviour review of a goal
  config.py, db.py Layered config; SQLite state (sessions, inbox, mail, jobs, notes)
  web/             Vanilla-JS UI (no build step)
templates/
  workspace/       Harness copied into new workspaces: meta/ and worker/ AGENTS.md, skills, memory, hooks, loop.yaml
  goal/            Starting spec.md, goal.md, plan.md, notes.md
tests/             Real server + scripted fake agent (fake_agent.py) for end-to-end tests at no API cost
remote/            Scripts to run the platform on a remote workstation over Tailscale and an SSH tunnel
```

`workspaces/` and `state/` hold live data under `AGENTLOOP_HOME` (the repo root by default) and are gitignored.
[AGENTS.md](AGENTS.md) is the developer guide for working on the platform itself.

## Contributing

Contributions are welcome: bug reports, adapters, harness improvements and documentation.

1. Fork, branch from `main`, and run `make setup`.
2. Read [AGENTS.md](AGENTS.md) for the architecture and conventions (PEP 8, about 88 columns, English, minimal
   changes, a short comment before each block of substantial logic).
3. Run `make test`; add or update tests. Changes to the meta/worker protocol usually need a matching change in
   `tests/fake_agent.py`.
4. Text that agents read (templates, prompts in `engine.py`, `loop` help) costs attention in every session: keep it
   short, state goals and reasons rather than rigid rules, and remove what a change makes obsolete.
5. Open a pull request describing the problem, the change and how you verified it. For a behaviour change in
   agents, include what you measured (for example with `agentloop retro`).

Please open an issue first for larger changes, such as a new adapter or a new session kind.

## Roadmap

Directions where help is most welcome:

- **More agent CLIs** through the `Adapter` interface (for example other open-source coding agents).
- **Portability:** macOS support and a container-based runner, alongside systemd scopes.
- **Stronger isolation:** optional sandboxed workers for untrusted repositories, beyond the mistake-oriented guard.
- **Evaluation:** a public benchmark of goals with `verify:` criteria to compare harness and model changes.
- **Packaging:** a PyPI release and a one-command installer.
- **Multi-host workers:** dispatch workers to several machines from one control plane.
- **Harness library:** shareable skills and memory packs for common project types (web services, ML competitions,
  research).

## License

[MIT](LICENSE) © SangGold97
