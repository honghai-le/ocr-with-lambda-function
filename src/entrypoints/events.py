"""Translate Lambda events into requests the application understands."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Union
from urllib.parse import unquote_plus

from application.ports import ObjectLocation
from domain.errors import InvalidInputError


@dataclass(frozen=True)
class InlineFile:
    filename: str
    data: bytes


FileRequest = Union[InlineFile, ObjectLocation]


@dataclass(frozen=True)
class HttpRequest:
    file: FileRequest
    wants_json: bool


def is_s3_event(event: Mapping[str, Any]) -> bool:
    records = event.get("Records")
    return bool(records) and all(r.get("eventSource") == "aws:s3" for r in records)


def s3_event_locations(event: Mapping[str, Any]) -> list[ObjectLocation]:
    # S3 event keys are URL-encoded ("my file.pdf" arrives as "my+file.pdf").
    return [
        ObjectLocation(r["s3"]["bucket"]["name"], unquote_plus(r["s3"]["object"]["key"]))
        for r in event["Records"]
    ]


def is_http_event(event: Mapping[str, Any]) -> bool:
    """API Gateway (REST or HTTP API) or a Lambda Function URL."""
    context = event.get("requestContext")
    return isinstance(context, Mapping) and ("http" in context or "httpMethod" in event)


def parse_payload(payload: Mapping[str, Any]) -> FileRequest:
    """Accepted JSON shapes (direct invocation or HTTP JSON body):

    {"filename": "scan.pdf", "content_base64": "..."}
    {"s3_uri": "s3://bucket/path/scan.pdf"}
    {"bucket": "bucket", "key": "path/scan.pdf"}
    """
    if not isinstance(payload, Mapping):
        raise InvalidInputError("The request body must be a JSON object.")
    if payload.get("s3_uri"):
        return _parse_s3_uri(str(payload["s3_uri"]))
    if payload.get("bucket") and payload.get("key"):
        return ObjectLocation(str(payload["bucket"]), str(payload["key"]))
    if "content_base64" in payload:
        filename = str(payload.get("filename") or "").strip()
        if not filename:
            raise InvalidInputError("'filename' is required with 'content_base64'.")
        return InlineFile(filename, _b64decode(str(payload["content_base64"])))
    raise InvalidInputError(
        "Provide 'filename' + 'content_base64', 's3_uri', or 'bucket' + 'key'."
    )


def parse_http_request(event: Mapping[str, Any]) -> HttpRequest:
    """A JSON body (see parse_payload), or the raw file as the body with ?filename=..."""
    headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
    query = event.get("queryStringParameters") or {}
    body = event.get("body") or ""
    raw = _b64decode(body) if event.get("isBase64Encoded") else body.encode("utf-8")

    if headers.get("content-type", "").startswith("application/json"):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise InvalidInputError(f"The request body is not valid JSON: {exc}") from exc
        file_request = parse_payload(payload)
    else:
        filename = (query.get("filename") or headers.get("x-filename") or "").strip()
        if not filename:
            raise InvalidInputError("Send a JSON body, or the raw file with a ?filename= query parameter.")
        file_request = InlineFile(filename, raw)

    wants_json = query.get("format") == "json" or "application/json" in headers.get("accept", "")
    return HttpRequest(file_request, wants_json)


def _parse_s3_uri(uri: str) -> ObjectLocation:
    if not uri.startswith("s3://"):
        raise InvalidInputError(f"Invalid S3 URI '{uri}'.")
    bucket, _, key = uri[len("s3://"):].partition("/")
    if not bucket or not key:
        raise InvalidInputError(f"Invalid S3 URI '{uri}'.")
    return ObjectLocation(bucket, key)


def _b64decode(value: str) -> bytes:
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise InvalidInputError("The file content is not valid base64.") from exc
