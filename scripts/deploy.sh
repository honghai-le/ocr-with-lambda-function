#!/usr/bin/env bash
# Deploy build/ocr-lambda.zip with template.yaml using the AWS SAM CLI.
# Used by .github/workflows/ci-cd.yml and .gitlab-ci.yml; also works from a Linux, macOS or WSL shell.
# Run scripts/build_lambda_zip.sh first.
#
# Required:
#   ANTHROPIC_API_KEY_SECRET_ARN  Secrets Manager ARN of the Anthropic API key
#   AWS_REGION                    target region (AWS_DEFAULT_REGION also works)
#   AWS credentials               any method the AWS SDK accepts: OIDC role, profile, access keys
# Optional:
#   STACK_NAME       CloudFormation stack name, lowercase       (default ocr-service)
#   OCR_MODEL        model feature flag: opus | sonnet           (default opus)
#   CLAUDE_EFFORT    low | medium | high | xhigh | max           (default medium)
#   OCR_FALLBACK     textract | none: used when Claude fails     (default textract)
#   CONTENT_ROUTING  auto | off: read text pages locally         (default auto)
#   CHART_FORMAT     table | chartjs: workbook chart output      (default table)
#   ARTIFACT_BUCKET  existing S3 bucket for the uploaded zip     (default: bucket managed by SAM)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ZIP_PATH="$ROOT/build/ocr-lambda.zip"
STACK_NAME="${STACK_NAME:-ocr-service}"
OCR_MODEL="${OCR_MODEL:-opus}"
CLAUDE_EFFORT="${CLAUDE_EFFORT:-medium}"
OCR_FALLBACK="${OCR_FALLBACK:-textract}"
CONTENT_ROUTING="${CONTENT_ROUTING:-auto}"
CHART_FORMAT="${CHART_FORMAT:-table}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-}}"

fail() { echo "deploy: $*" >&2; exit 1; }

[[ -f "$ZIP_PATH" ]] || fail "missing $ZIP_PATH; run scripts/build_lambda_zip.sh first"
[[ -n "${ANTHROPIC_API_KEY_SECRET_ARN:-}" ]] || fail "set ANTHROPIC_API_KEY_SECRET_ARN"
[[ -n "$REGION" ]] || fail "set AWS_REGION"
[[ "$STACK_NAME" =~ ^[a-z0-9][a-z0-9-]*$ ]] || fail "STACK_NAME must be lowercase letters, digits and dashes"
command -v sam >/dev/null || fail "AWS SAM CLI not found; install it with: pip install aws-sam-cli"

args=(
  --template-file "$ROOT/template.yaml"
  --stack-name "$STACK_NAME"
  --region "$REGION"
  --capabilities CAPABILITY_IAM CAPABILITY_AUTO_EXPAND
  --no-confirm-changeset
  --no-fail-on-empty-changeset
  --parameter-overrides
  "OcrModel=$OCR_MODEL"
  "ClaudeEffort=$CLAUDE_EFFORT"
  "OcrFallback=$OCR_FALLBACK"
  "ContentRouting=$CONTENT_ROUTING"
  "ChartFormat=$CHART_FORMAT"
  "AnthropicApiKeySecretArn=$ANTHROPIC_API_KEY_SECRET_ARN"
)
if [[ -n "${ARTIFACT_BUCKET:-}" ]]; then
  args+=(--s3-bucket "$ARTIFACT_BUCKET" --s3-prefix "$STACK_NAME")
else
  args+=(--resolve-s3)
fi

echo "Deploying stack $STACK_NAME to $REGION (OCR_MODEL=$OCR_MODEL, CLAUDE_EFFORT=$CLAUDE_EFFORT, OCR_FALLBACK=$OCR_FALLBACK, CONTENT_ROUTING=$CONTENT_ROUTING)"
sam deploy "${args[@]}"
sam list stack-outputs --stack-name "$STACK_NAME" --region "$REGION" --output table
