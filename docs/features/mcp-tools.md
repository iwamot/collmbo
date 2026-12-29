# MCP Tools

Collmbo can integrate with MCP servers using streamable HTTP transport.

Each server in [`config/mcp.yml`](../../config/mcp.yml) declares an `auth_type`:

- `none`: No authentication. Available to all users.
- `bearer`: A static token that Collmbo sends as an `Authorization: Bearer`
  header. Shared by all users. See [Bearer Token MCP Servers](#bearer-token-mcp-servers).
- `user_federation`: Per-user OAuth via AgentCore Identity. Each user signs in
  from the Home tab. See [OAuth MCP Servers](#oauth-mcp-servers).

## Usage

1. Edit [`config/mcp.yml`](../../config/mcp.yml).
2. Run Collmbo.
3. Check the Home tab in Slack to view available MCP servers.
4. Send a message in Slack that triggers tool execution.

## Bearer Token MCP Servers

For an MCP server that authenticates with a static bearer token, set
`auth_type: bearer` and name the environment variable that holds the token via
`token_env`. The token itself is never stored in `config/mcp.yml`.

```yaml
servers:
  - name: Context7
    url: https://mcp.context7.com/mcp
    auth_type: bearer
    token_env: CONTEXT7_TOKEN
```

```sh
CONTEXT7_TOKEN=...
```

Collmbo sends the token as `Authorization: Bearer <token>` on every request to
that server.

If the named environment variable is unset, the server is skipped with a
warning. Because the token belongs to Collmbo rather than an individual user,
these servers are available to all users.

## Files from Tools

By default, the model gets a tool result as text, and a note in place of each image, audio, or embedded resource it cannot read. To also post those to the Slack thread as files, set `upload_files: true` on the server. It works with every `auth_type`.

```yaml
servers:
  - name: Charts
    url: https://charts.example.com/mcp
    auth_type: none
    upload_files: true
```

Every image, audio, and embedded resource (text or binary) in the server's tool results is then posted to the thread, under the last part of the resource's URI or a name from its media type, and the note tells the model where it went. Text resources still reach the model as text too. Resource links and empty content are not posted.

A link to a resource reaches the model as its title or name, URI, and description. Structured content reaches it as JSON when the result holds no text.

## Questions from Tools

An MCP server can stop a tool call to ask the user something first (elicitation, in protocol 2026-07-28): a form to fill in, or a web page to open, such as a sign-in. Collmbo asks it in the thread, in a message that names the server, and the reply waits until someone in the thread answers. It then goes on from the tool call, with the answer.

- **Forms**: each field gets an input that fits it: Yes and No for a boolean, a select for options (two or more, a multi-select), a date or date-and-time picker, and a text input for other text and for numbers. A required field says so in its label, and the hint under a field says what it accepts. **Send** checks every field against what the server asked for, and shows what to fix instead of sending. **Decline** and **Cancel** answer without the form.
- **Web pages**: the message shows the URL and the domain it opens. **Approve** tells the server the user agreed to open it; **Reject** and **Cancel** tell it they did not.
- **Dates and times**: Slack shows a date and time in each viewer's own time zone, so a time is sent in the time zone of whoever pressed Send, with its offset.

Once someone answers, the message records the answer and who gave it, and its buttons go. The reply goes on as the one who asked: in a DM, with their own OAuth servers.

A question Collmbo cannot show in full is not asked, and the model is told why instead: a select with more than 100 options, a field of a kind Slack has no input for, more fields than one message holds, a URL too long to show whole, or input other than elicitation.

The waiting reply is kept in the asking message's metadata, which holds about 4 KB. A reply that does not fit (one that read long tool results, say) needs `PAUSED_RUN_BUCKET`, an Amazon S3 bucket's name, to be kept in; without it, the model is told the question could not be asked. Make the bucket private, and let it remove the replies nobody answered:

```sh
aws s3 mb 's3://<bucket>' --region '<region>'
aws s3api put-bucket-lifecycle-configuration --bucket '<bucket>' \
  --lifecycle-configuration '{"Rules":[{"ID":"expire-paused-runs","Filter":{"Prefix":"paused-runs/"},"Status":"Enabled","Expiration":{"Days":7}}]}'
```

Collmbo keeps them under `paused-runs/`, and its AWS credentials need `s3:PutObject` and `s3:GetObject` on `arn:aws:s3:::<bucket>/paused-runs/*`. A reply kept there holds the conversation's tool calls and results.

## OAuth MCP Servers

If you will use MCP Servers with OAuth authentication, you need:

### AWS Credentials

AWS credentials are required for AgentCore Identity integration. You can authenticate using:

```sh
# Option 1: Access keys (for testing)
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...

# Option 2: IAM roles (recommended for production)
# Use IAM roles (e.g., attached to EC2 instance, ECS task, etc.)
```

### OAuth Callback App

Deploy the [oauth-callback-app](../../oauth-callback-app/) to handle OAuth callbacks with user verification. See [oauth-callback-app/README.md](../../oauth-callback-app/README.md) for setup instructions.

### AgentCore Identity Configuration

[Configure credential provider(s) in Amazon Bedrock AgentCore Identity](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/resource-providers.html).

> [!CAUTION]
> **Security Note:** Access tokens are temporarily stored in memory during use. Do not share your Collmbo instance with untrusted parties, as they may be able to access authenticated resources on behalf of users.

## Try this Feature

```sh
$ cat config/mcp.yml
workload_name: Collmbo
auth_session_duration_minutes: 30
agentcore_region: us-west-2
oauth_callback_url: https://abc123.lambda-url.us-west-2.on.aws/callback
servers:
  - name: AWS Knowledge
    url: https://knowledge-mcp.global.api.aws
    auth_type: none
  - name: GitHub
    url: https://api.githubcopilot.com/mcp/
    auth_type: user_federation
    scopes:
      - repo
      - read:packages
      - read:org
    agentcore_provider: github

$ cat env
SLACK_APP_TOKEN=xapp-1-...
SLACK_BOT_TOKEN=xoxb-...
OPENAI_API_KEY=sk-...
LLM_MODEL=gpt-5.5

# AWS credentials for OAuth MCP servers (GitHub example above)
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...

$ docker run -it --env-file ./env -v ./config:/app/config ghcr.io/iwamot/collmbo:latest
```

`workload_name` will be used as a name for [AgentCore Identity workload](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/creating-agent-identities.html).
