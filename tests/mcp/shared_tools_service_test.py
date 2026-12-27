"""A bearer server whose token is missing offers nothing, and is told of.

What the servers answer is tested in `mcp_tool_failures_test`.
"""

import asyncio
import logging
from pathlib import Path

import pytest

from app.mcp import config_service, shared_tools_service

CONFIG = """\
servers:
  - name: Wiki
    url: https://wiki.invalid/mcp
    auth_type: bearer
    token_env: WIKI_TOKEN
"""


def test_a_bearer_server_without_its_token_is_skipped_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    path = tmp_path / "mcp.yml"
    path.write_text(CONFIG)
    monkeypatch.setattr(config_service, "CONFIG_FILE_PATH", str(path))
    monkeypatch.setattr(config_service, "mcp_config", None)
    monkeypatch.setattr(shared_tools_service, "_loaded", {})
    monkeypatch.delenv("WIKI_TOKEN", raising=False)

    with caplog.at_level(logging.WARNING):
        asyncio.run(shared_tools_service.load_shared_mcp_tools())

    assert shared_tools_service.get_shared_mcp_tools() == []
    [record] = caplog.records
    assert "Wiki" in record.getMessage()
    assert "token" in record.getMessage()
