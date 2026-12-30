"""
Environment configuration for Collmbo.

All environment variables are read and validated in one place, at startup
(see `env_logic`). The names below are the fields of that `Env`, read once when
the module is imported.
"""

import logging
import os

from app.env_logic import load_env

_read = load_env(os.environ, log_levels=logging.getLevelNamesMapping())
if isinstance(_read, ValueError):
    raise _read
ENV = _read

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
