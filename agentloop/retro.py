"""`agentloop retro <workspace> <goal>`: a read-only account of how a goal ran, for the human tuning the harness.

It reads the state database and the sessions' raw CLI logs and reports where tokens went per kind of session
(context sizes, compactions, cold prompt caches), what the scored worker turns produced per role, what usage
limits and failures cost, which jobs took the time, and how often the human stepped in. Token detail comes from Claude logs; other CLIs show the database totals.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import statistics
from collections import Counter, defaultdict
from pathlib import Path

KINDS = ("meta-work", "meta-advisor", "worker", "meta-chat")
COLD_MIN = 50_000  # a turn whose first call reads less than a fifth of a context this large from the cache is cold


def fmt(n: float) -> str:
    """Tokens as 950, 12k, 3.4M."""
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else f"{n:.0f}"


def median(values: list) -> float:
    return statistics.median(values) if values else 0


def claude_log(path: Path) -> dict:
    """Token use of one Claude session log: input sides per model call (each counted once), output from the
    CLI's totals per result (the call snapshots stream partial output counts); turns split at each `result`."""
    out = {"input": 0, "write": 0, "read": 0, "output": 0, "calls": 0, "tool_calls": 0, "one_tool": 0,
           "starts": [], "max_ctx": 0, "cold": 0, "compactions": 0, "pre": []}
    if not path.exists():
        return out
    calls: dict[str, dict] = {}
    new_turn = True
    for line in path.open(errors="replace"):
        if '"type"' not in line:
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        kind = o.get("type")
        if kind == "result":
            new_turn = True
            out["output"] += (o.get("usage") or {}).get("output_tokens") or 0
        elif kind == "system" and o.get("subtype") == "compact_boundary":
            out["compactions"] += 1
            if pre := (o.get("compact_metadata") or {}).get("pre_tokens"):
                out["pre"].append(pre)
        elif kind == "assistant" and not o.get("parent_tool_use_id"):
            msg = o.get("message") or {}
            usage, mid = msg.get("usage") or {}, msg.get("id") or f"line{len(calls)}"
            tools = sum(1 for c in msg.get("content") or [] if c.get("type") == "tool_use")
            if mid in calls:  # one call streams as several messages with the same input
                calls[mid]["tools"] += tools
                continue
            c = calls[mid] = {"input": usage.get("input_tokens") or 0, "write": usage.get("cache_creation_input_tokens")
                              or 0, "read": usage.get("cache_read_input_tokens") or 0, "tools": tools}
            ctx = c["input"] + c["write"] + c["read"]
            out["max_ctx"] = max(out["max_ctx"], ctx)
            if new_turn and ctx:
                out["starts"].append(ctx)
                out["cold"] += ctx > COLD_MIN and c["read"] < ctx / 5
                new_turn = False
    for c in calls.values():
        for k in ("input", "write", "read"):
            out[k] += c[k]
        out["calls"] += 1
        out["tool_calls"] += c["tools"]
        out["one_tool"] += c["tools"] == 1
    return out


def family(cmd: str) -> str:
    """A job's command reduced to what it runs: a Python module or script, else the program."""
    words = [w for w in re.split(r"\s+", cmd.translate(str.maketrans("", "", "(){}"))) if w]
    while words:
        name = os.path.basename(words[0])
        if re.match(r"^\w+=", words[0]) or name in ("nice", "nohup", "env", "stdbuf", "time", "timeout"):
            words.pop(0)
            # The wrapper's options and numbers (a niceness, a duration such as 600 or 10m)
            while words and (words[0].startswith("-") or re.fullmatch(r"[\d.]+[smhd]?", words[0])):
                words.pop(0)
        elif name in ("bash", "sh") and len(words) > 2 and words[1] == "-c":
            # The script's first command that runs something (not a cd, an assignment or a setting)
            script = cmd.split("-c", 1)[1].strip().strip("'\"")
            runs = (family(part) for part in re.split(r"[;&|\n]+", script) if part.strip())
            return next((f for f in runs if f not in ("?", "cd", "source", ".", "export", "set", "ulimit")), name)
        else:
            break
    if not words:
        return "?"
    name = os.path.basename(words[0])
    if name.startswith("python") and "-m" in words[:-1]:
        return words[words.index("-m") + 1]
    if (name.startswith("python") or name in ("bash", "sh")) and len(words) > 1 and not words[1].startswith("-"):
        return os.path.basename(words[1])
    return name


