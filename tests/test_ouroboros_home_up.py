"""Regression tests for `bin/ouroboros-home` runtime, Portage layout, and config.env overrides."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys


REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
OUROBOROS_HOME_BIN = REPO_ROOT / "bin" / "ouroboros-home"

_MOCK_PODMAN_BODY = r'''
import json
import os
import pathlib
import sys

args = sys.argv[1:]
log_path = pathlib.Path(os.environ["MOCK_PODMAN_LOG"])
state_path = pathlib.Path(os.environ["MOCK_PODMAN_STATE"])

stdin_data = ""
if args[:1] == ["exec"] and "-i" in args and not sys.stdin.isatty():
    stdin_data = sys.stdin.read()

with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args, "stdin": stdin_data}) + "\n")

state = json.loads(state_path.read_text(encoding="utf-8"))


def save() -> None:
    state_path.write_text(json.dumps(state), encoding="utf-8")


def extract_format(argv: list[str]) -> str | None:
    for idx, tok in enumerate(argv):
        if tok in ("-f", "--format") and idx + 1 < len(argv):
            return argv[idx + 1]
        if tok.startswith("--format="):
            return tok.split("=", 1)[1]
    return None


if args[:2] == ["container", "inspect"]:
    if not state.get("exists", False):
        sys.exit(1)
    fmt = extract_format(args[2:])
    if fmt == "{{.State.Running}}":
        print("true" if state.get("running", False) else "false")
    elif fmt == "{{.Image}}":
        print("0123456789abcdef")
    sys.exit(0)

if args[:1] == ["inspect"]:
    if not state.get("exists", False):
        sys.exit(1)
    fmt = extract_format(args[1:]) or ""
    if fmt == "{{.State.CgroupPath}}":
        print("")
        sys.exit(0)
    if ".Mounts" in fmt:
        for m in state.get("mounts", []):
            dest, src_m = m["Destination"], m["Source"]
            print(f"{dest}\t{src_m}")
        sys.exit(0)
    sys.exit(0)

if args[:2] == ["image", "exists"]:
    sys.exit(0 if state.get("image_exists", True) else 1)

if args[:1] == ["build"]:
    sys.exit(0)

if args[:1] == ["run"]:
    mounts = []
    for idx, tok in enumerate(args):
        if tok in ("-v", "--volume") and idx + 1 < len(args):
            parts = args[idx + 1].split(":")
            if len(parts) >= 2:
                mounts.append({"Source": parts[0], "Destination": parts[1]})
    state["exists"] = True
    state["running"] = True
    state["mounts"] = mounts
    save()
    print("mock-container-id")
    sys.exit(0)

if args[:1] == ["start"]:
    if state.get("start_fails", False):
        print(
            state.get("start_stderr", "Error: failed to start container"),
            file=sys.stderr,
        )
        sys.exit(125)
    state["running"] = True
    save()
    print(args[1] if len(args) > 1 else "ouroboros-testagent")
    sys.exit(0)

if args[:1] == ["exec"]:
    if "pgrep" in args:
        sys.exit(0 if state.get("server_running", False) else 1)
    if "-d" in args:
        state["server_running"] = True
        save()
    sys.exit(0)

if args[:1] == ["ps"]:
    if state.get("exists", False):
        st = "Up 1 minute" if state.get("running", False) else "Exited (0) 1 minute ago"
        print(f"ouroboros-testagent  localhost/ouroboros-home:latest  {st}  127.0.0.1:18765->8765/tcp")
    sys.exit(0)

if args[:1] == ["images"]:
    print("localhost/ouroboros-home:latest  4.2GB  1 hour ago")
    sys.exit(0)

if args[:1] == ["rm"] or args[:2] == ["container", "rm"]:
    state["exists"] = False
    state["running"] = False
    save()
    sys.exit(0)

sys.exit(0)
'''.lstrip()

_MOCK_TASKSET_BODY = r'''
import json
import os
import pathlib
import sys

args = sys.argv[1:]
log_path = pathlib.Path(os.environ["MOCK_TASKSET_LOG"])
with log_path.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps({"argv": args}) + "\n")

if len(args) >= 3 and args[0] == "-c":
    os.execvp(args[2], args[2:])
sys.exit(0)
'''.lstrip()


_SANITIZED_ENV_VARS = (
    "OUROBOROS_AGENT",
    "OUROBOROS_AGENTS_FILE",
    "OUROBOROS_CONFIG_DIR",
    "OUROBOROS_CONFIG_HOST_DIR",
    "OUROBOROS_SHARE_DIR",
    "OUROBOROS_PYTHON",
    "OUROBOROS_HOSTNAME",
    "OUROBOROS_BRAIN_HOST_DIR",
    "OUROBOROS_DATA_HOST_DIR",
    "OUROBOROS_CARGO_HOST_DIR",
    "OUROBOROS_WORKSPACES_HOST_DIR",
    "OUROBOROS_HOST_PORT",
    "OUROBOROS_URL",
    "OUROBOROS_BRAIN_BRANCH",
    "OUROBOROS_TRUNK_BRANCH",
    "OUROBOROS_CPUSET",
    "OUROBOROS_CPUS",
    "OUROBOROS_SEED_REPO",
    "OUROBOROS_GIT_USER_NAME",
    "OUROBOROS_GIT_USER_EMAIL",
    "OUROBOROS_GIT_SSH_REWRITE_PREFIX",
    "OUROBOROS_GIT_SSH_REWRITE_INSTEAD_OF",
    "OUROBOROS_BOOTSTRAP_BASE_URL",
    "OUROBOROS_BOOTSTRAP_API_KEY",
    "OUROBOROS_BOOTSTRAP_MODEL",
    "OUROBOROS_BOOTSTRAP_MODEL_LIGHT",
    "OUROBOROS_BOOTSTRAP_MODEL_HEAVY",
    "OUROBOROS_BOOTSTRAP_MODEL_FALLBACKS",
    "OUROBOROS_BOOTSTRAP_MODEL_VISION",
    "OUROBOROS_BOOTSTRAP_MODEL_CONSCIOUSNESS",
    "OUROBOROS_BOOTSTRAP_MODEL_SAFETY",
    "OUROBOROS_PASSTHROUGH_VARS",
    "COPILOT_GITHUB_TOKEN",
    "UTCP_BIN",
    "UTCP_HOST_SOURCE_CONFIG_DIR",
    "UTCP_HOST_SOURCE_CACHE_DIR",
    "UTCP_HOST_SOURCE_STATE_DIR",
    "UTCP_VIPER_CONFIG_DIR",
    "UTCP_VIPER_CACHE_DIR",
    "UTCP_VIPER_SOCKET_PATH",
    "UTCP_VIPER_DISABLE",
)


@dataclass
class PodmanHarness:
    tmp_path: pathlib.Path
    home_dir: pathlib.Path
    config_dir: pathlib.Path
    missing_overlay_dir: pathlib.Path
    state_file: pathlib.Path
    log_file: pathlib.Path
    taskset_log_file: pathlib.Path
    env: dict[str, str]

    def set_state(
        self,
        *,
        exists: bool = False,
        running: bool = False,
        image_exists: bool = True,
        start_fails: bool = False,
        start_stderr: str = "Error: statfs: no such file or directory",
        mounts: list[dict[str, str]] | None = None,
        server_running: bool = False,
    ) -> None:
        payload = {
            "exists": exists,
            "running": running,
            "image_exists": image_exists,
            "start_fails": start_fails,
            "start_stderr": start_stderr,
            "mounts": list(mounts or []),
            "server_running": server_running,
        }
        self.state_file.write_text(json.dumps(payload), encoding="utf-8")

    def clear_calls(self) -> None:
        for f in (self.log_file, self.taskset_log_file):
            if f.exists():
                f.unlink()

    def raw_records(self) -> list[dict]:
        if not self.log_file.is_file():
            return []
        lines = self.log_file.read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line.strip()]

    def calls(self) -> list[list[str]]:
        return [rec["argv"] for rec in self.raw_records()]

    def taskset_calls(self) -> list[list[str]]:
        if not self.taskset_log_file.is_file():
            return []
        lines = self.taskset_log_file.read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["argv"] for line in lines if line.strip()]

    def run_cli(
        self,
        *args: str,
        agent: str | None = "testagent",
        port: int | None = 18765,
        extra_env: dict[str, str] | None = None,
        cli_path: pathlib.Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        cmd = [str(cli_path or OUROBOROS_HOME_BIN)]
        if agent is not None:
            cmd.extend(["-a", agent])
        if port is not None:
            cmd.extend(["--port", str(port)])
        cmd.extend(args)

        run_env = dict(self.env)
        if extra_env:
            run_env.update(extra_env)

        return subprocess.run(
            cmd,
            env=run_env,
            text=True,
            capture_output=True,
            check=False,
        )


def _make_harness(tmp_path: pathlib.Path) -> PodmanHarness:
    mock_bin = tmp_path / "mock-bin"
    mock_bin.mkdir(parents=True)
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True)
    config_dir = tmp_path / "config"
    config_dir.mkdir(parents=True)
    missing_overlay_dir = tmp_path / "does-not-exist" / "adaptive-overlay"
    state_file = tmp_path / "podman-state.json"
    log_file = tmp_path / "podman-calls.jsonl"
    taskset_log_file = tmp_path / "taskset-calls.jsonl"

    for name, body in (("podman", _MOCK_PODMAN_BODY), ("taskset", _MOCK_TASKSET_BODY)):
        script = mock_bin / name
        script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    env = dict(os.environ)
    for var in _SANITIZED_ENV_VARS:
        env.pop(var, None)
    base_path = env.get("PATH", "/usr/bin:/bin")
    env.update(
        {
            "HOME": str(home_dir),
            "OUROBOROS_CONFIG_DIR": str(config_dir),
            "OVERLAY_DIR": str(missing_overlay_dir),
            "MOCK_PODMAN_STATE": str(state_file),
            "MOCK_PODMAN_LOG": str(log_file),
            "MOCK_TASKSET_LOG": str(taskset_log_file),
            "PATH": f"{mock_bin}:{base_path}",
        }
    )

    harness = PodmanHarness(
        tmp_path=tmp_path,
        home_dir=home_dir,
        config_dir=config_dir,
        missing_overlay_dir=missing_overlay_dir,
        state_file=state_file,
        log_file=log_file,
        taskset_log_file=taskset_log_file,
        env=env,
    )
    harness.set_state()
    return harness


def _volumes_from_run_argv(run_argv: list[str]) -> list[str]:
    vols: list[str] = []
    for idx, tok in enumerate(run_argv):
        if tok in ("-v", "--volume") and idx + 1 < len(run_argv):
            vols.append(run_argv[idx + 1])
    return vols


def test_up_creates_new_container_without_overlay_dir_or_overlay_mount(tmp_path: pathlib.Path) -> None:
    harness = _make_harness(tmp_path)
    ssh_dir = harness.config_dir / "ssh"
    ssh_dir.mkdir(parents=True)
    assert not harness.missing_overlay_dir.exists()

    res = harness.run_cli("up")
    assert res.returncode == 0, f"stdout={res.stdout!r}\nstderr={res.stderr!r}"
    assert "ouroboros-testagent created from localhost/ouroboros-home:latest" in res.stdout

    run_calls = [c for c in harness.calls() if c[:1] == ["run"]]
    assert len(run_calls) == 1
    run_argv = run_calls[0]
    volumes = _volumes_from_run_argv(run_argv)

    assert not any("/mnt/adaptive-overlay" in tok for tok in run_argv)
    assert not any(tok.startswith("--cpuset-cpus") for tok in run_argv)
    assert harness.taskset_calls() == []
    agent_root = harness.home_dir / ".local" / "share" / "ouroboros-agents" / "testagent"
    brain_d = agent_root / "brain"
    data_d = agent_root / "data"
    cargo_d = agent_root / "cargo"
    ws_d = agent_root / "workspaces"
    assert volumes == [
        f"{ssh_dir}:/home/agent/.ssh:ro",
        f"{brain_d}:/home/agent/ouroboros:rw",
        f"{data_d}:/home/agent/data:rw",
        f"{cargo_d}:/home/agent/.cargo:rw",
        f"{ws_d}:/workspaces:rw",
    ]


def test_up_starts_existing_stopped_container_when_overlay_dir_missing(tmp_path: pathlib.Path) -> None:
    harness = _make_harness(tmp_path)
    agent_root = harness.home_dir / ".local" / "share" / "ouroboros-agents" / "testagent"
    harness.set_state(
        exists=True,
        running=False,
        mounts=[
            {"Source": str(agent_root / "brain"), "Destination": "/home/agent/ouroboros"},
            {"Source": str(agent_root / "data"), "Destination": "/home/agent/data"},
        ],
    )
    assert not harness.missing_overlay_dir.exists()

    res = harness.run_cli("up")
    assert res.returncode == 0, f"stdout={res.stdout!r}\nstderr={res.stderr!r}"
    assert "ouroboros-testagent started." in res.stdout
    assert "/mnt/adaptive-overlay" not in res.stdout
    assert "/mnt/adaptive-overlay" not in res.stderr

    calls = harness.calls()
    assert any(c == ["start", "ouroboros-testagent"] for c in calls)
    assert not any(c[:1] == ["run"] for c in calls)
    assert not any(c[:1] == ["rm"] or c[:2] == ["container", "rm"] for c in calls)


def test_up_fails_cleanly_without_rm_when_legacy_overlay_mount_source_missing(tmp_path: pathlib.Path) -> None:
    harness = _make_harness(tmp_path)
    gone_overlay = tmp_path / "removed-host-checkout" / "adaptive-overlay"
    assert not gone_overlay.exists()

    harness.set_state(
        exists=True,
        running=False,
        start_fails=True,
        start_stderr=f"Error: statfs {gone_overlay}: no such file or directory",
        mounts=[
            {"Source": str(gone_overlay), "Destination": "/mnt/adaptive-overlay"},
            {"Source": str(tmp_path / "brain"), "Destination": "/home/agent/ouroboros"},
        ],
    )

    res = harness.run_cli("up")
    assert res.returncode != 0
    assert "/mnt/adaptive-overlay" in res.stderr
    assert str(gone_overlay) in res.stderr
    assert "snapshot" in res.stderr
    assert "rename" in res.stderr

    calls = harness.calls()
    assert any(c == ["start", "ouroboros-testagent"] for c in calls)
    assert not any(c[:1] == ["rm"] or c[:2] == ["container", "rm"] for c in calls)
    assert not any(c[:1] == ["run"] for c in calls)

    status_res = harness.run_cli("status")
    assert status_res.returncode == 0
    assert "/mnt/adaptive-overlay" in status_res.stdout
    assert str(gone_overlay) in status_res.stdout
    assert "missing" in status_res.stdout


def test_up_and_status_report_note_when_legacy_overlay_mount_source_exists(tmp_path: pathlib.Path) -> None:
    harness = _make_harness(tmp_path)
    present_overlay = tmp_path / "legacy-checkout" / "adaptive-overlay"
    present_overlay.mkdir(parents=True)
    assert not harness.missing_overlay_dir.exists()

    harness.set_state(
        exists=True,
        running=False,
        mounts=[
            {"Source": str(present_overlay), "Destination": "/mnt/adaptive-overlay"},
            {"Source": str(tmp_path / "brain"), "Destination": "/home/agent/ouroboros"},
        ],
    )

    up_res = harness.run_cli("up")
    assert up_res.returncode == 0, f"stdout={up_res.stdout!r}\nstderr={up_res.stderr!r}"
    assert "ouroboros-testagent started." in up_res.stdout
    assert "note:" in up_res.stdout
    assert "/mnt/adaptive-overlay" in up_res.stdout
    assert str(present_overlay) in up_res.stdout

    calls = harness.calls()
    assert any(c == ["start", "ouroboros-testagent"] for c in calls)
    assert not any(c[:1] == ["rm"] or c[:2] == ["container", "rm"] for c in calls)
    assert not any(c[:1] == ["run"] for c in calls)

    status_res = harness.run_cli("status")
    assert status_res.returncode == 0, f"stdout={status_res.stdout!r}\nstderr={status_res.stderr!r}"
    assert "/mnt/adaptive-overlay" in status_res.stdout
    assert str(present_overlay) in status_res.stdout
    assert "exists" in status_res.stdout


def test_build_still_requires_overlay_dir_via_need_overlay(tmp_path: pathlib.Path) -> None:
    harness = _make_harness(tmp_path)
    assert not harness.missing_overlay_dir.exists()

    res = harness.run_cli("build", agent=None, port=None)
    assert res.returncode != 0
    assert "does not look like the adaptive-overlay repo root" in res.stderr
    assert str(harness.missing_overlay_dir) in res.stderr
    assert not any(c[:1] == ["build"] for c in harness.calls())


def test_cpuset_optional_by_default_and_enabled_via_config_or_env(tmp_path: pathlib.Path) -> None:
    harness = _make_harness(tmp_path)
    overlay = tmp_path / "valid-overlay"
    (overlay / "metadata").mkdir(parents=True)
    (overlay / "metadata" / "layout.conf").write_text("masters = gentoo\n", encoding="utf-8")
    (overlay / "app-ai" / "ouroboros").mkdir(parents=True)
    (overlay / "app-ai" / "ouroboros" / "ouroboros-7.13.3.ebuild").write_text("# ebuild\n", encoding="utf-8")

    # 1. Default (empty CPUSET): no taskset, no --cpuset-cpus
    build_default = harness.run_cli(
        "build",
        agent=None,
        port=None,
        extra_env={"OVERLAY_DIR": str(overlay)},
    )
    assert build_default.returncode == 0, build_default.stderr
    assert harness.taskset_calls() == []
    build_calls = [c for c in harness.calls() if c[:1] == ["build"]]
    assert len(build_calls) == 1
    assert not any(tok.startswith("--cpuset-cpus") for tok in build_calls[0])

    # 2. Configured in config.env: taskset + --cpuset-cpus applied to build, run, and exec
    harness.clear_calls()
    harness.set_state()
    cfg_lines = [
        "OUROBOROS_CPUSET=\"8-15,24-31\"",
        "OUROBOROS_GIT_USER_NAME=\"Custom Builder\"",
        "OUROBOROS_GIT_USER_EMAIL=\"builder@example.org\"",
    ]
    (harness.config_dir / "config.env").write_text("\n".join(cfg_lines) + "\n", encoding="utf-8")

    build_pinned = harness.run_cli(
        "build",
        agent=None,
        port=None,
        extra_env={"OVERLAY_DIR": str(overlay)},
    )
    assert build_pinned.returncode == 0, build_pinned.stderr
    assert any(tc[:2] == ["-c", "8-15,24-31"] for tc in harness.taskset_calls())
    pinned_build_argv = [c for c in harness.calls() if c[:1] == ["build"]][0]
    assert "--cpuset-cpus=8-15,24-31" in pinned_build_argv

    harness.clear_calls()
    up_pinned = harness.run_cli("up")
    assert up_pinned.returncode == 0, up_pinned.stderr
    assert any(tc[:2] == ["-c", "8-15,24-31"] for tc in harness.taskset_calls())
    run_argv = [c for c in harness.calls() if c[:1] == ["run"]][0]
    assert "--cpuset-cpus=8-15,24-31" in run_argv
    exec_calls = [c for c in harness.calls() if c[:1] == ["exec"] and "bash" in c]
    assert exec_calls
    for ec in exec_calls:
        idx = ec.index("taskset")
        assert ec[idx : idx + 3] == ["taskset", "-c", "8-15,24-31"]
    assert any("GIT_USER_NAME=Custom Builder" in tok for ec in exec_calls for tok in ec)
    assert any("GIT_USER_EMAIL=builder@example.org" in tok for ec in exec_calls for tok in ec)

    # 3. Caller explicit OUROBOROS_CPUSET="" wins over config.env
    harness.clear_calls()
    harness.set_state()
    up_override_empty = harness.run_cli("up", extra_env={"OUROBOROS_CPUSET": ""})
    assert up_override_empty.returncode == 0, up_override_empty.stderr
    assert harness.taskset_calls() == []
    run_argv_empty = [c for c in harness.calls() if c[:1] == ["run"]][0]
    assert not any(tok.startswith("--cpuset-cpus") for tok in run_argv_empty)
    exec_calls_empty = [c for c in harness.calls() if c[:1] == ["exec"] and "bash" in c]
    assert exec_calls_empty
    assert not any("taskset" in ec for ec in exec_calls_empty)


def test_installed_layout_share_dir_and_run_py_outside_repo_checkout(tmp_path: pathlib.Path) -> None:
    harness = _make_harness(tmp_path)

    installed_bin = tmp_path / "usr" / "bin" / "ouroboros-home"
    installed_bin.parent.mkdir(parents=True)
    shutil.copy2(OUROBOROS_HOME_BIN, installed_bin)
    assert not (tmp_path / "usr" / "ouroboros_extras").exists()

    share_dir = tmp_path / "usr" / "share" / "ouroboros-host"
    cdir = share_dir / "containers" / "ouroboros-home"
    cdir.mkdir(parents=True)
    containerfile = cdir / "Containerfile"
    containerfile.write_text("FROM scratch\n", encoding="utf-8")
    check_script = cdir / "home-check-system"
    check_script.write_text("#!/bin/bash\necho MARKER_FROM_SHARE_DIR\n", encoding="utf-8")

    # Auto-resolved overlay under $HOME/code/repos/github/adaptive-overlay when OVERLAY_DIR is unset
    home_overlay = harness.home_dir / "code" / "repos" / "github" / "adaptive-overlay"
    (home_overlay / "metadata").mkdir(parents=True)
    (home_overlay / "metadata" / "layout.conf").write_text("masters = gentoo\n", encoding="utf-8")
    (home_overlay / "app-ai" / "ouroboros").mkdir(parents=True)
    (home_overlay / "app-ai" / "ouroboros" / "ouroboros-7.13.3.ebuild").write_text("# ebuild\n", encoding="utf-8")

    base_env = dict(harness.env)
    base_env.pop("OVERLAY_DIR", None)
    base_env["PYTHONPATH"] = str(REPO_ROOT)
    base_env["OUROBOROS_SHARE_DIR"] = str(share_dir)

    res_agents = subprocess.run(
        [str(installed_bin), "agents", "--json"],
        env=base_env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_agents.returncode == 0, res_agents.stderr
    agents_data = json.loads(res_agents.stdout)
    assert agents_data[0]["name"] == "viper"
    assert agents_data[0]["discord_chat_id"] is None

    res_build = subprocess.run(
        [str(installed_bin), "build"],
        env=base_env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_build.returncode == 0, res_build.stderr
    build_argv = [c for c in harness.calls() if c[:1] == ["build"]][0]
    assert str(containerfile) in build_argv
    assert build_argv[-1] == str(home_overlay)

    harness.clear_calls()
    harness.set_state(exists=True, running=True)
    res_check = subprocess.run(
        [str(installed_bin), "-a", "testagent", "check"],
        env=base_env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_check.returncode == 0, res_check.stderr
    records = harness.raw_records()
    check_execs = [r for r in records if r["argv"][:1] == ["exec"] and "MARKER_FROM_SHARE_DIR" in r.get("stdin", "")]
    assert len(check_execs) == 1
