# ocr-with-lambda-function

OCR and document understanding for **images, scanned PDFs and spreadsheets**, using Claude (Opus or Sonnet, chosen by a feature flag), deployed as an AWS Lambda function.

## What it returns

Every file becomes one Markdown document. Claude classifies each part of the file and the output follows these rules:

| Content | Output |
|---|---|
| Only tables | Markdown tables, nothing else |
| Text (printed, scanned, photographed, handwritten) | Plain Markdown text in reading order |
| Diagram, chart or other structure | The data it encodes (labels, connections, hierarchy, chart values) followed by a **Description** explaining it |
| Mixed | Text and tables, plus a description of the visual parts |
| Nothing readable or describable | `> **Notice:** This content cannot be processed with OCR and LLM-generated content. ...` with the reason |

Spreadsheets (`.xlsx`, `.xlsm`, `.csv`) are converted to Markdown tables locally, one per sheet, with no model call. Pictures embedded in a workbook are sent to Claude.

If Claude can't be reached (rate limit, outage, key or billing problem), pages are read by [AWS Textract](#fallback-to-aws-textract) instead.

Supported: `png`, `jpg`, `gif`, `webp`, `bmp`, `tiff` (multi-page too), `pdf`, `xlsx`, `xlsm`, `csv`.

## Architecture

Clean architecture: dependencies point inward, and the domain has no third-party imports.

```
src/
├── domain/            entities, errors, file-type detection, Markdown composition rules
├── application/       ProcessFileUseCase, FallbackVisionModel, ports (VisionModel, DocumentLoader, FileStorage)
├── infrastructure/    adapters: Claude, Textract, image/PDF/spreadsheet loaders, S3, config, secrets
└── entrypoints/       Lambda handler, local CLI, composition root (bootstrap.py)
requirements.txt       runtime dependencies (bundled into the Lambda zip)
template.yaml          AWS SAM deployment template
scripts/               build_lambda_zip.sh, deploy.sh (used locally and by both CI pipelines)
.github/workflows/     GitHub Actions pipeline
.gitlab-ci.yml         GitLab CI pipeline
```

Lambda handler: `entrypoints.lambda_handler.handler`.

How a file is processed:

1. `detect_file_type` reads the magic bytes (falling back to the extension).
2. The matching `DocumentLoader` splits the file into work items: ready Markdown (spreadsheet cells) or visual inputs (images, PDF page chunks).
3. Visual inputs go to `ClaudeVisionModel` (through `FallbackVisionModel`, which switches to `TextractVisionModel` when Claude fails), in parallel, with a JSON schema (structured output) so every answer has `content_type`, `markdown` and `description`. If a response would exceed the output limit, the PDF chunk is split in half and retried.
4. `compose_markdown` assembles the final document in the original order.

PDFs are sent to Claude natively in chunks of `PDF_PAGES_PER_CHUNK` pages, so no rendering library is needed. Images are rotated upright, flattened, downscaled and re-encoded only when the API would not accept them as they are.

### Claude API usage

