"""Composition root: the only place that knows which adapter implements which port."""

from __future__ import annotations

from functools import cached_property, lru_cache

import anthropic

from application.ports import FileStorage
from application.process_file import ProcessFileUseCase
from domain.models import FileType
from infrastructure.claude.vision_model import ClaudeVisionModel
from infrastructure.config import Settings
from infrastructure.loaders.image_loader import ImageLoader
from infrastructure.loaders.image_normalizer import ImageNormalizer
from infrastructure.loaders.pdf_loader import PdfLoader
from infrastructure.loaders.tabular_loaders import CsvLoader, XlsxLoader
from infrastructure.secrets import resolve_api_key
from infrastructure.storage import S3FileStorage


class Container:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @cached_property
    def process_file(self) -> ProcessFileUseCase:
        s = self.settings
        client = anthropic.Anthropic(
            api_key=resolve_api_key(s.api_key_secret_id),
            timeout=s.request_timeout_seconds,
            max_retries=s.max_retries,
        )
        vision_model = ClaudeVisionModel(
            client,
            s.model_id,
            effort=s.effort,
            max_output_tokens=s.max_output_tokens,
            enable_fallback=s.enable_fallback,
        )
        normalizer = ImageNormalizer(
            max_long_edge=s.image_max_long_edge,
            max_bytes=s.image_max_bytes,
            max_frames=s.max_pages,
        )
        loaders = {
            FileType.IMAGE: ImageLoader(normalizer),
            FileType.PDF: PdfLoader(
                pages_per_chunk=s.pdf_pages_per_chunk,
                max_chunk_bytes=s.pdf_max_chunk_bytes,
                max_pages=s.max_pages,
            ),
            FileType.SPREADSHEET: XlsxLoader(normalizer, max_images=s.max_pages),
            FileType.CSV: CsvLoader(),
        }
        return ProcessFileUseCase(loaders, vision_model, max_concurrency=s.max_concurrency)

    @cached_property
    def storage(self) -> FileStorage:
        import boto3  # provided by the Lambda Python runtime

        return S3FileStorage(boto3.client("s3"))


@lru_cache(maxsize=1)
def get_container() -> Container:
    """Built once per Lambda execution environment and reused across invocations."""
    return Container(Settings.from_env())
