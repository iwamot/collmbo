import pytest

from app.env import (
    DEFAULT_REDACT_PATTERNS,
    DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION,
    load_env,
    require_env,
)


def test_defaults_apply_when_nothing_is_set():
    result = load_env({})

    assert "outside Slack" not in result.system_prompt_template
    assert result.llm_model == "gpt-5.5"
    assert result.llm_timeout_seconds == 30.0
    assert result.llm_temperature == 1.0
    assert result.llm_max_tokens == 2048
    assert result.litellm_callback_module_name is None
    assert result.litellm_drop_params is None
    assert result.log_level == "INFO"
    assert result.deps_log_level == "INFO"
    assert result.slack_stream_buffer_size == 256
    assert result.file_input_modalities == ()
    assert result.tools_module_name is None
    assert result.vector_store_ids is None
    assert result.vector_store_provider is None
    assert result.vector_store_tool_description == DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION
    assert result.prompt_caching_enabled is False
    assert result.prompt_caching_ttl is None
    assert result.redaction_enabled is False
    assert result.redact_patterns == DEFAULT_REDACT_PATTERNS


QUEUE_URL = "https://sqs.ap-northeast-1.amazonaws.com/123456789012/collmbo.fifo"


def _paragraphs(text):
    return [paragraph.strip() for paragraph in text.strip().split("\n\n")]


def test_the_default_prompt_tells_of_outside_requests_only_with_a_queue():
    without = _paragraphs(load_env({}).system_prompt_template)
    with_queue = _paragraphs(
        load_env({"SQS_QUEUE_URL": QUEUE_URL}).system_prompt_template
    )

    told = [paragraph for paragraph in with_queue if paragraph not in without]
    assert len(told) == 2
    assert all("outside Slack" not in paragraph for paragraph in without)
    assert "outside Slack" in told[0]
    # The rest of the prompt is the same, in the same order.
    assert [paragraph for paragraph in with_queue if paragraph in without] == without


def test_a_set_prompt_is_used_as_it_is_with_a_queue_too():
    result = load_env(
        {"SYSTEM_PROMPT_TEMPLATE": "You are {bot_user_id}.", "SQS_QUEUE_URL": QUEUE_URL}
    )

    assert result.system_prompt_template == "You are {bot_user_id}."


def test_a_queue_url_is_kept():
    assert load_env({"SQS_QUEUE_URL": QUEUE_URL}).sqs_queue_url == QUEUE_URL
    assert load_env({}).sqs_queue_url is None


@pytest.mark.parametrize(
    "value",
    [
        "<queue-url>",
        "collmbo.fifo",
        "arn:aws:sqs:ap-northeast-1:123456789012:collmbo.fifo",
    ],
)
def test_what_is_not_a_queue_url_stops_at_startup(value):
    with pytest.raises(ValueError, match="SQS_QUEUE_URL"):
        load_env({"SQS_QUEUE_URL": value})


def test_an_empty_value_counts_as_unset():
    names = [
        "SYSTEM_PROMPT_TEMPLATE",
        "SQS_QUEUE_URL",
        "LLM_MODEL",
        "LLM_TIMEOUT_SECONDS",
        "LLM_TEMPERATURE",
        "LLM_MAX_TOKENS",
        "LITELLM_CALLBACK_MODULE_NAME",
        "LITELLM_DROP_PARAMS",
        "LOG_LEVEL",
        "DEPS_LOG_LEVEL",
        "SLACK_STREAM_BUFFER_SIZE",
        "FILE_INPUT_MODALITIES",
        "TOOLS_MODULE_NAME",
        "VECTOR_STORE_IDS",
        "VECTOR_STORE_PROVIDER",
        "VECTOR_STORE_TOOL_DESCRIPTION",
        "PROMPT_CACHING_ENABLED",
        "PROMPT_CACHING_TTL",
        "REDACTION_ENABLED",
        *DEFAULT_REDACT_PATTERNS,
    ]

    assert load_env(dict.fromkeys(names, "")) == load_env({})


