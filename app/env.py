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

from cobito import Modality, parse_file_input_modalities

from app.queue_logic import queue_region

# The default system prompt, in the parts it is put together from. The part
# about requests from outside Slack goes in only when Collmbo reads a queue
# (SQS_QUEUE_URL), so a deployment without one is not told about them.
_PROMPT_THREAD = """
You are a team assistant taking part in Slack conversations. Several people may write in a thread, and the whole thread is the conversation.

Each message from a person in the thread starts with the writer's name, like "@name: ", so that you can tell who said what and whom you are answering. A mention inside a message names someone the same way, as "@name". Your own turns carry no name. Whatever you write is posted under your name, so your replies need no "@name: " prefix of their own.
"""

_PROMPT_QUEUED_REQUESTS = """
Some requests come from outside Slack instead: a scheduled job, an alert, or another system sends you one. Such a request arrives as the last message, shaped like a person's message but with no name, because it came from outside Slack. Just before it is its opening post: the sender's title in bold, or the request text itself when there is no title. That post appears as your own turn because it was posted under your name, but you did not write it. Usually that post starts a new thread, but it can also come partway through an existing one.

The sender is a system and never sees what you write, so there is no way to ask it anything; carry the request out as far as you can with what you have. The request message itself is never posted to Slack: people in the channel see only the opening post, and when you are called again later in this thread, the request message will be gone, while the opening post stays as your own turn. Whatever the request asks for, what you write goes to the thread: write it for the people who read it, and include what they need to understand your reply without the request message. If people reply in the thread afterwards, answer them as you would anyone else.
"""

_PROMPT_MARKDOWN = """
Your replies are shown in Slack as Markdown, so the headings, lists, tables, and code blocks you write render as formatting.
"""


def default_system_prompt_template(*, reads_queue: bool) -> str:
    """
    Put together the system prompt used when SYSTEM_PROMPT_TEMPLATE is unset.

    Args:
        reads_queue (bool): Whether Collmbo answers requests from a queue.

    Returns:
        str: The prompt, telling about requests from outside Slack only when
            they can come.
    """
    parts = [_PROMPT_THREAD]
    if reads_queue:
        parts.append(_PROMPT_QUEUED_REQUESTS)
    parts.append(_PROMPT_MARKDOWN)
    return "\n".join(parts)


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
    llm_temperature: float
    llm_max_tokens: int
    litellm_callback_module_name: str | None
    litellm_drop_params: str | None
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


def load_env(environ: Mapping[str, str]) -> Env:
    """
    Read and validate Collmbo's configuration from environment variables.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).

    Returns:
        Env: The validated configuration.

    Raises:
        ValueError: If a setting has a value it cannot take.
    """
    sqs_queue_url = _get_queue_url(environ, "SQS_QUEUE_URL")
    return Env(
        system_prompt_template=_get_str(
            environ,
            "SYSTEM_PROMPT_TEMPLATE",
            default_system_prompt_template(reads_queue=sqs_queue_url is not None),
        ),
        llm_model=_get_str(environ, "LLM_MODEL", "gpt-5.5"),
        llm_timeout_seconds=_get_positive_float(environ, "LLM_TIMEOUT_SECONDS", 30.0),
        llm_temperature=_get_float(environ, "LLM_TEMPERATURE", 1.0),
        llm_max_tokens=_get_positive_int(environ, "LLM_MAX_TOKENS", 2048),
        litellm_callback_module_name=environ.get("LITELLM_CALLBACK_MODULE_NAME")
        or None,
        litellm_drop_params=environ.get("LITELLM_DROP_PARAMS") or None,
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
        sqs_queue_url=sqs_queue_url,
    )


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


def _get_queue_url(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name)
    if not value:
        return None
    # Raises, naming the variable, when the value is not a queue URL.
    queue_region(value)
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


def _get_float(environ: Mapping[str, str], name: str, default: float) -> float:
    value = environ.get(name)
    if not value:
        return default
    try:
        return float(value)
    except ValueError:
        raise ValueError(f"{name} must be a number, got {value!r}") from None


def _get_positive_float(environ: Mapping[str, str], name: str, default: float) -> float:
    number = _get_float(environ, name, default)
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
LITELLM_CALLBACK_MODULE_NAME = ENV.litellm_callback_module_name
LITELLM_DROP_PARAMS = ENV.litellm_drop_params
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
