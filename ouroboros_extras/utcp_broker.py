"""Host-side zero-secret UTCP credential broker management for Ouroboros (Viper).

Syncs a policy-filtered UTCP catalog, `.env`, OAuth profile config, headless
approval settings, public container client catalog, and ``utcp-tools`` skill
from the host's UTCP configuration into an isolated ``utcp-viper`` broker
configuration while sharing the host's ``UTCP_STATE_DIR`` (so GNOME Keyring +
encrypted OAuth tokens and `.env` secrets stay strictly on the host and zero
secrets enter the container).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import copy
from dataclasses import dataclass, field
import datetime
import fnmatch
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any
import urllib.parse
import urllib.request

from ouroboros_extras.agents import resolve_agent

POLICY_HEADER_COMMENTS = (
    "Host UTCP credential broker policy for Viper (ouroboros-home).",
    "Edit and run `ouroboros-home utcp-sync` to toggle manual/credential families.",
)

DEFAULT_ALLOW_MANUALS = ("*",)
DEFAULT_DENY_MANUALS = ("google_*",)
DEFAULT_DENY_OAUTH_PROFILES = ("GOOGLE_WORKSPACE_TOKEN",)
DEFAULT_DENY_ENV_VARS = ("GOOGLE_*",)
DEFAULT_ALLOW_CLI_MANUALS = False

CONTAINER_UTCP_ENV = {
    "UTCP_SOCKET_PATH": "/home/agent/data/utcp-broker/utcp.sock",
    "UTCP_CONFIG_DIR": "/home/agent/data/utcp-client/config",
    "UTCP_CACHE_DIR": "/home/agent/data/utcp-client/cache",
    "UTCP_STATE_DIR": "/home/agent/data/utcp-client/state",
}

CLIENT_SETTINGS_TOML = """# Public client-only UTCP settings inside ouroboros-home (zero secrets).
cache_on_register = true
daemon_idle_timeout_mins = 0
max_upload_mb = 100
# max_download_mb = 500
# download_dir = "~/Downloads"
# media_dir = "/home/agent/data/utcp-broker/media"
max_media_files = 64
media_ttl_mins = 60
# [secrets]
# command = []
# timeout_secs = 10
"""

_BARE_TOML_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_ENV_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


@dataclass(frozen=True)
class BrokerPolicy:
    """Filtering policy stored at ``$UTCP_VIPER_CONFIG_DIR/policy.toml``."""

    allow_manuals: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOW_MANUALS))
    deny_manuals: list[str] = field(default_factory=lambda: list(DEFAULT_DENY_MANUALS))
    deny_oauth_profiles: list[str] = field(
        default_factory=lambda: list(DEFAULT_DENY_OAUTH_PROFILES)
    )
    deny_env_vars: list[str] = field(default_factory=lambda: list(DEFAULT_DENY_ENV_VARS))
    allow_cli_manuals: bool = DEFAULT_ALLOW_CLI_MANUALS

    def to_dict(self) -> dict[str, Any]:
        return {
            "allow_manuals": list(self.allow_manuals),
            "deny_manuals": list(self.deny_manuals),
            "deny_oauth_profiles": list(self.deny_oauth_profiles),
            "deny_env_vars": list(self.deny_env_vars),
            "allow_cli_manuals": bool(self.allow_cli_manuals),
        }

    @property
    def google_allowed(self) -> bool:
        sample = "google_gmail"
        in_allow = any(fnmatch.fnmatchcase(sample, p) for p in self.allow_manuals)
        in_deny = any(fnmatch.fnmatchcase(sample, p) for p in self.deny_manuals)
        token_denied = any(
            fnmatch.fnmatchcase("GOOGLE_WORKSPACE_TOKEN", p)
            for p in self.deny_oauth_profiles
        )
        env_denied = any(
            fnmatch.fnmatchcase("GOOGLE_API_KEY", p) for p in self.deny_env_vars
        )
        return in_allow and not in_deny and not token_denied and not env_denied


@dataclass(frozen=True)
class BrokerConfig:
    """Resolved host paths and binary configuration for the UTCP broker."""

    utcp_bin: str
    source_config_dir: pathlib.Path
    source_cache_dir: pathlib.Path
    source_state_dir: pathlib.Path
    viper_config_dir: pathlib.Path
    viper_cache_dir: pathlib.Path
    data_dir: pathlib.Path
    socket_path: pathlib.Path
    disabled: bool = False

    @property
    def source_catalog_path(self) -> pathlib.Path:
        return self.source_config_dir / ".utcp_config.json"

    @property
    def source_dotenv_path(self) -> pathlib.Path:
        return self.source_config_dir / ".env"

    @property
    def source_oauth_path(self) -> pathlib.Path:
        return self.source_config_dir / "oauth.toml"

    @property
    def source_settings_path(self) -> pathlib.Path:
        return self.source_config_dir / "settings.toml"

    @property
    def source_approvals_path(self) -> pathlib.Path:
        return self.source_config_dir / "approvals.toml"

    @property
    def policy_path(self) -> pathlib.Path:
        return self.viper_config_dir / "policy.toml"

    @property
    def viper_catalog_path(self) -> pathlib.Path:
        return self.viper_config_dir / ".utcp_config.json"

    @property
    def viper_dotenv_path(self) -> pathlib.Path:
        return self.viper_config_dir / ".env"

    @property
    def viper_oauth_path(self) -> pathlib.Path:
        return self.viper_config_dir / "oauth.toml"

    @property
    def viper_settings_path(self) -> pathlib.Path:
        return self.viper_config_dir / "settings.toml"

    @property
    def viper_approvals_path(self) -> pathlib.Path:
        return self.viper_config_dir / "approvals.toml"

    @property
    def viper_manuals_dir(self) -> pathlib.Path:
        return self.viper_cache_dir / "manuals"

    @property
    def search_index_path(self) -> pathlib.Path:
        return self.viper_cache_dir / "search_index.bin"

    @property
    def broker_dir(self) -> pathlib.Path:
        return self.data_dir / "utcp-broker"

    @property
    def media_dir(self) -> pathlib.Path:
        return self.broker_dir / "media"

    @property
    def client_root(self) -> pathlib.Path:
        return self.data_dir / "utcp-client"

    @property
    def client_config_dir(self) -> pathlib.Path:
        return self.client_root / "config"

    @property
    def client_cache_dir(self) -> pathlib.Path:
        return self.client_root / "cache"

    @property
    def client_manuals_dir(self) -> pathlib.Path:
        return self.client_cache_dir / "manuals"

    @property
    def client_state_dir(self) -> pathlib.Path:
        return self.client_root / "state"

    @property
    def client_catalog_path(self) -> pathlib.Path:
        return self.client_config_dir / ".utcp_config.json"

    @property
    def client_settings_path(self) -> pathlib.Path:
        return self.client_config_dir / "settings.toml"

    @property
    def client_search_index_path(self) -> pathlib.Path:
        return self.client_cache_dir / "search_index.bin"

    @property
    def skill_path(self) -> pathlib.Path:
        return self.data_dir / "skills" / "external" / "utcp-tools" / "SKILL.md"

    def daemon_env(self, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
        env = dict(os.environ if base_env is None else base_env)
        env["UTCP_CONFIG_DIR"] = str(self.viper_config_dir)
        env["UTCP_CACHE_DIR"] = str(self.viper_cache_dir)
        env["UTCP_STATE_DIR"] = str(self.source_state_dir)
        env["UTCP_SOCKET_PATH"] = str(self.socket_path)
        return env


@dataclass(frozen=True)
class SyncResult:
    """Summary returned by ``sync_broker``."""

    policy: BrokerPolicy
    allowed_manuals: list[str]
    excluded_policy: list[str]
    excluded_cli: list[str]
    removed_cached_manuals: list[str]
    kept_env_vars: list[str]
    dropped_env_vars: list[str]
    search_index_invalidated: bool
    skill_written: pathlib.Path | None
    daemon_restarted: bool


def _expand_path(raw: str, home: pathlib.Path) -> pathlib.Path:
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return home / raw[2:]
    return pathlib.Path(raw).expanduser()


def resolve_broker_config(
    *,
    data_dir: pathlib.Path | str | None = None,
    agent_name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> BrokerConfig:
    """Resolve broker configuration from explicit arguments and environment variables."""
    e = os.environ if env is None else env
    home_raw = e.get("HOME", "").strip()
    home = pathlib.Path(home_raw) if home_raw else pathlib.Path.home()

    if data_dir is not None:
        resolved_data_dir = _expand_path(str(data_dir), home)
    elif env_data := (
        e.get("DATA_DIR", "").strip() or e.get("OUROBOROS_DATA_HOST_DIR", "").strip()
    ):
        resolved_data_dir = _expand_path(env_data, home)
    else:
        profile = resolve_agent(agent_name or e.get("OUROBOROS_AGENT", "").strip() or None)
        resolved_data_dir = profile.data_dir

    utcp_bin = e.get("UTCP_BIN", "").strip() or "utcp"
    source_cfg = _expand_path(
        e.get("UTCP_HOST_SOURCE_CONFIG_DIR", "").strip() or str(home / ".config" / "utcp"),
        home,
    )
    source_cache = _expand_path(
        e.get("UTCP_HOST_SOURCE_CACHE_DIR", "").strip() or str(home / ".cache" / "utcp"),
        home,
    )
    source_state = _expand_path(
        e.get("UTCP_HOST_SOURCE_STATE_DIR", "").strip()
        or str(home / ".local" / "state" / "utcp"),
        home,
    )
    viper_cfg = _expand_path(
        e.get("UTCP_VIPER_CONFIG_DIR", "").strip() or str(home / ".config" / "utcp-viper"),
        home,
    )
    viper_cache = _expand_path(
        e.get("UTCP_VIPER_CACHE_DIR", "").strip() or str(home / ".cache" / "utcp-viper"),
        home,
    )
    socket_raw = e.get("UTCP_VIPER_SOCKET_PATH", "").strip()
    socket_path = (
        _expand_path(socket_raw, home)
        if socket_raw
        else resolved_data_dir / "utcp-broker" / "utcp.sock"
    )
    disabled = e.get("UTCP_VIPER_DISABLE", "").strip() == "1"

    return BrokerConfig(
        utcp_bin=utcp_bin,
        source_config_dir=source_cfg,
        source_cache_dir=source_cache,
        source_state_dir=source_state,
        viper_config_dir=viper_cfg,
        viper_cache_dir=viper_cache,
        data_dir=resolved_data_dir,
        socket_path=socket_path,
        disabled=disabled,
    )


def _mkdir_0700(path: pathlib.Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _write_atomic(path: pathlib.Path, content: str, *, mode: int) -> None:
    _mkdir_0700(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        os.chmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_path, path)
        os.chmod(path, mode)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _copy_real_file_atomic(src: pathlib.Path, dst: pathlib.Path, *, mode: int = 0o644) -> bool:
    """Copy ``src`` to ``dst`` as a real regular file (never a symlink). Returns True if changed."""
    resolved_src = src.resolve()
    src_bytes = resolved_src.read_bytes()
    if dst.is_symlink():
        dst.unlink(missing_ok=True)
    elif dst.is_file():
        try:
            if dst.read_bytes() == src_bytes:
                os.chmod(dst, mode)
                return False
        except OSError:
            pass

    _mkdir_0700(dst.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    tmp_path = pathlib.Path(tmp_name)
    try:
        os.chmod(fd, mode)
        with os.fdopen(fd, "wb") as fh:
            fh.write(src_bytes)
        os.replace(tmp_path, dst)
        os.chmod(dst, mode)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return True


def _toml_quote_str(val: str) -> str:
    out: list[str] = ['"']
    for ch in val:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif code < 0x20 or code == 0x7F:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _toml_format_key(key: str) -> str:
    if _BARE_TOML_KEY_RE.match(key):
        return key
    return _toml_quote_str(key)


def _toml_format_value(val: Any) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return _toml_quote_str(val)
    if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
        return val.isoformat()
    if isinstance(val, list):
        return "[" + ", ".join(_toml_format_value(item) for item in val) + "]"
    if isinstance(val, Mapping):
        inner = ", ".join(
            f"{_toml_format_key(str(k))} = {_toml_format_value(v)}" for k, v in val.items()
        )
        return "{ " + inner + " }" if inner else "{}"
    raise TypeError(f"Unsupported TOML value type: {type(val)!r}")


def _is_table_array(val: Any) -> bool:
    return isinstance(val, list) and len(val) > 0 and all(isinstance(x, Mapping) for x in val)


def dumps_toml(
    data: Mapping[str, Any],
    *,
    header_comments: tuple[str, ...] | list[str] = (),
) -> str:
    """Serialize a Python mapping to canonical TOML v1.0 and verify round-trip."""
    lines: list[str] = []
    for comment in header_comments:
        lines.append(f"# {comment}" if comment else "#")

    def emit_table(prefix: tuple[str, ...], table: Mapping[str, Any]) -> None:
        scalars: list[tuple[str, Any]] = []
        subtables: list[tuple[str, Mapping[str, Any]]] = []
        table_arrays: list[tuple[str, list[Mapping[str, Any]]]] = []

        for raw_k, v in table.items():
            if v is None:
                continue
            k = str(raw_k)
            if isinstance(v, Mapping):
                subtables.append((k, v))
            elif _is_table_array(v):
                table_arrays.append((k, v))
            else:
                scalars.append((k, v))

        need_header = bool(prefix) and (
            bool(scalars) or (not subtables and not table_arrays)
        )
        if need_header:
            if lines and lines[-1] != "":
                lines.append("")
            dotted = ".".join(_toml_format_key(part) for part in prefix)
            lines.append(f"[{dotted}]")

        for k, v in scalars:
            lines.append(f"{_toml_format_key(k)} = {_toml_format_value(v)}")

        for k, sub in subtables:
            emit_table((*prefix, k), sub)

        for k, arr in table_arrays:
            arr_prefix = (*prefix, k)
            dotted = ".".join(_toml_format_key(part) for part in arr_prefix)
            for item in arr:
                if lines and lines[-1] != "":
                    lines.append("")
                lines.append(f"[[{dotted}]]")
                item_scalars: list[tuple[str, Any]] = []
                item_subtables: list[tuple[str, Mapping[str, Any]]] = []
                item_arrays: list[tuple[str, list[Mapping[str, Any]]]] = []
                for ik, iv in item.items():
                    if iv is None:
                        continue
                    iks = str(ik)
                    if isinstance(iv, Mapping):
                        item_subtables.append((iks, iv))
                    elif _is_table_array(iv):
                        item_arrays.append((iks, iv))
                    else:
                        item_scalars.append((iks, iv))
                for ik, iv in item_scalars:
                    lines.append(f"{_toml_format_key(ik)} = {_toml_format_value(iv)}")
                for ik, isub in item_subtables:
                    emit_table((*arr_prefix, ik), isub)
                for ik, iarr in item_arrays:
                    nested_dotted = ".".join(_toml_format_key(p) for p in (*arr_prefix, ik))
                    for nitem in iarr:
                        lines.append("")
                        lines.append(f"[[{nested_dotted}]]")
                        for nk, nv in nitem.items():
                            if nv is not None:
                                lines.append(f"{_toml_format_key(str(nk))} = {_toml_format_value(nv)}")

    emit_table((), data)
    rendered = "\n".join(lines).rstrip("\n") + "\n" if lines else ""
    parsed = tomllib.loads(rendered)
    expected = _strip_nones(data)
    if parsed != expected:
        raise ValueError(f"TOML round-trip mismatch: {parsed!r} != {expected!r}")
    return rendered


def _strip_nones(obj: Any) -> Any:
    if isinstance(obj, Mapping):
        return {str(k): _strip_nones(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [_strip_nones(x) for x in obj]
    return obj


def load_or_init_policy(
    policy_path: pathlib.Path,
    *,
    allow_google: bool = False,
    deny_google: bool = False,
) -> BrokerPolicy:
    """Load ``policy.toml`` (creating with safe defaults if missing) and apply toggles."""
    if allow_google and deny_google:
        raise ValueError("Cannot specify both --allow-google and --deny-google.")

    created = False
    updated = False
    if policy_path.is_file():
        raw = tomllib.loads(policy_path.read_text(encoding="utf-8"))
        allow_manuals = [
            str(x) for x in raw.get("allow_manuals", list(DEFAULT_ALLOW_MANUALS))
        ]
        deny_manuals = [
            str(x) for x in raw.get("deny_manuals", list(DEFAULT_DENY_MANUALS))
        ]
        deny_oauth = [
            str(x)
            for x in raw.get("deny_oauth_profiles", list(DEFAULT_DENY_OAUTH_PROFILES))
        ]
        if "deny_env_vars" in raw:
            deny_env_vars = [str(x) for x in raw["deny_env_vars"]]
        else:
            # Upgrade pre-existing policy.toml files seamlessly
            deny_env_vars = (
                list(DEFAULT_DENY_ENV_VARS)
                if ("google_*" in deny_manuals or "GOOGLE_WORKSPACE_TOKEN" in deny_oauth)
                else []
            )
            updated = True
        allow_cli = bool(raw.get("allow_cli_manuals", DEFAULT_ALLOW_CLI_MANUALS))
    else:
        allow_manuals = list(DEFAULT_ALLOW_MANUALS)
        deny_manuals = list(DEFAULT_DENY_MANUALS)
        deny_oauth = list(DEFAULT_DENY_OAUTH_PROFILES)
        deny_env_vars = list(DEFAULT_DENY_ENV_VARS)
        allow_cli = DEFAULT_ALLOW_CLI_MANUALS
        created = True

    if allow_google:
        new_deny_manuals = [p for p in deny_manuals if p != "google_*"]
        new_deny_oauth = [p for p in deny_oauth if p != "GOOGLE_WORKSPACE_TOKEN"]
        new_deny_env = [p for p in deny_env_vars if p != "GOOGLE_*"]
        new_allow_manuals = list(allow_manuals)
        if not any(fnmatch.fnmatchcase("google_gmail", p) for p in new_allow_manuals):
            new_allow_manuals.append("google_*")
        allow_manuals = new_allow_manuals
        deny_manuals = new_deny_manuals
        deny_oauth = new_deny_oauth
        deny_env_vars = new_deny_env
        updated = True
    elif deny_google:
        if "google_*" not in deny_manuals:
            deny_manuals.append("google_*")
        if "GOOGLE_WORKSPACE_TOKEN" not in deny_oauth:
            deny_oauth.append("GOOGLE_WORKSPACE_TOKEN")
        if "GOOGLE_*" not in deny_env_vars:
            deny_env_vars.append("GOOGLE_*")
        updated = True

    policy = BrokerPolicy(
        allow_manuals=allow_manuals,
        deny_manuals=deny_manuals,
        deny_oauth_profiles=deny_oauth,
        deny_env_vars=deny_env_vars,
        allow_cli_manuals=allow_cli,
    )
    if created or updated:
        _write_atomic(
            policy_path,
            dumps_toml(policy.to_dict(), header_comments=POLICY_HEADER_COMMENTS),
            mode=0o600,
        )
    else:
        os.chmod(policy_path, 0o600)
    return policy


def ensure_broker_dirs(cfg: BrokerConfig) -> None:
    """Create all host broker and container client directories with mode ``0700``."""
    for d in (
        cfg.viper_config_dir,
        cfg.viper_cache_dir,
        cfg.viper_manuals_dir,
        cfg.broker_dir,
        cfg.media_dir,
        cfg.client_root,
        cfg.client_config_dir,
        cfg.client_cache_dir,
        cfg.client_manuals_dir,
        cfg.client_state_dir,
    ):
        _mkdir_0700(d)


def locate_manual_file(
    name: str,
    entry: Mapping[str, Any],
    source_cache_dir: pathlib.Path,
) -> pathlib.Path | None:
    """Locate the local ``.utcp.json`` file for a manual entry."""
    cached = entry.get("cached_file")
    if isinstance(cached, str) and cached.strip():
        cand = pathlib.Path(cached).expanduser()
        if cand.is_file():
            return cand

    cache_cand = source_cache_dir / "manuals" / f"{name}.utcp.json"
    if cache_cand.is_file():
        return cache_cand

    source_url = entry.get("source_url")
    if isinstance(source_url, str) and source_url.strip():
        if source_url.startswith("file://"):
            parsed = urllib.parse.urlparse(source_url)
            local_p = pathlib.Path(urllib.request.url2pathname(parsed.path)).expanduser()
            if local_p.is_file():
                return local_p
        elif "://" not in source_url:
            local_p = pathlib.Path(source_url).expanduser()
            if local_p.is_file():
                return local_p

    return None


def is_cli_manual(manual_doc: Mapping[str, Any]) -> bool:
    """Return True if a parsed ``.utcp.json`` document uses the ``cli`` protocol."""
    meta = manual_doc.get("_meta")
    if isinstance(meta, Mapping):
        protocols = meta.get("protocols")
        if isinstance(protocols, list) and any(
            isinstance(p, str) and p.strip().lower() == "cli" for p in protocols
        ):
            return True

    for key in ("provider", "tool_call_template"):
        obj = manual_doc.get(key)
        if isinstance(obj, Mapping):
            kind = str(obj.get("type") or obj.get("call_template_type") or "").strip().lower()
            if kind == "cli":
                return True

    for key in ("providers", "tool_call_templates"):
        items = manual_doc.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, Mapping):
                    kind = (
                        str(item.get("type") or item.get("call_template_type") or "")
                        .strip()
                        .lower()
                    )
                    if kind == "cli":
                        return True

    tools = manual_doc.get("tools")
    tool_iter = (
        tools.values()
        if isinstance(tools, Mapping)
        else (tools if isinstance(tools, list) else ())
    )
    for tool in tool_iter:
        if not isinstance(tool, Mapping):
            continue
        prov = tool.get("provider")
        if isinstance(prov, Mapping):
            kind = str(prov.get("type") or prov.get("call_template_type") or "").strip().lower()
            if kind == "cli":
                return True
        tmpl = tool.get("tool_call_template")
        if isinstance(tmpl, Mapping):
            kind = str(tmpl.get("call_template_type") or tmpl.get("type") or "").strip().lower()
            if kind == "cli":
                return True

    return False


def _points_inside_dir(raw_url: str, target_dir: pathlib.Path) -> bool:
    if not raw_url:
        return False
    if raw_url.startswith("file://"):
        parsed = urllib.parse.urlparse(raw_url)
        candidate = pathlib.Path(urllib.request.url2pathname(parsed.path)).expanduser()
    elif "://" not in raw_url:
        candidate = pathlib.Path(raw_url).expanduser()
    else:
        return False

    if candidate.is_relative_to(target_dir):
        return True
    try:
        return candidate.resolve(strict=False).is_relative_to(
            target_dir.resolve(strict=False)
        )
    except OSError:
        return False


def _sync_manual_link(src: pathlib.Path, dst: pathlib.Path) -> bool:
    """Symlink (or copy on fallback) ``src`` to ``dst``. Returns True if modified."""
    resolved_src = src.resolve()
    if dst.is_symlink():
        try:
            if pathlib.Path(os.readlink(dst)) == resolved_src and dst.exists():
                return False
        except OSError:
            pass
        dst.unlink(missing_ok=True)
    elif dst.exists():
        dst.unlink()

    try:
        dst.symlink_to(resolved_src)
    except OSError:
        shutil.copy2(resolved_src, dst)
        os.chmod(dst, 0o600)
    return True


def _matches_any(value: str, patterns: list[str] | tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(value, pat) for pat in patterns)


def _rule_pattern_is_denied(pattern: str, deny_manuals: list[str]) -> bool:
    if _matches_any(pattern, deny_manuals):
        return True
    manual_prefix = pattern.split(".", 1)[0]
    if _matches_any(manual_prefix, deny_manuals):
        return True
    return False


def filter_dotenv_text(
    raw_text: str,
    deny_env_vars: list[str],
    deny_oauth_profiles: list[str],
) -> tuple[str, list[str], list[str]]:
    """Filter ``.env`` text, dropping ``KEY=VALUE`` lines matching ``deny_env_vars`` or ``deny_oauth_profiles``."""
    out_lines: list[str] = []
    kept_keys: list[str] = []
    dropped_keys: list[str] = []

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            out_lines.append(line)
            continue
        match = _ENV_ASSIGN_RE.match(line)
        if not match:
            continue
        key = match.group(1)
        if _matches_any(key, deny_env_vars) or _matches_any(key, deny_oauth_profiles):
            dropped_keys.append(key)
            continue
        kept_keys.append(key)
        out_lines.append(line)

    if not kept_keys:
        return "", kept_keys, dropped_keys
    rendered = "\n".join(out_lines).rstrip("\n") + "\n"
    return rendered, kept_keys, dropped_keys


def filter_oauth_dict(
    src_oauth: Mapping[str, Any],
    deny_oauth_profiles: list[str],
) -> dict[str, Any]:
    """Filter ``oauth.toml`` data, dropping any ``[profiles.<NAME>]`` matching ``deny_oauth_profiles``."""
    out: dict[str, Any] = {}
    for k, v in src_oauth.items():
        if k == "profiles" and isinstance(v, Mapping):
            allowed_profiles: dict[str, Any] = {}
            for prof_name, prof_body in v.items():
                if _matches_any(str(prof_name), deny_oauth_profiles):
                    continue
                allowed_profiles[str(prof_name)] = copy.deepcopy(prof_body)
            if allowed_profiles:
                out["profiles"] = allowed_profiles
        else:
            out[str(k)] = copy.deepcopy(v)
    return out


def build_settings_dict(
    cfg: BrokerConfig,
    src_settings: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct headless broker ``settings.toml`` preserving source ``[secrets]``."""
    settings: dict[str, Any] = {
        "cache_on_register": True,
        "daemon_idle_timeout_mins": 0,
        "max_upload_mb": 100,
        "max_media_files": 64,
        "media_ttl_mins": 60,
        "media_dir": str(cfg.media_dir),
    }
    if src_settings and isinstance(src_settings.get("secrets"), Mapping):
        settings["secrets"] = copy.deepcopy(dict(src_settings["secrets"]))
    return settings


