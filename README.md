# agent-loop

A local, human-on-the-loop platform that wraps **Claude Code**, **Codex** and **Antigravity** (`agy`) (headless CLIs).
You write a **spec** and a **goal**; a **meta-work** session (meta-agent) plans, writes prompts for
**worker** sessions, evaluates their evidence against the goal, and keeps iterating until it decides the goal is
done. You steer with notes, chat with a **meta-chat** session (meta-agent), review the report, and merge.

```
Human ──► UI (goals, live sessions, notes, meta-chat, infra)
            │
     control plane (FastAPI + SQLite)  ── budgets · guard · git · digests · infra caps
            │
   meta-work (meta-agent) ── `loop spawn / send / merge / done` ──► workers (Claude Code | Codex | agy)
                                                                  one git worktree + branch each
```

## Setup

```bash
make setup          # venv + editable install (needs git, and logged-in `claude` / `codex` / `agy` CLIs)
make serve          # http://127.0.0.1:8765
make start          # same, as the background service (make stop / make logs); needs remote/server-finish.sh
make test           # unit + end-to-end tests (scripted fake agent, no API cost)
.venv/bin/agentloop retro <workspace> <goal>   # how a goal ran: tokens, context, limits, jobs (read-only)
```

Requirements: Linux/WSL with systemd (for the shared RAM pool), Python ≥ 3.10.
The platform uses your existing CLI logins; it never asks for keys.
To run it on another machine and use the UI from this one, see [remote/README.md](remote/README.md).

## Concepts

| | |
|---|---|
| **Workspace** (`workspaces/<name>/`, own git) | One project: `repo/` (the project, cloned or empty), `meta/` + `worker/` harnesses, `goals/`, `data/`, `wt/` worktrees, and `.venv/`, the Python virtualenv every session of the workspace runs in. Every change is committed with its actor (`human`, `meta-work(<sid>)`, `control-plane`, `meta-chat(<sid>)`). |
| **Goal** (`goals/<slug>/`) | `spec.md`, `goal.md`, `goal.yaml` (human-owned), `plan.md` (meta-work: the current state, including what was ruled out), `notes.md`, `report.md`, `runs/<worker>/` evidence. The slug of the title is the goal id, also used in its branches `loop/<slug>/*` and its integration worktree `wt/<slug>/`, so a title whose slug is already taken in the workspace is refused. Start and resume run immediately or after a number of minutes (the schedule is kept across a restart and can be cancelled). |
| **Meta-work** | One meta session per goal, driven by events (kickoff, worker finished, note, goal changed, budget). It does simple work itself in the integration worktree, where the platform commits its changes as `meta-work(<sid>)` (before a spawn, merge or `loop done` and after each turn), and delegates the rest to workers. Claude sessions compact their context at `autocompact` tokens (defaults by role: meta-work 200k, workers 250k, advisor 500k); with `meta_work → rotate_at_compact: n`, a meta-work session compacted n times (Claude, Codex or agy) gets one last turn to bring `plan.md` up to date, taking no events, and the goal goes on in a fresh session that starts from a `[Handoff]` with the brief and the waiting events. |
| **Meta-chat** | Prompt-by-prompt chat bound to a goal (agent/model/effort chosen per chat); runs commands and tools freely but does not change project code, and steers the goal only through notes you approve. A chat is stored once you send its first message and can be deleted from its bar. |
| **Meta-advisor** | Consulted through `loop advise`, with agent/model/effort from `goal.yaml → meta_advisor`. Each question starts a new session right away, with its own worktree and branch to prototype in, while the meta-work turn that asked goes on; `loop advise --follow-up <sid>` instead resumes that consultation's session for one more turn on the same question, while `meta_advisor` still names its CLI (model/effort changes apply at once); a consultation still running gets the follow-up mid-turn or as its next turn. Its final text returns to the meta-work inbox as `[Advice]`; the Advisor button beside META-WORK opens its session log, without a chat composer. |
| **Worker** | A Claude Code, Codex or agy session (the meta-work picks the CLI and role; model/effort come from `goal.yaml` → `workers`), in its own worktree on `loop/<goal>/<role>-<sid>`; accepted work is merged into `loop/<goal>/integration`. It receives the meta-work's prompt as is and a generic `worker/AGENTS.md`, nothing about the platform; `.venv/` and `.artifacts/` stay out of git, and `.artifacts/` is kept in `runs/<sid>/artifacts/`. `loop retire W` removes a finished worker's worktree but keeps its branch and log; a worker without a worktree shows as retired and can no longer be sent, nor can a worker whose CLI the human disabled. |
| **Digest** | What a finished worker turn sends to the meta-work: a line naming the worker, role and turn, then its final reply as is (kept in `runs/<sid>/t<n>.out.md`). Its changes and the commands it ran are pulled on demand, with git and `loop show W --log`. |
| **Search** | A goal option (the `search` box in the config form; `goal.yaml → search`, default from `loop.yaml`) for goals with a number to raise. The layers stay as they are: the meta-work designs and decides, and starts the workers that build what is measured with `loop spawn --score`. After each turn of such a worker that changed files, the platform runs the goal's score command in a clean checkout of the turn's commit, like a verify command (time limit `job_timeout_h`), and reads its last output line that is a JSON object with a number `score` (higher is better; optionally `valid`, `summary`, and `digest`, which names what was built, so that a repeat shows as one); `{role}` in the command is replaced by the worker's role. The worker gets the result as its next turn and goes on from it in its slot, until a turn changes no file, three scored turns in a row set no new best of its own (the meta-work then decides whether to refine or change course; `loop send` continues the worker, still scored), a message or job result waits for it, or it is stopped. Each scored turn's digest carries its score and the goal's best with how long that has stood; while the worker goes on, those digests wait and reach the meta-work together. The score command is yours when you fill the `score command` field; left empty, the meta-work builds one from goal.md's criteria and names it in plan.md (`- score: \`cmd\``). `scores.md` in the goal dir lists every scored turn with what it tried; `loop ls`, the goal page and `agentloop retro` show the scores by role. A score is quick feedback, measured in the worker's own checkout: what must hold before a `success` close belongs in `verify:` lines. |
| **Mid-turn** | Off by default; the `mid-turn` box beside Claude in Chrome (`goal.yaml → mid_turn`) turns it on for every agent of the goal, at once. A message for an agent in a turn then reaches it after its current tool call instead of when the turn ends: worker digests, advice, `now` notes, job results and other events that would start the meta-work's next turn; `loop send` to a running worker; `loop advise --follow-up` to a running consultation; chat messages to a meta-chat that is answering. Claude takes them on stdin (stream-json input, as in its TUI); Codex and agy through a platform hook (`agentloop/mailbox.py`: Codex after each tool call, agy before each model call) that runs only while the session's mailbox flag exists. What a turn does not take (mid-turn off, a turn past 80% of `turn_timeout_min`, or one that ends first) goes the usual way: the meta-work's next turn, or a new turn of the worker, consultation or meta-chat. A budget end still opens its own final turn. |
| **goal.md** | Success criteria, free text. Lines `- verify: \`cmd\`` are run on the committed integration branch before a `success` close, in the workspace venv without a GPU and in the RAM pool, with whatever they leave running stopped afterwards (a run that edits tracked files is rejected and its edits and new files are undone); everything else is judged by the meta-work. |

