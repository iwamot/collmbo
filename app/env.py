"""
Environment configuration for Collmbo.

All environment variables are read and validated in one place, at startup:
`load_env` turns the process environment into a validated `Env`, so a
mistyped or inconsistent setting stops the app at boot instead of misleading
it later. An empty value counts as unset. The module-level names below are
that `Env`'s fields, read once when the module is imported.
"""

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from cobito import Modality, parse_file_input_modalities, queue_region

# The default system prompt. Each person's name goes in front of their message,
# and a model told nothing about it may start its own reply with a name too.
DEFAULT_SYSTEM_PROMPT_TEMPLATE = (
    "You are a team assistant in Slack. "
    'Messages from people start with their name, like "@alice: ". '
    "Do not start your replies with a name."
)

DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION = (
    "Search the knowledge base for information relevant to the user's "
    "question. Call this whenever the answer may depend on the user's own "
    "documents, then answer using the results."
)

DEFAULT_REDACT_PATTERNS: dict[str, str] = {
    "REDACT_EMAIL_PATTERN": r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    "REDACT_PHONE_PATTERN": r"(?<!\d)\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4}\b",
    "REDACT_CREDIT_CARD_PATTERN": r"\b\d{4}[- ]?\d{4}[- ]?\d{4}[- ]?\d{4}\b",
    "REDACT_SSN_PATTERN": r"\b\d{3}[- ]?\d{2}[- ]?\d{4}\b",
    # Matches nothing, so redaction is a no-op until a pattern is given.
    "REDACT_USER_DEFINED_PATTERN": r"(?!)",
}


@dataclass(frozen=True)
class Env:
    """Validated configuration read from environment variables."""

    system_prompt_template: str
    llm_model: str
    # How long to wait for the model's next streamed chunk.
    llm_timeout_seconds: float
    # None leaves the temperature to the model: some models take none.
    llm_temperature: float | None
    # What the model may write in one turn, its thinking included.
    llm_max_tokens: int
    # None leaves how much the model thinks to the model. Which values it
    # takes is LiteLLM's to say, as they differ from model to model.
    llm_reasoning_effort: str | None
    llm_callback_module_name: str | None
    # The parameters LiteLLM leaves out of what it sends.
    llm_drop_params: tuple[str, ...]
    # Logging level for Collmbo's own loggers: the `app` package, the entry
    # point, and `cobito`, which holds Collmbo's Slack side. Dependencies
    # follow `deps_log_level` instead.
    log_level: str
    # Logging level for everything else — the root logger, which dependency
    # libraries (litellm, slack_bolt, botocore, ...) inherit. Separate from
    # `log_level` because botocore's DEBUG output includes credential
    # material, so raising Collmbo's verbosity must not drag the
    # dependencies along.
    deps_log_level: str
    # Markdown characters buffered before each chat.appendStream call.
    slack_stream_buffer_size: int
    # Modalities ("image", "document", "video") to accept from Slack; empty
    # disables file input.
    file_input_modalities: tuple[Modality, ...]
    tools_module_name: str | None
    vector_store_ids: str | None
    vector_store_provider: str | None
    vector_store_tool_description: str
    prompt_caching_enabled: bool
    prompt_caching_ttl: str | None
    redaction_enabled: bool
    # The redaction patterns by their environment variable names, each one
    # checked to compile.
    redact_patterns: dict[str, str]
    # The SQS queue to answer requests from outside Slack from, checked to be
    # a queue URL; None when Collmbo reads no queue.
    sqs_queue_url: str | None
    # The S3 bucket Collmbo keeps copies of Slack files in, so a file is
    # downloaded once rather than on every reply; None downloads each time.
    file_bucket: str | None
    # The S3 bucket Collmbo keeps a reply that waits for someone's answer in,
    # when it does not fit the asking message's metadata; None asks only
    # what fits.
    paused_run_bucket: str | None