- Model from the `OCR_MODEL` flag: `opus` → `claude-opus-5-5` (default), `sonnet` → `claude-sonnet-5-5`. IDs can be overridden with `CLAUDE_OPUS_MODEL_ID` / `CLAUDE_SONNET_MODEL_ID`.
- Streaming with `get_final_message()`, `max_tokens` 64000, `output_config.effort` (default `medium`).
- Server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`): if a model declines for policy reasons, the API retries on Anthropic's recommended fallback model in the same call. Disable with `CLAUDE_ENABLE_FALLBACK=false`. A request declined by every model becomes the "cannot be processed" notice.

### Fallback to AWS Textract

When Claude can't be used, the input is read by AWS Textract instead. On by default (`OCR_FALLBACK=textract`); turn it off with `OCR_FALLBACK=none`.

- **When:** any Claude API failure left after the SDK's own retries: rate limit (429), overloaded (529), server errors, network errors and timeouts, an invalid key, an exhausted credit balance, or a malformed response.
- **Not when:** Claude read the input but declined it or found nothing readable (that is the notice, a result), or its answer was too long (the input is split and sent to Claude again).
- **Cooldown:** after a failure, Claude is skipped for `FALLBACK_COOLDOWN_SECONDS` (default 60) in that Lambda instance, so the remaining pages go straight to Textract instead of each waiting for Claude to fail.
- **Output:** Textract `AnalyzeDocument` with the `TABLES` feature, one page per call: text in reading order and Markdown tables, so content type `text`, `table` or `mixed`. Textract cannot describe diagrams. Segments read this way have `model: "aws-textract"`, which also shows in `models` and in the `ocr-models` S3 metadata.
- **If Textract fails too:** the request fails with both errors (HTTP 503/502; S3 events are retried by Lambda, then sent to the failure queue).
- **Setup and cost:** Textract bills per page. The template grants `textract:AnalyzeDocument`. Set `TEXTRACT_REGION` if your Lambda region has no Textract.

`CLAUDE_ENABLE_FALLBACK` (Claude to another Claude model, on refusals) and `OCR_FALLBACK` (Claude to Textract, on errors) are independent.

## Calling the function

**S3 trigger:** upload to `input/` in the bucket; the results appear at `ocr-output/input/<name>.md` (the document) and `ocr-output/input/<name>.json` (the JSON result below).

**HTTP (Lambda Function URL)**, raw file body:
```
POST <function-url>?filename=invoice.png        body: <file bytes>
→ 200 text/markdown, headers x-ocr-status, x-ocr-content-type
```
or a JSON body `{"filename": "invoice.png", "content_base64": "..."}` or `{"s3_uri": "s3://bucket/key"}`. Add `?format=json` for the JSON result.

**Direct invocation** with the same JSON payloads returns:
```json
{"status": "ok", "filename": "report.pdf", "file_type": "pdf", "content_type": "mixed",
 "markdown": "<the whole document>", "models": ["claude-opus-5-5"],
 "usage": {"input_tokens": 41250, "output_tokens": 6120},
 "segments": [
   {"label": "pages 1-10", "title": null, "content_type": "text", "model": "claude-opus-5-5", "markdown": "..."},
   {"label": "pages 11-20", "title": null, "content_type": "diagram", "model": "claude-opus-5-5", "markdown": "..."}
 ]}
```
`status` is `"unprocessable"` when nothing could be extracted. Errors are raised (`errorType` `VisionModelError`, `UnsupportedFileTypeError`, ...).

## Using it as the parser in a RAG ingestion pipeline

The function is the **parse** step: it turns a raw file into Markdown that your chunker, embedder and vector store already handle.

```
source files → S3 → OCR Lambda (parse) → chunk → embed → vector store
```

Use the result's `segments` as the first level of chunking. They are the file's parts in order (a PDF page range, a sheet, an image), each with its own Markdown, and they never cut a table in half.

| Segment field | Use it for |
|---|---|
| `markdown` | the text to chunk and embed; diagram descriptions included |
| `label` | location for citations: `pages 11-20`, `page 3 of 5`, `sheet 'Q3'`, `embedded image chart.png`, `image`, `csv` |
| `title` | section heading: `Sheet: Q3`, `Embedded image: chart.png` (null for PDFs and images) |
| `content_type` | routing: `table`, `text`, `diagram`, `mixed`; skip `unprocessable` |
| `model` | provenance: the Claude model, `aws-textract` (fallback), or null (converted locally, no model) |

### Option 1: call it from your parser

For pipelines that handle one document at a time (a worker, an Airflow task, a notebook). Pass an S3 URI rather than the bytes, so the request stays small. The caller needs `lambda:InvokeFunction`, and the function needs `s3:GetObject` on the bucket holding the files (the template only grants its own bucket).

```python
import json

import boto3
from botocore.config import Config

# A large PDF can take minutes: wait up to Lambda's 15-minute limit, and don't let the SDK
# retry by itself (a retry would process, and pay for, the same document again).
lambda_client = boto3.client("lambda", config=Config(read_timeout=900, retries={"max_attempts": 0}))
OCR_FUNCTION = "ocr-service-OcrFunction-XXXXXXXX"  # FunctionName in the stack outputs


