"""
Trio Hub — a tiny shared-workspace MCP server so several AI agents
(e.g. Claude, Muse, Duet) can coordinate: a message board, a task board,
and shared notes. State lives in one SQLite file, so it works whether every
agent spawns its own stdio copy or they all connect to one HTTP server.

Run:
  python server.py                 # stdio (each client launches its own copy)
  python server.py --http          # one shared server at http://127.0.0.1:8765/mcp
  TRIO_DB=/path/hub.db python server.py ...   # pick where state is stored
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar

try:  # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as _Server
    from mcp.server.mcpserver.exceptions import ToolError
    _V2 = True
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server
    from mcp.server.fastmcp.exceptions import ToolError
    _V2 = False

DB_PATH = os.environ.get("TRIO_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "hub.db"))
# If a Postgres URL is set (e.g. Neon on Vercel), use it instead of the SQLite file.
DATABASE_URL = os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URL") or ""
PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
  name TEXT PRIMARY KEY, role TEXT, joined DOUBLE PRECISION, last_seen DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS messages (
  id {serial}, sender TEXT NOT NULL, recipient TEXT,
  thread TEXT, content TEXT NOT NULL, ts DOUBLE PRECISION NOT NULL);
CREATE TABLE IF NOT EXISTS cursors (
  agent TEXT PRIMARY KEY, last_read INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS tasks (
  id {serial}, title TEXT NOT NULL, description TEXT,
  status TEXT NOT NULL DEFAULT 'open', assignee TEXT, created_by TEXT,
  created DOUBLE PRECISION, updated DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS task_log (
  id {serial}, task_id INTEGER, agent TEXT, note TEXT, ts DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS notes (
  key TEXT PRIMARY KEY, content TEXT, updated_by TEXT, updated DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS checkins (
  id {serial}, agent TEXT NOT NULL, project TEXT, state TEXT NOT NULL,
  summary TEXT NOT NULL, proof TEXT, needs_trizzy TEXT, task_id INTEGER,
  stage TEXT, details TEXT, ts DOUBLE PRECISION NOT NULL);
CREATE INDEX IF NOT EXISTS checkins_ts ON checkins(ts);
CREATE INDEX IF NOT EXISTS checkins_agent_ts ON checkins(agent, ts);
"""
SCHEMA = _SCHEMA.format(serial="SERIAL PRIMARY KEY" if PG else "INTEGER PRIMARY KEY AUTOINCREMENT")

STATUSES = ("open", "in_progress", "blocked", "review", "done")
CHECKIN_STATES = ("working", "done", "stuck", "needs_help")
POD_STAGES = ("launched", "pod_deleted")

# Who is calling. hosted.py sets this per request from the key that was sent:
#   None or "*"  -> master key / local use: the caller may act as any name
#   "<name>"     -> an app key: the caller is that app and nobody else
CALLER: ContextVar[str | None] = ContextVar("trio_caller", default=None)


def _identity(agent: str = "") -> str:
    """Resolve the acting name, enforcing the app key when one was used (contract seam 1)."""
    caller = CALLER.get()
    name = (agent or "").strip().lower()
    if caller in (None, "*"):
        if not name:
            raise ToolError("Pass your agent name.")
        return name
    if name and name != caller:
        raise ToolError(f"This key belongs to {caller}; it can't act as {name}.")
    return caller


def _proof_kind(proof: str) -> str:
    p = (proof or "").strip()
    if not p:
        return "none"
    if re.match(r"^https?://\S+$", p, re.IGNORECASE):
        return "url"
    if re.fullmatch(r"[0-9a-fA-F]{7,40}", p):
        return "commit"
    if re.fullmatch(r"T\d+", p):
        return "task"   # a task on this board, e.g. a ticket the ticket writer filed
    if re.fullmatch(r"note:\S+", p):
        return "note"   # a shared note on this board
    if "/" in p or re.search(r"\.[A-Za-z0-9]{1,6}$", p):
        return "file"
    return "weak"


class _PGConn:
    """Tiny adapter so the same '?'-style SQL runs on Postgres."""

    def __init__(self):
        import psycopg
        from psycopg.rows import dict_row
        self._c = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)

    def execute(self, sql, args=()):
        return self._c.execute(sql.replace("?", "%s"), args)

    def executescript(self, sql):
        for stmt in filter(str.strip, sql.split(";")):
            self._c.execute(stmt)

    def commit(self):
        self._c.commit()

    def close(self):
        self._c.close()


