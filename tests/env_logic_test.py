import logging
import re
from dataclasses import replace
from itertools import combinations, product

import pytest

from app.env_logic import (
    DEFAULT_REDACT_PATTERNS,
    DEFAULT_SYSTEM_PROMPT_TEMPLATE,
    DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION,
    Env,
    _get_bool,
    _get_float,
    _get_log_level,
    _get_names,
    _get_pattern,
    _get_positive_float,
    _get_positive_int,
    _get_queue_url,
    _get_str,
    _refuse_renamed_settings,
    load_env,
    require_env,
)

QUEUE_URL = "https://sqs.ap-northeast-1.amazonaws.com/123456789012/collmbo.fifo"
DEFAULTS = Env(
    system_prompt_template=DEFAULT_SYSTEM_PROMPT_TEMPLATE,
    llm_model="gpt-5.5",
    llm_timeout_seconds=30.0,
    llm_temperature=None,
    llm_max_tokens=8000,
    llm_reasoning_effort=None,
    llm_callback_module_name=None,
    llm_drop_params=(),
    log_level="INFO",
    deps_log_level="INFO",
    slack_stream_buffer_size=256,
    file_input_modalities=(),
    tools_module_name=None,
    vector_store_ids=None,
    vector_store_provider=None,
    vector_store_tool_description=DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION,
    prompt_caching_enabled=False,
    prompt_caching_ttl=None,
    redaction_enabled=False,
    redact_patterns=DEFAULT_REDACT_PATTERNS,
    sqs_queue_url=None,
    file_bucket=None,
    paused_run_bucket=None,
)

TEXT: list[tuple[str, object]] = [("a", "a"), (" 日本 {x} ", " 日本 {x} ")]
BOOLS: list[tuple[str, object]] = [
    ("true", True),
    ("True", True),
    ("TRUE", True),
    ("false", False),
    ("False", False),
    ("FALSE", False),
]
COUNTS: list[tuple[str, object]] = [("1", 1), ("16", 16), ("100000", 100000)]
LEVELS: list[tuple[str, object]] = [("DEBUG", "DEBUG"), ("WARNING", "WARNING")]
NOT_BOOLS = [(text, "must be 'true' or 'false'") for text in ("yes", "1", "tru", " ")]
NOT_COUNTS = [
    ("lots", "must be an integer"),
    ("1.5", "must be an integer"),
    ("0", "must be at least 1"),
    ("-1", "must be at least 1"),
]
NOT_LEVELS = [(text, "must be a logging level name") for text in ("debug", "VERBOSE")]

# Each setting: the field it fills, the values it takes with what they read
# as, and the values it cannot take with what is said of them.
SETTINGS: dict[str, tuple[str, list[tuple[str, object]], list[tuple[str, str]]]] = {
    "SYSTEM_PROMPT_TEMPLATE": ("system_prompt_template", TEXT, []),
    "LLM_MODEL": ("llm_model", TEXT, []),
    "LLM_TIMEOUT_SECONDS": (
        "llm_timeout_seconds",
        [("2.5", 2.5), ("90", 90.0)],
        [
            ("soon", "must be a number"),
            ("0", "must be greater than 0"),
            ("-3", "must be greater than 0"),
            ("nan", "must be greater than 0"),
        ],
    ),
    "LLM_TEMPERATURE": (
        "llm_temperature",
        [("0", 0.0), ("0.7", 0.7)],
        [("warm", "must be a number")],
    ),
    "LLM_MAX_TOKENS": ("llm_max_tokens", COUNTS, NOT_COUNTS),
    "LLM_REASONING_EFFORT": ("llm_reasoning_effort", TEXT, []),
    "LLM_CALLBACK_MODULE_NAME": ("llm_callback_module_name", TEXT, []),
    "LLM_DROP_PARAMS": (
        "llm_drop_params",
        [("top_p", ("top_p",)), ("user, top_p", ("user", "top_p"))],
        [],
    ),
    "LOG_LEVEL": ("log_level", LEVELS, NOT_LEVELS),
    "DEPS_LOG_LEVEL": ("deps_log_level", LEVELS, NOT_LEVELS),
    "SLACK_STREAM_BUFFER_SIZE": ("slack_stream_buffer_size", COUNTS, NOT_COUNTS),
    "FILE_INPUT_MODALITIES": (
        "file_input_modalities",
        [("image", ("image",)), ("image,document", ("image", "document"))],
        [("audio", "contains")],
    ),
    "TOOLS_MODULE_NAME": ("tools_module_name", TEXT, []),
    "VECTOR_STORE_IDS": ("vector_store_ids", TEXT, []),
    "VECTOR_STORE_PROVIDER": ("vector_store_provider", TEXT, []),
    "VECTOR_STORE_TOOL_DESCRIPTION": ("vector_store_tool_description", TEXT, []),
    "PROMPT_CACHING_ENABLED": ("prompt_caching_enabled", BOOLS, NOT_BOOLS),
    "PROMPT_CACHING_TTL": ("prompt_caching_ttl", TEXT, []),
    "REDACTION_ENABLED": ("redaction_enabled", BOOLS, NOT_BOOLS),
    "SQS_QUEUE_URL": (
        "sqs_queue_url",
        [(QUEUE_URL, QUEUE_URL)],
        [
            ("<queue-url>", ""),
            ("collmbo.fifo", ""),
            ("arn:aws:sqs:ap-northeast-1:123456789012:collmbo.fifo", ""),
        ],
    ),
    "FILE_BUCKET": ("file_bucket", TEXT, []),
    "PAUSED_RUN_BUCKET": ("paused_run_bucket", TEXT, []),
    **{
        name: (
            "redact_patterns",
            [(r"secret-\d+", DEFAULT_REDACT_PATTERNS | {name: r"secret-\d+"})],
            [("(", "is not a valid regular expression")],
        )
        for name in DEFAULT_REDACT_PATTERNS
    },
}


