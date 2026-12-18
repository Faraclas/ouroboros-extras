# ouroboros-extras

Host-side habitat tooling, lifecycle scripts, zero-secret UTCP credential
broker, agent skills, and collaboration CLIs for persistent, self-evolving
[Ouroboros](https://github.com/razzant/ouroboros) agents (`ouroboros-home`)
running in rootless Podman containers on Gentoo Linux.

## Repository Scope & Separation of Concerns

- **[`adaptive-overlay`](https://github.com/Faraclas/adaptive-overlay)** (Gentoo
  Overlay): Holds Gentoo ebuilds (`app-ai/ouroboros`, `app-ai/ouroboros-host`,
  `dev-util/utcp`, `x11-misc/cua-driver`, etc.). Inside `ouroboros-home`,
  `app-ai/ouroboros` owns Portage `site-packages` and `/usr/share/ouroboros/seed`,
  decoupled from the live mutable checkout at `/home/agent/ouroboros`.
- **`ouroboros-extras`** (This Repository): Holds the `ouroboros-home` Gentoo
  container recipe (`Containerfile`), the `ouroboros-home` habitat manager
  (`build`, `up`, `stop`, `stage`, `harvest`, `unstage`, `snapshot`, `reset`,
  `utcp-sync`), the `ouroboros-chat` / `viper-chat` collaboration CLIs, the
  host-side UTCP credential broker, systemd user service, and portable agent
  skills. At runtime (`ouroboros-home up`), the container mounts no host overlay
  checkout and uses its own git-synced `/var/db/repos/adaptive-overlay`;
  `OVERLAY_DIR` is used only by `ouroboros-home build`.
- **[`razzant/ouroboros`](https://github.com/razzant/ouroboros)** (Upstream
  Ouroboros Runtime): Cloned (or seeded via `OUROBOROS_SEED_REPO`) into each
  agent's mutable host bind-mount (`~/.local/share/ouroboros-brain` ->
  `/home/agent/ouroboros`).

## Directory Layout

```text
ouroboros-extras/
├── LICENSE                         # MIT License
├── bin/
│   ├── ouroboros-chat              # Multi-agent chat, memory search & status CLI
│   ├── ouroboros-home              # Habitat lifecycle, Git airlock & UTCP CLI
│   └── viper-chat                  # Default-agent alias for ouroboros-chat
├── containers/
│   └── ouroboros-home/
│       ├── Containerfile           # Gentoo habitat container recipe (-march=native)
│       └── home-check-system       # Portage / Python hygiene check script
├── docs/
│   └── SPEC.md                     # MCP server & remote collaboration spec
├── ouroboros_extras/
│   ├── __init__.py
│   ├── agents.py                   # Named agent registry & profile resolution
│   ├── utcp_broker.py              # Host-side zero-secret UTCP credential broker
│   └── viper_chat.py               # WebSocket, HTTP & SQLite collaboration client
├── skills/
│   └── collaborate-with-viper/
│       └── SKILL.md                # Portable host-agent collaboration skill
├── systemd/
│   └── ouroboros-home.service      # Optional systemd --user lifecycle unit
├── tests/                          # Pytest unit & hermetic CLI regression suite
└── pyproject.toml
```

## Quick Start

Install via Portage (`app-ai/ouroboros-host` from `adaptive-overlay`) or link
`bin/ouroboros-home`, `bin/ouroboros-chat`, and `bin/viper-chat` onto `PATH`:

```bash
# Build the base Gentoo habitat image against adaptive-overlay
ouroboros-home build

# Start or stop the default habitat (viper) or a named agent (-a <agent>)
ouroboros-home up
ouroboros-home stop

# Register and manage additional local or remote agents
ouroboros-home register hydra --port 8766
ouroboros-home register remote-agent --url https://agent-host.example.ts.net --remote
ouroboros-home -a hydra up
ouroboros-chat agents

# Open an interactive shell inside the habitat
ouroboros-home terminal
ouroboros-home terminal <repo>
ouroboros-home terminal --root

# Inspect live status, active works, open questions, and rooms (-a optional)
ouroboros-chat status
ouroboros-chat -a hydra status

# Search memory index (read-only FTS5 across notes, chronicle, closure briefs)
ouroboros-chat search "release checklist" --limit 5
ouroboros-chat search "packaging" --scope project:overlay-audit --json

# Send a message (Main chat or project room) and wait (`viper-chat` alias)
ouroboros-chat send "Checking in on the staged workspace." --wait
ouroboros-chat -a hydra send "Run the test suite" --wait
ouroboros-chat send --chat-id <room_id> "Project update" --wait

# Answer an open multiple-choice decision card in the Web UI
ouroboros-chat answer --index 0 --comment "Approved"

# Stage a host repository, harvest commits, and clean up when merged
ouroboros-home stage ~/code/repos/github/<repo>
ouroboros-home harvest <repo>
ouroboros-home unstage <repo>

# Sync filtered host UTCP manuals/policies without exposing secrets in container
ouroboros-home utcp-sync
ouroboros-home utcp-status

# Save a container rootfs snapshot (auto-purges build caches & rotates snap-*)
ouroboros-home snapshot
ouroboros-home snapshots
```

## Local Host Configuration (`~/.config/ouroboros/`)

Host-specific overrides live in `${OUROBOROS_CONFIG_DIR:-${XDG_CONFIG_HOME:-~/.config}/ouroboros}`
and are never committed to the repository:

- **`config.env`**: Optional shell assignments loaded automatically by
  `ouroboros-home` (explicit caller environment variables always take
  precedence):
  - `OUROBOROS_CPUSET`: Optional CPU affinity list (e.g. `"0-7"`); unset by
    default so all host cores are available.
  - `OUROBOROS_SEED_REPO`: Optional Git URL used when bootstrapping a fresh
    `/home/agent/ouroboros` checkout (defaults to
    `https://github.com/razzant/ouroboros.git`).
  - `OUROBOROS_GIT_USER_NAME` / `OUROBOROS_GIT_USER_EMAIL`: Git author identity
    inside the container and staged workspaces (falls back to host
    `git config --global` and then `Ouroboros Agent <agent@localhost>`).
  - `OUROBOROS_GIT_SSH_REWRITE_PREFIX` / `OUROBOROS_GIT_SSH_REWRITE_INSTEAD_OF`:
    Optional HTTPS-to-SSH URL rewrite when `~/.config/ouroboros/ssh/id_ed25519`
    is mounted.
  - `OUROBOROS_BOOTSTRAP_BASE_URL`, `OUROBOROS_BOOTSTRAP_API_KEY` (or
    `COPILOT_GITHUB_TOKEN`), and `OUROBOROS_BOOTSTRAP_MODEL*`: Optional initial
    `settings.json` provider bootstrap when `/home/agent/data/settings.json`
    does not yet exist.
- **`agents.json`**: Named agent profiles and local overrides (such as
  `discord_chat_id` and `discord_label` for Discord room labeling).
- **`.env`**: Optional container environment file passed via `--env-file`.
- **`ssh/`**: Optional SSH directory mounted read-only at `/home/agent/.ssh:ro`.

## Documentation

- **[MCP & Remote Collaboration Specification](docs/SPEC.md)**: Design for local
  `stdio` and remote `Streamable HTTP` MCP transport across co-located workstations
  and remote hosts.
- **[Collaborate with Viper Skill](skills/collaborate-with-viper/SKILL.md)**:
  Portable instructions for host coding agents collaborating with `ouroboros-home`.
