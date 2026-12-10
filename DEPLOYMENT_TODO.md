# Deployment TODO: AWS Lambda

Check each item before going live. Commands are for bash (Linux, macOS, WSL or CI) with the AWS CLI v2.

## 1. Packages to install

Runtime dependencies go in the Lambda artifact, pinned in [`requirements.txt`](requirements.txt):

| Package | Used for | Native code? | Bundle it? |
|---|---|---|---|
| `anthropic` (>=2.19,<3) | Claude Messages API (streaming, structured output, fallbacks) | brings `pydantic-core` and `jiter` (Rust) | **yes** |
| `openpyxl` | reading `.xlsx` / `.xlsm` | no (pure Python, brings `et-xmlfile`) | **yes** |
| `pypdf` | splitting PDFs into page chunks | no (pure Python) | **yes** |
| `pillow` | image conversion, resizing, multi-page TIFF | **yes** (C) | **yes** |
| `boto3` / `botocore` | S3, Secrets Manager, Textract fallback | no | **no**: the Lambda Python runtime includes them |
| `cryptography` (optional, via `pypdf[crypto]`) | AES-encrypted PDFs that have an empty password | yes | only if you need them |

No system packages are needed: no Tesseract, Poppler, Ghostscript or LibreOffice. Claude reads PDFs (scanned or not) natively, so nothing is rasterised in Lambda. The Textract fallback is an AWS API call and needs no extra package either.

Tools for building and deploying (on the build machine or CI runner, not in Lambda):

| Tool | Used by | Install |
|---|---|---|
| Python 3.13 + pip, bash, coreutils | `scripts/build_lambda_zip.sh` | CI images `python:3.13-slim` / `ubuntu-latest` have them |
| AWS SAM CLI | `scripts/deploy.sh` | `pip install aws-sam-cli` |
| cfn-lint | template check in CI | `pip install cfn-lint` |
| AWS CLI v2 | manual steps below (secret, smoke test) | [AWS CLI install guide](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) |

For local development and tests: `pip install -r requirements-dev.txt` (adds `boto3` and `pytest`), Python 3.12 or newer.

- [ ] Build the artifact with `scripts/build_lambda_zip.sh`, never with a plain `pip install -t` on Windows. Windows pip installs `win_amd64` wheels for `pillow`, `pydantic-core` and `jiter`, and Lambda then fails with `ImportError` (for example `No module named 'pydantic_core._pydantic_core'`). The script always downloads Linux (manylinux) wheels.
- [ ] Keep the build Python version equal to the Lambda runtime (default `3.13`) and the wheel architecture equal to the function architecture (`x86_64` or `arm64`).

## 2. Store the Anthropic API key

- [ ] Create the secret (raw key, or JSON `{"ANTHROPIC_API_KEY": "..."}`):
  ```bash
  aws secretsmanager create-secret --name ocr/anthropic-api-key --secret-string "$ANTHROPIC_API_KEY"
  ```
- [ ] Note its ARN. The function reads it through `ANTHROPIC_API_KEY_SECRET_ID` once per cold start.
- [ ] Do not put the key itself in a Lambda environment variable, a CI variable or the repository.

## 3. Deploy

The deployment template is [`template.yaml`](template.yaml) (AWS SAM). It creates the S3 bucket and its `input/` trigger, the function, its IAM role, a Function URL (IAM auth), a failure queue and a log group. No Docker is needed.

From a shell (Linux, macOS, WSL):
```bash
bash scripts/build_lambda_zip.sh        # build/ocr-lambda.zip, about 15 MB
export AWS_REGION=us-east-1 ANTHROPIC_API_KEY_SECRET_ARN=arn:aws:secretsmanager:...
bash scripts/deploy.sh                  # sam deploy; prints the stack outputs
```
Options: `STACK_NAME` (lowercase, default `ocr-service`), `OCR_MODEL`, `CLAUDE_EFFORT`, `ARTIFACT_BUCKET` (otherwise SAM creates a managed bucket for the upload), `ARCH=aarch64` for the build if you also switch the template to `arm64`.

