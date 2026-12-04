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

## Keeping copies in S3

Collmbo sends the model the whole thread on every reply, so it downloads a thread's files again each time. Set `FILE_BUCKET` to an Amazon S3 bucket's name, along with the AWS credentials Collmbo uses it with, the standard SDK way, to have Collmbo keep a copy of each file there and download it only once. Files whose content can change without a new file ID, such as snippets, still come from Slack every time. A file deleted in Slack leaves the thread, so its copy is no longer sent.

Make the bucket private, and let it remove the copies after a week:

```sh
aws s3 mb 's3://<bucket>' --region '<region>'
aws s3api put-bucket-lifecycle-configuration --bucket '<bucket>' \
  --lifecycle-configuration '{"Rules":[{"ID":"expire-slack-files","Filter":{"Prefix":"slack-files/"},"Status":"Enabled","Expiration":{"Days":7}}]}'
```

The bucket then holds copies of the files, apart from Slack's own retention and deletion. Collmbo keeps them under `slack-files/<team ID>/<file ID>/<file name>`. Its AWS credentials need `s3:PutObject` and `s3:GetObject` on `arn:aws:s3:::<bucket>/slack-files/*`, and `s3:ListBucket` on `arn:aws:s3:::<bucket>` for the prefix `slack-files/`, without which S3 answers a file not kept yet with an error that Collmbo logs.

A copy that cannot be read or kept is logged and costs only a download from Slack; it never fails or delays a reply.

## File names in the text

A reply names the files it shows in its text, as `[file: chart.png]`, or `[file: Weekly report (sample.csv)]` when someone gave the file a title of its own. The name reaches the model whether or not the file's bytes do: one of a modality not allowed, one over its size limit, one trimmed by the payload budget, or one an app uploaded is still named.