def score_lines(rows: list[dict], logs: dict[str, dict], hours: float) -> list[str]:
    """The goal's scored worker turns: how many per hour in which a turn ran, how many built something no earlier
    turn had (a new `digest`), what one cost in context re-read, and the same by role."""
    if not rows:
        return []
    seen, new = set(), set()
    for r in rows:
        digest = json.loads(r["result"] or "{}").get("digest")
        if digest is None or digest not in seen:
            new.add(r["id"])
        seen.add(digest)
    # A worker's tokens count once, however many of its turns were scored
    read = lambda group: sum(logs[s]["read"] for s in {r["session"] for r in group} if s in logs)
    best = lambda group: max((r["score"] for r in group if r["valid"]), default=None)
    row = lambda group: (f"{len({r['session'] for r in group})} | {len(group)} | {sum(r['valid'] for r in group)} | "
                         f"{sum(r['id'] in new for r in group)} | {'–' if best(group) is None else f'{best(group):g}'} | "
                         f"{fmt(read(group) / len(group))}")
    n, fresh = len(rows), len(new)
    out = ["", f"Scores: {n} scored turns, {sum(r['valid'] for r in rows)} valid, {n / max(hours, 1e-9):.1f} per hour; "
               f"{fresh} built something new, {fresh / max(hours, 1e-9):.1f} per hour; best "
               f"{'–' if best(rows) is None else f'{best(rows):g}'}; cache read per scored turn {fmt(read(rows) / n)}.",
           "role | workers | scored turns | valid | new | best | cache read per scored turn"]
    by = {}
    for r in rows:
        by.setdefault(r["role"], []).append(r)
    out += [f"{role} | {row(group)}" for role, group in sorted(
        by.items(), key=lambda kv: -(best(kv[1]) if best(kv[1]) is not None else float("-inf")))]
    return out


