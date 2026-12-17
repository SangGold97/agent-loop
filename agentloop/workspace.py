"""Workspace and goal files: creation from templates, actor-tagged commits, protection."""
from __future__ import annotations

import hashlib
import json
import re
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

import yaml

from . import gitops
from .config import GOAL_KEYS, PYTHON, TEMPLATES, workspace_config, workspaces_dir
from .guard import PROTECTED_RE

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
HUMAN_FILES = {"spec.md", "goal.md", "goal.yaml"}
GOAL_FILES = ("spec.md", "goal.md", "plan.md", "notes.md", "report.md", "goal.yaml")
_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)

PRE_COMMIT = """#!/bin/sh
# agent-loop: agents (LOOP_ROLE set) may not commit to protected branches
if [ -n "$LOOP_ROLE" ]; then
  branch=$(git symbolic-ref --short HEAD 2>/dev/null)
  case " {protected} " in *" $branch "*) echo "agent-loop: agents cannot commit to '$branch'" >&2; exit 1;; esac
fi
[ -x "$0.orig" ] && exec "$0.orig" "$@"
exit 0
"""
PRE_PUSH = """#!/bin/sh
# agent-loop: agents never push; the platform pushes a goal's branch when the human asks
if [ -n "$LOOP_ROLE" ]; then echo "agent-loop: agents cannot push" >&2; exit 1; fi
[ -x "$0.orig" ] && exec "$0.orig" "$@"
exit 0
"""


def ws_path(name: str) -> Path:
    if not NAME_RE.match(name or ""):
        raise ValueError(f"invalid workspace name: {name!r}")
    return workspaces_dir() / name


def list_workspaces() -> list[str]:
    root = workspaces_dir()
    return sorted(p.name for p in root.iterdir() if (p / "loop.yaml").exists()) if root.exists() else []


def goal_dir(ws: Path, gid: str) -> Path:
    if not NAME_RE.match(gid) and not re.match(r"^\d{4}-\d{2}-\d{2}-[a-z0-9-]+$", gid):
        raise ValueError(f"invalid goal id: {gid!r}")
    return ws / "goals" / gid


def list_goals(ws: Path) -> list[str]:
    """Goal ids, newest first by goal.yaml `created` (ids carry no date)."""
    root = ws / "goals"
    dirs = [p for p in root.iterdir() if (p / "goal.yaml").exists()] if root.exists() else []
    created = {p.name: str((yaml.safe_load((p / "goal.yaml").read_text()) or {}).get("created", "")) for p in dirs}
    return sorted(created, key=lambda g: (created[g], g), reverse=True)


def commit(ws: Path, actor: str, message: str, protected: bool = True) -> bool:
    """Stage everything and commit as `actor`; no-op on a clean tree.

    protected=False leaves human-owned files unstaged: a commit made for one agent must not seal another
    agent's pending edit to them, which `enforce_protected` reverts when that agent's turn ends."""
    with _locks[str(ws)]:
        gitops.git(ws, "add", "-A")
        if not protected:
            held = [f for f in gitops.git(ws, "diff", "--cached", "--name-only").splitlines() if PROTECTED_RE.match(f)]
            if held:
                gitops.git(ws, "reset", "-q", "--", *held)
        if not gitops.git(ws, "diff", "--cached", "--name-only"):
            return False
        gitops.git(ws, "-c", f"user.name={actor}", "-c", f"user.email={re.sub(r'[^a-z0-9.-]', '', actor)}@agentloop",
                   "commit", "-q", "--no-verify", "-m", message)
        return True


def commit_external(ws: Path, protected: bool = True) -> bool:
    """Commit edits made outside the UI as the human's; protected=False while agents run (see `commit`)."""
    return commit(ws, "human", "human: edits made outside the UI", protected=protected)


