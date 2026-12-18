---
name: collaborate-with-viper
description: >-
  Guides host coding agents on how to communicate, inspect, stage repositories
  for, and collaborate with Viper (or named Ouroboros agents) running inside the
  rootless Gentoo ouroboros-home Podman habitat. Activate this skill whenever
  the user mentions Viper, ouroboros-home, ouroboros-chat, or asks to
  collaborate with, message, stage code for, check on, debug, or snapshot an
  Ouroboros habitat.
version: 1.4.0
author: Faraclas
platforms: [linux]
metadata:
  hermes:
    tags: [viper, ouroboros, podman, gentoo, multi-agent]
---

# Collaborate with Viper Skill

**Viper** is the default persistent, self-evolving Ouroboros agent running
inside a rootless Gentoo Linux Podman container (`ouroboros-home`, hostname
`viper`). Additional local or remote Ouroboros agents can also be targeted by
name via `-a <agent>` using `ouroboros-home` and `ouroboros-chat`.

Use this skill from any host coding agent to inspect live runtime state, search
the read-only FTS5 memory index, stage host Git repositories into the isolated
container workbench, dispatch tasks and await replies, answer open Web UI
decision cards, and manage container snapshots.

## 1. Architecture, CLI Tools & Host Paths

- **Host CLIs (installed on `PATH` via `app-ai/ouroboros-host` or `~/.local/bin`):**
  - `ouroboros-home`: Container lifecycle (`up`, `stop`, `down`, `reset`),
    snapshot management (`snapshot`, `snapshots`, `prune-snapshots`), Git
    airlock (`stage`, `harvest`, `unstage`, `workspaces`), and host UTCP
    credential broker management (`utcp-sync`, `utcp-status`, `utcp-stop`).
  - `ouroboros-chat` / `viper-chat`: Live status across all rooms (`status`),
    agent discovery (`agents`), read-only FTS5 memory search (`search`),
    WebSocket task dispatch (`send`), and quiz/decision card replies (`answer`).
- **Default Container & Endpoint:** `ouroboros-home` (hostname: `viper`),
  Web UI `http://127.0.0.1:8765`, WebSocket `ws://127.0.0.1:8765/ws`, read-only
  memory search `GET /api/memory/search`. Main chat is `chat_id=1`; optional
  Discord room metadata can be configured in `~/.config/ouroboros/agents.json`.
- **Default Host Bind-Mounts -> Container Paths (for `viper`):**
  - `~/.local/share/ouroboros-brain` -> `/home/agent/ouroboros`
    (mutable Ouroboros repository; branches `ouroboros` and `ouroboros-stable`).
  - `~/.local/share/ouroboros-data` -> `/home/agent/data`
    (`settings.json`, `state/dialog.sqlite`, `state/memory_index.sqlite`,
    `memory/`, `projects/*/closure_brief.md`, `logs/`).
  - `~/.local/share/ouroboros-cargo` -> `/home/agent/.cargo`
  - `~/agent-workspaces` -> `/workspaces`
    - Staged & internal projects: `~/agent-workspaces/projects/<name>` ->
      `/workspaces/projects/<name>`
    - Subagent swarm worktrees: `~/agent-workspaces/subagent_worktrees` ->
      `/workspaces/subagent_worktrees`
    - Reports & deliverables: `~/agent-workspaces/Deliverables` ->
      `/workspaces/Deliverables`
- **Host Overrides:** `~/.config/ouroboros/config.env` (optional CPU affinity,
  git identity, seed repo, initial model bootstrap) and
  `~/.config/ouroboros/agents.json` (named local/remote agents and room labels).

## 2. Standard Workflows

Do not write ad-hoc Python `sqlite3` scripts against `dialog.sqlite` —
`viper-chat` / `ouroboros-chat` already queries `/api/state`,
`/api/memory/search`, `dialog.sqlite` (in read-only URI mode), and staged
workspaces cleanly.

### A. Check Live Status, Active Swarm Works, Rooms & Messages

```bash
viper-chat status
# Or target another registered agent:
ouroboros-chat -a hydra status
```

- Reports:
  1. Live runtime state (`Workers: X running, Y pending`, spend, UI status)
  2. Active and paused works (including background project tasks and active
     subagent workers)
  3. Open multiple-choice decision cards waiting for an answer
  4. Known rooms (`chat_id=1` Main Chat, optional configured Discord room, and
     project room `chat_id`s)
  5. Staged workspaces in `/workspaces/projects/*` and their host source paths
  6. Recent messages across all rooms (filter with `--chat-id <ID>` and
     `-m <count>`)

