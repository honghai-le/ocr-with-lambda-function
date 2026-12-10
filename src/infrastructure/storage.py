from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from application.ports import ObjectLocation
from domain.errors import DocumentTooLargeError


class S3FileStorage:
    """FileStorage port implemented with boto3 S3."""

    def __init__(self, s3_client: Any) -> None:
        self._s3 = s3_client

    def read(self, location: ObjectLocation, *, max_bytes: int) -> bytes:
        response = self._s3.get_object(Bucket=location.bucket, Key=location.key)
        size = response.get("ContentLength", 0)
        if size > max_bytes:
            response["Body"].close()
            raise DocumentTooLargeError(f"The file is {size} bytes; the limit is {max_bytes}.")
        return response["Body"].read()

    def write(
        self,
        location: ObjectLocation,
        content: bytes,
        *,
        content_type: str,
        metadata: Mapping[str, str] | None = None,
    ) -> None:
        self._s3.put_object(
            Bucket=location.bucket,
            Key=location.key,
            Body=content,
            ContentType=content_type,
            Metadata=dict(metadata or {}),
        )