Do not run `sam build`: the template points at the prebuilt zip.

## 4. CI/CD: GitHub Actions and GitLab CI

Both pipelines do the same thing with the same scripts: **test** (pytest, cfn-lint) → **build** (zip as a pipeline artifact) → **deploy** (default branch only).

| | GitHub | GitLab |
|---|---|---|
| File | [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml) | [`.gitlab-ci.yml`](.gitlab-ci.yml) |
| Runs on | pushes to `main`, pull requests, manual dispatch | merge requests and branch pushes |
| Deploy | automatic on `main`, in the `production` environment (add required reviewers there for an approval step) | manual job on the default branch, `production` environment |
| Settings | Settings → Secrets and variables → Actions → **Variables** | Settings → CI/CD → **Variables** |
| AWS auth | OIDC (`id-token: write`), no stored keys | OIDC (`id_tokens`), or access-key variables |

Variables (same names on both):

| Variable | Required | Value |
|---|---|---|
| `AWS_ROLE_ARN` | yes (or access keys on GitLab) | deploy role, see below |
| `AWS_REGION` | yes | e.g. `us-east-1` |
| `ANTHROPIC_API_KEY_SECRET_ARN` | yes | ARN from step 2 (an ARN, not the key) |
| `STACK_NAME` | no | default `ocr-service` |
| `OCR_MODEL` | no | `opus` (default) or `sonnet` |
| `CLAUDE_EFFORT` | no | default `medium` |
| `OCR_FALLBACK` | no | `textract` (default) or `none` |
| `ARTIFACT_BUCKET` | no | existing bucket for the zip upload |

- [ ] Create an IAM OIDC identity provider in the AWS account:
  - GitHub: URL `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`
  - GitLab: URL `https://gitlab.com` (or your self-managed GitLab URL), audience `sts.amazonaws.com`
- [ ] Create the deploy role with a trust policy for `sts:AssumeRoleWithWebIdentity`, limited to your repository and branch:
  - GitHub condition: `token.actions.githubusercontent.com:sub` = `repo:<owner>/<repo>:environment:production`
  - GitLab condition: `gitlab.com:sub` = `project_path:<group>/<project>:ref_type:branch:ref:main`
