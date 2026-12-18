"""Hermetic unit and CLI integration tests for the host-side zero-secret UTCP broker."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import tomllib

import pytest

from ouroboros_extras import utcp_broker

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
OUROBOROS_HOME_BIN = REPO_ROOT / "bin" / "ouroboros-home"
CONTAINERFILE = REPO_ROOT / "containers" / "ouroboros-home" / "Containerfile"
HOME_CHECK_SYSTEM = REPO_ROOT / "containers" / "ouroboros-home" / "home-check-system"

_MOCK_UTCP_BODY = r'''
import json
import os
import pathlib
import sys

args = sys.argv[1:]
log_path = pathlib.Path(os.environ["MOCK_UTCP_LOG"])
state_path = pathlib.Path(os.environ["MOCK_UTCP_STATE"])

captured_env = {
    k: os.environ.get(k)
    for k in (
        "UTCP_CONFIG_DIR",
        "UTCP_CACHE_DIR",
        "UTCP_STATE_DIR",
        "UTCP_SOCKET_PATH",
    )
}
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args, "env": captured_env}) + "\n")

state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}


def save() -> None:
    state_path.write_text(json.dumps(state), encoding="utf-8")


if args == ["--version"]:
    print("utcp 0.4.3")
    sys.exit(0)

if args[:1] == ["sync-ides"] and "--print-skill" in args:
    cfg_idx = args.index("--config") + 1 if "--config" in args else -1
    cfg_path = pathlib.Path(args[cfg_idx]) if cfg_idx > 0 else pathlib.Path(os.environ["UTCP_CONFIG_DIR"]) / ".utcp_config.json"
    cat = json.loads(cfg_path.read_text(encoding="utf-8"))
    names = ", ".join(sorted(cat.get("manuals", {}).keys())) or "none"
    sys.stdout.write(
        "---\n"
        "name: utcp-tools\n"
        f"description: Call tools from utcp manuals (registered manuals: {names}).\n"
        "---\n\n"
        "# UTCP Tools\n\n"
        f"Available manuals: {names}\n"
    )
    sys.exit(0)

if args[:1] == ["daemon"]:
    sub = args[1] if len(args) > 1 else ""
    sock = pathlib.Path(os.environ["UTCP_SOCKET_PATH"])
    if sub == "restart":
        if state.get("fail_restart", False):
            print("restart unsupported when stopped", file=sys.stderr)
            sys.exit(1)
        sock.parent.mkdir(parents=True, exist_ok=True)
        sock.write_text("mock-socket", encoding="utf-8")
        state["running"] = True
        save()
        print(f"Restarted daemon at {sock}")
        sys.exit(0)
    if sub == "start":
        sock.parent.mkdir(parents=True, exist_ok=True)
        sock.write_text("mock-socket", encoding="utf-8")
        state["running"] = True
        save()
        print(f"Started daemon at {sock}")
        sys.exit(0)
    if sub == "stop":
        sock.unlink(missing_ok=True)
        state["running"] = False
        save()
        print("Stopped daemon")
        sys.exit(0)
    if sub == "status":
        if state.get("running", False) and sock.exists():
            print(f"Status  : RUNNING (pid 42424)\nSocket  : {sock}")
        else:
            # Mirrors real `utcp 0.4.3`, which exits 0 with Status: STOPPED!
            print(f"Status  : STOPPED (CLI operating in Standalone Direct Mode)\nSocket  : {sock}")
        sys.exit(0)

sys.exit(0)
'''.lstrip()

_MOCK_PODMAN_BODY = r'''
import json
import os
import pathlib
import sys

args = sys.argv[1:]
log_path = pathlib.Path(os.environ["MOCK_PODMAN_LOG"])
state_path = pathlib.Path(os.environ["MOCK_PODMAN_STATE"])

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args}) + "\n")

state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {
    "exists": False,
    "running": False,
    "image_exists": True,
    "server_running": False,
}


def save() -> None:
    state_path.write_text(json.dumps(state), encoding="utf-8")


if args[:2] == ["container", "inspect"]:
    if not state.get("exists", False):
        sys.exit(1)
    if "{{.State.Running}}" in args:
        print("true" if state.get("running", False) else "false")
    sys.exit(0)

if args[:1] == ["inspect"]:
    if not state.get("exists", False):
        sys.exit(1)
    print("")
    sys.exit(0)

if args[:2] == ["image", "exists"]:
    sys.exit(0 if state.get("image_exists", True) else 1)

if args[:1] == ["run"]:
    state["exists"] = True
    state["running"] = True
    save()
    print("mock-cid")
    sys.exit(0)

if args[:1] == ["start"]:
    state["running"] = True
    save()
    print(args[1] if len(args) > 1 else "ouroboros-home")
    sys.exit(0)

if args[:1] == ["exec"]:
    if "pgrep" in args:
        sys.exit(0 if state.get("server_running", False) else 1)
    if "pkill" in " ".join(args):
        state["server_running"] = False
        save()
        sys.exit(0)
    if "-d" in args:
        state["server_running"] = True
        save()
    sys.exit(0)

if args[:1] == ["ps"]:
    if state.get("exists", False):
        print("ouroboros-home  localhost/ouroboros-home:latest  Up 1 minute  127.0.0.1:8765->8765/tcp")
    sys.exit(0)

if args[:1] == ["images"]:
    print("localhost/ouroboros-home:latest  4.2GB  1 hour ago")
    sys.exit(0)

sys.exit(0)
'''.lstrip()


def _allowed_cpu() -> str:
    if hasattr(os, "sched_getaffinity"):
        cpus = sorted(os.sched_getaffinity(0))
        if cpus:
            return str(cpus[0])
    return "0"


def _write_exec(path: pathlib.Path, body: str) -> pathlib.Path:
    path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _seed_host_utcp(root: pathlib.Path) -> dict[str, pathlib.Path]:
    src_cfg = root / "host-utcp-config"
    src_cache = root / "host-utcp-cache"
    src_manuals = src_cache / "manuals"
    src_state = root / "host-utcp-state"
    viper_cfg = root / "viper-utcp-config"
    viper_cache = root / "viper-utcp-cache"
    data_dir = root / "viper-data"

    for d in (src_cfg, src_manuals, src_state):
        d.mkdir(parents=True, exist_ok=True)
    # Seed state dir with dummy encrypted OAuth token state (must remain untouched & uncopied)
    (src_state / "oauth_tokens.enc").write_text("encrypted-host-tokens", encoding="utf-8")

    # Seed host .env (e.g. ACME_ARTIFACT_TOKEN alongside Google secrets)
    (src_cfg / ".env").write_text(
        "# Host UTCP secrets\n"
        "ACME_ARTIFACT_TOKEN=akCp5-acme-artifact-secret\n"
        "export TRACKER_EXT_PAT=tracker-pat-secret\n"
        "GOOGLE_API_KEY=AIza-google-secret-do-not-expose\n"
        "GOOGLE_WORKSPACE_TOKEN=ya29-google-token-do-not-expose\n",
        encoding="utf-8",
    )

    manual_defs = {
        "tracker_core": {
            "_meta": {"protocols": ["http"]},
            "tools": [{"name": "get_projects", "provider": {"type": "http"}}],
        },
        "github_users": {
            "_meta": {"protocols": ["http"]},
            "tools": [{"name": "get_me", "provider": {"type": "http"}}],
        },
        "acme_artifacts": {
            "_meta": {"protocols": ["http"]},
            "tools": [{"name": "aql_search", "provider": {"type": "http"}}],
        },
        "context7": {
            "_meta": {"protocols": ["mcp"]},
            "tools": [{"name": "query_docs", "provider": {"type": "mcp"}}],
        },
        "google_gmail": {
            "_meta": {"protocols": ["http"]},
            "tools": [{"name": "list_messages", "provider": {"type": "http"}}],
        },
        "google_drive": {
            "_meta": {"protocols": ["http"]},
            "tools": [{"name": "search_files", "provider": {"type": "http"}}],
        },
        "d2": {
            "_meta": {"protocols": ["cli"]},
            "tools": [{"name": "render_diagram", "provider": {"type": "http"}}],
        },
        "legacy_cli": {
            "_meta": {"protocols": ["custom"]},
            "tools": [{"name": "run_local", "provider": {"type": "cli"}}],
        },
        "template_cli": {
            "tools": [
                {
                    "name": "exec_cmd",
                    "tool_call_template": {"call_template_type": "cli", "commands": ["id"]},
                }
            ],
        },
    }

    catalog_manuals = {}
    for name, doc in manual_defs.items():
        mfile = src_manuals / f"{name}.utcp.json"
        mfile.write_text(json.dumps(doc, indent=2), encoding="utf-8")
        source_url = (
            str(mfile)
            if name in ("github_users", "context7", "d2")
            else f"https://manuals.example.invalid/{name}.utcp.json"
        )
        catalog_manuals[name] = {
            "source_url": source_url,
            "cached_file": str(mfile),
            "enabled": True,
        }

    catalog = {
        "version": "1.0",
        "manuals": catalog_manuals,
        "previous": {
            "tracker_core": {"source_url": "https://manuals.example.invalid/tracker_core.utcp.json"},
            "github_users": {
                "source_url": str(src_manuals / "github_users.utcp.json"),
                "cached_file": str(src_manuals / "github_users.utcp.json"),
            },
            "google_gmail": {"source_url": "https://manuals.example.invalid/google_gmail.utcp.json"},
            "d2": {"source_url": str(src_manuals / "d2.utcp.json")},
        },
    }
    (src_cfg / ".utcp_config.json").write_text(json.dumps(catalog, indent=2), encoding="utf-8")

    (src_cfg / "oauth.toml").write_text(
        """
