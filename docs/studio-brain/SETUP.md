# Turning Studio Brain on

Nothing here has been run yet. Each step changes something real, so each one
waits for Trizzy's yes. Contracts: [CONTRACTS.md](CONTRACTS.md).

## What it costs

- **Trio Hub on Vercel:** free (Hobby plan). The database (Neon Postgres, free tier) is free
  up to its limits.
- **Studio Brain run:** Claude Opus 5.5 at $4 per million tokens in and $20 out, plus $0.08
  per hour the session runs. One daily run reads maybe 20,000 to 50,000 tokens and writes a few
  thousand, so roughly $0.15 to $0.40 a day, about $5 to $12 a month. Each run is hard-capped at
  $1.00 by the deployment budget.
- Managed Agents is a beta. Anthropic keeps each run's history until it's deleted.

## 1. Give the hub a real database

Today the hub has no database on Vercel, so it keeps everything in a temporary file that is
wiped whenever Vercel restarts it. Check-ins would vanish.

1. Vercel dashboard, project `trio-hub`, Storage, Create Database, Neon (free plan).
   Connect it to the project. This sets `DATABASE_URL`.
2. Redeploy. `https://trio-hub-kappa.vercel.app/health` should say `Storage: postgres`.

## 2. Make one key per app

On your own computer, in this repo:

    python tools/make_app_keys.py

It prints one key per app and a `TRIO_APP_KEYS=...` line. Then in Vercel, project `trio-hub`,
Settings, Environment Variables (Production):

- `TRIO_APP_KEYS` = the printed line (fingerprints only, safe to store)
- `TRIO_EXPECTED_APPS` = `claude-code,muse,grok-bot,cursor,claude-duet,ticket-writer,video-runner`

Keep the master key you already have; it still works for anything you do by hand.

## 3. Ship the new hub

Merge this branch into `main`. Vercel redeploys on its own. Then run the tests if you like:

    pip install -r requirements.txt pytest httpx pyyaml
    python -m pytest -q

## 4. Create Studio Brain on Anthropic

You need the `ant` CLI (1.34 or later) and to be signed in to the Claude Console:

    ant auth login        # or set ANTHROPIC_API_KEY in your own terminal, never in a chat

From the repo root:

    ant apply --dry-run -v agents/studio-brain/agent.md agents/studio-brain/environment.yaml \
      agents/studio-brain/vault.yaml agents/studio-brain/memory_store-notes.yaml
    ant apply agents/studio-brain/agent.md agents/studio-brain/environment.yaml \
      agents/studio-brain/vault.yaml agents/studio-brain/memory_store-notes.yaml

Add the hub key to the vault (the vault ID is in `claude-lock.json`). It is typed into your
terminal, hidden, and goes only to Anthropic's vault:

    VAULT_ID=$(jq -r '.resources["./agents/studio-brain/vault.yaml"].id' claude-lock.json)
    read -rs HUB_KEY            # paste studio-brain's key from step 2, then Enter
    jq -n --arg t "$HUB_KEY" '{display_name: "Trio Hub (studio-brain)",
      auth: {type: "static_bearer", mcp_server_url: "https://trio-hub-kappa.vercel.app/mcp", token: $t}}' \
      | ant beta:vaults:credentials create --vault-id "$VAULT_ID"
    unset HUB_KEY

Put that `vlt_...` ID into `vault_ids` in `agents/studio-brain/deployment-daily.yaml`.
A deployment is live the moment it exists, so create it and pause it in one command:

    ant apply --dry-run -v agents/studio-brain/deployment-daily.yaml
    ant apply agents/studio-brain/deployment-daily.yaml &&
      DEP=$(jq -r '.resources["./agents/studio-brain/deployment-daily.yaml"].id' claude-lock.json) &&
      ant beta:deployments pause --deployment-id "$DEP"

Commit `claude-lock.json`.

## 5. Tell each app to check in

Give each app the hub URL `https://trio-hub-kappa.vercel.app/mcp` with its own key in an
`Authorization: Bearer <that app's key>` header. Only for an app that can't set headers, use
`https://trio-hub-kappa.vercel.app/k/<that app's key>/mcp` (claude.ai connectors need this form). A key
in the URL can end up in request logs, so if one leaks, make that app a new key. Then paste [AGENT_PROMPT.md](../../AGENT_PROMPT.md) into it with its hub name filled in.
The ticket-writer and video agents use the same check-in, with their own keys.

## 6. Try one run, then start the schedule

Post a few real check-ins first (step 5), or the first brief will just say it's quiet.

    ant beta:deployments run --deployment-id "$DEP"                        # works while paused
    ant beta:deployment-runs list --deployment-id "$DEP" --max-items 1     # gives the session ID
    ant beta:sessions connect <session-id>                                 # watch it live

Read the result at `https://trio-hub-kappa.vercel.app/k/<your key>/brief`. If it looks right:

    ant beta:deployments unpause --deployment-id "$DEP"

From then on it runs every day at 8:00 AM Detroit time. `pause` stops it again any time.