def load_env(environ: Mapping[str, str]) -> Env:
    """
    Read and validate Collmbo's configuration from environment variables.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).

    Returns:
        Env: The validated configuration.

    Raises:
        ValueError: If a setting has a value it cannot take, or is set
            under a name Collmbo no longer reads.
    """
    _refuse_renamed_settings(environ)
    return Env(
        system_prompt_template=_get_str(
            environ, "SYSTEM_PROMPT_TEMPLATE", DEFAULT_SYSTEM_PROMPT_TEMPLATE
        ),
        llm_model=_get_str(environ, "LLM_MODEL", "gpt-5.5"),
        llm_timeout_seconds=_get_positive_float(environ, "LLM_TIMEOUT_SECONDS", 30.0),
        llm_temperature=_get_float(environ, "LLM_TEMPERATURE"),
        llm_max_tokens=_get_positive_int(environ, "LLM_MAX_TOKENS", 8000),
        llm_reasoning_effort=environ.get("LLM_REASONING_EFFORT") or None,
        llm_callback_module_name=environ.get("LLM_CALLBACK_MODULE_NAME") or None,
        llm_drop_params=_get_names(environ, "LLM_DROP_PARAMS"),
        log_level=_get_log_level(environ, "LOG_LEVEL"),
        deps_log_level=_get_log_level(environ, "DEPS_LOG_LEVEL"),
        slack_stream_buffer_size=_get_positive_int(
            environ, "SLACK_STREAM_BUFFER_SIZE", 256
        ),
        file_input_modalities=parse_file_input_modalities(
            environ.get("FILE_INPUT_MODALITIES", "")
        ),
        tools_module_name=environ.get("TOOLS_MODULE_NAME") or None,
        vector_store_ids=environ.get("VECTOR_STORE_IDS") or None,
        vector_store_provider=environ.get("VECTOR_STORE_PROVIDER") or None,
        vector_store_tool_description=_get_str(
            environ,
            "VECTOR_STORE_TOOL_DESCRIPTION",
            DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION,
        ),
        prompt_caching_enabled=_get_bool(environ, "PROMPT_CACHING_ENABLED", False),
        prompt_caching_ttl=environ.get("PROMPT_CACHING_TTL") or None,
        redaction_enabled=_get_bool(environ, "REDACTION_ENABLED", False),
        redact_patterns={
            name: _get_pattern(environ, name, default)
            for name, default in DEFAULT_REDACT_PATTERNS.items()
        },
        sqs_queue_url=_get_queue_url(environ, "SQS_QUEUE_URL"),
        file_bucket=environ.get("FILE_BUCKET") or None,
        paused_run_bucket=environ.get("PAUSED_RUN_BUCKET") or None,
    )


# Settings an earlier release read under another name. LiteLLM reads
# variables that start with LITELLM_ itself, so Collmbo's own are named apart
# from them.
_RENAMED_SETTINGS = {
    "LITELLM_CALLBACK_MODULE_NAME": "LLM_CALLBACK_MODULE_NAME",
    "LITELLM_DROP_PARAMS": "LLM_DROP_PARAMS",
}


def _refuse_renamed_settings(environ: Mapping[str, str]) -> None:
    # Ignored, an old name would quietly turn its feature off, so it stops
    # the start with the name to use instead.
    for old, new in _RENAMED_SETTINGS.items():
        if environ.get(old):
            raise ValueError(f"{old} is now {new}: set {new} instead")


def require_env(environ: Mapping[str, str], name: str) -> str:
    """
    Read a required environment variable, rejecting missing or empty values.

    The Slack tokens are read with this at startup rather than kept in `Env`,
    so that importing the app (as the tests do) does not need them.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        name (str): The name of the environment variable.

    Returns:
        str: The non-empty value.

    Raises:
        ValueError: If the variable is missing or empty.
    """
    value = environ.get(name)
    if not value:
        raise ValueError(f"{name} must be set")
    return value


def _get_str(environ: Mapping[str, str], name: str, default: str) -> str:
    return environ.get(name) or default


