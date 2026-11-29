# Optional Settings

Collmbo works fine with defaults, but you can customize its behavior by setting the following environment variables:

- `LITELLM_DROP_PARAMS` (Comma-separated list of parameters to drop when calling LiteLLM. Example: `"top_p"`)
- `LLM_MAX_TOKENS`
- `LLM_TEMPERATURE`
- `LLM_TIMEOUT_SECONDS` (How long to wait for the model to send the next piece of a reply. A reply that keeps streaming is never cut off.)
- `SLACK_APP_LOG_LEVEL`
- `SLACK_STREAM_BUFFER_SIZE` (Markdown characters buffered before each streaming update; larger values mean fewer Slack API calls. Default: `256`)
- `SYSTEM_PROMPT_TEMPLATE` (Use `{bot_user_id}` placeholder for the bot's Slack user ID.)
- `USE_SLACK_LOCALE` (If `"false"`, ignores Slack locale and lets the model handle translations.)

See [`app/env.py`](../../app/env.py) for details.