def enforce_protected(ws: Path) -> list[str]:
    """Revert agent changes to human-owned files. Returns the reverted paths.

    The changed copy is kept under .loop/reverted/<ts>/ in case the human edited it mid-turn."""
    reverted, backup = [], ws / ".loop" / "reverted" / time.strftime("%Y%m%d-%H%M%S")
    with _locks[str(ws)]:
        for line in gitops.git(ws, "status", "--porcelain", "--untracked-files=all").splitlines():
            # Split on whitespace, not fixed columns: git() strips the output, so the first line may have lost
            # the leading space of its status code (" M path" -> "M path")
            code, path = line.split(maxsplit=1)
            path = path.strip('"')
            if not PROTECTED_RE.match(path):
                continue
            if (ws / path).is_file():
                (backup / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ws / path, backup / path)
            if code == "??":
                (ws / path).unlink(missing_ok=True)
            else:
                gitops.git(ws, "checkout", "HEAD", "--", path, check=False)
            reverted.append(path)
    return reverted


def install_git_hooks(repo: Path, protected: list[str]) -> None:
    hooks = Path(gitops.git(repo, "rev-parse", "--git-path", "hooks"))
    hooks = hooks if hooks.is_absolute() else repo / hooks
    hooks.mkdir(parents=True, exist_ok=True)
    for name, body in (("pre-commit", PRE_COMMIT.replace("{protected}", " ".join(protected))),
                       ("pre-push", PRE_PUSH)):
        hook = hooks / name
        if hook.exists() and "agent-loop" not in hook.read_text(errors="ignore"):
            hook.rename(hook.with_name(name + ".orig"))
        hook.write_text(body)
        hook.chmod(0o755)


def ensure_venv(ws: Path, with_pip: bool = True) -> Path:
    """The workspace's shared virtualenv, which every session of the workspace runs in; created once.

    It is built from the python3 the agents would otherwise find, never from the platform's own venv."""
    venv = ws / ".venv"
    if not (venv / "bin" / "python").exists():
        own = str(Path(PYTHON).parent)
        path = os.pathsep.join(d for d in os.environ.get("PATH", "").split(os.pathsep) if d != own)
        base = shutil.which("python3", path=path) or sys._base_executable
        subprocess.run([base, "-m", "venv", *([] if with_pip else ["--without-pip"]), str(venv)],
                       check=True, capture_output=True)
    ignore = ws / ".gitignore"
    if ignore.exists() and ".venv/" not in ignore.read_text().split():
        ignore.write_text(ignore.read_text().rstrip("\n") + "\n.venv/\n")
    return venv


def create_workspace(name: str, repo: str | None = None, base_branch: str | None = None) -> Path:
    """Copy the template, set up the project repo (clone or empty) and init the workspace git."""
    ws = ws_path(name)
    if ws.exists():
        raise ValueError(f"workspace {name!r} already exists")
    shutil.copytree(TEMPLATES / "workspace", ws, symlinks=True)
    for layer in ("meta", "worker"):
        hooks = ws / layer / "hooks.json"
        hooks.write_text(hooks.read_text().replace("{{PY}}", PYTHON))
    for sub in ("goals", "wt", "data", ".loop"):
        (ws / sub).mkdir(exist_ok=True)
    try:
        if repo:
            gitops.git(ws, "clone", "-q", repo, "repo")
            if base_branch:
                gitops.git(ws / "repo", "checkout", "-q", base_branch)
        else:
            (ws / "repo").mkdir()
            gitops.git(ws / "repo", "init", "-q", "-b", "main")
            (ws / "repo" / "README.md").write_text(f"# {name}\n")
            gitops.git(ws / "repo", "add", "-A")
            gitops.git(ws / "repo", *gitops.BOT, "commit", "-q", "-m", "init")
        base = gitops.current_branch(ws / "repo")
        install_git_hooks(ws / "repo", sorted({"main", "master", base}))
        sync_harness(ws)
        ensure_venv(ws)
        gitops.git(ws, "init", "-q", "-b", "main")
        commit(ws, "control-plane", f"control-plane: create workspace {name}")
    except Exception:
        shutil.rmtree(ws, ignore_errors=True)
        raise
    return ws


