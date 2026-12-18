"""Ensure repository root is importable and isolate tests from host ~/.config/ouroboros."""

from __future__ import annotations

import pathlib
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


@pytest.fixture(autouse=True)
def _isolate_ouroboros_config_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    isolated_cfg = tmp_path_factory.mktemp("ouroboros-config")
    monkeypatch.setenv("OUROBOROS_CONFIG_DIR", str(isolated_cfg))
    for var in (
        "OUROBOROS_CONFIG_HOST_DIR",
        "OUROBOROS_AGENTS_FILE",
        "OUROBOROS_DISCORD_CHAT_ID",
        "OUROBOROS_DISCORD_LABEL",
    ):
        monkeypatch.delenv(var, raising=False)
