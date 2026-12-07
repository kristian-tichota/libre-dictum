import contextlib
import logging
import sys
import threading
from types import SimpleNamespace

import pytest

from libre_dictum.audio import transcriber as transcriber_module
from libre_dictum.audio.transcriber import (
    BoundedTranscriber,
    TransformersTranscriber,
    WhisperTranscriber,
    create_transcriber,
    load_cached_first,
    prefer_native_convolutions,
    priority_stream,
    takes,
)


@pytest.fixture
def backends(monkeypatch):
    """Replace both backends with records of how they were constructed."""
    built: list[tuple[str, str, str]] = []

    class FakeWhisper:
        def __init__(self, model_name):
            built.append(("whisper", model_name, ""))

    class FakeTransformers:
        def __init__(self, model_name, device="auto", transcript_mode=None):
            built.append(("transformers", model_name, device))

    monkeypatch.setattr(transcriber_module, "WhisperTranscriber", FakeWhisper)
    monkeypatch.setattr(transcriber_module, "TransformersTranscriber", FakeTransformers)
    return built


class TestBackendSelection:
    def test_a_whisper_prefix_selects_openai_whisper(self, backends):
        create_transcriber("whisper-turbo")
        assert backends == [("whisper", "turbo", "")]

    def test_the_prefix_is_stripped_from_the_model_name(self, backends):
        create_transcriber("whisper-large-v3")
        assert backends[0][1] == "large-v3"

    def test_anything_else_is_a_huggingface_id(self, backends):
        create_transcriber("openai/whisper-small")
        assert backends == [("transformers", "openai/whisper-small", "auto")]

    def test_the_configured_device_is_passed_through(self, backends):
        create_transcriber("some/model", device="cuda")
        assert backends[0][2] == "cuda"


class FakeLoader:
    """Stands in for AutoModelForSpeechSeq2Seq / AutoProcessor."""

    def __init__(self, cached: bool = True) -> None:
        self.cached = cached
        self.calls: list[dict] = []

    def from_pretrained(self, model_name, **kwargs):
        self.calls.append({"model_name": model_name, **kwargs})
        if kwargs.get("local_files_only") and not self.cached:
            raise OSError(
                "We couldn't connect to 'https://huggingface.co' to load the files, and "
                "couldn't find them in the cached files."
            )
        return f"loaded {model_name}"


class TestCacheFirstLoading:
    """A cached model must not cost a network round trip per file at startup."""

    def test_a_cached_model_is_loaded_without_touching_the_hub(self):
        loader = FakeLoader(cached=True)
        assert load_cached_first(loader, "some/model") == "loaded some/model"
        assert loader.calls == [{"model_name": "some/model", "local_files_only": True}]

    def test_a_missing_model_falls_back_to_downloading_it(self):
        loader = FakeLoader(cached=False)
        assert load_cached_first(loader, "some/model") == "loaded some/model"
        assert [call.get("local_files_only", False) for call in loader.calls] == [True, False]

    def test_the_fallback_is_announced_rather_than_silent(self, caplog):
        loader = FakeLoader(cached=False)
        with caplog.at_level(logging.INFO, logger="libre_dictum.audio.transcriber"):
            load_cached_first(loader, "some/model")
        assert "some/model" in caplog.text

    def test_extra_arguments_survive_both_attempts(self):
        loader = FakeLoader(cached=False)
        load_cached_first(loader, "some/model", device_map="auto")
        assert all(call["device_map"] == "auto" for call in loader.calls)