def test_a_setting_fills_its_own_field_and_the_others_keep_their_defaults():
    # An empty value counts as unset.
    assert load_env({}) == DEFAULTS
    assert load_env(dict.fromkeys(SETTINGS, "")) == DEFAULTS
    for one, other in combinations(SETTINGS, 2):
        (field, values, _), (other_field, other_values, _) = (
            SETTINGS[one],
            SETTINGS[other],
        )
        if field == other_field:
            continue
        for (text, value), (other_text, other_value) in product(values, other_values):
            environ = {"PATH": "/bin", one: text, other: other_text}
            expected = replace(DEFAULTS, **{field: value, other_field: other_value})
            assert load_env(environ) == expected, environ


def test_a_value_a_setting_cannot_take_stops_the_start_naming_the_setting():
    for name, (_, _, refused) in SETTINGS.items():
        for (text, said), other in product(refused, SETTINGS):
            environ = {name: text}
            if other != name:
                environ[other] = SETTINGS[other][1][0][0]
            with pytest.raises(ValueError, match=f"^{name}.*{re.escape(said)}"):
                load_env(environ)


def test_a_setting_under_its_old_name_stops_the_start_naming_the_new_one():
    renamed = {
        "LITELLM_CALLBACK_MODULE_NAME": "LLM_CALLBACK_MODULE_NAME",
        "LITELLM_DROP_PARAMS": "LLM_DROP_PARAMS",
    }
    # "true" is LiteLLM's own reading of its LITELLM_DROP_PARAMS.
    for (old, new), text, given in product(
        renamed.items(), ["examples.x", "top_p", "true"], [{}, {"LLM_MODEL": "m"}]
    ):
        assert load_env({**given, old: ""}) == load_env(given)
        for both in ({}, {new: text}):
            with pytest.raises(ValueError, match=f"{old} is now {new}"):
                load_env({**given, **both, old: text})


def test_a_required_variable_is_given_or_named_as_missing():
    names = ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"]
    for name, value, other in product(names, [None, "", "xoxb-test", " "], names):
        environ = {other: "other"}
        environ.pop(name, None)
        if value is not None:
            environ[name] = value
        if value:
            assert require_env(environ, name) == value
        else:
            with pytest.raises(ValueError, match=f"{name} must be set"):
                require_env(environ, name)


# --- reading one value --------------------------------------------------------------

NAMES = ("ONE", "OTHER_SETTING")


def _unset(name: str) -> list[dict[str, str]]:
    """The environments in which a setting has no value."""
    return [{}, {name: ""}, {"UNRELATED": "7"}]


def test_only_a_setting_with_a_value_under_its_old_name_is_refused():
    old_names = ("LITELLM_CALLBACK_MODULE_NAME", "LITELLM_DROP_PARAMS")
    _refuse_renamed_settings({})
    _refuse_renamed_settings(dict.fromkeys(SETTINGS, "x"))
    _refuse_renamed_settings(dict.fromkeys(old_names, ""))
    for old in old_names:
        new = old.replace("LITELLM_", "LLM_")
        assert new in SETTINGS
        with pytest.raises(ValueError, match=f"^{old} is now {new}"):
            _refuse_renamed_settings({old: "x"})


