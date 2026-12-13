from __future__ import annotations

import inspect
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import numpy as np

from .. import scheduling

logger = logging.getLogger(__name__)

WHISPER_PREFIX = "whisper-"

SAMPLE_RATE = 16000


def load_cached_first(loader: Any, model_name: str, **kwargs: Any) -> Any:
    """Load model_name through loader, treating the local cache as authoritative."""
    try:
        return loader.from_pretrained(model_name, local_files_only=True, **kwargs)
    except OSError:
        logger.info("%s is not in the local model cache; downloading it now", model_name)
        return loader.from_pretrained(model_name, **kwargs)


def priority_stream(device: Any) -> Any:
    """Return the device's highest-priority stream after its pending work, or None off-GPU."""
    import torch

    device = torch.device(device)
    if device.type != "cuda":
        return None
    torch.cuda.synchronize(device)
    return torch.cuda.Stream(device=device, priority=torch.cuda.Stream.priority_range()[1])


def release_cached_memory(stream: Any) -> None:
    """Return PyTorch's reserved GPU memory to the driver when stream is a GPU stream."""
    import torch

    if stream is not None:
        torch.cuda.empty_cache()


def prefer_native_convolutions() -> None:
    """Run convolutions on PyTorch's own kernels instead of MIOpen on ROCm."""
    import torch

    if torch.version.hip:
        # Workaround: MIOpen keeps ~1 GB of host heap and compiles a kernel per new input length.
        torch.backends.cudnn.enabled = False


def takes(call: Any, parameter: str) -> bool:
    """Whether call declares parameter by name."""
    try:
        parameters = inspect.signature(call).parameters
    except (TypeError, ValueError):
        return False
    return parameter in parameters


class Transcriber(Protocol):
    """Turns a block of audio into text."""

    def transcribe(self, audio: np.ndarray, language: str = "en") -> str: ...


class WhisperTranscriber:
    """openai-whisper, loaded by short name (turbo, base, ...)."""

    def __init__(self, model_name: str) -> None:
        import whisper

        prefer_native_convolutions()
        self.model_name = model_name
        self._model = whisper.load_model(model_name)
        self._stream = priority_stream(self._model.device)

    def transcribe(self, audio: np.ndarray, language: str = "en") -> str:
        import torch

        with torch.cuda.stream(self._stream):
            result = self._model.transcribe(audio, language=language)
        release_cached_memory(self._stream)
        return str(result.get("text", ""))


class TransformersTranscriber:
    """Any HuggingFace speech-to-text model."""

    def __init__(
        self, model_name: str, device: str = "auto", transcript_mode: str | None = None
    ) -> None:
        from transformers import AutoModelForSpeechSeq2Seq, AutoProcessor

        prefer_native_convolutions()
        self.model_name = model_name
        device_map: str | dict[str, str] = "auto" if device == "auto" else {"": device}
        # Workaround: amdgpu stalls ~1 s per GPU copy from a private writable file mapping.
        self._model = load_cached_first(
            AutoModelForSpeechSeq2Seq,
            model_name,
            disable_mmap=True,
            device_map=device_map,
            use_kernels=False,
        )
        self._processor = load_cached_first(AutoProcessor, model_name)
        self._request = getattr(self._processor, "apply_transcription_request", None)
        if transcript_mode is not None and not takes(self._request, "transcript_mode"):
            raise ValueError(f"{model_name} has no transcript modes; unset 'transcript_mode'.")
        self._transcript_mode = transcript_mode
        self._processor_takes_language = takes(self._processor, "language")
        self._stream = priority_stream(self._model.device)

    def transcribe(self, audio: np.ndarray, language: str = "en") -> str:
        import torch

        generate_kwargs: dict[str, Any] = {}
        decode_kwargs: dict[str, Any] = {"skip_special_tokens": True}
        if self._request is not None:
            request: dict[str, Any] = {"language": language}
            if self._transcript_mode is not None:
                request["transcript_mode"] = self._transcript_mode
            inputs = self._request(audio, **request)
            if "audio_chunk_index" in inputs:
                decode_kwargs["audio_chunk_index"] = inputs["audio_chunk_index"]
            decode = self._processor.decode
        else:
            generate_kwargs["max_new_tokens"] = 256
            extract_kwargs: dict[str, Any] = {}
            if self._processor_takes_language:
                extract_kwargs["language"] = language
            elif getattr(self._model.generation_config, "is_multilingual", False):
                generate_kwargs["language"] = language
            inputs = self._processor(
                audio, sampling_rate=SAMPLE_RATE, return_tensors="pt", **extract_kwargs
            )
            decode = self._processor.batch_decode

        with torch.cuda.stream(self._stream):
            inputs = inputs.to(self._model.device, dtype=self._model.dtype)
            outputs = self._model.generate(**inputs, **generate_kwargs)
            text = decode(outputs, **decode_kwargs)[0]
        release_cached_memory(self._stream)
        return str(text)


@dataclass(eq=False)
class _Call:
    audio: np.ndarray
    language: str
    done: threading.Event = field(default_factory=threading.Event)
    abandoned: bool = False
    text: str = ""
    error: BaseException | None = None


class BoundedTranscriber:
    """Runs one call at a time on a thread of its own, abandoning any past timeout seconds."""

    def __init__(
        self, transcriber: Transcriber, timeout: float | None, *, name: str = "transcriber"
    ) -> None:
        self._transcriber = transcriber
        self.timeout = timeout
        self.name = name
        self._busy = threading.Lock()

    def transcribe(self, audio: np.ndarray, language: str = "en") -> str | None:
        """The text, or None when timeout seconds passed first."""
        if self.timeout is None:
            return self._transcriber.transcribe(audio, language=language)
        call = _Call(audio, language)
        deadline = time.monotonic() + self.timeout
        if not self._busy.acquire(timeout=self.timeout):
            return None
        try:
            threading.Thread(target=self._run, args=(call,), name=self.name, daemon=True).start()
        except Exception:
            self._busy.release()
            raise
        if not call.done.wait(deadline - time.monotonic()):
            call.abandoned = True
            return None
        if call.error is not None:
            raise call.error
        return call.text

    def _run(self, call: _Call) -> None:
        started = time.monotonic()
        try:
            scheduling.realtime()
            if not call.abandoned:
                call.text = self._transcriber.transcribe(call.audio, language=call.language)
        except BaseException as exc:  # noqa: BLE001
            call.error = exc
        finally:
            self._busy.release()
            call.done.set()
        if not call.abandoned:
            return
        if call.error is not None:
            logger.error("An abandoned transcription failed", exc_info=call.error)
        else:
            logger.info(
                "An abandoned transcription finished after %.1fs", time.monotonic() - started
            )


def create_transcriber(
    model_name: str, device: str = "auto", transcript_mode: str | None = None
) -> Transcriber:
    """Build the transcriber that model_name asks for."""
    if model_name.startswith(WHISPER_PREFIX):
        if transcript_mode is not None:
            raise ValueError(f"{model_name} has no transcript modes; unset 'transcript_mode'.")
        return WhisperTranscriber(model_name[len(WHISPER_PREFIX) :])
    return TransformersTranscriber(model_name, device=device, transcript_mode=transcript_mode)
