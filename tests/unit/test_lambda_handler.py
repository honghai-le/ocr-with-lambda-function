import base64
import json

import pytest

from application.ports import ObjectLocation
from domain.errors import InvalidInputError, UnsupportedFileTypeError, VisionModelError
from domain.models import ContentType, FileType, OcrResult, Segment, TokenUsage
from entrypoints import lambda_handler
from entrypoints.events import InlineFile, parse_http_request, parse_payload
from infrastructure.config import Settings

RESULT = OcrResult(
    filename="scan.png",
    file_type=FileType.IMAGE,
    content_type=ContentType.TEXT,
    markdown="Hello\n",
    segments=(Segment(ContentType.TEXT, "Hello", label="image", model="claude-opus-5-5"),),
    usage=TokenUsage(10, 2),
)


class FakeUseCase:
    def __init__(self, error=None):
        self.error = error
        self.sources = []

    def execute(self, source):
        self.sources.append(source)
        if self.error:
            raise self.error
        return RESULT


class FakeStorage:
    def __init__(self, files=None):
        self.files = files or {}
        self.written = {}

    def read(self, location, *, max_bytes):
        return self.files[(location.bucket, location.key)]

    def write(self, location, content, *, content_type, metadata=None):
        self.written[(location.bucket, location.key)] = (content, content_type, metadata)


class FakeContainer:
    def __init__(self, use_case=None, storage=None, env=None):
        self.settings = Settings.from_env(env or {})
        self.process_file = use_case or FakeUseCase()
        self.storage = storage or FakeStorage()


@pytest.fixture
def container(monkeypatch):
    holder = {"value": FakeContainer()}
    monkeypatch.setattr(lambda_handler, "get_container", lambda: holder["value"])
    return holder


def s3_event(key, bucket="in-bucket"):
    return {"Records": [{"eventSource": "aws:s3", "s3": {"bucket": {"name": bucket}, "object": {"key": key}}}]}


class TestRequestParsing:
    def test_payload_shapes(self):
        encoded = base64.b64encode(b"data").decode()
        assert parse_payload({"filename": "a.png", "content_base64": encoded}) == InlineFile("a.png", b"data")
        assert parse_payload({"s3_uri": "s3://b/dir/a.pdf"}) == ObjectLocation("b", "dir/a.pdf")
        assert parse_payload({"bucket": "b", "key": "a.pdf"}) == ObjectLocation("b", "a.pdf")

    @pytest.mark.parametrize(
        "payload",
        [{}, {"content_base64": "AAAA"}, {"filename": "a.png", "content_base64": "@@@"}, {"s3_uri": "s3://only"}],
    )
    def test_invalid_payloads(self, payload):
        with pytest.raises(InvalidInputError):
            parse_payload(payload)

    def test_http_raw_binary_body(self):
        event = {
            "requestContext": {"http": {"method": "POST"}},
            "headers": {"Content-Type": "image/png"},
            "queryStringParameters": {"filename": "a.png", "format": "json"},
            "body": base64.b64encode(b"\x89PNG").decode(),
            "isBase64Encoded": True,
        }
        request = parse_http_request(event)
        assert request.file == InlineFile("a.png", b"\x89PNG")
        assert request.wants_json is True


class TestHandler:
    def test_direct_invocation_returns_json_result(self, container):
        encoded = base64.b64encode(b"img").decode()
        response = lambda_handler.handler({"filename": "scan.png", "content_base64": encoded}, None)
        assert response["status"] == "ok"
        assert response["markdown"] == "Hello\n"
        assert response["models"] == ["claude-opus-5-5"]
        assert response["segments"] == [
            {"label": "image", "title": None, "content_type": "text", "model": "claude-opus-5-5", "markdown": "Hello"}
        ]

    def test_http_returns_markdown(self, container):
        event = {"requestContext": {"http": {}}, "headers": {"content-type": "application/json"},
                 "body": json.dumps({"filename": "scan.png", "content_base64": "aW1n"})}
        response = lambda_handler.handler(event, None)
        assert response["statusCode"] == 200
        assert response["headers"]["content-type"].startswith("text/markdown")
        assert response["headers"]["x-ocr-content-type"] == "text"
        assert response["body"] == "Hello\n"

    @pytest.mark.parametrize(
        "error, status",
        [
            (UnsupportedFileTypeError("nope"), 415),
            (VisionModelError("down", retryable=True), 503),
            (VisionModelError("bad key", retryable=False), 502),
            (RuntimeError("bug"), 500),
        ],
    )
    def test_http_error_status(self, container, error, status):
        container["value"] = FakeContainer(use_case=FakeUseCase(error))
        event = {"requestContext": {"http": {}}, "queryStringParameters": {"filename": "a.png"}, "body": "x"}
        response = lambda_handler.handler(event, None)
        assert response["statusCode"] == status
        assert "bug" not in response["body"]

    def test_s3_event_writes_markdown_next_to_prefix(self, container):
        storage = FakeStorage({("in-bucket", "uploads/my scan.png"): b"img"})
        container["value"] = FakeContainer(storage=storage)

        response = lambda_handler.handler(s3_event("uploads/my+scan.png"), None)

        content, content_type, metadata = storage.written[("in-bucket", "ocr-output/uploads/my scan.png.md")]
        assert content == b"Hello\n"
        assert content_type.startswith("text/markdown")
        assert metadata["ocr-status"] == "ok"
        assert container["value"].process_file.sources[0].filename == "my scan.png"
        result, json_type, _ = storage.written[("in-bucket", "ocr-output/uploads/my scan.png.json")]
        assert json_type == "application/json"
        assert json.loads(result)["segments"][0]["markdown"] == "Hello"
        assert response["results"][0]["status"] == "ok"

    def test_s3_event_skips_own_output(self, container):
        response = lambda_handler.handler(s3_event("ocr-output/a.png.md"), None)
        assert response == {"results": []}

    def test_s3_file_error_is_recorded_not_retried(self, container):
        storage = FakeStorage({("in-bucket", "a.txt"): b"text"})
        container["value"] = FakeContainer(use_case=FakeUseCase(UnsupportedFileTypeError("nope")), storage=storage)
        response = lambda_handler.handler(s3_event("a.txt"), None)
        error = json.loads(storage.written[("in-bucket", "ocr-output/a.txt.error.json")][0])
        assert error["type"] == "UnsupportedFileTypeError"
        assert response["results"][0]["status"] == "error"

    def test_s3_model_error_raises_for_lambda_retry(self, container):
        storage = FakeStorage({("in-bucket", "a.png"): b"img"})
        container["value"] = FakeContainer(
            use_case=FakeUseCase(VisionModelError("down", retryable=True)), storage=storage
        )
        with pytest.raises(VisionModelError):
            lambda_handler.handler(s3_event("a.png"), None)
