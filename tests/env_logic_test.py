import re
from dataclasses import replace

import pytest

from app.env_logic import (
    DEFAULT_REDACT_PATTERNS,
    DEFAULT_SYSTEM_PROMPT_TEMPLATE,
    DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION,
    Env,
    _all_mistakes,
    _count,
    _log_level,
    _names,
    _number,
    _pattern,
    _positive_number,
    _queue_url,
    _renamed_settings,
    _switch,
    load_env,
    require_env,
)

QUEUE_URL = "https://sqs.ap-northeast-1.amazonaws.com/123456789012/collmbo.fifo"
XOXB = "xoxb-1"
LOG_LEVELS = ("DEBUG", "INFO", "WARNING")
PATTERNS = {
    "REDACT_EMAIL_PATTERN": re.compile(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
    ),
    "REDACT_PHONE_PATTERN": re.compile(r"(?<!\d)\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b"),
    "REDACT_CREDIT_CARD_PATTERN": re.compile(
        r"\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b"
    ),
    "REDACT_SSN_PATTERN": re.compile(r"\b\d{3}[- ]?\d{2}[- ]?\d{4}\b"),
    "REDACT_USER_DEFINED_PATTERN": re.compile(r"(?!)"),
}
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
    redact_patterns=PATTERNS,
    sqs_queue_url=None,
    file_bucket=None,
    paused_run_bucket=None,
)


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, DEFAULTS),
        ({"PATH": "/bin"}, DEFAULTS),
        # An empty value counts as unset.
        (
            {
                "SYSTEM_PROMPT_TEMPLATE": "",
                "LLM_MODEL": "",
                "LLM_TIMEOUT_SECONDS": "",
                "LLM_TEMPERATURE": "",
                "LLM_MAX_TOKENS": "",
                "LLM_REASONING_EFFORT": "",
                "LLM_CALLBACK_MODULE_NAME": "",
                "LLM_DROP_PARAMS": "",
                "LOG_LEVEL": "",
                "DEPS_LOG_LEVEL": "",
                "SLACK_STREAM_BUFFER_SIZE": "",
                "FILE_INPUT_MODALITIES": "",
                "TOOLS_MODULE_NAME": "",
                "VECTOR_STORE_IDS": "",
                "VECTOR_STORE_PROVIDER": "",
                "VECTOR_STORE_TOOL_DESCRIPTION": "",
                "PROMPT_CACHING_ENABLED": "",
                "PROMPT_CACHING_TTL": "",
                "REDACTION_ENABLED": "",
                "REDACT_EMAIL_PATTERN": "",
                "REDACT_PHONE_PATTERN": "",
                "REDACT_CREDIT_CARD_PATTERN": "",
                "REDACT_SSN_PATTERN": "",
                "REDACT_USER_DEFINED_PATTERN": "",
                "SQS_QUEUE_URL": "",
                "FILE_BUCKET": "",
                "PAUSED_RUN_BUCKET": "",
                "LITELLM_CALLBACK_MODULE_NAME": "",
                "LITELLM_DROP_PARAMS": "",
            },
            DEFAULTS,
        ),
        # Each setting fills its own field.
        (
            {
                "SYSTEM_PROMPT_TEMPLATE": " 日本 {x} ",
                "LLM_MODEL": "a-model",
                "LLM_TIMEOUT_SECONDS": "2.5",
                "LLM_TEMPERATURE": "0.7",
                "LLM_MAX_TOKENS": "16",
                "LLM_REASONING_EFFORT": "low",
                "LLM_CALLBACK_MODULE_NAME": "examples.callback",
                "LLM_DROP_PARAMS": "user, top_p",
                "LOG_LEVEL": "DEBUG",
                "DEPS_LOG_LEVEL": "WARNING",
                "SLACK_STREAM_BUFFER_SIZE": "1",
                "FILE_INPUT_MODALITIES": "image,document",
                "TOOLS_MODULE_NAME": "examples.tools",
                "VECTOR_STORE_IDS": "kb-1,kb-2",
                "VECTOR_STORE_PROVIDER": "bedrock",
                "VECTOR_STORE_TOOL_DESCRIPTION": "Search it.",
                "PROMPT_CACHING_ENABLED": "true",
                "PROMPT_CACHING_TTL": "1h",
                "REDACTION_ENABLED": "TRUE",
                "REDACT_EMAIL_PATTERN": "email",
                "REDACT_PHONE_PATTERN": "phone",
                "REDACT_CREDIT_CARD_PATTERN": "card",
                "REDACT_SSN_PATTERN": "ssn",
                "REDACT_USER_DEFINED_PATTERN": r"secret-\d+",
                "SQS_QUEUE_URL": QUEUE_URL,
                "FILE_BUCKET": "files",
                "PAUSED_RUN_BUCKET": "paused",
            },
            Env(
                system_prompt_template=" 日本 {x} ",
                llm_model="a-model",
                llm_timeout_seconds=2.5,
                llm_temperature=0.7,
                llm_max_tokens=16,
                llm_reasoning_effort="low",
                llm_callback_module_name="examples.callback",
                llm_drop_params=("user", "top_p"),
                log_level="DEBUG",
                deps_log_level="WARNING",
                slack_stream_buffer_size=1,
                file_input_modalities=("image", "document"),
                tools_module_name="examples.tools",
                vector_store_ids="kb-1,kb-2",
                vector_store_provider="bedrock",
                vector_store_tool_description="Search it.",
                prompt_caching_enabled=True,
                prompt_caching_ttl="1h",
                redaction_enabled=True,
                redact_patterns={
                    "REDACT_EMAIL_PATTERN": re.compile("email"),
                    "REDACT_PHONE_PATTERN": re.compile("phone"),
                    "REDACT_CREDIT_CARD_PATTERN": re.compile("card"),
                    "REDACT_SSN_PATTERN": re.compile("ssn"),
                    "REDACT_USER_DEFINED_PATTERN": re.compile(r"secret-\d+"),
                },
                sqs_queue_url=QUEUE_URL,
                file_bucket="files",
                paused_run_bucket="paused",
            ),
        ),
        # One of a pair leaves the other at its default.
        ({"LOG_LEVEL": "DEBUG"}, replace(DEFAULTS, log_level="DEBUG")),
        ({"DEPS_LOG_LEVEL": "DEBUG"}, replace(DEFAULTS, deps_log_level="DEBUG")),
        (
            {"PROMPT_CACHING_ENABLED": "true"},
            replace(DEFAULTS, prompt_caching_enabled=True),
        ),
        ({"REDACTION_ENABLED": "true"}, replace(DEFAULTS, redaction_enabled=True)),
        (
            {"REDACT_SSN_PATTERN": "ssn"},
            replace(
                DEFAULTS,
                redact_patterns={**PATTERNS, "REDACT_SSN_PATTERN": re.compile("ssn")},
            ),
        ),
        # Off and zero are values of their own.
        ({"REDACTION_ENABLED": "false"}, DEFAULTS),
        ({"LLM_TEMPERATURE": "0"}, replace(DEFAULTS, llm_temperature=0.0)),
    ],
)
def test_load_env(environ: dict[str, str], expected: Env):
    assert load_env(environ, log_levels=LOG_LEVELS) == expected


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        (
            {"LLM_TIMEOUT_SECONDS": "soon"},
            "LLM_TIMEOUT_SECONDS: must be a number, got 'soon'",
        ),
        (
            {"LLM_TEMPERATURE": "warm"},
            "LLM_TEMPERATURE: must be a number, got 'warm'",
        ),
        (
            {"LLM_MAX_TOKENS": "0"},
            "LLM_MAX_TOKENS: must be at least 1, got 0",
        ),
        (
            {"LOG_LEVEL": "debug"},
            "LOG_LEVEL: must be a logging level name, got 'debug'",
        ),
        (
            {"DEPS_LOG_LEVEL": "VERBOSE"},
            "DEPS_LOG_LEVEL: must be a logging level name, got 'VERBOSE'",
        ),
        (
            {"SLACK_STREAM_BUFFER_SIZE": "lots"},
            "SLACK_STREAM_BUFFER_SIZE: must be an integer, got 'lots'",
        ),
        (
            {"FILE_INPUT_MODALITIES": "image,audio"},
            (
                "FILE_INPUT_MODALITIES: FILE_INPUT_MODALITIES contains an unsupported "
                "modality 'audio' (supported: image, document, video)"
            ),
        ),
        (
            {"PROMPT_CACHING_ENABLED": "yes"},
            "PROMPT_CACHING_ENABLED: must be 'true' or 'false', got 'yes'",
        ),
        (
            {"REDACTION_ENABLED": "1"},
            "REDACTION_ENABLED: must be 'true' or 'false', got '1'",
        ),
        (
            {"SQS_QUEUE_URL": "collmbo.fifo"},
            (
                "SQS_QUEUE_URL: not an SQS queue URL "
                "(https://sqs.<region>.amazonaws.com/...): 'collmbo.fifo'"
            ),
        ),
        (
            {"REDACT_EMAIL_PATTERN": "*"},
            (
                "REDACT_EMAIL_PATTERN: is not a valid regular expression: "
                "nothing to repeat at position 0"
            ),
        ),
        (
            {"REDACT_USER_DEFINED_PATTERN": "*"},
            (
                "REDACT_USER_DEFINED_PATTERN: is not a valid regular expression: "
                "nothing to repeat at position 0"
            ),
        ),
        # A setting it can take hides no other.
        (
            {"LLM_MODEL": "m", "LLM_MAX_TOKENS": "-1", "LOG_LEVEL": "DEBUG"},
            "LLM_MAX_TOKENS: must be at least 1, got -1",
        ),
        # Each mistake has a line of its own.
        (
            {"LOG_LEVEL": "debug", "LLM_TEMPERATURE": "warm"},
            (
                "LLM_TEMPERATURE: must be a number, got 'warm'\n"
                "LOG_LEVEL: must be a logging level name, got 'debug'"
            ),
        ),
        # Under its old name a setting would quietly do nothing. "true" is
        # LiteLLM's own reading of LITELLM_DROP_PARAMS.
        (
            {"LITELLM_CALLBACK_MODULE_NAME": "examples.x"},
            (
                "LITELLM_CALLBACK_MODULE_NAME is now LLM_CALLBACK_MODULE_NAME: "
                "set LLM_CALLBACK_MODULE_NAME instead"
            ),
        ),
        (
            {"LITELLM_DROP_PARAMS": "true", "LLM_DROP_PARAMS": "top_p"},
            "LITELLM_DROP_PARAMS is now LLM_DROP_PARAMS: set LLM_DROP_PARAMS instead",
        ),
        (
            {"LITELLM_DROP_PARAMS": "top_p", "LLM_MAX_TOKENS": "0"},
            (
                "LITELLM_DROP_PARAMS is now LLM_DROP_PARAMS: set LLM_DROP_PARAMS instead\n"
                "LLM_MAX_TOKENS: must be at least 1, got 0"
            ),
        ),
    ],
)
def test_load_env_of_what_a_setting_cannot_take(environ: dict[str, str], expected: str):
    refused = load_env(environ, log_levels=LOG_LEVELS)

    assert isinstance(refused, ValueError)
    assert str(refused) == expected


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        (
            "REDACT_EMAIL_PATTERN",
            "write to first.last@example.com today",
            "write to [X] today",
        ),
        ("REDACT_EMAIL_PATTERN", "a_b%c+d-Z9@mail.example.co.jp", "[X]"),
        # The last character before the @.
        ("REDACT_EMAIL_PATTERN", "first-@example.com", "[X]"),
        ("REDACT_EMAIL_PATTERN", "first.@example.com", "[X]"),
        (
            "REDACT_EMAIL_PATTERN",
            "[a@example.com](mailto:a@example.com)",
            "[[X]](mailto:[X])",
        ),
        ("REDACT_EMAIL_PATTERN", "日本 <a@example.com>", "日本 <[X]>"),
        ("REDACT_PHONE_PATTERN", "call 5551234567 now", "call [X] now"),
        ("REDACT_PHONE_PATTERN", "call 555-123-4567 now", "call [X] now"),
        ("REDACT_PHONE_PATTERN", "call 555.123.4567 now", "call [X] now"),
        ("REDACT_PHONE_PATTERN", "call 555 123 4567 now", "call [X] now"),
        ("REDACT_PHONE_PATTERN", "call (555) 123-4567 now", "call [X] now"),
        ("REDACT_PHONE_PATTERN", "call (555)1234567 now", "call [X] now"),
        # A longer run of digits is no phone number.
        ("REDACT_PHONE_PATTERN", "id 1555-123-4567", "id 1555-123-4567"),
        ("REDACT_PHONE_PATTERN", "id 555-123-45671", "id 555-123-45671"),
        ("REDACT_PHONE_PATTERN", "id 555-123-4567x", "id 555-123-4567x"),
        (
            "REDACT_PHONE_PATTERN",
            "https://example.slack.com/archives/C1/p1764392000123456",
            "https://example.slack.com/archives/C1/p1764392000123456",
        ),
    ],
)
def test_default_redact_patterns(name: str, text: str, expected: str):
    assert re.sub(DEFAULT_REDACT_PATTERNS[name], "[X]", text) == expected


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, []),
        ({"LLM_CALLBACK_MODULE_NAME": "x", "LLM_DROP_PARAMS": "x"}, []),
        ({"LITELLM_CALLBACK_MODULE_NAME": "", "LITELLM_DROP_PARAMS": ""}, []),
        (
            {"LITELLM_CALLBACK_MODULE_NAME": "x"},
            [
                (
                    "LITELLM_CALLBACK_MODULE_NAME is now LLM_CALLBACK_MODULE_NAME: "
                    "set LLM_CALLBACK_MODULE_NAME instead"
                )
            ],
        ),
        (
            {"LITELLM_CALLBACK_MODULE_NAME": "", "LITELLM_DROP_PARAMS": "x"},
            ["LITELLM_DROP_PARAMS is now LLM_DROP_PARAMS: set LLM_DROP_PARAMS instead"],
        ),
        (
            {"LITELLM_DROP_PARAMS": "x", "LITELLM_CALLBACK_MODULE_NAME": "x"},
            [
                (
                    "LITELLM_CALLBACK_MODULE_NAME is now LLM_CALLBACK_MODULE_NAME: "
                    "set LLM_CALLBACK_MODULE_NAME instead"
                ),
                (
                    "LITELLM_DROP_PARAMS is now LLM_DROP_PARAMS: "
                    "set LLM_DROP_PARAMS instead"
                ),
            ],
        ),
    ],
)
def test_renamed_settings(environ: dict[str, str], expected: list[str]):
    assert _renamed_settings(environ) == expected