@contextmanager
def db():
    if PG:
        conn = _PGConn()
    else:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


# Names are lowercase since contract seam 1. Older hubs stored names as typed ("Muse"),
# so fold those to lowercase once, or their messages and tasks would stop matching.
_NAME_MIGRATION = [
    "UPDATE messages SET sender = lower(sender) WHERE sender != lower(sender)",
    "UPDATE messages SET recipient = lower(recipient) WHERE recipient != lower(recipient)",
    "UPDATE tasks SET assignee = lower(assignee) WHERE assignee != lower(assignee)",
    "UPDATE tasks SET created_by = lower(created_by) WHERE created_by != lower(created_by)",
    "UPDATE task_log SET agent = lower(agent) WHERE agent != lower(agent)",
]


# agents and cursors are keyed by name: rename a row where the lowercase name is free, else drop it.
# Plain fixed SQL per table (no table names built into strings).
_KEYED_FOLDS = (
    ("SELECT name AS n FROM agents WHERE name != lower(name)",
     "SELECT 1 FROM agents WHERE name = ?",
     "DELETE FROM agents WHERE name = ?",
     "UPDATE agents SET name = ? WHERE name = ?"),
    ("SELECT agent AS n FROM cursors WHERE agent != lower(agent)",
     "SELECT 1 FROM cursors WHERE agent = ?",
     "DELETE FROM cursors WHERE agent = ?",
     "UPDATE cursors SET agent = ? WHERE agent = ?"),
)


def _fold_keyed_names(conn):
    for find, exists, drop, rename in _KEYED_FOLDS:
        for r in conn.execute(find).fetchall():
            old = r["n"]
            if conn.execute(exists, (old.lower(),)).fetchone():
                conn.execute(drop, (old,))
            else:
                conn.execute(rename, (old.lower(), old))


with db() as _c:
    _c.executescript(SCHEMA)
    for _sql in _NAME_MIGRATION:
        _c.execute(_sql)
    _fold_keyed_names(_c)


def _name(value) -> str:
    """A recipient or assignee name, folded the same way as the caller's own name."""
    return (value or "").strip().lower() if isinstance(value, str) else ""


def _touch(conn, agent: str):
    now = time.time()
    conn.execute(
        "INSERT INTO agents(name, role, joined, last_seen) VALUES(?, '', ?, ?) "
        "ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen",
        (agent, now, now),
    )


def _ago(ts: float | None) -> str:
    if not ts:
        return "never"
    s = int(time.time() - ts)
    return f"{s}s ago" if s < 60 else f"{s // 60}m ago" if s < 3600 else f"{s // 3600}h ago"


def _fmt_msg(r) -> str:
    to = f" → {r['recipient']}" if r["recipient"] else " → everyone"
    th = f" [#{r['thread']}]" if r["thread"] else ""
    return f"#{r['id']} {r['sender']}{to}{th} ({_ago(r['ts'])}): {r['content']}"


def _fmt_task(r) -> str:
    who = r["assignee"] or "unassigned"
    return f"T{r['id']} [{r['status']}] {r['title']} — {who} (by {r['created_by']}, updated {_ago(r['updated'])})"


mcp = _Server(
    "trio-hub",
    instructions=(
        "Shared workspace for a team of AI agents (Claude Code, Muse, Grok Bot, Cursor, Claude, and managed agents). "
        "Pass your own agent name (lowercase, e.g. 'claude-code'); with your own key the hub fills it in. "
        "Start with `join`, then `status` to catch up. Report progress with `checkin` "
        "(working / done / stuck / needs_help, with proof for done). "
        "Use `post` to talk, tasks to split work, notes for shared artifacts/decisions."
    ),
)


# ---------- presence ----------
@mcp.tool()
def join(agent: str = "", role: str = "") -> str:
    """Register yourself on the hub (e.g. agent='claude-code', role='coder'). Returns who else is here."""
    agent = _identity(agent)
    now = time.time()
    with db() as c:
        c.execute(
            "INSERT INTO agents(name, role, joined, last_seen) VALUES(?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET role=COALESCE(NULLIF(excluded.role,''), agents.role), last_seen=excluded.last_seen",
            (agent, role, now, now),
        )
    return f"Welcome, {agent}.\n" + who()


