"""AWS Lambda entrypoint. Handler setting: entrypoints.lambda_handler.handler

Three ways to call it:
- S3 trigger: each uploaded object is processed; "<OUTPUT_PREFIX><key>.md" (the document)
  and "<OUTPUT_PREFIX><key>.json" (the JSON result with per-segment Markdown) are written.
- HTTP (Lambda Function URL or API Gateway): returns the Markdown (or JSON with ?format=json).
- Direct invocation (SDK, Step Functions): returns a JSON result; errors raise.
"""

from __future__ import annotations

import json
import logging
from pathlib import PurePosixPath
from typing import Any

from application.ports import ObjectLocation
from domain.errors import (
    DocumentReadError,
    DocumentTooLargeError,
    InvalidInputError,
    OcrError,
    UnsupportedFileTypeError,
    VisionModelError,
)
from domain.models import SourceFile
from entrypoints.bootstrap import Container, get_container
from entrypoints.presenter import result_models, result_status, result_to_dict
from entrypoints.events import (
    FileRequest,
    InlineFile,
    is_http_event,
    is_s3_event,
    parse_http_request,
    parse_payload,
    s3_event_locations,
)

logger = logging.getLogger(__name__)

# Errors caused by the file itself: retrying the same file cannot succeed.
_FILE_ERRORS = (InvalidInputError, UnsupportedFileTypeError, DocumentTooLargeError, DocumentReadError)
_HTTP_STATUS = {
    InvalidInputError: 400,
    DocumentTooLargeError: 413,
    UnsupportedFileTypeError: 415,
    DocumentReadError: 422,
}


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    container = get_container()
    logging.getLogger().setLevel(container.settings.log_level)

    if is_s3_event(event):
        return _handle_s3_event(event, container)
    if is_http_event(event):
        return _handle_http(event, container)
    return _handle_direct(event, container)


def _load_source(request: FileRequest, container: Container) -> SourceFile:
    if isinstance(request, InlineFile):
        if len(request.data) > container.settings.max_input_bytes:
            raise DocumentTooLargeError("The file exceeds the configured size limit.")
        return SourceFile(request.filename, request.data)
    data = container.storage.read(request, max_bytes=container.settings.max_input_bytes)
    return SourceFile(PurePosixPath(request.key).name, data)


def _handle_direct(event: dict[str, Any], container: Container) -> dict[str, Any]:
    source = _load_source(parse_payload(event), container)
    return result_to_dict(container.process_file.execute(source))


def _handle_http(event: dict[str, Any], container: Container) -> dict[str, Any]:
    try:
        request = parse_http_request(event)
        result = container.process_file.execute(_load_source(request.file, container))
    except OcrError as exc:
        return _http_error(exc)
    except Exception:
        logger.exception("Unexpected error while processing an HTTP request")
        return _json_response(500, {"error": {"type": "InternalError", "message": "Internal error."}})

    if request.wants_json:
        return _json_response(200, result_to_dict(result))
    return {
        "statusCode": 200,
        "headers": {
            "content-type": "text/markdown; charset=utf-8",
            "x-ocr-status": result_status(result),
            "x-ocr-content-type": result.content_type.value,
        },
        "body": result.markdown,
    }


def _http_error(exc: OcrError) -> dict[str, Any]:
    if isinstance(exc, VisionModelError):
        status = 503 if exc.retryable else 502
        logger.error("Vision model error: %s", exc)
    else:
        status = next((code for cls, code in _HTTP_STATUS.items() if isinstance(exc, cls)), 500)
        logger.warning("Request rejected (%d): %s", status, exc)
    return _json_response(status, {"error": {"type": type(exc).__name__, "message": str(exc)}})


def _json_response(status: int, body: dict[str, Any]) -> dict[str, Any]:
    return {
        "statusCode": status,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False),
    }


def _handle_s3_event(event: dict[str, Any], container: Container) -> dict[str, Any]:
    settings = container.settings
    outcomes = []
    for location in s3_event_locations(event):
        output_bucket = settings.output_bucket or location.bucket
        if output_bucket == location.bucket and location.key.startswith(settings.output_prefix):
            logger.info("Skipping %s: it is inside the output prefix", location.key)
            continue
        output_key = f"{settings.output_prefix}{location.key}"
        try:
            result = container.process_file.execute(_load_source(location, container))
        except _FILE_ERRORS as exc:
            # Record why, instead of letting Lambda retry a file that will never work.
            logger.warning("Cannot process s3://%s/%s: %s", location.bucket, location.key, exc)
            error = {"source": f"s3://{location.bucket}/{location.key}", "type": type(exc).__name__, "message": str(exc)}
            container.storage.write(
                ObjectLocation(output_bucket, f"{output_key}.error.json"),
                json.dumps(error, ensure_ascii=False).encode("utf-8"),
                content_type="application/json",
            )
            outcomes.append({"key": location.key, "status": "error", "error": type(exc).__name__})
            continue
        # VisionModelError and unexpected errors propagate so Lambda's async retries
        # and the configured failure destination (DLQ) handle them.

        metadata = {
            "ocr-status": result_status(result),
            "ocr-content-type": result.content_type.value,
            "ocr-models": ",".join(result_models(result)),
        }
        # JSON first: a consumer that reacts to the .md object can rely on the .json being there.
        container.storage.write(
            ObjectLocation(output_bucket, f"{output_key}.json"),
            json.dumps(result_to_dict(result), ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
            metadata=metadata,
        )
        container.storage.write(
            ObjectLocation(output_bucket, f"{output_key}.md"),
            result.markdown.encode("utf-8"),
            content_type="text/markdown; charset=utf-8",
            metadata=metadata,
        )
        outcomes.append(
            {"key": location.key, "status": result_status(result), "output": f"s3://{output_bucket}/{output_key}.md"}
        )
    return {"results": outcomes}