@pytest.mark.parametrize(
    ("renamed", "settings", "expected"),
    [
        ([], {"A": ValueError("is odd")}, "A: is odd"),
        (["X is now Y"], {"A": 1, "B": None}, "X is now Y"),
        (
            ["X is now Y"],
            {"A": 1, "B": ValueError("is odd"), "C": None, "D": ValueError("is so")},
            "X is now Y\nB: is odd\nD: is so",
        ),
    ],
)
def test_all_mistakes(renamed: list[str], settings: dict[str, object], expected: str):
    assert str(_all_mistakes(renamed, settings)) == expected


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"SLACK_BOT_TOKEN": XOXB}, XOXB),
        ({"SLACK_BOT_TOKEN": " "}, " "),
    ],
)
def test_require_env(environ: dict[str, str], expected: str):
    assert require_env(environ, "SLACK_BOT_TOKEN") == expected


@pytest.mark.parametrize(
    ("environ", "name", "expected"),
    [
        ({}, "SLACK_BOT_TOKEN", "SLACK_BOT_TOKEN must be set"),
        ({"SLACK_BOT_TOKEN": ""}, "SLACK_BOT_TOKEN", "SLACK_BOT_TOKEN must be set"),
        ({"SLACK_BOT_TOKEN": XOXB}, "SLACK_APP_TOKEN", "SLACK_APP_TOKEN must be set"),
    ],
)
def test_require_env_of_what_is_missing(
    environ: dict[str, str], name: str, expected: str
):
    refused = require_env(environ, name)

    assert isinstance(refused, ValueError)
    assert str(refused) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ()),
        ("", ()),
        (" , ,", ()),
        ("top_p", ("top_p",)),
        ("tools[*].strict,top_p", ("tools[*].strict", "top_p")),
        (" user ,\ntop_p  ,, a b", ("user", "top_p", "a b")),
        ("top_p,top_p", ("top_p", "top_p")),
    ],
)
def test_names(value: str | None, expected: tuple[str, ...]):
    assert _names(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"), [(None, None), ("", None), (QUEUE_URL, QUEUE_URL)]
)
def test_queue_url(value: str | None, expected: str | None):
    assert _queue_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "<queue-url>",
        "collmbo.fifo",
        "arn:aws:sqs:ap-northeast-1:123456789012:collmbo.fifo",
        "https://example.com/q",
        " ",
    ],
)
def test_queue_url_of_no_queue(value: str):
    refused = _queue_url(value)

    assert isinstance(refused, ValueError)
    assert str(refused).startswith("not an SQS queue URL")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 256),
        ("", 256),
        ("1", 1),
        ("2", 2),
        ("100000000000000000000", 100000000000000000000),
    ],
)
def test_count(value: str | None, expected: int):
    assert _count(value, 256) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", "must be at least 1, got 0"),
        ("-1", "must be at least 1, got -1"),
        ("1.5", "must be an integer, got '1.5'"),
        ("1e3", "must be an integer, got '1e3'"),
        ("lots", "must be an integer, got 'lots'"),
        (" ", "must be an integer, got ' '"),
        # Python reads no whole number of more than 4,300 digits.
        pytest.param(
            "9" * 5000, "must be an integer, got '" + "9" * 5000 + "'", id="5000 digits"
        ),
    ],
)
def test_count_of_no_count(value: str, expected: str):
    refused = _count(value, 256)

    assert isinstance(refused, ValueError)
    assert str(refused) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("", None),
        ("0", 0.0),
        ("0.7", 0.7),
        ("2", 2.0),
        ("-1.5", -1.5),
        ("1e-9", 1e-9),
    ],
)
def test_number(value: str | None, expected: float | None):
    assert _number(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("warm", "must be a number, got 'warm'"),
        ("1,5", "must be a number, got '1,5'"),
        ("0x1", "must be a number, got '0x1'"),
        (" ", "must be a number, got ' '"),
    ],
)
def test_number_of_no_number(value: str, expected: str):
    refused = _number(value)

    assert isinstance(refused, ValueError)
    assert str(refused) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 30.0), ("", 30.0), ("1e-9", 1e-9), ("0.5", 0.5), ("90", 90.0)],
)
def test_positive_number(value: str | None, expected: float):
    assert _positive_number(value, 30.0) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("0", "must be greater than 0, got 0.0"),
        ("-0.0", "must be greater than 0, got -0.0"),
        ("-1e-9", "must be greater than 0, got -1e-09"),
        ("-3", "must be greater than 0, got -3.0"),
        ("nan", "must be greater than 0, got nan"),
        ("-inf", "must be greater than 0, got -inf"),
        ("soon", "must be a number, got 'soon'"),
    ],
)
def test_positive_number_of_none(value: str, expected: str):
    refused = _positive_number(value, 30.0)

    assert isinstance(refused, ValueError)
    assert str(refused) == expected