- [ ] Give the deploy role what the stack needs: CloudFormation on the stack (and on `aws-sam-cli-managed-default` if you use the SAM-managed bucket), `s3:*Object` on the artifact bucket, Lambda, IAM role creation for the function role (`iam:CreateRole`, `iam:PutRolePolicy`, `iam:AttachRolePolicy`, `iam:PassRole`, ... scoped to the stack's roles), S3 bucket, SQS and CloudWatch Logs management.
- [ ] GitLab only: protect the default branch and mark the variables **protected**, so only default-branch pipelines can deploy.
- [ ] GitHub only: the workflow deploys on `main`; rename the branch filter if your default branch differs.

## 5. Lambda function settings (manual deployment without the template)

- [ ] Runtime `python3.13` (or a newer Python runtime, rebuilding with the matching `PYTHON_VERSION`)
- [ ] Handler `entrypoints.lambda_handler.handler`
- [ ] Memory 2048 MB (image and PDF handling happen in memory; more memory also means more CPU)
- [ ] Timeout 900 s (large PDFs need several model calls)
- [ ] Architecture matching the build (`x86_64` default)

```bash
aws lambda create-function --function-name ocr-service \
  --runtime python3.13 --handler entrypoints.lambda_handler.handler \
  --memory-size 2048 --timeout 900 --architectures x86_64 \
  --role arn:aws:iam::<account>:role/<ocr-lambda-role> \
  --zip-file fileb://build/ocr-lambda.zip \
  --environment 'Variables={OCR_MODEL=opus,ANTHROPIC_API_KEY_SECRET_ID=<secret-arn>}'
```

## 6. Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `OCR_MODEL` | `opus` | **Model feature flag**: `opus` or `sonnet` |
| `CLAUDE_OPUS_MODEL_ID` | `claude-opus-5-5` | model behind `opus` |
| `CLAUDE_SONNET_MODEL_ID` | `claude-sonnet-5-5` | model behind `sonnet` |
| `ANTHROPIC_API_KEY_SECRET_ID` | none | Secrets Manager name or ARN of the API key (**required in AWS**) |
| `CLAUDE_EFFORT` | `medium` | `low` / `medium` / `high` / `xhigh` / `max` |
| `CLAUDE_ENABLE_FALLBACK` | `true` | retry policy refusals on Anthropic's recommended fallback model |
| `OCR_FALLBACK` | `textract` | what reads the input when Claude fails: `textract` or `none` |
| `FALLBACK_COOLDOWN_SECONDS` | `60` | after a Claude failure, skip Claude for this long (0 = try Claude every time) |
| `TEXTRACT_REGION` | Lambda region | region for Textract calls, if the function's region has no Textract |
| `CLAUDE_MAX_OUTPUT_TOKENS` | `64000` | output cap per model call |
| `CLAUDE_TIMEOUT_SECONDS` | `600` | HTTP timeout per call |
| `CLAUDE_MAX_RETRIES` | `2` | SDK retries for 429/5xx/network errors |
| `MAX_CONCURRENCY` | `4` | parallel model calls per file (keep within your Anthropic rate limits) |
| `PDF_PAGES_PER_CHUNK` | `10` | pages per model call |
| `PDF_MAX_CHUNK_BYTES` | `20000000` | bytes per PDF chunk (API request limit is 32 MB after base64) |
| `MAX_PAGES` | `200` | page / embedded-image limit per file |
| `MAX_INPUT_BYTES` | `50000000` | file size limit |
| `IMAGE_MAX_LONG_EDGE` | `2576` | images are downscaled to this long edge |
| `IMAGE_MAX_BYTES` | `3750000` | images are re-encoded under this size |
| `OUTPUT_BUCKET` | input bucket | where S3-triggered results go |
| `OUTPUT_PREFIX` | `ocr-output/` | key prefix of results |
| `LOG_LEVEL` | `INFO` | log level |

- [ ] Switching the model: set `OCR_MODEL` (CI variable or `OCR_MODEL=sonnet bash scripts/deploy.sh`) and redeploy. A manual change in the Lambda console also works, but the next deployment resets it. With the CLI, `update-function-configuration --environment` **replaces all variables**, so pass the full set.

## 7. IAM permissions of the function

The template creates these; set them yourself only for a manual deployment.

- [ ] `AWSLambdaBasicExecutionRole` (CloudWatch Logs)
- [ ] `secretsmanager:GetSecretValue` on the API key secret (plus `kms:Decrypt` if it uses a customer-managed KMS key)
- [ ] `s3:GetObject` on the input prefix and `s3:PutObject` on the output prefix (S3 mode, or `s3_uri` requests)
- [ ] `sqs:SendMessage` on the failure queue, if you configure one
- [ ] `textract:AnalyzeDocument` (resource `*`; Textract has no resource-level permissions), unless `OCR_FALLBACK=none`

## 8. Triggers

- [ ] **S3 (asynchronous, recommended for large files).** Event `s3:ObjectCreated:*` with a prefix filter such as `input/`. The result is written to `<OUTPUT_PREFIX><key>.md`; files that can never be processed get `<OUTPUT_PREFIX><key>.error.json`. Keep the output prefix outside the trigger filter (the code also skips keys under `OUTPUT_PREFIX`, to avoid loops).
- [ ] **Failure handling.** Set an on-failure destination (SQS or SNS) for async invocations; model outages are raised so Lambda retries them (2 retries by default).
- [ ] **HTTP: use a Lambda Function URL**, with `AuthType AWS_IAM` (callers sign with SigV4 and need `lambda:InvokeFunctionUrl`). Do not put it behind API Gateway for anything but small images: API Gateway times out after about 29-30 s, while a PDF can take minutes.
- [ ] **Direct invocation** (`aws lambda invoke`, Step Functions): returns JSON; errors are raised with their type name (`UnsupportedFileTypeError`, `VisionModelError`, ...) for retry/catch rules.

## 9. Network

- [ ] Outbound HTTPS to `api.anthropic.com` is required. Outside a VPC this works by default. Inside a VPC, add a NAT gateway (or an egress proxy): Lambda in a private subnet has no internet access.
- [ ] The Textract fallback calls `textract.<region>.amazonaws.com`. Inside a VPC, the NAT gateway covers it, or add a Textract interface VPC endpoint.

## 10. Limits to know

- [ ] Synchronous invocations (HTTP, direct) accept at most **6 MB** of payload, so about 4.5 MB of base64 file. For bigger files, upload to S3 and send `{"s3_uri": "s3://..."}` or use the S3 trigger.
- [ ] Synchronous responses are also capped at 6 MB. Very large spreadsheets produce large Markdown: use the S3 trigger for those.
- [ ] Lambda stops at 15 minutes. With the defaults, a 200-page PDF is 20 model calls, 4 at a time. Raise `MAX_CONCURRENCY` or lower `MAX_PAGES` to match your files.
- [ ] Not supported: legacy `.xls` (convert to `.xlsx`), password-protected PDFs, `.docx`. EMF/WMF pictures inside workbooks are skipped (Pillow can only render them on Windows). Charts drawn natively by Excel are not images and are not described; only their cell data is.

## 11. Cost and rate-limit controls

- [ ] Set **reserved concurrency** on the function so a burst of uploads cannot exceed your Anthropic rate limits (each invocation runs up to `MAX_CONCURRENCY` model calls).
- [ ] `sonnet` costs half of `opus` per token ($2/$10 vs $4/$20 per million input/output tokens). Spreadsheet cells are converted locally and cost nothing; only images and PDFs call the model.
- [ ] Watch token usage: every result has `usage` (JSON responses) and the logs record input/output tokens per file.
- [ ] Textract (fallback) bills per page and has a per-second request quota for `AnalyzeDocument` per account and region. Each invocation sends up to `MAX_CONCURRENCY` pages at a time; the client retries throttled calls, but raise the quota in Service Quotas if many invocations may fall back at once.

## 12. Observability

- [ ] CloudWatch alarm on the function's `Errors` and `Throttles` metrics, and on messages in the failure queue.
- [ ] A metric filter on the log message `falling back to aws-textract`, to know when Claude is failing (rate limits, credit balance, key).
- [ ] Log retention (the template sets 30 days).
- [ ] File contents are never logged; filenames and token counts are.

## 13. Smoke test after deploying

```bash
# S3 trigger
aws s3 cp sample.pdf s3://<bucket>/input/sample.pdf
aws s3 cp s3://<bucket>/ocr-output/input/sample.pdf.md -   # after the function finishes

# Direct invocation with an S3 object
aws lambda invoke --function-name <function-name> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"s3_uri": "s3://<bucket>/input/sample.pdf"}' out.json && cat out.json
```

The bucket and function names are in the stack outputs that `scripts/deploy.sh` prints.

To test the fallback, give a test copy of the function `CLAUDE_OPUS_MODEL_ID=not-a-model` (the Claude API answers 404) and check that `models` in the result lists `aws-textract`.

Check: a table-only file returns only Markdown tables; a scanned letter returns plain text; a diagram returns its extracted structure followed by a **Description**; a blank image returns the "cannot be processed with OCR and LLM-generated content" notice.