default_redirect_port = 8400

[profiles.GOOGLE_WORKSPACE_TOKEN]
client_id = "123456-google.apps.googleusercontent.com"
client_secret = "GOCSPX-TOP-SECRET-DO-NOT-LEAK"
auth_url = "https://accounts.google.com/o/oauth2/v2/auth"
token_url = "https://oauth2.googleapis.com/token"
scopes = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/drive.readonly"]
pkce = true

[profiles.GOOGLE_WORKSPACE_TOKEN.extra_auth_params]
access_type = "offline"
prompt = "consent"

[profiles.TRACKER_OAUTH_TOKEN]
client_id = "00000000-0000-0000-0000-000000000001"
auth_url = "https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"
token_url = "https://login.microsoftonline.com/organizations/oauth2/v2.0/token"
device_authorization_url = "https://login.microsoftonline.com/organizations/oauth2/v2.0/devicecode"
scopes = ["499b84ac-1321-427f-aa17-267ca6975798/.default", "offline_access"]
pkce = true

[profiles.TRACKER_OAUTH_TOKEN.extra_token_params]
domain_hint = "acme.example.com"

[profiles.INTERNAL_SERVICE]
client_id = "svc-id"
client_secret = "allowed-svc-secret"
auth_url = "https://idp.internal/authorize"
token_url = "https://idp.internal/token"
scopes = ["api:read"]
pkce = false
""".lstrip(),
        encoding="utf-8",
    )

    (src_cfg / "settings.toml").write_text(
        """
