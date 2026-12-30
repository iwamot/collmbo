"""
Pure logic for reading Collmbo's configuration from environment variables.

`load_env` turns a process environment into a validated `Env`, so a mistyped or
inconsistent setting can stop the app at boot instead of misleading it later. An
empty value counts as unset.
"""

import re
from collections.abc import Collection, Mapping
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
    redact_patterns: dict[str, re.Pattern[str]]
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


def load_env(
    environ: Mapping[str, str], *, log_levels: Collection[str]
) -> Env | ValueError:
    """
    Read and validate Collmbo's configuration from environment variables.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        log_levels (Collection[str]): The level names `logging` takes, so that
            a typo is told of here rather than by logging.basicConfig later.

    Returns:
        Env | ValueError: The validated configuration; or the error, returned
            rather than raised, naming every setting that has a value it
            cannot take or is set under a name Collmbo no longer reads.
    """
    llm_timeout_seconds = _positive_number(environ.get("LLM_TIMEOUT_SECONDS"), 30.0)
    llm_temperature = _number(environ.get("LLM_TEMPERATURE"))
    llm_max_tokens = _count(environ.get("LLM_MAX_TOKENS"), 8000)
    log_level = _log_level(environ.get("LOG_LEVEL"), log_levels)
    deps_log_level = _log_level(environ.get("DEPS_LOG_LEVEL"), log_levels)
    slack_stream_buffer_size = _count(environ.get("SLACK_STREAM_BUFFER_SIZE"), 256)
    file_input_modalities = parse_file_input_modalities(
        environ.get("FILE_INPUT_MODALITIES", "")
    )
    prompt_caching_enabled = _switch(environ.get("PROMPT_CACHING_ENABLED"), False)
    redaction_enabled = _switch(environ.get("REDACTION_ENABLED"), False)
    redact_patterns = {
        name: _pattern(environ.get(name), default)
        for name, default in DEFAULT_REDACT_PATTERNS.items()
    }
    sqs_queue_url = _queue_url(environ.get("SQS_QUEUE_URL"))
    if (
        isinstance(llm_timeout_seconds, ValueError)
        or isinstance(llm_temperature, ValueError)
        or isinstance(llm_max_tokens, ValueError)
        or isinstance(log_level, ValueError)
        or isinstance(deps_log_level, ValueError)
        or isinstance(slack_stream_buffer_size, ValueError)
        or isinstance(file_input_modalities, ValueError)
        or isinstance(prompt_caching_enabled, ValueError)
        or isinstance(redaction_enabled, ValueError)
        or isinstance(sqs_queue_url, ValueError)
        or any(isinstance(read, ValueError) for read in redact_patterns.values())
        or _renamed_settings(environ)
    ):
        return _all_mistakes(
            _renamed_settings(environ),
            {
                "LLM_TIMEOUT_SECONDS": llm_timeout_seconds,
                "LLM_TEMPERATURE": llm_temperature,
                "LLM_MAX_TOKENS": llm_max_tokens,
                "LOG_LEVEL": log_level,
                "DEPS_LOG_LEVEL": deps_log_level,
                "SLACK_STREAM_BUFFER_SIZE": slack_stream_buffer_size,
                "FILE_INPUT_MODALITIES": file_input_modalities,
                "PROMPT_CACHING_ENABLED": prompt_caching_enabled,
                "REDACTION_ENABLED": redaction_enabled,
                "SQS_QUEUE_URL": sqs_queue_url,
                **redact_patterns,
            },
        )
    return Env(
        system_prompt_template=(
            environ.get("SYSTEM_PROMPT_TEMPLATE") or DEFAULT_SYSTEM_PROMPT_TEMPLATE
        ),
        llm_model=environ.get("LLM_MODEL") or "gpt-5.5",
        llm_timeout_seconds=llm_timeout_seconds,
        llm_temperature=llm_temperature,
        llm_max_tokens=llm_max_tokens,
        llm_reasoning_effort=environ.get("LLM_REASONING_EFFORT") or None,
        llm_callback_module_name=environ.get("LLM_CALLBACK_MODULE_NAME") or None,
        llm_drop_params=_names(environ.get("LLM_DROP_PARAMS")),
        log_level=log_level,
        deps_log_level=deps_log_level,
        slack_stream_buffer_size=slack_stream_buffer_size,
        file_input_modalities=file_input_modalities,
        tools_module_name=environ.get("TOOLS_MODULE_NAME") or None,
        vector_store_ids=environ.get("VECTOR_STORE_IDS") or None,
        vector_store_provider=environ.get("VECTOR_STORE_PROVIDER") or None,
        vector_store_tool_description=(
            environ.get("VECTOR_STORE_TOOL_DESCRIPTION")
            or DEFAULT_VECTOR_STORE_TOOL_DESCRIPTION
        ),
        prompt_caching_enabled=prompt_caching_enabled,
        prompt_caching_ttl=environ.get("PROMPT_CACHING_TTL") or None,
        redaction_enabled=redaction_enabled,
        redact_patterns={
            name: read
            for name, read in redact_patterns.items()
            if not isinstance(read, ValueError)
        },
        sqs_queue_url=sqs_queue_url,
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


def _renamed_settings(environ: Mapping[str, str]) -> list[str]:
    # Ignored, an old name would quietly turn its feature off, so it is told
    # of with the name to use instead.
    return [
        f"{old} is now {new}: set {new} instead"
        for old, new in _RENAMED_SETTINGS.items()
        if environ.get(old)
    ]


def _all_mistakes(renamed: list[str], settings: Mapping[str, object]) -> ValueError:
    """Put what is wrong with the settings into one error, a line for each."""
    refused = [
        f"{name}: {read}"
        for name, read in settings.items()
        if isinstance(read, ValueError)
    ]
    return ValueError("\n".join([*renamed, *refused]))


def require_env(environ: Mapping[str, str], name: str) -> str | ValueError:
    """
    Read a required environment variable, refusing a missing or empty value.

    The Slack tokens are read with this at startup rather than kept in `Env`,
    so that importing the app (as the tests do) does not need them.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        name (str): The name of the environment variable.

    Returns:
        str | ValueError: The non-empty value; or the error, returned rather
            than raised, when there is none.
    """
    return environ.get(name) or ValueError(f"{name} must be set")


def _names(value: str | None) -> tuple[str, ...]:
    names = (part.strip() for part in (value or "").split(","))
    return tuple(part for part in names if part)


def _queue_url(value: str | None) -> str | ValueError | None:
    if not value:
        return None
    region = queue_region(value)
    return region if isinstance(region, ValueError) else value


def _count(value: str | None, default: int) -> int | ValueError:
    if not value:
        return default
    try:
        number = int(value)
    except ValueError:
        return ValueError(f"must be an integer, got {value!r}")
    if number < 1:
        return ValueError(f"must be at least 1, got {number}")
    return number


def _number(value: str | None) -> float | ValueError | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return ValueError(f"must be a number, got {value!r}")


def _positive_number(value: str | None, default: float) -> float | ValueError:
    number = _number(value)
    if number is None:
        return default
    if isinstance(number, ValueError):
        return number
    if not number > 0:
        return ValueError(f"must be greater than 0, got {number}")
    return number


def _switch(value: str | None, default: bool) -> bool | ValueError:
    if not value:
        return default
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return ValueError(f"must be 'true' or 'false', got {value!r}")


def _log_level(value: str | None, levels: Collection[str]) -> str | ValueError:
    level = value or "INFO"
    if level not in levels:
        return ValueError(f"must be a logging level name, got {level!r}")
    return level


def _pattern(value: str | None, default: str) -> re.Pattern[str] | ValueError:
    try:
        return re.compile(value or default)
    except (re.error, OverflowError, RecursionError) as error:
        return ValueError(f"is not a valid regular expression: {error}")