class TestWhereTheLanguageGoes:
    """Whisper wants the language at generation; Cohere's ASR wants it at extraction."""

    def test_a_processor_that_requires_it_is_detected(self):
        def cohere_like(audio, language, text=None, sampling_rate=None, **kwargs):
            pass

        assert takes(cohere_like, "language")

    def test_a_star_kwargs_processor_is_not_credited_with_it(self):
        def whisper_like(*args, **kwargs):
            pass

        assert not takes(whisper_like, "language")

    def test_a_processor_with_no_language_at_all_is_left_alone(self):
        def plain(audio, sampling_rate=None, return_tensors=None):
            pass

        assert not takes(plain, "language")

    def test_an_unintrospectable_callable_falls_back_to_the_old_path(self):
        assert not takes(object(), "language")


@pytest.fixture
def torch(monkeypatch):
    """Install a torch stand-in that tracks streams, synchronizations and cache releases."""
    state = SimpleNamespace(current=None, synchronized=[], emptied=0)
    cudnn = SimpleNamespace(enabled=True)

    class Stream:
        def __init__(self, device, priority):
            self.device, self.priority = device, priority

        @staticmethod
        def priority_range():
            return (0, -5)

    @contextlib.contextmanager
    def stream(selected):
        previous, state.current = state.current, selected
        try:
            yield
        finally:
            state.current = previous

    def empty_cache():
        state.emptied += 1

    fake = SimpleNamespace(
        device=lambda name: SimpleNamespace(type=name.split(":")[0]),
        cuda=SimpleNamespace(
            Stream=Stream,
            stream=stream,
            synchronize=state.synchronized.append,
            empty_cache=empty_cache,
        ),
        version=SimpleNamespace(hip=None),
        backends=SimpleNamespace(cudnn=cudnn),
    )
    monkeypatch.setitem(sys.modules, "torch", fake)
    state.torch = fake
    return state


class Inputs(dict):
    def to(self, device, dtype):
        return self


class Processor:
    def __call__(self, audio, sampling_rate, return_tensors):
        return Inputs()

    def batch_decode(self, outputs, skip_special_tokens):
        return ["hello"]


class RequestProcessor:
    """Stands in for a processor that builds a transcription request, as Cohere's v2 does."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.decoded: list[dict] = []

    def apply_transcription_request(self, audio, language, transcript_mode="verbatim"):
        self.requests.append({"language": language, "transcript_mode": transcript_mode})
        return Inputs(input_features=audio, audio_chunk_index=[(0, None)])

    def decode(self, outputs, skip_special_tokens, audio_chunk_index=None):
        self.decoded.append({"audio_chunk_index": audio_chunk_index})
        return ["hello"]


def fake_transformers(monkeypatch, model, loaded=None, processor=None):
    """Install a transformers stand-in that builds model and records each load's arguments."""

    def from_pretrained(*args, **kwargs):
        if loaded is not None:
            loaded.append(kwargs)
        return model

    built = processor or Processor()
    transformers = SimpleNamespace(
        AutoModelForSpeechSeq2Seq=SimpleNamespace(from_pretrained=from_pretrained),
        AutoProcessor=SimpleNamespace(from_pretrained=lambda *a, **k: built),
    )
    monkeypatch.setitem(sys.modules, "transformers", transformers)


def gpu_model(device="cuda:0", generated=None):
    """A model stand-in that refuses to be moved after loading."""

    def move(*args, **kwargs):
        raise AssertionError("the weights were moved after loading")

    def generate(**kwargs):
        if generated is not None:
            generated.append(kwargs)
        return [[1]]

    return SimpleNamespace(
        device=device,
        dtype=None,
        generation_config=SimpleNamespace(),
        generate=generate,
        to=move,
    )


