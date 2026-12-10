"""VisionModel port implemented with AWS Textract, used as the fallback when Claude fails.

Textract transcribes text and tables (AnalyzeDocument with the TABLES feature). It
cannot explain diagrams, so its segments are text, table or mixed, never diagram.
The synchronous API reads one page per call, so PDF chunks are sent page by page.
"""

from __future__ import annotations

import logging
from io import BytesIO
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from PIL import Image
from pypdf import PdfReader, PdfWriter

from domain.errors import VisionModelError
from domain.models import ContentType, Segment, VisualInput, VisualKind
from infrastructure.loaders.image_normalizer import to_opaque
from infrastructure.textract.blocks import blocks_to_markdown

logger = logging.getLogger(__name__)

MODEL_ID = "aws-textract"
# The file itself is the problem: report it in the result instead of failing the request.
_CONTENT_ERRORS = {"UnsupportedDocumentException", "BadDocumentException", "DocumentTooLargeException"}
_RETRYABLE_ERRORS = {"ThrottlingException", "ProvisionedThroughputExceededException", "InternalServerError"}


class TextractVisionModel:
    def __init__(self, client: Any, *, feature_types: tuple[str, ...] = ("TABLES",)) -> None:
        self._client = client
        self._feature_types = list(feature_types)

    @property
    def model_id(self) -> str:
        return MODEL_ID

    def extract(self, visual: VisualInput) -> Segment:
        parts: list[str] = []
        problems: list[str] = []
        has_table = has_text = False
        for label, document in self._pages(visual):
            try:
                response = self._client.analyze_document(Document={"Bytes": document}, FeatureTypes=self._feature_types)
            except ClientError as exc:
                error = exc.response.get("Error", {})
                code = error.get("Code", "Unknown")
                if code in _CONTENT_ERRORS:
                    logger.warning("Textract could not read %s: %s", label, code)
                    problem = f"AWS Textract could not read {label} ({code})."
                    problems.append(problem)
                    parts.append(f"> {problem}")  # keeps the gap visible next to the other pages
                    continue
                raise VisionModelError(
                    f"AWS Textract error {code}: {error.get('Message', '')}", retryable=code in _RETRYABLE_ERRORS
                ) from exc
            except BotoCoreError as exc:
                retryable = not isinstance(exc, NoCredentialsError)
                raise VisionModelError(f"Could not call AWS Textract: {exc}", retryable=retryable) from exc

            page = blocks_to_markdown(response.get("Blocks", []))
            if page.markdown:
                parts.append(page.markdown)
            has_table = has_table or page.has_table
            has_text = has_text or page.has_text

        if not (has_table or has_text):
            reason = " ".join(problems) or f"AWS Textract found no text in {visual.label}."
            return Segment(ContentType.UNPROCESSABLE, "", description=reason, model=MODEL_ID)
        if has_table and has_text:
            content_type = ContentType.MIXED
        else:
            content_type = ContentType.TABLE if has_table else ContentType.TEXT
        return Segment(content_type, "\n\n".join(parts), model=MODEL_ID)

    def _pages(self, visual: VisualInput) -> list[tuple[str, bytes]]:
        if visual.kind is VisualKind.IMAGE:
            return [(visual.label, _textract_image(visual.data))]
        if visual.page_count == 1:
            return [(visual.label, visual.data)]
        reader = PdfReader(BytesIO(visual.data))
        pages = []
        for offset, page in enumerate(reader.pages):
            writer = PdfWriter()
            writer.add_page(page)
            buffer = BytesIO()
            writer.write(buffer)
            pages.append((f"page {visual.first_page + offset}", buffer.getvalue()))
        return pages


def _textract_image(data: bytes) -> bytes:
    """Textract reads JPEG and PNG: keep those as they are, convert GIF/WebP (and
    transparent images) to opaque PNG."""
    with Image.open(BytesIO(data)) as image:
        transparent = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
        if image.format in ("JPEG", "PNG") and not transparent:
            return data
        buffer = BytesIO()
        to_opaque(image).save(buffer, format="PNG")
        return buffer.getvalue()
