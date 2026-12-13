from __future__ import annotations

import logging
from collections.abc import Callable

import numpy as np
import sounddevice as sd

from ..meters import Microphone
from ..settings import TransformerSettings
from .base import AudioStream
from .transcriber import BoundedTranscriber, Transcriber, create_transcriber
from .vad import MicrophoneGauge, VoiceActivityChunker

logger = logging.getLogger(__name__)


class TransformerStream(AudioStream):
    """Free-text dictation through a transformer or whisper model."""

    def __init__(
        self,
        settings: TransformerSettings,
        *,
        name: str = "dictation",
        sample_rate: int = 16000,
        block_duration: float = 0.1,
        chunk_callback: Callable[[str], None] | None = None,
        partial_callback: Callable[[str | None], None] | None = None,
        microphone_callback: Callable[[Microphone | None], None] | None = None,
        timeout_callback: Callable[[], None] | None = None,
        transcriber: Transcriber | None = None,
    ) -> None:
        super().__init__(
            name=name,
            sample_rate=sample_rate,
            block_duration=block_duration,
            chunk_callback=chunk_callback,
            partial_callback=partial_callback,
            microphone_callback=microphone_callback,
        )
        self.settings = settings
        self.timeout_callback = timeout_callback
        self._transcriber = BoundedTranscriber(
            transcriber
            or create_transcriber(
                settings.model_name,
                device=settings.device,
                transcript_mode=settings.transcript_mode,
            ),
            settings.transcribe_timeout,
            name=f"{name}-transcriber",
        )
        self._chunker = VoiceActivityChunker(
            sample_rate=sample_rate,
            block_duration=block_duration,
            silence_seconds=settings.silence_seconds,
            max_chunk_seconds=settings.max_chunk_seconds,
            energy_threshold=settings.energy_threshold,
            pre_roll_seconds=settings.pre_roll_seconds,
        )
        self._gauge = MicrophoneGauge(self._chunker)

    def _open_stream(self) -> sd.InputStream:
        def on_audio(indata, frames, time_info, status) -> None:  # noqa: ANN001 - sd API
            if status:
                logger.debug("Capture status for %s: %s", self.name, status)
            self._queue_block(indata.copy())

        return sd.InputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="float32",
            callback=on_audio,
            blocksize=int(self.sample_rate * self.block_duration),
        )

    def _process(self, block: np.ndarray) -> None:
        chunk = self._chunker.push(block)
        self._note_partial("" if self._chunker.recording else None)
        self._gauge.hear(block)
        self._note_microphone(self._gauge.reading(transcribing=chunk is not None))
        if chunk is not None:
            self._transcribe(chunk)
            if self._current():
                self._note_microphone(self._gauge.reading())

    def _on_resumed(self) -> None:
        self._chunker.reset()
        self._gauge.reset()

    def _transcribe(self, audio: np.ndarray) -> None:
        if audio.size == 0:
            return
        text = self._transcriber.transcribe(audio, language=self.settings.lang)
        if not self._current():
            return
        if text is None:
            logger.warning(
                "Mode %r abandoned an utterance after %gs of transcribing",
                self.name,
                self.settings.transcribe_timeout,
            )
            self._time_out()
            return
        text = text.strip()
        logger.debug("Dictated: %r", text)
        self._emit(text)

    def _time_out(self) -> None:
        if self.timeout_callback is None:
            return
        try:
            self.timeout_callback()
        except Exception:  # noqa: BLE001 - a failed response must not deafen the recognizer
            logger.exception("The timeout response of mode %r failed", self.name)