class TestTranscriptionRequest:
    """Cohere Transcribe 2 reads its language and transcript mode from a decoder prompt."""

    def test_the_language_and_transcript_mode_reach_the_request(self, torch, monkeypatch):
        processor = RequestProcessor()
        fake_transformers(monkeypatch, gpu_model(), processor=processor)
        transcriber = TransformersTranscriber("some/model", device="cuda", transcript_mode="clean")
        assert transcriber.transcribe(None, language="de") == "hello"
        assert processor.requests == [{"language": "de", "transcript_mode": "clean"}]

    def test_an_unset_transcript_mode_leaves_the_model_default(self, torch, monkeypatch):
        processor = RequestProcessor()
        fake_transformers(monkeypatch, gpu_model(), processor=processor)
        TransformersTranscriber("some/model", device="cuda").transcribe(None)
        assert processor.requests[0]["transcript_mode"] == "verbatim"

    def test_long_audio_is_rejoined_from_its_chunks(self, torch, monkeypatch):
        processor = RequestProcessor()
        fake_transformers(monkeypatch, gpu_model(), processor=processor)
        TransformersTranscriber("some/model", device="cuda").transcribe(None)
        assert processor.decoded == [{"audio_chunk_index": [(0, None)]}]

    def test_the_model_keeps_its_own_length_limit(self, torch, monkeypatch):
        generated = []
        fake_transformers(monkeypatch, gpu_model(generated=generated), processor=RequestProcessor())
        TransformersTranscriber("some/model", device="cuda").transcribe(None)
        assert "max_new_tokens" not in generated[0]

    def test_a_transcript_mode_the_model_lacks_fails_the_load(self, torch, monkeypatch):
        fake_transformers(monkeypatch, gpu_model())
        with pytest.raises(ValueError, match="transcript_mode"):
            TransformersTranscriber("some/model", device="cuda", transcript_mode="clean")

    def test_whisper_rejects_a_transcript_mode(self, backends):
        with pytest.raises(ValueError, match="transcript_mode"):
            create_transcriber("whisper-turbo", transcript_mode="clean")


class TestGpuPriority:
    """Dictation outranks other GPU work, such as a training job."""

    def test_a_gpu_device_gets_its_highest_priority_stream(self, torch):
        stream = priority_stream("cuda:0")
        assert (stream.device.type, stream.priority) == ("cuda", -5)

    def test_work_already_queued_finishes_before_the_stream_exists(self, torch):
        priority_stream("cuda:0")
        assert len(torch.synchronized) == 1

    def test_a_cpu_device_keeps_the_default_stream(self, torch):
        assert priority_stream("cpu") is None
        assert torch.synchronized == []

    def test_whisper_transcribes_on_the_priority_stream(self, torch, monkeypatch):
        streams = []

        def transcribe(audio, language):
            streams.append(torch.current)
            return {"text": "hello"}

        model = SimpleNamespace(device="cuda:0", transcribe=transcribe)
        monkeypatch.setitem(sys.modules, "whisper", SimpleNamespace(load_model=lambda name: model))
        transcriber = WhisperTranscriber("turbo")
        assert transcriber.transcribe(None) == "hello"
        assert streams == [transcriber._stream]

    def test_transformers_moves_generates_and_decodes_on_the_priority_stream(
        self, torch, monkeypatch
    ):
        calls = []

        def on(step, result):
            calls.append((step, torch.current))
            return result

        class Inputs(dict):
            def to(self, device, dtype):
                return on("to", self)

        class Processor:
            def __call__(self, audio, sampling_rate, return_tensors):
                return Inputs()

            def batch_decode(self, outputs, skip_special_tokens):
                return on("decode", ["hello"])

        model = gpu_model()
        model.generate = lambda **kwargs: on("generate", [[1]])
        transformers = SimpleNamespace(
            AutoModelForSpeechSeq2Seq=SimpleNamespace(from_pretrained=lambda *a, **k: model),
            AutoProcessor=SimpleNamespace(from_pretrained=lambda *a, **k: Processor()),
        )
        monkeypatch.setitem(sys.modules, "transformers", transformers)
        transcriber = TransformersTranscriber("some/model", device="cuda")
        assert transcriber.transcribe(None) == "hello"
        assert calls == [(step, transcriber._stream) for step in ("to", "generate", "decode")]


