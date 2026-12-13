from __future__ import annotations

import logging
import queue
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .. import scheduling
from ..errors import DeviceError

if TYPE_CHECKING:
    import sounddevice as sd

    from ..meters import Microphone

logger = logging.getLogger(__name__)

_QUEUE_TIMEOUT_SECONDS = 0.2

STALL_SECONDS = 5.0


class AudioStream(ABC):
    """A microphone and its worker thread."""

    def __init__(
        self,
        *,
        name: str,
        sample_rate: int = 16000,
        block_duration: float = 0.1,
        chunk_callback: Callable[[str], None] | None = None,
        partial_callback: Callable[[str | None], None] | None = None,
        microphone_callback: Callable[[Microphone | None], None] | None = None,
        stall_seconds: float = STALL_SECONDS,
    ) -> None:
        self.name = name
        self.sample_rate = sample_rate
        self.block_duration = block_duration
        self.chunk_callback = chunk_callback
        self.partial_callback = partial_callback
        self.microphone_callback = microphone_callback
        self.stall_seconds = stall_seconds
        self._activation: object | None = None
        self._processing: object | None = None
        self.failure: BaseException | None = None

        self._audio_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._stream: sd.InputStream | None = None
        self._last_block = 0.0
        self._last_check = 0.0
        self._partial: str | None = None
        self._microphone_lock = threading.Lock()
        self._microphone_shown = False

    def start(self) -> None:
        """Open the microphone and start the worker thread."""
        if self._worker is not None and self._worker.is_alive():
            return

        self._stop_event.clear()
        self.failure = None
        self._last_block = self._last_check = time.monotonic()
        self._stream = self._open_stream()
        try:
            self._stream.start()
            self._worker = threading.Thread(
                target=self._run, name=f"{self.name}-worker", daemon=True
            )
            self._worker.start()
        except Exception:
            self._worker = None
            self._stream.close()
            self._stream = None
            raise

    def stop(self, timeout: float = 5.0) -> None:
        """Stop the worker and close the microphone."""
        self._stop_event.set()

        self._activation = None
        if self._stream is not None:
            stream, self._stream = self._stream, None
            try:
                stream.stop()
            finally:
                stream.close()

        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=timeout)
            if worker.is_alive():
                logger.warning("Recognizer for mode %r did not stop in %.1fs", self.name, timeout)
            else:
                self._worker = None
        self._note_partial(None)
        self._note_microphone(None)

    @property
    def enabled(self) -> bool:
        return self._activation is not None

    def enable(self) -> None:
        if not self.enabled:
            self._activation = object()

    def disable(self) -> None:
        self._activation = None
        self._note_partial(None)
        self._note_microphone(None)
        self._on_disabled()

    def _queue_block(self, block: Any) -> None:
        self._audio_queue.put((self._activation, block))

    def _run(self) -> None:
        scheduling.realtime()
        try:
            self._processing = None
            while not self._stop_event.is_set():
                try:
                    activation, block = self._audio_queue.get(timeout=_QUEUE_TIMEOUT_SECONDS)
                except queue.Empty:
                    self._check_for_stall()
                    continue

                self._note_block()
                if activation is None or activation is not self._activation:
                    continue
                if self._processing is not activation:
                    self._processing = activation
                    self._on_resumed()
                self._process(block)
        except BaseException as exc:  # noqa: BLE001 - a dead worker must not be silent
            self.failure = exc
            logger.exception("Recognizer %r stopped: it will not hear anything else", self.name)

    def _check_for_stall(self) -> None:
        """Report a capture device that has stopped delivering audio."""
        if self._stop_event.is_set() or self.failure is not None:
            return
        now = time.monotonic()
        unwatched, self._last_check = now - self._last_check, now
        if unwatched > self.stall_seconds:
            logger.debug(
                "Mode %r went %.1fs without running, so the gap in its audio proves "
                "nothing; watching again",
                self.name,
                unwatched,
            )
            self._last_block = now
            return
        if now - self._last_block > self.stall_seconds:
            self.failure = DeviceError(
                f"the audio device for mode {self.name!r} stopped delivering audio"
            )
            logger.error("%s", self.failure)

    def _note_block(self) -> None:
        self._last_block = self._last_check = time.monotonic()
        if isinstance(self.failure, DeviceError):
            logger.info("Mode %r is hearing audio again", self.name)
            self.failure = None

    def _current(self) -> bool:
        return self._processing is not None and self._processing is self._activation

    def _emit(self, text: str) -> None:
        """Hand recognized text to the dispatcher."""
        if text and self.chunk_callback and self._current():
            self.chunk_callback(text)

    def _note_partial(self, partial: str | None) -> None:
        """Report what is being heard right now, when it changed."""
        if partial == self._partial:
            return
        self._partial = partial
        if self.partial_callback is None:
            return
        try:
            self.partial_callback(partial)
        except Exception:  # noqa: BLE001 - a display must not deafen the recognizer
            logger.exception("Reporting a partial for mode %r failed", self.name)

    def _note_microphone(self, microphone: Microphone | None) -> None:
        """Report a reading while enabled, and None once after the last one."""
        if self.microphone_callback is None:
            return
        with self._microphone_lock:
            if microphone is not None and not self.enabled:
                return
            if microphone is None and not self._microphone_shown:
                return
            self._microphone_shown = microphone is not None
            try:
                self.microphone_callback(microphone)
            except Exception:  # noqa: BLE001 - a display must not deafen the recognizer
                logger.exception("Reporting the microphone for mode %r failed", self.name)

    def _on_disabled(self) -> None:  # noqa: B027 - an optional hook, not a requirement
        """Hook: drop any half-accumulated state when the mode is switched away from."""

    def _on_resumed(self) -> None:  # noqa: B027 - an optional hook, not a requirement
        """Hook: the first block after the mode became active again, on the worker thread."""

    @abstractmethod
    def _open_stream(self) -> sd.InputStream:
        """Create (but do not start) the capture stream."""

    @abstractmethod
    def _process(self, block: Any) -> None:
        """Handle one captured block."""
