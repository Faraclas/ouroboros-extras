"""Unit tests for multi-agent registry resolution and CLI routing."""

from __future__ import annotations

import json
import pathlib
import subprocess

import pytest

from ouroboros_extras import agents, viper_chat


def _isolated_env(monkeypatch, tmp_path: pathlib.Path) -> pathlib.Path:
    monkeypatch.setenv("OUROBOROS_CONFIG_DIR", str(tmp_path))
    for var in (
        "OUROBOROS_AGENTS_FILE",
        "OUROBOROS_CONFIG_HOST_DIR",
        "OUROBOROS_AGENT",
        "OUROBOROS_HOSTNAME",
        "OUROBOROS_BRAIN_HOST_DIR",
        "OUROBOROS_DATA_HOST_DIR",
        "OUROBOROS_CARGO_HOST_DIR",
        "OUROBOROS_WORKSPACES_HOST_DIR",
        "OUROBOROS_HOST_PORT",
        "OUROBOROS_URL",
        "OUROBOROS_BRAIN_BRANCH",
        "OUROBOROS_TRUNK_BRANCH",
        "OUROBOROS_DISCORD_CHAT_ID",
        "OUROBOROS_DISCORD_LABEL",
    ):
        monkeypatch.delenv(var, raising=False)
    return tmp_path / "agents.json"


def test_default_viper_profile_matches_legacy_paths(monkeypatch, tmp_path: pathlib.Path) -> None:
    _isolated_env(monkeypatch, tmp_path)
    p = agents.resolve_agent(None)

    assert p.name == "viper"
    assert p.display_name == "Viper"
    assert p.container_name == "ouroboros-home"
    assert p.hostname == "viper"
    assert p.port == 8765
    assert p.url == "http://127.0.0.1:8765"
    assert p.ws_url == "ws://127.0.0.1:8765/ws"
    assert p.brain_branch == "ouroboros"
    assert p.trunk_branch == "ouroboros"
    assert p.brain_dir == pathlib.Path.home() / ".local" / "share" / "ouroboros-brain"
    assert p.data_dir == pathlib.Path.home() / ".local" / "share" / "ouroboros-data"
    assert p.workspaces_dir == pathlib.Path.home() / "agent-workspaces"
    assert p.discord_chat_id is None
    assert p.discord_label is None
    assert agents.DEFAULT_SEED_REPO == "https://github.com/razzant/ouroboros.git"
    assert not p.is_remote


