from __future__ import annotations

from pathlib import PurePosixPath

from domain.errors import UnsupportedFileTypeError
from domain.models import FileType

_EXTENSIONS: dict[str, FileType] = {
    ".png": FileType.IMAGE,
    ".jpg": FileType.IMAGE,
    ".jpeg": FileType.IMAGE,
    ".gif": FileType.IMAGE,
    ".webp": FileType.IMAGE,
    ".bmp": FileType.IMAGE,
    ".tif": FileType.IMAGE,
    ".tiff": FileType.IMAGE,
    ".pdf": FileType.PDF,
    ".xlsx": FileType.SPREADSHEET,
    ".xlsm": FileType.SPREADSHEET,
    ".csv": FileType.CSV,
}

_ZIP_MAGIC = b"PK\x03\x04"
_OLE_MAGIC = b"\xd0\xcf\x11\xe0"  # legacy .xls / .doc


def _sniff_binary(data: bytes) -> FileType | None:
    head = data[:16]
    if head.startswith(b"%PDF"):
        return FileType.PDF
    if (
        head.startswith(b"\x89PNG")
        or head.startswith(b"\xff\xd8\xff")
        or head.startswith(b"GIF8")
        or head.startswith(b"BM")
        or head.startswith(b"II*\x00")
        or head.startswith(b"MM\x00*")
        or (head.startswith(b"RIFF") and head[8:12] == b"WEBP")
    ):
        return FileType.IMAGE
    return None


def detect_file_type(filename: str, data: bytes) -> FileType:
    """Detect the file type from its bytes first, then from its extension.

    Magic bytes win for PDFs and images so misnamed uploads still work. Containers
    (ZIP) and plain text (CSV) can only be told apart by extension.
    """
    sniffed = _sniff_binary(data)
    if sniffed is not None:
        return sniffed

    extension = PurePosixPath(filename.lower()).suffix
    if data.startswith(_OLE_MAGIC):
        raise UnsupportedFileTypeError(
            "Legacy binary Office files (.xls, .doc) are not supported; save the file as .xlsx."
        )
    if data.startswith(_ZIP_MAGIC):
        if _EXTENSIONS.get(extension) is FileType.SPREADSHEET:
            return FileType.SPREADSHEET
        raise UnsupportedFileTypeError(
            f"ZIP-based file '{filename}' is not a supported spreadsheet (.xlsx, .xlsm)."
        )
    if _EXTENSIONS.get(extension) is FileType.CSV:
        return FileType.CSV

    raise UnsupportedFileTypeError(
        f"Unsupported file '{filename}'. Supported: images (png, jpg, gif, webp, bmp, tiff), "
        "pdf, xlsx, xlsm, csv."
    )
