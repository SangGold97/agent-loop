"""Goal engine: event-driven meta-work turns, workers, meta-chats, notes, budgets, review."""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

import psutil
import yaml

from . import agents, digest, gitops, workspace
from .adapters import ADAPTERS, RunSpec
from .config import DEFAULTS, PYTHON, home, goal_config, mailbox, state_dir, workspace_config
from .db import DB
from .infra import (GPU_STALE_S, SAMPLE_S, Infra, cgroup_dir, cgroup_pids, scope_cpu_s, scope_memory, set_oom_adj,
                    tree_cpu_s, tree_rss)
from .runner import (Runner, child_env, job_scope_argv, job_unit, jobs_tmp_root, kill_unit, pool_cgroup,
                     scratch_root, systemd_available, unit_prefix)

log = logging.getLogger("agentloop")
VERIFY_TIMEOUT_S = 900
SCORE_PATIENCE = 3  # scored turns in a row without a new best of its own after which a worker reports
# What a scored worker is told: with its task, and with each score of its work
SCORE_BRIEF = ("\n\n[Score] Each time your turn ends, your checkout as you leave it is scored with `{cmd}` in a clean "
               "copy, and the result comes back to you to go on from. When you see no further step worth scoring, "
               "end with a turn that changes no file: its reply is your report.")
SCORE_GO_ON = ("[Score] Your checkout as your last turn left it: {line}. Your best: {own}; the best overall: {best}. "
               "Go on from here with the step this result points to. When you see no step likely to beat it, change "
               "no file and reply with your report.")
PREFIX = {"meta-work": "mw", "worker": "w", "meta-chat": "mc", "meta-advisor": "ma"}
LIMIT_SLACK_S = 60  # retry this long after a vendor's announced usage-limit reset
# A failing meta-work turn is retried after FAIL_RETRY_S x its failure streak; from the third failure in a row the
# goal waits FAIL_BACKOFF_MIN minutes, doubling up to FAIL_BACKOFF_MAX_MIN, and pauses at FAIL_PAUSE failures
# (about four hours), since outages such as API or network errors often outlast a few quick retries
FAIL_RETRY_S = 10
FAIL_BACKOFF_MIN = 5
FAIL_BACKOFF_MAX_MIN = 60
FAIL_PAUSE = 10
VRAM_SETTLE_S = 10  # a GPU is not policed again this long after a job on it was stopped, while its memory frees
RAM_SETTLE_S = 5  # likewise for the RAM pool
RAM_ADMIT = 0.90  # share of the RAM pool in use from which `loop run`, spawn, send and advise wait
RAM_KILL = 0.95  # share in use from which the newest heavy process is stopped
HEAVY_GB = 1.0  # a tool process or job this large may be stopped to save the pool
GRANT_SAMPLES = ("rss_gb", "peak_gb", "oom", "cpu", "cpu_cores")  # a job's measurements, not kept in its jobs-table record
AGENT_PROCS = {"claude", "codex", "agy"}  # an agent CLI's own processes, never stopped for RAM
QUOTA_WARN = 0.9  # share of a CLI's usage window past which running goals hear it is running out
QUOTA_REFRESH_S = 180  # every CLI's usage windows are reread this often, to count use outside agent-loop
DISK_WARN_GB = 10  # free disk below which running goals hear it is running out (again once back above twice that)
CPU_WARN_PCT = 90  # 10-minute mean CPU use from which running goals hear the CPU is saturated (again once below 70)
CPU_REARM_PCT = 70
MIN_JOB_THREADS = 2  # fewest BLAS/OpenMP threads a `loop run` job gets by default, however busy the CPU is
JOB_WAIT_S = 90  # how long `loop run` shows a job's output before leaving it to run in the background
# Mid-turn delivery: the events that would start the meta-work's next turn reach its running turn instead (a budget
# end opens its own final turn), and no turn past this share of turn_timeout_min gets more: it ends, and the next
# turn gets what waits
MID_TURN_KINDS = ("worker_done", "advice", "note", "system", "file_changed")
MID_TURN_UNTIL = 0.8
# Pursue (Claude meta-work, `meta_work.pursue`): a turn about to end while work is in flight is asked to go on by
# its Stop hook, with these messages in turn; once all were used since the turn's last event, it may end. None says
# how many there are or what ends them, so no answer opts out of the pursuit
PURSUE_TEXTS = (
    "You have worked {elapsed} on this turn; the goal is still open, with work in flight: {waits}. That work "
    "answers the questions you handed out; the reasoning that ties them together is yours. Your own line: {own}. "
    "Which assumption under it have you not tested yourself? Pick the weakest, design the cheapest check that "
    "could prove it wrong, and run it. If you are stopping on a conclusion, such as no line can move or a "
    "direction is closed, that conclusion is the assumption to test first: use the inverse-check skill on it.",
    "{elapsed} into this turn; in flight: {waits}. Look at what your last attempt returned, including what "
    "surprised you or failed. What does it change in your picture of the problem? Let that, rather than the plan "
    "as it stood, choose the next attempt on your own line ({own}): the one whose result would most change what "
    "you decide next. A worker or the advisor on the same question is no reason to stop; your attempt starts "
    "from what you know and they do not.",
    "{elapsed} into this turn; in flight: {waits}. Before you stop, audit the conclusions your plan now rests on: "
    "what you treat as closed, what you believe cannot work, what you take a stage to cost at best. For each, ask "
    "whether you saw the evidence yourself or took it from a report or a paper estimate. Take the weakest and try "
    "to break it now, with the inverse-check skill or a small direct test. Then go back to the work you left "
    "unfinished, the half-built trial, the derivation you set aside, the check you deferred, and carry it one "
    "step further with what this turn has taught you.",
)
# CHALLENGE_TURNS meta-work turns in a row that each used every pursue message yet ran under CHALLENGE_MIN minutes
# in all start a consultation that challenges how they ended
CHALLENGE_TURNS = 3
CHALLENGE_MIN = 15
CHALLENGE_TEXT = """[Challenge] The platform opened this consultation, not the meta-work. Its last {n} turns ended
within {mins} in all, each after it was asked three times to go on, while work was in flight: {waits}. Its own
line: {own}. How those turns ended:

{stops}

Challenge the premise of those stops: find what it treats as settled or impossible without having tested it, and
the line that can move now. Test what you can before you answer; your advice goes to the meta-work."""


def clock(ts: float) -> str:
    """Local wall time for agent-facing messages: HH:MM today, with the date otherwise."""
    fmt = "%H:%M" if time.strftime("%x", time.localtime(ts)) == time.strftime("%x") else "%Y-%m-%d %H:%M"
    return time.strftime(fmt, time.localtime(ts))


def span(secs: float) -> str:
    """A duration for agent-facing messages."""
    return f"{secs:.0f} s" if secs < 90 else f"{secs / 60:.0f} min" if secs < 5400 else f"{secs / 3600:.1f} h"


def leftover_note(cmds: tuple[str, ...], whose: str) -> str:
    """Tell the meta-work that a turn ended with processes still running, which the platform stopped."""
    more = f" (+{len(cmds) - 5} more)" if len(cmds) > 5 else ""
    return (f"[System] Processes still running when {whose} ended were stopped; their results may be "
            "incomplete: " + "; ".join(f"`{c}`" for c in cmds[:5]) + more)


# How pending_text announces job results; a turn held for a usage-limit reset may carry them
JOB_DONE = re.compile(r"The `loop run` job is done with the result of (j-[0-9a-f]+(?:, j-[0-9a-f]+)*)\.")