def create_goal(ws: Path, title: str, spec: str, goal_text: str, config: dict | None = None) -> str:
    title = (title or "").strip()
    if not title:
        raise ValueError("goal title is required")
    # The id names the goal's dir, its branches loop/<gid>/*, tags exp/<gid>/* and its integration worktree
    # wt/<gid>/, so it must be new to all of them; wt/w-<hex> is a worker's worktree
    gid = gitops.slug(title, 40)
    if re.fullmatch(r"w-[0-9a-f]{6}", gid):
        raise ValueError(f"the title gives the goal id '{gid}', which is reserved for workers; choose another title")
    if (ws / "goals" / gid).exists() or gitops.goal_refs(ws, gid):
        raise ValueError(f"a goal '{gid}' already exists in this workspace (its folder, branches or tags); "
                         "choose another title")
    gdir = ws / "goals" / gid
    shutil.copytree(TEMPLATES / "goal", gdir)
    (gdir / "runs").mkdir()
    (gdir / "spec.md").write_text(spec.strip() + "\n" if spec.strip() else fallback_spec(ws, gid))
    (gdir / "goal.md").write_text(goal_text.strip() + "\n" if goal_text.strip() else (gdir / "goal.md").read_text())
    defaults = workspace_config(ws)["defaults"]
    doc = {"title": title, "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    for key in GOAL_KEYS:
        doc[key] = (config or {}).get(key, defaults[key])
    (gdir / "goal.yaml").write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True))
    commit(ws, "control-plane", f"control-plane: new goal {gid}")
    return gid


REUSED_SPEC = "> Reused from goal `{gid}`: no spec was given for this goal.\n\n"


def delete_goal_dir(ws: Path, gid: str) -> None:
    """Delete goals/<gid> and commit only that as the human.

    Both happen under the workspace lock: a turn ending in between would otherwise restore the goal's
    human-owned files through `enforce_protected`."""
    rel = f"goals/{gid}"
    with _locks[str(ws)]:
        shutil.rmtree(goal_dir(ws, gid))
        gitops.git(ws, "add", "-A", "--", rel, check=False)
        if gitops.git(ws, "diff", "--cached", "--name-only", "--", rel):
            gitops.git(ws, "-c", "user.name=human", "-c", "user.email=human@agentloop", "commit", "-q", "--no-verify",
                       "-m", f"human: deleted goal {gid}", "--", rel)


def fallback_spec(ws: Path, new_gid: str) -> str:
    """Spec for a goal created without one: the latest real spec of this workspace, else the template
    (which tells the meta-work to explore the repo and infer the context from goal.md)."""
    blank = (TEMPLATES / "goal" / "spec.md").read_text()
    # Newest goal first (created time, then when its spec was written); skip goals without a spec of their own
    goals = []
    for g in list_goals(ws):
        spec_path = ws / "goals" / g / "spec.md"
        if g != new_gid and spec_path.exists():
            created = str((yaml.safe_load((ws / "goals" / g / "goal.yaml").read_text()) or {}).get("created", ""))
            goals.append((created, spec_path.stat().st_mtime_ns, g))
    for *_, gid in sorted(goals, reverse=True):
        text = (ws / "goals" / gid / "spec.md").read_text()
        text = re.sub(r"^> Reused from goal `[^`]+`.*\n\n", "", text)
        if text.strip() and text != blank:
            return REUSED_SPEC.format(gid=gid) + text
    return blank


def read_goal_files(ws: Path, gid: str) -> dict:
    gdir = goal_dir(ws, gid)
    return {n: (gdir / n).read_text() if (gdir / n).exists() else "" for n in GOAL_FILES}


