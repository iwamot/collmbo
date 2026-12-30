# Optional Settings

Collmbo works fine with defaults, but you can customize its behavior by setting the following environment variables. An empty value counts as unset, and a value a setting cannot take (a misspelled `true`, a number that is not one) stops Collmbo at startup with a message naming the variable.

- `DEPS_LOG_LEVEL` (Logging level for the libraries Collmbo uses, such as LiteLLM and Slack Bolt. Kept separate because their debug logs can include credentials. Default: `INFO`)
- `FILE_BUCKET` (An Amazon S3 bucket to [keep copies of Slack files](../features/file-input.md#keeping-copies-in-s3) in, so each is downloaded once.)
- `LLM_DROP_PARAMS` (Comma-separated list of parameters to drop when calling LiteLLM. Example: `"temperature"`)
- `LLM_MAX_TOKENS` (The most tokens the model may write in one turn. For some models this includes their thinking. Lower it for a model whose limit is smaller. Default: `8000`)
- `LLM_REASONING_EFFORT` (How much a model that thinks does so before it answers: `low`, `medium`, `high` or another value [LiteLLM takes](https://docs.litellm.ai/docs/reasoning_content) for your model. Not sent unless set, which leaves it to the model. More thinking uses more of `LLM_MAX_TOKENS`.)
- `LLM_TEMPERATURE` (Not sent unless set, which leaves it to the model. Some models take no temperature.)
- `LLM_TIMEOUT_SECONDS` (How long to wait for the model to send the next piece of a reply. A reply that keeps streaming is never cut off.)
- `LOG_LEVEL` (Logging level for Collmbo's own logs, including those of cobito, the package that holds its Slack side. Default: `INFO`)
- `PAUSED_RUN_BUCKET` (An Amazon S3 bucket to keep a reply in while it [waits for an answer to an MCP server's question](../features/mcp-tools.md#questions-from-tools), when the reply does not fit the asking message.)
- `SLACK_STREAM_BUFFER_SIZE` (Markdown characters buffered before each streaming update; larger values mean fewer Slack API calls. Default: `256`)
- `SQS_QUEUE_URL` (An Amazon SQS queue to answer [requests from outside Slack](../features/requests-from-outside-slack.md) from.)
- `SYSTEM_PROMPT_TEMPLATE` (Use `{bot_user_id}` placeholder for the bot's Slack user ID.)

See [`app/env_logic.py`](../../app/env_logic.py) for details.