## Guardrails (mistakes, not adversaries)

- One PreToolUse guard (`agentloop/guard.py`) serves both CLIs: no `git push`, no writes to human-owned files,
  workers confined to their worktree and `data/`, meta-work project changes confined to its goal's integration
  worktree, none from meta-chats, extra regexes from `loop.yaml → guard`. A meta turn that still changes `repo/`
  (or a meta-chat turn that changes the integration worktree) raises an alert.
- The same guard nudges meta sessions once per turn before `loop note|done|stop` to check the premise the step
  rests on (the `inverse-check` skill every layer has); repeating the call proceeds. The goal option
  `inverse_check` (config tab, default from `loop.yaml → defaults`) turns it off. An advisor is reminded once, in
  the first turn of a consultation, to write down its own view before it reads the meta-work's account
  (`plan.md`, `notes.md`, `meta/memory`); for this the meta layer's hook also sees `Read` and `Grep`.
- Claude sessions connect only the MCP servers in `loop.yaml → mcp_servers` (URLs; default none).
- Git hooks in the project repo block agent commits to protected branches and any agent push.
- Agents never touch the base branch. Accepting a goal removes its worktrees and keeps
  `loop/<goal>/integration`; **push** on the goal page then pushes that branch to `origin` and opens a pull request
  into the base branch with your `gh` login; merging the PR is yours. For a `repo/` without `origin`, **merge into
  base** merges that branch into the base branch in `repo/` as you (fast-forward when it can; refused with
  uncommitted changes or conflicts); with `origin` it is refused, so the base moves only through PRs. Starting a new goal first fast-forwards the
  local base branch from `origin` (the start is refused when it cannot fast-forward), so the goal builds on merged
  PRs. The base branch is `base_branch` from `goal.yaml`, or else the branch `repo/` had checked out when the goal
  started.
