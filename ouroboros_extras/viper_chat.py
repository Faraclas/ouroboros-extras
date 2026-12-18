#!/usr/bin/env python3
"""Helper CLI for host agent <-> Ouroboros agent collaboration over WebSocket, HTTP & SQLite."""

import argparse
import asyncio
import json
import pathlib
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from ouroboros_extras.agents import AgentProfile, DEFAULT_AGENT_NAME, list_agents, resolve_agent

AGENT_NAME = DEFAULT_AGENT_NAME
AGENT_DISPLAY_NAME = "Viper"
DISCORD_CHAT_ID: int | None = None
DISCORD_LABEL: str | None = None
IS_REMOTE = False
WS_URL = "ws://127.0.0.1:8765/ws"
STATE_URL = "http://127.0.0.1:8765/api/state"
DECISIONS_URL = "http://127.0.0.1:8765/api/decisions"
MEMORY_SEARCH_URL = "http://127.0.0.1:8765/api/memory/search"
DATA_DIR = pathlib.Path.home() / ".local" / "share" / "ouroboros-data"
WORKSPACES_DIR = pathlib.Path.home() / "agent-workspaces"
DIALOG_DB = DATA_DIR / "state" / "dialog.sqlite"
EVENTS_LOG = DATA_DIR / "logs" / "events.jsonl"
TOOLS_LOG = DATA_DIR / "logs" / "tools.jsonl"


def apply_agent(profile: AgentProfile) -> None:
    """Bind module-level URLs and local host paths to the selected agent profile."""
    global AGENT_NAME, AGENT_DISPLAY_NAME, DISCORD_CHAT_ID, DISCORD_LABEL, IS_REMOTE
    global WS_URL, STATE_URL, DECISIONS_URL, MEMORY_SEARCH_URL
    global DATA_DIR, WORKSPACES_DIR, DIALOG_DB, EVENTS_LOG, TOOLS_LOG

    AGENT_NAME = profile.name
    AGENT_DISPLAY_NAME = profile.display_name
    DISCORD_CHAT_ID = profile.discord_chat_id
    DISCORD_LABEL = profile.discord_label
    IS_REMOTE = profile.is_remote
    WS_URL = profile.ws_url
    STATE_URL = profile.api_url("/api/state")
    DECISIONS_URL = profile.api_url("/api/decisions")
    MEMORY_SEARCH_URL = profile.api_url("/api/memory/search")
    DATA_DIR = profile.data_dir
    WORKSPACES_DIR = profile.workspaces_dir
    DIALOG_DB = profile.dialog_db
    EVENTS_LOG = profile.events_log
    TOOLS_LOG = profile.tools_log


def _start_hint() -> str:
    if IS_REMOTE:
        return f"Check remote agent connectivity ({STATE_URL})"
    if AGENT_NAME == DEFAULT_AGENT_NAME:
        return "Start with: ouroboros-home up"
    return f"Start with: ouroboros-home -a {AGENT_NAME} up"


def get_api_state(state_url: str | None = None, timeout: float = 5.0) -> dict:
    try:
        with urllib.request.urlopen(state_url or STATE_URL, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"error": str(exc)}


def build_room_labels(state: dict) -> dict[int, str]:
    labels: dict[int, str] = {
        0: "System",
        1: "Main Chat",
    }
    if DISCORD_CHAT_ID is not None:
        labels[DISCORD_CHAT_ID] = DISCORD_LABEL or "Discord"
    for proj in state.get("projects", []) or []:
        cid = proj.get("chat_id")
        name = proj.get("name") or proj.get("id")
        if cid is not None and name:
            labels[int(cid)] = f"Project: {name}"
    return labels