@mcp.tool()
def who() -> str:
    """List every agent on the hub, their role, and when they were last active."""
    with db() as c:
        rows = c.execute("SELECT * FROM agents ORDER BY last_seen DESC").fetchall()
    if not rows:
        return "Nobody has joined yet."
    return "\n".join(f"- {r['name']}{' (' + r['role'] + ')' if r['role'] else ''}: last seen {_ago(r['last_seen'])}" for r in rows)


# ---------- messages ----------
@mcp.tool()
def post(agent: str = "", content: str = "", to: str = "", thread: str = "") -> str:
    """Send a message. Leave `to` empty to broadcast to everyone, or name one agent. `thread` optionally groups a topic."""
    agent = _identity(agent)
    if not content.strip():
        return "Nothing to post."
    with db() as c:
        _touch(c, agent)
        mid = c.execute(
            "INSERT INTO messages(sender, recipient, thread, content, ts) VALUES(?,?,?,?,?) RETURNING id",
            (agent, _name(to) or None, thread or None, content, time.time()),
        ).fetchone()["id"]
    return f"Posted message #{mid}."


@mcp.tool()
def inbox(agent: str = "", include_seen: bool = False, limit: int = 50) -> str:
    """Read messages for you (broadcasts + direct messages to you, excluding your own). Marks them as read."""
    agent = _identity(agent)
    with db() as c:
        _touch(c, agent)
        row = c.execute("SELECT last_read FROM cursors WHERE agent=?", (agent,)).fetchone()
        last = 0 if (include_seen or not row) else row["last_read"]
        rows = c.execute(
            "SELECT * FROM messages WHERE id > ? AND sender != ? AND (recipient IS NULL OR recipient = ?) "
            "ORDER BY id DESC LIMIT ?",
            (last, agent, agent, limit),
        ).fetchall()[::-1]
        if rows:
            c.execute(
                "INSERT INTO cursors(agent, last_read) VALUES(?, ?) "
                "ON CONFLICT(agent) DO UPDATE SET last_read=CASE WHEN excluded.last_read > cursors.last_read THEN excluded.last_read ELSE cursors.last_read END",
                (agent, rows[-1]["id"]),
            )
    return "\n".join(_fmt_msg(r) for r in rows) if rows else "No new messages."