- Agents read only their own instructions: Claude sessions get `--settings` from `.loop/claude/<layer>-settings.json`
  (the layer's `hooks.json` plus `claudeMdExcludes` for every directory above `meta/` or the worktree), so a
  `CLAUDE.md`/`AGENTS.md` in the platform repo or another parent never reaches them. Their auto memory is off
  (it is shared by every worktree of `repo/`), so the workspace's `memory/` is the only long-term memory. Codex workers stop at the
  worktree's git root, and Codex meta sessions run with `project_root_markers=[]` so they read only `meta/`.
  agy sessions run agy's default agent, with your own agy skills, plugins and MCP servers, and stop at the git root
  as Codex does; their layer's instructions (mode text, `worker/AGENTS.md` and an index of `worker/skills/`) lead
  each turn's prompt, and the guard reaches them through `~/.gemini/config/plugins/agentloop/`, a plugin whose hook
  does nothing outside agent-loop sessions. agy takes `autocompact` through `AGY_CLI_AUTO_COMPACT_OVERRIDE`.
- After every agent turn the control plane reverts edits to `spec.md`, `goal.md`, `goal.yaml`, `loop.yaml`, `hooks.json`
  (the changed copy is kept in `.loop/reverted/<time>/`, and the UI shows an alert).
- Budgets (concurrency, worker/meta turns) are enforced by the control plane; advisor consultations count toward
  `max_meta_turns` alongside meta-work turns. On exhaustion the meta-work gets one final turn to close the goal,
  after outstanding advice arrives. With no worker or advisor running, the meta-work is prompted to continue
  after each turn; after three turns in a row that leave the integration branch unchanged, the goal pauses.
- A failed meta-work turn (an API or network error, a crash) is retried after 10 and 20 s; from the third failure
  in a row the goal waits 5 minutes, doubling up to an hour, with an alert each time, and pauses at the tenth
  (about four hours), so an outage does not need a human to resume the goal.
- A CLI's usage limit is not a failure: the meta-work waits for the announced reset while workers on the other
  CLI keep running, a refused turn is not counted, and spawns on that CLI are refused until the reset. At the
  reset the platform resumes the workers and consultations the limit cut off with the same task, alongside the
  meta-work, and tells the meta-work when one cannot go on (budget, slots, a disabled CLI). A worker or
  consultation whose `loop run` job ends, or which gets a message, while its CLI is at the limit is resumed with
  them at the reset too; if it cannot go on then, the job results go to the meta-work.
  The platform records how much of each CLI's usage windows is used after every turn (Claude's
  `rate_limit_event`, Codex's rollout, `agy -p /usage`) and, so that use outside agent-loop counts too, every 10
  minutes and on the Agent CLIs page's refresh button without a model call (`claude -p /usage`, `codex app-server`,
  `agy -p /usage`). It shows them on that page and in `loop infra`; once a window passes 90%, the meta-work of every running
  goal whose config uses that CLI is told so with its next turn.
- A meta-work turn carries its events and nothing else: the budget reaches it only once exhausted, and resources
  reach it as events when they run low (RAM refusals, free disk under 10 GB, usage limits); `loop infra` and `loop budget` show the rest on demand.
- Every turn runs in its own `systemd-run --user --scope`. Processes still running when the CLI exits (a job the
  agent backgrounded) are stopped and named in the digest, detached jobs aside (below); orphans are stopped on
  restart. Each turn also gets its
  own `TMPDIR`, removed when the turn ends, so scratch files never pile up in `/tmp`. GPUs are hidden from every
  session; a job sees one only through `loop run --vram` (below).