def human_write(ws: Path, rel: str, text: str) -> str:
    """Write a human-owned file and commit it. Returns the diff, empty when nothing changed."""
    target = (ws / rel).resolve()
    if not target.is_relative_to(ws.resolve()):
        raise ValueError("path escapes the workspace")
    name = target.name
    if rel != "loop.yaml" and not (name in HUMAN_FILES and target.parent.parent.name == "goals"):
        raise ValueError(f"{rel} is not a human-editable file")
    if name.endswith(".yaml"):
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError("YAML must be a mapping")
    target.write_text(text if text.endswith("\n") else text + "\n")
    with _locks[str(ws)]:
        change = gitops.git(ws, "diff", "--", rel)
    commit(ws, "human", f"human: edit {rel}")
    return change


# The mailbox hook (mid-turn delivery for CLIs without live input) starts Python only while the session's mailbox
# flag exists, so it costs nothing when no message waits and does nothing outside agent-loop sessions
MAILBOX_SH = f'[ -z "$LOOP_MAILBOX" ] || [ ! -e "$LOOP_MAILBOX" ] || exec "{PYTHON}" -m agentloop.mailbox'
PURSUE_SH = f'[ -z "$LOOP_PURSUE" ] || exec "{PYTHON}" -m agentloop.pursue'


def codex_hooks(ws: Path, layer: str) -> dict:
    """The layer's hooks.json, plus the mailbox hook after each tool call."""
    doc = json.loads((ws / layer / "hooks.json").read_text())
    hook = {"type": "command", "command": f"sh -c '{MAILBOX_SH}'", "timeout": 30}
    doc.setdefault("hooks", {}).setdefault("PostToolUse", []).append({"matcher": "Bash|apply_patch", "hooks": [hook]})
    return doc


def codex_home(ws: Path, layer: str) -> Path:
    """Materialize a CODEX_HOME for a layer: shared auth, the layer's hooks with the mailbox hook, and worker
    instructions."""
    home = ws / ".loop" / "codex" / layer
    home.mkdir(parents=True, exist_ok=True)
    user_auth = Path.home() / ".codex" / "auth.json"
    auth = home / "auth.json"
    # Codex may replace the symlink with a refreshed token file: copy it back before relinking
    if auth.exists() and not auth.is_symlink():
        if not user_auth.exists() or auth.stat().st_mtime > user_auth.stat().st_mtime:
            shutil.copy2(auth, user_auth)
        auth.unlink()
    links = {"auth.json": user_auth}
    if layer == "worker":
        links["AGENTS.md"] = ws / "worker" / "AGENTS.md"
        # A real skills dir with one link per harness skill: Codex writes its own .system skills
        # here, and they must not leak into the shared harness
        skills = home / "skills"
        if skills.is_symlink():
            skills.unlink()
        skills.mkdir(exist_ok=True)
        wanted = {d.name: d for d in (ws / "worker" / "skills").iterdir() if not d.name.startswith(".")}
        for old in skills.iterdir():
            if old.is_symlink() and old.name not in wanted:
                old.unlink()
        links.update({f"skills/{name}": src for name, src in wanted.items()})
    for name, src in links.items():
        dst = home / name
        if dst.is_symlink() and dst.resolve() == src.resolve():
            continue
        if dst.is_symlink() or dst.exists():
            dst.unlink()
        dst.symlink_to(src)
    hooks = home / "hooks.json"
    if hooks.is_symlink():  # a link to the layer's hooks.json before the mailbox hook joined it
        hooks.unlink()
    text = json.dumps(codex_hooks(ws, layer), indent=2) + "\n"
    if not hooks.exists() or hooks.read_text() != text:
        hooks.write_text(text)
    custom = ws / layer / "codex.toml"
    config = custom.read_text() if custom.exists() else ""
    cfg_path = home / "config.toml"
    if not cfg_path.exists() or cfg_path.read_text() != config:
        cfg_path.write_text(config)
    return home


