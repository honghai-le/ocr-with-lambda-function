"""Use a second vision model when the first one fails.

The primary model (Claude) can fail for reasons unrelated to the file: rate limits,
overload, outages, network errors, an invalid key or an exhausted credit balance.
In those cases the fallback model (AWS Textract) reads the input instead.

After a failure the primary model is skipped for a cooldown period, so a document's
remaining pages (and the next invocations in the same Lambda instance) go straight to
the fallback instead of each waiting for the primary to fail again.

Not a fallback trigger:
- OutputTruncatedError: the use case handles it by splitting the input.
- A refusal or unreadable content: that is a result (a notice), not a failure.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from domain.errors import VisionModelError
from domain.models import Segment, VisualInput
from application.ports import VisionModel

logger = logging.getLogger(__name__)


class FallbackVisionModel:
    def __init__(
        self,
        primary: VisionModel,
        fallback: VisionModel,
        *,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._primary_skipped_until = float("-inf")

    @property
    def model_id(self) -> str:
        return self._primary.model_id

    def extract(self, visual: VisualInput) -> Segment:
        if self._in_cooldown():
            logger.info("%s is cooling down; reading %s with %s", self._primary.model_id, visual.label, self._fallback.model_id)
            return self._extract_with_fallback(visual, cause=None)
        try:
            return self._primary.extract(visual)
        except VisionModelError as exc:
            self._start_cooldown()
            logger.warning(
                "%s failed on %s (%s); falling back to %s", self._primary.model_id, visual.label, exc, self._fallback.model_id
            )
            return self._extract_with_fallback(visual, cause=exc)

    def _extract_with_fallback(self, visual: VisualInput, *, cause: VisionModelError | None) -> Segment:
        try:
            return self._fallback.extract(visual)
        except VisionModelError as exc:
            message = str(exc) if cause is None else f"{cause} Fallback {self._fallback.model_id} also failed: {exc}"
            raise VisionModelError(message, retryable=exc.retryable) from exc

    def _in_cooldown(self) -> bool:
        with self._lock:
            return self._clock() < self._primary_skipped_until

    def _start_cooldown(self) -> None:
        if self._cooldown_seconds <= 0:
            return
        with self._lock:
            self._primary_skipped_until = self._clock() + self._cooldown_seconds
