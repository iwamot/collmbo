# Requests from Outside Slack

Anything that can send to an Amazon SQS queue can ask Collmbo to answer in a channel, without anyone mentioning it: a scheduled job, an alarm, another agent. Collmbo posts the opening of its answer, streams the reply into the post's thread, and from there the thread is like any other — people reply in it without mentioning Collmbo.

## Usage

Set `SQS_QUEUE_URL` to the queue's URL, along with the AWS credentials Collmbo reads the queue with, the standard SDK way:

```sh
$ cat env
SLACK_APP_TOKEN=xapp-1-...
SLACK_BOT_TOKEN=xoxb-...
OPENAI_API_KEY=sk-...
LLM_MODEL=gpt-5.5
SQS_QUEUE_URL=https://sqs.ap-northeast-1.amazonaws.com/123456789012/collmbo.fifo
AWS_ACCESS_KEY_ID=...
AWS_SECRET_ACCESS_KEY=...

$ docker run -it --env-file ./env ghcr.io/iwamot/collmbo:latest
```

Collmbo then waits for requests on the queue and answers them as they arrive, several at a time. Its AWS credentials need `sqs:ReceiveMessage`, `sqs:DeleteMessage`, and `sqs:ChangeMessageVisibility` on the queue.

## The Queue

Use a FIFO queue. Its message groups keep the requests for one thread in the order they were sent, and its deduplication drops a request sent twice: turn on content-based deduplication, or send a deduplication ID.

Collmbo answers one request in a message group at a time, and the next waits until it is done. Give requests that must follow one another the same group ID, such as the thread they continue, and give a request that starts a thread of its own an ID of its own, so it does not wait behind the others.

Give the queue a dead-letter queue with a `maxReceiveCount`, for requests that keep failing, such as one naming a channel Collmbo is not in.

## The Request

The message body is a JSON object:

```json
{
  "channel": "C0123ABCD",
  "text": "Summarize yesterday's issues in #dev.",
  "title": "Yesterday's issues",
  "thread_ts": "1796208575.627849"
}
```

| Field | Required | Meaning |
|---|---|---|
| `channel` | yes | The channel to answer in. Collmbo needs to be in it. |
| `text` | yes | What Collmbo is asked. The model gets it as a message from nobody in particular, with no name in front. |
| `title` | no | A heading for the opening post. |
| `thread_ts` | no | The thread to answer in. Without one, the answer starts a thread of its own at the top of the channel. |

The opening post is the title in bold, or the text as it came when there is no title, and it stays in the thread as one of Collmbo's own turns. Slack takes about 12,000 characters in one post, so give a longer text a title. The text itself goes to the model whole, and only this once: it is not posted, so later turns in the thread read the opening post alone, which is just the title when there is one.

To send one with the AWS CLI:

```sh
aws sqs send-message --queue-url '<queue-url>' \
  --message-group-id "$(uuidgen)" \
  --message-body '{"channel": "C0123ABCD", "title": "Open issues", "text": "Summarize the open issues in #dev."}'
```

A body that is not such an object is dropped and logged. A request whose opening could not be posted is left for the queue to deliver again; once the opening is posted, the request comes off the queue whether or not the reply succeeds, and a failed reply is reported in the thread as one to a mention is.

With `SQS_QUEUE_URL` set, the default system prompt also tells the model how such a request arrives. A custom `SYSTEM_PROMPT_TEMPLATE` is used as it is, so it should say so too, or the model may take the nameless message for someone's and the opening post for something it wrote.

## Who Can Ask

Anyone who can send to the queue reaches the model, so grant `sqs:SendMessage` only to what should. A request names no Slack user: whoever sends it is no one Slack has verified, so it reaches the model as nobody's, with none of the [MCP tools](mcp-tools.md) a user signs in to, and the reply appears in the thread once it is done rather than streaming for someone. People who reply in the thread afterwards are themselves, as in any thread.