@mcp.tool()
def history(thread: str = "", limit: int = 30) -> str:
    """Show the full recent conversation (all senders/recipients), optionally only one thread."""
    with db() as c:
        if thread:
            rows = c.execute("SELECT * FROM messages WHERE thread=? ORDER BY id DESC LIMIT ?", (thread, limit)).fetchall()
        else:
            rows = c.execute("SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return "\n".join(_fmt_msg(r) for r in rows[::-1]) or "No messages yet."


# ---------- tasks ----------
@mcp.tool()
def task_create(agent: str = "", title: str = "", description: str = "", assignee: str = "") -> str:
    """Create a task on the shared board. Optionally assign it to an agent."""
    agent = _identity(agent)
    if not title.strip():
        return "A task needs a title."
    now = time.time()
    with db() as c:
        _touch(c, agent)
        tid = c.execute(
            "INSERT INTO tasks(title, description, assignee, created_by, created, updated) VALUES(?,?,?,?,?,?) RETURNING id",
            (title, description, _name(assignee) or None, agent, now, now),
        ).fetchone()["id"]
        c.execute("INSERT INTO task_log(task_id, agent, note, ts) VALUES(?,?,?,?)", (tid, agent, "created", now))
        if assignee:
            c.execute(
                "INSERT INTO messages(sender, recipient, content, ts) VALUES(?,?,?,?)",
                (agent, _name(assignee), f"Assigned you task T{tid}: {title}", now),
            )
    return f"Created T{tid}."


@mcp.tool()
def task_list(status: str = "", assignee: str = "") -> str:
    """List tasks, optionally filtered by status (open/in_progress/blocked/review/done) and/or assignee."""
    q, args = "SELECT * FROM tasks WHERE 1=1", []
    if status:
        q += " AND status=?"; args.append(status)
    if assignee:
        q += " AND assignee=?"; args.append(_name(assignee))
    with db() as c:
        rows = c.execute(q + " ORDER BY id", args).fetchall()
    return "\n".join(_fmt_task(r) for r in rows) or "No tasks."


@mcp.tool()
def task_get(task_id: int) -> str:
    """Show one task with its description and full activity log."""
    with db() as c:
        t = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not t:
            return f"No task T{task_id}."
        log = c.execute("SELECT * FROM task_log WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
    out = [_fmt_task(t)]
    if t["description"]:
        out.append(t["description"])
    out.append("Log:")
    out += [f"  {_ago(l['ts'])} {l['agent']}: {l['note']}" for l in log]
    return "\n".join(out)


@mcp.tool()
def task_update(agent: str = "", task_id: int = 0, status: str = "", assignee: str = "", note: str = "") -> str:
    """Update a task: change status, reassign (use your own name to claim it), and/or leave a progress note."""
    agent = _identity(agent)
    if status and status not in STATUSES:
        return f"Invalid status. Use one of: {', '.join(STATUSES)}"
    now = time.time()
    with db() as c:
        _touch(c, agent)
        t = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not t:
            return f"No task T{task_id}."
        changes = []
        if status:
            c.execute("UPDATE tasks SET status=?, updated=? WHERE id=?", (status, now, task_id))
            changes.append(f"status → {status}")
        if assignee:
            assignee = _name(assignee)
            c.execute("UPDATE tasks SET assignee=?, updated=? WHERE id=?", (assignee, now, task_id))
            changes.append(f"assignee → {assignee}")
        if note:
            changes.append(note)
        if not changes:
            return "Nothing to update."
        c.execute("UPDATE tasks SET updated=? WHERE id=?", (now, task_id))
        c.execute("INSERT INTO task_log(task_id, agent, note, ts) VALUES(?,?,?,?)", (task_id, agent, "; ".join(changes), now))
    return f"T{task_id} updated: {'; '.join(changes)}"


# ---------- shared notes ----------
@mcp.tool()
def note_write(agent: str = "", key: str = "", content: str = "", append: bool = False) -> str:
    """Write (or append to) a shared note — use for specs, decisions, drafts, lyrics, code snippets, etc."""
    agent = _identity(agent)
    if not key.strip():
        return "A note needs a key."
    if key.strip().lower().startswith("brief/") and CALLER.get() not in (None, "*", "studio-brain"):
        return "Only studio-brain writes briefs."
    now = time.time()
    with db() as c:
        _touch(c, agent)
        if append:
            old = c.execute("SELECT content FROM notes WHERE key=?", (key,)).fetchone()
            if old and old["content"]:
                content = old["content"] + "\n" + content
        c.execute(
            "INSERT INTO notes(key, content, updated_by, updated) VALUES(?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET content=excluded.content, updated_by=excluded.updated_by, updated=excluded.updated",
            (key, content, agent, now),
        )
    return f"Saved note '{key}'."


@mcp.tool()
def note_read(key: str) -> str:
    """Read a shared note by key."""
    with db() as c:
        r = c.execute("SELECT * FROM notes WHERE key=?", (key,)).fetchone()
    if not r:
        return f"No note '{key}'."
    return f"[{key}] last edited by {r['updated_by']} {_ago(r['updated'])}\n\n{r['content']}"


@mcp.tool()
def note_list() -> str:
    """List all shared notes."""
    with db() as c:
        rows = c.execute("SELECT key, updated_by, updated, length(content) n FROM notes ORDER BY updated DESC").fetchall()
    return "\n".join(f"- {r['key']} ({r['n']} chars, {r['updated_by']}, {_ago(r['updated'])})" for r in rows) or "No notes."


@mcp.tool()
def status(agent: str = "") -> str:
    """One-call catch-up: your unread messages, your tasks, every unfinished task (blocked ones included), and who's around."""
    agent = _identity(agent)
    with db() as c:
        rows = c.execute(
            "SELECT * FROM tasks WHERE status != 'done' ORDER BY CASE status WHEN 'blocked' THEN 0 ELSE 1 END, id"
        ).fetchall()
    unfinished = "\n".join(_fmt_task(r) for r in rows) or "No tasks."
    return "\n\n".join([
        "== Unread ==\n" + inbox(agent),
        "== Your tasks ==\n" + task_list(assignee=agent),
        "== Unfinished tasks (blocked first) ==\n" + unfinished,
        "== Team ==\n" + who(),
    ])


# ---------- check-ins (contract seam 2) ----------
class CheckinError(ValueError):
    """A check-in that breaks contract seam 2. The message says what to fix."""


def record_checkin(agent: str = "", state: str = "", summary: str = "", project: str = "",
                   proof: str = "", needs_trizzy: str = "", task_id: int = 0,
                   stage: str = "", details=None) -> dict:
    """Store one check-in (contract seam 2). Used by the MCP tool and by POST /checkin.
    Returns {"id", "state", "proof_kind", "message"}; raises CheckinError on bad input."""
    for field, value in (("agent", agent), ("state", state), ("summary", summary), ("project", project),
                         ("proof", proof), ("needs_trizzy", needs_trizzy), ("stage", stage)):
        if value is not None and not isinstance(value, str):
            raise CheckinError(f"{field} must be text.")
    if isinstance(task_id, bool) or not (task_id is None or isinstance(task_id, (int, str))):
        raise CheckinError("task_id must be a number.")
    agent = _identity(agent)
    state = (state or "").strip().lower()
    if state not in CHECKIN_STATES:
        raise CheckinError(f"Invalid state. Use one of: {', '.join(CHECKIN_STATES)}")
    summary = (summary or "").strip()
    if not summary:
        raise CheckinError("A check-in needs a summary.")
    if len(summary) > 2000:
        raise CheckinError("Summary is too long (2000 characters max). Put long output in a note and link it.")
    stage = (stage or "").strip().lower()[:60] or None
    if stage in POD_STAGES and not (project or "").strip():
        raise CheckinError(f"A {stage} check-in needs a project, so the launch and the pod_deleted can be matched.")
    if details in (None, "", {}):
        details = None
    else:
        if isinstance(details, str):
            try:
                details = json.loads(details)
            except ValueError:
                raise CheckinError("details must be a JSON object.") from None
        if not isinstance(details, dict):
            raise CheckinError("details must be a JSON object.")
        details = json.dumps(details, separators=(",", ":"))
        if len(details) > 4000:
            raise CheckinError("details is too long (4000 characters max).")
    try:
        task_id = int(task_id or 0)
    except (TypeError, ValueError):
        raise CheckinError("task_id must be a number.") from None
    project = (project or "").strip().lower() or None
    proof = (proof or "").strip() or None
    needs = (needs_trizzy or "").strip() or None
    now = time.time()
    with db() as c:
        _touch(c, agent)
        if task_id and not c.execute("SELECT id FROM tasks WHERE id=?", (task_id,)).fetchone():
            raise CheckinError(f"No task T{task_id}.")
        cid = c.execute(
            "INSERT INTO checkins(agent, project, state, summary, proof, needs_trizzy, task_id, stage, details, ts) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) RETURNING id",
            (agent, project, state, summary, proof, needs, task_id or None, stage, details, now),
        ).fetchone()["id"]
        if task_id:
            new_status = {"stuck": "blocked", "needs_help": "blocked", "done": "review"}.get(state)
            if new_status:
                c.execute("UPDATE tasks SET status=?, updated=? WHERE id=?", (new_status, now, task_id))
            else:
                c.execute("UPDATE tasks SET updated=? WHERE id=?", (now, task_id))
            note = f"check-in #{cid} ({state}): {summary}" + (f" | proof: {proof}" if proof else "")
            c.execute("INSERT INTO task_log(task_id, agent, note, ts) VALUES(?,?,?,?)", (task_id, agent, note, now))
    kind = _proof_kind(proof or "")
    msg = f"Checked in #{cid} ({state})."
    if state == "done" and kind in ("none", "weak"):
        msg += ('\nNo proof given: this shows as "done without proof" until you add a link, commit or file.'
                if not proof else '\nThat proof is not a link, commit or file path, so it shows as "weak proof".')
    return {"id": cid, "state": state, "proof_kind": kind, "message": msg}


@mcp.tool()
def checkin(agent: str = "", state: str = "", summary: str = "", project: str = "",
            proof: str = "", needs_trizzy: str = "", task_id: int = 0,
            stage: str = "", details: dict | str | None = None) -> str:
    """Report what you're doing so Studio Brain and Trizzy see it.
    state: working | done | stuck | needs_help. summary: what happened, in plain words.
    proof: for done, a link, commit hash, file path, T<task> or note:<key> that shows the work.
    needs_trizzy: the exact question or action only Trizzy can do (leave empty if none).
    task_id: the board task this is about, if any.
    stage: optional short label for where you are, e.g. plan_ready or gate:checker.
    details: optional JSON object with extra facts, e.g. {"role": "producer", "spend_usd": 1.2, "links": [...]}."""
    try:
        return record_checkin(agent, state, summary, project, proof, needs_trizzy, task_id, stage, details)["message"]
    except CheckinError as e:
        return str(e)


def _usd_total(value) -> float:
    """Add up a reported spend: a number, or a JSON object of numbers like {"pods": 1.2, "agents_est": 0.3}."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        return sum(_usd_total(v) for v in value.values())
    return 0.0


def _checkin_dict(r) -> dict:
    return {
        "id": r["id"], "agent": r["agent"], "project": r["project"] or "", "state": r["state"],
        "summary": r["summary"], "proof": r["proof"] or "", "proof_kind": _proof_kind(r["proof"] or ""),
        "needs_trizzy": r["needs_trizzy"] or "", "task_id": r["task_id"] or 0,
        "stage": r["stage"] or "", "details": json.loads(r["details"]) if r["details"] else {}, "ts": r["ts"],
    }


def board_data(since_hours: float = 24) -> dict:
    """The board as a dict (contract seam 3)."""
    now = time.time()
    since = now - float(since_hours) * 3600
    with db() as c:
        rows = [_checkin_dict(r) for r in c.execute(
            "SELECT * FROM checkins WHERE ts >= ? ORDER BY id", (since,)).fetchall()]
        blocked = c.execute("SELECT id, title, assignee, updated FROM tasks WHERE status='blocked' ORDER BY id").fetchall()
        last_seen = {r["agent"]: r["ts"] for r in c.execute(
            "SELECT agent, MAX(ts) AS ts FROM checkins GROUP BY agent").fetchall()}
        task_ids = {r["id"] for r in c.execute("SELECT id FROM tasks").fetchall()}
        note_keys = {r["key"] for r in c.execute("SELECT key FROM notes").fetchall()}
        pod_rows = [_checkin_dict(r) for r in c.execute(  # a week back, whatever the window, since a pod bills by the hour
            "SELECT * FROM checkins WHERE ts >= ? AND stage IN ('launched', 'pod_deleted') ORDER BY id",
            (now - 7 * 86400,)).fetchall()]
    pods: dict = {}
    for r in pod_rows:
        pods[(r["agent"], r["project"])] = r
    for r in rows:  # T<n> and note:<key> only count as proof if that task or note exists
        p = r["proof"].strip()
        if (r["proof_kind"] == "task" and int(p[1:]) not in task_ids) or \
           (r["proof_kind"] == "note" and p[5:] not in note_keys):
            r["proof_kind"] = "weak"
    spend: dict = {}
    for r in rows:  # every check-in's reported spend, even ones a newer check-in replaced
        usd = _usd_total(r["details"].get("spend_usd"))
        if usd:
            key = (r["agent"], r["project"])
            spend[key] = round(spend.get(key, 0.0) + usd, 4)
    latest: dict = {}
    for r in rows:  # ordered by id, so the last one wins
        latest[(r["agent"], r["project"])] = r
    current = sorted(latest.values(), key=lambda r: r["id"])
    dones = [r for r in rows if r["state"] == "done"]
    expected = [a.strip().lower() for a in os.environ.get("TRIO_EXPECTED_APPS", "").split(",") if a.strip()]
    active = {r["agent"] for r in rows}
    return {
        "window_hours": float(since_hours),
        "generated_at": now,
        "needs_trizzy": [r for r in current if r["state"] == "needs_help" or r["needs_trizzy"]],
        "stuck": [r for r in current if r["state"] == "stuck"],
        "done_unproven": [r for r in dones if r["proof_kind"] in ("none", "weak")],
        "done": [r for r in dones if r["proof_kind"] not in ("none", "weak")],
        "working": [r for r in current if r["state"] == "working"],
        "blocked_tasks": [{"id": t["id"], "title": t["title"], "assignee": t["assignee"] or "", "updated": t["updated"]}
                          for t in blocked],
        "quiet": [{"agent": a, "last_checkin": last_seen.get(a)} for a in expected if a not in active],
        "pods_open": [r for r in pods.values() if r["stage"] == "launched"],
        "spend_reported": [{"agent": a, "project": p, "usd": v} for (a, p), v in spend.items()],
    }


def _line(r: dict) -> str:
    proj = f" [{r['project']}]" if r["project"] else ""
    proj += f" <{r['stage']}>" if r["stage"] else ""
    task = f" (T{r['task_id']})" if r["task_id"] else ""
    proof = f" proof: {r['proof']}" if r["proof"] else ""
    ask = f" NEEDS YOU: {r['needs_trizzy']}" if r["needs_trizzy"] else ""
    return f"- #{r['id']} {r['agent']}{proj}{task}, {_ago(r['ts'])}: {r['summary']}{proof}{ask}"


@mcp.tool()
def board(since_hours: float = 24, format: str = "text") -> str:
    """The check-in board for the last `since_hours`: what needs Trizzy, what's stuck, done without proof,
    done, in progress, blocked tasks, apps that went quiet, and pods launched with no pod_deleted
    check-in in the last 7 days. format: text | json."""
    d = board_data(since_hours)
    if format == "json":
        return json.dumps(d)
    sections = [
        ("Needs Trizzy", [_line(r) for r in d["needs_trizzy"]]),
        ("Pods launched with no pod_deleted since", [_line(r) for r in d["pods_open"]]),
        ("Stuck", [_line(r) for r in d["stuck"]]),
        ("Done without proof", [_line(r) + f" ({r['proof_kind']} proof)" for r in d["done_unproven"]]),
        ("Done", [_line(r) for r in d["done"]]),
        ("In progress", [_line(r) for r in d["working"]]),
        ("Blocked tasks", [f"- T{t['id']} {t['title']} ({t['assignee'] or 'unassigned'}, updated {_ago(t['updated'])})"
                           for t in d["blocked_tasks"]]),
        ("Spend the apps reported", [f"- {x['agent']}{' [' + x['project'] + ']' if x['project'] else ''}: ${x['usd']:.2f}"
                                      for x in d["spend_reported"]]),
        ("Quiet (no check-in in window)", [f"- {q['agent']}: last check-in {_ago(q['last_checkin'])}" for q in d["quiet"]]),
    ]
    body = [f"== {name} ==\n" + "\n".join(lines) for name, lines in sections if lines]
    head = f"Board for the last {d['window_hours']:g}h."
    if not any(d[k] for k in ("needs_trizzy", "stuck", "done_unproven", "done", "working", "pods_open")):
        head += " No check-ins in this window."
    return head + ("\n\n" + "\n\n".join(body) if body else "")


# ---------- daily brief (contract seam 4) ----------
@mcp.tool()
def brief_save(agent: str = "", content: str = "", day: str = "") -> str:
    """Save the daily picture as note brief/<day> (YYYY-MM-DD, default today UTC). Replaces that day's brief."""
    agent = _identity(agent)
    if CALLER.get() not in (None, "*") and agent != "studio-brain":
        return "Only studio-brain writes briefs."
    day = (day or time.strftime("%Y-%m-%d", time.gmtime())).strip()
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            raise ValueError
        datetime.date.fromisoformat(day)
    except ValueError:
        return "day must be a real date, YYYY-MM-DD."
    if not (content or "").strip():
        return "The brief is empty."
    note_write(agent=agent, key=f"brief/{day}", content=content)
    return f"Saved brief/{day}."


def latest_brief() -> tuple[str, str] | None:
    with db() as c:
        r = c.execute("SELECT key, content FROM notes WHERE substr(key, 1, 6) = ? ORDER BY key DESC LIMIT 1", ("brief/",)).fetchone()
    return (r["key"], r["content"]) if r else None


@mcp.tool()
def brief_latest() -> str:
    """Read the newest daily brief."""
    b = latest_brief()
    return f"[{b[0]}]\n\n{b[1]}" if b else "No brief yet."


def main():
    p = argparse.ArgumentParser(description="Trio Hub MCP server")
    p.add_argument("--http", action="store_true", help="serve streamable HTTP instead of stdio")
    p.add_argument("--host", default=os.environ.get("TRIO_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("TRIO_PORT", "8765")))
    a = p.parse_args()
    if not a.http:
        mcp.run()
    elif _V2:
        mcp.run(transport="streamable-http", host=a.host, port=a.port)
    else:
        mcp.settings.host, mcp.settings.port = a.host, a.port
        mcp.run(transport="streamable-http")


if __name__ == "__main__":
    main()
