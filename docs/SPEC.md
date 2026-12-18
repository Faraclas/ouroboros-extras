# Ouroboros Extras & MCP Specification

## 1. Purpose

`ouroboros-extras` provides the host-side habitat controller (`ouroboros-home`),
collaboration CLIs (`ouroboros-chat` / `viper-chat`), and the Model Context
Protocol (`ouroboros-mcp`) interface for collaborating with persistent
Ouroboros agents (`ouroboros-home`).

The MCP server is designed to support **two deployment topologies**:

1. **Co-located Host Topology (Local Workstation)**:
   - Host coding agents (Zed Agent Panel, CLI coding assistants, and local
     orchestration daemons) run on the same Linux host as the `ouroboros-home`
     Podman container.
   - Clients invoke `ouroboros-mcp` over **local `stdio`** or loopback HTTP.
2. **Remote / Network Topology (Laptop, Remote IDE, or Dedicated Linux Server)**:
   - The Ouroboros container runs on a separate Linux host or VPS
     (e.g. `https://agent-host.example.ts.net`) from the calling client.
   - Clients connect over **Streamable HTTP (`/mcp`)** across a private network
     (Tailscale or SSH tunnel) with bearer authentication.
   - No shared host filesystem is assumed for remote callers.

## 2. Transport Modes

### 2.1 Local `stdio` (`ouroboros-mcp stdio`)

- Launched as a subprocess by local MCP hosts (Zed `context_servers`, MCP JSON
  configurations, or CLI agent runners).
- Standard output is reserved strictly for JSON-RPC MCP frames; diagnostics go
  to standard error.

### 2.2 Streamable HTTP (`ouroboros-mcp serve`)

- ASGI service (Starlette + Uvicorn) binding to `127.0.0.1` by default (for SSH
  port forwarding) or an explicit private network / Tailscale interface IP.
- Requires a bearer token (`OUROBOROS_MCP_TOKEN`) when bound to a non-loopback
  interface.

## 3. Core MCP Tool Contract

To prevent network timeouts during long-running Ouroboros turns (such as
multi-agent swarm builds or source-compiled `emerge` runs), task execution is
asynchronous by default with optional bounded waiting:

- **`viper_status`**:
  Returns live server state (`/api/state`), active worker status, evolution and
  background consciousness flags, and recent dialogue summary.
- **`viper_chat_history`**:
  Returns recent messages from `dialog.sqlite` (or HTTP dialogue endpoint) for a
  given `chat_id` (default `1`), paginated by sequence number `seq`.
- **`viper_send`**:
  Submits a message to the target agent (`chat_id=1` by default). Accepts an
  optional `wait_seconds` parameter (default `0` for immediate `task_id` return,
  or bounded wait up to `wait_seconds` for conversational turns).
- **`viper_task_status`**:
  Queries the status, tool-call progress, and final reply of a submitted
  `task_id`.
- **`viper_workspaces`**:
  Lists repositories currently staged in `/workspaces/projects`.
- **`viper_stage_repo` / `viper_harvest_repo`**:
  - *Local mode*: Stages/harvests from a co-located host repository path.
  - *Remote mode*: Stages a repository from a Git remote URL + ref or an uploaded
    Git bundle/patch, and harvests the resulting branch as a Git bundle/patch or
    pushed remote branch.
- **`viper_habitat_snapshot`**:
  Commits the current `ouroboros-home` container rootfs layer to a Podman image
  tag (e.g., `localhost/ouroboros-home:viper`) so newly emerged Gentoo packages
  persist across resets.