def build_approvals_dict(
    deny_manuals: list[str],
    src_approvals: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct headless-safe ``approvals.toml`` so the broker never opens GUI popups."""
    approvals: dict[str, Any] = {
        "default": "agent",
        "agent": {
            "choices": ["ALLOW_ONCE", "DENY_ONCE"],
        },
    }
    if src_approvals and "rules" in src_approvals:
        raw_rules = src_approvals["rules"]
        if isinstance(raw_rules, Mapping):
            kept_map = {
                str(pat): copy.deepcopy(val)
                for pat, val in raw_rules.items()
                if not _rule_pattern_is_denied(str(pat), deny_manuals)
            }
            if kept_map:
                approvals["rules"] = kept_map
        elif isinstance(raw_rules, list):
            kept_list = []
            for item in raw_rules:
                if not isinstance(item, Mapping):
                    continue
                pat = str(
                    item.get("pattern")
                    or item.get("tool")
                    or item.get("manual")
                    or ""
                )
                if pat and _rule_pattern_is_denied(pat, deny_manuals):
                    continue
                kept_list.append(copy.deepcopy(dict(item)))
            if kept_list:
                approvals["rules"] = kept_list
    return approvals


def _scrub_client_secret_files(cfg: BrokerConfig) -> None:
    """Ensure zero secret-bearing config files ever exist inside ``$DATA_DIR/utcp-client/``."""
    for forbidden in (
        cfg.client_root / ".env",
        cfg.client_root / "oauth.toml",
        cfg.client_config_dir / ".env",
        cfg.client_config_dir / "oauth.toml",
        cfg.client_config_dir / "approvals.toml",
        cfg.client_config_dir / "policy.toml",
        cfg.client_state_dir / ".env",
        cfg.client_state_dir / "oauth.toml",
    ):
        forbidden.unlink(missing_ok=True)


def _command_exists(cmd: str, env: Mapping[str, str] | None = None) -> bool:
    if os.path.sep in cmd:
        p = pathlib.Path(cmd)
        return p.is_file() and os.access(p, os.X_OK)
    path_val = (os.environ if env is None else env).get("PATH")
    return shutil.which(cmd, path=path_val) is not None


def is_daemon_live(
    cfg: BrokerConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True if the broker socket exists and ``utcp daemon status`` reports running."""
    if not cfg.socket_path.exists():
        return False
    if not _command_exists(cfg.utcp_bin, env):
        return False
    proc = subprocess.run(
        [cfg.utcp_bin, "daemon", "status"],
        env=cfg.daemon_env(env),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return False
    combined = f"{proc.stdout}\n{proc.stderr}".upper()
    if "STOPPED" in combined or "NOT RUNNING" in combined:
        return False
    return cfg.socket_path.exists()


def _wait_for_socket(socket_path: pathlib.Path, timeout_secs: float = 5.0) -> bool:
    if socket_path.exists():
        return True
    deadline = time.monotonic() + timeout_secs
    while time.monotonic() < deadline:
        time.sleep(0.05)
        if socket_path.exists():
            return True
    return socket_path.exists()


def start_or_restart_daemon(
    cfg: BrokerConfig,
    *,
    restart: bool = True,
    env: Mapping[str, str] | None = None,
) -> None:
    """Start or restart the host UTCP broker daemon and verify the Unix socket exists."""
    ensure_broker_dirs(cfg)
    daemon_env = cfg.daemon_env(env)
    last_proc: subprocess.CompletedProcess[str] | None = None

    if restart:
        proc = subprocess.run(
            [cfg.utcp_bin, "daemon", "restart"],
            env=daemon_env,
            text=True,
            capture_output=True,
            check=False,
        )
        last_proc = proc
        if proc.returncode == 0 and _wait_for_socket(cfg.socket_path, timeout_secs=2.0):
            return

    proc = subprocess.run(
        [cfg.utcp_bin, "daemon", "start"],
        env=daemon_env,
        text=True,
        capture_output=True,
        check=False,
    )
    last_proc = proc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"`{cfg.utcp_bin} daemon start` failed (rc={proc.returncode}): {detail}"
        )
    if not _wait_for_socket(cfg.socket_path, timeout_secs=5.0):
        detail = (last_proc.stderr or last_proc.stdout or "").strip() if last_proc else ""
        raise RuntimeError(
            f"UTCP broker socket did not appear at {cfg.socket_path} after daemon start"
            + (f": {detail}" if detail else "")
        )


def stop_daemon(
    cfg: BrokerConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Gracefully stop the host UTCP broker daemon. Returns True if stop ran."""
    ran = False
    if _command_exists(cfg.utcp_bin, env):
        subprocess.run(
            [cfg.utcp_bin, "daemon", "stop"],
            env=cfg.daemon_env(env),
            text=True,
            capture_output=True,
            check=False,
        )
        ran = True
    if cfg.socket_path.exists() or cfg.socket_path.is_symlink():
        cfg.socket_path.unlink(missing_ok=True)
    return ran


def render_viper_skill(
    cfg: BrokerConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> pathlib.Path:
    """Render ``utcp-tools`` ``SKILL.md`` into ``$DATA_DIR/skills/external/utcp-tools/SKILL.md``."""
    proc = subprocess.run(
        [
            cfg.utcp_bin,
            "sync-ides",
            "--direct",
            "--config",
            str(cfg.viper_catalog_path),
            "--print-skill",
        ],
        env=cfg.daemon_env(env),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(
            f"`{cfg.utcp_bin} sync-ides --direct --print-skill` failed "
            f"(rc={proc.returncode}): {detail}"
        )

    skill_dir = cfg.skill_path.parent
    skill_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".SKILL.md.", suffix=".tmp", dir=str(skill_dir))
    tmp_path = pathlib.Path(tmp_name)
    try:
        os.chmod(fd, 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(proc.stdout)
        os.replace(tmp_path, cfg.skill_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return cfg.skill_path


def sync_broker(
    cfg: BrokerConfig,
    *,
    allow_google: bool = False,
    deny_google: bool = False,
    no_daemon: bool = False,
    no_skill: bool = False,
    env: Mapping[str, str] | None = None,
) -> SyncResult:
    """Execute full policy sync from host UTCP config into ``utcp-viper`` and ``utcp-client``."""
    if not cfg.source_catalog_path.is_file():
        raise FileNotFoundError(
            f"Host UTCP catalog not found at {cfg.source_catalog_path}"
        )

    ensure_broker_dirs(cfg)
    policy = load_or_init_policy(
        cfg.policy_path,
        allow_google=allow_google,
        deny_google=deny_google,
    )

    previous_allowed: set[str] | None = None
    if cfg.viper_catalog_path.is_file():
        try:
            old_cat = json.loads(cfg.viper_catalog_path.read_text(encoding="utf-8"))
            if isinstance(old_cat, Mapping) and isinstance(old_cat.get("manuals"), Mapping):
                previous_allowed = set(old_cat["manuals"].keys())
        except (OSError, json.JSONDecodeError):
            previous_allowed = None

    source_catalog = json.loads(cfg.source_catalog_path.read_text(encoding="utf-8"))
    if not isinstance(source_catalog, Mapping):
        raise ValueError(f"Invalid catalog JSON at {cfg.source_catalog_path}")

    raw_manuals = source_catalog.get("manuals") or {}
    if not isinstance(raw_manuals, Mapping):
        raise ValueError(f"Invalid `manuals` field in {cfg.source_catalog_path}")

    source_manuals_dir = cfg.source_cache_dir / "manuals"
    container_manuals_dir = f"{CONTAINER_UTCP_ENV['UTCP_CACHE_DIR']}/manuals"

    allowed_entries: dict[str, dict[str, Any]] = {}
    client_entries: dict[str, dict[str, Any]] = {}
    manual_files: dict[str, pathlib.Path] = {}
    excluded_policy: list[str] = []
    excluded_cli: list[str] = []

    for raw_name, raw_entry in raw_manuals.items():
        name = str(raw_name)
        if not isinstance(raw_entry, Mapping):
            excluded_policy.append(name)
            continue

        if not _matches_any(name, policy.allow_manuals) or _matches_any(
            name, policy.deny_manuals
        ):
            excluded_policy.append(name)
            continue

        manual_file = locate_manual_file(name, raw_entry, cfg.source_cache_dir)
        if not policy.allow_cli_manuals:
            if manual_file is None:
                excluded_cli.append(name)
                continue
            try:
                manual_doc = json.loads(manual_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                excluded_cli.append(name)
                continue
            if not isinstance(manual_doc, Mapping) or is_cli_manual(manual_doc):
                excluded_cli.append(name)
                continue

        entry_copy = copy.deepcopy(dict(raw_entry))
        client_copy = copy.deepcopy(dict(raw_entry))
        dst_manual_file = cfg.viper_manuals_dir / f"{name}.utcp.json"
        container_manual_path = f"{container_manuals_dir}/{name}.utcp.json"

        if manual_file is not None:
            manual_files[name] = manual_file
            entry_copy["cached_file"] = str(dst_manual_file)
            src_url = entry_copy.get("source_url")
            if isinstance(src_url, str) and _points_inside_dir(src_url, source_manuals_dir):
                entry_copy["source_url"] = str(dst_manual_file)

            client_copy["cached"] = True
            client_copy["cached_file"] = container_manual_path
            client_copy["source_url"] = container_manual_path

        allowed_entries[name] = entry_copy
        client_entries[name] = client_copy

    links_modified = False
    for name, src_file in manual_files.items():
        dst_link = cfg.viper_manuals_dir / f"{name}.utcp.json"
        if _sync_manual_link(src_file, dst_link):
            links_modified = True
        dst_client_copy = cfg.client_manuals_dir / f"{name}.utcp.json"
        if _copy_real_file_atomic(src_file, dst_client_copy, mode=0o644):
            links_modified = True

    expected_filenames = {f"{name}.utcp.json" for name in manual_files}
    removed_cached: list[str] = []
    for existing in sorted(cfg.viper_manuals_dir.iterdir()):
        if existing.name.endswith(".utcp.json") and existing.name not in expected_filenames:
            existing.unlink(missing_ok=True)
            removed_cached.append(existing.name)

    for existing_client in sorted(cfg.client_manuals_dir.iterdir()):
        if (
            existing_client.name.endswith(".utcp.json")
            and existing_client.name not in expected_filenames
        ):
            existing_client.unlink(missing_ok=True)
            if existing_client.name not in removed_cached:
                removed_cached.append(existing_client.name)

    current_allowed = set(allowed_entries.keys())
    manual_set_changed = (
        previous_allowed is None
        or previous_allowed != current_allowed
        or bool(removed_cached)
        or links_modified
    )
    index_invalidated = False
    if manual_set_changed and cfg.search_index_path.exists():
        cfg.search_index_path.unlink(missing_ok=True)
        index_invalidated = True
    elif manual_set_changed:
        cfg.search_index_path.unlink(missing_ok=True)
    if manual_set_changed:
        cfg.client_search_index_path.unlink(missing_ok=True)

    # Host broker .utcp_config.json (0600) + container public client .utcp_config.json (0644)
    out_catalog: dict[str, Any] = {}
    client_catalog: dict[str, Any] = {}
    for k, v in source_catalog.items():
        if k in ("manuals", "previous"):
            continue
        out_catalog[str(k)] = copy.deepcopy(v)
        client_catalog[str(k)] = copy.deepcopy(v)
    for cat in (out_catalog, client_catalog):
        cat.setdefault("version", "1.0")
        if not isinstance(cat["version"], str):
            cat["version"] = str(cat["version"])

    out_catalog["manuals"] = allowed_entries
    client_catalog["manuals"] = client_entries

    if isinstance(source_catalog.get("previous"), Mapping):
        filtered_prev: dict[str, Any] = {}
        client_prev: dict[str, Any] = {}
        for pk, pv in source_catalog["previous"].items():
            pks = str(pk)
            if pks not in allowed_entries:
                continue
            if isinstance(pv, Mapping):
                pv_copy = copy.deepcopy(dict(pv))
                cpv_copy = copy.deepcopy(dict(pv))
                dst_manual_file = cfg.viper_manuals_dir / f"{pks}.utcp.json"
                container_manual_path = f"{container_manuals_dir}/{pks}.utcp.json"
                if pks in manual_files and "cached_file" in pv_copy:
                    pv_copy["cached_file"] = str(dst_manual_file)
                src_url = pv_copy.get("source_url")
                if isinstance(src_url, str) and _points_inside_dir(src_url, source_manuals_dir):
                    pv_copy["source_url"] = str(dst_manual_file)

                if pks in manual_files:
                    cpv_copy["cached_file"] = container_manual_path
                    cpv_copy["source_url"] = container_manual_path
                filtered_prev[pks] = pv_copy
                client_prev[pks] = cpv_copy
            else:
                filtered_prev[pks] = copy.deepcopy(pv)
                client_prev[pks] = copy.deepcopy(pv)
        out_catalog["previous"] = filtered_prev
        client_catalog["previous"] = client_prev

    _write_atomic(
        cfg.viper_catalog_path,
        json.dumps(out_catalog, indent=2) + "\n",
        mode=0o600,
    )
    _write_atomic(
        cfg.client_catalog_path,
        json.dumps(client_catalog, indent=2) + "\n",
        mode=0o644,
    )
    _write_atomic(
        cfg.client_settings_path,
        CLIENT_SETTINGS_TOML,
        mode=0o644,
    )
    _scrub_client_secret_files(cfg)

    # Filter host .env -> $UTCP_VIPER_CONFIG_DIR/.env (0600, NEVER into utcp-client)
    kept_env_vars: list[str] = []
    dropped_env_vars: list[str] = []
    if cfg.source_dotenv_path.is_file():
        raw_dotenv = cfg.source_dotenv_path.read_text(encoding="utf-8")
        filtered_dotenv, kept_env_vars, dropped_env_vars = filter_dotenv_text(
            raw_dotenv,
            policy.deny_env_vars,
            policy.deny_oauth_profiles,
        )
        if filtered_dotenv:
            _write_atomic(cfg.viper_dotenv_path, filtered_dotenv, mode=0o600)
        else:
            cfg.viper_dotenv_path.unlink(missing_ok=True)
    else:
        cfg.viper_dotenv_path.unlink(missing_ok=True)

    # Filter oauth.toml (host-only, 0600)
    if cfg.source_oauth_path.is_file():
        src_oauth = tomllib.loads(cfg.source_oauth_path.read_text(encoding="utf-8"))
        filtered_oauth = filter_oauth_dict(src_oauth, policy.deny_oauth_profiles)
        _write_atomic(
            cfg.viper_oauth_path,
            dumps_toml(filtered_oauth),
            mode=0o600,
        )
    else:
        cfg.viper_oauth_path.unlink(missing_ok=True)

    # Generate host settings.toml (0600)
    src_settings = (
        tomllib.loads(cfg.source_settings_path.read_text(encoding="utf-8"))
        if cfg.source_settings_path.is_file()
        else None
    )
    settings_dict = build_settings_dict(cfg, src_settings)
    _write_atomic(
        cfg.viper_settings_path,
        dumps_toml(settings_dict),
        mode=0o600,
    )

    # Generate host approvals.toml (0600)
    src_approvals = (
        tomllib.loads(cfg.source_approvals_path.read_text(encoding="utf-8"))
        if cfg.source_approvals_path.is_file()
        else None
    )
    approvals_dict = build_approvals_dict(policy.deny_manuals, src_approvals)
    _write_atomic(
        cfg.viper_approvals_path,
        dumps_toml(approvals_dict),
        mode=0o600,
    )

    skill_written: pathlib.Path | None = None
    if not no_skill:
        skill_written = render_viper_skill(cfg, env=env)

    daemon_restarted = False
    if not no_daemon:
        start_or_restart_daemon(cfg, restart=True, env=env)
        daemon_restarted = True

    return SyncResult(
        policy=policy,
        allowed_manuals=sorted(allowed_entries.keys()),
        excluded_policy=sorted(excluded_policy),
        excluded_cli=sorted(excluded_cli),
        removed_cached_manuals=removed_cached,
        kept_env_vars=kept_env_vars,
        dropped_env_vars=dropped_env_vars,
        search_index_invalidated=index_invalidated,
        skill_written=skill_written,
        daemon_restarted=daemon_restarted,
    )


def ensure_broker(
    cfg: BrokerConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Auto-sync or auto-start the broker when host UTCP is present; no-op otherwise."""
    if cfg.disabled:
        return "disabled"
    if not cfg.source_catalog_path.is_file():
        return "unconfigured"
    if not _command_exists(cfg.utcp_bin, env):
        return "no-utcp-bin"

    ensure_broker_dirs(cfg)
    if not cfg.viper_catalog_path.is_file() or not cfg.client_catalog_path.is_file():
        sync_broker(cfg, env=env)
        return "synced"

    if not is_daemon_live(cfg, env=env):
        start_or_restart_daemon(cfg, restart=False, env=env)
        return "started"

    return "running"


def get_broker_status(
    cfg: BrokerConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Gather structured status information for ``utcp-status`` and ``ouroboros-home status``."""
    source_present = cfg.source_catalog_path.is_file()
    synced = cfg.viper_catalog_path.is_file()
    policy: BrokerPolicy | None = None
    if cfg.policy_path.is_file():
        try:
            raw_pol = tomllib.loads(cfg.policy_path.read_text(encoding="utf-8"))
            policy = BrokerPolicy(
                allow_manuals=[
                    str(x) for x in raw_pol.get("allow_manuals", list(DEFAULT_ALLOW_MANUALS))
                ],
                deny_manuals=[
                    str(x) for x in raw_pol.get("deny_manuals", list(DEFAULT_DENY_MANUALS))
                ],
                deny_oauth_profiles=[
                    str(x)
                    for x in raw_pol.get(
                        "deny_oauth_profiles", list(DEFAULT_DENY_OAUTH_PROFILES)
                    )
                ],
                deny_env_vars=[
                    str(x) for x in raw_pol.get("deny_env_vars", list(DEFAULT_DENY_ENV_VARS))
                ],
                allow_cli_manuals=bool(
                    raw_pol.get("allow_cli_manuals", DEFAULT_ALLOW_CLI_MANUALS)
                ),
            )
        except (OSError, tomllib.TOMLDecodeError):
            policy = None

    manuals: list[str] = []
    if synced:
        try:
            cat = json.loads(cfg.viper_catalog_path.read_text(encoding="utf-8"))
            if isinstance(cat, Mapping) and isinstance(cat.get("manuals"), Mapping):
                manuals = sorted(str(k) for k in cat["manuals"].keys())
        except (OSError, json.JSONDecodeError):
            manuals = []

    daemon_output = ""
    live = False
    if not cfg.disabled and _command_exists(cfg.utcp_bin, env) and (
        synced or cfg.socket_path.exists()
    ):
        proc = subprocess.run(
            [cfg.utcp_bin, "daemon", "status"],
            env=cfg.daemon_env(env),
            text=True,
            capture_output=True,
            check=False,
        )
        daemon_output = (proc.stdout or proc.stderr or "").strip()
        combined = f"{proc.stdout}\n{proc.stderr}".upper()
        live = (
            proc.returncode == 0
            and cfg.socket_path.exists()
            and "STOPPED" not in combined
            and "NOT RUNNING" not in combined
        )

    if cfg.disabled:
        state = "disabled"
    elif live:
        state = "running"
    elif synced:
        state = "stopped"
    elif source_present:
        state = "not-synced"
    else:
        state = "unconfigured"

    return {
        "state": state,
        "configured": source_present or synced,
        "synced": synced,
        "live": live,
        "google_allowed": policy.google_allowed if policy else False,
        "allow_cli_manuals": policy.allow_cli_manuals if policy else False,
        "manuals": manuals,
        "manuals_count": len(manuals),
        "dotenv_present": cfg.viper_dotenv_path.is_file(),
        "client_catalog_present": cfg.client_catalog_path.is_file(),
        "socket_path": str(cfg.socket_path),
        "socket_present": cfg.socket_path.exists(),
        "viper_config_dir": str(cfg.viper_config_dir),
        "viper_cache_dir": str(cfg.viper_cache_dir),
        "source_state_dir": str(cfg.source_state_dir),
        "skill_path": str(cfg.skill_path),
        "skill_present": cfg.skill_path.is_file(),
        "daemon_output": daemon_output,
    }


def format_brief_status(info: Mapping[str, Any]) -> str:
    state = info["state"]
    if state == "disabled":
        return "UTCP broker: disabled (UTCP_VIPER_DISABLE=1)"
    if state == "unconfigured":
        return "UTCP broker: unconfigured (no host UTCP catalog)"
    if state == "not-synced":
        return "UTCP broker: not synced (run 'ouroboros-home utcp-sync')"
    google_str = "allowed" if info["google_allowed"] else "denied"
    return (
        f"UTCP broker: {state} "
        f"(manuals={info['manuals_count']}, google={google_str}, socket={info['socket_path']})"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default=None, help="Agent host data directory")
    parser.add_argument("--agent", default=None, help="Target agent name")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Sync filtered UTCP config, skill, and broker daemon")
    g_google = p_sync.add_mutually_exclusive_group()
    g_google.add_argument(
        "--allow-google",
        action="store_true",
        help="Allow google_* manuals, GOOGLE_WORKSPACE_TOKEN, and GOOGLE_* env vars",
    )
    g_google.add_argument(
        "--deny-google",
        action="store_true",
        help="Deny google_* manuals, GOOGLE_WORKSPACE_TOKEN, and GOOGLE_* env vars",
    )
    p_sync.add_argument(
        "--no-daemon",
        action="store_true",
        help="Skip starting/restarting the host UTCP broker daemon",
    )
    p_sync.add_argument(
        "--no-skill",
        action="store_true",
        help="Skip rendering skills/external/utcp-tools/SKILL.md",
    )

    p_status = sub.add_parser("status", help="Show host UTCP broker status")
    p_status.add_argument("--brief", action="store_true", help="Emit single-line summary")
    p_status.add_argument(
        "--if-configured",
        action="store_true",
        help="Print nothing when host UTCP is unconfigured",
    )
    p_status.add_argument("--json", action="store_true", help="Emit JSON status")

    sub.add_parser("stop", help="Stop host UTCP broker daemon")
    sub.add_parser("ensure", help="Ensure host UTCP broker is synced and running if configured")

    args = parser.parse_args(argv)
    cfg = resolve_broker_config(data_dir=args.data_dir, agent_name=args.agent)

    try:
        if args.cmd == "sync":
            res = sync_broker(
                cfg,
                allow_google=args.allow_google,
                deny_google=args.deny_google,
                no_daemon=args.no_daemon,
                no_skill=args.no_skill,
            )
            google_str = "allowed" if res.policy.google_allowed else "denied"
            print(
                f"==> UTCP broker synced ({len(res.allowed_manuals)} manual(s) allowed, google={google_str})"
            )
            if res.allowed_manuals:
                print(f"    Allowed manuals : {', '.join(res.allowed_manuals)}")
            if res.excluded_policy:
                print(f"    Denied (policy) : {', '.join(res.excluded_policy)}")
            if res.excluded_cli:
                print(f"    Excluded (CLI)  : {', '.join(res.excluded_cli)}")
            if res.kept_env_vars or res.dropped_env_vars:
                print(
                    f"    Broker .env     : {len(res.kept_env_vars)} kept, {len(res.dropped_env_vars)} filtered"
                )
            if res.skill_written is not None:
                print(f"    Rendered skill  : {res.skill_written}")
            if res.daemon_restarted:
                print(f"    Broker socket   : {cfg.socket_path}")
            return 0

        if args.cmd == "status":
            info = get_broker_status(cfg)
            if args.if_configured and not info["configured"]:
                return 0
            if args.json:
                print(json.dumps(info, indent=2))
                return 0
            if args.brief:
                print(format_brief_status(info))
                return 0
            print(format_brief_status(info))
            print(f"  Config dir   : {info['viper_config_dir']}")
            print(f"  Cache dir    : {info['viper_cache_dir']}")
            print(f"  State dir    : {info['source_state_dir']}")
            print(
                f"  Skill file   : {info['skill_path']} ({'present' if info['skill_present'] else 'absent'})"
            )
            if info["manuals"]:
                print(f"  Manuals      : {', '.join(info['manuals'])}")
            if info["daemon_output"]:
                for line in info["daemon_output"].splitlines():
                    print(f"  Daemon       : {line}")
            return 0

        if args.cmd == "stop":
            stop_daemon(cfg)
            print(f"==> UTCP broker daemon stopped ({cfg.socket_path}).")
            return 0

        if args.cmd == "ensure":
            action = ensure_broker(cfg)
            if action == "synced":
                print(f"==> UTCP broker initialized and started ({cfg.socket_path}).")
            elif action == "started":
                print(f"==> UTCP broker daemon started ({cfg.socket_path}).")
            return 0
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