### B. Search the Memory Index (Read-Only FTS5)

```bash
# Default active-scoped ranked search across knowledge, chronicle, closure briefs, and scratch
viper-chat search "preflight runner" --limit 5

# Filter by scope and include closed/archived records
viper-chat search "packaging" --scope project:overlay-audit --include-archived --limit 5

# Emit raw JSON from GET /api/memory/search
viper-chat search "packaging" --scope project:overlay-audit --include-archived --json
```

- Backed by `GET http://127.0.0.1:8765/api/memory/search`, opening
  `state/memory_index.sqlite` in `mode=ro` with zero locks or writes.
- Supported parameters: `query`, `--scope` (`global`, `story`, `project:<id>`,
  or `room:<chat_id>`), `--include-archived`, `--limit` (`1..50`), and `--json`.

### C. Send a Message & Wait for Reply

```bash
viper-chat send   "Hello from the host agent — please inspect /workspaces/projects/<repo_name>."   --wait --timeout 360
```

- Identify which host agent or tool is messaging so dialogue context stays clear.
- With `--wait`, `viper-chat` streams tool calls (`[tool]`) and prints the final
  reply upon `task_done`. If the agent schedules a background project work via
  `start_task`, the immediate turn completes once scheduled while the project
  work continues in its dedicated project room (visible via `viper-chat status`).

### D. Stage a Host Repository for Review or Development

Host repositories under `~/code/repos/...` are never bind-mounted directly into
the container. Stage them through the Git airlock:

```bash
# 1. Clone/update the host repo into /workspaces/projects/<repo_name> (branch: ouroboros-work)
ouroboros-home stage ~/code/repos/github/<repo_name>

# 2. Ask the agent to review or implement changes in /workspaces/projects/<repo_name>
viper-chat send   "Staged <repo_name> at /workspaces/projects/<repo_name> (branch: ouroboros-work). Please run tests and implement the requested changes."   --wait --timeout 360

# 3. Fetch committed work back into the host repository as branch ouroboros/ouroboros-work
ouroboros-home harvest <repo_name>

# 4. When merged and finished, close the Web UI project tab and remove the staged copy
ouroboros-home unstage <repo_name>
```

### E. Inspect Context Mode & Provider Token Telemetry

Every model round and memory-view render writes a JSON record to
`~/.local/share/ouroboros-data/logs/events.jsonl`. Inspect recent telemetry
with zero API cost:

```bash
python3 -c '
import json, pathlib
events_path = pathlib.Path.home() / ".local/share/ouroboros-data/logs/events.jsonl"
evs = [json.loads(line) for line in events_path.open(encoding="utf-8")]
for e in evs[-40:]:
    if e.get("type") in ("context_memory_view", "llm_round"):
        print(
            e.get("ts"),
            e.get("type"),
            e.get("task_id"),
            e.get("room_id"),
            e.get("round"),
            e.get("model"),
            "prompt=", e.get("prompt_tokens"),
            "spec=", e.get("spec"),
        )
'
```

## 3. Habitat Lifecycle & Snapshot Commands

```bash
# Start container + launch server.py (idempotent)
ouroboros-home up

# Gracefully stop server.py + stop container (preserves /usr & volumes)
ouroboros-home stop

# Restart only server.py inside the running container
ouroboros-home restart-server

# Verify Portage Python hygiene and UTCP broker health
ouroboros-home check

# Take a timestamped rootfs snapshot, update golden tag(s), and prune old snap-* tags
ouroboros-home snapshot
ouroboros-home snapshots
```

## 4. Division of Responsibilities (Host vs. Container Agent)

1. **Inside the Container (`ouroboros-home`)**:
   - Emerging and testing Gentoo/GURU packages via passwordless `sudo -n`
     (`emerge`, `etc-update`, `eselect`, `pkgcheck`, `pkgdev`).
   - Evolving the mutable Ouroboros codebase (`/home/agent/ouroboros`), skills,
     and memory notes.
   - Orchestrating multi-seat subagent workers across configured model tiers.
2. **On the Host**:
   - Staging and harvesting Git repositories (`ouroboros-home stage` / `harvest`).
   - Syncing host UTCP manuals/policies through the zero-secret broker
     (`ouroboros-home utcp-sync`).
   - Taking rootfs snapshots (`ouroboros-home snapshot`) after new Gentoo
     packages are emerged and verified, and recording permanent system
     dependencies in `Containerfile` or ebuilds.
