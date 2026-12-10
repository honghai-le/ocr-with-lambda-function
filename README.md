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

Supported: `png`, `jpg`, `gif`, `webp`, `bmp`, `tiff` (multi-page too), `pdf`, `xlsx`, `xlsm`, `csv`.

## Architecture

Clean architecture: dependencies point inward, and the domain has no third-party imports.

```
src/
├── domain/            entities, errors, file-type detection, Markdown composition rules
├── application/       ProcessFileUseCase + ports (VisionModel, DocumentLoader, FileStorage)
├── infrastructure/    adapters: Claude client, image/PDF/spreadsheet loaders, S3, config, secrets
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
3. Visual inputs go to `ClaudeVisionModel`, in parallel, with a JSON schema (structured output) so every answer has `content_type`, `markdown` and `description`. If a response would exceed the output limit, the PDF chunk is split in half and retried.
4. `compose_markdown` assembles the final document in the original order.

PDFs are sent to Claude natively in chunks of `PDF_PAGES_PER_CHUNK` pages, so no rendering library is needed. Images are rotated upright, flattened, downscaled and re-encoded only when the API would not accept them as they are.

### Claude API usage

- Model from the `OCR_MODEL` flag: `opus` → `claude-opus-5-5` (default), `sonnet` → `claude-sonnet-5-5`. IDs can be overridden with `CLAUDE_OPUS_MODEL_ID` / `CLAUDE_SONNET_MODEL_ID`.
- Streaming with `get_final_message()`, `max_tokens` 64000, `output_config.effort` (default `medium`).
- Server-side refusal fallback (`fallbacks: "default"`, beta `server-side-fallback-2026-07-01`): if a model declines for policy reasons, the API retries on Anthropic's recommended fallback model in the same call. Disable with `CLAUDE_ENABLE_FALLBACK=false`. A request declined by every model becomes the "cannot be processed" notice.

## Calling the function

**S3 trigger:** upload to `input/` in the bucket; the result appears at `ocr-output/input/<name>.md`.

**HTTP (Lambda Function URL)**, raw file body:
```
POST <function-url>?filename=invoice.png        body: <file bytes>
→ 200 text/markdown, headers x-ocr-status, x-ocr-content-type
```
or a JSON body `{"filename": "invoice.png", "content_base64": "..."}` or `{"s3_uri": "s3://bucket/key"}`. Add `?format=json` for the JSON result.

**Direct invocation** with the same JSON payloads returns:
```json
{"status": "ok", "filename": "...", "file_type": "pdf", "content_type": "mixed",
 "markdown": "...", "models": ["claude-opus-5-5"],
 "usage": {"input_tokens": 0, "output_tokens": 0}, "segments": [...]}
```
`status` is `"unprocessable"` when nothing could be extracted.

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
PYTHONPATH=src python -m entrypoints.cli path/to/file.pdf --model sonnet
```

## Deployment

[`template.yaml`](template.yaml) (AWS SAM) describes the whole stack: S3 bucket with an `input/` trigger, the function, its IAM role, a Function URL, a failure queue and logs.

```bash
bash scripts/build_lambda_zip.sh   # build/ocr-lambda.zip with Linux wheels, from any OS with bash
bash scripts/deploy.sh             # sam deploy (needs AWS_REGION and ANTHROPIC_API_KEY_SECRET_ARN)
```

CI/CD runs the same scripts on both platforms: [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml) for GitHub Actions and [`.gitlab-ci.yml`](.gitlab-ci.yml) for GitLab CI, each with test → build → deploy and AWS access through OIDC.

[DEPLOYMENT_TODO.md](DEPLOYMENT_TODO.md) lists everything to set up: packages and tools, the API key secret, CI variables and the AWS OIDC role, triggers, limits and a smoke test.