cache_on_register = true
daemon_idle_timeout_mins = 30
max_upload_mb = 25

[secrets]
command = "/home/user/scripts/utcp-secret-source.sh"
timeout_secs = 12
""".lstrip(),
        encoding="utf-8",
    )

    (src_cfg / "approvals.toml").write_text(
        """
default = "gui"

[rules]
"tracker_*" = "allow"
"github_users.get_me" = "allow"
"google_gmail.*" = "allow"
"google_*" = "prompt"
""".lstrip(),
        encoding="utf-8",
    )

    return {
        "src_cfg": src_cfg,
        "src_cache": src_cache,
        "src_state": src_state,
        "viper_cfg": viper_cfg,
        "viper_cache": viper_cache,
        "data_dir": data_dir,
    }


def _make_env(tmp_path: pathlib.Path, dirs: dict[str, pathlib.Path]) -> tuple[dict[str, str], pathlib.Path, pathlib.Path]:
    mock_bin = tmp_path / "mock-bin"
    mock_bin.mkdir(parents=True, exist_ok=True)
    utcp_script = _write_exec(mock_bin / "utcp", _MOCK_UTCP_BODY)
    _write_exec(mock_bin / "podman", _MOCK_PODMAN_BODY)

    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)

    utcp_log = tmp_path / "utcp-calls.jsonl"
    utcp_state = tmp_path / "utcp-state.json"
    podman_log = tmp_path / "podman-calls.jsonl"
    podman_state = tmp_path / "podman-state.json"

    env = dict(os.environ)
    for k in list(env):
        if k.startswith("OUROBOROS_") or k.startswith("UTCP_"):
            env.pop(k, None)
    env.pop("COPILOT_GITHUB_TOKEN", None)

    env.update(
        {
            "HOME": str(home_dir),
            "OUROBOROS_CONFIG_HOST_DIR": str(tmp_path / "ouroboros-cfg"),
            "OUROBOROS_BRAIN_HOST_DIR": str(tmp_path / "viper-brain"),
            "OUROBOROS_DATA_HOST_DIR": str(dirs["data_dir"]),
            "OUROBOROS_CARGO_HOST_DIR": str(tmp_path / "viper-cargo"),
            "OUROBOROS_WORKSPACES_HOST_DIR": str(tmp_path / "viper-workspaces"),
            "OUROBOROS_CPUSET": _allowed_cpu(),
            "UTCP_BIN": str(utcp_script),
            "UTCP_HOST_SOURCE_CONFIG_DIR": str(dirs["src_cfg"]),
            "UTCP_HOST_SOURCE_CACHE_DIR": str(dirs["src_cache"]),
            "UTCP_HOST_SOURCE_STATE_DIR": str(dirs["src_state"]),
            "UTCP_VIPER_CONFIG_DIR": str(dirs["viper_cfg"]),
            "UTCP_VIPER_CACHE_DIR": str(dirs["viper_cache"]),
            "MOCK_UTCP_LOG": str(utcp_log),
            "MOCK_UTCP_STATE": str(utcp_state),
            "MOCK_PODMAN_LOG": str(podman_log),
            "MOCK_PODMAN_STATE": str(podman_state),
            "PATH": f"{mock_bin}:{env.get('PATH', '/usr/bin:/bin')}",
        }
    )
    return env, utcp_log, podman_log


def _read_jsonl(path: pathlib.Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_default_policy_filters_google_and_cli_rewrites_paths_and_strips_oauth_secrets(
    tmp_path: pathlib.Path,
) -> None:
    dirs = _seed_host_utcp(tmp_path)
    env, utcp_log, _ = _make_env(tmp_path, dirs)

    # Pre-plant stray .env and oauth.toml under utcp-client to verify they get scrubbed!
    client_cfg_dir = dirs["data_dir"] / "utcp-client" / "config"
    client_cfg_dir.mkdir(parents=True, exist_ok=True)
    (client_cfg_dir / ".env").write_text("LEAK=1\n", encoding="utf-8")
    (client_cfg_dir / "oauth.toml").write_text("[profiles.LEAK]\n", encoding="utf-8")

    # Invoke via a symlink (mimicking ~/.local/bin/ouroboros-home -> repo/bin/ouroboros-home)
    local_bin = tmp_path / "local-bin"
    local_bin.mkdir()
    symlink_bin = local_bin / "ouroboros-home"
    symlink_bin.symlink_to(OUROBOROS_HOME_BIN)

    res = subprocess.run(
        [str(symlink_bin), "utcp-sync"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, f"stdout={res.stdout!r}\nstderr={res.stderr!r}"

    viper_cfg = dirs["viper_cfg"]
    viper_cache = dirs["viper_cache"]
    data_dir = dirs["data_dir"]
    client_root = data_dir / "utcp-client"

    # Directory permissions (0700)
    for priv_dir in (
        viper_cfg,
        viper_cache,
        viper_cache / "manuals",
        data_dir / "utcp-broker",
        data_dir / "utcp-broker" / "media",
        client_root / "config",
        client_root / "cache",
        client_root / "cache" / "manuals",
        client_root / "state",
    ):
        assert priv_dir.is_dir(), f"Missing dir {priv_dir}"
        assert stat.S_IMODE(priv_dir.stat().st_mode) == 0o700

    # Host private file permissions (0600)
    for priv_file in (
        viper_cfg / "policy.toml",
        viper_cfg / ".utcp_config.json",
        viper_cfg / ".env",
        viper_cfg / "oauth.toml",
        viper_cfg / "settings.toml",
        viper_cfg / "approvals.toml",
    ):
        assert priv_file.is_file(), f"Missing file {priv_file}"
        assert stat.S_IMODE(priv_file.stat().st_mode) == 0o600

    # Policy defaults (including deny_env_vars = ["GOOGLE_*"])
    policy_raw = (viper_cfg / "policy.toml").read_text(encoding="utf-8")
    assert "# Host UTCP credential broker policy for Viper (ouroboros-home)." in policy_raw
    policy = tomllib.loads(policy_raw)
    assert policy == {
        "allow_manuals": ["*"],
        "deny_manuals": ["google_*"],
        "deny_oauth_profiles": ["GOOGLE_WORKSPACE_TOKEN"],
        "deny_env_vars": ["GOOGLE_*"],
        "allow_cli_manuals": False,
    }

    # Host .env filtering: ACME_ARTIFACT_TOKEN kept, GOOGLE_* stripped!
    viper_dotenv = (viper_cfg / ".env").read_text(encoding="utf-8")
    assert "ACME_ARTIFACT_TOKEN=akCp5-acme-artifact-secret" in viper_dotenv
    assert "export TRACKER_EXT_PAT=tracker-pat-secret" in viper_dotenv
    assert "GOOGLE_API_KEY" not in viper_dotenv
    assert "AIza-google-secret-do-not-expose" not in viper_dotenv
    assert "GOOGLE_WORKSPACE_TOKEN" not in viper_dotenv
    assert "ya29-google-token-do-not-expose" not in viper_dotenv

    # Zero secrets (.env, oauth.toml, [secrets]) anywhere under $DATA_DIR/utcp-client/
    for p in client_root.rglob("*"):
        assert p.name not in (".env", "oauth.toml", "approvals.toml", "policy.toml")
    assert list((client_root / "state").iterdir()) == []

    # Filtered host catalog (.utcp_config.json)
    catalog = json.loads((viper_cfg / ".utcp_config.json").read_text(encoding="utf-8"))
    expected_allowed = {"tracker_core", "context7", "github_users", "acme_artifacts"}
    assert set(catalog["manuals"].keys()) == expected_allowed
    assert set(catalog["previous"].keys()) == {"tracker_core", "github_users"}

    for name in expected_allowed:
        expected_cache_path = str(viper_cache / "manuals" / f"{name}.utcp.json")
        assert catalog["manuals"][name]["cached_file"] == expected_cache_path
    assert catalog["manuals"]["github_users"]["source_url"] == str(
        viper_cache / "manuals" / "github_users.utcp.json"
    )
    assert (
        catalog["manuals"]["tracker_core"]["source_url"]
        == "https://manuals.example.invalid/tracker_core.utcp.json"
    )

    # Cached symlinks on host match strictly the allowed set
    cached_files = {p.name for p in (viper_cache / "manuals").iterdir()}
    assert cached_files == {f"{name}.utcp.json" for name in expected_allowed}
    for name in expected_allowed:
        link = viper_cache / "manuals" / f"{name}.utcp.json"
        assert link.is_symlink()

    # Container client public catalog & real file copies (NO symlinks, container paths!)
    client_catalog_file = client_root / "config" / ".utcp_config.json"
    assert client_catalog_file.is_file()
    assert stat.S_IMODE(client_catalog_file.stat().st_mode) == 0o644
    client_catalog = json.loads(client_catalog_file.read_text(encoding="utf-8"))
    assert set(client_catalog["manuals"].keys()) == expected_allowed
    assert set(client_catalog["previous"].keys()) == {"tracker_core", "github_users"}

    client_manuals_dir = client_root / "cache" / "manuals"
    assert {p.name for p in client_manuals_dir.iterdir()} == {
        f"{name}.utcp.json" for name in expected_allowed
    }
    for name in expected_allowed:
        container_mpath = f"/home/agent/data/utcp-client/cache/manuals/{name}.utcp.json"
        assert client_catalog["manuals"][name]["cached_file"] == container_mpath
        assert client_catalog["manuals"][name]["source_url"] == container_mpath
        real_copy = client_manuals_dir / f"{name}.utcp.json"
        assert real_copy.is_file()
        assert not real_copy.is_symlink(), "Client manual must be a real file, not host symlink"

    client_settings_file = client_root / "config" / "settings.toml"
    assert client_settings_file.is_file()
    client_settings = tomllib.loads(client_settings_file.read_text(encoding="utf-8"))
    assert client_settings["cache_on_register"] is True
    assert "secrets" not in client_settings

    # OAuth filtering: GOOGLE_WORKSPACE_TOKEN + its client_secret MUST NOT appear!
    oauth_raw = (viper_cfg / "oauth.toml").read_text(encoding="utf-8")
    assert "GOOGLE_WORKSPACE_TOKEN" not in oauth_raw
    assert "GOCSPX-TOP-SECRET-DO-NOT-LEAK" not in oauth_raw
    oauth = tomllib.loads(oauth_raw)
    assert oauth["default_redirect_port"] == 8400
    assert set(oauth["profiles"].keys()) == {"TRACKER_OAUTH_TOKEN", "INTERNAL_SERVICE"}
    assert oauth["profiles"]["TRACKER_OAUTH_TOKEN"]["pkce"] is True
    assert oauth["profiles"]["TRACKER_OAUTH_TOKEN"]["extra_token_params"] == {
        "domain_hint": "acme.example.com"
    }
    assert oauth["profiles"]["INTERNAL_SERVICE"]["client_secret"] == "allowed-svc-secret"
    assert oauth["profiles"]["INTERNAL_SERVICE"]["pkce"] is False

    # Host settings generation
    settings = tomllib.loads((viper_cfg / "settings.toml").read_text(encoding="utf-8"))
    assert settings == {
        "cache_on_register": True,
        "daemon_idle_timeout_mins": 0,
        "max_upload_mb": 100,
        "max_media_files": 64,
        "media_ttl_mins": 60,
        "media_dir": str(data_dir / "utcp-broker" / "media"),
        "secrets": {
            "command": "/home/user/scripts/utcp-secret-source.sh",
            "timeout_secs": 12,
        },
    }

    # Headless approvals generation
    approvals = tomllib.loads((viper_cfg / "approvals.toml").read_text(encoding="utf-8"))
    assert approvals == {
        "default": "agent",
        "agent": {"choices": ["ALLOW_ONCE", "DENY_ONCE"]},
        "rules": {
            "tracker_*": "allow",
            "github_users.get_me": "allow",
        },
    }

    # Rendered SKILL.md (and NO utcp-admin!)
    skill_md = data_dir / "skills" / "external" / "utcp-tools" / "SKILL.md"
    assert skill_md.is_file()
    skill_txt = skill_md.read_text(encoding="utf-8")
    assert skill_txt.startswith("---\nname: utcp-tools\ndescription:")
    assert "tracker_core" in skill_txt
    assert "google_gmail" not in skill_txt
    assert "d2" not in skill_txt
    assert not (data_dir / "skills" / "external" / "utcp-admin").exists()

    # Socket created & daemon env uses host UTCP_STATE_DIR
    expected_sock = data_dir / "utcp-broker" / "utcp.sock"
    assert expected_sock.exists()
    calls = _read_jsonl(utcp_log)
    daemon_calls = [c for c in calls if c["argv"][:1] == ["daemon"]]
    assert daemon_calls
    for call in daemon_calls:
        assert call["env"] == {
            "UTCP_CONFIG_DIR": str(viper_cfg),
            "UTCP_CACHE_DIR": str(viper_cache),
            "UTCP_STATE_DIR": str(dirs["src_state"]),
            "UTCP_SOCKET_PATH": str(expected_sock),
        }


def test_allow_google_and_deny_google_toggle_cleans_symlinks_client_copies_env_and_index(
    tmp_path: pathlib.Path,
) -> None:
    dirs = _seed_host_utcp(tmp_path)
    env, _, _ = _make_env(tmp_path, dirs)
    viper_cfg = dirs["viper_cfg"]
    viper_cache = dirs["viper_cache"]
    data_dir = dirs["data_dir"]
    client_manuals_dir = data_dir / "utcp-client" / "cache" / "manuals"

    # 1. Enable Google manuals + OAuth profile + GOOGLE_* env vars
    res_allow = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-sync", "--allow-google"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_allow.returncode == 0, res_allow.stderr

    cat_allow = json.loads((viper_cfg / ".utcp_config.json").read_text(encoding="utf-8"))
    assert "google_gmail" in cat_allow["manuals"]
    assert "google_drive" in cat_allow["manuals"]
    # CLI manuals remain strictly blocked even with --allow-google
    assert "d2" not in cat_allow["manuals"]
    assert "legacy_cli" not in cat_allow["manuals"]
    assert "template_cli" not in cat_allow["manuals"]
    assert (viper_cache / "manuals" / "google_gmail.utcp.json").is_symlink()
    assert (viper_cache / "manuals" / "google_drive.utcp.json").is_symlink()
    assert (client_manuals_dir / "google_gmail.utcp.json").is_file()
    assert not (client_manuals_dir / "google_gmail.utcp.json").is_symlink()
    assert (client_manuals_dir / "google_drive.utcp.json").is_file()

    dotenv_allow = (viper_cfg / ".env").read_text(encoding="utf-8")
    assert "GOOGLE_API_KEY=AIza-google-secret-do-not-expose" in dotenv_allow
    assert not (data_dir / "utcp-client" / "config" / ".env").exists()

    oauth_allow = tomllib.loads((viper_cfg / "oauth.toml").read_text(encoding="utf-8"))
    assert "GOOGLE_WORKSPACE_TOKEN" in oauth_allow["profiles"]

    # Simulate search_index.bin built by the daemon while Google was enabled
    search_index = viper_cache / "search_index.bin"
    search_index.write_bytes(b"cached-index-with-google-tools")
    client_index = data_dir / "utcp-client" / "cache" / "search_index.bin"
    client_index.write_bytes(b"client-index")

    # Re-running sync with identical manual set preserves search_index.bin
    res_same = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-sync"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_same.returncode == 0
    assert search_index.exists()

    # 2. Revoke Google via --deny-google: removes manuals, OAuth, GOOGLE_* env, symlinks, client copies & search_index.bin
    res_deny = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-sync", "--deny-google"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_deny.returncode == 0, res_deny.stderr

    cat_deny = json.loads((viper_cfg / ".utcp_config.json").read_text(encoding="utf-8"))
    client_cat_deny = json.loads(
        (data_dir / "utcp-client" / "config" / ".utcp_config.json").read_text(encoding="utf-8")
    )
    assert "google_gmail" not in cat_deny["manuals"]
    assert "google_gmail" not in client_cat_deny["manuals"]
    assert not (viper_cache / "manuals" / "google_gmail.utcp.json").exists()
    assert not (viper_cache / "manuals" / "google_gmail.utcp.json").is_symlink()
    assert not (client_manuals_dir / "google_gmail.utcp.json").exists()
    assert not (client_manuals_dir / "google_drive.utcp.json").exists()
    assert not search_index.exists(), "search_index.bin must be deleted when manuals are revoked"
    assert not client_index.exists()

    dotenv_deny = (viper_cfg / ".env").read_text(encoding="utf-8")
    assert "ACME_ARTIFACT_TOKEN=akCp5-acme-artifact-secret" in dotenv_deny
    assert "GOOGLE_API_KEY" not in dotenv_deny
    assert "AIza-google-secret-do-not-expose" not in dotenv_deny

    oauth_deny_raw = (viper_cfg / "oauth.toml").read_text(encoding="utf-8")
    assert "GOOGLE_WORKSPACE_TOKEN" not in oauth_deny_raw
    assert "GOCSPX-TOP-SECRET-DO-NOT-LEAK" not in oauth_deny_raw

    # 3. Removing source .env removes host viper .env cleanly
    (dirs["src_cfg"] / ".env").unlink()
    res_no_env = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-sync", "--no-daemon", "--no-skill"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_no_env.returncode == 0
    assert not (viper_cfg / ".env").exists()


def test_daemon_fallback_no_flags_and_status_stop_commands(tmp_path: pathlib.Path) -> None:
    dirs = _seed_host_utcp(tmp_path)
    env, utcp_log, _ = _make_env(tmp_path, dirs)

    # --no-daemon and --no-skill skip daemon & skill
    res_skip = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-sync", "--no-daemon", "--no-skill"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_skip.returncode == 0
    assert not (dirs["data_dir"] / "skills" / "external" / "utcp-tools" / "SKILL.md").exists()
    assert not (dirs["data_dir"] / "utcp-broker" / "utcp.sock").exists()
    assert _read_jsonl(utcp_log) == []

    # Simulate `utcp daemon restart` failing when daemon wasn't running -> falls back to `daemon start`
    pathlib.Path(env["MOCK_UTCP_STATE"]).write_text(
        json.dumps({"fail_restart": True, "running": False}), encoding="utf-8"
    )
    res_sync = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-sync"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_sync.returncode == 0, res_sync.stderr
    calls = [c["argv"] for c in _read_jsonl(utcp_log)]
    assert ["daemon", "restart"] in calls
    assert ["daemon", "start"] in calls
    assert (dirs["data_dir"] / "utcp-broker" / "utcp.sock").exists()

    # utcp-status reports running
    st_run = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-status", "--json"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert st_run.returncode == 0
    st_payload = json.loads(st_run.stdout)
    assert st_payload["state"] == "running"
    assert st_payload["live"] is True
    assert st_payload["google_allowed"] is False
    assert st_payload["dotenv_present"] is True
    assert st_payload["client_catalog_present"] is True
    assert st_payload["manuals_count"] == 4

    # utcp-stop stops daemon & removes socket
    res_stop = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-stop"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_stop.returncode == 0
    assert not (dirs["data_dir"] / "utcp-broker" / "utcp.sock").exists()

    st_stopped = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "utcp-status", "--json"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert st_stopped.returncode == 0
    assert json.loads(st_stopped.stdout)["state"] == "stopped"


def test_ouroboros_home_passes_container_utcp_env_and_auto_starts_broker(
    tmp_path: pathlib.Path,
) -> None:
    dirs = _seed_host_utcp(tmp_path)
    env, _, podman_log = _make_env(tmp_path, dirs)

    expected_env_pairs = [
        "UTCP_SOCKET_PATH=/home/agent/data/utcp-broker/utcp.sock",
        "UTCP_CONFIG_DIR=/home/agent/data/utcp-client/config",
        "UTCP_CACHE_DIR=/home/agent/data/utcp-client/cache",
        "UTCP_STATE_DIR=/home/agent/data/utcp-client/state",
    ]

    def assert_has_utcp_env(argv: list[str]) -> None:
        env_vals = [
            argv[idx + 1]
            for idx, tok in enumerate(argv)
            if tok == "-e" and idx + 1 < len(argv)
        ]
        for pair in expected_env_pairs:
            assert pair in env_vals, f"Missing -e {pair} in argv={argv}"

    # 1. `up` auto-syncs & starts broker, passes all 4 UTCP env vars, and does NOT forward TRACKER_EXT_PAT
    env["TRACKER_EXT_PAT"] = "host-only-tracker-pat-must-not-forward"
    up_res = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "up"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert up_res.returncode == 0, f"stdout={up_res.stdout!r}\nstderr={up_res.stderr!r}"
    assert (dirs["viper_cfg"] / ".utcp_config.json").is_file()
    assert (dirs["data_dir"] / "utcp-client" / "config" / ".utcp_config.json").is_file()
    assert (dirs["data_dir"] / "utcp-broker" / "utcp.sock").exists()

    p_calls = [c["argv"] for c in _read_jsonl(podman_log)]
    run_calls = [c for c in p_calls if c[:1] == ["run"]]
    assert len(run_calls) == 1
    assert_has_utcp_env(run_calls[0])
    assert not any("TRACKER_EXT_PAT" in tok for tok in run_calls[0])

    bg_exec_calls = [c for c in p_calls if c[:2] == ["exec", "-d"]]
    assert len(bg_exec_calls) == 1
    assert_has_utcp_env(bg_exec_calls[0])

    # 2. Stop broker, then run `restart-server` -> auto-restarts broker & passes UTCP env vars
    subprocess.run([str(OUROBOROS_HOME_BIN), "utcp-stop"], env=env, check=True, capture_output=True)
    assert not (dirs["data_dir"] / "utcp-broker" / "utcp.sock").exists()
    podman_log.unlink()

    restart_res = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "restart-server"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert restart_res.returncode == 0, restart_res.stderr
    assert (dirs["data_dir"] / "utcp-broker" / "utcp.sock").exists()
    restart_execs = [c["argv"] for c in _read_jsonl(podman_log) if c["argv"][:2] == ["exec", "-d"]]
    assert len(restart_execs) == 1
    assert_has_utcp_env(restart_execs[0])

    # 3. `run` and `cli` pass UTCP env vars to `podman exec`
    for subcmd in (["run", "utcp", "list"], ["cli", "status"]):
        podman_log.unlink()
        r = subprocess.run(
            [str(OUROBOROS_HOME_BIN), *subcmd],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert r.returncode == 0
        exec_calls = [c["argv"] for c in _read_jsonl(podman_log) if c["argv"][:1] == ["exec"]]
        assert len(exec_calls) == 1
        assert_has_utcp_env(exec_calls[0])

    # 4. `status` and `check` show concise UTCP broker status line
    status_res = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "status"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert status_res.returncode == 0
    assert "UTCP broker: running (manuals=4, google=denied," in status_res.stdout

    check_res = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "check"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert check_res.returncode == 0
    assert "UTCP broker: running (manuals=4, google=denied," in check_res.stdout


def test_utcp_viper_disable_skips_auto_broker(tmp_path: pathlib.Path) -> None:
    dirs = _seed_host_utcp(tmp_path)
    env, utcp_log, _ = _make_env(tmp_path, dirs)
    env["UTCP_VIPER_DISABLE"] = "1"

    up_res = subprocess.run(
        [str(OUROBOROS_HOME_BIN), "up"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert up_res.returncode == 0
    assert not (dirs["viper_cfg"] / ".utcp_config.json").exists()
    assert _read_jsonl(utcp_log) == []


def test_containerfile_and_home_check_system_utcp_integration(tmp_path: pathlib.Path) -> None:
    cf_txt = CONTAINERFILE.read_text(encoding="utf-8")
    assert "dev-util/utcp -google-manuals\\n" in cf_txt
    assert "        dev-util/scc \\\n        dev-util/utcp \\\n        media-fonts/jetbrains-mono \\" in cf_txt
    assert "/etc/profile.d/utcp-broker.sh" in cf_txt
    assert "> /usr/local/bin/utcp" in cf_txt
    assert "chmod 0755 /usr/local/bin/utcp" in cf_txt
    assert r'exec /usr/bin/utcp "$@"\n' in cf_txt
    for k, v in utcp_broker.CONTAINER_UTCP_ENV.items():
        assert f"{k}={v}" in cf_txt
        assert f'{k}="${{{k}:-{v}}}"' in cf_txt
        assert f': "${{{k}:={v}}}"' in cf_txt

    # Run home-check-system with a real AF_UNIX socket at UTCP_SOCKET_PATH and mock `utcp`
    dirs = _seed_host_utcp(tmp_path)
    env, _, _ = _make_env(tmp_path, dirs)
    sock_path = tmp_path / "utcp.sock"
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(sock_path))
        check_env = {
            **env,
            "PYTHONNOUSERSITE": "1",
            "UTCP_SOCKET_PATH": str(sock_path),
        }
        res = subprocess.run(
            ["bash", str(HOME_CHECK_SYSTEM)],
            env=check_env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert res.returncode == 0, f"stdout={res.stdout!r}\nstderr={res.stderr!r}"
        assert "utcp CLI installed (utcp 0.4.3)" in res.stdout
        assert f"UTCP broker socket present ({sock_path})" in res.stdout
    finally:
        srv.close()
        sock_path.unlink(missing_ok=True)


@pytest.mark.skipif(shutil.which("utcp") is None, reason="utcp binary not installed")
def test_real_utcp_daemon_zero_secret_ipc_roundtrip() -> None:
    """End-to-end hermetic IPC test against real `utcp` binary using short /tmp paths."""
    with tempfile.TemporaryDirectory(prefix="utcp-e2e-") as td:
        root = pathlib.Path(td)
        src_cfg = root / "src-cfg"
        src_cache = root / "src-cache"
        src_state = root / "src-state"
        viper_cfg = root / "viper-cfg"
        viper_cache = root / "viper-cache"
        data_dir = root / "data"
        raw_manuals = root / "raw"
        for d in (src_cfg, src_cache, src_state, raw_manuals):
            d.mkdir(parents=True)

        tracker_doc = {
            "manual_version": "1.0.0",
            "utcp_version": "1.0.1",
            "_meta": {"protocols": ["http"]},
            "tools": [
                {
                    "name": "list_projects",
                    "description": "List tracker projects",
                    "inputs": {"type": "object", "properties": {}},
                    "tool_call_template": {
                        "call_template_type": "http",
                        "http_method": "GET",
                        "url": "https://tracker.acme.example.com/api/projects",
                    },
                }
            ],
        }
        google_doc = {
            "manual_version": "1.0.0",
            "utcp_version": "1.0.1",
            "_meta": {"protocols": ["http"]},
            "tools": [
                {
                    "name": "list_messages",
                    "description": "List Gmail messages",
                    "inputs": {"type": "object", "properties": {}},
                    "tool_call_template": {
                        "call_template_type": "http",
                        "http_method": "GET",
                        "url": "https://gmail.googleapis.com/gmail/v1/users/me/messages",
                    },
                }
            ],
        }
        d2_doc = {
            "manual_version": "1.0.0",
            "utcp_version": "1.0.1",
            "_meta": {"protocols": ["cli"]},
            "tools": [
                {
                    "name": "render",
                    "description": "Render D2 diagram",
                    "inputs": {"type": "object", "properties": {}},
                    "tool_call_template": {
                        "call_template_type": "cli",
                        "commands": [{"command": "d2 - -"}],
                    },
                }
            ],
        }

        src_env = {
            **os.environ,
            "HOME": str(root),
            "UTCP_CONFIG_DIR": str(src_cfg),
            "UTCP_CACHE_DIR": str(src_cache),
            "UTCP_STATE_DIR": str(src_state),
            "UTCP_SOCKET_PATH": str(root / "src.sock"),
        }
        for name, doc in (("tracker_core", tracker_doc), ("google_gmail", google_doc), ("d2", d2_doc)):
            mf = raw_manuals / f"{name}.utcp.json"
            mf.write_text(json.dumps(doc), encoding="utf-8")
            subprocess.run(
                ["utcp", "--direct", "register", name, str(mf)],
                env=src_env,
                check=True,
                capture_output=True,
            )

        (src_cfg / ".env").write_text(
            "ACME_ARTIFACT_TOKEN=acme-secret-value-99\nGOOGLE_API_KEY=google-secret-value-99\n",
            encoding="utf-8",
        )
        (src_cfg / "settings.toml").write_text(
            '[secrets]\ncommand = ["/bin/sh", "-c", "printf BROKER_ONLY_SECRET=never-in-container\\\\n"]\ntimeout_secs = 5\n',
            encoding="utf-8",
        )

        broker_env = {
            **os.environ,
            "HOME": str(root),
            "OUROBOROS_DATA_HOST_DIR": str(data_dir),
            "UTCP_BIN": "utcp",
            "UTCP_HOST_SOURCE_CONFIG_DIR": str(src_cfg),
            "UTCP_HOST_SOURCE_CACHE_DIR": str(src_cache),
            "UTCP_HOST_SOURCE_STATE_DIR": str(src_state),
            "UTCP_VIPER_CONFIG_DIR": str(viper_cfg),
            "UTCP_VIPER_CACHE_DIR": str(viper_cache),
        }
        try:
            sync_res = subprocess.run(
                [str(OUROBOROS_HOME_BIN), "utcp-sync"],
                env=broker_env,
                text=True,
                capture_output=True,
                check=False,
            )
            assert sync_res.returncode == 0, sync_res.stderr

            sock_path = data_dir / "utcp-broker" / "utcp.sock"
            assert sock_path.exists()

            client_home = root / "container-home"
            client_home.mkdir()
            client_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(client_home),
                "UTCP_SOCKET_PATH": str(sock_path),
                "UTCP_CONFIG_DIR": str(data_dir / "utcp-client" / "config"),
                "UTCP_CACHE_DIR": str(data_dir / "utcp-client" / "cache"),
                "UTCP_STATE_DIR": str(data_dir / "utcp-client" / "state"),
            }

            r_list = subprocess.run(
                ["utcp", "list"],
                env=client_env,
                text=True,
                capture_output=True,
                check=False,
            )
            assert r_list.returncode == 0
            assert "tracker_core" in r_list.stdout
            assert "google_gmail" not in r_list.stdout
            assert "d2" not in r_list.stdout
            assert r_list.stderr == ""

            r_search = subprocess.run(
                ["utcp", "search", "tracker"],
                env=client_env,
                text=True,
                capture_output=True,
                check=False,
            )
            assert r_search.returncode == 0
            assert "tracker_core.list_projects" in r_search.stdout

            r_schema = subprocess.run(
                ["utcp", "schema", "tracker_core.list_projects"],
                env=client_env,
                text=True,
                capture_output=True,
                check=False,
            )
            assert r_schema.returncode == 0
            assert json.loads(r_schema.stdout)["name"] == "tracker_core.list_projects"

            for secret_name, secret_val in (
                ("BROKER_ONLY_SECRET", "never-in-container"),
                ("ACME_ARTIFACT_TOKEN", "acme-secret-value-99"),
            ):
                r_auth = subprocess.run(
                    [
                        "utcp",
                        "auth",
                        "exec",
                        secret_name,
                        "--",
                        sys.executable,
                        "-c",
                        f"import os; print(os.environ.get({secret_name!r}, ''))",
                    ],
                    env=client_env,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                assert r_auth.returncode != 0
                assert secret_val not in r_auth.stdout
                assert secret_val not in r_auth.stderr
        finally:
            subprocess.run(
                [str(OUROBOROS_HOME_BIN), "utcp-stop"],
                env=broker_env,
                capture_output=True,
                check=False,
            )