class TestWeightLoading:
    def test_the_weights_are_read_into_memory_rather_than_mapped(self, torch, monkeypatch):
        loaded = []
        fake_transformers(monkeypatch, gpu_model("cpu"), loaded)
        TransformersTranscriber("some/model", device="cpu")
        assert loaded[0]["disable_mmap"] is True

    def test_no_kernel_code_is_fetched_from_the_hub(self, torch, monkeypatch):
        loaded = []
        fake_transformers(monkeypatch, gpu_model(), loaded)
        TransformersTranscriber("some/model", device="cuda")
        assert loaded[0]["use_kernels"] is False

    def test_a_named_device_receives_the_weights_as_they_load(self, torch, monkeypatch):
        loaded = []
        fake_transformers(monkeypatch, gpu_model(), loaded)
        TransformersTranscriber("some/model", device="cuda")
        assert loaded[0]["device_map"] == {"": "cuda"}

    def test_auto_placement_is_left_to_accelerate(self, torch, monkeypatch):
        loaded = []
        fake_transformers(monkeypatch, gpu_model(), loaded)
        TransformersTranscriber("some/model")
        assert loaded[0]["device_map"] == "auto"


class TestGpuMemory:
    def test_reserved_gpu_memory_is_released_after_each_transcription(self, torch, monkeypatch):
        fake_transformers(monkeypatch, gpu_model())
        transcriber = TransformersTranscriber("some/model", device="cuda")
        transcriber.transcribe(None)
        transcriber.transcribe(None)
        assert torch.emptied == 2

    def test_a_cpu_model_leaves_the_gpu_alone(self, torch, monkeypatch):
        fake_transformers(monkeypatch, gpu_model("cpu"))
        TransformersTranscriber("some/model", device="cpu").transcribe(None)
        assert torch.emptied == 0

    def test_rocm_convolutions_bypass_miopen(self, torch):
        torch.torch.version.hip = "7.14"
        prefer_native_convolutions()
        assert torch.torch.backends.cudnn.enabled is False

    def test_cuda_convolutions_keep_cudnn(self, torch):
        prefer_native_convolutions()
        assert torch.torch.backends.cudnn.enabled is True


class Stalled:
    """A transcriber that blocks until released, counting the calls it began."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.began: list[str] = []

    def transcribe(self, audio, language="en"):
        self.began.append(audio)
        if not self.release.wait(2):
            raise TimeoutError("never released")
        return f"heard {audio}"


class TestTimeout:
    """A congested GPU must not hold dictation for longer than transcribe_timeout."""

    def test_a_prompt_call_returns_its_text(self):
        stalled = Stalled()
        stalled.release.set()
        assert BoundedTranscriber(stalled, 1).transcribe("a") == "heard a"

    def test_a_stalled_call_is_abandoned_after_the_timeout(self):
        stalled = Stalled()
        try:
            assert BoundedTranscriber(stalled, 0.05).transcribe("a") is None
        finally:
            stalled.release.set()

    def test_a_call_queued_behind_a_stalled_one_never_reaches_the_model(self):
        stalled = Stalled()
        bounded = BoundedTranscriber(stalled, 0.05)
        try:
            bounded.transcribe("a")
            bounded.transcribe("b")
        finally:
            stalled.release.set()
        bounded.timeout = 2
        bounded.transcribe("c")
        assert stalled.began == ["a", "c"]

    def test_a_failure_reaches_the_caller(self):
        class Broken:
            def transcribe(self, audio, language="en"):
                raise RuntimeError("model died")

        with pytest.raises(RuntimeError, match="model died"):
            BoundedTranscriber(Broken(), 1).transcribe("a")

    def test_no_timeout_transcribes_on_the_calling_thread(self):
        threads = []

        class Recording:
            def transcribe(self, audio, language="en"):
                threads.append(threading.current_thread())
                return "text"

        assert BoundedTranscriber(Recording(), None).transcribe("a") == "text"
        assert threads == [threading.current_thread()]
