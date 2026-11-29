# File Input

Files people upload to the Slack thread reach the model as part of the conversation: images, documents, and videos.

## Usage

1. Set a model that accepts the file types you want in the environment variable `LLM_MODEL`.
2. Set the modalities to accept in the environment variable `FILE_INPUT_MODALITIES`, as a comma-separated list of `image`, `document`, and `video`. It is empty by default, which turns file input off.
3. Run Collmbo. It needs the `files:read` scope, which [the app manifest](../../manifest.yml) includes.
4. Upload your file(s) and send a message in Slack.

```sh
$ cat env
SLACK_APP_TOKEN=xapp-1-...
SLACK_BOT_TOKEN=xoxb-...
ANTHROPIC_API_KEY=sk-ant-...
LLM_MODEL=claude-opus-4-8
FILE_INPUT_MODALITIES=image,document

$ docker run -it --env-file ./env ghcr.io/iwamot/collmbo:latest
```

Allow only the modalities your model accepts. A value naming anything other than `image`, `document`, or `video` stops Collmbo at startup.

> ![Image input example](https://github.com/user-attachments/assets/41e11441-230e-41db-8cae-efe5fd9dd426)

## Supported files

| Modality | Formats | Files | Per-file size |
|---|---|---|---|
| `image` | PNG, JPEG, GIF, WebP | 20 | 3,932,160 bytes |
| `document` | PDF, CSV, DOC, DOCX, XLS, XLSX, HTML, TXT, Markdown | 5 | 4,500,000 bytes |
| `video` | MKV, MOV, MP4, WebM, FLV, MPEG, WMV, 3GP | 1 | 18,750,000 bytes |

The limits are what Amazon Bedrock accepts, the strictest of its model families for each modality:

- **image**: Anthropic models cap an image's base64 form at 5 MiB, which 3,932,160 raw bytes encode to exactly.
- **document**: Bedrock Converse takes at most 5 documents per request, of at most 4,500,000 bytes each.
- **video**: Amazon Nova takes one video per request, and caps its base64 form at 25,000,000 bytes, which 18,750,000 raw bytes encode to exactly.

Collmbo takes files only from people's posts, not from apps' or its own. When a thread holds more files of a modality than its limit, the newest ones are used. A file over its size limit is skipped before it is downloaded.

## Payload budget

One request stays under **30,000,000 bytes**, text and encoded files together; Bedrock Converse refuses a request past 32,000,000. A thread over the budget is trimmed from its oldest end, an attachment at a time: the oldest message gives up its last attachment, then the rest of them backwards, then itself, and only then does the next-oldest message give up anything. The newest message is never dropped, and nothing is announced in the thread.

## File names in the text

A reply names the files it shows in its text, as `[file: chart.png]`, or `[file: Weekly report (sample.csv)]` when someone gave the file a title of its own. The name reaches the model whether or not the file's bytes do: one of a modality not allowed, one over its size limit, one trimmed by the payload budget, or one an app uploaded is still named.