# agy has no per-session settings, so the guard reaches its sessions through a plugin in the user's agy config. Its
# hook does nothing outside agent-loop sessions (no LOOP_ROLE): the human's own agy runs as before
AGY_PLUGIN = Path.home() / ".gemini" / "config" / "plugins" / "agentloop"
# agy names its file tools by toolset: write_file and edit_file (argument Path) on the Gemini 4 models
AGY_GUARDED = ("run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content|"
               "sed_file|notebook_edit")


def agy_plugin() -> Path:
    """Write the plugin agy sessions load, with the guard and the mailbox hook (rewritten only when it changes,
    e.g. on another venv path)."""
    hook = {"type": "command", "command": f'[ -z "$LOOP_ROLE" ] || exec "{PYTHON}" -m agentloop.guard', "timeout": 30}
    mail = {"type": "command", "command": MAILBOX_SH, "timeout": 30}
    docs = {"plugin.json": {"name": "agentloop", "description": "agent-loop guard, inactive outside its sessions"},
            "hooks.json": {"agentloop-guard": {"PreToolUse": [{"matcher": AGY_GUARDED, "hooks": [hook]}]},
                           "agentloop-mailbox": {"PreInvocation": [mail]}}}
    AGY_PLUGIN.mkdir(parents=True, exist_ok=True)
    for name, doc in docs.items():
        text = json.dumps(doc, indent=2) + "\n"
        if not (AGY_PLUGIN / name).exists() or (AGY_PLUGIN / name).read_text() != text:
            (AGY_PLUGIN / name).write_text(text)
    return AGY_PLUGIN


def agy_worker_text(ws: Path) -> str:
    """Worker instructions for agy, which loads no instructions or skills from outside the worktree:
    worker/AGENTS.md plus an index of the worker skills, read on demand like agy's own."""
    text = (ws / "worker" / "AGENTS.md").read_text().strip()
    index = []
    for path in sorted((ws / "worker" / "skills").glob("*/SKILL.md")):
        m = re.match(r"---\n(.*?)\n---", path.read_text(), re.S)
        meta = yaml.safe_load(m.group(1)) if m else None
        about = meta.get("description", "") if isinstance(meta, dict) else ""
        index.append(f"- {path.parent.name}: {' '.join(str(about).split())} ({path})")
    if index:
        text += "\n\n## Skills\n\nRead a skill's SKILL.md before work its description fits:\n" + "\n".join(index)
    return text


# Instruction files Claude Code loads from every directory above its cwd
CLAUDE_MEMORY_NAMES = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".claude/CLAUDE.md", ".claude/AGENTS.md")


def claude_settings_doc(ws: Path, layer: str) -> dict:
    """The layer's hooks.json, claudeMdExcludes for every directory above the agent's own cwd, the MCP allowlist,
    no auto memory and, for the meta layer, the pursue Stop hook.

    Claude Code walks up to / for CLAUDE.md/AGENTS.md, and workspaces usually live inside the platform repo,
    so without this an agent would read the platform's developer docs. Only meta/ and the worktree count:
    the workspace root, wt/ and all their parents are excluded. Each resumed turn re-adds every connected MCP
    server's instructions to the conversation, so only loop.yaml's mcp_servers connect. Auto memory is kept per
    git repo, which every worktree of repo/ shares: it would hand each new worker its predecessors' unreviewed
    verdicts, outside the workspace's own memory/."""
    doc = json.loads((ws / layer / "hooks.json").read_text())
    dirs = {ws / "wt"} if layer == "worker" else set()
    for base in {ws.absolute(), ws.resolve()}:
        dirs |= {base, *base.parents}
    doc["claudeMdExcludes"] = sorted(str(d / name) for d in dirs for name in CLAUDE_MEMORY_NAMES)
    doc["allowedMcpServers"] = [{"serverUrl": url} for url in workspace_config(ws)["mcp_servers"] or []]
    doc["autoMemoryEnabled"] = False
    if layer == "meta":  # pursue: starts Python only in a meta-work turn that has it on ($LOOP_PURSUE)
        hook = {"type": "command", "command": f"sh -c '{PURSUE_SH}'", "timeout": 30}
        doc.setdefault("hooks", {}).setdefault("Stop", []).append({"hooks": [hook]})
    return doc


