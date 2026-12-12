"""Contract tests for docs/studio-brain/CONTRACTS.md. Run: python -m pytest -q"""
import hashlib
import importlib
import json
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

MASTER = "master-test-key"
MUSE = "muse-test-key"
BRAIN = "brain-test-key"
sha = lambda k: hashlib.sha256(k.encode()).hexdigest()


@pytest.fixture()
def hub(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIO_DB", str(tmp_path / "hub.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("POSTGRES_URL", raising=False)
    pg = os.environ.get("TEST_DATABASE_URL")  # run the same contracts against Postgres
    if pg:
        import psycopg
        with psycopg.connect(pg, autocommit=True) as c:
            c.execute("DROP TABLE IF EXISTS agents, messages, cursors, tasks, task_log, notes, checkins")
        monkeypatch.setenv("DATABASE_URL", pg)
    monkeypatch.setenv("TRIO_EXPECTED_APPS", "claude-code,muse,cursor")
    for m in ("server", "hosted"):
        sys.modules.pop(m, None)
    import server
    return server


# ---- seam 1: identity ----
def test_master_or_local_can_act_as_anyone(hub):
    assert "Welcome, muse" in hub.join(agent="Muse")


def test_app_key_cannot_impersonate(hub):
    tok = hub.CALLER.set("muse")
    try:
        assert "Checked in" in hub.checkin(state="working", summary="writing hooks")  # name filled in
        with pytest.raises(Exception, match="belongs to muse"):
            hub.checkin(agent="cursor", state="done", summary="fake")
    finally:
        hub.CALLER.reset(tok)
    d = hub.board_data()
    assert [r["agent"] for r in d["working"]] == ["muse"]


def test_only_brain_writes_briefs(hub):
    tok = hub.CALLER.set("muse")
    try:
        assert hub.brief_save(content="x") == "Only studio-brain writes briefs."
        assert hub.note_write(key="brief/2026-12-05", content="x") == "Only studio-brain writes briefs."
        assert hub.note_write(key="Brief/2099-01-01", content="x") == "Only studio-brain writes briefs."
    finally:
        hub.CALLER.reset(tok)
    tok = hub.CALLER.set("studio-brain")
    try:
        assert hub.brief_save(content="Needs you: nothing", day="2026-12-05") == "Saved brief/2026-12-05."
    finally:
        hub.CALLER.reset(tok)
    assert "Needs you: nothing" in hub.brief_latest()


# ---- seam 2: checkin ----
def test_checkin_validation(hub):
    assert hub.checkin(agent="muse", state="finished", summary="x").startswith("Invalid state")
    assert hub.checkin(agent="muse", state="done", summary="  ") == "A check-in needs a summary."
    assert "too long" in hub.checkin(agent="muse", state="done", summary="x" * 2001)


@pytest.mark.parametrize("proof,kind", [
    ("", "none"), ("https://github.com/a/b/pull/3", "url"), ("f1d7743", "commit"),
    ("renders/clip3.mp4", "file"), ("final.mp4", "file"), ("trust me", "weak"),
    ("T12", "task"), ("note:video-3/shots", "note"),
])
def test_proof_kinds(hub, proof, kind):
    assert hub._proof_kind(proof) == kind


def test_done_without_proof_is_kept_and_flagged(hub):
    out = hub.checkin(agent="cursor", state="done", summary="fixed login")
    assert "done without proof" in out
    out2 = hub.checkin(agent="cursor", state="done", summary="fixed nav", proof="trust me")
    assert "weak proof" in out2
    hub.checkin(agent="claude-code", state="done", summary="hub v2", proof="https://example.com/pr/1")
    d = hub.board_data()
    assert [r["summary"] for r in d["done_unproven"]] == ["fixed login", "fixed nav"]
    assert [r["summary"] for r in d["done"]] == ["hub v2"]


def test_checkin_moves_task(hub):
    hub.task_create(agent="ticket-writer", title="Shot list for video 3", assignee="video-runner")
    hub.checkin(agent="video-runner", state="stuck", summary="pod out of memory", task_id=1)
    assert "[blocked]" in hub.task_list()
    hub.checkin(agent="video-runner", state="done", summary="clip rendered", proof="https://x.y/clip.mp4", task_id=1)
    assert "[review]" in hub.task_list()  # never straight to done
    assert "check-in #2 (done)" in hub.task_get(1)
    assert hub.checkin(agent="muse", state="working", summary="x", task_id=99) == "No task T99."


# ---- seam 3: board ----
def test_board_latest_per_project_and_needs_trizzy(hub):
    hub.checkin(agent="muse", project="Video-3", state="stuck", summary="need lyrics")
    hub.checkin(agent="muse", project="video-3", state="working", summary="got lyrics, drafting")
    hub.checkin(agent="grok-bot", state="needs_help", summary="which voice?", needs_trizzy="Pick voice A or B")
    hub.checkin(agent="claude-code", state="working", summary="tests", needs_trizzy="Add DATABASE_URL")
    d = hub.board_data()
    assert d["stuck"] == []  # muse moved on
    assert [r["summary"] for r in d["working"]] == ["got lyrics, drafting", "tests"]
    assert [r["agent"] for r in d["needs_trizzy"]] == ["grok-bot", "claude-code"]
    assert [q["agent"] for q in d["quiet"]] == ["cursor"]
    assert set(d) == {"window_hours", "generated_at", "needs_trizzy", "stuck", "done_unproven",
                      "done", "working", "blocked_tasks", "quiet", "pods_open", "spend_reported"}
    text = hub.board()
    assert text.index("== Needs Trizzy ==") < text.index("== In progress ==") < text.index("== Quiet")
    assert json.loads(hub.board(format="json"))["window_hours"] == 24


def test_board_window(hub):
    hub.checkin(agent="muse", state="done", summary="old", proof="a.mp3")
    with hub.db() as c:
        c.execute("UPDATE checkins SET ts=?", (time.time() - 30 * 3600,))
    assert hub.board_data(24)["done"] == []
    assert len(hub.board_data(48)["done"]) == 1
    assert "No check-ins" in hub.board(24)


def test_status_shows_blocked_tasks(hub):
    hub.task_create(agent="muse", title="mix")
    hub.task_update(agent="muse", task_id=1, status="blocked")
    out = hub.status(agent="muse")
    assert "T1 [blocked] mix" in out.split("== Unfinished tasks (blocked first) ==")[1]
    assert "T1 mix (unassigned" in hub.board().split("== Blocked tasks ==")[1]


# ---- seam 1 + 4 over HTTP (the real hosted app) ----
def _hosted(monkeypatch):
    monkeypatch.setenv("TRIO_TOKEN_SHA256", sha(MASTER))
    monkeypatch.setenv("TRIO_APP_KEYS", f"muse={sha(MUSE)},studio-brain={sha(BRAIN)}")
    sys.modules.pop("hosted", None)
    return importlib.import_module("hosted")


def _rpc(client, key, name, args, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
    h = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
    h.update(headers or {})
    url = f"/k/{key}/mcp" if key else "/mcp"
    r = client.post(url, json=body, headers=h)
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    return "".join(c.get("text", "") for c in res["content"]), res.get("isError", False)


@pytest.fixture()
def client(hub, monkeypatch):
    import httpx
    hosted = _hosted(monkeypatch)
    transport = httpx.ASGITransport(app=hosted.app)

    class Sync:
        """Tiny sync wrapper over the async ASGI client."""
        def __init__(self):
            import anyio
            self._anyio = anyio

        def _go(self, method, url, **kw):
            async def run():
                async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
                    return await c.request(method, url, **kw)
            return self._anyio.run(run)

        def get(self, url, **kw):
            return self._go("GET", url, **kw)

        def post(self, url, **kw):
            return self._go("POST", url, **kw)

    return Sync()


def test_http_keys_and_identity(client):
    assert client.get("/health").status_code == 200
    assert client.get("/k/wrong/brief").status_code == 401
    text, err = _rpc(client, MUSE, "checkin", {"state": "working", "summary": "hooks"})
    assert "Checked in" in text and not err
    text, err = _rpc(client, MUSE, "checkin", {"agent": "cursor", "state": "done", "summary": "fake"})
    assert err and "belongs to muse" in text
    text, _ = _rpc(client, None, "board", {"format": "json"}, headers={"authorization": f"Bearer {BRAIN}"})
    assert [r["agent"] for r in json.loads(text)["working"]] == ["muse"]
    text, _ = _rpc(client, MASTER, "checkin", {"agent": "cursor", "state": "done", "summary": "real", "proof": "abc1234"})
    assert "Checked in" in text


def test_http_brief_route(client):
    assert client.get(f"/k/{MASTER}/brief").text == "No brief yet.\n"
    text, _ = _rpc(client, MUSE, "brief_save", {"content": "hi"})
    assert text == "Only studio-brain writes briefs."
    text, _ = _rpc(client, BRAIN, "brief_save", {"content": "Needs you:\n- pick voice", "day": "2026-12-05"})
    assert text == "Saved brief/2026-12-05."
    r = client.get(f"/k/{MUSE}/brief")
    assert r.status_code == 200 and r.text.startswith("brief/2026-12-05") and "pick voice" in r.text


def test_http_post_checkin(client):
    """Seam 2 over plain HTTP: what the ticket writer and video runner use."""
    ok = {"state": "working", "summary": "plan ready", "project": "Vid-1", "stage": "plan_ready",
          "details": {"session_id": "s1", "spend_usd": {"pods": 0, "agents_est": 0.4}}}
    r = client.post("/checkin", json=ok, headers={"authorization": f"Bearer {MUSE}"})
    assert r.status_code == 200 and r.json()["ok"] and r.json()["id"] == 1, r.text
    r = client.post(f"/k/{MUSE}/checkin", json={"state": "done", "summary": "cut", "proof": "https://x.test/v.mp4"})
    assert r.json()["proof_kind"] == "url"
    assert client.post("/checkin", json=ok).status_code == 401
    assert client.get(f"/k/{MUSE}/checkin").status_code == 405
    bad = [({"state": "nope", "summary": "x"}, 400), ({"state": "working"}, 400),
           ({"state": "working", "summary": "x", "colour": 1}, 400),
           ({"state": "working", "summary": "x", "details": [1]}, 400),
           ({"state": "working", "summary": "x", "task_id": 99}, 400),
           ({"agent": "cursor", "state": "done", "summary": "fake"}, 403)]
    for body, code in bad:
        r = client.post(f"/k/{MUSE}/checkin", json=body)
        assert r.status_code == code and not r.json()["ok"], (body, r.text)
    r = client.post(f"/k/{MUSE}/checkin", content=b"not json")
    assert r.status_code == 400
    r = client.post(f"/k/{MASTER}/checkin", json={"state": "working", "summary": "x"})
    assert r.status_code == 400  # the master key must say who it is
    text, _ = _rpc(client, BRAIN, "board", {"format": "json"})
    d = json.loads(text)
    assert d["done"][0]["agent"] == "muse"
    w = client.post(f"/k/{MASTER}/checkin", json={"agent": "muse", "state": "working", "summary": "again",
                                                   "project": "vid-1", "stage": "launched",
                                                   "details": {"pods": 1}})
    assert w.status_code == 200
    text, _ = _rpc(client, BRAIN, "board", {"format": "json"})
    row = json.loads(text)["working"][0]
    assert row["stage"] == "launched" and row["details"] == {"pods": 1} and row["project"] == "vid-1"
    assert "<launched>" in _rpc(client, BRAIN, "board", {})[0]


def test_pods_open(hub):
    v = dict(agent="video-runner", state="working")
    hub.checkin(**v, project="vid-1", stage="launched", summary="2 pods up")
    hub.checkin(**v, project="vid-1", stage="clip_done", summary="clip 1")
    hub.checkin(**v, project="vid-2", stage="launched", summary="1 pod up")
    hub.checkin(**v, project="vid-2", stage="pod_deleted", summary="pod gone")
    with hub.db() as c:  # a launch 30 hours ago still counts, whatever the window
        c.execute("INSERT INTO checkins(agent, project, state, summary, stage, ts) VALUES(?,?,?,?,?,?)",
                  ("video-runner", "vid-0", "working", "old pod", "launched", time.time() - 30 * 3600))
    assert sorted(r["project"] for r in hub.board_data()["pods_open"]) == ["vid-0", "vid-1"]
    assert "== Pods launched with no pod_deleted since ==" in hub.board()


def test_http_checkin_rejects_wrong_types(client):
    for body in ({"state": "working", "summary": 123}, {"state": ["working"], "summary": "x"},
                 {"state": "working", "summary": "x", "project": {"a": 1}},
                 {"state": "working", "summary": "x", "task_id": True},
                 {"state": "working", "summary": "x", "task_id": 1.5}):
        r = client.post(f"/k/{MUSE}/checkin", json=body)
        assert r.status_code == 400 and not r.json()["ok"], (body, r.text)


def test_names_fold_to_lowercase_everywhere(hub):
    hub.post(agent="claude-code", to="Muse", content="hi")
    hub.task_create(agent="claude-code", title="hooks", assignee=" Muse ")
    assert "hi" in hub.inbox(agent="Muse")
    assert "hooks — muse" in hub.task_list(assignee="MUSE")
    hub.task_update(agent="claude-code", task_id=1, assignee="Cursor")
    assert "hooks — cursor" in hub.task_list(assignee="cursor")


def test_old_mixed_case_names_are_migrated(hub, monkeypatch):
    now = time.time()
    with hub.db() as c:
        c.execute("INSERT INTO messages(sender, recipient, content, ts) VALUES(?,?,?,?)", ("Claude", "Muse", "old note", now))
        c.execute("INSERT INTO tasks(title, status, assignee, created_by, created, updated) VALUES(?,?,?,?,?,?)",
                  ("old task", "open", "Muse", "Claude", now, now))
        for n in ("Muse", "MUSE", "Grok"):
            c.execute("INSERT INTO agents(name, role, joined, last_seen) VALUES(?,?,?,?)", (n, "", now, now))
        c.execute("INSERT INTO cursors(agent, last_read) VALUES(?, 0)", ("Muse",))
    import importlib
    import sys as _sys
    _sys.modules.pop("server", None)
    server = importlib.import_module("server")  # importing runs the migration
    assert "old note" in server.inbox(agent="muse")
    assert "old task" in server.task_list(assignee="muse")
    with server.db() as c:
        names = sorted(r["name"] for r in c.execute("SELECT name FROM agents").fetchall())
    assert names == ["grok", "muse"]


def test_review_fixes(hub):
    # proof must point at something that exists
    hub.task_create(agent="ticket-writer", title="shot 1")
    hub.checkin(agent="ticket-writer", state="done", summary="a", proof="T1")
    hub.checkin(agent="ticket-writer", state="done", summary="b", proof="T99")
    hub.checkin(agent="muse", state="done", summary="c", proof="HTTPS://Example.com/x")
    d = hub.board_data()
    assert [r["summary"] for r in d["done"]] == ["a", "c"]
    assert [r["summary"] for r in d["done_unproven"]] == ["b"]
    # pod events need a project
    assert "needs a project" in hub.checkin(agent="video-runner", state="working", summary="up", stage="launched")
    # spend from every check-in counts, even replaced ones
    hub.checkin(agent="video-runner", project="v1", state="working", summary="1", details={"spend_usd": {"pods": 1.5, "agents_est": 0.25}})
    hub.checkin(agent="video-runner", project="v1", state="working", summary="2", details='{"spend_usd": 2}')
    assert hub.board_data()["spend_reported"] == [{"agent": "video-runner", "project": "v1", "usd": 3.75}]
    assert "video-runner [v1]: $3.75" in hub.board()
    # briefs need a real date
    assert "real date" in hub.brief_save(agent="studio-brain", content="x", day="2026-02-31")


def test_duplicate_app_keys_fail(hub, monkeypatch):
    monkeypatch.setenv("TRIO_TOKEN_SHA256", sha(MASTER))
    for raw, msg in ((f"muse={sha(MUSE)},cursor={sha(MUSE)}", "same key"), (f"muse={sha(MASTER)}", "master key")):
        monkeypatch.setenv("TRIO_APP_KEYS", raw)
        sys.modules.pop("hosted", None)
        with pytest.raises(SystemExit, match=msg):
            importlib.import_module("hosted")


def test_mcp_checkin_takes_details_object(client):
    text, err = _rpc(client, MUSE, "checkin", {"state": "working", "summary": "x", "project": "p",
                                                "details": {"role": "producer", "spend_usd": 1}})
    assert "Checked in" in text and not err, text
    text, _ = _rpc(client, BRAIN, "board", {"format": "json"})
    assert json.loads(text)["working"][0]["details"] == {"role": "producer", "spend_usd": 1}


def test_details_limits(hub):
    assert "too long" in hub.checkin(agent="muse", state="working", summary="x", details=json.dumps({"a": "b" * 5000}))
    assert "JSON object" in hub.checkin(agent="muse", state="working", summary="x", details="{bad")


@pytest.mark.parametrize("raw,msg", [("muse=plaintextkey", "not name=sha256hex"), (f"*={sha(MUSE)}", "a-z, 0-9")])
def test_bad_app_keys_fail_loudly(hub, monkeypatch, raw, msg):
    monkeypatch.setenv("TRIO_TOKEN_SHA256", sha(MASTER))
    monkeypatch.setenv("TRIO_APP_KEYS", raw)
    sys.modules.pop("hosted", None)
    with pytest.raises(SystemExit, match=msg):
        importlib.import_module("hosted")