def to_chunks(result: dict, source: str) -> list[dict]:
    """One chunk per readable segment, with metadata for filtering and citations."""
    if result["status"] == "unprocessable":
        return []  # nothing to index; result["markdown"] holds the notice and the reason
    return [
        {
            "text": segment["markdown"],
            "metadata": {  # plain strings only: some vector stores reject null metadata
                "source": source,
                "location": segment["label"],
                "section": segment["title"] or "",
                "content_type": segment["content_type"],
                "extracted_by": segment["model"] or "local",
                "file_type": result["file_type"],
            },
        }
        for segment in result["segments"]
        if segment["content_type"] != "unprocessable"
    ]


def parse_document(s3_uri: str) -> list[dict]:
    response = lambda_client.invoke(FunctionName=OCR_FUNCTION, Payload=json.dumps({"s3_uri": s3_uri}))
    result = json.loads(response["Payload"].read())
    if "FunctionError" in response:  # e.g. VisionModelError: Claude and Textract both failed
        raise RuntimeError(f"OCR failed for {s3_uri}: {result['errorType']}: {result['errorMessage']}")
    return to_chunks(result, s3_uri)
```

Hand the chunks to your framework:

```python
from langchain_core.documents import Document  # LangChain
docs = [Document(page_content=c["text"], metadata=c["metadata"]) for c in parse_document(uri)]

from llama_index.core import Document  # LlamaIndex
docs = [Document(text=c["text"], metadata=c["metadata"]) for c in parse_document(uri)]
```

Synchronous responses are capped at 6 MB, and the JSON carries the Markdown twice (whole and per segment). For very large files, use option 2.

### Option 2: event-driven batch ingestion

Upload files to `input/`. For each one the function writes `ocr-output/<key>.json`, then `ocr-output/<key>.md`. Have your indexing worker react to new `.json` objects under `ocr-output/` (an S3 event notification to SQS, or an EventBridge rule; add it to `template.yaml` so stack updates keep it) and reuse `to_chunks`:

```python
from urllib.parse import unquote_plus

s3 = boto3.client("s3")


def on_ocr_output(bucket: str, key: str) -> list[dict]:
    key = unquote_plus(key)  # keys in S3 event notifications are URL-encoded
    if not key.endswith(".json") or key.endswith(".error.json"):
        return []  # ".error.json" means the file could never be processed: send it to review
    result = json.loads(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
    source = f"s3://{bucket}/{key.removeprefix('ocr-output/').removesuffix('.json')}"
    return to_chunks(result, source)
```

### Chunking tips

- When a segment is longer than your chunk size, split it with a Markdown-aware splitter and keep tables whole. If a table alone is too long, split it by rows and repeat the header row in every chunk.
- Spreadsheets give one segment per sheet, often large tables: split those by rows the same way.
- `diagram` and `mixed` segments already contain the extracted structure plus the **Description**: embed them as they are.
- Use `source` + `location` as the chunk key, so processing a file again replaces its chunks instead of duplicating them.
- `extracted_by: aws-textract` marks content read by the fallback: text and tables only, no diagram descriptions. Re-run those files later if you want Claude's reading.

## Local development

Python 3.12+.

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
pytest
```

Run a real file through Claude (uses your API key, costs tokens):
```bash
export ANTHROPIC_API_KEY=...
PYTHONPATH=src python -m entrypoints.cli path/to/file.pdf --model sonnet --fallback none
```
`--fallback textract` (the default) also needs AWS credentials, used only if Claude fails.

## Deployment

[`template.yaml`](template.yaml) (AWS SAM) describes the whole stack: S3 bucket with an `input/` trigger, the function, its IAM role, a Function URL, a failure queue and logs.

```bash
bash scripts/build_lambda_zip.sh   # build/ocr-lambda.zip with Linux wheels, from any OS with bash
bash scripts/deploy.sh             # sam deploy (needs AWS_REGION and ANTHROPIC_API_KEY_SECRET_ARN)
```

CI/CD runs the same scripts on both platforms: [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml) for GitHub Actions and [`.gitlab-ci.yml`](.gitlab-ci.yml) for GitLab CI, each with test → build → deploy and AWS access through OIDC.

[DEPLOYMENT_TODO.md](DEPLOYMENT_TODO.md) lists everything to set up: packages and tools, the API key secret, CI variables and the AWS OIDC role, triggers, limits and a smoke test.
