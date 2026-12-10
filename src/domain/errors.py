class OcrError(Exception):
    """Base class for every error this service raises on purpose."""


class InvalidInputError(OcrError):
    """The request or file is malformed (missing filename, empty file, bad payload)."""


class UnsupportedFileTypeError(OcrError):
    """The file type is not one this service can process."""


class DocumentTooLargeError(OcrError):
    """The file exceeds a configured size or page limit."""


class DocumentReadError(OcrError):
    """The file is corrupt, encrypted or otherwise unreadable."""


class OutputTruncatedError(OcrError):
    """The model hit its output token limit before finishing."""


class VisionModelError(OcrError):
    """The vision model could not be called (network, auth, rate limit, server error)."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable
