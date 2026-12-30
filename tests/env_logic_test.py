import re
from dataclasses import replace
from itertools import combinations, product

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
LOG_LEVELS = ("DEBUG", "INFO", "WARNING")
PATTERNS = {name: re.compile(p) for name, p in DEFAULT_REDACT_PATTERNS.items()}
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
        [("audio", "unsupported modality 'audio'")],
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
            [(r"secret-\d+", PATTERNS | {name: re.compile(r"secret-\d+")})],
            [("(", "is not a valid regular expression")],
        )
        for name in DEFAULT_REDACT_PATTERNS
    },
}


def _load(environ: dict[str, str]) -> Env | ValueError:
    return load_env(environ, log_levels=LOG_LEVELS)


def test_a_setting_fills_its_own_field_and_the_others_keep_their_defaults():
    # An empty value counts as unset.
    assert _load({}) == DEFAULTS
    assert _load(dict.fromkeys(SETTINGS, "")) == DEFAULTS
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
            assert _load(environ) == expected, environ


def test_every_value_a_setting_cannot_take_is_told_of_naming_the_setting():
    for one, other in combinations(SETTINGS, 2):
        for (text, said), (other_text, other_said) in product(
            SETTINGS[one][2], SETTINGS[other][2]
        ):
            told = _load({one: text, other: other_text})
            assert isinstance(told, ValueError)
            lines = str(told).splitlines()
            assert len(lines) == 2, lines
            for name, why in ((one, said), (other, other_said)):
                assert [why in line for line in lines if line.startswith(f"{name}: ")]
    for name, (_, values, refused) in SETTINGS.items():
        for (text, said), other in product(refused, SETTINGS):
            environ = {name: text}
            if other != name:
                environ[other] = SETTINGS[other][1][0][0]
            told = _load(environ)
            assert isinstance(told, ValueError)
            assert str(told).startswith(f"{name}: ")
            assert said in str(told)


def test_a_setting_under_its_old_name_is_told_of_with_the_new_one():
    renamed = {
        "LITELLM_CALLBACK_MODULE_NAME": "LLM_CALLBACK_MODULE_NAME",
        "LITELLM_DROP_PARAMS": "LLM_DROP_PARAMS",
    }
    # "true" is LiteLLM's own reading of its LITELLM_DROP_PARAMS.
    for (old, new), text, given in product(
        renamed.items(), ["examples.x", "top_p", "true"], [{}, {"LLM_MODEL": "m"}]
    ):
        assert _load({**given, old: ""}) == _load(given)
        for both in ({}, {new: text}):
            told = _load({**given, **both, old: text})
            assert isinstance(told, ValueError)
            assert f"{old} is now {new}" in str(told)


def test_a_required_variable_is_given_or_named_as_missing():
    names = ["SLACK_BOT_TOKEN", "SLACK_APP_TOKEN"]
    for name, value, other in product(names, [None, "", "xoxb-test", " "], names):
        environ = {other: "other"}
        environ.pop(name, None)
        if value is not None:
            environ[name] = value
        read = require_env(environ, name)
        if value:
            assert read == value
        else:
            assert isinstance(read, ValueError)
            assert str(read) == f"{name} must be set"


# --- reading one value --------------------------------------------------------------

UNSET = (None, "")


def _refused(read: object, said: str) -> bool:
    return isinstance(read, ValueError) and str(read).startswith(said)


def test_only_a_setting_with_a_value_under_its_old_name_is_told_of():
    old_names = ("LITELLM_CALLBACK_MODULE_NAME", "LITELLM_DROP_PARAMS")
    assert _renamed_settings(dict.fromkeys(SETTINGS, "x")) == []
    for values in product((None, "", "x"), repeat=2):
        given = dict(zip(old_names, values, strict=True))
        told = _renamed_settings({k: v for k, v in given.items() if v is not None})
        assert [line.split(" ")[0] for line in told] == [
            name for name in old_names if given[name]
        ]
        for line in told:
            named = re.fullmatch(r"(\w+) is now (\w+): set \2 instead", line)
            assert named is not None
            old, new = named.groups()
            assert new == old.replace("LITELLM_", "LLM_")
            assert new in SETTINGS