- RAM is one pool for all sessions: their scopes share a slice capped at host RAM minus `pool_reserve_gb`, so an
  out-of-memory kill stays among agent processes. Nothing is reserved up front: heavy jobs run through
  `loop run -- <cmd>` in a scope of their own, and the platform watches the whole pool every 2 s. While it is
  over 90% used, `loop run` waits (one job starts per sample, so the next sees what the last one took), and
  spawns, sends and advice are refused; the refused goal waits without counting as idle and gets an event once
  the pool has room. Above 95%, the newest heavy process (a `loop run` job, or a tool process of a turn holding
  1 GB or more; never an agent CLI or a `loop run` helper) is stopped, one every 5 s, so the jobs that were there
  first keep running; its `loop run` prints why. The kernel's OOM killer, should the pool run out between
  samples, takes them in the same order (`oom_score_adj` from 1000 for the newest heavy one, 200 for other tool
  processes, 0 for CLIs; helpers and light jobs keep their user service's default). If the helper dies, the platform stops the job with it. Processes outside
  the platform can still exhaust the host's reserve. The digest reports the processes killed for memory in a turn.
- CPU is shared by weight, never reserved or waited for: an idle core goes to whoever wants it. Every turn and job
  scope has the same `CPUWeight`, so under contention busy jobs split the CPU per scope rather than per thread, and
  the pool slice as a whole yields to the platform server and the human's own programs. A `loop run` job gets
  `OMP_NUM_THREADS`, `MKL_NUM_THREADS` and `OPENBLAS_NUM_THREADS` set to the cores the running jobs leave free (at
  least 2) and `OMP_WAIT_POLICY=PASSIVE`, unless its environment sets them. When the CPU averages 90% or more over
  10 minutes, running goals hear it once (again after it falls below 70%); `loop infra` shows that average.
- `loop run` runs the job's helper as a user service outside the turn's scope and shows its output for up to
  90 seconds: a job that ends by then returns its exit code; a longer one runs on in the background and the agent
  continues its work or ends its turn instead of polling. Meta and worker instructions send heavy jobs and any
  command that may take over 2 minutes this way; short commands run as usual. The job stays in the pool, survives
  a platform restart and is stopped after `job_timeout_h` (9 h); a `loop run` inside it belongs to the job. A
  worker's digest names its jobs still running at the end of its turn. The log starts with the job's provenance
  (commit, clean or dirty tree, worktree, start time); its result repeats it with run time and peak RAM. When a job ends, the platform resumes the worker with its exit status and the path of its log,
  right after its turn if one is running; when that turn cannot start (budget, RAM, usage limit), or the job is
  the meta-work's, the result goes to the meta-work as an event. `loop stop` stops one job, or a worker with its
  jobs, and a goal that stops stops its jobs.
- When every agent of a running goal has been idle for `idle_checkin_min` (30) minutes with nothing queued for the
  meta-work, the meta-work gets a `[Check-in]` naming the running jobs and their logs, so a job that hangs or goes
  wrong is looked at before it ends; if all is well it ends its turn. A turn on a check-in alone costs no meta turn
  of the budget.
- The meta-work keeps a line of its own in plan.md (`- own: <question>`): the question the outcome depends on
  most, which it works first-hand even when a worker or the advisor is on it too. With pursue on (the `pursue` box
  beside Claude in Chrome, `goal.yaml → meta_work.pursue`, Claude meta-work only), a meta-work turn about to end
  while workers, advisors or jobs still run (or wait for a usage-limit reset) is asked by its Stop hook
  (`agentloop/pursue.py`) to go on in the same turn: to test the weakest assumption under its line, to let its last
  attempt choose the next, then to audit its conclusions and carry unfinished work further. Each message names how
  long the turn has run and what is in flight. After three, the turn may end; an event the turn takes starts them
  afresh, and one it cannot take ends it. Three turns in a row that end so within 15 minutes in all make the
  platform ask the advisor to challenge how they ended (`[Challenge]`); the advice reaches the meta-work as usual.
- VRAM is granted per job: `loop run --vram <GB> -- <cmd>` waits until one GPU has that much left
  to grant (its total minus `vram_reserve_gb`, minus every grant in full and what other programs use), then shows
  the job that GPU alone. VRAM has no hard cap, so a job may use more than its grant while the GPU has room; once
  less than `vram_reserve_gb` is free there, the newest job with processes on that GPU is stopped, as the RAM pool
  stops its newest heavy process (the newest job granted the GPU where the driver names no processes), and memory
  outside the platform's jobs stops nothing. Where the driver gives no memory per process (WSL), the jobs together
  are measured by what the GPU uses above its level without grants, which the job's record keeps. GPUs are
  read every 10 s on their own thread (CPU, RAM and disk every 2 s); while `nvidia-smi` hangs, the infra page marks the last reading stale and no job is
  stopped on it.
- Events handed to a meta-work turn stay "in flight" until it completes, those it took mid-turn included; a crash,
  restart or stop puts them back. Messages for a worker, advisor or meta-chat whose turn a restart cut off are not
  delivered; the restart event names those workers and consultations.
- The advisor builds only in its own worktree: the guard blocks its edits elsewhere in the workspace except
  `data/` and its turn's `$TMPDIR`, its `loop` token permits read commands and `loop run` (a job still running
  when the turn ends resumes the consultation with its result, outside the worker concurrency; one that ended
  during the turn joins that turn's advice), and a turn that still changes `repo/` or the
  integration worktree raises an alert. The meta-work takes its branch with `loop merge`. A stopped or interrupted consultation reports its status
  back to the inbox and is never rerun by the platform; queued requests survive a server restart. A quota-refused consultation is refunded from the shared meta turn budget and asked again at the reset.
- The API accepts writes only from the UI's own origin or non-browser clients. CLI updates (Agent CLIs page) are
  refused while sessions of that CLI are running, and each update is followed by a smoke turn.

## Customising per project

Edit the workspace harness from the UI (workspace page → Harness) or any editor:
`meta/AGENTS.md` (meta-work/meta-chat/advisor behaviour), `worker/AGENTS.md`, `*/skills/<name>/SKILL.md` (shared by all CLIs),
`*/memory/`, `*/docs/`, `*/hooks.json`, optional `*/codex.toml` (extra Codex config). The project's own
`CLAUDE.md`/`AGENTS.md` in `repo/` still apply to workers.
