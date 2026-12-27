"""What reading the MCP configuration gives when the file cannot be read.

Each run fails opening the file or reading it, in every way that can fail. A
file that cannot be read fails whoever asks, and is not taken for one that
names no servers; the next to ask reads it again. Once it was read it is
kept, since a server's place in the list names its tools.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
import yaml
from footfault import Failure, Patch, Result, check, run

from app.mcp import config_service

SERVERS = """\
servers:
  - {name: Docs, url: 'https://docs.example/mcp', auth_type: none}
  - {name: Wiki, url: 'https://wiki.example/mcp', auth_type: none}
"""
FILES = [(SERVERS, ["Docs", "Wiki"]), ("", [])]
IDS = ["two servers", "an empty file"]


def patches() -> list[Patch]:
    return [
        Patch(Path.open, failures=[Failure(PermissionError("denied"))]),
        # The disk fails as the file is read, or it is caught half-written.
        Patch(
            yaml.safe_load,
            failures=[Failure(OSError("I/O error")), Failure(yaml.YAMLError("?"))],
        ),
    ]


@pytest.fixture(params=FILES, ids=IDS)
def names(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """The servers of the file there is, which nobody has read yet."""
    text, names = request.param
    path = tmp_path / "mcp.yml"
    path.write_text(text)
    monkeypatch.setattr(config_service, "CONFIG_FILE_PATH", str(path))
    monkeypatch.setattr(config_service, "mcp_config", None)
    return names


def names_in(config: dict) -> list[str]:
    return [server["name"] for server in config["servers"]]


def the_failure_comes_out(result: Result):
    assert result.raised is result.failures()[0].effect


def test_loading_gives_the_servers_of_the_file_or_fails(names: list[str]):
    runs = run(config_service.load_mcp_config, patches=patches())
    assert names_in(next(runs).return_value) == names
    check(runs, the_failure_comes_out)


def test_the_configuration_is_kept_once_it_was_read(
    names: list[str], monkeypatch: pytest.MonkeyPatch
):
    def just_started() -> None:
        monkeypatch.setattr(config_service, "mcp_config", None)

    runs = run(config_service.get_mcp_config, patches=patches(), reset=[just_started])
    happy = next(runs)
    assert names_in(happy.return_value) == names
    assert config_service.get_mcp_config() is happy.return_value

    def the_next_to_ask_reads_it_again(result: Result):
        assert names_in(config_service.get_mcp_config()) == names

    check(runs, the_failure_comes_out, the_next_to_ask_reads_it_again)


WHOLE = """\
workload_name: desk
agentcore_region: eu-west-1
auth_session_duration_minutes: 30
oauth_callback_url: https://back.example/callback
servers:
  - {name: Docs, url: 'https://docs.example/mcp', auth_type: none}
  - {name: Wiki, url: 'https://wiki.example/mcp', auth_type: bearer, token_env: W}
  - {name: Mail, url: 'https://mail.example/mcp', auth_type: user_federation}
"""


def named(given: object) -> object:
    """The servers given by their names, and anything else as it is."""
    if isinstance(given, list):
        return [server["name"] for server in given]
    return given["name"] if isinstance(given, dict) else given


ASKED: list[tuple[Callable[..., object], list[object], object]] = [
    (config_service.get_no_auth_servers, [], ["Docs"]),
    (config_service.get_bearer_servers, [], ["Wiki"]),
    (config_service.get_oauth_servers, [], ["Mail"]),
    (config_service.get_oauth_server, [0], "Mail"),
    (config_service.get_oauth_server_index, ["Mail"], 0),
    (config_service.get_workload_name, [], "desk"),
    (config_service.get_agentcore_region, [], "eu-west-1"),
    (config_service.get_auth_session_duration_minutes, [], 30),
    (config_service.get_oauth_callback_url, [], "https://back.example/callback"),
]


@pytest.mark.parametrize(("ask", "args", "answer"), ASKED)
def test_what_is_asked_of_the_configuration_is_in_the_file_or_asking_fails(
    ask: Callable[..., object],
    args: list[object],
    answer: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    path = tmp_path / "mcp.yml"
    path.write_text(WHOLE)
    monkeypatch.setattr(config_service, "CONFIG_FILE_PATH", str(path))

    def just_started() -> None:
        monkeypatch.setattr(config_service, "mcp_config", None)

    runs = run(ask, args=args, patches=patches(), reset=[just_started])
    assert named(next(runs).return_value) == answer
    check(runs, the_failure_comes_out)