def claude_settings(ws: Path, layer: str) -> Path:
    """Write the settings a Claude session of this layer gets via --settings; rebuilt per turn from hooks.json."""
    path = ws / ".loop" / "claude" / f"{layer}-settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(claude_settings_doc(ws, layer), indent=2) + "\n")
    return path


HARNESS_ROOTS = ("meta", "worker")
SKIP_DIRS = {"tmp", ".git", "__pycache__", ".system"}


def harness_files(ws: Path) -> list[str]:
    """Editable harness files (symlinked skill folders are listed once, at their real location)."""
    out = ["PLATFORM.md"]
    for root in HARNESS_ROOTS:
        for path in sorted((ws / root).rglob("*")):
            rel = path.relative_to(ws)
            if any(part in SKIP_DIRS for part in rel.parts) or any(p.is_symlink() for p in
                                                                      [ws / Path(*rel.parts[:i + 1]) for i in range(len(rel.parts))]):
                continue
            if path.is_file() and path.stat().st_size < 256_000 and path.name != ".gitkeep":
                out.append(rel.as_posix())
    return out


def harness_write(ws: Path, rel: str, text: str) -> None:
    """Create or update a harness file as the human (hooks.json must stay valid JSON)."""
    target = (ws / rel).resolve()
    top = Path(rel).parts[0] if Path(rel).parts else ""
    inside = target == (ws / "PLATFORM.md").resolve() or (
        top in HARNESS_ROOTS and target.is_relative_to((ws / top).resolve()))
    if not inside or ".." in Path(rel).parts:
        raise ValueError("only files under meta/, worker/ or PLATFORM.md are harness files")
    if any(part in SKIP_DIRS for part in Path(rel).parts):
        raise ValueError(f"{rel} is not a harness file")
    if target.name.endswith(".json"):
        json.loads(text)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text if text.endswith("\n") else text + "\n")
    commit(ws, "human", f"human: harness {rel}")


TEMPLATE_STATE = Path(".loop") / "template.json"


def _template_files() -> dict[str, str]:
    """Template-managed harness files, rendered as a new workspace would get them."""
    root, out = TEMPLATES / "workspace", {}
    for path in [root / "PLATFORM.md", *sorted(p for r in HARNESS_ROOTS for p in (root / r).rglob("*"))]:
        if path.is_file() and not any(p.is_symlink() for p in [path, *path.parents]):
            text = path.read_text()
            out[path.relative_to(root).as_posix()] = text.replace("{{PY}}", PYTHON) \
                if path.name == "hooks.json" else text
    return out


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def sync_harness(ws: Path) -> dict[str, list[str]]:
    """Bring template-managed harness files up to date without clobbering human edits.

    .loop/template.json records the template hash each file was last synced to. A file still at that
    hash (or missing and never synced) takes the new template; a file the human changed is kept."""
    state_path = ws / TEMPLATE_STATE
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    report = {"updated": [], "kept": []}
    for rel, text in _template_files().items():
        target, new = ws / rel, _sha(text)
        cur = _sha(target.read_text()) if target.is_file() else None
        if cur == new:
            state[rel] = new
        elif cur == state.get(rel) or (cur is None and rel not in state):
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            state[rel] = new
            report["updated"].append(rel)
        elif cur is not None and state.get(rel) != new:
            report["kept"].append(rel)
    state_path.parent.mkdir(exist_ok=True)
    state_path.write_text(json.dumps(state, indent=1, sort_keys=True))
    return report
