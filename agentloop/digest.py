"""Text the platform hands the meta-work: worker digests, the turn envelope, the budget line, plan checklists."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path


def trim_words(text: str, limit: int) -> tuple[str, bool]:
    text = text.strip()
    # Words at even indexes, the original whitespace between them at odd ones (keeps line breaks)
    parts = re.split(r"(\s+)", text) if text else []
    words = (len(parts) + 1) // 2
    if words <= limit:
        return text, False
    # Keep the tail too: final reports usually end with the most decision-relevant lines
    head, tail = int(limit * 0.6), int(limit * 0.4)
    return "".join(parts[:2 * head - 1]) + "\n[…]\n" + "".join(parts[2 * (words - tail):]), True


def fmt_tokens(n: int | None) -> str:
    if not n:
        return "0"
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1e3:.0f}k"


def worker_digest(sess: dict, n: int, res) -> str:
    """A finished worker turn as the meta-work receives it: which worker and turn, then the reply as is."""
    status = "stopped" if res.stopped else ("failed: " + res.error if res.error else "ok")
    return f"[Worker {sess['id']} · role {sess['role']} · turn {n}] {status}\n{res.final or '(no final message)'}"


def budget_line(b: dict) -> str:
    def lim(v):
        return "∞" if v in (None, 0) else v
    return (f"[Budget] running workers {b['running_workers']}/{lim(b['max_concurrent_workers'])} · "
            f"worker turns {b['worker_turns']}/{lim(b['max_worker_turns'])} · "
            f"meta turns {b['meta_turns']}/{lim(b['max_meta_turns'])} · active {b['hours']:.1f} h")


BRIEF_FILES = ("spec.md", "goal.md")  # a human edit of one quotes spec and goal again; a config edit does not


def envelope(items: list[dict], brief: str | None = None) -> str:
    """One meta-work turn's prompt from its events. `brief` (spec and goal quoted) joins once when an event asks
    for it (a restart, a human edit of BRIEF_FILES) and no kickoff or handoff already carries it."""
    parts, quote = [], False
    for it in items:
        p = json.loads(it["payload"])
        kind = it["kind"]
        if p.get("until") and p["until"] < time.time():
            continue
        if kind in ("kickoff", "handoff", "system", "budget", "worker_done", "advice", "checkin"):
            parts.append(p["text"])
        elif kind == "note":
            parts.append(f"[Human note #{p['id']}] {p['text']}")
        elif kind == "file_changed":
            parts.append(f"[{p['name']} changed by the human]")
        quote = quote or p.get("brief") or (kind == "file_changed" and p["name"] in BRIEF_FILES)
    if brief and quote and not any(it["kind"] in ("kickoff", "handoff") for it in items):
        parts.append(brief)
    return "\n\n".join(parts) or "[System] No new events."


def verify_commands(goal: str) -> list[str]:
    """`verify:` lines in goal.md: `- verify: \\`make test\\`` -> make test."""
    cmds = []
    for line in goal.splitlines():
        m = re.match(r"^\s*(?:[-*]\s*)?verify:\s*(.+?)\s*$", line, re.I)
        if m:
            cmd = m.group(1)
            code = re.match(r"^`([^`]+)`", cmd)
            cmds.append(code.group(1) if code else cmd)
    return cmds


def score_command(plan: str) -> str | None:
    """The score command the meta-work names in plan.md: the first line `- score: \\`cmd\\``. The backticks
    are required, so that a line of prose about the score is never run."""
    m = re.search(r"^\s*(?:[-*]\s*)?score:\s*`([^`]+)`", plan, re.I | re.M)
    return m.group(1).strip() if m else None


def own_line(plan: str) -> str | None:
    """The question the meta-work works on first-hand: the first line `- own: <question>` of plan.md."""
    m = re.search(r"^\s*[-*]\s*own:\s*(.+?)\s*$", plan, re.I | re.M)
    return m.group(1) if m else None


def score_result(out: str) -> dict:
    """What a score command printed: its last output line that is a JSON object with a number `score`
    (`valid`, default true, `summary` and `digest`, which names what was built, are optional)."""
    for line in reversed(out.strip().splitlines()):
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("score"), (int, float)):
            return data
    return {"error": out.strip()[-600:] or "no output"}


def score_line(row: dict, same: dict | None = None) -> str:
    """One scored turn in a line of text: its score, or why it has none, and what the command said."""
    res = json.loads(row["result"] or "{}")
    said = str(res.get("summary") or res.get("error") or "").strip()[:400]
    if row["score"] is None:
        head = "could not be scored"
    else:
        head = f"score {row['score']:g}" + ("" if row["valid"] else " (not valid)")
    if same:
        head += f", the same as {same['session']} turn {same['turn']}"
    return f"{head}: {said}" if said else head


def checklist(plan: str) -> tuple[int, int]:
    done = len(re.findall(r"^\s*[-*] \[[xX]\]", plan, re.M))
    todo = len(re.findall(r"^\s*[-*] \[ \]", plan, re.M))
    return done, done + todo


def write_text(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return str(path)