def report(db_path: Path, ws_dir: Path, ws: str, gid: str) -> str:
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    q = lambda sql, *a: [dict(r) for r in db.execute(sql, a).fetchall()]
    goal = q("SELECT * FROM goals WHERE ws=? AND id=?", ws, gid)
    if not goal:
        return f"No goal {ws}/{gid}."
    g = goal[0]
    sessions = q("SELECT * FROM sessions WHERE ws=? AND goal=?", ws, gid)
    sids = [s["id"] for s in sessions]
    marks = ",".join("?" * len(sids)) or "''"
    turns = q(f"SELECT * FROM turns WHERE session IN ({marks})", *sids)
    jobs = q("SELECT * FROM jobs WHERE ws=? AND goal=?", ws, gid)
    inbox = q("SELECT kind, payload FROM inbox WHERE ws=? AND goal=?", ws, gid)
    kind_of = {s["id"]: s["kind"] for s in sessions}

    ended = [t for t in turns if t["started"] and t["ended"]]
    span = (max(t["ended"] for t in ended) - min(t["started"] for t in ended)) / 3600 if ended else 0
    # Hours in which some turn ran: a wait for a usage limit or for the human is not working time
    busy, until = 0.0, 0.0
    for t in sorted(ended, key=lambda t: t["started"]):
        busy += max(0.0, t["ended"] - max(t["started"], until)) / 3600
        until = max(until, t["ended"])
    lines = [f"Goal {ws}/{gid}: {g['status']}, {g['meta_turns']} meta turns, {g['worker_turns']} worker turns, "
             f"{span:.1f} h from first to last turn, {busy:.1f} h of them with a turn running."]

    # Tokens and context per kind of session
    lines += ["", "Sessions (tokens from Claude logs; cache read is the context re-read at every model call):",
              "kind | sessions | turns | failed | calls | cache read | cache write | output | context at turn "
              "start p50 | max | compactions (p50 before) | cold starts"]
    tools = {}
    by_sid = {s["id"]: claude_log(ws_dir / ".loop" / "sessions" / f"{s['id']}.raw.jsonl") for s in sessions}
    for kind in KINDS:
        group = [s for s in sessions if s["kind"] == kind]
        if not group:
            continue
        logs = [by_sid[s["id"]] for s in group]
        agg = {k: sum(x[k] for x in logs) for k in ("read", "write", "output", "calls", "tool_calls", "one_tool",
                                                     "cold", "compactions")}
        starts = [v for x in logs for v in x["starts"]]
        pre = [v for x in logs for v in x["pre"]]
        mine = [t for t in turns if kind_of[t["session"]] == kind]
        failed = sum(t["status"] == "failed" for t in mine)
        lines.append(f"{kind} | {len(group)} | {len(mine)} | {failed} | {agg['calls']} | {fmt(agg['read'])} | "
                     f"{fmt(agg['write'])} | {fmt(agg['output'])} | {fmt(median(starts))} | "
                     f"{fmt(max((x['max_ctx'] for x in logs), default=0))} | {agg['compactions']}"
                     f"{f' ({fmt(median(pre))})' if pre else ''} | {agg['cold']}")
        tools[kind] = agg
    meta = [s for s in sessions if s["kind"] == "meta-work"]
    if len(meta) > 1:
        lines.append(f"Meta-work rotations: {len(meta) - 1} (sessions {', '.join(s['id'] for s in meta)}).")
    calls = ", ".join(f"{k} {a['tool_calls']} ({a['one_tool'] / max(a['calls'], 1):.0%} of calls with one tool)"
                      for k, a in tools.items() if a["calls"])
    if calls:
        lines.append(f"Tool calls: {calls}.")
    lines += score_lines(q("SELECT * FROM scores WHERE ws=? AND goal=? ORDER BY id", ws, gid), by_sid, busy)

    # Usage limits and failures
    texts = [json.loads(i["payload"]).get("text", "") for i in inbox if i["kind"] == "system"]
    limited = sum(1 for t in turns if t["status"] == "failed" and re.search(r"usage limit|hit your .*limit",
                                                                            t["final"] or "", re.I))
    reasons = Counter(re.sub(r"\d+", "#", (t["final"] or "").strip().splitlines()[0][:60]) if t["final"] else "?"
                      for t in turns if t["status"] == "failed")
    lines += ["", f"Usage limits: {limited} turns refused; {sum('was not resumed' in t for t in texts)} times "
                  f"a session was not resumed and the meta-work had to pass its work on."]
    if reasons:
        lines.append("Failed turns: " + "; ".join(f"{n}× {r}" for r, n in reasons.most_common(4)) + ".")

    # Jobs by what they run
    done = [j for j in jobs if j["started"] and j["ended"]]
    if done:
        by: dict[str, list] = defaultdict(list)
        for j in done:
            by[family(j["cmd"] or "")].append(j)
        hours = sum(j["ended"] - j["started"] for j in done) / 3600
        bad = sum(1 for j in done if j["status"] != "done" or j["rc"] not in (0, None))
        lines += ["", f"Jobs: {len(done)}, {bad} failed or stopped, {hours:.1f} h in total. By time:",
                  "runs | n | failed | total h | p50 min"]
        for name, group in sorted(by.items(), key=lambda kv: -sum(j["ended"] - j["started"] for j in kv[1]))[:8]:
            mins = [(j["ended"] - j["started"]) / 60 for j in group]
            fails = sum(1 for j in group if j["status"] != "done" or j["rc"] not in (0, None))
            lines.append(f"{name} | {len(group)} | {fails} | {sum(mins) / 60:.1f} | {median(mins):.1f}")

    # The human stepping in
    notes = Counter(r["author"] for r in q("SELECT author FROM notes WHERE ws=? AND goal=? AND status IN "
                                            "('queued', 'delivered')", ws, gid))
    edits = sum(1 for i in inbox if i["kind"] == "file_changed")
    resumes = sum("The human resumed the goal" in t for t in texts)
    lines += ["", f"Human: {sum(notes.values())} notes ({', '.join(f'{k} {v}' for k, v in notes.items()) or 'none'}), "
                  f"{edits} edits of spec, goal or config, {resumes} resumes."]
    return "\n".join(lines)
