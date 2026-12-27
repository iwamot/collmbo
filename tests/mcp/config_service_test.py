"""The MCP servers are read from the configuration file, if there is one."""

from pathlib import Path

import pytest

from app.mcp import config_service


@pytest.mark.parametrize(
    ("text", "names"),
    [
        (
            (
                "servers:\n"
                "  - {name: Docs, url: 'https://docs.example/mcp', auth_type: none}\n"
                "  - {name: Wiki, url: 'https://wiki.example/mcp', auth_type: none}\n"
            ),
            ["Docs", "Wiki"],
        ),
        ("", []),
        (None, []),
    ],
)
def test_the_servers_are_those_of_the_file(
    text: str | None, names: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = tmp_path / "mcp.yml"
    if text is not None:
        path.write_text(text)
    monkeypatch.setattr(config_service, "CONFIG_FILE_PATH", str(path))
    monkeypatch.setattr(config_service, "mcp_config", None)

    assert [s["name"] for s in config_service.get_no_auth_servers()] == names
    # Read once: a server's place in the list names its tools.
    path.unlink(missing_ok=True)
    assert [s["name"] for s in config_service.get_no_auth_servers()] == names
