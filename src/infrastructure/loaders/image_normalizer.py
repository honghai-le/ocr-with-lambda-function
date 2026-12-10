from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

from domain.errors import DocumentReadError, DocumentTooLargeError

# Formats the Claude API accepts directly.
_NATIVE_FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
_EXIF_ORIENTATION_TAG = 0x0112
_JPEG_QUALITIES = (90, 80, 70, 60)
_MIN_EDGE = 64


@dataclass(frozen=True)
class NormalizedImage:
    media_type: str
    data: bytes


class ImageNormalizer:
    """Turn any image Pillow can read into one or more images Claude accepts.

    Images already in an accepted format, size and orientation are passed through
    untouched. Others are rotated upright, flattened onto white, downscaled to
    `max_long_edge` and re-encoded (PNG first, then JPEG) to fit `max_bytes`.
    Multi-page TIFF scans become one image per page.
    """

    def __init__(self, *, max_long_edge: int, max_bytes: int, max_frames: int) -> None:
        self._max_long_edge = max_long_edge
        self._max_bytes = max_bytes
        self._max_frames = max_frames

    def normalize(self, data: bytes) -> list[NormalizedImage]:
        try:
            with Image.open(BytesIO(data)) as image:
                frame_count = getattr(image, "n_frames", 1)
                if image.format == "TIFF" and frame_count > 1:
                    if frame_count > self._max_frames:
                        raise DocumentTooLargeError(
                            f"The image has {frame_count} pages; the limit is {self._max_frames}."
                        )
                    return [self._encode(frame.copy()) for frame in ImageSequence.Iterator(image)]
                if self._can_pass_through(image, data):
                    return [NormalizedImage(_NATIVE_FORMATS[image.format], data)]
                return [self._encode(image)]
        except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
            raise DocumentReadError(f"The image could not be read: {exc}") from exc

    def _can_pass_through(self, image: Image.Image, data: bytes) -> bool:
        return (
            image.format in _NATIVE_FORMATS
            and max(image.size) <= self._max_long_edge
            and len(data) <= self._max_bytes
            and image.getexif().get(_EXIF_ORIENTATION_TAG, 1) == 1
        )

    def _encode(self, image: Image.Image) -> NormalizedImage:
        image = ImageOps.exif_transpose(image)
        image = _to_opaque(image)
        if max(image.size) > self._max_long_edge:
            image.thumbnail((self._max_long_edge, self._max_long_edge), Image.Resampling.LANCZOS)

        while True:
            png = _save(image, "PNG")
            if len(png) <= self._max_bytes:
                return NormalizedImage("image/png", png)
            for quality in _JPEG_QUALITIES:
                jpeg = _save(image, "JPEG", quality=quality, optimize=True)
                if len(jpeg) <= self._max_bytes:
                    return NormalizedImage("image/jpeg", jpeg)
            width, height = image.size
            if min(width, height) * 3 // 4 < _MIN_EDGE:
                raise DocumentTooLargeError("The image cannot be compressed under the size limit.")
            image = image.resize((width * 3 // 4, height * 3 // 4), Image.Resampling.LANCZOS)


def _to_opaque(image: Image.Image) -> Image.Image:
    """Convert to RGB or L, compositing any transparency onto white so dark text stays legible."""
    if image.mode == "1":
        return image.convert("L")
    if image.mode in ("RGB", "L"):
        return image
    has_alpha = image.mode in ("RGBA", "LA", "PA") or "transparency" in image.info
    if not has_alpha:
        return image.convert("RGB")
    rgba = image.convert("RGBA")
    background = Image.new("RGB", rgba.size, "white")
    background.paste(rgba, mask=rgba.getchannel("A"))
    return background


def _save(image: Image.Image, image_format: str, **options: object) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format=image_format, **options)
    return buffer.getvalue()