def test_viper_discord_override_from_agents_json_and_env(monkeypatch, tmp_path: pathlib.Path) -> None:
    reg_file = _isolated_env(monkeypatch, tmp_path)
    assert agents.resolve_agent("viper").discord_chat_id is None

    reg_file.write_text(
        json.dumps(
            {
                "agents": {
                    "viper": {
                        "discord_chat_id": 999888777666,
                        "discord_label": "#viper (Discord)",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    p = agents.resolve_agent("viper")
    assert p.discord_chat_id == 999888777666
    assert p.discord_label == "#viper (Discord)"
    assert p.port == 8765
    assert p.url == "http://127.0.0.1:8765"
    assert p.container_name == "ouroboros-home"

    try:
        viper_chat.apply_agent(p)
        labels = viper_chat.build_room_labels({})
        assert labels[999888777666] == "#viper (Discord)"
    finally:
        viper_chat.apply_agent(agents.resolve_agent("hydra"))

    monkeypatch.setenv("OUROBOROS_DISCORD_CHAT_ID", "111222333444")
    monkeypatch.setenv("OUROBOROS_DISCORD_LABEL", "#override (Discord)")
    p_env = agents.resolve_agent("viper")
    assert p_env.discord_chat_id == 111222333444
    assert p_env.discord_label == "#override (Discord)"


def test_derived_secondary_agent_isolation(monkeypatch, tmp_path: pathlib.Path) -> None:
    _isolated_env(monkeypatch, tmp_path)
    p = agents.resolve_agent("Hydra")

    assert p.name == "hydra"
    assert p.display_name == "Hydra"
    assert p.container_name == "ouroboros-hydra"
    assert p.hostname == "hydra"
    assert 8766 <= p.port <= 8999
    assert p.url == f"http://127.0.0.1:{p.port}"
    assert p.brain_branch == "hydra"
    assert p.trunk_branch == "ouroboros"
    base = pathlib.Path.home() / ".local" / "share" / "ouroboros-agents" / "hydra"
    assert p.brain_dir == base / "brain"
    assert p.data_dir == base / "data"
    assert p.workspaces_dir == base / "workspaces"
    assert p.discord_chat_id is None
    assert not p.is_remote
    assert not p.registered


def test_register_and_unregister_local_and_remote(monkeypatch, tmp_path: pathlib.Path) -> None:
    reg_file = _isolated_env(monkeypatch, tmp_path)

    hydra = agents.register_agent("hydra", display_name="Hydra QA")
    assert hydra.port == 8766
    assert hydra.registered
    assert reg_file.is_file()

    remote_agent = agents.register_agent("medusa", url="https://agent.example.ts.net/", remote=True)
    assert remote_agent.is_remote
    assert remote_agent.url == "https://agent.example.ts.net"
    assert remote_agent.ws_url == "wss://agent.example.ts.net/ws"
    assert remote_agent.port == 443

    cerberus = agents.register_agent("cerberus")
    assert cerberus.port == 8767

    listed = [a.name for a in agents.list_agents()]
    assert listed == ["viper", "cerberus", "hydra", "medusa"]

    assert agents.unregister_agent("hydra") is True
    assert agents.unregister_agent("hydra") is False
    with pytest.raises(ValueError, match="viper"):
        agents.unregister_agent("viper")


def test_env_overrides_and_invalid_agent_name(monkeypatch, tmp_path: pathlib.Path) -> None:
    _isolated_env(monkeypatch, tmp_path)
    monkeypatch.setenv("OUROBOROS_AGENT", "hydra")
    monkeypatch.setenv("OUROBOROS_HOST_PORT", "8899")
    monkeypatch.setenv("OUROBOROS_BRAIN_BRANCH", "hydra-exp")

    p = agents.resolve_agent(None)
    assert p.name == "hydra"
    assert p.port == 8899
    assert p.url == "http://127.0.0.1:8899"
    assert p.brain_branch == "hydra-exp"

    with pytest.raises(ValueError):
        agents.normalize_agent_name("../escape")


def test_shell_env_output_is_valid_bash(monkeypatch, tmp_path: pathlib.Path) -> None:
    _isolated_env(monkeypatch, tmp_path)
    agents.register_agent("hydra", port=8770, brain_branch="hydra", trunk_branch="main")
    out = agents.format_shell_env(agents.resolve_agent("hydra"))
    res = subprocess.run(
        ["bash", "-n"],
        input=out,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    assert "BRAIN_BRANCH=hydra" in out
    assert "TRUNK_BRANCH=main" in out
    assert "PORT=8770" in out


def test_viper_chat_routes_by_agent_and_lists_agents(monkeypatch, tmp_path: pathlib.Path, capsys) -> None:
    _isolated_env(monkeypatch, tmp_path)
    agents.register_agent("hydra", port=8777)

    captured: list[str] = []

    def fake_search_memory(query: str, **kwargs) -> tuple[int, dict]:
        captured.append(viper_chat.MEMORY_SEARCH_URL)
        assert viper_chat.AGENT_NAME == "hydra"
        assert viper_chat.AGENT_DISPLAY_NAME == "Hydra"
        return 200, {"query": query, "scope": "all-active", "hit_count": 0, "hits": [], "elapsed_ms": 1}

    monkeypatch.setattr(viper_chat, "search_memory", fake_search_memory)
    try:
        rc = viper_chat.main(["-a", "hydra", "search", "preflight"])
        assert rc == 0
        assert captured == ["http://127.0.0.1:8777/api/memory/search"]

        rc_list = viper_chat.main(["agents", "--no-probe", "--json"])
        assert rc_list == 0
        capsys.readouterr()
        rc_list2 = viper_chat.main(["agents", "--no-probe", "--json"])
        assert rc_list2 == 0
        parsed = json.loads(capsys.readouterr().out)
        assert [row["name"] for row in parsed] == ["viper", "hydra"]
        assert parsed[1]["url"] == "http://127.0.0.1:8777"
    finally:
        viper_chat.apply_agent(agents.resolve_agent("viper"))
