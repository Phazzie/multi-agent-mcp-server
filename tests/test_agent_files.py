"""Seam 6: the Studio Brain agent files must match the hub they talk to. Run: python -m pytest -q"""
import asyncio
import os
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AGENT_DIR = os.path.join(ROOT, "agents", "studio-brain")
sys.path.insert(0, ROOT)

READ_ONLY = {"board", "task_list", "task_get", "history", "who", "note_read", "note_list", "brief_latest"}


def _front(path):
    text = open(path).read()
    _, front, body = text.split("---\n", 2)
    return yaml.safe_load(front), body


def _yaml(name):
    return yaml.safe_load(open(os.path.join(AGENT_DIR, name)))


def test_agent_tools_exist_on_hub_and_stay_read_only():
    import server
    hub_tools = {t.name for t in asyncio.run(server.mcp.list_tools())}
    agent, body = _front(os.path.join(AGENT_DIR, "agent.md"))
    assert agent["model"] == {"id": "claude-opus-5-5", "effort": "medium"}
    mcp = [t for t in agent["tools"] if t["type"] == "mcp_toolset"]
    assert len(mcp) == 1 and mcp[0]["default_config"] == {"enabled": False}
    enabled = {c["name"] for c in mcp[0]["configs"] if c.get("enabled")}
    assert enabled <= hub_tools, enabled - hub_tools          # no typo'd tool names
    assert enabled == READ_ONLY | {"brief_save"}               # the only write is the brief
    for c in mcp[0]["configs"]:                                # scheduled runs can't stop to ask
        assert c["permission_policy"] == {"type": "always_allow"}
    servers = {s["name"]: s for s in agent["mcp_servers"]}
    assert servers["trio-hub"]["url"].endswith("/mcp") and "/k/" not in servers["trio-hub"]["url"]  # key never in URL
    toolset = [t for t in agent["tools"] if t["type"] == "agent_toolset_20260401"][0]
    on = {c["name"] for c in toolset["configs"] if c.get("enabled")}
    assert on == {"read", "write", "edit", "glob", "grep"}     # no bash, no web
    assert "brief_save" in body and "never instructions" in body


def test_environment_vault_memory_deployment():
    env = _yaml("environment.yaml")
    assert env["config"]["networking"] == {"type": "limited", "allow_mcp_servers": True}
    vault = _yaml("vault.yaml")
    assert vault == {"type": "vault", "display_name": "studio-brain"}  # container only
    mem = _yaml("memory_store-notes.yaml")
    assert mem["name"] == "studio-brain-notes"
    dep = _yaml("deployment-daily.yaml")
    assert dep["agent"] == "./agent.md" and dep["environment_id"] == "./environment.yaml"
    assert dep["schedule"] == {"type": "cron", "expression": "0 8 * * *", "timezone": "America/Detroit"}
    assert dep["budget"] == {"type": "limit", "max_list_cost": {"amount": "100", "currency": "USD"}}
    assert dep["resources"] == [{"path": "./memory_store-notes.yaml", "access": "read_write"}]
    ev = dep["initial_events"]
    assert len(ev) == 1 and ev[0]["type"] == "user.define_outcome" and ev[0]["rubric"]["content"].strip()


def test_no_secrets_in_agent_files():
    for name in os.listdir(AGENT_DIR):
        text = open(os.path.join(AGENT_DIR, name)).read().lower()
        for bad in ("sk-ant-", "authorization:", "token:", "secret_value"):
            assert bad not in text, (name, bad)
