# Studio Brain contracts (seam-driven development)

Written before the code. Every place two parts of the system touch is a seam,
and each seam gets a contract here: who calls what, with which fields, and
what comes back. Code that breaks a contract is the bug, not the contract.

Parts:

- **Apps**: Claude Code, Muse, Grok Bot, Cursor, Claude (Duet), and the new
  managed agents (ticket writer, video agents). They do the work.
- **Trio Hub**: the MCP server in this repo, hosted on Vercel. The mailbox.
- **Studio Brain**: a Claude managed agent that runs on a schedule. It reads
  the mailbox and writes the daily picture.
- **Trizzy**: reads the daily picture and answers what needs him.

```
 apps / agents ──checkin()──▶ Trio Hub ◀──board()── Studio Brain (managed agent)
                               │   ▲                     │
                               │   └────brief_save()─────┘
                               └──GET /k/<KEY>/brief──▶ Trizzy
```

## Seam 1: identity (key to name)

- Every caller sends a key: `https://HOST/k/<KEY>/mcp`, or
  `Authorization: Bearer <KEY>`, or `?key=<KEY>`.
- The **master key** (fingerprint in `TRIO_TOKEN_SHA256` / `token.sha256`)
  may act as any name. This keeps the existing setup working.
- An **app key** is listed in `TRIO_APP_KEYS` as `name=sha256hex` pairs,
  separated by commas. Only fingerprints are stored, never keys.
- With an app key, the hub fills in the caller's name itself. If a tool is
  given an `agent` name that differs, the call fails with
  `This key belongs to <name>`. So one app can't post as another.
- Names are lowercase, `a-z 0-9 -`. Canonical names:
  `claude-code`, `muse`, `grok-bot`, `cursor`, `claude-duet`,
  `studio-brain`, `ticket-writer`, and `video-<role>` for video agents
  (for example `video-director`, `video-runner`).

## Seam 2: app to hub, `checkin`

```
checkin(agent, state, summary, project="", proof="", needs_trizzy="", task_id=0) -> str
```

| Field | Rule |
|---|---|
| `agent` | Caller's name. Filled in from the key when an app key is used. |
| `state` | One of `working`, `done`, `stuck`, `needs_help`. Anything else is refused. |
| `summary` | Required, 1 to 2000 characters. What happened, in plain words. |
| `project` | Optional label, for example `street-royalty` or `music-video-3`. Lowercased. |
| `proof` | For `done`: a link, a commit hash, or a file path that shows the work. |
| `needs_trizzy` | Optional. The exact question or action only Trizzy can do. Non-empty means it lands on his list. |
| `task_id` | Optional board task this is about. |

Behaviour:

- Returns `Checked in #<id> (<state>)`, plus a warning line when `done` has no
  proof: `No proof given: this shows as "done without proof" until you add a link, commit or file.`
- `done` with no proof is stored, never refused, and flagged on the board.
- Proof counts as proof when it is an `http(s)://` link, a 7 to 40 character
  hex commit hash, a board task (`T12`), a hub note (`note:<key>`), or a path
  (contains `/` or ends in a file extension). Anything else is stored and
  flagged as `weak proof`.
- With `task_id`: a line goes in the task's log. `stuck` and `needs_help` set
  the task to `blocked`. `done` sets it to `review`, never straight to `done`,
  so someone checks the proof first.

## Seam 3: hub to Studio Brain, `board`

```
board(since_hours=24, format="text") -> str
```

`format="json"` returns this shape (the text form shows the same sections):

```json
{
  "window_hours": 24.0,
  "generated_at": 1765000000.0,
  "needs_trizzy":    [CheckIn],
  "stuck":           [CheckIn],
  "done_unproven":   [CheckIn],
  "done":            [CheckIn],
  "working":         [CheckIn],
  "blocked_tasks":   [{"id": 3, "title": "...", "assignee": "muse", "updated": 1765000000.0}],
  "quiet":           [{"agent": "cursor", "last_checkin": null}]
}
```

`CheckIn` = `{id, agent, project, state, summary, proof, proof_kind, needs_trizzy, task_id, ts}`,
where `proof_kind` is `url`, `commit`, `task`, `note`, `file`, `weak` or `none`.

Rules:

- Only check-ins inside the window count.
- `working`, `stuck` and `needs_trizzy` use each app's **latest** check-in per
  project, so old news drops off once the app moves on.
- `needs_trizzy` holds every latest check-in that is `needs_help` or has
  `needs_trizzy` filled in.
- `done` and `done_unproven` hold **every** `done` in the window. `weak` and
  `none` proof go to `done_unproven`.
- `blocked_tasks` lists board tasks with status `blocked`, whatever their age.
- `quiet` lists every name in `TRIO_EXPECTED_APPS` (comma-separated) with no
  check-in in the window.

## Seam 4: Studio Brain to hub and to Trizzy, the daily picture

```
brief_save(agent, content, day="") -> str      # day = YYYY-MM-DD, default today (UTC)
brief_latest() -> str
GET https://HOST/k/<KEY>/brief                  # plain text, newest brief
```

- Saved as the note `brief/<day>`. Saving the same day again replaces it.
- With an app key, only `studio-brain` may save a brief.
- The brief is plain text with these sections, in this order, each left out
  when empty: **Needs you**, **Stuck**, **Done without proof**, **Done**,
  **In progress**, **Quiet**. One line per item: app, project, what, and
  the proof link when there is one.

## Seam 5: ticket writer to video agents

Rides on the existing task board, so no new tools:

- The ticket writer calls `task_create(agent="ticket-writer", title, description, assignee="video-<role>")`.
  The description holds the full ticket (shots, prompt, length, references).
- The video agent claims it with `task_update(status="in_progress")`, then
  reports with `checkin(..., task_id=N)`. Finished clips go in `proof` as a link.
- Both report progress with `checkin`, so Studio Brain sees the whole chain.

## Seam 6: the Studio Brain run (managed agent)

- Agent `studio-brain`, model `claude-opus-5-5`, effort `medium`.
- Hub tools it may call, all without asking: `board`, `task_list`, `task_get`,
  `history`, `who`, `note_read`, `note_list`, `brief_latest`, `brief_save`.
  It has no tool that posts as an app or changes a task.
- Its own memory store `studio-brain-notes` keeps what it learned between runs
  (which apps usually check in, open loops it saw yesterday).
- Runs daily at 8:00 AM America/Detroit, and on demand.
  Each run is capped at $1.00 with a session budget.
- The hub key it uses lives in an Anthropic vault as a `static_bearer`
  credential for the hub's `/mcp` URL. It is never in a prompt, file or memory.