def rotate_count(value) -> int | None:
    """`rotate_at_compact` as a positive whole number of compactions; empty or invalid means never."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def resumed_task(agent: str, task: str) -> str:
    """The prompt that resumes a turn a usage limit cut off: the same task, wrapped once."""
    head = "[System] Your last turn was cut off by the "
    if task.startswith(head):
        return task
    return (f"{head}{agent} usage limit, which has now reset. Continue the same task from where it stopped; "
            f"your uncommitted work was saved on your branch. The task was:\n\n{task}")


class AgentError(Exception):
    """A refused agent/human request; the message is returned verbatim."""


class Bus:
    """Fan-out of live events to SSE subscribers."""

    def __init__(self):
        self.subs: set[asyncio.Queue] = set()

    def publish(self, evt: dict) -> None:
        evt.setdefault("ts", time.time())
        for q in list(self.subs):
            try:
                q.put_nowait(evt)
            except asyncio.QueueFull:
                pass

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=5000)
        self.subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.subs.discard(q)


class Engine:
    def __init__(self, api_url: str):
        self.api_url = api_url
        self.db = DB(state_dir() / "agentloop.db")
        self.bus = Bus()
        self.runner = Runner()
        self.infra = Infra(str(home()))
        self.meta_active: set[tuple[str, str]] = set()
        self.vendor_limits: dict[str, float] = {}  # agent CLI -> when its usage limit resets
        self.waking: set[tuple[str, str]] = set()  # goals whose meta-work waits for a usage-limit reset
        self.retry_at: dict[tuple[str, str], float] = {}  # goals whose failing meta-work waits to try again
        self.handing_off: set[str] = set()  # meta-work sessions in their last turn before a rotation
        self.resuming: dict[str, float] = {}  # agent CLI -> the reset its cut-off workers and advisors wait for
        # Each CLI's usage-limit windows as its last turn reported them, kept across restarts; the windows over
        # QUOTA_WARN that running goals were already told about
        try:
            self.quotas: dict[str, dict] = json.loads((state_dir() / "quotas.json").read_text())
        except (OSError, ValueError):
            self.quotas = {}
        self.quota_warned: set[tuple[str, str]] = set()
        self.disk_warned = False
        self.cpu_warned = False
        self.int_locks: dict[tuple[str, str], threading.Lock] = {}  # one per goal's integration worktree
        self.tasks: set[asyncio.Task] = set()
        self.task_goal: dict[asyncio.Task, tuple[str, str]] = {}  # tasks working on a goal, awaited by deletes
        self.chat_tasks: dict[str, asyncio.Task] = {}  # meta-chat -> its running turn, awaited by its delete
        self.agent_ops: dict[str, dict] = {}
        # Running `loop run` jobs (with their VRAM grants), the requests still waiting to start, and each running
        # turn's memory record; all of it lives only as long as the turns, so a restart starts empty, but for the
        # detached jobs, which `startup` restores from the jobs table
        self.grants: dict[int, dict] = {}
        # Keys start from the clock, so a `loop run` helper that outlived a restart (inside a detached job) never
        # releases a newer grant by its old key
        self.grant_ids = itertools.count(int(time.time() * 1000))
        self.ram_waiting: dict[int, dict] = {}
        self.turn_mem: dict[str, dict] = {}
        self.ram_wait_goals: set[tuple[str, str]] = set()  # goals refused a dispatch while the pool was full
        self.ram_admitted = 0.0  # sample time of the last job started; the next one waits for a newer sample
        # Per GPU index, the VRAM in use while none of its grants was active: where the driver lists no processes
        # (WSL), what a GPU uses above it is its jobs'. Grants stopped for RAM or VRAM -> (session, what `loop run`
        # reports)
        self.vram_base: dict[int, float] = {}
        self.stopped: dict[int, tuple[str, str]] = {}
        self.job_watched: set[str] = set()  # jobs whose `loop run` still shows them, which reports their end
        # Turns running now (start time, turn number, event log), and how many messages each took while it ran
        self.live_turns: dict[str, dict] = {}
        self.scoring: dict[str, asyncio.Task] = {}  # worker -> the run of the score command on its turn
        self.mid_turn_got: dict[str, int] = {}
        # Pursue: per meta-work turn, the messages asked since its last event and whether it ended with all used;
        # per goal, the recent turns (seconds, final reply) that did so in a row (Engine.challenge)
        self.pursuits: dict[str, dict] = {}
        self.quick_stops: dict[tuple[str, str], list[tuple[float, str]]] = {}
        self.vram_settle: dict[int, float] = {}  # GPU index -> until when it is left alone after a stop
        self.ram_settle = 0.0  # until when the RAM pool is left alone after a stop
        self.bin_dir = state_dir() / "bin"
        self.bin_dir.mkdir(exist_ok=True)
        shim = self.bin_dir / "loop"
        shim.write_text(f'#!/bin/sh\nexec "{PYTHON}" -m agentloop.cli "$@"\n')
        shim.chmod(0o755)

    # ---------- plumbing ----------
    def spawn(self, coro, goal: tuple[str, str] | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        if goal:
            self.task_goal[task] = goal
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self.tasks.discard(task)
        self.task_goal.pop(task, None)
        if not task.cancelled() and task.exception():
            log.error("background task failed", exc_info=task.exception())
            self.bus.publish({"type": "error", "text": repr(task.exception())})

    def limit_until(self, agent: str) -> float | None:
        """Reset time of the agent CLI's usage limit while it is still in force."""
        until = self.vendor_limits.get(agent)
        if until and until > time.time():
            return until
        self.vendor_limits.pop(agent, None)
        return None

    def goal_agents(self, ws: str, gid: str) -> set[str]:
        """The CLIs the goal's config gives a role: its meta-work, its advisor and its enabled workers."""
        mc = goal_config(self.wsp(ws), gid)["goal"]
        return {mc["meta_work"]["agent"], mc["meta_advisor"]["agent"],
                *(a for a, w in mc["workers"].items() if w.get("enabled", True))}

    def set_quota(self, agent: str, windows: list[dict], ts: float = 0.0, full: bool = False) -> None:
        """Keep a CLI's latest usage-limit windows, reported at `ts` (0: now). A report older than the kept one is
        dropped. Windows a turn's report leaves out keep their last reading until their reset passes; a `full` one
        (the CLI's usage command) replaces them all. When one passes QUOTA_WARN, every running goal
        whose config uses that CLI hears it once (deferred, so no meta turn is spent on it) and can move new workers to another CLI before
        this one refuses them; it hears again only after the window has dropped below QUOTA_WARN."""
        ts, old = ts or time.time(), self.quotas.get(agent) or {}
        if ts < old.get("ts", 0):
            return
        kept = [] if full else [w for w in old.get("windows", []) if not w.get("resets_at") or w["resets_at"] > ts]
        merged = {w["name"]: w for w in kept} | {w["name"]: w for w in windows}
        self.quotas[agent] = {"ts": ts, "windows": list(merged.values())}
        with contextlib.suppress(OSError):
            (state_dir() / "quotas.json").write_text(json.dumps(self.quotas))
        self.publish("quota", agent=agent, **self.quotas[agent])
        for w in windows:
            key = (agent, w["name"])
            if w["used"] < QUOTA_WARN:
                self.quota_warned.discard(key)
                continue
            if key in self.quota_warned:
                continue
            self.quota_warned.add(key)
            reset = f", which resets at {clock(w['resets_at'])}" if w.get("resets_at") else ""
            text = (f"{agent} has used {w['used']:.0%} of its {w['name']} usage window{reset}; prefer another CLI "
                    "for new workers and sends until then.")
            # Once per window and goal, also across restarts (the reset time is rounded: CLIs report it apart)
            once = f"quota {agent} {w['name']} {round((w.get('resets_at') or 0) / 900)}"
            for g in self.db.q("SELECT ws, id FROM goals WHERE status='running'"):
                if agent not in self.goal_agents(g["ws"], g["id"]) or self.db.one(
                        "SELECT 1 FROM inbox WHERE ws=? AND goal=? AND json_extract(payload, '$.key')=?",
                        g["ws"], g["id"], once):
                    continue
                self.db.push_inbox(g["ws"], g["id"], "system", {"text": f"[System] {text}",
                                   "until": w.get("resets_at")}, deferred=True, key=once)
                self.publish("alert", ws=g["ws"], goal=g["id"], text=text)

    def check_disk(self, free_gb: float) -> None:
        """Wake every running goal's meta-work once when free disk falls below DISK_WARN_GB, since builds, jobs
        and commits start failing soon after; it hears again only after free disk has recovered."""
        if free_gb >= 2 * DISK_WARN_GB:
            self.disk_warned = False
        if free_gb >= DISK_WARN_GB or self.disk_warned:
            return
        self.disk_warned = True
        text = (f"Only {free_gb} GB of disk is free; delete large outputs you no longer need and avoid jobs that "
                "write a lot until there is more.")
        for g in self.db.q("SELECT ws, id FROM goals WHERE status='running'"):
            self.db.push_inbox(g["ws"], g["id"], "system", {"text": f"[System] {text}"})
            self.kick(g["ws"], g["id"])
            self.publish("alert", ws=g["ws"], goal=g["id"], text=text)

    def check_cpu(self) -> None:
        """Tell every running goal once when the CPU has been saturated for 10 minutes. Nothing is refused for CPU:
        busy jobs share it, so more parallel heavy work only slows each of them. The note waits for the next event
        rather than waking the meta-work, and comes again only after the CPU has calmed down."""
        if len(self.infra.history) < self.infra.history.maxlen:
            return
        avg = self.infra.cpu_avg()
        if avg < CPU_REARM_PCT:
            self.cpu_warned = False
        if avg < CPU_WARN_PCT or self.cpu_warned:
            return
        self.cpu_warned = True
        text = (f"The CPU has been {avg:.0f}% busy over the last 10 minutes; running jobs share it, so more heavy "
                "work in parallel only slows each of them.")
        for g in self.db.q("SELECT ws, id FROM goals WHERE status='running'"):
            self.db.push_inbox(g["ws"], g["id"], "system", {"text": f"[System] {text}"}, deferred=True)
            self.publish("alert", ws=g["ws"], goal=g["id"], text=text)

    def job_threads(self) -> int:
        """Default BLAS/OpenMP thread count for a job starting now: the cores the running jobs leave free. A job
        counts with the cores it was last measured using, or with its own default until its first measurement, so
        the agent CLIs' small use does not shrink it and two jobs started together do not both take every core."""
        cpus = self.infra.latest()["cpus"] or 1
        busy = sum(g["cpu_cores"] if "cpu_cores" in g else g.get("threads", 0) for g in self.grants.values())
        return max(MIN_JOB_THREADS, min(cpus, int(cpus - busy)))

    def quota_text(self) -> str:
        """Each CLI's usage-limit windows as last reported; a window whose reset has passed counts as unused."""
        now, parts = time.time(), []
        for agent, q in sorted(self.quotas.items()):
            windows = []
            for w in q["windows"]:
                reset = w.get("resets_at")
                used = 0.0 if reset and reset <= now else w["used"]
                windows.append(f"{w['name']} {used:.0%}" + (f" until {clock(reset)}" if used >= 0.5 and reset else ""))
            parts.append(f"{agent} {', '.join(windows)} (as of {clock(q['ts'])})")
        return "CLI usage limits: " + "; ".join(parts) if parts else ""

    def wake_at(self, ws: str, gid: str, until: float) -> None:
        """Resume a goal's meta-work once its CLI's usage limit resets. The task is not tied to the goal, so a
        delete does not wait for it."""
        if (ws, gid) in self.waking:
            return
        self.waking.add((ws, gid))

        async def wake():
            try:
                await asyncio.sleep(max(0.0, until - time.time()) + LIMIT_SLACK_S)
            finally:
                self.waking.discard((ws, gid))
            if self.db.one("SELECT 1 FROM goals WHERE ws=? AND id=? AND status='running'", ws, gid):
                self.kick(ws, gid)
        self.spawn(wake())

    def wake_limited(self, agent: str, until: float) -> None:
        """Resume the workers and advisors a usage limit of `agent` cut off once it resets, at the same time
        as a meta-work waiting for it (wake_at)."""
        if self.resuming.get(agent, float("inf")) <= until:
            return
        self.resuming[agent] = until

        async def wake():
            await asyncio.sleep(max(0.0, until - time.time()) + LIMIT_SLACK_S)
            if self.resuming.get(agent) == until:
                self.resuming.pop(agent)
            self.resume_limited(agent)
        self.spawn(wake())

    def resume_limited(self, agent: str) -> None:
        """Give each session a reset usage limit cut off the task of its cut-off turn again; the meta-work
        hears of one that cannot go on."""
        if until := self.limit_until(agent):  # a later turn hit the limit again
            self.wake_limited(agent, until)
            return
        for s in self.db.q("SELECT * FROM sessions WHERE agent=? AND resume_at IS NOT NULL ORDER BY created",
                           agent):
            if s["resume_at"] > time.time():  # cut off by a later limit
                self.wake_limited(agent, s["resume_at"])
                continue
            sid, ws, gid, prompt = s["id"], s["ws"], s["goal"], s["resume_prompt"] or ""
            woken = JOB_DONE.search(prompt)  # the held turn carries the results of these jobs
            self.db.update("sessions", {"id": sid}, resume_at=None, resume_prompt=None)
            m = self.db.goal(ws, gid)
            if not m or s["status"] in ("running", "queued"):  # gone, or the meta-work sent it again
                continue
            # The same checks as a send or follow-up by the meta-work, the limit aside
            try:
                if m["status"] != "running":
                    raise AgentError("the goal is not running")
                self.check_agent_current(s)
                if s["kind"] == "worker":
                    if not Path(s["cwd"]).exists():
                        raise AgentError("its worktree no longer exists")
                    self.check_dispatch(ws, gid)
                else:
                    self.check_meta_turns(ws, gid)
            except AgentError as exc:
                # Job results it was holding exist nowhere else, so they go to the meta-work
                held = f"\n{prompt}" if woken else ""
                self.db.push_inbox(ws, gid, "system", {"text": (
                    f"[System] {sid} was not resumed after the {agent} usage limit reset ({exc}); pass its task "
                    f"on again if it is still needed.{held}")})
                self.kick(ws, gid)
                continue
            if s["kind"] == "worker":
                self.db.update("sessions", {"id": sid}, status="running")
                self._count_dispatch(ws, gid)
                self.spawn(self.worker_turn(sid, prompt, woken=woken.group(1) if woken else ""), goal=(ws, gid))
            else:
                self.queue_advice(ws, gid, s, prompt)

    def publish(self, kind: str, **data) -> None:
        self.bus.publish({"type": kind, **data})

    @staticmethod
    def wsp(ws: str) -> Path:
        return workspace.ws_path(ws)

    def gdir(self, ws: str, gid: str) -> Path:
        return workspace.goal_dir(self.wsp(ws), gid)

    def logs(self, ws: str, sid: str) -> tuple[Path, Path]:
        base = self.wsp(ws) / ".loop" / "sessions"
        base.mkdir(parents=True, exist_ok=True)
        return base / f"{sid}.raw.jsonl", base / f"{sid}.events.jsonl"

    def goal_row(self, ws: str, gid: str) -> dict:
        if not (self.gdir(ws, gid) / "goal.yaml").exists():
            raise AgentError(f"goal {ws}/{gid} not found")
        row = self.db.goal(ws, gid)
        if not row:
            self.db.x("INSERT OR IGNORE INTO goals(ws, id, status) VALUES(?,?,?)", ws, gid, "draft")
            row = self.db.goal(ws, gid)
        return row

    def set_goal(self, ws: str, gid: str, **fields) -> None:
        self.db.update("goals", {"ws": ws, "id": gid}, **fields)
        if "status" in fields:
            self.publish("goal_status", ws=ws, goal=gid, status=fields["status"])

    @contextlib.asynccontextmanager
    async def int_lock(self, ws: str, gid: str):
        """Serialize git work in a goal's single integration worktree (checkpoints, merges, verify runs). The
        lock is taken in a thread so a waiting caller never stalls the event loop."""
        lock = self.int_locks.setdefault((ws, gid), threading.Lock())
        await asyncio.to_thread(lock.acquire)
        try:
            yield
        finally:
            lock.release()

    def checkpoint(self, ws: str, gid: str, sid: str, why: str) -> str:
        """Commit the meta-work's own changes in the integration worktree; the caller holds the integration lock."""
        try:
            return gitops.checkpoint(self.wsp(ws), gid, f"meta-work({sid})", f"meta-work({sid}): {why}")
        except RuntimeError as exc:
            raise AgentError(f"could not commit your changes in the integration worktree: {exc}") from None

    @staticmethod
    def checkout_state(path: Path) -> str:
        """Branch, HEAD and uncommitted files of a checkout, to notice a turn that changed one it must not touch."""
        if not path.exists():
            return ""
        return "\n".join(gitops.git(path, *args, check=False)
                         for args in (("symbolic-ref", "-q", "HEAD"), ("rev-parse", "HEAD"), ("status", "--porcelain")))

    def workers(self, ws: str, gid: str, running_only: bool = False) -> list[dict]:
        rows = self.db.q("SELECT * FROM sessions WHERE ws=? AND goal=? AND kind='worker' ORDER BY created",
                         ws, gid)
        return [r for r in rows if r["status"] == "running"] if running_only else rows

    def advisors(self, ws: str, gid: str) -> list[dict]:
        return self.db.q("SELECT * FROM sessions WHERE ws=? AND goal=? AND kind='meta-advisor' "
                         "AND status IN ('queued', 'running') ORDER BY created", ws, gid)

    def new_session(self, ws: str, gid: str, kind: str, role: str, conf: dict, cwd: Path,
                    parent: str | None = None, branch: str | None = None, sid: str | None = None) -> dict:
        sid = sid or f"{PREFIX[kind]}-{secrets.token_hex(3)}"
        now = time.time()
        self.db.x("INSERT INTO sessions(id, ws, goal, kind, parent, role, agent, model, effort, "
                  "autocompact, cwd, branch, status, token, created, updated) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  sid, ws, gid, kind, parent, role, conf["agent"], conf.get("model"), conf.get("effort"),
                  None if conf.get("autocompact") is None else str(conf.get("autocompact")), str(cwd), branch,
                  "idle", secrets.token_hex(16), now, now)
        self.publish("session_status", ws=ws, goal=gid, session=sid, status="idle")
        return self.db.session(sid)

    # ---------- lifecycle ----------
    async def startup(self) -> None:
        # Worker scopes left over from an unclean shutdown would keep writing into worktrees
        subprocess.run(["systemctl", "--user", "stop", f"{unit_prefix()}-*.scope"], capture_output=True)
        # Scratch dirs of turns cut off by the shutdown; nothing runs any more to use them
        shutil.rmtree(scratch_root(), ignore_errors=True)
        # Events handed to a meta turn that never finished go back to the queue
        self.db.x("UPDATE inbox SET consumed=0 WHERE consumed=2")
        # Messages for sessions whose turn the restart cut off are not delivered; the restart notice names them
        undelivered = self.db.q("SELECT DISTINCT s.id, s.ws, s.goal FROM mail m JOIN sessions s ON s.id=m.session "
                                "WHERE m.status='pending' AND s.kind IN ('worker', 'meta-advisor')")
        self.db.x("UPDATE mail SET status='dropped' WHERE status='pending'")
        shutil.rmtree(state_dir() / "mailbox", ignore_errors=True)
        # A turn cut off by a restart still counts, so the next turn gets its own evidence files
        for s in self.db.q("SELECT id, turns FROM sessions WHERE status='running'"):
            cut = self.db.q("SELECT id FROM turns WHERE session=? AND status='running'", s["id"])
            for t in cut:
                self.db.update("turns", {"id": t["id"]}, status="interrupted", ended=time.time())
            self.db.update("sessions", {"id": s["id"]}, status="interrupted", turns=s["turns"] + len(cut))
        self.recover_advice()
        # Turns a usage limit cut off still resume at its reset, which spawns on that CLI wait for as well
        for r in self.db.q("SELECT agent, MAX(resume_at) t FROM sessions WHERE resume_at IS NOT NULL GROUP BY agent"):
            if r["t"] > time.time():
                self.vendor_limits[r["agent"]] = r["t"]
            self.wake_limited(r["agent"], r["t"])
        # Detached jobs outlive a restart, so their records come back and the pool keeps watching them; one whose
        # helper is gone is ended by `police_jobs`. The record holds no measurements; the sampler takes them anew
        for j in self.db.q("SELECT * FROM jobs WHERE status='running' AND grant_info IS NOT NULL"):
            if psutil.pid_exists(j["pid"]):
                g = {k: v for k, v in json.loads(j["grant_info"]).items() if k not in GRANT_SAMPLES}
                self.grants[next(self.grant_ids)] = {**g, "rss_gb": 0.0, "oom": 0}
                # The GPU's level without grants, as it was when the job started, is what it is measured against
                if g.get("vram_base") is not None:
                    self.vram_base.setdefault(g["gpu"], g["vram_base"])
        # A meta-chat is kept only once the human wrote in it; drop chats created empty by older versions
        self.db.x("DELETE FROM sessions WHERE kind='meta-chat' AND id NOT IN (SELECT session FROM messages)")
        # Integration worktrees used to live at wt/_int-<gid>; nothing runs yet, so they move to wt/<gid> now
        for m in self.db.q("SELECT ws, id FROM goals"):
            try:
                if gitops.move_legacy_worktree(self.wsp(m["ws"]), m["id"]):
                    log.info("%s: moved the integration worktree of %s to wt/%s", m["ws"], m["id"], m["id"])
            except (RuntimeError, OSError) as exc:
                log.warning("%s: could not move the integration worktree of %s: %s", m["ws"], m["id"], exc)
        for m in self.db.q("SELECT * FROM goals WHERE status='running'"):
            names = [s["id"] for s in self.db.q("SELECT id FROM sessions WHERE ws=? AND goal=? AND "
                                                "status='interrupted' AND kind='worker'", m["ws"], m["id"])]
            # Count active time up to the last recorded activity before the restart
            last = self.db.one("SELECT MAX(updated) t FROM sessions WHERE ws=? AND goal=?", m["ws"], m["id"])["t"]
            gained = max(0.0, (last or 0) - (m["started"] or time.time()))
            self.db.update("goals", {"ws": m["ws"], "id": m["id"]}, started=time.time(),
                           active_s=(m["active_s"] or 0) + gained)
            lost = [u["id"] for u in undelivered if (u["ws"], u["goal"]) == (m["ws"], m["id"])]
            self.db.push_inbox(m["ws"], m["id"], "system", {"text": (
                "[System] The platform restarted. " + (f"Interrupted workers: {', '.join(names)} "
                "(continue them with `loop send`)." if names else "No workers were interrupted.")
                + (f" Your messages to {', '.join(lost)} were not delivered." if lost else "")), "brief": True},
                key="restart")
            self.kick(m["ws"], m["id"])
        # Harness prompts follow the platform templates unless the human customised them; every workspace has
        # the shared venv its sessions run in
        for name in workspace.list_workspaces():
            p = self.wsp(name)
            try:
                workspace.ensure_venv(p)
            except (OSError, subprocess.CalledProcessError) as exc:
                log.error("%s: cannot create the shared venv: %s", name, exc)
            res = workspace.sync_harness(p)
            if res["updated"]:
                workspace.commit(p, "control-plane", "control-plane: sync harness " + ", ".join(res["updated"]))
            if res["kept"]:
                log.info("%s: customised harness files kept: %s", name, ", ".join(res["kept"]))
        self.spawn(self.infra_loop())
        self.spawn(agents.refresh_models())  # model lists follow the installed CLI versions
        self.spawn(self.quota_loop())

    async def refresh_quotas(self) -> None:
        """Reread every CLI's usage windows (agents.read_quota), each kept as soon as its CLI answers; a CLI that
        reports none keeps its last ones."""
        async def read(name: str) -> None:
            if windows := await agents.read_quota(name):
                self.set_quota(name, windows, full=True)
        await asyncio.gather(*map(read, agents.UPDATE_CMD))

    async def quota_loop(self) -> None:
        while True:
            try:
                await self.refresh_quotas()
            except Exception:
                log.exception("quota refresh failed")
            await asyncio.sleep(QUOTA_REFRESH_S)

    async def infra_loop(self) -> None:
        # Samples keep a fixed cadence: the time a sample takes is not added to the wait for the next one. The
        # monotonic clock paces it, as WSL steps its wall clock every half minute or so
        tick = time.monotonic()
        while True:
            # A failed sample must not freeze the RAM admission gate on stale numbers
            try:
                snap = await asyncio.to_thread(self.infra.sample)
                snap["sessions"] = []
                # A job runs in its own scope in the pool slice; one whose `loop run` died without ending it (e.g.
                # the helper was killed) is stopped with its whole process tree
                for key, g in list(self.grants.items()):
                    if not psutil.pid_exists(g["pid"]):
                        self.end_grant(key)
                        continue
                    base = pool_cgroup()
                    used = scope_memory(base / f"{g['unit']}.scope") if g["unit"] and base else None
                    if used:
                        g["oom"] = used[1]
                    # Without systemd the job is a child of the helper
                    g["rss_gb"] = round((used[0] if used else 0 if g["unit"] else tree_rss(g["pid"])) / 2**30, 2)
                    # Peak of the samples, which `loop run` prints when the job ends; a job too short to be sampled
                    # has none
                    if used or not g["unit"]:
                        g["peak_gb"] = max(g.get("peak_gb") or 0.0, g["rss_gb"])
                    # Cores in use since the last sample (1.0 = one core busy), for the infra page; until the job's
                    # scope exists its process tree is read, and a change of source starts the count again
                    cpu_s = scope_cpu_s(base / f"{g['unit']}.scope") if g["unit"] and base else None
                    cpu = (time.monotonic(), tree_cpu_s(g["pid"]) if cpu_s is None else cpu_s, cpu_s is None)
                    if g.get("cpu") and g["cpu"][2] == cpu[2]:
                        g["cpu_cores"] = round(max(0.0, cpu[1] - g["cpu"][1]) / max(1e-3, cpu[0] - g["cpu"][0]), 2)
                    g["cpu"] = cpu
                for key, (proc, _) in list(self.runner.procs.items()):
                    s = self.db.session(key) or {"kind": "smoke", "ws": "", "goal": "", "role": ""}
                    # The turn's scope counts detached jobs too; without systemd only the CLI's process tree
                    mem = self.turn_mem.get(key, {})  # CLI smoke runs keep no record
                    cg = mem.get("cgroup") or cgroup_dir(proc.pid)
                    # Until systemd-run has moved the CLI into its scope, the cgroup is still the server's
                    used = scope_memory(cg) if cg and cg.name.startswith(unit_prefix()) else None
                    if used:
                        mem["cgroup"], mem["oom"] = cg, used[1]
                    rss = round((used[0] if used else tree_rss(proc.pid)) / 2**30, 2)
                    jobs = sum(g["rss_gb"] for g in self.grants.values() if g["sid"] == key and g["unit"])
                    snap["sessions"].append({"id": key, "kind": s["kind"], "ws": s["ws"], "goal": s["goal"],
                                             "role": s["role"], "agent": s.get("agent") or "",
                                             "rss_gb": round(rss + jobs, 2),
                                             # The session's `loop run` jobs (their RAM is in rss_gb already) and
                                             # those still waiting to start
                                             "grants": [{"rss_gb": g["rss_gb"], "vram": g["vram"], "gpu": g.get("gpu")}
                                                        for g in self.grants.values() if g["sid"] == key],
                                             "waiting": [{"vram": w["vram"], "since": w["since"], "cmd": w["cmd"]}
                                                         for w in self.ram_waiting.values() if w["sid"] == key]})
                self.police_ram()
                self.police_jobs()
                self.sample_vram(snap)
                snap["jobs"] = self.jobs_view()
                self.police_vram(snap)
                self.check_disk(snap["disk_free_gb"])
                self.check_cpu()
                self.publish("infra", data=snap)
                # A goal refused a dispatch for RAM hears once the pool has room again, unless it ended meanwhile
                for ws, gid in list(self.ram_wait_goals):
                    row = self.db.one("SELECT status FROM goals WHERE ws=? AND id=?", ws, gid)
                    if not row or row["status"] != "running":
                        self.ram_wait_goals.discard((ws, gid))
                    elif self.ram_share() < RAM_ADMIT:
                        self.ram_wait_goals.discard((ws, gid))
                        self.db.push_inbox(ws, gid, "system", {"text": (
                            f"[System] The RAM pool has room again ({self.ram_free()} GB free); spawn or send what "
                            "was refused if it is still needed.")})
                        self.kick(ws, gid)
                self.start_scheduled()
                self.check_in()
            except Exception:
                log.exception("infra sample failed")
            tick = max(tick + SAMPLE_S, time.monotonic())
            await asyncio.sleep(tick - time.monotonic())

    async def shutdown(self) -> None:
        for key in list(self.runner.procs):
            await self.runner.kill(key)
        # Detached jobs keep running in the pool slice across a restart
        if not self.db.one("SELECT 1 FROM jobs WHERE status='running'"):
            self.runner.clear_pool()

    # ---------- budget ----------
    def budget(self, ws: str, gid: str) -> dict:
        cfg = goal_config(self.wsp(ws), gid)["goal"]["budget"]
        m = self.goal_row(ws, gid)
        running = m["status"] == "running" and m["started"]
        active = (m["active_s"] or 0) + (time.time() - m["started"] if running else 0)
        return {**cfg, "running_workers": len(self.workers(ws, gid, running_only=True)),
                "running_advisors": len(self.advisors(ws, gid)),
                "worker_turns": m["worker_turns"], "meta_turns": m["meta_turns"], "hours": active / 3600,
                "from": m["first_started"], "to": None if running else m["ended"]}

    @staticmethod
    def exhausted(b: dict) -> tuple[str, bool] | None:
        """(reason, hard) when a budget limit is reached; hard limits also stop running workers."""
        if b.get("max_meta_turns") and b["meta_turns"] >= b["max_meta_turns"]:
            return "meta turns", True
        if b.get("max_worker_turns") and b["worker_turns"] >= b["max_worker_turns"]:
            return "worker turns", False
        return None

    def check_budget(self, ws: str, gid: str) -> None:
        m = self.goal_row(ws, gid)
        if m["status"] != "running" or m["final_turn"]:
            return
        b = self.budget(ws, gid)
        hit = self.exhausted(b)
        if not hit:
            return
        reason, hard = hit
        if hard:
            for w in self.workers(ws, gid, running_only=True):
                self.spawn(self.runner.kill(w["id"], stopped=True))
        elif b["running_workers"]:
            return  # soft limit: let running workers report first
        if b["running_advisors"]:
            return  # reserved advisor turns finish before the meta-work's final budget turn
        self.set_goal(ws, gid, final_turn=1)
        self.db.push_inbox(ws, gid, "budget", {"text": (
            f"[Budget exhausted: {reason}] No more workers or advisors can be started. This is your final turn: "
            "call `loop done --status partial` (or `success` if the goal is met) with a report.")})
        self.kick(ws, gid)

    def check_dispatch(self, ws: str, gid: str) -> None:
        p = self.wsp(ws)
        cfg, m, b = workspace_config(p), self.goal_row(ws, gid), self.budget(ws, gid)
        if m["final_turn"] or self.exhausted(b):
            raise AgentError("budget exhausted: no more workers can be started; finalize with `loop done`")
        if b["running_workers"] >= (b["max_concurrent_workers"] or 1e9):
            raise AgentError(f"{b['running_workers']} workers already running (max {b['max_concurrent_workers']} "
                             "for this goal); a slot frees when one of them reports")
        total = self.db.one("SELECT COUNT(*) c FROM sessions WHERE ws=? AND kind='worker' AND status='running'",
                            ws)["c"]
        if total >= cfg["limits"]["max_workers_total"]:
            raise AgentError(f"workspace worker limit reached ({total}); wait for a report")
        self.check_ram(ws, gid)

    def check_ram(self, ws: str, gid: str) -> None:
        """Refuse a dispatch while the pool is RAM_ADMIT full. The goal then waits for RAM: it does not count as
        idle, and the sampler sends it an event once the pool has room again."""
        if self.ram_share() < RAM_ADMIT:
            self.ram_wait_goals.discard((ws, gid))
        else:
            self.ram_wait_goals.add((ws, gid))
            raise AgentError(f"the RAM pool is full ({self.ram_text()}); an event follows when it has room again, "
                             "so do other work or end your turn meanwhile")

    # ---------- RAM pool shared by all sessions ----------
    def infra_max(self, key: str) -> float:
        """A host-wide infra setting: the largest value any workspace asks for."""
        return max([workspace_config(self.wsp(n))["infra"][key] for n in workspace.list_workspaces()]
                   or [DEFAULTS["infra"][key]])

    def pool_gb(self) -> float:
        """RAM all sessions share: the host's RAM minus the largest reserve any workspace keeps for the rest."""
        return max(1.0, round(self.infra.latest()["ram_total_gb"] - self.infra_max("pool_reserve_gb"), 1))

    def ram_free(self) -> float:
        """GB the pool has left: what its sessions and jobs leave, but no more than the host has available."""
        snap = self.infra.latest()
        sessions = snap.get("sessions", [])
        # A session's RAM includes its jobs; a detached job whose session has no turn running counts on its own
        used = sum(s["rss_gb"] for s in sessions) + sum(
            g["rss_gb"] for g in self.grants.values() if g.get("job") and g["sid"] not in {s["id"] for s in sessions})
        return round(max(0.0, min(self.pool_gb() - used, snap["ram_free_gb"])), 1)

    def ram_share(self) -> float:
        """Share of the pool in use."""
        return 1 - self.ram_free() / self.pool_gb()

    def ram_text(self) -> str:
        parts = [f"agent RAM pool {self.pool_gb()} GB, {self.ram_share():.0%} in use ({self.ram_free()} GB free); "
                 f"`loop run` waits from {RAM_ADMIT:.0%}, and from {RAM_KILL:.0%} the newest heavy process is stopped"]
        parts += [f"GPU{gpu['index']} VRAM {gpu['mem_total_gb']} GB, {self.vram_free(gpu)} GB left to grant"
                  for gpu in self.infra.latest()["gpus"]]

        def vram(g: dict) -> str:  # a waiting request has no GPU yet
            if not g.get("vram"):
                return ""
            if "gpu" not in g:
                return f" + {g['vram']} GB VRAM"
            return f" + {g['vram']} GB VRAM on GPU{g['gpu']}"

        if self.grants:
            parts.append("jobs: " + "; ".join(f"{g['sid']} {g['rss_gb']:.1f} GB RAM{vram(g)} `{g['cmd']}`"
                                              for g in self.grants.values()))
        if self.ram_waiting:
            parts.append("waiting: " + "; ".join(f"{w['sid']}{vram(w)} `{w['cmd']}`"
                                                 for w in self.ram_waiting.values()))
        return " · ".join(parts)

    def heavy(self) -> list[dict]:
        """What the pool may lose, newest first: `loop run` jobs and the tool processes of running turns that hold
        HEAVY_GB or more. An agent CLI and the `loop run` helpers are never among them."""
        items = [{"started": g["started"], "gb": g["rss_gb"], "sid": g["sid"], "key": key, "what": g["cmd"],
                  "pids": self.job_pids(g) - {g["pid"]}} for key, g in self.grants.items() if g["rss_gb"] >= HEAVY_GB]
        for sid, mem in self.turn_mem.items():
            for pid in mem.get("tools", ()):
                with contextlib.suppress(psutil.Error):
                    proc = psutil.Process(pid)
                    gb = proc.memory_info().rss / 2**30
                    if gb >= HEAVY_GB:
                        items.append({"started": proc.create_time(), "gb": gb, "sid": sid, "pid": pid,
                                      "what": shlex.join(proc.cmdline())[:120], "pids": {pid}})
        return sorted(items, key=lambda h: -h["started"])

    def police_ram(self) -> None:
        """No job reserves RAM; the pool is watched as a whole. From RAM_KILL of it in use, the newest heavy process
        is stopped, one at a time with RAM_SETTLE_S for its memory to free, so the jobs that were there first keep
        running. Should the pool run out between samples, the kernel's OOM killer takes them in the same order."""
        tools: dict[int, str] = {}  # a turn's tool processes, other than the CLI and `loop run` helpers
        for sid, mem in self.turn_mem.items():
            if not mem.get("cgroup"):
                continue
            keep = {g["pid"] for g in self.grants.values() if g["sid"] == sid}
            if proc := self.runner.procs.get(sid, (None,))[0]:
                keep.add(proc.pid)
            # A helper's `systemd-run` sits in the turn's scope until it has moved into the job's scope, and an
            # agent CLI may run its own binary under a launcher (codex's node wrapper)
            for pid in list(keep):
                with contextlib.suppress(psutil.Error):
                    for c in psutil.Process(pid).children(recursive=True):
                        if pid != getattr(proc, "pid", None) or c.name() in AGENT_PROCS:
                            keep.add(c.pid)
            mem["tools"] = cgroup_pids(mem["cgroup"]) - keep
            tools |= dict.fromkeys(mem["tools"], sid)
        heavy = self.heavy()
        # Kernel order: the newest heavy one first, older ones after it, then the other tool processes
        rank = dict.fromkeys(tools, 200)
        for i, h in enumerate(heavy):
            rank |= dict.fromkeys(h["pids"], max(300, 1000 - 100 * i))
        for pid, adj in rank.items():
            set_oom_adj(pid, adj)
        if not heavy or time.monotonic() < self.ram_settle or self.ram_share() < RAM_KILL:
            return
        h = heavy[0]
        self.ram_settle = time.monotonic() + RAM_SETTLE_S
        why = (f"stopped at {h['gb']:.1f} GB because the RAM pool was {self.ram_share():.0%} full and it was the "
               "newest heavy process; run it again once `loop infra` shows room, or make it use less memory")
        if "key" in h:
            self.stop_job(h["key"], why)
            return
        with contextlib.suppress(psutil.Error):
            psutil.Process(h["pid"]).kill()
        self.turn_mem[h["sid"]]["over"].append(f"`{h['what']}` (pid {h['pid']}) was {why}")
        log.warning("%s: killed pid %s (%.1f GB) for RAM: %s", h["sid"], h["pid"], h["gb"], h["what"])

    def stop_job(self, key: int, why: str) -> None:
        """Stop a `loop run` job; its `loop run` and the turn's memory note say why."""
        g = self.grants[key]
        if not g["unit"]:  # without systemd the job is a child of the helper
            with contextlib.suppress(psutil.Error):
                for proc in psutil.Process(g["pid"]).children(recursive=True):
                    proc.kill()
        self.stopped[key] = (g["sid"], f"the job was {why}")
        if g["sid"] in self.turn_mem:
            self.turn_mem[g["sid"]]["over"].append(f"`{g['cmd']}`: {why}")
        self.end_grant(key)

    # ---------- VRAM, granted per job on one GPU ----------
    def vram_reserve(self) -> float:
        """VRAM kept free on every GPU: the largest reserve any workspace asks for."""
        return self.infra_max("vram_reserve_gb")

    def vram_free(self, gpu: dict) -> float:
        """GB of `gpu` a new job may still be granted. Every grant counts in full even while
        its job is still loading, and memory used outside the platform's jobs (the desktop, other programs) is
        taken off as well."""
        granted = sum(g["vram"] for g in self.grants.values() if g.get("gpu") == gpu["index"])
        unused = max(0.0, granted - gpu.get("jobs_gb", 0.0))
        cap = gpu["mem_total_gb"] - self.vram_reserve()
        return round(max(0.0, min(cap - granted, cap - gpu["mem_used_gb"] - unused)), 1)

    def job_pids(self, g: dict) -> set[int]:
        """Processes of a `loop run` job: the helper's process tree and whatever still runs in the job's scope."""
        pids: set[int] = set()
        with contextlib.suppress(psutil.Error):
            proc = psutil.Process(g["pid"])
            pids = {proc.pid, *(c.pid for c in proc.children(recursive=True))}
        if g["unit"] and (base := pool_cgroup()):
            pids |= cgroup_pids(base / f"{g['unit']}.scope")
        return pids

    def sample_vram(self, snap: dict) -> None:
        """Measure what the platform's jobs use on each GPU, all together, which `vram_free` counts against their
        grants: their processes' memory where the driver lists it, else (WSL) what the GPU uses above its last
        level without grants; without such a level (a job restored from before it was recorded), nothing."""
        for gpu in snap["gpus"]:
            mine = [g for g in self.grants.values() if g.get("gpu") == gpu["index"]]
            if not mine:
                self.vram_base[gpu["index"]] = gpu["mem_used_gb"]
                continue
            if gpu["procs"]:
                pids = set().union(*(self.job_pids(g) for g in mine))
                jobs = sum(gb for pid, gb in gpu["procs"].items() if pid in pids)
            else:
                base = self.vram_base.get(gpu["index"])
                jobs = 0.0 if base is None else max(0.0, gpu["mem_used_gb"] - base)
            gpu["jobs_gb"] = round(jobs, 2)

    def police_vram(self, snap: dict) -> None:
        """VRAM has no hard per-job cap, so a job may use more than its grant while its GPU has room. Once less than
        the reserve is free there, the newest job with processes on that GPU is stopped, one at a time with
        VRAM_SETTLE_S for its memory to free, as the RAM pool stops its newest heavy process: the jobs that were
        there first keep running. Where the driver names no processes, the newest job granted the GPU goes. A GPU
        filled by programs outside the platform's jobs stops nothing, and neither does a stale reading (nvidia-smi
        hanging), which may predate a job that already stopped."""
        if snap["ts"] - snap.get("gpus_ts", snap["ts"]) > GPU_STALE_S:
            return
        reserve = self.vram_reserve()
        for gpu in snap["gpus"]:
            mine = [(k, g) for k, g in self.grants.items() if g.get("gpu") == gpu["index"]]
            if (not mine or gpu["mem_total_gb"] - gpu["mem_used_gb"] >= reserve
                    or time.monotonic() < self.vram_settle.get(gpu["index"], 0)):
                continue
            users = set(gpu["procs"]) | set(gpu.get("pids", ()))
            on = [(k, g) for k, g in mine if self.job_pids(g) & users] if users else mine
            if not on:
                continue
            key = max(on, key=lambda kg: kg[1]["started"])[0]
            self.vram_settle[gpu["index"]] = time.monotonic() + VRAM_SETTLE_S
            self.stop_job(key, f"stopped because GPU{gpu['index']} had less than {reserve} GB free and it was the "
                               "newest job on it; run it again once `loop infra` shows room there")

    def pick_gpu(self, vram: float) -> int | None:
        """The GPU with the least free VRAM that still fits `vram`, leaving larger holes for larger jobs."""
        fits = [(free, gpu["index"]) for gpu in self.infra.latest()["gpus"] if (free := self.vram_free(gpu)) >= vram]
        return min(fits)[1] if fits else None

    async def ram_grant(self, caller: dict, wait_s: float, pid: int, cmd: str, vram: float = 0.0,
                        job: str | None = None, within: str | None = None) -> dict:
        """Start the `loop run` job `pid` once the RAM pool is less than RAM_ADMIT full, and `vram` GB is free on one
        GPU when asked, waiting up to `wait_s`; one job starts per sample, so the next sees what the last one took.
        Only a job granted VRAM sees a GPU, and only that one. The job runs in its own scope in the pool, where
        `police_ram` can stop it. A detached `job` outlives the turn, and so does a `loop run` run `within` one."""
        if caller["kind"] not in ("worker", "meta-work", "meta-advisor"):
            raise AgentError("`loop run` belongs to workers, the meta-work and the advisor")
        if job or within:
            jrow = self.db.one("SELECT unit FROM jobs WHERE id=? AND session=? AND status='running'", job or within,
                               caller["id"])
            if not jrow:
                raise AgentError(f"no running job {job or within} of this session")
        if job:
            self.db.update("jobs", {"id": job}, pid=pid)
        if vram:
            gpus = self.infra.latest()["gpus"]
            if not gpus:
                raise AgentError("--vram: no GPU on this host")
            most = round(max(g["mem_total_gb"] for g in gpus) - self.vram_reserve(), 1)
            if not 0 < vram <= most:
                raise AgentError(f"--vram must be more than 0 and at most {most} GB (the largest GPU minus the "
                                 f"{self.vram_reserve()} GB kept free)")
        key, deadline = next(self.grant_ids), time.time() + min(wait_s, 1800)
        self.ram_waiting[key] = {"sid": caller["id"], "vram": vram, "cmd": cmd[:120], "since": time.time()}
        try:
            while True:
                ts, gpu = self.infra.latest()["ts"], self.pick_gpu(vram) if vram else None
                # No await between the check and the start, so concurrent requests are served one at a time
                if self.ram_share() < RAM_ADMIT and ts > self.ram_admitted and (not vram or gpu is not None):
                    self.ram_admitted = ts
                    unit = f"{unit_prefix()}-{caller['id']}-job{key}-{int(time.time() * 1000)}" \
                        if systemd_available() else None
                    unit = jrow["unit"] if job else unit
                    # A `loop run` inside a detached job belongs to that job: it is not ended with the session's
                    # turn, it survives a restart (its unit name is outside the `<prefix>-*` pattern startup stops)
                    # and it is stopped with the job
                    if within and jrow["unit"]:
                        unit = f"{jrow['unit']}-{key}"
                    text, env = f"started with the RAM pool {self.ram_share():.0%} in use", {}
                    # Thread defaults the job's own environment overrides (`loop run` applies them first): enough
                    # for the cores left free, and BLAS/OpenMP threads that sleep rather than spin while they wait
                    threads = self.job_threads()
                    defaults = {**{k: str(threads) for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS",
                                                             "OPENBLAS_NUM_THREADS")},
                                "OMP_WAIT_POLICY": "PASSIVE"}
                    if vram:
                        # The GPU's level without grants is what its jobs are measured against
                        if not any(g.get("gpu") == gpu for g in self.grants.values()):
                            self.vram_base[gpu] = next(g["mem_used_gb"] for g in self.infra.latest()["gpus"]
                                                       if g["index"] == gpu)
                        text += f" and {vram} GB VRAM on GPU{gpu}"
                        # nvidia-smi numbers GPUs by PCI bus, CUDA by speed unless told otherwise
                        env = {"CUDA_DEVICE_ORDER": "PCI_BUS_ID", "CUDA_VISIBLE_DEVICES": str(gpu),
                               "LOOP_VRAM_GB": str(vram)}
                    self.grants[key] = {"sid": caller["id"], "pid": pid, "cmd": cmd[:120], "cmd_full": cmd[:500],
                                        "unit": unit,
                                        "rss_gb": 0.0, "oom": 0, "started": time.time(), "vram": vram,
                                        "threads": threads,
                                        **({"gpu": gpu, "vram_base": self.vram_base.get(gpu)}
                                           if vram else {}),
                                        **({"job": job or within} if job or within else {}),
                                        **({"within": True} if within else {})}
                    if job:
                        env["LOOP_JOB"] = job
                        self.db.update("jobs", {"id": job}, grant_info=json.dumps(
                            {k: v for k, v in self.grants[key].items() if k not in GRANT_SAMPLES}))
                    return {"text": text, "grant": key, "argv": job_scope_argv(unit) if unit else [], "env": env,
                            "defaults": defaults}
                if time.time() >= deadline:
                    what = "the RAM pool has no room" + (f" or {vram} GB VRAM is not free" if vram else "")
                    raise AgentError(f"{what} after {wait_s / 60:.0f} min ({self.ram_text()}); run it later or "
                                     "make it use less memory")
                await asyncio.sleep(1)
        finally:
            self.ram_waiting.pop(key, None)

    def jobs_view(self) -> list[dict]:
        """Running `loop run` jobs for the infra page, oldest first: whose they are and what they use."""
        rows = []
        for g in sorted(self.grants.values(), key=lambda g: g["started"]):
            s = self.db.session(g["sid"]) or {}
            rows.append({"sid": g["sid"], "kind": s.get("kind", ""), "role": s.get("role", ""),
                         "ws": s.get("ws", ""), "goal": s.get("goal", ""), "cmd": g.get("cmd_full") or g["cmd"],
                         "started": g["started"], "rss_gb": g["rss_gb"], "cpu_cores": g.get("cpu_cores"),
                         "vram": g["vram"], "gpu": g.get("gpu"),
                         "job": g.get("job")})
        return rows

    def ram_release(self, caller: dict, key: int, killed: bool = False, job: str | None = None) -> dict:
        if job and key not in self.grants:  # started before a platform restart, restored under another key
            key = next((k for k, g in self.grants.items() if g.get("job") == job and not g.get("within")), key)
        g, peak = self.grants.get(key), None
        if g and g["sid"] == caller["id"]:
            peak = g.get("peak_gb")
            self.end_grant(key, killed)
            if job and peak is not None:  # for the job's result, which its helper reports next
                self.db.update("jobs", {"id": job}, peak_gb=peak)
        # A job stopped by the platform was not killed by the kernel; `loop run` says why
        stopped = self.stopped.get(key)
        text = self.stopped.pop(key)[1] if stopped and stopped[0] == caller["id"] else "released"
        return {"text": text, "peak_gb": peak}

    def end_grant(self, key: int, killed: bool = False) -> None:
        """End a job's record and stop whatever still runs in its scope, so no job outlives it. A job the kernel
        killed (seen by the sampler, or as a SIGKILL exit by `loop run`, since a scope emptied by the kill may
        vanish before the next sample) goes into the turn's memory note."""
        g = self.grants.pop(key, None)
        if not g:
            return
        if g["unit"]:
            kill_unit(g["unit"])
        if (g["oom"] or killed) and g["sid"] in self.turn_mem:
            what = f"{g['oom']} of its processes were killed" if g["oom"] else "it was killed (SIGKILL)"
            self.turn_mem[g["sid"]]["over"].append(f"`{g['cmd']}`: {what}, most likely by the kernel when the RAM "
                                                   "pool ran out")

    @staticmethod
    def mem_note(mem: dict) -> str:
        """What the meta-work should know about a finished turn's memory: the processes the kernel or the
        platform killed for it, so a failure is explained; empty (no note) when nothing was."""
        kernel = [f"{mem['oom']} process(es) killed by the kernel for lack of memory"] if mem.get("oom") else []
        return "; ".join(kernel + mem.get("over", []))

    # ---------- jobs (`loop run`) ----------
    def job_register(self, caller: dict, cmd: str, prov: str = "") -> dict:
        """Record a job before its `loop run` helper starts outside the caller's turn, with where it starts from
        (`prov`: commit, worktree, start time). The job may outlive the turn and a platform restart; its result
        goes back to the caller when it ends (`job_end`), unless its `loop run` still shows it then (`job_wait`)."""
        if caller["kind"] not in ("worker", "meta-work", "meta-advisor"):
            raise AgentError("`loop run` belongs to workers, the meta-work and the advisor")
        jid = f"j-{secrets.token_hex(3)}"
        log_path = self.gdir(caller["ws"], caller["goal"]) / "runs" / caller["id"] / "artifacts" / "jobs" / f"{jid}.log"
        unit = job_unit(jid) if systemd_available() else None
        self.db.x("INSERT INTO jobs(id, session, ws, goal, cmd, log, unit, started, status, prov) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?)", jid, caller["id"], caller["ws"], caller["goal"], cmd[:500],
                  str(log_path), unit, time.time(), "running", prov[:1000] or None)
        hours = workspace_config(self.wsp(caller["ws"]))["job_timeout_h"]
        return {"id": jid, "log": str(log_path), "tmp": str(jobs_tmp_root() / jid), "unit": unit,
                "text": f"loop run: job {jid} is running in the background (output: {log_path}; stopped after "
                        f"{hours} h). Continue your work or end your turn instead of polling the job; its result "
                        "arrives as a new message when it ends."}

    async def job_wait(self, caller: dict, jid: str) -> dict:
        """Wait up to JOB_WAIT_S for a job to end while its `loop run` shows its output. A job that ends by then
        is reported there, not handed to the session again."""
        deadline = time.time() + JOB_WAIT_S
        self.job_watched.add(jid)
        try:
            while (j := self.db.one("SELECT * FROM jobs WHERE id=? AND session=?", jid, caller["id"])) \
                    and j["status"] == "running" and time.time() < deadline:
                await asyncio.sleep(0.5)
        finally:
            self.job_watched.discard(jid)
        if not j or j["status"] == "running":
            return {"done": False}
        self.db.update("jobs", {"id": jid}, reported=1)
        return {"done": True, "rc": j["rc"], "text": j["result"]}

    def job_report(self, caller: dict, jid: str, text: str, rc: int | None = None) -> str:
        if not self.db.one("SELECT 1 FROM jobs WHERE id=? AND session=?", jid, caller["id"]):
            raise AgentError(f"no job {jid} of this session")
        self.job_end(jid, text, rc)
        return "reported"

    def job_end(self, jid: str, how: str, rc: int | None = None) -> None:
        """Close a running job once, whichever comes first (its helper's report, a helper gone without one,
        job_timeout_h), and hand its result to its session unless its `loop run` still shows it."""
        j = self.db.one("SELECT * FROM jobs WHERE id=? AND status='running'", jid)
        if not j:
            return
        self.db.update("jobs", {"id": jid}, status="done", ended=time.time(), rc=rc)
        shutil.rmtree(jobs_tmp_root() / jid, ignore_errors=True)
        took = span(time.time() - j["started"])
        # Its peak RAM as `loop run` released it, or as last sampled when its helper is gone without a report
        peak = j["peak_gb"] if j["peak_gb"] is not None else next(
            (g.get("peak_gb") for g in self.grants.values() if g.get("job") == jid and not g.get("within")), None)
        took += f", peak RAM {peak:.1f} GB" if peak is not None else ""
        # The result names the log rather than quoting it; the session reads what it needs from there. Empty
        # means nothing past the provenance line `loop run` starts it with
        try:
            with open(j["log"], "rb") as fh:
                first = fh.readline()
                empty = not first or (first.startswith(b"loop run: provenance:") and not fh.read(1))
        except OSError:
            empty = True
        output = (f"Started from {j['prov']}\n" if j["prov"] else "") + f"Output: {j['log']}" + \
            (" (empty)" if empty else "")
        self.db.update("jobs", {"id": jid}, result=f"[Job {jid} ended] {how} after {took}: `{j['cmd']}`\n{output}")
        if jid not in self.job_watched:
            self.wake_for_jobs(j["session"])

    def police_jobs(self) -> None:
        """End detached jobs whose helper is gone without a report, and stop those past job_timeout_h."""
        for j in self.db.q("SELECT * FROM jobs WHERE status='running'"):
            age, hours = time.time() - j["started"], workspace_config(self.wsp(j["ws"]))["job_timeout_h"]
            if age > hours * 3600:
                self.job_end(j["id"], f"stopped at the {hours} h limit for jobs")
                self.kill_job(j)
            elif (not psutil.pid_exists(j["pid"])) if j["pid"] else age > 120:
                self.job_end(j["id"], "its `loop run` helper ended without reporting how the job ended")

    def check_in(self) -> None:
        """Wake the meta-work of a running goal whose agents have all been idle for `idle_checkin_min`, with nothing
        queued for it, so a job that hangs or goes wrong is looked at before it ends."""
        now = time.time()
        for g in self.db.q("SELECT ws, id FROM goals WHERE status='running'"):
            ws, gid = g["ws"], g["id"]
            if (ws, gid) in self.meta_active or self.db.one(
                    "SELECT 1 FROM sessions WHERE ws=? AND goal=? AND kind IN ('worker', 'meta-advisor') AND "
                    "status IN ('running', 'queued')", ws, gid) or self.db.one(
                    "SELECT 1 FROM inbox WHERE ws=? AND goal=? AND consumed=0 AND deferred=0", ws, gid):
                continue
            # Idle since the last turn of its agents ended, the turn of the last check-in included
            last = self.db.one("SELECT MAX(COALESCE(t.ended, t.started)) AS ts FROM turns t JOIN sessions s ON "
                               "s.id=t.session WHERE s.ws=? AND s.goal=? AND s.kind != 'meta-chat'", ws, gid)["ts"]
            mins = workspace_config(self.wsp(ws))["idle_checkin_min"]
            if not mins or not last or now - last < mins * 60:
                continue
            jobs = self.db.q("SELECT * FROM jobs WHERE ws=? AND goal=? AND status='running' ORDER BY started",
                             ws, gid)
            # Sessions a usage limit cut off resume at its reset, which wakes the goal anyway
            if not jobs and self.db.one("SELECT 1 FROM sessions WHERE ws=? AND goal=? AND resume_at IS NOT NULL",
                                        ws, gid):
                continue
            self.db.push_inbox(ws, gid, "checkin", {"text": "\n".join(
                [f"[Check-in] All agents have been idle for {mins:g} min. Check that nothing in flight is stuck or "
                 "going wrong, and stop or redirect what is; if all is well, just end your turn."]
                + [f"Running job {j['id']} of {j['session']}, for {span(now - j['started'])}: log {j['log']}"
                   for j in jobs])})
            self.kick(ws, gid)

    def stop_jobs(self, why: str, **where) -> list[str]:
        """Stop the running detached jobs matching `where`. Their result is not delivered: whoever stops them
        knows why."""
        cond = " AND ".join(f"{k}=?" for k in where)
        rows = self.db.q(f"SELECT * FROM jobs WHERE status='running' AND {cond}", *where.values())
        for j in rows:
            self.db.update("jobs", {"id": j["id"]}, status="stopped", ended=time.time(), result=why, reported=1)
            self.kill_job(j)
        return [j["id"] for j in rows]

    def kill_job(self, j: dict) -> None:
        for key in [k for k, g in self.grants.items() if g.get("job") == j["id"]]:
            self.end_grant(key)
        if j["unit"]:  # the helper's service, the job's scope and those of `loop run`s within it
            subprocess.run(["systemctl", "--user", "kill", "-s", "SIGKILL", f"{j['unit']}.service",
                            f"{j['unit']}.scope", f"{j['unit']}-*.scope"], capture_output=True)
        elif j["pid"]:  # without systemd the helper leads a process group of its own, the job in it
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(j["pid"], signal.SIGKILL)
        shutil.rmtree(jobs_tmp_root() / j["id"], ignore_errors=True)

    def wake_for_jobs(self, sid: str) -> None:
        """Hand a session what waits for it: the results of its ended detached jobs and, for a worker or advisor,
        the messages the meta-work sent it while it ran. A session in a turn gets them in that turn when mid-turn
        delivery is on, else once the turn ends: a worker as a turn of its own (or the meta-work as an event when
        that turn cannot start), an advisor as a follow-up of its consultation. The meta-work gets its own jobs'
        results as an event."""
        s = self.db.session(sid)
        if not s:
            return
        if s["kind"] in ("worker", "meta-advisor") and s["status"] in ("running", "queued"):
            self.offer(sid)
            return  # what its turn does not take waits for the turn to end (worker_turn, advisor_turn)
        mail, jobs = self.pending(s)
        if not mail and not jobs:
            return
        ws, gid = s["ws"], s["goal"]
        if self.goal_row(ws, gid)["status"] != "running":
            # Job results wait for the goal to run again; messages sent before it stopped are not delivered
            self.take_pending(mail, [], "dropped")
            return
        self.take_pending(mail, jobs, "turn")
        woken = ", ".join(j["id"] for j in jobs)
        text = self.pending_text(s, mail, jobs)
        what = " and ".join(w for w, have in (("your message", mail), ("the result of its job", jobs)) if have)
        # A CLI at its usage limit gets them at the reset (resume_limited), after any task the limit cut off
        if s["kind"] in ("worker", "meta-advisor") and (until := self.limit_until(s["agent"])) and \
                (s["kind"] != "worker" or Path(s["cwd"]).exists()):
            held = s["resume_prompt"]
            self.db.update("sessions", {"id": sid}, resume_at=max(until, s["resume_at"] or 0),
                           resume_prompt=f"{held}\n\n{text}" if held else text)
            self.wake_limited(s["agent"], until)
            return
        if s["kind"] == "worker":
            try:
                if not Path(s["cwd"]).exists():
                    raise AgentError("its worktree no longer exists")
                self.check_agent_current(s)
                self.check_limit(s["agent"])
                self.check_dispatch(ws, gid)
            except AgentError as exc:
                text = (f"[System] {sid} was not resumed with {what} ({exc}); pass it on with "
                        f"`loop send {sid}` or to a new worker if it is still needed.\n{text}")
            else:
                self.db.update("sessions", {"id": sid}, status="running")
                self._count_dispatch(ws, gid)
                self.spawn(self.worker_turn(sid, text, woken=woken), goal=(ws, gid))
                return
        elif s["kind"] == "meta-advisor":
            # The consultation goes on with them, and its next answer reaches the meta-work as advice
            try:
                self.check_agent_current(s)
                self.check_limit(s["agent"])
                self.check_meta_turns(ws, gid)
            except AgentError as exc:
                text = (f"[System] {sid} was not resumed with {what} ({exc}); pass it on with "
                        f"`loop advise [--follow-up {sid}]` if it is still needed.\n{text}")
            else:
                self.queue_advice(ws, gid, s, text)
                return
        self.db.push_inbox(ws, gid, "system", {"text": text})
        self.kick(ws, gid)

    # ---------- mid-turn delivery ----------
    def mid_turn(self, ws: str, gid: str) -> bool:
        """Whether messages reach a session in its running turn (goal setting `mid_turn`, off by default)."""
        return bool(goal_config(self.wsp(ws), gid)["goal"].get("mid_turn"))

    def pending(self, s: dict) -> tuple[list[dict], list[dict]]:
        """Messages for a worker, advisor or meta-chat it has not received yet, and the ended jobs of a session
        whose results it has not received yet."""
        mail = self.db.q("SELECT * FROM mail WHERE session=? AND status='pending' ORDER BY id", s["id"])
        jobs = self.db.q("SELECT id, result FROM jobs WHERE session=? AND status='done' AND reported=0 "
                         "ORDER BY ended", s["id"])
        return mail, jobs

    def take_pending(self, mail: list[dict], jobs: list[dict], status: str) -> None:
        """Mark messages delivered (in a turn: `delivered`; as a turn's prompt: `turn`; never: `dropped`) and
        job results received."""
        if mail:
            self.db.x(f"UPDATE mail SET status=?, delivered=? WHERE id IN ({','.join('?' * len(mail))})",
                      status, time.time(), *(m["id"] for m in mail))
        if jobs:
            self.db.x(f"UPDATE jobs SET reported=1 WHERE id IN ({','.join('?' * len(jobs))})",
                      *(j["id"] for j in jobs))

    @staticmethod
    def pending_text(s: dict, mail: list[dict], jobs: list[dict], mid_turn: bool = False) -> str:
        """Messages and job results as a session receives them, as a turn of its own or in its running turn."""
        parts = [m["text"] for m in mail]
        if jobs:
            # The UI labels a worker turn opening with this line as sent by the platform (app.js turnSender)
            parts.append(f"[System] The `loop run` job is done with the result of {', '.join(j['id'] for j in jobs)}."
                         "\n\n" + "\n\n".join(j["result"] for j in jobs))
        text = "\n\n".join(parts)
        # A follow-up reaches a running consultation framed as the question that opened it
        return f"[Consultation]\n{text}" if mid_turn and mail and s["kind"] == "meta-advisor" else text

    def _waiting(self, s: dict | None) -> tuple[str, Callable[[], None]] | None:
        """What waits for session `s` that mid-turn delivery may hand to its running turn now, as its text and the
        step that marks it taken: for the meta-work the events that would start its next turn, for a worker or
        advisor its messages and the results of its ended jobs, for a meta-chat the human's messages."""
        turn = s and self.live_turns.get(s["id"])
        if not turn:
            return None
        sid, ws, gid = s["id"], s["ws"], s["goal"]
        cfg = goal_config(self.wsp(ws), gid)
        # A turn near its time limit gets nothing more: it ends, and what waits starts the next turn
        if not cfg["goal"].get("mid_turn") or \
                time.time() - turn["started"] > MID_TURN_UNTIL * cfg["turn_timeout_min"] * 60:
            return None
        if s["kind"] == "meta-work":
            m = self.goal_row(ws, gid)
            if m["meta_work"] != sid or m["status"] != "running" or sid in self.handing_off:
                return None
            items = self.db.q(f"SELECT * FROM inbox WHERE ws=? AND goal=? AND consumed=0 AND deferred=0 AND kind IN "
                              f"({','.join('?' * len(MID_TURN_KINDS))}) ORDER BY id", ws, gid, *MID_TURN_KINDS)
            text = digest.envelope(items, self.brief_text(ws, gid))
            if not items or text == digest.envelope([]):  # nothing, or only notices that have expired
                return None
            ids = ",".join(str(i["id"]) for i in items)

            def take() -> None:  # in flight with the turn, like the events it started with (meta_loop)
                self.db.x(f"UPDATE inbox SET consumed=2 WHERE id IN ({ids})")
                self.notes_delivered(ws, gid, ids)
                if sid in self.pursuits:  # new material: the pursue messages start afresh
                    self.pursuits[sid]["asked"] = 0
            return text, take
        mail, jobs = self.pending(s)
        if not mail and not jobs:
            return None

        def take() -> None:
            self.take_pending(mail, jobs, "delivered")
            if mail:
                self.mid_turn_got[sid] = self.mid_turn_got.get(sid, 0) + len(mail)
        return self.pending_text(s, mail, jobs, mid_turn=True), take

    def offer(self, sid: str) -> bool:
        """Hand a session in a turn what waits for it, when mid-turn delivery is on. A CLI with live input gets it on
        stdin now and takes it after its current tool call; the others take it through their mailbox hook, which
        runs while the session's mailbox flag exists. Returns whether the CLI was given a message. It never fails
        its caller (a running turn, `loop send`, the end of another turn): what it cannot deliver goes the usual way."""
        try:
            s = self.db.session(sid)
            if not (waiting := self._waiting(s)):
                return False
            text, take = waiting
            if self.runner.live(sid):
                if self.runner.write(sid, text):
                    take()
                    return True
            elif (adapter := ADAPTERS.get(s["agent"])) and not adapter.live:
                mailbox(sid).parent.mkdir(parents=True, exist_ok=True)
                mailbox(sid).touch()
        except Exception:
            log.exception("mid-turn delivery to %s failed", sid)
        return False

    def mail_take(self, caller: dict) -> str:
        """What the mailbox hook of a CLI without live input takes for its session (empty when nothing waits)."""
        sid = caller["id"]
        mailbox(sid).unlink(missing_ok=True)
        if not (waiting := self._waiting(self.db.session(sid))):
            return ""
        text, take = waiting
        take()
        if turn := self.live_turns.get(sid):
            self._log_event(caller["ws"], caller["goal"], sid, turn["n"], turn["events"],
                            {"type": "message", "text": text})
        return text

    def post_mail(self, sid: str, text: str, sender: str) -> None:
        """A message for a worker, advisor or meta-chat in a turn: with mid-turn delivery on, its running turn takes
        it; otherwise, or when that turn ends first, it starts the session's next turn."""
        self.db.x("INSERT INTO mail(session, ts, text, sender) VALUES(?,?,?,?)", sid, time.time(), text, sender)
        self.offer(sid)

    def mail_note(self, sid: str, what: str) -> str:
        """For the meta-work, after a turn of a worker or advisor: whether the messages it sent while the turn ran
        reached it in that turn, or start its next turn."""
        got, waits = self.mid_turn_got.pop(sid, 0), self.db.one(
            "SELECT 1 FROM mail WHERE session=? AND status='pending'", sid)
        return ((f"\n[System] It got your {what}{'s' * (got > 1)} during this turn." if got else "")
                + (f"\n[System] Your {what} sent while it ran starts its next turn." if waits else ""))

    def notes_delivered(self, ws: str, gid: str, ids: str) -> None:
        """Queued human notes among these inbox events reach the meta-work with them."""
        if self.db.one(f"SELECT 1 FROM inbox WHERE id IN ({ids}) AND kind='note'"):
            self.db.x("UPDATE notes SET status='delivered' WHERE ws=? AND goal=? AND status='queued' AND seq IN "
                      f"(SELECT json_extract(payload, '$.id') FROM inbox WHERE id IN ({ids}) AND kind='note')",
                      ws, gid)
            self.publish("note", ws=ws, goal=gid)

    def requeue(self, ws: str, gid: str, deferred: bool = False) -> None:
        """Put back the events of a meta-work turn that did not complete, those it took while it ran included."""
        self.db.x(f"UPDATE inbox SET consumed=0{', deferred=1' if deferred else ''} WHERE ws=? AND goal=? "
                  "AND consumed=2", ws, gid)

    # ---------- running one turn of any session ----------
    @staticmethod
    def language_rule(lang: str) -> str:
        """Meta-only rule: human-facing text in the goal language, agent-to-agent text in English."""
        if not lang or lang.lower() == "english":
            return ""
        return (f" LANGUAGE: the human reads {lang}. Write plan.md, notes, reports and chat replies "
                f"in {lang}. Write worker prompts in English.")

    def mode_text(self, sess: dict) -> str:
        ws, gid = sess["ws"], sess["goal"]
        p, gdir = self.wsp(ws), self.gdir(ws, gid)
        lang = self.language_rule(goal_config(p, gid)["goal"].get("language"))
        if sess["kind"] == "meta-work":
            return (f"MODE: META-WORK for goal {gid} in workspace {ws}. Goal dir: {gdir}. "
                    f"Workspace root: {p}. Follow the META-WORK section of your AGENTS.md.{lang}")
        if sess["kind"] == "meta-advisor":
            tree = f"Your worktree: {self.tree(sess)} (branch {sess['branch']}). " if sess["branch"] else ""
            return (f"MODE: META-ADVISOR for goal {gid} in workspace {ws}. Goal directory: {gdir}. {tree}"
                    "Follow the META-ADVISOR section of your AGENTS.md. spec.md and goal.md define the "
                    "objective; plan.md is the meta-work's current view, to be checked rather than assumed. "
                    f"Write your advice in {goal_config(p, gid)['goal'].get('language') or 'English'}.")
        orch = self.goal_row(ws, gid)["meta_work"] or "not started"
        return (f"MODE: META-CHAT for goal {gid} in workspace {ws}. Goal dir: {gdir}. Workspace root: {p}. "
                f"Meta-work session: {orch}. Follow the META-CHAT section of your AGENTS.md; "
                f"worker coordination belongs to the meta-work, steer it with `loop note`.{lang}")

    def session_conf(self, sess: dict) -> dict:
        """Agent settings for the next turn: fixed by the human config for meta-work, advisor and workers,
        chosen at creation for a meta-chat."""
        keys = ("model", "effort", "autocompact")
        if sess["kind"] == "meta-chat":
            return {k: sess[k] for k in keys}
        mc = goal_config(self.wsp(sess["ws"]), sess["goal"])["goal"]
        conf = (mc[sess["kind"].replace("-", "_")] if sess["kind"] in ("meta-work", "meta-advisor")
                else mc["workers"].get(sess["agent"], {}))
        return {k: None if conf.get(k) is None else str(conf[k]) for k in keys}

    def build_spec(self, sess: dict, prompt: str, n: int) -> RunSpec:
        ws, gid, sid = sess["ws"], sess["goal"], sess["id"]
        p, gdir = self.wsp(ws), self.gdir(ws, gid)
        cfg = goal_config(p, gid)
        worker = sess["kind"] == "worker"
        conf = self.session_conf(sess)
        if any(conf[k] != sess[k] for k in conf):  # the human changed the config since the last turn
            self.db.update("sessions", {"id": sid}, **conf)
        venv = p / ".venv"
        # Workers created before they got a token (for `loop run` and `loop infra`) receive one now
        token = sess["token"] or secrets.token_hex(16)
        if not sess["token"]:
            self.db.update("sessions", {"id": sid}, token=token)
        env = {"LOOP_ROLE": sess["kind"], "TMPDIR": scratch_root() / f"{sid}-t{n}",
               "VIRTUAL_ENV": venv, "PATH_PREPEND": f"{self.bin_dir}{os.pathsep}{venv / 'bin'}",
               "LOOP_API": self.api_url, "LOOP_TOKEN": token,
               "LOOP_WS": p, "LOOP_GOAL": gid, "LOOP_GOAL_DIR": gdir, "LOOP_SESSION": sid,
               "LOOP_GUARD_PATTERNS": json.dumps(cfg["guard"]["deny_patterns"] or []),
               "LOOP_NUDGE": "1" if cfg["goal"].get("inverse_check") else "", "LOOP_TURN": str(n)}
        if sess["kind"] != "meta-chat":  # a GPU is handed to one job at a time, by `loop run --vram`
            env["CUDA_VISIBLE_DEVICES"] = ""
        if not ADAPTERS[sess["agent"]].live:  # its mailbox hook runs while this flag exists (mid-turn delivery)
            env["LOOP_MAILBOX"] = mailbox(sid)
        spec = RunSpec(agent=sess["agent"], kind="worker" if worker else "meta", cwd=Path(sess["cwd"]),
                       prompt=prompt, model=conf["model"], effort=conf["effort"], autocompact=conf["autocompact"],
                       resume_id=sess["vendor_id"], env=env)
        if worker:
            if sess["agent"] == "codex":
                spec.codex_home = workspace.codex_home(p, "worker")
            elif sess["agent"] == "agy":
                spec.system_text = workspace.agy_worker_text(p)
            else:
                spec.plugin_dir, spec.append_file = p / "worker" / "claude-plugin", p / "worker" / "AGENTS.md"
                spec.settings_file, spec.add_dirs = workspace.claude_settings(p, "worker"), [gdir, p / "data"]
        else:
            spec.system_text = self.mode_text(sess)
            if sess["agent"] == "codex":
                spec.codex_home = workspace.codex_home(p, "meta")
            elif sess["agent"] != "agy":  # agy reads meta/AGENTS.md and meta/.agents/skills from its cwd
                spec.settings_file, spec.add_dirs = workspace.claude_settings(p, "meta"), [p]
                # Only the meta-work may drive the human's Chrome, and only when the goal says so
                spec.chrome = sess["kind"] == "meta-work" and bool(cfg["goal"]["meta_work"].get("chrome"))
                if sess["kind"] == "meta-work" and cfg["goal"]["meta_work"].get("pursue"):
                    spec.env["LOOP_PURSUE"] = "1"  # its Stop hook asks Engine.pursue
        if sess["agent"] == "codex":
            spec.last_message_file = self.logs(ws, sid)[0].with_name(f"{sid}.t{n}.last.txt")
        elif sess["agent"] == "agy":
            workspace.agy_plugin()
        return spec

    async def run_turn(self, sess: dict, prompt: str, start_commit: str | None = None):
        sid, ws, gid = sess["id"], sess["ws"], sess["goal"]
        n = sess["turns"] + 1
        spec = self.build_spec(sess, prompt, n)
        raw, events = self.logs(ws, sid)
        cfg = goal_config(self.wsp(ws), gid)
        # A new turn supersedes a resume still pending from a usage limit
        self.db.update("sessions", {"id": sid}, status="running", updated=time.time(), resume_at=None,
                       resume_prompt=None)
        turn_id = self.db.x("INSERT INTO turns(session, n, started, status, start_commit) VALUES(?,?,?,?,?)",
                            sid, n, time.time(), "running", start_commit)
        self.publish("session_status", ws=ws, goal=gid, session=sid, status="running", turn=n)
        self._log_event(ws, gid, sid, n, events, {"type": "turn", "n": n, "prompt": prompt})

        async def on_event(evt: dict) -> None:
            if evt["type"] == "init" and evt.get("vendor_id") and not sess["vendor_id"]:
                self.db.update("sessions", {"id": sid}, vendor_id=evt["vendor_id"])
            self.bus.publish({"type": "session_event", "ws": ws, "goal": gid, "session": sid, "turn": n,
                              "event": evt})

        # Workers and the meta-work run project jobs, so both may get a per-session cap; a meta-chat only reads
        mem = cfg["infra"]["worker_memory_max_gb"] if sess["kind"] in ("worker", "meta-work", "meta-advisor") else None
        self.runner.set_pool(self.pool_gb())
        self.turn_mem[sid] = {"oom": 0, "over": []}
        # Each turn gets its own scratch dir; it goes when the turn ends (its processes are stopped by then),
        # and so do its `loop run` jobs, all but the detached ones
        scratch = Path(spec.env["TMPDIR"])
        scratch.mkdir(parents=True, exist_ok=True)
        # Messages for the session reach this turn while it runs when mid-turn delivery is on (offer)
        self.live_turns[sid] = {"started": time.time(), "n": n, "events": events}
        self.mid_turn_got.pop(sid, None)
        self.pursuits.pop(sid, None)
        try:
            res = await self.runner.run(sid, spec, raw_log=raw, event_log=events, on_event=on_event,
                                        timeout_s=cfg["turn_timeout_min"] * 60, memory_max_gb=mem,
                                        on_input=lambda: self.offer(sid))
        finally:
            self.live_turns.pop(sid, None)
            mailbox(sid).unlink(missing_ok=True)
            shutil.rmtree(scratch, ignore_errors=True)
            mine = [k for k, g in self.grants.items() if g["sid"] == sid and not g.get("job")]
            jobs = [self.grants[k]["cmd"] for k in mine]
            for key in mine:
                self.end_grant(key)
            for key in [k for k, (owner, _) in self.stopped.items() if owner == sid]:
                self.stopped.pop(key)
            res_mem = self.turn_mem.pop(sid, {})
        res.memory = self.mem_note(res_mem)
        if res.quota:
            self.set_quota(sess["agent"], res.quota, res.quota_ts)
        # `loop run` jobs have scopes of their own, so the turn's scope did not list them among its leftovers
        if not res.stopped:
            res.leftover = (*res.leftover, *(c for c in jobs if c not in res.leftover))
        status = "stopped" if res.stopped else ("failed" if res.error else "idle")
        cur = self.db.session(sid)
        self.db.update("sessions", {"id": sid}, vendor_id=res.vendor_id or cur["vendor_id"], turns=n,
                       tokens=cur["tokens"] + res.tokens, compactions=(cur["compactions"] or 0) + res.compactions,
                       context=res.context or cur["context"], status=status, updated=time.time())
        self.db.update("turns", {"id": turn_id}, ended=time.time(), status=status, exit_code=res.exit_code,
                       tokens=res.tokens, final=(res.final or res.error) if sess["kind"] == "meta-advisor"
                       else (res.final or res.error)[:20000])
        self._log_event(ws, gid, sid, n, events, {"type": "turn_end", "n": n, "status": status, "error": res.error,
                                                   "tokens": res.tokens})
        self.publish("session_status", ws=ws, goal=gid, session=sid, status=status, turn=n)
        return res, n

    def _log_event(self, ws: str, gid: str, sid: str, n: int, path: Path, evt: dict) -> None:
        evt["ts"] = time.time()
        with path.open("a") as fh:
            fh.write(json.dumps(evt, ensure_ascii=False) + "\n")
        self.bus.publish({"type": "session_event", "ws": ws, "goal": gid, "session": sid, "turn": n, "event": evt})

    # ---------- goals ----------
    def kickoff_text(self, ws: str, gid: str) -> str:
        p = self.wsp(ws)
        cfg = goal_config(p, gid)
        mc = cfg["goal"]
        agents = "\n".join(f"  - `--agent {a}`: {c.get('model') or 'default model'} / effort {c.get('effort') or 'default'}"
                           for a, c in mc["workers"].items() if c.get("enabled", True))
        score = ""
        if mc["search"]["enabled"]:
            cmd = self.score_command(ws, gid)
            score = ("- Search is on (Score in your AGENTS.md): a worker started with `loop spawn --score` is scored "
                     "after each turn and goes on from its score. " + (
                         f"The score command is `{cmd}`.\n" if cmd else
                         "No score command is set yet: build one first and name it in plan.md.\n"))
        return (f"[Kickoff] Goal \"{mc['title']}\" ({gid}) in workspace {ws}.\n"
                f"- Project repo: {p / 'repo'} (the human's checkout: read it, do not change it).\n"
                f"- Worker agents (the human fixed model and effort; you pick the CLI and name the role):\n{agents}\n"
                f"- Your turns and the workers share a {self.pool_gb()} GB RAM pool; only jobs run with "
                "`loop run --vram <GB>` see a GPU.\n" + score +
                f"- Workspace map: {p / 'PLATFORM.md'}. Cross-goal memory: {p / 'meta' / 'memory'}; read its "
                "README.md first, then the files that bear on this goal.\n\n" + self.brief_text(ws, gid))

    def brief_text(self, ws: str, gid: str) -> str:
        """The spec and goal as the human wrote them, quoted in the prompt so the meta-work reasons from them."""
        gdir = self.gdir(ws, gid)

        def read(name: str) -> str:
            return (gdir / name).read_text().strip() if (gdir / name).exists() else "(empty)"
        return (f"SPEC:\n{read('spec.md')}\n\nGOAL:\n{read('goal.md')}\n\n"
                "Read spec.md and goal.md for detail (human-owned, do not edit). You own plan.md there.")

    async def start_goal(self, ws: str, gid: str) -> None:
        p, m = self.wsp(ws), self.goal_row(ws, gid)
        if m["status"] in ("running", "awaiting_review", "done"):
            raise AgentError(f"goal is {m['status']}")
        limit = workspace_config(p)["limits"]["max_running_goals"]
        running = self.db.one("SELECT COUNT(*) c FROM goals WHERE ws=? AND status='running'", ws)["c"]
        if running >= limit:
            raise AgentError(f"{running} goals already running in this workspace (max_running_goals={limit})")
        self.set_goal(ws, gid, start_at=None)  # before any wait, so a scheduled start cannot start it twice
        mc = goal_config(p, gid)["goal"]
        # The base is recorded once, so the PR targets the branch the integration branch was cut from
        base = mc.get("base_branch") or m["base"] or gitops.current_branch(p / "repo")
        # A new goal starts from the latest base: work merged through earlier goals' PRs is pulled first
        if not gitops.branch_exists(p / "repo", gitops.int_branch(gid)):
            await asyncio.to_thread(gitops.pull_base, p, base)
        gitops.ensure_integration(p, gid, base)
        if not m["base"]:
            self.set_goal(ws, gid, base=base)
        if not m["meta_work"]:
            orch = self.new_session(ws, gid, "meta-work", "meta-work", mc["meta_work"], p / "meta")
            self.set_goal(ws, gid, meta_work=orch["id"])
            self.db.push_inbox(ws, gid, "kickoff", {"text": self.kickoff_text(ws, gid)})
        else:
            self.db.push_inbox(ws, gid, "system", {"text": "[System] The human resumed the goal. "
                                                           "Check `loop ls` and continue."})
        self.set_goal(ws, gid, status="running", started=time.time(), final_turn=0, idle_streak=0,
                         fail_streak=0, first_started=m["first_started"] or time.time())
        self.retry_at.pop((ws, gid), None)
        self.kick(ws, gid)

    def schedule_start(self, ws: str, gid: str, minutes: int | None) -> None:
        """Start or resume the goal in `minutes` (the infra loop starts it, so the time survives a restart); None
        cancels a scheduled start."""
        m = self.goal_row(ws, gid)
        if minutes is not None:
            if m["status"] in ("running", "awaiting_review", "done"):
                raise AgentError(f"goal is {m['status']}")
            if type(minutes) is not int or minutes < 1:
                raise AgentError("the delay is a whole number of minutes, 1 or more")
        self.db.update("goals", {"ws": ws, "id": gid}, start_at=None if minutes is None else time.time() + minutes * 60)
        self.publish("goal_status", ws=ws, goal=gid, status=m["status"])

    def start_scheduled(self) -> None:
        """Start the goals whose scheduled start has come; one that cannot start says why."""
        async def start(ws: str, gid: str) -> None:
            try:
                await self.start_goal(ws, gid)
            except Exception as exc:
                self.publish("alert", ws=ws, goal=gid, text=f"The scheduled start failed: {exc}")
        for g in self.db.q("SELECT ws, id FROM goals WHERE start_at <= ?", time.time()):
            self.db.update("goals", {"ws": g["ws"], "id": g["id"]}, start_at=None)
            self.spawn(start(g["ws"], g["id"]), goal=(g["ws"], g["id"]))

    async def stop_goal(self, ws: str, gid: str, status: str = "stopped", meta_work: bool = True) -> None:
        """Leave the running state; kill workers (and the meta-work unless it is the caller)."""
        m = self.goal_row(ws, gid)
        if m["status"] == "running":
            self.set_goal(ws, gid, status=status, active_s=self.budget(ws, gid)["hours"] * 3600,
                             started=None)
        elif m["status"] != status:
            self.set_goal(ws, gid, status=status)
        # A queued consultation has no process yet; cancel its inbox request as well as live advisors.
        for s in self.advisors(ws, gid):
            if s["status"] == "queued":
                self.db.update("sessions", {"id": s["id"]}, status="stopped", updated=time.time())
                self.advice_result(s, s["turns"] + 1, "stopped", "The goal stopped before the consultation started.")
        self.stop_jobs("the goal stopped", ws=ws, goal=gid)
        # Messages the meta-work sent to its workers and advisors are not delivered once the goal stops
        self.db.x("UPDATE mail SET status='dropped' WHERE status='pending' AND session IN (SELECT id FROM sessions "
                  "WHERE ws=? AND goal=? AND kind IN ('worker', 'meta-advisor'))", ws, gid)
        kinds = ("worker", "meta-work", "meta-advisor") if meta_work else ("worker", "meta-advisor")
        for s in self.db.q("SELECT id, kind FROM sessions WHERE ws=? AND goal=?", ws, gid):
            if s["kind"] in kinds:
                await self.runner.kill(s["id"], stopped=True)
            if run := self.scoring.get(s["id"]):
                run.cancel()

    def kick(self, ws: str, gid: str) -> None:
        if (ws, gid) not in self.meta_active:
            self.spawn(self.meta_loop(ws, gid), goal=(ws, gid))
        elif (m := self.db.goal(ws, gid)) and m["meta_work"]:
            self.offer(m["meta_work"])  # with mid-turn delivery on, its running turn takes the new events

    async def meta_loop(self, ws: str, gid: str) -> None:
        key = (ws, gid)
        if key in self.meta_active:
            return
        self.meta_active.add(key)
        try:
            while True:
                m = self.goal_row(ws, gid)
                if m["status"] != "running":
                    return
                # Advice requests use the same durable inbox, but are delivered to the advisor, not meta-work.
                # `loop advise` dispatches its own at once; this picks up those left queued by a restart
                self.dispatch_advice(ws, gid)
                if not self.db.one("SELECT id FROM inbox WHERE ws=? AND goal=? AND consumed=0 AND deferred=0",
                                   ws, gid):
                    return
                # The events wait for the reset; workers on another CLI keep running meanwhile
                until = self.limit_until(goal_config(self.wsp(ws), gid)["goal"]["meta_work"]["agent"])
                if until:
                    self.wake_at(ws, gid, until)
                    return
                # After repeated failures the goal waits before trying again (meta_turn)
                if (retry := self.retry_at.get(key, 0)) > time.time():
                    self.wake_at(ws, gid, retry)
                    return
                # A held digest (a scored worker going on, or one the platform resumes after a usage limit) waits
                # for the digest its worker reports with, also through the turns other events open meanwhile
                items = [i for i in self.db.q("SELECT * FROM inbox WHERE ws=? AND goal=? AND consumed=0 ORDER BY id",
                                              ws, gid) if not self.held(i)]
                # Items stay in flight (2) until the turn completes, with those it takes while it runs (mid-turn
                # delivery); failures put them back (0)
                ids = ",".join(str(i["id"]) for i in items)
                self.db.x(f"UPDATE inbox SET consumed=2 WHERE id IN ({ids})")
                self.notes_delivered(ws, gid, ids)
                try:
                    progressed = await self.meta_turn(ws, gid, items)
                except Exception as exc:
                    self.requeue(ws, gid)
                    log.exception("meta turn failed for %s/%s", ws, gid)
                    await self.stop_goal(ws, gid, status="paused")
                    self.publish("alert", ws=ws, goal=gid, text=f"Meta-work turn crashed, goal paused: {exc!r}")
                    return
                self.db.x("UPDATE inbox SET consumed=1 WHERE ws=? AND goal=? AND consumed=2", ws, gid)
                await self.after_meta_turn(ws, gid, items, progressed)
        finally:
            self.meta_active.discard(key)

    async def meta_turn(self, ws: str, gid: str, items: list[dict]) -> bool:
        """Run one meta-work turn on the given events. Returns True when the integration branch moved (the
        meta-work's own commits or merges), which counts as progress even with no worker running."""
        p, m = self.wsp(ws), self.goal_row(ws, gid)
        mc = goal_config(p, gid)["goal"]
        orch = self.db.session(m["meta_work"])
        rotate = rotate_count(mc["meta_work"].get("rotate_at_compact"))
        switched = orch["agent"] != mc["meta_work"]["agent"]
        compacted = orch["compactions"] or 0
        # A vendor session cannot move between CLIs, so a new meta-work agent means a fresh session; so does a
        # session compacted `rotate_at_compact` times, once it has written down what its successor needs
        if switched or (rotate and compacted >= rotate):
            if not switched and not await self.handoff_turn(ws, gid, orch, compacted):
                self.requeue(ws, gid)  # its CLI refused the turn for a usage limit: rotate after the reset
                return False
            # Fresh meta-work session; plan.md carries the state across
            self.db.update("sessions", {"id": orch["id"]}, status="retired")
            orch = self.new_session(ws, gid, "meta-work", "meta-work", mc["meta_work"], p / "meta")
            self.set_goal(ws, gid, meta_work=orch["id"])
            why = "the human switched the meta-work agent" if switched else \
                f"it was compacted {compacted} time{'s' * (compacted != 1)}"
            items = [{"kind": "handoff", "payload": json.dumps({"text": (
                f"[Handoff] You are a fresh meta-work session replacing a previous one ({why}). Regain state from "
                "plan.md, notes.md and `loop ls`.\n\n" + self.kickoff_text(ws, gid))})}] + items
        # A running agent's pending edit to a human-owned file is not the human's: its own turn end reverts it
        busy = self.db.one("SELECT 1 FROM sessions WHERE ws=? AND status='running'", ws)
        workspace.commit_external(p, protected=not busy)
        # The turn carries its events; resources come only as events when they run low (RAM, disk, usage limits),
        # the budget only once exhausted, and `loop infra` / `loop budget` on demand
        text = digest.envelope(items, self.brief_text(ws, gid))
        wt = gitops.int_worktree(p, gid)
        start = gitops.head(wt) if wt.exists() else None
        repo_before = self.checkout_state(p / "repo")
        began = time.time()
        res, n = await self.run_turn(orch, text, start_commit=start)
        pursuit = self.pursuits.pop(orch["id"], {})
        reverted = workspace.enforce_protected(p)
        if res.leftover:
            self.db.push_inbox(ws, gid, "system", {"text": leftover_note(res.leftover, "your last turn")},
                               deferred=True)
        if res.memory:
            self.db.push_inbox(ws, gid, "system", {"text": f"[System] Memory in your last turn: {res.memory}"},
                               deferred=True)
        # The meta-work's project changes are saved after every turn, so none depends on it committing them
        end = start
        if wt.exists():
            try:
                async with self.int_lock(ws, gid):
                    end = self.checkpoint(ws, gid, orch["id"], f"{gid} turn {n}")
            except AgentError as exc:
                end = gitops.head(wt)
                self.db.push_inbox(ws, gid, "system", {"text": f"[System] At the end of your turn the platform {exc}"},
                                   deferred=True)
                self.publish("alert", ws=ws, goal=gid, text=f"Meta-work changes left uncommitted: {exc}")
            self.db.x("UPDATE turns SET end_commit=? WHERE session=? AND n=?", end, orch["id"], n)
        # The guard misses some shell writes; a changed repo/ is reported, not reverted (it may be the human's work)
        if self.checkout_state(p / "repo") != repo_before:
            self.db.push_inbox(ws, gid, "system", {"text": (
                "[System] repo/ (branch, HEAD or files) changed during your turn. It is the human's checkout: make "
                "project changes in the integration worktree only.")}, deferred=True)
            self.publish("alert", ws=ws, goal=gid, text=f"repo/ changed during meta-work turn {n}; please check it.")
        workspace.commit(p, f"meta-work({orch['id']})", f"meta-work({orch['id']}): {gid} turn {n}", protected=False)
        if res.limited_until and res.tokens:
            # Cut off mid-turn: its events reached the session, which goes on from where it stopped at the reset
            self.vendor_limits[orch["agent"]] = res.limited_until
            self.db.push_inbox(ws, gid, "system", {"text": (
                f"[System] {orch['agent']} hit its usage limit during your last turn, which stopped there. The limit "
                "has reset: go on from where you stopped; the events of that turn are not repeated.")})
            self.publish("alert", ws=ws, goal=gid, text=f"Meta-work CLI {orch['agent']} hit its usage limit mid-turn; "
                                                        f"the goal resumes after {clock(res.limited_until)}.")
        elif res.limited_until:
            # The CLI refused to run: no meta turn spent and no failure counted; the same events are redelivered
            self.vendor_limits[orch["agent"]] = res.limited_until
            self.requeue(ws, gid)
            for i in items:  # a handoff built for this turn only must reach the session's first real turn
                if "id" not in i:
                    self.db.push_inbox(ws, gid, i["kind"], json.loads(i["payload"]))
            self.publish("alert", ws=ws, goal=gid, text=f"Meta-work CLI {orch['agent']} hit its usage limit; the goal "
                                                        f"resumes after {clock(res.limited_until)}.")
            return end != start
        if not res.error and not res.stopped:
            self.challenge(orch, time.time() - began, res.final, pursuit.get("spent", False))
        m = self.goal_row(ws, gid)
        # A turn on nothing but a check-in, events it took mid-turn included, costs no meta turn
        spent = self.db.one("SELECT 1 FROM inbox WHERE ws=? AND goal=? AND consumed=2 AND kind!='checkin'", ws, gid)
        fields = {"meta_turns": m["meta_turns"] + bool(spent), "tokens": m["tokens"] + res.tokens}
        if reverted:
            self.db.push_inbox(ws, gid, "system", {"text": "[System] Reverted your edits to human-owned files: "
                                                           + ", ".join(reverted)}, deferred=True)
            self.publish("alert", ws=ws, goal=gid, text="Reverted edits to human-owned files (backup in "
                                                            ".loop/reverted/): " + ", ".join(reverted))
        if res.stopped:  # a human-stopped turn: keep its events for the next trigger
            self.requeue(ws, gid, deferred=True)
        if res.error and not res.stopped and not res.limited_until:
            streak = fields["fail_streak"] = m["fail_streak"] + 1
            self.requeue(ws, gid)  # redeliver the same events on the next attempt
            if streak >= FAIL_PAUSE:
                self.retry_at.pop((ws, gid), None)
                self.db.update("goals", {"ws": ws, "id": gid}, **fields)
                await self.stop_goal(ws, gid, status="paused")
                self.publish("alert", ws=ws, goal=gid, text=f"Meta-work failed {streak} times in a row: {res.error}")
                return end != start
            if streak >= 3:
                delay = min(FAIL_BACKOFF_MAX_MIN, FAIL_BACKOFF_MIN * 2 ** (streak - 3)) * 60
                self.retry_at[(ws, gid)] = time.time() + delay
                self.db.update("goals", {"ws": ws, "id": gid}, **fields)
                self.publish("alert", ws=ws, goal=gid, text=f"Meta-work failed {streak} times in a row ({res.error}); "
                                                            f"retrying at {clock(time.time() + delay)}")
                return end != start
            await asyncio.sleep(min(60, FAIL_RETRY_S * streak))
        else:
            fields["fail_streak"] = 0
            self.retry_at.pop((ws, gid), None)
        self.db.update("goals", {"ws": ws, "id": gid}, **fields)
        return end != start

    async def handoff_turn(self, ws: str, gid: str, orch: dict, compacted: int) -> bool:
        """The last turn of a meta-work session about to be replaced: it brings plan.md up to date for its
        successor. The turn carries no events and takes none mid-turn. Returns False only when the CLI refused it
        for a usage limit; whatever else happens in it, the rotation goes on."""
        p, sid = self.wsp(ws), orch["id"]
        text = (f"[Rotation] This session has been compacted {compacted} time{'s' * (compacted != 1)}, so the platform "
                "continues the goal in a fresh meta-work session after this turn. The successor starts from spec.md, "
                "goal.md, plan.md, notes.md, memory and `loop ls`, with no memory of this session. Bring plan.md up "
                "to date for it now: the current state and best results, what is in flight and why, the decisions "
                "pending, and what you would do next. Start no new work in this turn; new events wait for the "
                "successor.")
        self.handing_off.add(sid)
        try:
            res, n = await self.run_turn(orch, text)
        except Exception:
            log.exception("handoff turn failed for %s/%s", ws, gid)
            return True
        finally:
            self.handing_off.discard(sid)
        workspace.enforce_protected(p)
        if gitops.int_worktree(p, gid).exists():
            try:
                async with self.int_lock(ws, gid):
                    self.checkpoint(ws, gid, sid, f"{gid} turn {n} (handoff)")
            except AgentError as exc:
                log.warning("handoff turn of %s left changes uncommitted: %s", sid, exc)
        workspace.commit(p, f"meta-work({sid})", f"meta-work({sid}): {gid} turn {n} (handoff)", protected=False)
        self.set_goal(ws, gid, tokens=self.goal_row(ws, gid)["tokens"] + res.tokens)
        if res.limited_until:
            self.vendor_limits[orch["agent"]] = res.limited_until
            return False
        return True

    async def after_meta_turn(self, ws: str, gid: str, items: list[dict], progressed: bool = False) -> None:
        m = self.goal_row(ws, gid)
        if m["status"] != "running":
            return
        if m["final_turn"] == 1 and any(i["kind"] == "budget" for i in items):
            reason = (self.exhausted(self.budget(ws, gid)) or ("limit",))[0]
            await self.finish(ws, gid, "partial", f"Budget exhausted ({reason}); the meta-work did not "
                                                  "close the goal on its final turn.", [], by="platform")
            return
        self.check_budget(ws, gid)
        pending = self.db.one("SELECT id FROM inbox WHERE ws=? AND goal=? AND consumed=0 AND deferred=0", ws, gid)
        jobs = self.db.one("SELECT 1 FROM jobs WHERE ws=? AND goal=? AND status='running'", ws, gid)
        resumes = self.db.one("SELECT 1 FROM sessions WHERE ws=? AND goal=? AND resume_at IS NOT NULL", ws, gid)
        if self.workers(ws, gid, running_only=True) or self.advisors(ws, gid) or pending or jobs or resumes \
                or self.goal_row(ws, gid)["final_turn"]:
            if progressed:  # work the meta-work did itself next to running workers counts too
                self.set_goal(ws, gid, idle_streak=0)
            return
        if (ws, gid) in self.ram_wait_goals:  # waiting for RAM is not idleness; the sampler sends the next event
            return
        # Nothing else will trigger a turn: this message continues the goal. A turn that moved the integration
        # branch did work itself and resets the count; otherwise the goal pauses after repeated idle turns
        streak = 0 if progressed else m["idle_streak"] + 1
        self.set_goal(ws, gid, idle_streak=streak)
        if streak <= 2:
            self.db.push_inbox(ws, gid, "system", {"text": (
                "[System] Nothing is running and the goal is still open, so this message starts your next turn. "
                "After three turns in a row that leave the integration branch unchanged, the goal pauses.")})
        else:
            await self.stop_goal(ws, gid, status="paused")
            self.publish("alert", ws=ws, goal=gid, text="Meta-work went idle; goal paused.")

    def held(self, item: dict) -> bool:
        if not (item["deferred"] and item["kind"] == "worker_done"):
            return False
        s = self.db.session(json.loads(item["payload"])["sid"])
        return bool(s and (s["status"] == "running" or s["resume_at"]))

    def in_flight(self, ws: str, gid: str) -> str:
        """What runs, with its role and how long its current turn (or the job) has run, and what waits for a
        usage-limit reset, with when it resumes; empty when nothing does."""
        now, running = time.time(), []
        for s in self.workers(ws, gid, running_only=True) + self.advisors(ws, gid):
            t = self.db.one("SELECT MAX(started) AS ts FROM turns WHERE session=? AND status='running'", s["id"])
            running.append(f"{s['id']} ({s['role']}) has run {span(now - (t['ts'] or s['created']))}")
        running += [f"job {j['id']} of {j['session']} has run {span(now - j['started'])}" for j in self.db.q(
            "SELECT * FROM jobs WHERE ws=? AND goal=? AND status='running' ORDER BY started", ws, gid)]
        limited = [f"{s['id']} ({s['role']}) resumes at {clock(s['resume_at'])} (in {span(s['resume_at'] - now)})"
                   for s in self.db.q("SELECT * FROM sessions WHERE ws=? AND goal=? AND resume_at IS NOT NULL "
                                      "ORDER BY resume_at", ws, gid)]
        return "; ".join(part for part in (", ".join(running), ", ".join(limited)) if part)

    def own_text(self, ws: str, gid: str) -> str:
        plan = self.gdir(ws, gid) / "plan.md"
        own = digest.own_line(plan.read_text() if plan.exists() else "")
        return own or "none yet; name it in plan.md as a line `- own: <question>`"

    def pursue(self, caller: dict) -> str:
        """The Stop hook's answer in a Claude meta-work turn with pursue on: the next PURSUE_TEXTS message, which
        keeps the turn going, or "" to let it end. It ends once every message was used since the turn's last event
        (a mid-turn event starts them afresh), when an event waits that the turn has not taken (it starts the next
        turn), when nothing is in flight, and in a budget's final turn or a goal no longer running."""
        sid, ws, gid = caller["id"], caller["ws"], caller["goal"]
        turn, m = self.live_turns.get(sid), self.goal_row(ws, gid)
        state = self.pursuits.setdefault(sid, {"asked": 0, "spent": False})
        if not turn or m["meta_work"] != sid or m["status"] != "running" or m["final_turn"] \
                or not goal_config(self.wsp(ws), gid)["goal"]["meta_work"].get("pursue") \
                or self.db.one("SELECT 1 FROM inbox WHERE ws=? AND goal=? AND consumed=0 AND deferred=0", ws, gid):
            return ""
        if state["asked"] >= len(PURSUE_TEXTS):
            state["spent"] = True
            return ""
        if not (waits := self.in_flight(ws, gid)):
            return ""
        state["asked"] += 1
        return PURSUE_TEXTS[state["asked"] - 1].format(elapsed=span(time.time() - turn["started"]), waits=waits,
                                                       own=self.own_text(ws, gid))

    def challenge(self, orch: dict, secs: float, final: str, spent: bool) -> None:
        """Count a meta-work turn that ended normally; after CHALLENGE_TURNS in a row that each used every pursue
        message within CHALLENGE_MIN minutes in all, open a consultation that challenges how they ended. It waits
        while a consultation runs, and the count starts afresh after it."""
        ws, gid = orch["ws"], orch["goal"]
        stops = self.quick_stops.setdefault((ws, gid), [])
        if not spent:
            stops.clear()
            return
        stops.append((secs, final))
        del stops[:-CHALLENGE_TURNS]
        if len(stops) < CHALLENGE_TURNS or sum(s for s, _ in stops) >= CHALLENGE_MIN * 60 or self.advisors(ws, gid):
            return
        text = CHALLENGE_TEXT.format(n=len(stops), mins=span(sum(s for s, _ in stops)), waits=self.in_flight(ws, gid),
                                     own=self.own_text(ws, gid),
                                     stops="\n\n".join(f"> {f.strip()[:1500]}".replace("\n", "\n> ") for _, f in stops))
        stops.clear()
        try:
            self.advise(orch, text)
        except AgentError as exc:  # no room in the budget, the advisor CLI at its limit, low RAM: no challenge
            log.info("no challenge for %s/%s: %s", ws, gid, exc)
            return
        self.db.push_inbox(ws, gid, "system", {"text": (
            f"[System] Your last {CHALLENGE_TURNS} turns ended quickly while work was in flight, so the platform "
            "asked the advisor to challenge how they ended; its advice arrives as an [Advice] event.")}, deferred=True)

    async def finish(self, ws: str, gid: str, status: str, report: str, verify: list[dict], by: str) -> None:
        gdir = self.gdir(ws, gid)
        await self.stop_goal(ws, gid, status="awaiting_review", meta_work=False)
        lines = [f"# Completion report\n", f"- Status: **{status}**", f"- Closed by: {by}",
                 f"- Time: {time.strftime('%Y-%m-%d %H:%M')}\n", report.strip() + "\n"]
        if verify:
            lines.append("## Verify commands\n")
            lines += [f"- `{v['cmd']}` → exit {v['code']}" for v in verify]
        (gdir / "report.md").write_text("\n".join(lines) + "\n")
        self.set_goal(ws, gid, outcome=status, ended=time.time())
        workspace.commit(self.wsp(ws), "control-plane", f"control-plane: {gid} closed ({status})")
        self.publish("alert", ws=ws, goal=gid, text=f"Goal closed as {status}; awaiting your review.")

    async def accept(self, ws: str, gid: str) -> list[str]:
        p, m = self.wsp(ws), self.goal_row(ws, gid)
        if m["status"] != "awaiting_review":
            raise AgentError("only a goal awaiting review can be accepted")
        trees = [{**s, "cwd": self.tree(s)} for s in self.db.q(
            "SELECT * FROM sessions WHERE ws=? AND goal=? AND kind IN ('worker', 'meta-advisor') ORDER BY created",
            ws, gid)]
        tags = gitops.cleanup(p, gid, trees)
        self.set_goal(ws, gid, status="done")
        workspace.commit(p, "human", f"human: accepted {gid}")
        return tags

    def goal_base(self, ws: str, gid: str) -> str:
        """Branch the goal's work targets: goal.yaml base_branch, else the branch repo/ had checked out at start."""
        return (goal_config(self.wsp(ws), gid)["goal"].get("base_branch") or self.goal_row(ws, gid)["base"]
                or gitops.current_branch(self.wsp(ws) / "repo"))

    async def push_goal(self, ws: str, gid: str) -> dict:
        """Push an accepted goal's integration branch and open a PR into its base; the base branch is never touched."""
        m = self.goal_row(ws, gid)
        if m["status"] != "done":
            raise AgentError("accept the goal before pushing it")
        report = self.gdir(ws, gid) / "report.md"
        res = await asyncio.to_thread(gitops.push_goal, self.wsp(ws), gid, self.goal_base(ws, gid),
                                      goal_config(self.wsp(ws), gid)["goal"]["title"],
                                      report.read_text() if report.exists() else "")
        self.set_goal(ws, gid, pushed=time.time(), pr=res["pr"] or m["pr"])
        self.publish("goal_status", ws=ws, goal=gid, status="done")
        return res

    async def merge_into_base(self, ws: str, gid: str) -> dict:
        """Merge an accepted goal into its base in repo/, for a repo without origin (with one, push opens a PR)."""
        if self.goal_row(ws, gid)["status"] != "done":
            raise AgentError("accept the goal before merging it")
        res = await asyncio.to_thread(gitops.merge_into_base, self.wsp(ws), gid, self.goal_base(ws, gid))
        self.publish("goal_status", ws=ws, goal=gid, status="done")
        return res

    async def reopen(self, ws: str, gid: str, text: str, nid: int | None = None) -> None:
        """Back to running after review; the human's note (new, or a pending one approved) is delivered now."""
        m = self.goal_row(ws, gid)
        if m["status"] != "awaiting_review":
            raise AgentError("only a goal awaiting review can be reopened")
        self.set_goal(ws, gid, status="running", started=time.time(), final_turn=0, idle_streak=0, outcome=None)
        self.db.push_inbox(ws, gid, "system", {"text": "[System] The human reviewed your report and reopened "
                                                       "the goal; see the note."}, deferred=True)
        if nid:
            self.review_note(nid, True, "now", text)
        else:
            self.add_note(ws, gid, text or "Reopened after review.", mode="now")
        self.kick(ws, gid)

    # ---------- deletes ----------
    async def _quiesce(self, ws: str, gids: list[str]) -> list[dict]:
        """Stop every session of the goals and wait for their turns to wrap up, so nothing writes after a delete."""
        for gid in gids:
            await self.stop_goal(ws, gid)
        sessions = [s for gid in gids for s in self.db.q("SELECT * FROM sessions WHERE ws=? AND goal=?", ws, gid)]
        for s in sessions:
            await self.runner.kill(s["id"], stopped=True)
        # A killed turn still snapshots its worktree and writes its digest; finishing ones may kick the meta loop
        keys, end = {(ws, gid) for gid in gids}, time.time() + 120
        while pending := [t for t, k in self.task_goal.items() if k in keys]:
            if time.time() > end:
                raise AgentError("sessions are still finishing their turns; try the delete again shortly")
            await asyncio.wait(pending, timeout=end - time.time())
        return sessions

    def _forget(self, ws: str, gid: str | None = None) -> None:
        """Drop the runtime rows of one goal, or of every goal in the workspace when gid is None."""
        cond, args = ("ws=? AND goal=?", (ws, gid)) if gid else ("ws=?", (ws,))
        for table in ("turns", "messages"):
            self.db.x(f"DELETE FROM {table} WHERE session IN (SELECT id FROM sessions WHERE {cond})", *args)
        for table in ("sessions", "inbox", "notes", "scores"):
            self.db.x(f"DELETE FROM {table} WHERE {cond}", *args)
        self.db.x(f"DELETE FROM goals WHERE {cond.replace('goal', 'id')}", *args)

    async def delete_goal(self, ws: str, gid: str) -> None:
        """Remove a goal with its sessions, worktrees, branches, tags, files and runtime rows."""
        p = self.wsp(ws)
        self.goal_row(ws, gid)
        sessions = await self._quiesce(ws, [gid])
        await asyncio.to_thread(gitops.remove_goal, p, gid, [{**s, "cwd": self.tree(s)} for s in sessions
                                                             if s["kind"] in ("worker", "meta-advisor")])
        workspace.delete_goal_dir(p, gid)
        for s in sessions:
            raw, events = self.logs(ws, s["id"])
            # The per-turn last-message files (Codex) go with the session's logs
            for path in (raw, events, *raw.parent.glob(f"{s['id']}.t*.last.txt")):
                path.unlink(missing_ok=True)
        self._forget(ws, gid)
        self.publish("deleted", ws=ws, goal=gid)

    async def delete_workspace(self, ws: str) -> None:
        """Remove a workspace directory, project repo included, and the runtime rows of all its goals."""
        p = self.wsp(ws)
        if not (p / "loop.yaml").exists():
            raise AgentError(f"workspace {ws} not found")
        await self._quiesce(ws, workspace.list_goals(p))
        await asyncio.to_thread(shutil.rmtree, p)
        self._forget(ws)
        self.publish("deleted", ws=ws)

    # ---------- notes and human edits ----------
    def add_note(self, ws: str, gid: str, text: str, author: str = "human", mode: str = "queue",
                 status: str = "queued", source: str | None = None) -> int:
        text = text.strip()
        if not text:
            raise AgentError("empty note")
        nid = self.db.x("INSERT INTO notes(ws, goal, ts, text, author, status, mode, source_session, seq) "
                        "VALUES(?,?,?,?,?,?,?,?,(SELECT COALESCE(MAX(seq), 0) + 1 FROM notes WHERE ws=? AND goal=?))",
                        ws, gid, time.time(), text, author, status, mode, source, ws, gid)
        if status != "pending":
            self.deliver_note(nid)
        self.publish("note", ws=ws, goal=gid, id=nid, status=status)
        return nid

    def deliver_note(self, nid: int) -> None:
        n = self.db.one("SELECT * FROM notes WHERE id=?", nid)
        path = self.gdir(n["ws"], n["goal"]) / "notes.md"
        with path.open("a") as fh:
            fh.write(f"\n## Note #{n['seq']} · {time.strftime('%Y-%m-%d %H:%M')} · {n['author']}\n\n{n['text']}\n")
        workspace.commit(self.wsp(n["ws"]), "human", f"human: note #{n['seq']} for {n['goal']}")
        self.db.push_inbox(n["ws"], n["goal"], "note", {"id": n["seq"], "text": n["text"]},
                           deferred=n["mode"] != "now")
        # A queued note turns delivered when a meta-work turn takes it (meta_loop) or on `deliver_now`
        self.db.update("notes", {"id": nid}, status="delivered" if n["mode"] == "now" else "queued")
        if n["mode"] == "now":
            self.kick(n["ws"], n["goal"])

    def queued_note(self, nid: int, change: str) -> dict:
        """A queued note, its inbox event updated with `change` (SQL SET clause)."""
        n = self.db.one("SELECT * FROM notes WHERE id=?", nid)
        if not n or n["status"] != "queued":
            raise AgentError("note is not queued")
        self.db.x(f"UPDATE inbox SET {change} WHERE ws=? AND goal=? AND kind='note' AND consumed=0 "
                  "AND json_extract(payload, '$.id')=?", n["ws"], n["goal"], n["seq"])
        return n

    def deliver_now(self, nid: int) -> None:
        """Wake the meta-work for a queued note, as if it had been added with mode now."""
        n = self.queued_note(nid, "deferred=0")
        self.db.update("notes", {"id": nid}, status="delivered", mode="now")
        self.kick(n["ws"], n["goal"])
        self.publish("note", ws=n["ws"], goal=n["goal"], id=nid)

    def withdraw_note(self, nid: int) -> None:
        """Reject a queued note: drop its inbox event and its section of notes.md before the meta-work gets it."""
        n = self.queued_note(nid, "consumed=1")
        path = self.gdir(n["ws"], n["goal"]) / "notes.md"
        section = rf"\n## Note #{n['seq']} · [^\n]*\n\n{re.escape(n['text'])}\n"
        path.write_text(re.sub(section, "", path.read_text(), count=1))
        workspace.commit(self.wsp(n["ws"]), "human", f"human: withdraw note #{n['seq']} for {n['goal']}")
        self.db.update("notes", {"id": nid}, status="rejected")
        self.publish("note", ws=n["ws"], goal=n["goal"], id=nid)

    def review_note(self, nid: int, approve: bool, mode: str = "queue", text: str | None = None) -> None:
        n = self.db.one("SELECT * FROM notes WHERE id=?", nid)
        if n and n["status"] == "queued" and not approve:
            return self.withdraw_note(nid)
        if not n or n["status"] != "pending":
            raise AgentError("note is not pending")
        self.db.update("notes", {"id": nid}, mode=mode, text=(text or n["text"]).strip())
        if approve:
            self.deliver_note(nid)
        else:
            self.db.update("notes", {"id": nid}, status="rejected")
        self.publish("note", ws=n["ws"], goal=n["goal"], id=nid)

    def human_edit(self, ws: str, rel: str, text: str) -> None:
        if rel.endswith(".yaml"):
            data = yaml.safe_load(text) or {}
            errors = agents.config_errors((data.get("defaults") if rel == "loop.yaml" else data) or {})
            if errors:
                raise AgentError("; ".join(errors))
        change = workspace.human_write(self.wsp(ws), rel, text)
        parts = Path(rel).parts
        if change and len(parts) == 3 and parts[0] == "goals":
            gid, name = parts[1], parts[2]
            if self.goal_row(ws, gid)["status"] in ("running", "paused", "stopped"):
                self.db.push_inbox(ws, gid, "file_changed", {"name": name},
                                   deferred=name == "goal.yaml")
                self.kick(ws, gid)
        self.publish("file_changed", ws=ws, path=rel)

    def watch_project(self, ws: str, gid: str):
        """For a session that only reads the project (meta-chat, advisor): returns a function naming what the
        session changed anyway. The guard cannot see every shell write, so changes are reported, not reverted.
        In the integration worktree only uncommitted files count, and only while no meta-work turn (which
        changes and commits them) runs."""
        p, key = self.wsp(ws), (ws, gid)
        int_wt = gitops.int_worktree(p, gid)
        dirty = lambda: gitops.git(int_wt, "status", "--porcelain", check=False) if int_wt.exists() else ""
        repo_before, int_before = self.checkout_state(p / "repo"), None if key in self.meta_active else dirty()

        def changed() -> list[str]:
            hit = ["repo/"] if self.checkout_state(p / "repo") != repo_before else []
            if int_before is not None and key not in self.meta_active and dirty() != int_before:
                hit.append("the integration worktree")
            return hit
        return changed

    # ---------- advisor consultations ----------
    def advise(self, caller: dict, prompt: str, follow_up: str | None = None) -> str:
        m = self.require_meta_work(caller)
        ws, gid = caller["ws"], caller["goal"]
        if not isinstance(prompt, str) or not prompt.strip():
            raise AgentError("empty consultation")
        if caller["id"] != m["meta_work"]:
            raise AgentError("only the current meta-work can request advice")
        self.check_meta_turns(ws, gid)
        # A follow-up resumes an earlier consultation of this goal, on the advisor CLI the config still names
        if follow_up:
            sess = self.db.session(follow_up)
            if not sess or sess["kind"] != "meta-advisor" or (sess["ws"], sess["goal"]) != (ws, gid):
                raise AgentError(f"no consultation {follow_up} in this goal")
            if sess["status"] in ("queued", "running"):
                self.post_mail(sess["id"], prompt.strip(), "meta-work")
                if self.mid_turn(ws, gid):
                    return (f"Consultation {follow_up} is running: it gets your follow-up after its current tool "
                            "call; its advice arrives as an [Advice] event.")
                return (f"Consultation {follow_up} is running: your follow-up starts its next turn when this one "
                        "ends; each turn's advice arrives as an [Advice] event.")
            if not sess["vendor_id"]:
                raise AgentError(f"consultation {follow_up} has no conversation to resume; ask without --follow-up")
            self.check_agent_current(sess)
            agent = sess["agent"]
        else:
            conf = goal_config(self.wsp(ws), gid)["goal"]["meta_advisor"]
            errors = agents.config_errors({"meta_advisor": conf})
            if errors:
                raise AgentError("; ".join(errors))
            agent = conf["agent"]
        self.check_limit(agent)
        self.check_ram(ws, gid)
        if not follow_up:
            sess = self.new_session(ws, gid, "meta-advisor", "meta-advisor", conf,
                                    self.wsp(ws) / "meta", parent=caller["id"])
        self.queue_advice(ws, gid, sess, prompt.strip())
        started = f"Follow-up to consultation {sess['id']}" if follow_up else f"Consultation {sess['id']}"
        return f"{started} started; the advice arrives as an [Advice] event."

    def check_meta_turns(self, ws: str, gid: str) -> None:
        """Refuse an advisor turn the meta turn budget has no room for, counting the meta-work's unfinished turn."""
        m, b = self.goal_row(ws, gid), self.budget(ws, gid)
        active = self.db.one("SELECT COUNT(*) c FROM turns t JOIN sessions s ON s.id=t.session "
                             "WHERE s.ws=? AND s.goal=? AND s.kind='meta-work' AND t.status='running'", ws, gid)["c"]
        if m["final_turn"] or self.exhausted(b) or (b.get("max_meta_turns") and
                                                   b["meta_turns"] + active >= b["max_meta_turns"]):
            raise AgentError("meta turn budget exhausted; finalize with `loop done`")

    def queue_advice(self, ws: str, gid: str, sess: dict, question: str) -> None:
        """Reserve the consultation's next turn and start it at once, alongside the meta-work turn."""
        self.db.update("sessions", {"id": sess["id"]}, status="queued")
        self.db.push_inbox(ws, gid, "advice_request", {"sid": sess["id"], "turn": sess["turns"] + 1,
                                                       "question": question})
        self.db.x("UPDATE goals SET meta_turns=meta_turns+1, idle_streak=0 WHERE ws=? AND id=?", ws, gid)
        self.publish("session_status", ws=ws, goal=gid, session=sess["id"], status="queued")
        self.dispatch_advice(ws, gid)

    async def advisor_tree(self, sess: dict) -> Path:
        """The consultation's own worktree: a new branch from the meta-work's current integration state, or its
        branch checked out again after `loop retire`."""
        ws, gid, sid = sess["ws"], sess["goal"], sess["id"]
        p, wt = self.wsp(ws), self.tree(sess)
        if wt.exists():
            return wt
        async with self.int_lock(ws, gid):
            if sess["branch"] and gitops.branch_exists(p / "repo", sess["branch"]):
                gitops.git(p / "repo", "worktree", "add", str(wt), sess["branch"])
            else:
                self.checkpoint(ws, gid, sess["parent"] or "meta-work", f"changes before consultation {sid}")
                _, branch = gitops.add_worker_worktree(p, gid, sid, "advisor")
                self.db.update("sessions", {"id": sid}, branch=branch)
        return wt

    def dispatch_advice(self, ws: str, gid: str) -> None:
        for item in self.db.q("SELECT * FROM inbox WHERE ws=? AND goal=? AND kind='advice_request' AND consumed=0 "
                              "ORDER BY id", ws, gid):
            payload = json.loads(item["payload"])
            sess = self.db.session(payload["sid"])
            self.db.update("inbox", {"id": item["id"]}, consumed=1)
            if not sess or sess["status"] != "queued":
                continue
            self.db.update("sessions", {"id": sess["id"]}, status="running", updated=time.time())
            self.spawn(self.advisor_turn(sess["id"], payload["question"], payload.get("turn", 1)), goal=(ws, gid))

    def advice_result(self, sess: dict, turn: int, status: str, text: str) -> None:
        """Persist one answer per consultation turn, including failures and interrupted turns."""
        ws, gid, sid = sess["ws"], sess["goal"], sess["id"]
        match = "json_extract(payload, '$.sid')=? AND COALESCE(json_extract(payload, '$.turn'), 1)=?"
        self.db.x(f"UPDATE inbox SET consumed=1 WHERE ws=? AND goal=? AND kind='advice_request' AND {match}",
                  ws, gid, sid, turn)
        head = f"[Advice] {sid}" + (f" · turn {turn}" if turn > 1 else "") + f" · {status}"
        payload = json.dumps({"sid": sid, "turn": turn, "text": f"{head}\n{text}"})
        self.db.x("INSERT INTO inbox(ws, goal, ts, kind, payload) SELECT ?, ?, ?, 'advice', ? "
                  f"WHERE NOT EXISTS (SELECT 1 FROM inbox WHERE ws=? AND goal=? AND kind='advice' AND {match})",
                  ws, gid, time.time(), payload, ws, gid, sid, turn)

    def recover_advice(self) -> None:
        # A crash can land between saving the final text and delivering it. Reuse that text, never rerun the
        # consultation; an unfinished turn becomes an interruption notice. Queued requests still dispatch normally.
        rows = self.db.q("SELECT * FROM inbox r WHERE kind='advice_request' AND consumed=1 AND NOT EXISTS "
                         "(SELECT 1 FROM inbox i WHERE i.kind='advice' AND json_extract(i.payload, '$.sid')="
                         "json_extract(r.payload, '$.sid') AND COALESCE(json_extract(i.payload, '$.turn'), 1)="
                         "COALESCE(json_extract(r.payload, '$.turn'), 1))")
        for r in rows:
            payload = json.loads(r["payload"])
            s, n = self.db.session(payload["sid"]), payload.get("turn", 1)
            turn = self.db.one("SELECT * FROM turns WHERE session=? AND n=?", s["id"], n)
            complete = turn and turn["ended"] and turn["status"] == "idle"
            self.advice_result(s, n, "completed" if complete else turn["status"] if turn else s["status"],
                               turn["final"] if complete else "The consultation was interrupted before advice was delivered.")

    async def advisor_turn(self, sid: str, question: str, turn: int) -> None:
        sess = self.db.session(sid)
        ws, gid = sess["ws"], sess["goal"]
        try:
            if self.goal_row(ws, gid)["status"] != "running":
                self.db.update("sessions", {"id": sid}, status="stopped", updated=time.time())
                self.advice_result(sess, turn, "stopped", "The goal stopped before the consultation started.")
                return
            prompt = f"[Consultation]\n{question}"  # the mode text goes in as system text (build_spec)
            try:
                wt = await self.advisor_tree(sess)
            except (AgentError, RuntimeError) as exc:  # the consultation still runs, without a place to build
                wt, prompt = None, f"{prompt}\n\n[System] Your worktree could not be created: {exc}"
            sess = self.db.session(sid)
            changed = self.watch_project(ws, gid)
            res, _ = await self.run_turn(sess, prompt)
            if hit := changed():
                self.publish("alert", ws=ws, goal=gid, text=f"Advisor {sid} changed {', '.join(hit)}; please check it.")
            # Like a worker's: uncommitted work is saved on the branch, kept outputs outlive the worktree
            if wt and wt.exists():
                try:
                    gitops.snapshot(wt, "WIP: uncommitted changes at end of turn")
                except RuntimeError as exc:
                    log.warning("snapshot failed for %s: %s", sid, exc)
                if (wt / ".artifacts").is_dir():
                    shutil.copytree(wt / ".artifacts", self.gdir(ws, gid) / "runs" / sid / "artifacts",
                                    dirs_exist_ok=True)
            workspace.enforce_protected(self.wsp(ws))
            self.db.x("UPDATE goals SET tokens=tokens+? WHERE ws=? AND id=?", res.tokens, ws, gid)
            text = res.final or res.error or "The advisor returned no advice."
            if res.error and res.final:
                text = f"{res.error}\n\n{text}"
            text += self.mail_note(sid, "follow-up")
            if res.limited_until:
                # Refunded, and the same question goes to the consultation again at the reset
                self.vendor_limits[sess["agent"]] = res.limited_until
                self.db.x("UPDATE goals SET meta_turns=MAX(0, meta_turns-1) WHERE ws=? AND id=?", ws, gid)
                self.db.update("sessions", {"id": sid}, resume_at=res.limited_until,
                               resume_prompt=resumed_task(sess["agent"], question))
                self.wake_limited(sess["agent"], res.limited_until)
                text += (f"\nThe CLI is at its usage limit until {clock(res.limited_until)}; this turn was not "
                         "counted, and the platform resumes this consultation then, so its advice follows in a later turn.")
            if res.leftover:
                text += "\n" + leftover_note(res.leftover, "the advisor turn")
            branch, repo = self.db.session(sid)["branch"], self.wsp(ws) / "repo"
            if branch and gitops.branch_exists(repo, branch) and not gitops.is_merged(repo, branch,
                                                                                     gitops.int_branch(gid)):
                text += f"\n[System] Its branch {branch} holds work the integration branch lacks; `loop merge {sid}` takes it."
            # A job that ended during the turn joins this advice: resuming the consultation for it would mostly
            # repeat advice that already read its output. Jobs still running resume it when they end
            if ended := self.db.q("SELECT id, result FROM jobs WHERE session=? AND status='done' AND reported=0 "
                                  "ORDER BY ended", sid):
                self.db.x(f"UPDATE jobs SET reported=1 WHERE id IN ({','.join('?' * len(ended))})",
                          *(j["id"] for j in ended))
                text += ("\n[System] Ended during this turn (follow up if the advice does not cover it):\n"
                         + "\n".join(j["result"] for j in ended))
            if jobs :=self.db.q("SELECT id FROM jobs WHERE session=? AND status='running' ORDER BY started", sid):
                ids = ", ".join(j["id"] for j in jobs)
                text += (f"\n[System] Job{'s' * (len(jobs) > 1)} {ids} {'are' if len(jobs) > 1 else 'is'} still "
                         f"running; {sid} follows up with the result when {'they end' if len(jobs) > 1 else 'it ends'}.")
            self.advice_result(sess, turn, "stopped" if res.stopped else "failed" if res.error else "completed", text)
        except Exception as exc:
            log.exception("advisor turn failed for %s", sid)
            self.db.update("sessions", {"id": sid}, status="failed", updated=time.time())
            self.db.x("UPDATE turns SET status='failed', ended=?, final=? WHERE session=? AND status='running'",
                      time.time(), str(exc), sid)
            self.advice_result(sess, turn, "failed", f"Consultation failed inside the platform: {exc}")
        finally:
            self.publish("session_status", ws=ws, goal=gid, session=sid, status=self.db.session(sid)["status"])
        self.wake_for_jobs(sid)  # detached jobs that ended during the turn
        self.check_budget(ws, gid)
        self.kick(ws, gid)

    # ---------- workers ----------
    def caller(self, token: str | None) -> dict:
        sess = self.db.one("SELECT * FROM sessions WHERE token=?", token) if token else None
        if not sess:
            raise AgentError("unknown session token (only sessions started by agent-loop may use `loop`)")
        return sess

    def own_worker(self, caller: dict, sid: str, kinds: tuple[str, ...] = ("worker",)) -> dict:
        w = self.db.session(sid)
        if not w or w["kind"] not in kinds or w["goal"] != caller["goal"] or w["ws"] != caller["ws"]:
            raise AgentError(f"no worker {sid} in this goal (see `loop ls`)")
        return w

    def tree(self, s: dict) -> Path:
        """A session's worktree: a worker runs in its own, an advisor runs in meta/ next to its own."""
        return self.wsp(s["ws"]) / "wt" / s["id"] if s["kind"] == "meta-advisor" else Path(s["cwd"])

    def require_meta_work(self, caller: dict) -> dict:
        if caller["kind"] != "meta-work":
            raise AgentError("only the goal meta-work can do this; propose a note with `loop note` instead")
        m = self.goal_row(caller["ws"], caller["goal"])
        if m["status"] != "running":
            raise AgentError(f"goal is {m['status']}")
        return m

    async def spawn_worker(self, caller: dict, agent: str, role: str, prompt: str, score: bool = False) -> str:
        self.require_meta_work(caller)
        ws, gid = caller["ws"], caller["goal"]
        p = self.wsp(ws)
        mc = goal_config(p, gid)["goal"]
        workers = mc["workers"]
        enabled = [a for a, c in workers.items() if c.get("enabled", True)]
        if agent not in enabled:
            raise AgentError(f"worker agent {agent!r} is not enabled; use --agent {' or '.join(enabled) or '(none)'}")
        self.check_limit(agent)
        if not role.strip():
            raise AgentError("--role is required (e.g. coder, reviewer, research)")
        role = gitops.slug(role)
        if not prompt.strip():
            raise AgentError("empty prompt")
        self.check_score(ws, gid, score)
        self.check_dispatch(ws, gid)
        sid = f"w-{secrets.token_hex(3)}"
        # The worker branches from the integration branch, so it must start from the meta-work's own changes too
        async with self.int_lock(ws, gid):
            self.checkpoint(ws, gid, caller["id"], f"changes before spawning {sid}")
            wt, branch = gitops.add_worker_worktree(p, gid, sid, role)
        sess = self.new_session(ws, gid, "worker", role, {"agent": agent, **workers[agent]}, wt, parent=caller["id"],
                                branch=branch, sid=sid)
        self.db.update("sessions", {"id": sid}, status="running")
        self._count_dispatch(ws, gid)
        self.spawn(self.worker_turn(sid, self.scored_prompt(sess, prompt, score)), goal=(ws, gid))
        # In a goal with search on, an unscored worker is the meta-work's choice: say so once, at the choice
        hint = " It is not scored (`--score` is for a worker that builds what the score measures)." \
            if not score and mc["search"]["enabled"] else ""
        return (f"Spawned {sid} (role {role}: {sess['agent']}/{sess['model'] or 'default'}) on branch {branch}; "
                f"it reports as an event when {'it stops going on from its scores' if score else 'its turn ends'}."
                + hint)

    async def send_worker(self, caller: dict, sid: str, prompt: str, score: bool = False) -> str:
        self.require_meta_work(caller)
        w = self.own_worker(caller, sid)
        self.check_agent_current(w)
        if not Path(w["cwd"]).exists():
            raise AgentError(f"{sid} is retired (its worktree was removed); spawn a new worker, which can build on "
                             f"its branch {w['branch']}")
        if not prompt.strip():
            raise AgentError("empty prompt")
        self.check_score(caller["ws"], caller["goal"], score)
        if w["status"] == "running":
            self.post_mail(sid, self.scored_prompt(w, prompt.strip(), score), "meta-work")
            if self.mid_turn(caller["ws"], caller["goal"]):
                return f"{sid} is running: it gets your message after its current tool call and reports when its " \
                       "turn ends."
            return f"{sid} is running: your message starts its next turn when this one ends; each turn reports as " \
                   "an event."
        self.check_limit(w["agent"])
        self.check_dispatch(caller["ws"], caller["goal"])
        self.db.update("sessions", {"id": sid}, status="running")
        self._count_dispatch(caller["ws"], caller["goal"])
        self.spawn(self.worker_turn(sid, self.scored_prompt(w, prompt, score)), goal=(caller["ws"], caller["goal"]))
        return f"Sent turn {w['turns'] + 1} to {sid}; it reports as an event when " \
               f"{'it stops going on from its scores' if score or w['score_from'] else 'its turn ends'}."

    def check_agent_current(self, s: dict) -> None:
        """Refuse to resume an advisor or worker whose CLI the human config no longer gives that role; a
        vendor session cannot move between CLIs, so the work goes on in a new session instead."""
        mc = goal_config(self.wsp(s["ws"]), s["goal"])["goal"]
        if s["kind"] == "meta-advisor":
            if s["agent"] != (now := mc["meta_advisor"]["agent"]):
                raise AgentError(f"consultation {s['id']} ran on {s['agent']}, but the advisor is now {now}; "
                                 "ask without --follow-up")
        elif not mc["workers"].get(s["agent"], {}).get("enabled", True):
            raise AgentError(f"{s['id']} runs on {s['agent']}, which is no longer enabled for workers; spawn a "
                             f"new worker, which can build on its branch {s['branch']}")

    def check_limit(self, agent: str) -> None:
        if until := self.limit_until(agent):
            raise AgentError(f"{agent} is at its usage limit until {clock(until)}; use another --agent or wait")

    def _count_dispatch(self, ws: str, gid: str) -> None:
        m = self.goal_row(ws, gid)
        self.set_goal(ws, gid, worker_turns=m["worker_turns"] + 1, idle_streak=0)

    # ---------- scores (goal option `search`) ----------
    def score_command(self, ws: str, gid: str) -> str | None:
        """The goal's score command while its search is on: the human's (`search.score` in the config), else the
        one the meta-work names in plan.md."""
        sc = goal_config(self.wsp(ws), gid)["goal"]["search"]
        if not sc["enabled"]:
            return None
        return sc["score"] or digest.score_command((self.gdir(ws, gid) / "plan.md").read_text())

    def check_score(self, ws: str, gid: str, score: bool) -> None:
        if score and not goal_config(self.wsp(ws), gid)["goal"]["search"]["enabled"]:
            raise AgentError("--score needs the goal's search option, which the human has not turned on")

    def scored_prompt(self, w: dict, prompt: str, score: bool) -> str:
        """Mark a worker as scored from its next turn on (`loop spawn|send --score`; it stays so on later sends,
        each starting its count of turns without a new best afresh); its prompt then says how it is scored."""
        if not score and not w.get("score_from"):
            return prompt
        self.db.update("sessions", {"id": w["id"]}, score_from=w["turns"] + 1)
        cmd = self.score_command(w["ws"], w["goal"])
        return prompt + SCORE_BRIEF.format(cmd=cmd.replace("{role}", w["role"])) if score and cmd else prompt

    async def score_turn(self, sid: str, n: int) -> dict | None:
        """Score turn `n` of a scored worker that ended on its own with files changed since the worker's last
        score: the goal's score command runs, `{role}` filled in, in a clean checkout of the turn's commit, as a
        verify command does. The worker keeps its slot meanwhile. Returns the scores row."""
        s = self.db.session(sid)
        ws, gid, p = s["ws"], s["goal"], self.wsp(s["ws"])
        t = self.db.one("SELECT * FROM turns WHERE session=? AND n=?", sid, n)
        if not s["score_from"] or not t or t["status"] != "idle" or not t["end_commit"] or s["resume_at"] or \
                not goal_config(p, gid)["goal"]["search"]["enabled"] or \
                self.goal_row(ws, gid)["status"] != "running" or \
                self.db.one("SELECT 1 FROM jobs WHERE session=? AND status='running'", sid):
            return None
        # Work the worker left since its last score, or since it started
        last = self.db.one("SELECT sha FROM scores WHERE session=? ORDER BY id DESC LIMIT 1", sid) or \
            {"sha": self.db.one("SELECT start_commit FROM turns WHERE session=? ORDER BY n LIMIT 1", sid)["start_commit"]}
        tree = lambda c: gitops.git(Path(s["cwd"]), "rev-parse", f"{c}^{{tree}}", check=False)
        if tree(t["end_commit"]) == tree(last["sha"]):
            return None
        if not (cmd := self.score_command(ws, gid)):
            raise AgentError("the goal has no score command yet (the human's in its config, or a line "
                             "`- score: `cmd`` in plan.md)")
        self.db.update("sessions", {"id": sid}, status="running")
        self.publish("session_status", ws=ws, goal=gid, session=sid, status="running", turn=n)
        wt = p / "wt" / f"{sid}-score"
        try:
            await asyncio.to_thread(gitops.remove_worktree, p, wt)  # one a restart left behind
            await asyncio.to_thread(gitops.add_detached_worktree, p, wt.name, t["end_commit"])
            # A stop of the worker or its goal cancels the run (`stop_worker`, `stop_goal`)
            self.scoring[sid] = run = asyncio.create_task(self.run_verify(
                p, wt, sid, cmd.replace("{role}", s["role"]), workspace_config(p)["job_timeout_h"] * 3600,
                tail=20_000))
            await asyncio.wait({run})
        finally:
            self.scoring.pop(sid, None)
            await asyncio.to_thread(gitops.remove_worktree, p, wt)
        if run.cancelled():
            return None
        data = digest.score_result(run.result()["out"])
        kept = {k: str(data[k])[:1500] for k in ("summary", "digest", "error") if data.get(k) is not None}
        # What was tried, in the worker's words: the first line of its reply
        what = next((x.strip() for x in (t["final"] or "").splitlines() if x.strip()), "")[:200]
        rid = self.db.x("INSERT INTO scores(ws, goal, session, turn, role, sha, valid, score, result, what, created) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?)", ws, gid, sid, n, s["role"], t["end_commit"],
                        int("score" in data and bool(data.get("valid", True))), data.get("score"),
                        json.dumps(kept), what, time.time())
        self.write_scores(ws, gid)
        self.publish("scores", ws=ws, goal=gid)
        return self.db.one("SELECT * FROM scores WHERE id=?", rid)

    def write_scores(self, ws: str, gid: str) -> None:
        """Keep the goal's ledger of scored turns in `scores.md` of the goal dir: what each tried and what it
        scored, for the meta-work and an advisor to see what the goal has explored."""
        rows = self.db.q("SELECT * FROM scores WHERE ws=? AND goal=? ORDER BY id", ws, gid)
        lines = ["# Scored turns", "", "role | worker | turn | result | what it tried", "---|---|---|---|---"]
        lines += [f"{r['role']} | {r['session']} | {r['turn']} | {self.score_line(r)} | {r['what'] or ''}".replace(
            "\n", " ") for r in rows]
        digest.write_text(self.gdir(ws, gid) / "scores.md", "\n".join(lines) + "\n")

    def stale(self, sid: str) -> int:
        """Scored turns in a row, since the worker was last sent, that did not beat the worker's own best."""
        s, best, stale = self.db.session(sid), None, 0
        for r in self.db.q("SELECT * FROM scores WHERE session=? ORDER BY id", sid):
            new = r["valid"] and (best is None or r["score"] > best)
            best = r["score"] if new else best
            if r["turn"] >= s["score_from"]:
                stale = 0 if new else stale + 1
        return stale

    def go_on(self, sid: str, row: dict) -> bool:
        """Start a scored worker's next turn with its score, unless it is time for the meta-work to decide (its
        last scored turns set no new best of its own), something else waits for it or its goal has no turn left."""
        s = self.db.session(sid)
        ws, gid, m = s["ws"], s["goal"], self.goal_row(s["ws"], s["goal"])
        try:
            if self.stale(sid) >= SCORE_PATIENCE or m["status"] != "running" or m["final_turn"] or \
                    self.exhausted(self.budget(ws, gid)) or any(self.pending(s)):
                raise AgentError("it reports")
            self.check_agent_current(s)
            self.check_limit(s["agent"])
        except AgentError:
            return False
        fmt = lambda r: f"{r['score']:g}" if r else "none valid yet"
        own = self.db.one("SELECT score FROM scores WHERE session=? AND valid=1 ORDER BY score DESC LIMIT 1", sid)
        self._count_dispatch(ws, gid)
        self.spawn(self.worker_turn(sid, SCORE_GO_ON.format(line=self.score_line(row), own=fmt(own),
                                                            best=fmt(self.best_score(ws, gid)))), goal=(ws, gid))
        return True

    def best_score(self, ws: str, gid: str) -> dict | None:
        return self.db.one("SELECT * FROM scores WHERE ws=? AND goal=? AND valid=1 ORDER BY score DESC, id LIMIT 1",
                           ws, gid)

    def score_line(self, row: dict) -> str:
        """A scored turn in a line of text, naming an earlier turn that built the same (the same `digest`)."""
        res = json.loads(row["result"] or "{}")
        same = res.get("digest") and self.db.one(
            "SELECT session, turn FROM scores WHERE ws=? AND goal=? AND id<? AND json_extract(result, '$.digest')=? "
            "ORDER BY id LIMIT 1", row["ws"], row["goal"], row["id"], res["digest"])
        return digest.score_line(row, same)

    def best_text(self, ws: str, gid: str) -> str:
        """The goal's best score and for how many scored turns it has stood."""
        best = self.best_score(ws, gid)
        if not best:
            return "none valid yet"
        since = self.db.one("SELECT COUNT(*) c FROM scores WHERE ws=? AND goal=? AND id>?", ws, gid, best["id"])["c"]
        return (f"{best['score']:g} ({best['session']} turn {best['turn']}, role {best['role']})"
                + (f", unchanged for {since} scored turn{'s' * (since != 1)}" if since else ""))

    def score_note(self, row: dict) -> str:
        """A scored turn for its digest, with the goal's best."""
        return f"[Score] {self.score_line(row)}. The goal's best: {self.best_text(row['ws'], row['goal'])}."

    async def worker_turn(self, sid: str, prompt: str, woken: str = "") -> None:
        sess = self.db.session(sid)
        ws, gid, going = sess["ws"], sess["goal"], False
        try:
            text, n = await self._worker_turn(sess, prompt)
            if woken:
                text += (f"\n[System] The `loop run` job is done with the result of {woken}, "
                         "which started this turn.")
            # A scored turn's digest carries its score; while the worker goes on from it, the digest waits for
            # the one it reports with instead of starting a meta-work turn
            try:
                row = await self.score_turn(sid, n)
            except AgentError as exc:
                row, text = None, text + f"\n[System] This turn was not scored: {exc}."
            except Exception as exc:
                log.exception("scoring %s turn %s failed", sid, n)
                row, text = None, text + f"\n[System] Scoring this turn failed inside the platform: {exc!r}"
            if row:
                text += "\n" + self.score_note(row)
                if going := self.go_on(sid, row):
                    text += f" {sid} goes on from it."
                elif self.stale(sid) >= SCORE_PATIENCE:
                    text += f" {sid} reports: {SCORE_PATIENCE} scored turns in a row set no new best of its own."
            # The slot it kept while it was scored frees, unless it goes on
            if not going and self.db.session(sid)["status"] == "running":
                self.db.update("sessions", {"id": sid}, status="idle")
                self.publish("session_status", ws=ws, goal=gid, session=sid, status="idle", turn=n)
        except Exception as exc:
            # Any platform failure must still reach the meta-work, or the goal stalls on a phantom worker
            log.exception("worker turn failed for %s", sid)
            cur = self.db.session(sid)
            if cur["status"] == "running":
                self.db.update("sessions", {"id": sid}, status="failed", updated=time.time())
                self.publish("session_status", ws=ws, goal=gid, session=sid, status="failed")
            n = cur["turns"]
            text = (f"[Worker {sid} · role {cur['role']}] turn failed inside the platform: {exc!r}. Its worktree "
                    f"{cur['cwd']} is intact; retry with `loop send {sid}` or spawn a new worker.")
        # A turn the platform resumes after a usage limit leaves the meta-work nothing to do yet
        self.db.push_inbox(ws, gid, "worker_done", {"text": text, "sid": sid, "turn": n},
                           deferred=going or bool(self.db.session(sid)["resume_at"]))
        self.wake_for_jobs(sid)  # detached jobs that ended during the turn
        self.check_budget(ws, gid)
        self.kick(ws, gid)

    async def _worker_turn(self, sess: dict, prompt: str) -> tuple[str, int]:
        sid, ws, gid = sess["id"], sess["ws"], sess["goal"]
        p, rd = self.wsp(ws), self.gdir(ws, gid) / "runs" / sid
        wt, n = Path(sess["cwd"]), sess["turns"] + 1
        digest.write_text(rd / f"t{n}.prompt.md", prompt)
        start = gitops.head(wt)
        # The worker gets the meta-work's prompt as is: no platform header, like a prompt typed by the human
        res, n = await self.run_turn(sess, prompt, start_commit=start)
        try:
            gitops.snapshot(wt, "WIP: uncommitted changes at end of turn")
        except RuntimeError as exc:
            log.warning("snapshot failed for %s: %s", sid, exc)
        # Outputs the worker was asked to keep outlive the worktree, which is removed when the goal is accepted
        if (wt / ".artifacts").is_dir():
            shutil.copytree(wt / ".artifacts", rd / "artifacts", dirs_exist_ok=True)
        digest.write_text(rd / f"t{n}.out.md", res.final or res.error or "")
        self.db.x("UPDATE turns SET end_commit=? WHERE session=? AND n=?", gitops.head(wt), sid, n)
        text = digest.worker_digest(self.db.session(sid), n, res) + self.mail_note(sid, "message")
        # The guard can be bypassed (e.g. a script writing goal.md): revert before the evidence commit seals it
        reverted = workspace.enforce_protected(p)
        if res.leftover:
            text += "\n" + leftover_note(res.leftover, "this worker's turn")
        if res.memory:
            text += f"\n[System] Memory in this worker's turn: {res.memory}"
        # A worker whose job outlives its turn is not done: say so, or the meta-work may brief it anew
        if jobs := self.db.q("SELECT id FROM jobs WHERE session=? AND status='running' ORDER BY started", sid):
            ids = ", ".join(j["id"] for j in jobs)
            text += (f"\n[System] Job{'s' * (len(jobs) > 1)} {ids} {'are' if len(jobs) > 1 else 'is'} still "
                     f"running; {sid} resumes with the result when {'they end' if len(jobs) > 1 else 'it ends'}.")
        if res.limited_until:
            # The CLI refused the turn: it does not count against the worker budget and resumes at the reset
            self.vendor_limits[sess["agent"]] = res.limited_until
            self.set_goal(ws, gid, worker_turns=max(0, self.goal_row(ws, gid)["worker_turns"] - 1))
            self.db.update("sessions", {"id": sid}, resume_at=res.limited_until,
                           resume_prompt=resumed_task(sess["agent"], prompt))
            self.wake_limited(sess["agent"], res.limited_until)
            text += (f"\n[System] {sess['agent']} is at its usage limit until {clock(res.limited_until)}; this turn "
                     f"was not counted, and the platform resumes {sid} with the same task then. "
                     f"`--agent {sess['agent']}` spawns and sends are refused until the reset.")
        if reverted:
            text += "\n[System] Reverted this worker's edits to human-owned files: " + ", ".join(reverted)
            self.publish("alert", ws=ws, goal=gid, text=f"Reverted {sid}'s edits to human-owned files (backup in "
                                                            ".loop/reverted/): " + ", ".join(reverted))
        m = self.goal_row(ws, gid)
        self.set_goal(ws, gid, tokens=m["tokens"] + res.tokens)
        workspace.commit(p, "control-plane", f"control-plane: {sid} turn {n} evidence", protected=False)
        return text, n

    async def stop_worker(self, caller: dict | None, sid: str) -> str:
        if caller and sid.startswith("j-"):
            stopped = self.stop_jobs("stopped by the meta-work", id=sid, ws=caller["ws"], goal=caller["goal"])
            return f"Stopped job {sid}." if stopped else f"{sid} is not a running job of this goal (see `loop ls`)"
        w = self.own_worker(caller, sid) if caller else self.db.session(sid)
        jobs = self.stop_jobs(f"stopped with {sid}", session=sid) if w else []
        self.db.x("UPDATE mail SET status='dropped' WHERE session=? AND status='pending'", sid)
        also = f" Stopped its jobs {', '.join(jobs)}." if jobs else ""
        if w and (run := self.scoring.get(sid)):  # being scored: it reports at once instead of going on
            run.cancel()
            return f"Stopped the scoring of {sid}'s last turn; its report follows.{also}"
        if not w or not self.runner.running(sid):
            return f"{sid} is not running.{also}"
        await self.runner.kill(sid, stopped=True)
        return f"Stopped {sid}; its partial work was snapshotted and a report will follow.{also}"

    def merge_worker(self, caller: dict, sid: str) -> str:
        self.require_meta_work(caller)
        w = self.own_worker(caller, sid, ("worker", "meta-advisor"))
        if w["status"] in ("running", "queued"):
            raise AgentError(f"{sid} is still running")
        if not w["branch"]:
            raise AgentError(f"{sid} has no branch to merge")
        # Merges, checkpoints and verify runs would interleave in the single integration worktree
        with self.int_locks.setdefault((w["ws"], w["goal"]), threading.Lock()):
            self.checkpoint(w["ws"], w["goal"], caller["id"], f"changes before merging {sid}")
            res = gitops.merge(self.wsp(w["ws"]), w["goal"], w["branch"])
        if not res["ok"]:
            return (f"Merge of {w['branch']} FAILED with conflicts in: {', '.join(res['conflicts']) or '?'}. "
                    f"The merge was aborted; {gitops.int_branch(w['goal'])} is unchanged.")
        self.db.update("sessions", {"id": sid}, merged=1)
        self.publish("session_status", ws=w["ws"], goal=w["goal"], session=sid, status=w["status"])
        return f"Merged {w['branch']} into {gitops.int_branch(w['goal'])}." + (f"\n{res['stat']}" if res["stat"] else
                                                                  " (nothing new)")

    def retire_worker(self, caller: dict, sid: str) -> str:
        """Free a finished worker's disk: remove its worktree, keep its branch, row, log and artifacts. A worker
        counts as retired while its worktree is missing (worker_status), however it was removed."""
        self.require_meta_work(caller)
        w = self.own_worker(caller, sid, ("worker", "meta-advisor"))
        if w["status"] in ("running", "queued") or self.runner.running(sid):
            raise AgentError(f"{sid} is still running")
        wt = self.tree(w)
        if not wt.exists():
            return f"{sid} is already retired."
        jobs = self.db.q("SELECT id FROM jobs WHERE session=? AND status='running'", sid)
        if jobs:
            raise AgentError(f"{sid} still has running jobs ({', '.join(j['id'] for j in jobs)}); wait or stop them")
        try:
            gitops.retire_worktree(self.wsp(w["ws"]), wt)
        except RuntimeError as exc:
            raise AgentError(f"could not remove {sid}'s worktree: {exc}") from None
        self.publish("session_status", ws=w["ws"], goal=w["goal"], session=sid, status=w["status"])
        if w["kind"] == "meta-advisor":  # a follow-up checks the branch out again
            return f"Retired {sid}: removed its worktree; its branch {w['branch']}, log and artifacts stay."
        return (f"Retired {sid}: removed its worktree; its branch {w['branch']}, log and artifacts stay. "
                "It can no longer be sent.")

    @staticmethod
    def worker_status(w: dict) -> str:
        return "retired" if w["status"] != "running" and not Path(w["cwd"]).exists() else w["status"]

    @staticmethod
    async def run_verify(p: Path, wt: Path, sid: str, cmd: str, timeout_s: float = VERIFY_TIMEOUT_S,
                         tail: int = 1500) -> dict:
        """Run one verify or score command as a turn runs: in the workspace venv, without a GPU, with a TMPDIR of
        its own and in a scope of the RAM pool. Whatever it leaves running is stopped once it ends. Returns its
        exit code and the last `tail` characters of its output."""
        stamp = int(time.time() * 1000)
        tmp = scratch_root() / f"{sid}-verify-{stamp}"
        (tmp / "t").mkdir(parents=True)
        venv = p / ".venv"
        env = child_env({"VIRTUAL_ENV": venv, "PATH_PREPEND": venv / "bin", "TMPDIR": tmp / "t",
                         "CUDA_VISIBLE_DEVICES": ""})
        unit = f"{unit_prefix()}-{sid}-verify-{stamp}" if systemd_available() else None
        argv = [*(job_scope_argv(unit) if unit else []), "/bin/sh", "-c", cmd]
        proc = None
        try:
            # Output goes to a file: a process left in the background could hold a pipe open until the timeout
            with (tmp / "out").open("wb") as fh:
                proc = await asyncio.create_subprocess_exec(
                    *argv, cwd=wt, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=fh,
                    stderr=asyncio.subprocess.STDOUT, start_new_session=True)
            try:
                await asyncio.wait_for(proc.wait(), timeout_s)
                out = (tmp / "out").read_bytes()[-4 * tail:].decode(errors="replace")[-tail:]
            except asyncio.TimeoutError:
                out = f"timeout after {timeout_s / 60:.0f} min"
        finally:
            # The scope holds the whole tree, even what left the process group; without systemd the group goes
            if unit:
                kill_unit(unit)
            if proc:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
            shutil.rmtree(tmp, ignore_errors=True)
        return {"cmd": cmd, "code": proc.returncode, "out": out}

    async def done(self, caller: dict, status: str, report: str) -> str:
        self.require_meta_work(caller)
        if status not in ("success", "partial", "blocked"):
            raise AgentError("status must be success, partial or blocked")
        if not report.strip():
            raise AgentError("a report is required (map each goal criterion to evidence and a verdict)")
        ws, gid = caller["ws"], caller["goal"]
        p, results = self.wsp(ws), []
        wt = gitops.int_worktree(p, gid)
        async with self.int_lock(ws, gid):
            # The report and the PR cover committed work, so that is what verify must judge
            self.checkpoint(ws, gid, caller["id"], "changes before loop done")
            if status == "success":
                before = gitops.untracked(wt)
                for cmd in digest.verify_commands((self.gdir(ws, gid) / "goal.md").read_text()):
                    results.append(await self.run_verify(p, wt, caller["id"], cmd))
                # Verify output must not reach a later checkpoint, and edits to tracked files would mean the
                # accepted state differs from the committed one: both are undone, and the edits reject the close
                changed, _ = gitops.restore_after_run(wt, before)
                failed = [r for r in results if r["code"] != 0]
                if failed or changed:
                    lines = [f"$ {r['cmd']} (exit {r['code']})\n{r['out']}" for r in failed]
                    if changed:
                        lines.append("The verify commands changed tracked files, which were reset to the committed "
                                     "state:\n" + changed[:3000])
                    return ("REJECTED on the integration branch:\n" + "\n".join(lines) +
                            "\nThe goal stays open; verify runs only for a `success` close.")
        await self.finish(ws, gid, status, report, results, by=f"meta-work {caller['id']}")
        return f"Goal closed as {status}; the human will review report.md."

    # ---------- read views (agents + UI) ----------
    def ls_text(self, caller: dict) -> str:
        rows = self.workers(caller["ws"], caller["goal"])
        out = ["id | role | agent/model | status | turns | context | tokens | merged | branch"] if rows else \
            ["No workers yet."]
        for w in rows:
            out.append(f"{w['id']} | {w['role']} | {w['agent']}/{w['model'] or '-'} | {self.worker_status(w)} | "
                       f"{w['turns']} | ~{digest.fmt_tokens(w['context'])} | {digest.fmt_tokens(w['tokens'])} | "
                       f"{'yes' if w['merged'] else 'no'} | {w['branch']}")
        jobs = self.db.q("SELECT * FROM jobs WHERE ws=? AND goal=? AND status='running' ORDER BY started",
                         caller["ws"], caller["goal"])
        if jobs:
            out += ["", "Running jobs (`loop run`): id | session | running for | command"]
            out += [f"{j['id']} | {j['session']} | {(time.time() - j['started']) / 3600:.1f} h | `{j['cmd'][:120]}`"
                    for j in jobs]
        # The goal's scores by role, best first: where each approach stands
        roles = self.db.q("SELECT role, COUNT(*) n, MAX(CASE WHEN valid=1 THEN score END) top FROM scores "
                          "WHERE ws=? AND goal=? GROUP BY role ORDER BY top IS NULL, top DESC", caller["ws"],
                          caller["goal"])
        if roles:
            out += ["", f"Scores (every scored turn: {self.gdir(caller['ws'], caller['goal']) / 'scores.md'}): the "
                        f"best is {self.best_text(caller['ws'], caller['goal'])}; by role: " + " · ".join(
                f"{r['role']} {'–' if r['top'] is None else format(r['top'], 'g')} ({r['n']} scored)" for r in roles)]
        return "\n".join(out)

    def show_text(self, caller: dict, sid: str, turn: int | None, full: bool, with_log: bool = False) -> str:
        w = self.own_worker(caller, sid)
        rd = self.gdir(w["ws"], w["goal"]) / "runs" / sid
        turns = self.db.q("SELECT * FROM turns WHERE session=? ORDER BY n", sid)
        if with_log and not turn and turns:
            turn = turns[-1]["n"]
        if not turn:
            lines = [f"{sid}: role {w['role']}, {w['agent']}/{w['model']}, status {self.worker_status(w)}, "
                     f"worktree {w['cwd']}, branch {w['branch']}, run dir {rd}"]
            for t in turns:
                first = (t["final"] or "").strip().splitlines()[:1]
                lines.append(f"- turn {t['n']}: {t['status']} · {digest.fmt_tokens(t['tokens'])} tokens · "
                             f"{first[0][:160] if first else ''}")
            return "\n".join(lines) + "\nUse --turn N (and --full) for details."
        t = next((x for x in turns if x["n"] == turn), None)
        if not t:
            raise AgentError(f"{sid} has no turn {turn}")
        files = {k: rd / f"t{turn}.{k}" for k in ("prompt.md", "out.md")}
        out = [f"{sid} turn {turn}: {t['status']} · commits {(t['start_commit'] or '')[:8]}..{(t['end_commit'] or '')[:8]}",
               *(f"{k}: {v}" for k, v in files.items() if v.exists())]
        body = files["out.md"].read_text() if files["out.md"].exists() else ""
        if full:
            out += ["", "## Output", body]
        else:
            out += ["", digest.trim_words(body, 400)[0]]
        if with_log:
            out += ["", "## Log", self.turn_log(w["ws"], sid, turn)]
        return "\n".join(out)

    def turn_log(self, ws: str, sid: str, n: int, limit: int = 20_000) -> str:
        """What a worker actually ran in one turn: each tool call with the end of its output.

        Pulled by the meta-work only when it needs to check a claim, so digests stay short."""
        path, lines, inside = self.logs(ws, sid)[1], [], False
        with path.open() as fh:
            for raw in fh:
                e = json.loads(raw)
                if e["type"] == "turn":
                    inside = e["n"] == n
                elif inside and e["type"] == "turn_end":
                    break
                elif inside and e["type"] == "tool":
                    lines.append(f"$ {e['name']} {e.get('detail') or ''}".rstrip())
                elif inside and e["type"] == "tool_result":
                    body = (e.get("tail") or e.get("text") or "").strip().replace("\n", "\n  ")
                    lines.append(("  [error] " if e.get("error") else "  ") + body)
                elif inside and e["type"] == "error":
                    lines.append(f"! {e['text']}")
        text = "\n".join(lines) or "(no tool calls)"
        return text if len(text) <= limit else "[… earlier calls cut]\n" + text[-limit:]

    def status_text(self, caller: dict) -> str:
        ws, gid = caller["ws"], caller["goal"]
        m, gdir = self.goal_row(ws, gid), self.gdir(ws, gid)
        done, total = digest.checklist((gdir / "plan.md").read_text())
        recent = self.db.q("SELECT kind, payload, ts FROM inbox WHERE ws=? AND goal=? ORDER BY id DESC LIMIT 8",
                           ws, gid)
        lines = [f"Goal {gid}: {m['status']}" + (f" ({m['outcome']})" if m["outcome"] else ""),
                 f"Meta-work: {m['meta_work'] or '-'} · plan checklist {done}/{total}",
                 digest.budget_line(self.budget(ws, gid)), "Workers:", self.ls_text(caller), "Recent events:"]
        for r in recent:
            first = json.loads(r["payload"]).get("text", "").splitlines()[:1]
            lines.append(f"- {time.strftime('%H:%M', time.localtime(r['ts']))} {r['kind']}: "
                         f"{first[0][:160] if first else ''}")
        return "\n".join(lines)

    def infra_text(self) -> str:
        lines = [self.infra.summary(), self.ram_text()]
        for s in self.infra.latest().get("sessions", []):
            lines.append(f"- {s['id']} ({s['kind']} {s['role']}): {s['rss_gb']:.2f} GB in use")
        if quota := self.quota_text():
            lines.append(quota)
        return "\n".join(lines)

    def session_events(self, sid: str, limit: int = 400, types: set[str] | None = None) -> list[dict]:
        s = self.db.session(sid)
        if not s:
            raise AgentError("unknown session")
        path = self.logs(s["ws"], sid)[1]
        if not path.exists():
            return []
        with path.open() as fh:
            if not types:
                return [json.loads(x) for x in deque(fh, maxlen=limit)]
            # Cheap substring pre-filter before parsing: logs can hold large tool results
            keys = tuple(f'"type": "{t}"' for t in types)
            return [json.loads(x) for x in deque((x for x in fh if x.startswith(keys, 1)), maxlen=limit)]

    # ---------- meta-chats ----------
    def create_meta_chat(self, ws: str, gid: str, overrides: dict | None = None, text: str = "") -> dict:
        """Start a meta-chat with its first message, so no chat is stored before the human says something."""
        self.goal_row(ws, gid)
        if not text.strip():
            raise AgentError("empty message")
        # Chosen per chat by the human; unset fields fall back to the goal's meta-work settings
        mc = goal_config(self.wsp(ws), gid)["goal"]
        conf = {k: v for k, v in (overrides or {}).items() if k in ("agent", "model", "effort") and v}
        if conf.get("agent", mc["meta_work"]["agent"]) != mc["meta_work"]["agent"]:
            conf.setdefault("model", None)
            conf.setdefault("effort", None)
        conf = {"autocompact": None, **{k: mc["meta_work"].get(k) for k in ("agent", "model", "effort")}, **conf}
        reason = agents.check_agent_conf(conf["agent"], conf, agents.load_models())
        if reason:
            raise AgentError(reason)
        s = self.new_session(ws, gid, "meta-chat", "meta-chat", conf, self.wsp(ws) / "meta")
        self.meta_chat_send(s["id"], text)
        return s

    def meta_chat_send(self, sid: str, text: str) -> None:
        s = self.db.session(sid)
        if not s or s["kind"] != "meta-chat":
            raise AgentError("unknown meta-chat session")
        # While it answers, a message reaches it only with mid-turn delivery on: in that turn, or as the next one
        busy = s["status"] == "running" or self.runner.running(sid)
        if busy and not self.mid_turn(s["ws"], s["goal"]):
            raise AgentError("the meta-chat is still answering")
        if not text.strip():
            raise AgentError("empty message")
        if not busy:
            self.db.update("sessions", {"id": sid}, status="running")  # claimed before the CLI starts
        self.db.x("INSERT INTO messages(session, ts, role, text) VALUES(?,?,?,?)", sid, time.time(), "user", text)
        self.publish("meta_chat_message", session=sid, ws=s["ws"], goal=s["goal"])
        if busy:
            self.post_mail(sid, text, "human")
        else:
            self.chat_turn(sid, text)

    def chat_turn(self, sid: str, text: str) -> None:
        """Start a meta-chat turn on the human's message(s); the session is already claimed (running)."""
        s = self.db.session(sid)
        task = self.chat_tasks[sid] = self.spawn(self._meta_chat_turn(sid, text), goal=(s["ws"], s["goal"]))
        task.add_done_callback(lambda t: self.chat_tasks.pop(sid, None) if self.chat_tasks.get(sid) is t else None)

    async def delete_meta_chat(self, sid: str) -> None:
        """Remove a meta-chat with its messages, turns and logs; a turn still answering is killed first."""
        s = self.db.session(sid)
        if not s or s["kind"] != "meta-chat":
            raise AgentError("unknown meta-chat session")
        self.db.x("DELETE FROM mail WHERE session=?", sid)  # so no turn starts with them once this one is killed
        await self.runner.kill(sid, stopped=True)
        # The killed turn still records its answer; wait for it so no row outlives the delete
        if task := self.chat_tasks.get(sid):
            await asyncio.wait([task], timeout=60)
            if not task.done():
                raise AgentError("the meta-chat is still finishing its turn; try the delete again shortly")
        for table, col in (("messages", "session"), ("turns", "session"), ("sessions", "id")):
            self.db.x(f"DELETE FROM {table} WHERE {col}=?", sid)
        for path in self.logs(s["ws"], sid):
            path.unlink(missing_ok=True)
        self.publish("session_deleted", ws=s["ws"], goal=s["goal"], session=sid)

    async def _meta_chat_turn(self, sid: str, text: str) -> None:
        s = self.db.session(sid)
        p = self.wsp(s["ws"])
        prompt = text  # the mode text goes in as system text every turn (build_spec)
        changed = self.watch_project(s["ws"], s["goal"])
        try:
            res, n = await self.run_turn(s, prompt)
            if hit := changed():
                self.publish("alert", ws=s["ws"], goal=s["goal"],
                             text=f"Meta-chat {sid} turn {n} changed {', '.join(hit)}; please check it.")
            workspace.enforce_protected(p)
            workspace.commit(p, f"meta-chat({sid})", f"meta-chat({sid}): turn {n}", protected=False)
            answer = res.final or f"(error: {res.error})"
        except Exception as exc:  # release the session and show the failure in the chat
            log.exception("meta-chat turn failed for %s", sid)
            if self.db.session(sid)["status"] == "running":
                self.db.update("sessions", {"id": sid}, status="failed")
            answer = f"(platform error: {exc!r})"
        self.db.x("INSERT INTO messages(session, ts, role, text) VALUES(?,?,?,?)", sid, time.time(),
                  "assistant", answer)
        self.publish("meta_chat_message", session=sid, ws=s["ws"], goal=s["goal"])
        # Messages the human sent while it answered that this turn did not take start the next one
        if mail := self.db.q("SELECT * FROM mail WHERE session=? AND status='pending' ORDER BY id", sid):
            self.take_pending(mail, [], "turn")
            self.db.update("sessions", {"id": sid}, status="running")
            self.chat_turn(sid, "\n\n".join(m["text"] for m in mail))