@pytest.mark.parametrize(
    ("value", "default", "expected"),
    [
        (None, False, False),
        ("", False, False),
        (None, True, True),
        ("", True, True),
        ("true", False, True),
        ("True", False, True),
        ("TRUE", False, True),
        ("false", True, False),
        ("False", True, False),
        ("FALSE", True, False),
    ],
)
def test_switch(value: str | None, default: bool, expected: bool):
    assert _switch(value, default) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("yes", "must be 'true' or 'false', got 'yes'"),
        ("on", "must be 'true' or 'false', got 'on'"),
        ("1", "must be 'true' or 'false', got '1'"),
        ("0", "must be 'true' or 'false', got '0'"),
        ("tru", "must be 'true' or 'false', got 'tru'"),
        ("true ", "must be 'true' or 'false', got 'true '"),
        (" ", "must be 'true' or 'false', got ' '"),
    ],
)
def test_switch_of_neither(value: str, expected: str):
    refused = _switch(value, False)

    assert isinstance(refused, ValueError)
    assert str(refused) == expected


@pytest.mark.parametrize(
    ("value", "levels", "expected"),
    [
        (None, ("DEBUG", "INFO"), "INFO"),
        ("", ("DEBUG", "INFO"), "INFO"),
        ("DEBUG", ("DEBUG", "INFO"), "DEBUG"),
        # A level someone added to logging.
        ("NOTICE", ("INFO", "NOTICE"), "NOTICE"),
    ],
)
def test_log_level(value: str | None, levels: tuple[str, ...], expected: str):
    assert _log_level(value, levels) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("debug", "must be a logging level name, got 'debug'"),
        ("VERBOSE", "must be a logging level name, got 'VERBOSE'"),
        ("10", "must be a logging level name, got '10'"),
        (" INFO", "must be a logging level name, got ' INFO'"),
    ],
)
def test_log_level_of_none(value: str, expected: str):
    refused = _log_level(value, LOG_LEVELS)

    assert isinstance(refused, ValueError)
    assert str(refused) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, re.compile("default")),
        ("", re.compile("default")),
        (r"\d+", re.compile(r"\d+")),
        ("(?i)secret", re.compile("(?i)secret")),
        ("日本", re.compile("日本")),
        (" ", re.compile(" ")),
    ],
)
def test_pattern(value: str | None, expected: re.Pattern[str]):
    assert _pattern(value, "default") == expected


@pytest.mark.parametrize(
    "value",
    [
        "(",
        "[a",
        "*",
        "(?P<x",
        # Python gives errors of other kinds for these two.
        "a{99999999999}",
        "(" * 9999 + ")" * 9999,
    ],
    ids=["group", "set", "repeat", "name", "count", "depth"],
)
def test_pattern_that_does_not_compile(value: str):
    refused = _pattern(value, "default")

    assert isinstance(refused, ValueError)
    assert str(refused).startswith("is not a valid regular expression: ")