def test_names_are_read_in_order_whatever_space_and_empty_ones_are_between():
    pieces = ["", " ", "top_p", "tools[*].strict", "a b"]
    for name, before, after in product(NAMES, ("", " ", "\n"), ("", "  ")):
        for environ in _unset(name):
            assert _get_names(environ, name) == ()
        for given in product(pieces, repeat=3):
            text = ",".join(before + piece + after for piece in given)
            expected = tuple(piece for piece in given if piece.strip())
            assert _get_names({name: text}, name) == expected, text


def test_text_is_read_as_it_is_and_the_default_stands_in_for_none():
    for name, default in product(NAMES, ("", "gpt")):
        for text in ("a", " ", " 日本 ", "false", "0"):
            assert _get_str({name: text}, name, default) == text
        for environ in _unset(name):
            assert _get_str(environ, name, default) == default


def test_a_queue_url_is_read_as_it_is_or_refused():
    for name in NAMES:
        assert _get_queue_url({name: QUEUE_URL}, name) == QUEUE_URL
        for environ in _unset(name):
            assert _get_queue_url(environ, name) is None
        for text in ("<queue-url>", "collmbo.fifo", "https://example.com/q"):
            with pytest.raises(ValueError, match=f"^{name}: "):
                _get_queue_url({name: text}, name)


def test_a_count_is_a_whole_number_from_one_up():
    for name, default in product(NAMES, (1, 256)):
        for number in (1, 2, 10**20):
            assert _get_positive_int({name: str(number)}, name, default) == number
        for environ in _unset(name):
            assert _get_positive_int(environ, name, default) == default
        for text in ("0", "-1", "-100", "1.5", "1e3", "lots", " "):
            with pytest.raises(ValueError, match=f"^{name} must be "):
                _get_positive_int({name: text}, name, default)


def test_a_number_is_read_as_written():
    for name in NAMES:
        for number in (-1.5, 0.0, 0.7, 2.0, 1e-9):
            assert _get_float({name: repr(number)}, name) == number
        for environ in _unset(name):
            assert _get_float(environ, name) is None
        for text in ("warm", "1,5", "0x1", " "):
            with pytest.raises(ValueError, match=f"^{name} must be a number"):
                _get_float({name: text}, name)


def test_a_duration_is_a_number_above_zero():
    for name, default in product(NAMES, (0.5, 30.0)):
        for number in (1e-9, 0.5, 90.0):
            assert _get_positive_float({name: repr(number)}, name, default) == number
        for environ in _unset(name):
            assert _get_positive_float(environ, name, default) == default
        for text in ("0", "-0.0", "-1e-9", "nan", "-inf", "soon"):
            with pytest.raises(ValueError, match=f"^{name} must be "):
                _get_positive_float({name: text}, name, default)


def test_a_switch_is_on_or_off_in_any_case():
    for name, default in product(NAMES, (True, False)):
        for value, written in product((True, False), (str.lower, str.upper, str.title)):
            assert _get_bool({name: written(str(value))}, name, default) is value
        for environ in _unset(name):
            assert _get_bool(environ, name, default) is default
        for text in ("yes", "1", "0", "on", "true ", " "):
            with pytest.raises(ValueError, match=f"^{name} must be 'true' or 'false'"):
                _get_bool({name: text}, name, default)


def test_a_log_level_is_one_logging_takes():
    for name in NAMES:
        for level in logging.getLevelNamesMapping():
            assert _get_log_level({name: level}, name) == level
        for environ in _unset(name):
            assert _get_log_level(environ, name) == "INFO"
        for text in ("debug", "VERBOSE", "10", " INFO"):
            with pytest.raises(ValueError, match=f"^{name} must be a logging level"):
                _get_log_level({name: text}, name)


def test_a_pattern_is_read_as_written_when_it_compiles():
    for name, default in product(NAMES, DEFAULT_REDACT_PATTERNS.values()):
        for pattern in (r"\d+", "日本", "(?i)secret", " "):
            assert _get_pattern({name: pattern}, name, default) == pattern
        for environ in _unset(name):
            assert _get_pattern(environ, name, default) == default
        for text in ("(", "[a", "*", "(?P<x"):
            with pytest.raises(ValueError, match=f"^{name} is not a valid regular"):
                _get_pattern({name: text}, name, default)
