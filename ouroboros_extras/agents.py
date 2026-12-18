"""Registry and profile resolution for local and remote Ouroboros agents.

Preserves backward compatibility for the default ``viper`` agent (paths under
``~/.local/share/ouroboros-*``, container ``ouroboros-home``, port ``8765``,
branch ``ouroboros``) while allowing additional named agents (``hydra``,
``medusa``, remote VPS instances) to be used via ``-a <name>`` or registered
in ``~/.config/ouroboros/agents.json``.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
import pathlib
import re
import shlex
import sys
import urllib.parse
import zlib

DEFAULT_AGENT_NAME = "viper"
DEFAULT_TRUNK_BRANCH = "ouroboros"
DEFAULT_VIPER_PORT = 8765
DEFAULT_VIPER_DISCORD_CHAT_ID: int | None = None
DEFAULT_SEED_REPO = "https://github.com/razzant/ouroboros.git"

_AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


@dataclass(frozen=True)
class AgentProfile:
    """Resolved connection, container, path, and git branch metadata for an agent."""

    name: str
    display_name: str
    container_name: str
    hostname: str
    port: int
    url: str
    brain_dir: pathlib.Path
    data_dir: pathlib.Path
    cargo_dir: pathlib.Path
    workspaces_dir: pathlib.Path
    brain_branch: str
    trunk_branch: str
    discord_chat_id: int | None
    discord_label: str | None
    is_remote: bool
    registered: bool

    @property
    def ws_url(self) -> str:
        parsed = urllib.parse.urlparse(self.url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        base_path = parsed.path.rstrip("/")
        return urllib.parse.urlunparse(
            (scheme, parsed.netloc, f"{base_path}/ws", "", "", "")
        )

    def api_url(self, path: str) -> str:
        rel = path if path.startswith("/") else f"/{path}"
        return f"{self.url.rstrip('/')}{rel}"

    @property
    def dialog_db(self) -> pathlib.Path:
        return self.data_dir / "state" / "dialog.sqlite"

    @property
    def events_log(self) -> pathlib.Path:
        return self.data_dir / "logs" / "events.jsonl"

    @property
    def tools_log(self) -> pathlib.Path:
        return self.data_dir / "logs" / "tools.jsonl"


def config_dir_path() -> pathlib.Path:
    for env_key in ("OUROBOROS_CONFIG_DIR", "OUROBOROS_CONFIG_HOST_DIR"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return pathlib.Path(val).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return pathlib.Path(xdg).expanduser() / "ouroboros"
    return pathlib.Path.home() / ".config" / "ouroboros"


def agents_file_path() -> pathlib.Path:
    override = os.environ.get("OUROBOROS_AGENTS_FILE", "").strip()
    if override:
        return pathlib.Path(override).expanduser()
    return config_dir_path() / "agents.json"


def normalize_agent_name(raw: str) -> str:
    name = raw.strip().lower()
    if not _AGENT_NAME_RE.match(name):
        raise ValueError(
            f"Invalid agent name {raw!r}; use lowercase letters, digits, '-' or '_'."
        )
    return name


def _is_loopback_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1", "")


def _derived_port(name: str) -> int:
    # Deterministic offset in 8766..8999 so unregistered `-a <name>` works
    # consistently across both `ouroboros-home` and `ouroboros-chat`.
    return 8766 + (zlib.crc32(name.encode("utf-8")) % 234)


def _display_name_for(name: str) -> str:
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", name) if part) or name


def _default_raw_profile(name: str) -> dict:
    home = pathlib.Path.home()
    if name == DEFAULT_AGENT_NAME:
        return {
            "display_name": "Viper",
            "container_name": "ouroboros-home",
            "hostname": "viper",
            "port": DEFAULT_VIPER_PORT,
            "url": f"http://127.0.0.1:{DEFAULT_VIPER_PORT}",
            "brain_dir": str(home / ".local" / "share" / "ouroboros-brain"),
            "data_dir": str(home / ".local" / "share" / "ouroboros-data"),
            "cargo_dir": str(home / ".local" / "share" / "ouroboros-cargo"),
            "workspaces_dir": str(home / "agent-workspaces"),
            "brain_branch": DEFAULT_TRUNK_BRANCH,
            "trunk_branch": DEFAULT_TRUNK_BRANCH,
            "discord_chat_id": DEFAULT_VIPER_DISCORD_CHAT_ID,
            "discord_label": None,
            "remote": False,
        }

    port = _derived_port(name)
    root = home / ".local" / "share" / "ouroboros-agents" / name
    return {
        "display_name": _display_name_for(name),
        "container_name": f"ouroboros-{name}",
        "hostname": name,
        "port": port,
        "url": f"http://127.0.0.1:{port}",
        "brain_dir": str(root / "brain"),
        "data_dir": str(root / "data"),
        "cargo_dir": str(root / "cargo"),
        "workspaces_dir": str(root / "workspaces"),
        "brain_branch": name,
        "trunk_branch": DEFAULT_TRUNK_BRANCH,
        "discord_chat_id": None,
        "discord_label": None,
        "remote": False,
    }


def load_registry() -> dict[str, dict]:
    path = agents_file_path()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Failed to read agent registry {path}: {exc}") from exc
    if isinstance(raw, dict) and isinstance(raw.get("agents"), dict):
        entries = raw["agents"]
    elif isinstance(raw, dict):
        entries = raw
    else:
        raise RuntimeError(f"Invalid agent registry format in {path}: expected JSON object")
    return {str(k).strip().lower(): dict(v) for k, v in entries.items() if isinstance(v, dict)}


def save_registry(entries: dict[str, dict]) -> pathlib.Path:
    path = agents_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"agents": {k: entries[k] for k in sorted(entries)}}
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def resolve_agent(
    agent_name: str | None = None,
    *,
    url_override: str | None = None,
    port_override: int | None = None,
) -> AgentProfile:
    """Resolve an agent profile from registry defaults and environment overrides."""
    raw_name = (
        agent_name
        or os.environ.get("OUROBOROS_AGENT", "").strip()
        or DEFAULT_AGENT_NAME
    )
    name = normalize_agent_name(raw_name)
    registry = load_registry()
    registered = name in registry
    merged = _default_raw_profile(name)
    if registered:
        merged.update({k: v for k, v in registry[name].items() if v is not None})

    # Environment variable compatibility (preserving legacy OUROBOROS_* hooks)
    if env_host := os.environ.get("OUROBOROS_HOSTNAME", "").strip():
        merged["hostname"] = env_host
    if env_brain := os.environ.get("OUROBOROS_BRAIN_HOST_DIR", "").strip():
        merged["brain_dir"] = env_brain
    if env_data := os.environ.get("OUROBOROS_DATA_HOST_DIR", "").strip():
        merged["data_dir"] = env_data
    if env_cargo := os.environ.get("OUROBOROS_CARGO_HOST_DIR", "").strip():
        merged["cargo_dir"] = env_cargo
    if env_ws := os.environ.get("OUROBOROS_WORKSPACES_HOST_DIR", "").strip():
        merged["workspaces_dir"] = env_ws
    if env_branch := os.environ.get("OUROBOROS_BRAIN_BRANCH", "").strip():
        merged["brain_branch"] = env_branch
    if env_trunk := os.environ.get("OUROBOROS_TRUNK_BRANCH", "").strip():
        merged["trunk_branch"] = env_trunk
    if env_discord_id := os.environ.get("OUROBOROS_DISCORD_CHAT_ID", "").strip():
        merged["discord_chat_id"] = int(env_discord_id)
    if env_discord_label := os.environ.get("OUROBOROS_DISCORD_LABEL", "").strip():
        merged["discord_label"] = env_discord_label

    env_port_str = os.environ.get("OUROBOROS_HOST_PORT", "").strip()
    effective_port = port_override
    if effective_port is None and env_port_str:
        effective_port = int(env_port_str)

    if effective_port is not None:
        merged["port"] = int(effective_port)
        if not registered or _is_loopback_url(str(merged.get("url", ""))):
            merged["url"] = f"http://127.0.0.1:{int(effective_port)}"

    effective_url = (url_override or os.environ.get("OUROBOROS_URL", "")).strip()
    if effective_url:
        merged["url"] = effective_url.rstrip("/")
        parsed = urllib.parse.urlparse(merged["url"])
        if parsed.port is not None:
            merged["port"] = parsed.port
        if not _is_loopback_url(merged["url"]):
            merged["remote"] = True

    url = str(merged["url"]).rstrip("/")
    parsed_url = urllib.parse.urlparse(url)
    port = int(merged.get("port") or parsed_url.port or DEFAULT_VIPER_PORT)
    if "url" not in (registry.get(name) or {}) and not effective_url and not effective_port:
        url = f"http://127.0.0.1:{port}"
    elif registered and "port" in registry[name] and "url" not in registry[name] and not effective_url:
        url = f"http://127.0.0.1:{port}"

    is_remote = bool(merged.get("remote", False)) or not _is_loopback_url(url)
    discord_chat_id = merged.get("discord_chat_id")
    if discord_chat_id is not None:
        discord_chat_id = int(discord_chat_id)

    return AgentProfile(
        name=name,
        display_name=str(merged["display_name"]),
        container_name=str(merged["container_name"]),
        hostname=str(merged["hostname"]),
        port=port,
        url=url,
        brain_dir=pathlib.Path(str(merged["brain_dir"])).expanduser(),
        data_dir=pathlib.Path(str(merged["data_dir"])).expanduser(),
        cargo_dir=pathlib.Path(str(merged["cargo_dir"])).expanduser(),
        workspaces_dir=pathlib.Path(str(merged["workspaces_dir"])).expanduser(),
        brain_branch=str(merged["brain_branch"]),
        trunk_branch=str(merged["trunk_branch"]),
        discord_chat_id=discord_chat_id,
        discord_label=str(merged["discord_label"]) if merged.get("discord_label") else None,
        is_remote=is_remote,
        registered=registered,
    )


def list_agents() -> list[AgentProfile]:
    """Return resolved profiles for ``viper`` plus all registered agents."""
    registry = load_registry()
    names = [DEFAULT_AGENT_NAME]
    for name in sorted(registry):
        if name != DEFAULT_AGENT_NAME:
            names.append(name)
    return [resolve_agent(n) for n in names]


def _next_free_port(registry: dict[str, dict]) -> int:
    used = {DEFAULT_VIPER_PORT}
    for entry in registry.values():
        if isinstance(entry.get("port"), int):
            used.add(entry["port"])
    port = DEFAULT_VIPER_PORT + 1
    while port in used:
        port += 1
    return port


def register_agent(
    raw_name: str,
    *,
    display_name: str | None = None,
    port: int | None = None,
    url: str | None = None,
    brain_branch: str | None = None,
    trunk_branch: str | None = None,
    container_name: str | None = None,
    remote: bool = False,
) -> AgentProfile:
    """Register or update an agent entry in ``agents.json``."""
    name = normalize_agent_name(raw_name)
    registry = load_registry()
    entry = dict(registry.get(name, {}))
    defaults = _default_raw_profile(name)

    if display_name:
        entry["display_name"] = display_name
    else:
        entry.setdefault("display_name", defaults["display_name"])

    if url:
        clean_url = url.strip().rstrip("/")
        entry["url"] = clean_url
        parsed = urllib.parse.urlparse(clean_url)
        if port is not None:
            entry["port"] = int(port)
        elif parsed.port is not None:
            entry["port"] = parsed.port
        else:
            entry["port"] = 443 if parsed.scheme == "https" else 80
        entry["remote"] = remote or not _is_loopback_url(clean_url)
    else:
        if port is not None:
            assigned_port = int(port)
        elif "port" in entry:
            assigned_port = int(entry["port"])
        elif name == DEFAULT_AGENT_NAME:
            assigned_port = DEFAULT_VIPER_PORT
        else:
            assigned_port = _next_free_port(registry)
        entry["port"] = assigned_port
        entry["url"] = f"http://127.0.0.1:{assigned_port}"
        entry["remote"] = bool(remote)

    if container_name:
        entry["container_name"] = container_name
    elif not entry["remote"]:
        entry.setdefault("container_name", defaults["container_name"])

    entry["hostname"] = entry.get("hostname", name)
    entry["brain_branch"] = brain_branch or entry.get("brain_branch") or defaults["brain_branch"]
    entry["trunk_branch"] = trunk_branch or entry.get("trunk_branch") or defaults["trunk_branch"]

    if not entry["remote"]:
        for key in ("brain_dir", "data_dir", "cargo_dir", "workspaces_dir"):
            entry.setdefault(key, defaults[key])

    registry[name] = entry
    save_registry(registry)
    return resolve_agent(name)


def unregister_agent(raw_name: str) -> bool:
    """Remove an agent from ``agents.json``. Returns True if it existed."""
    name = normalize_agent_name(raw_name)
    if name == DEFAULT_AGENT_NAME:
        raise ValueError("Cannot unregister the default 'viper' agent.")
    registry = load_registry()
    if name not in registry:
        return False
    del registry[name]
    save_registry(registry)
    return True


def format_shell_env(profile: AgentProfile) -> str:
    """Render shell variable assignments for consumption by ``bin/ouroboros-home``."""
    pairs = {
        "AGENT_NAME": profile.name,
        "AGENT_DISPLAY_NAME": profile.display_name,
        "NAME": profile.container_name,
        "CONTAINER_HOSTNAME": profile.hostname,
        "PORT": str(profile.port),
        "AGENT_URL": profile.url,
        "BRAIN_DIR": str(profile.brain_dir),
        "DATA_DIR": str(profile.data_dir),
        "CARGO_DIR": str(profile.cargo_dir),
        "WORKSPACES_DIR": str(profile.workspaces_dir),
        "BRAIN_BRANCH": profile.brain_branch,
        "TRUNK_BRANCH": profile.trunk_branch,
        "AGENT_IS_REMOTE": "1" if profile.is_remote else "0",
    }
    return "\n".join(f"{k}={shlex.quote(v)}" for k, v in pairs.items())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_env = sub.add_parser("env", help="Emit shell env assignments for an agent")
    p_env.add_argument("agent", nargs="?", default=DEFAULT_AGENT_NAME)
    p_env.add_argument("--port", type=int, default=None)
    p_env.add_argument("--url", default=None)

    p_list = sub.add_parser("list", help="List known agents as JSON")
    p_list.add_argument("--json", action="store_true", help="Output JSON")

    p_reg = sub.add_parser("register", help="Register or update an agent")
    p_reg.add_argument("agent")
    p_reg.add_argument("--display-name", default=None)
    p_reg.add_argument("--port", type=int, default=None)
    p_reg.add_argument("--url", default=None)
    p_reg.add_argument("--branch", default=None, help="Per-agent brain branch")
    p_reg.add_argument("--trunk", default=None, help="Shared trunk branch")
    p_reg.add_argument("--container", default=None, help="Override container name")
    p_reg.add_argument("--remote", action="store_true", help="Mark as remote/VPS agent")

    p_unreg = sub.add_parser("unregister", help="Unregister an agent")
    p_unreg.add_argument("agent")

    args = parser.parse_args(argv)
    if args.cmd == "env":
        profile = resolve_agent(args.agent, url_override=args.url, port_override=args.port)
        print(format_shell_env(profile))
        return 0

    if args.cmd == "list":
        profiles = list_agents()
        if args.json:
            serializable = []
            for p in profiles:
                d = asdict(p)
                for path_key in ("brain_dir", "data_dir", "cargo_dir", "workspaces_dir"):
                    d[path_key] = str(d[path_key])
                serializable.append(d)
            print(json.dumps(serializable, indent=2))
        else:
            for p in profiles:
                loc = "remote" if p.is_remote else f"container={p.container_name}"
                reg = "registered" if p.registered or p.name == DEFAULT_AGENT_NAME else "derived"
                print(
                    f"{p.name:12s}  {p.display_name:12s}  {p.url:28s}  "
                    f"branch={p.brain_branch}->{p.trunk_branch}  {loc} ({reg})"
                )
        return 0

    if args.cmd == "register":
        profile = register_agent(
            args.agent,
            display_name=args.display_name,
            port=args.port,
            url=args.url,
            brain_branch=args.branch,
            trunk_branch=args.trunk,
            container_name=args.container,
            remote=args.remote,
        )
        print(
            f"Registered {profile.name} ({profile.display_name}) -> {profile.url} "
            f"[branch={profile.brain_branch}, trunk={profile.trunk_branch}, "
            f"{'remote' if profile.is_remote else 'container=' + profile.container_name}]"
        )
        return 0

    if args.cmd == "unregister":
        removed = unregister_agent(args.agent)
        if not removed:
            print(f"Agent '{args.agent}' is not registered.", file=sys.stderr)
            return 1
        print(f"Unregistered '{args.agent}'.")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