def test_the_mistakes_are_told_one_a_line_and_what_was_read_is_left_out():
    reads = {"A": 1, "B": ValueError("is odd"), "C": None, "D": ValueError("is so")}
    for renamed, names in product(([], ["X is now Y"]), (["A"], ["B", "C"], [*reads])):
        told = _all_mistakes(renamed, {name: reads[name] for name in names})
        assert str(told).splitlines() == [
            *renamed,
            *(f"{n}: {reads[n]}" for n in names if isinstance(reads[n], ValueError)),
        ]


def test_names_are_read_in_order_whatever_space_and_empty_ones_are_between():
    pieces = ["", " ", "top_p", "tools[*].strict", "a b"]
    for text in UNSET:
        assert _names(text) == ()
    for before, after in product(("", " ", "\n"), ("", "  ")):
        for given in product(pieces, repeat=3):
            text = ",".join(before + piece + after for piece in given)
            assert _names(text) == tuple(piece for piece in given if piece.strip())


def test_a_queue_url_is_read_as_it_is_or_refused():
    assert _queue_url(QUEUE_URL) == QUEUE_URL
    for text in UNSET:
        assert _queue_url(text) is None
    for text in ("<queue-url>", "collmbo.fifo", "https://example.com/q", " "):
        assert _refused(_queue_url(text), "not an SQS queue URL"), text


def test_a_count_is_a_whole_number_from_one_up():
    for default in (1, 256):
        for number in (1, 2, 10**20):
            assert _count(str(number), default) == number
        for text in UNSET:
            assert _count(text, default) == default
        # Python reads no whole number of more than 4,300 digits.
        for text in ("0", "-1", "-100", "1.5", "1e3", "lots", " ", "9" * 5000):
            assert _refused(_count(text, default), "must be "), text


def test_a_number_is_read_as_written():
    for number in (-1.5, 0.0, 0.7, 2.0, 1e-9):
        assert _number(repr(number)) == number
    for text in UNSET:
        assert _number(text) is None
    for text in ("warm", "1,5", "0x1", " "):
        assert _refused(_number(text), "must be a number"), text


def test_a_duration_is_a_number_above_zero():
    for default in (0.5, 30.0):
        for number in (1e-9, 0.5, 90.0):
            assert _positive_number(repr(number), default) == number
        for text in UNSET:
            assert _positive_number(text, default) == default
        for text in ("0", "-0.0", "-1e-9", "nan", "-inf", "soon"):
            assert _refused(_positive_number(text, default), "must be "), text


def test_a_switch_is_on_or_off_in_any_case():
    for default in (True, False):
        for value, written in product((True, False), (str.lower, str.upper, str.title)):
            assert _switch(written(str(value)), default) is value
        for text in UNSET:
            assert _switch(text, default) is default
        for text in ("yes", "1", "0", "on", "true ", " "):
            refused = _switch(text, default)
            assert _refused(refused, "must be 'true' or 'false'"), text


def test_a_log_level_is_one_of_those_logging_takes():
    for levels in (LOG_LEVELS, ("INFO", "NOTICE")):
        for level in levels:
            assert _log_level(level, levels) == level
        for text in UNSET:
            assert _log_level(text, levels) == "INFO"
        for text in ("debug", "VERBOSE", "10", " INFO"):
            refused = _log_level(text, levels)
            assert _refused(refused, "must be a logging level"), text


def test_a_pattern_is_read_as_written_when_it_compiles():
    for default in DEFAULT_REDACT_PATTERNS.values():
        for pattern in (r"\d+", "日本", "(?i)secret", " "):
            assert _pattern(pattern, default) == re.compile(pattern)
        for text in UNSET:
            assert _pattern(text, default) == re.compile(default)
        for text in (
            "(",
            "[a",
            "*",
            "(?P<x",
            "a{99999999999}",
            "(" * 9999 + ")" * 9999,
        ):
            refused = _pattern(text, default)
            assert _refused(refused, "is not a valid regular"), text[:20]