def list_staged_projects() -> list[dict]:
    projects_dir = WORKSPACES_DIR / "projects"
    if not projects_dir.is_dir():
        return []
    result = []
    for entry in sorted(projects_dir.iterdir()):
        if not entry.is_dir():
            continue
        git_dir = entry / ".git"
        if not git_dir.exists():
            continue
        src_file = git_dir / "ouroboros-source-path"
        src_path = (
            src_file.read_text(encoding="utf-8").strip()
            if src_file.exists()
            else "(internal project)"
        )
        try:
            branch = (
                subprocess.check_output(
                    ["git", "-C", str(entry), "rev-parse", "--abbrev-ref", "HEAD"],
                    stderr=subprocess.DEVNULL,
                )
                .decode("utf-8")
                .strip()
            )
        except Exception:
            branch = "?"
        result.append(
            {
                "name": entry.name,
                "container_path": f"/workspaces/projects/{entry.name}",
                "host_path": str(entry),
                "source_repo": src_path,
                "branch": branch,
            }
        )
    return result


def query_recent_dialogue(
    limit: int = 6, chat_id: int | None = None
) -> list[dict]:
    if not DIALOG_DB.exists():
        return []
    conn = sqlite3.connect(f"file:{DIALOG_DB}?mode=ro", uri=True)
    try:
        if chat_id is not None:
            rows = conn.execute(
                """
                SELECT seq, ts, chat_id, task_id, direction, kind, body
                FROM dialogue
                WHERE chat_id = ? AND direction IN ('in', 'out')
                ORDER BY seq DESC
                LIMIT ?
                """,
                (chat_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT seq, ts, chat_id, task_id, direction, kind, body
                FROM dialogue
                WHERE direction IN ('in', 'out')
                ORDER BY seq DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    finally:
        conn.close()
    items = []
    for seq, ts, cid, tid, direction, kind, body in reversed(rows):
        b = json.loads(body) if body else {}
        items.append(
            {
                "seq": seq,
                "ts": ts,
                "chat_id": cid,
                "task_id": tid,
                "direction": direction,
                "kind": kind,
                "source": b.get("source", ""),
                "text": b.get("text", ""),
            }
        )
    return items


def max_dialogue_seq() -> int:
    if not DIALOG_DB.exists():
        return 0
    conn = sqlite3.connect(f"file:{DIALOG_DB}?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM dialogue").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def cmd_status(args: argparse.Namespace) -> int:
    state = get_api_state()
    if "error" in state:
        print(f"{AGENT_DISPLAY_NAME} Web UI unreachable ({STATE_URL}): {state['error']}")
        print(_start_hint())
        return 1

    room_labels = build_room_labels(state)

    print(f"=== {AGENT_DISPLAY_NAME} Live Status ({STATE_URL}) ===")
    print(f"Served UI       : {state.get('served_ui')}")
    print(f"Evolution       : {state.get('evolution_enabled')}")
    print(f"Consciousness   : {state.get('bg_consciousness_enabled')}")
    print(
        f"Workers         : {state.get('running_count', 0)} running, "
        f"{state.get('pending_count', 0)} pending "
        f"({state.get('workers_alive', 0)}/{state.get('workers_total', 0)} alive)"
    )
    print(
        f"Spend           : ${state.get('spent_usd', 0):.2f} / "
        f"${state.get('budget_limit', 0):.2f}"
    )

    works = state.get("works", []) or []
    if works:
        print("\n=== Active & Paused Works ===")
        for w in works:
            wid = w.get("work_id")
            act = w.get("activity")
            name = w.get("name") or f"({w.get('kind', 'work')})"
            room_id = w.get("room")
            rlabel = room_labels.get(room_id, f"chat_id={room_id}")
            tails = w.get("tails") or []
            tail_str = (
                "; ".join(t.get("text", "") for t in tails if t.get("text"))
                if tails
                else ""
            )
            extra = f" [{tail_str}]" if tail_str else ""
            print(f"  - [{act}] {wid}: {name} ({rlabel}){extra}")

    questions = state.get("current_questions", []) or []
    open_qs = [q for q in questions if q.get("quiz_state") == "open"]
    if open_qs:
        print("\n=== Open Questions Waiting for Answer ===")
        for q in open_qs:
            tid = q.get("task_id")
            qid = q.get("quiz_id")
            pname = q.get("project_name") or "Main Chat"
            pcid = q.get("project_chat_id") or q.get("chat_id")
            rec = q.get("recommended_index")
            print(
                f"  - decision_id=quiz:{tid}:{qid} in {pname} (chat_id={pcid})"
            )
            print(f"    Question: {q.get('question')}")
            for idx, opt in enumerate(q.get("options") or []):
                tag = " (recommended)" if idx == rec else ""
                print(f"      [{idx}] {opt}{tag}")

    projects = state.get("projects", []) or []
    if projects:
        print(f"\n=== {AGENT_DISPLAY_NAME} Projects & Chat Rooms ===")
        print("  - chat_id=1          : Main Chat")
        if DISCORD_CHAT_ID is not None:
            print(f"  - chat_id={DISCORD_CHAT_ID:<10} : {DISCORD_LABEL or 'Discord'}")
        for p in projects:
            print(
                f"  - chat_id={p.get('chat_id'):<10} : {p.get('name')} "
                f"({p.get('working_dir')})"
            )

    staged = [] if IS_REMOTE else list_staged_projects()
    if staged:
        print("\n=== Staged Workspaces (/workspaces/projects/*) ===")
        for s in staged:
            print(
                f"  - {s['container_path']} (branch: {s['branch']}) "
                f"<- {s['source_repo']}"
            )

    msgs = [] if IS_REMOTE else query_recent_dialogue(limit=args.messages, chat_id=args.chat_id)
    if msgs:
        scope = (
            f"chat_id={args.chat_id}"
            if args.chat_id is not None
            else "All Rooms"
        )
        print(f"\n=== Recent Messages ({scope}) ===")
        for m in msgs:
            who = AGENT_DISPLAY_NAME if m["direction"] == "out" else "User/Host"
            cid = m["chat_id"]
            rlabel = room_labels.get(cid, f"chat_id={cid}")
            src = f" src={m['source']}" if m.get("source") else ""
            print(
                f"\n--- [{m['ts']}] {who} in {rlabel} "
                f"(chat_id={cid}{src} task={m['task_id']}) ---"
            )
            print(m["text"])
    elif IS_REMOTE:
        print("\n=== Remote Agent Note ===")
        print("Local dialog.sqlite / staged workspaces are not mounted for remote targets.")
    return 0


async def _send_ws(message: str, chat_id: int) -> None:
    import websockets

    async with websockets.connect(WS_URL) as ws:
        payload = {"type": "chat", "content": message, "chat_id": chat_id}
        await ws.send(json.dumps(payload))
        await asyncio.sleep(1.0)


def cmd_send(args: argparse.Namespace) -> int:
    start_seq = 0 if IS_REMOTE else max_dialogue_seq()
    start_events_offset = (
        0 if IS_REMOTE or not EVENTS_LOG.exists() else EVENTS_LOG.stat().st_size
    )
    start_tools_offset = (
        0 if IS_REMOTE or not TOOLS_LOG.exists() else TOOLS_LOG.stat().st_size
    )

    asyncio.run(_send_ws(args.message, args.chat_id))
    print(f"Sent message to {AGENT_DISPLAY_NAME} ({AGENT_NAME}, chat_id={args.chat_id}).")

    if not args.wait:
        return 0

    if IS_REMOTE or not EVENTS_LOG.exists():
        print(
            f"Remote/unmounted target {AGENT_NAME}: `--wait` cannot tail local dialog.sqlite; "
            f"check `ouroboros-chat -a {AGENT_NAME} status`."
        )
        return 0

    print(f"Waiting up to {args.timeout}s for {AGENT_DISPLAY_NAME}'s reply...")
    deadline = time.time() + args.timeout
    target_task_id = None

    while time.time() < deadline:
        time.sleep(2.0)

        if TOOLS_LOG.exists():
            with TOOLS_LOG.open("r", errors="replace") as f:
                f.seek(start_tools_offset)
                for line in f:
                    start_tools_offset += len(line.encode("utf-8", errors="replace"))
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if rec.get("type") == "tool_call_started":
                        tool = rec.get("tool")
                        tid = rec.get("task_id")
                        if target_task_id is None or tid == target_task_id:
                            print(f"  [tool] {tid}: {tool}", flush=True)

        if EVENTS_LOG.exists():
            with EVENTS_LOG.open("r", errors="replace") as f:
                f.seek(start_events_offset)
                for line in f:
                    start_events_offset += len(
                        line.encode("utf-8", errors="replace")
                    )
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    etype = rec.get("type")
                    if etype == "task_received":
                        task = rec.get("task") or {}
                        if (
                            task.get("chat_id") == args.chat_id
                            and target_task_id is None
                        ):
                            target_task_id = task.get("id")
                            print(
                                f"  [accepted] task_id={target_task_id}",
                                flush=True,
                            )
                    elif etype == "task_done":
                        tid = rec.get("task_id")
                        if target_task_id and tid == target_task_id:
                            conn = sqlite3.connect(
                                f"file:{DIALOG_DB}?mode=ro", uri=True
                            )
                            try:
                                rows = conn.execute(
                                    """
                                    SELECT ts, task_id, body FROM dialogue
                                    WHERE seq > ? AND chat_id = ?
                                      AND direction = 'out'
                                    ORDER BY seq ASC
                                    """,
                                    (start_seq, args.chat_id),
                                ).fetchall()
                            finally:
                                conn.close()
                            print(f"\n=== {AGENT_DISPLAY_NAME} Reply (task {tid}) ===")
                            for ts, rtid, body in rows:
                                b = json.loads(body) if body else {}
                                print(b.get("text", ""))
                            return 0

    hint_flag = "" if AGENT_NAME == DEFAULT_AGENT_NAME else f"-a {AGENT_NAME} "
    print(f"\nTimed out waiting for {AGENT_DISPLAY_NAME} to finish; check `ouroboros-chat {hint_flag}status`.")
    return 2


def cmd_answer(args: argparse.Namespace) -> int:
    state = get_api_state()
    if "error" in state:
        print(f"{AGENT_DISPLAY_NAME} Web UI unreachable ({STATE_URL}): {state['error']}")
        print(_start_hint())
        return 1

    questions = [
        q
        for q in (state.get("current_questions") or [])
        if q.get("quiz_state") == "open"
    ]
    decision_id = args.decision_id
    selected_q = None
    if decision_id:
        for q in questions:
            if f"quiz:{q.get('task_id')}:{q.get('quiz_id')}" == decision_id:
                selected_q = q
                break
    else:
        if not questions:
            print("No open questions waiting for an answer.")
            return 1
        if len(questions) > 1:
            print(
                "Multiple open questions found; specify --decision-id quiz:<task_id>:<quiz_id>:"
            )
            for q in questions:
                print(
                    f"  - quiz:{q.get('task_id')}:{q.get('quiz_id')} "
                    f"({q.get('project_name') or 'Main Chat'})"
                )
            return 1
        selected_q = questions[0]
        decision_id = f"quiz:{selected_q.get('task_id')}:{selected_q.get('quiz_id')}"

    opt_index = args.index
    if opt_index is None and selected_q is not None:
        opt_index = selected_q.get("recommended_index", 0)

    payload: dict = {
        "request_id": uuid.uuid4().hex,
        "decision_id": decision_id,
    }
    if opt_index is not None:
        payload["option_index"] = opt_index
    if args.comment:
        payload["comment"] = args.comment

    req = urllib.request.Request(
        DECISIONS_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"HTTP {exc.code} answering {decision_id}: {body}")
        return 1

    print(f"Answered {decision_id} (option_index={opt_index}):")
    print(json.dumps(result, indent=2))
    return 0


def search_memory(
    query: str,
    *,
    scope: str = "",
    include_archived: bool = False,
    limit: int = 10,
    timeout: float = 10.0,
) -> tuple[int, dict]:
    """Query the target agent's read-only FTS5 endpoint (GET /api/memory/search)."""
    params: dict[str, str] = {"query": query, "limit": str(limit)}
    if scope:
        params["scope"] = scope
    if include_archived:
        params["include_archived"] = "true"
    url = f"{MEMORY_SEARCH_URL}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return 200, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw) if raw else {"error": str(exc)}
        except json.JSONDecodeError:
            payload = {"error": raw or str(exc)}
        if not isinstance(payload, dict):
            payload = {"error": str(payload)}
        return int(exc.code), payload
    except (urllib.error.URLError, OSError) as exc:
        return 0, {"error": str(exc)}


def cmd_search(args: argparse.Namespace) -> int:
    """Execute ``ouroboros-chat search`` / ``viper-chat search`` against GET /api/memory/search."""
    query = " ".join(args.query).strip()
    if not query:
        print("Query must not be empty.", file=sys.stderr)
        return 2

    status, payload = search_memory(
        query,
        scope=args.scope,
        include_archived=args.include_archived,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0 if status == 200 else 1

    if status == 0:
        print(f"{AGENT_DISPLAY_NAME} Web UI unreachable ({MEMORY_SEARCH_URL}): {payload.get('error', '')}")
        print(_start_hint())
        return 1
    if status == 503 and payload.get("reason_code") == "index_not_built":
        print("Memory index is not built yet (HTTP 503: index_not_built).")
        return 1
    if status != 200:
        print(f"HTTP {status} searching memory: {payload.get('error', payload)}")
        return 1

    scope_label = payload.get("scope") or "all-active"
    archived_suffix = " +archived" if payload.get("include_archived") else ""
    hit_count = payload.get("hit_count", len(payload.get("hits") or []))
    elapsed_ms = payload.get("elapsed_ms", 0)
    print(
        f"Memory search for {payload.get('query', query)!r} "
        f"(scope={scope_label}{archived_suffix}, {hit_count} hit(s), {elapsed_ms} ms):"
    )
    hits = payload.get("hits") or []
    if not hits:
        print("No matching memory entries found.")
        return 0

    for idx, hit in enumerate(hits, start=1):
        badge = hit.get("badge") or hit.get("canonical_address") or hit.get("doc_key") or "(unknown)"
        print(f"\n[{idx}] {badge}")
        if hit.get("title"):
            print(f"    Title: {hit['title']}")
        family = hit.get("family") or "?"
        kind = hit.get("kind") or "?"
        score = float(hit.get("score") or 0.0)
        print(f"    Score: {score:.6f} ({family}/{kind})")
        if hit.get("snippet"):
            norm_snippet = " ".join(str(hit["snippet"]).split())
            print(f"    Snippet: {norm_snippet}")
    return 0


def cmd_agents(args: argparse.Namespace) -> int:
    """List known local and remote Ouroboros agents with optional live probes."""
    rows = []
    for p in list_agents():
        entry = {
            "name": p.name,
            "display_name": p.display_name,
            "url": p.url,
            "brain_branch": p.brain_branch,
            "trunk_branch": p.trunk_branch,
            "container_name": None if p.is_remote else p.container_name,
            "is_remote": p.is_remote,
            "status": "not-probed",
        }
        if not args.no_probe:
            state = get_api_state(p.api_url("/api/state"), timeout=2.0)
            if "error" in state:
                entry["status"] = f"offline ({state['error']})"
            else:
                entry["status"] = (
                    f"online (running={state.get('running_count', 0)}, "
                    f"pending={state.get('pending_count', 0)}, "
                    f"alive={state.get('workers_alive', 0)}/{state.get('workers_total', 0)})"
                )
        rows.append(entry)

    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    for r in rows:
        target = "remote" if r["is_remote"] else f"container={r['container_name']}"
        print(
            f"{r['name']:12s}  {r['display_name']:12s}  {r['url']:28s}  "
            f"branch={r['brain_branch']}->{r['trunk_branch']}  {target}  [{r['status']}]"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-a",
        "--agent",
        default=argparse.SUPPRESS,
        help="Target agent name from ~/.config/ouroboros/agents.json (default: OUROBOROS_AGENT or 'viper')",
    )
    common.add_argument(
        "--url",
        default=argparse.SUPPRESS,
        help="Override agent base HTTP URL (e.g. http://127.0.0.1:8766 or https://agent.example.ts.net)",
    )

    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_agents = sub.add_parser(
        "agents",
        parents=[common],
        help="List registered Ouroboros agents and probe live reachability",
    )
    p_agents.add_argument(
        "--no-probe",
        action="store_true",
        help="Skip HTTP /api/state liveness probes",
    )
    p_agents.add_argument(
        "--json",
        action="store_true",
        help="Print raw JSON agent list",
    )
    p_agents.set_defaults(func=cmd_agents)

    p_status = sub.add_parser(
        "status",
        parents=[common],
        help="Show agent status, active works, open questions, staged repos, and recent chat",
    )
    p_status.add_argument("-m", "--messages", type=int, default=6)
    p_status.add_argument(
        "--chat-id",
        type=int,
        default=None,
        help="Filter messages to a specific chat_id (default: all rooms)",
    )
    p_status.set_defaults(func=cmd_status)

    p_search = sub.add_parser(
        "search",
        parents=[common],
        help="Search agent memory index via read-only GET /api/memory/search",
    )
    p_search.add_argument("query", nargs="+", help="FTS5 search query string")
    p_search.add_argument(
        "--scope",
        default="",
        help="Optional scope filter: global, story, project:<id>, or room:<chat_id>",
    )
    p_search.add_argument(
        "--include-archived",
        action="store_true",
        help="Include closed, superseded, or archived records",
    )
    p_search.add_argument(
        "-n",
        "--limit",
        type=int,
        default=10,
        help="Max hits to return (1..50, default: 10)",
    )
    p_search.add_argument(
        "--json",
        action="store_true",
        help="Print raw JSON response payload",
    )
    p_search.set_defaults(func=cmd_search)

    p_send = sub.add_parser("send", parents=[common], help="Send a chat message to an agent")
    p_send.add_argument("message", help="Message text to send")
    p_send.add_argument("--chat-id", type=int, default=1)
    p_send.add_argument(
        "--wait",
        action="store_true",
        help="Wait for the agent to complete the task and print reply",
    )
    p_send.add_argument("--timeout", type=int, default=360)
    p_send.set_defaults(func=cmd_send)

    p_ans = sub.add_parser(
        "answer",
        parents=[common],
        help="Answer an open agent question card (POST /api/decisions)",
    )
    p_ans.add_argument(
        "-i",
        "--index",
        type=int,
        default=None,
        help="Option index to select (default: question's recommended_index)",
    )
    p_ans.add_argument(
        "-c",
        "--comment",
        type=str,
        default="",
        help="Optional comment / additional instructions to attach verbatim",
    )
    p_ans.add_argument(
        "--decision-id",
        type=str,
        default="",
        help="Explicit decision_id (quiz:<task_id>:<quiz_id>) if multiple are open",
    )
    p_ans.set_defaults(func=cmd_answer)

    args = parser.parse_args(argv)
    if args.cmd != "agents":
        agent_arg = getattr(args, "agent", None)
        url_arg = getattr(args, "url", None)
        apply_agent(resolve_agent(agent_arg, url_override=url_arg))
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