def test_overrides_are_applied():
    result = load_env(
        {
            "SYSTEM_PROMPT_TEMPLATE": "You are {bot_user_id}.",
            "LLM_MODEL": "bedrock/model",
            "LLM_TIMEOUT_SECONDS": "2.5",
            "LLM_TEMPERATURE": "0",
            "LLM_MAX_TOKENS": "16",
            "LITELLM_CALLBACK_MODULE_NAME": "examples.callback_handler",
            "LITELLM_DROP_PARAMS": "top_p",
            "LOG_LEVEL": "DEBUG",
            "DEPS_LOG_LEVEL": "WARNING",
            "SLACK_STREAM_BUFFER_SIZE": "1",
            "FILE_INPUT_MODALITIES": "image,document",
            "TOOLS_MODULE_NAME": "examples.tools",
            "VECTOR_STORE_IDS": "vs_1",
            "VECTOR_STORE_PROVIDER": "openai",
            "VECTOR_STORE_TOOL_DESCRIPTION": "Search.",
            "PROMPT_CACHING_ENABLED": "TRUE",
            "PROMPT_CACHING_TTL": "1h",
            "REDACTION_ENABLED": "true",
            "REDACT_USER_DEFINED_PATTERN": r"secret-\d+",
        }
    )

    assert result.system_prompt_template == "You are {bot_user_id}."
    assert result.llm_model == "bedrock/model"
    assert result.llm_timeout_seconds == 2.5
    assert result.llm_temperature == 0.0
    assert result.llm_max_tokens == 16
    assert result.litellm_callback_module_name == "examples.callback_handler"
    assert result.litellm_drop_params == "top_p"
    assert result.log_level == "DEBUG"
    assert result.deps_log_level == "WARNING"
    assert result.slack_stream_buffer_size == 1
    assert result.file_input_modalities == ("image", "document")
    assert result.tools_module_name == "examples.tools"
    assert result.vector_store_ids == "vs_1"
    assert result.vector_store_provider == "openai"
    assert result.vector_store_tool_description == "Search."
    assert result.prompt_caching_enabled is True
    assert result.prompt_caching_ttl == "1h"
    assert result.redaction_enabled is True
    assert result.redact_patterns["REDACT_USER_DEFINED_PATTERN"] == r"secret-\d+"
    assert (
        result.redact_patterns["REDACT_EMAIL_PATTERN"]
        == DEFAULT_REDACT_PATTERNS["REDACT_EMAIL_PATTERN"]
    )


@pytest.mark.parametrize("value", ["true", "True", "TRUE"])
def test_booleans_take_true_in_any_case(value):
    assert load_env({"REDACTION_ENABLED": value}).redaction_enabled is True


@pytest.mark.parametrize("value", ["false", "False", "FALSE"])
def test_booleans_take_false_in_any_case(value):
    assert load_env({"PROMPT_CACHING_ENABLED": value}).prompt_caching_enabled is False


@pytest.mark.parametrize(
    "environ, message",
    [
        # A misspelled boolean used to read as false without a word.
        ({"REDACTION_ENABLED": "yes"}, "REDACTION_ENABLED must be 'true' or 'false'"),
        ({"PROMPT_CACHING_ENABLED": "1"}, "PROMPT_CACHING_ENABLED must be"),
        ({"LLM_MAX_TOKENS": "lots"}, "LLM_MAX_TOKENS must be an integer"),
        ({"LLM_MAX_TOKENS": "0"}, "LLM_MAX_TOKENS must be at least 1"),
        ({"SLACK_STREAM_BUFFER_SIZE": "1.5"}, "SLACK_STREAM_BUFFER_SIZE must be an"),
        ({"SLACK_STREAM_BUFFER_SIZE": "-1"}, "SLACK_STREAM_BUFFER_SIZE must be at"),
        ({"LLM_TEMPERATURE": "warm"}, "LLM_TEMPERATURE must be a number"),
        ({"LLM_TIMEOUT_SECONDS": "soon"}, "LLM_TIMEOUT_SECONDS must be a number"),
        ({"LLM_TIMEOUT_SECONDS": "0"}, "LLM_TIMEOUT_SECONDS must be greater than 0"),
        ({"LLM_TIMEOUT_SECONDS": "nan"}, "LLM_TIMEOUT_SECONDS must be greater"),
        ({"LOG_LEVEL": "debug"}, "LOG_LEVEL must be a logging level name"),
        ({"DEPS_LOG_LEVEL": "VERBOSE"}, "DEPS_LOG_LEVEL must be a logging level"),
        ({"FILE_INPUT_MODALITIES": "audio"}, "FILE_INPUT_MODALITIES contains"),
        ({"REDACT_SSN_PATTERN": "("}, "REDACT_SSN_PATTERN is not a valid regular"),
    ],
)
def test_a_value_a_setting_cannot_take_is_rejected(environ, message):
    with pytest.raises(ValueError, match=message):
        load_env(environ)


def test_require_env_returns_the_value():
    assert require_env({"SLACK_BOT_TOKEN": "xoxb-test"}, "SLACK_BOT_TOKEN") == (
        "xoxb-test"
    )


@pytest.mark.parametrize("environ", [{}, {"SLACK_APP_TOKEN": ""}])
def test_require_env_rejects_missing_or_empty_values(environ):
    with pytest.raises(ValueError, match="SLACK_APP_TOKEN must be set"):
        require_env(environ, "SLACK_APP_TOKEN")