def _get_names(environ: Mapping[str, str], name: str) -> tuple[str, ...]:
    names = (part.strip() for part in environ.get(name, "").split(","))
    return tuple(part for part in names if part)


def _get_queue_url(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name)
    if not value:
        return None
    try:
        queue_region(value)
    except ValueError as error:
        raise ValueError(f"{name}: {error}") from None
    return value


def _get_positive_int(environ: Mapping[str, str], name: str, default: int) -> int:
    value = environ.get(name)
    if not value:
        return default
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {value!r}") from None
    if number < 1:
        raise ValueError(f"{name} must be at least 1, got {number}")
    return number


def _get_float(environ: Mapping[str, str], name: str) -> float | None:
    value = environ.get(name)
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {value!r}") from None


def _get_positive_float(environ: Mapping[str, str], name: str, default: float) -> float:
    number = _get_float(environ, name)
    if number is None:
        return default
    if not number > 0:
        raise ValueError(f"{name} must be greater than 0, got {number}")
    return number


def _get_bool(environ: Mapping[str, str], name: str, default: bool) -> bool:
    value = environ.get(name)
    if not value:
        return default
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    raise ValueError(f"{name} must be 'true' or 'false', got {value!r}")


def _get_log_level(environ: Mapping[str, str], name: str) -> str:
    # The names `logging` itself accepts, so a typo fails here rather than
    # in logging.basicConfig after load_env has returned.
    value = environ.get(name) or "INFO"
    if value not in logging.getLevelNamesMapping():
        raise ValueError(f"{name} must be a logging level name, got {value!r}")
    return value


def _get_pattern(environ: Mapping[str, str], name: str, default: str) -> str:
    pattern = environ.get(name) or default
    try:
        re.compile(pattern)
    except re.error as error:
        raise ValueError(f"{name} is not a valid regular expression: {error}") from None
    return pattern


ENV = load_env(os.environ)

SYSTEM_PROMPT_TEMPLATE = ENV.system_prompt_template
LLM_MODEL = ENV.llm_model
LLM_TIMEOUT_SECONDS = ENV.llm_timeout_seconds
LLM_TEMPERATURE = ENV.llm_temperature
LLM_MAX_TOKENS = ENV.llm_max_tokens
LLM_REASONING_EFFORT = ENV.llm_reasoning_effort
LLM_CALLBACK_MODULE_NAME = ENV.llm_callback_module_name
LLM_DROP_PARAMS = ENV.llm_drop_params
SLACK_STREAM_BUFFER_SIZE = ENV.slack_stream_buffer_size
FILE_INPUT_MODALITIES = ENV.file_input_modalities
TOOLS_MODULE_NAME = ENV.tools_module_name
VECTOR_STORE_IDS = ENV.vector_store_ids
VECTOR_STORE_PROVIDER = ENV.vector_store_provider
VECTOR_STORE_TOOL_DESCRIPTION = ENV.vector_store_tool_description
PROMPT_CACHING_ENABLED = ENV.prompt_caching_enabled
PROMPT_CACHING_TTL = ENV.prompt_caching_ttl
REDACTION_ENABLED = ENV.redaction_enabled
REDACT_EMAIL_PATTERN = ENV.redact_patterns["REDACT_EMAIL_PATTERN"]
REDACT_PHONE_PATTERN = ENV.redact_patterns["REDACT_PHONE_PATTERN"]
REDACT_CREDIT_CARD_PATTERN = ENV.redact_patterns["REDACT_CREDIT_CARD_PATTERN"]
REDACT_SSN_PATTERN = ENV.redact_patterns["REDACT_SSN_PATTERN"]
REDACT_USER_DEFINED_PATTERN = ENV.redact_patterns["REDACT_USER_DEFINED_PATTERN"]
SQS_QUEUE_URL = ENV.sqs_queue_url
FILE_BUCKET = ENV.file_bucket
PAUSED_RUN_BUCKET = ENV.paused_run_bucket
