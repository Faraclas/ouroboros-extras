"""Unit tests for ``viper-chat search`` client and CLI formatting."""

from __future__ import annotations

import io
import json
import sys
import urllib.error
import urllib.parse

import pytest

from ouroboros_extras import viper_chat


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


def _run_cli(argv: list[str], capsys) -> tuple[int, str, str]:
    old_argv = sys.argv
    sys.argv = ["viper-chat", *argv]
    try:
        rc = viper_chat.main()
    finally:
        sys.argv = old_argv
    cap = capsys.readouterr()
    return rc, cap.out, cap.err


def test_search_memory_encodes_query_params_and_parses_200(monkeypatch) -> None:
    captured: dict[str, object] = {}
    sample = {
        "query": "widget review",
        "scope": "project:widget-review",
        "include_archived": True,
        "limit": 5,
        "hit_count": 1,
        "elapsed_ms": 12,
        "rebuilt": False,
        "hits": [{"doc_key": "closure_brief:widget-review", "badge": "[CLOSED]"}],
    }

    def fake_urlopen(url: str, timeout: float = 0.0):
        captured["url"] = url
        captured["timeout"] = timeout
        return _FakeHTTPResponse(sample)

    monkeypatch.setattr(viper_chat.urllib.request, "urlopen", fake_urlopen)

    status, payload = viper_chat.search_memory(
        "widget review",
        scope="project:widget-review",
        include_archived=True,
        limit=5,
        timeout=7.5,
    )

    assert status == 200
    assert payload == sample
    assert captured["timeout"] == 7.5
    parsed = urllib.parse.urlparse(str(captured["url"]))
    assert parsed.path == "/api/memory/search"
    qs = urllib.parse.parse_qs(parsed.query)
    assert qs == {
        "query": ["widget review"],
        "scope": ["project:widget-review"],
        "include_archived": ["true"],
        "limit": ["5"],
    }


def test_search_memory_omits_optional_defaults(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_urlopen(url: str, timeout: float = 0.0):
        captured["url"] = url
        return _FakeHTTPResponse({"query": "copilot", "hits": []})

    monkeypatch.setattr(viper_chat.urllib.request, "urlopen", fake_urlopen)
    status, _ = viper_chat.search_memory("copilot")

    assert status == 200
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(str(captured["url"])).query)
    assert qs == {"query": ["copilot"], "limit": ["10"]}


def test_cmd_search_human_output(monkeypatch, capsys) -> None:
    sample = {
        "query": "copilot",
        "scope": "",
        "include_archived": False,
        "limit": 3,
        "hit_count": 1,
        "elapsed_ms": 18,
        "rebuilt": False,
        "hits": [
            {
                "doc_key": "knowledge:global:copilot-credits",
                "family": "knowledge",
                "kind": "knowledge_note",
                "status": "ACTIVE",
                "scope": "global",
                "date_ymd": "2026-11-04",
                "canonical_address": "knowledge_read(topic='copilot-credits', scope='global')",
                "badge": "[ACTIVE | 2026-11-04 | global | knowledge_read(topic='copilot-credits', scope='global')]",
                "title": "Copilot account credit visibility",
                "snippet": "line one\n  line   two",
                "score": 9.39915,
            }
        ],
    }
    monkeypatch.setattr(
        viper_chat,
        "search_memory",
        lambda *a, **kw: (200, sample),
    )

    rc, out, err = _run_cli(["search", "copilot", "-n", "3"], capsys)
    assert rc == 0
    assert err == ""
    assert "scope=all-active" in out
    assert "1 hit(s)" in out
    assert "[1] [ACTIVE | 2026-11-04 | global | knowledge_read(topic='copilot-credits', scope='global')]" in out
    assert "Title: Copilot account credit visibility" in out
    assert "Score: 9.399150 (knowledge/knowledge_note)" in out
    assert "Snippet: line one line two" in out


def test_cmd_search_empty_hits(monkeypatch, capsys) -> None:
    sample = {
        "query": "nonexistent",
        "scope": "global",
        "include_archived": True,
        "limit": 10,
        "hit_count": 0,
        "elapsed_ms": 4,
        "rebuilt": False,
        "hits": [],
    }
    monkeypatch.setattr(viper_chat, "search_memory", lambda *a, **kw: (200, sample))

    rc, out, _ = _run_cli(["search", "nonexistent", "--scope", "global", "--include-archived"], capsys)
    assert rc == 0
    assert "scope=global +archived" in out
    assert "No matching memory entries found." in out


def test_cmd_search_json_output_success_and_error(monkeypatch, capsys) -> None:
    ok_payload = {"query": "widget", "hit_count": 0, "hits": []}
    monkeypatch.setattr(viper_chat, "search_memory", lambda *a, **kw: (200, ok_payload))
    rc, out, _ = _run_cli(["search", "widget", "--json"], capsys)
    assert rc == 0
    assert json.loads(out) == ok_payload

    err_payload = {"error": "invalid scope 'all'"}
    monkeypatch.setattr(viper_chat, "search_memory", lambda *a, **kw: (400, err_payload))
    rc2, out2, _ = _run_cli(["search", "widget", "--scope", "all", "--json"], capsys)
    assert rc2 == 1
    assert json.loads(out2) == err_payload


@pytest.mark.parametrize(
    ("code", "body_obj", "expected_substr"),
    [
        (400, {"error": "invalid scope 'all'"}, "HTTP 400 searching memory: invalid scope 'all'"),
        (
            503,
            {"error": "Memory index is not built yet.", "reason_code": "index_not_built"},
            "Memory index is not built yet (HTTP 503: index_not_built).",
        ),
        (503, {"error": "Memory index unavailable"}, "HTTP 503 searching memory: Memory index unavailable"),
    ],
)
def test_search_memory_http_errors_and_cli_exit_1(
    monkeypatch, capsys, code: int, body_obj: dict, expected_substr: str
) -> None:
    def fake_urlopen(url: str, timeout: float = 0.0):
        raise urllib.error.HTTPError(
            url,
            code,
            "Error",
            hdrs=None,
            fp=io.BytesIO(json.dumps(body_obj).encode("utf-8")),
        )

    monkeypatch.setattr(viper_chat.urllib.request, "urlopen", fake_urlopen)
    rc, out, _ = _run_cli(["search", "copilot"], capsys)
    assert rc == 1
    assert expected_substr in out


def test_search_memory_url_error_unreachable(monkeypatch, capsys) -> None:
    def fake_urlopen(url: str, timeout: float = 0.0):
        raise urllib.error.URLError("Connection refused")

    monkeypatch.setattr(viper_chat.urllib.request, "urlopen", fake_urlopen)
    rc, out, _ = _run_cli(["search", "copilot"], capsys)
    assert rc == 1
    assert "Viper Web UI unreachable" in out
    assert "ouroboros-home up" in out


def test_cmd_search_rejects_blank_query(capsys) -> None:
    rc, out, err = _run_cli(["search", "   "], capsys)
    assert rc == 2
    assert out == ""
    assert "Query must not be empty." in err
