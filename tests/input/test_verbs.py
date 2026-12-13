import logging
import sys
import textwrap
import threading
import time

import pytest

from libre_dictum.input.executor import InputExecutor
from libre_dictum.layers import Layer


class TestVerbTable:
    def test_every_action_verb_has_a_handler(self, executor):
        from libre_dictum.input.dsl import ACTION_VERBS

        assert set(executor._verbs) == set(ACTION_VERBS)


def wait_until(predicate):
    deadline = time.monotonic() + 2
    while not predicate():
        assert time.monotonic() < deadline
        time.sleep(0.005)


class TestExec:
    def test_program_can_outlive_the_response(self, executor, backend, tmp_path, caplog):
        program = tmp_path / "program.py"
        release = tmp_path / "release"
        program.write_text(textwrap.dedent("""
            import sys
            import time
            from pathlib import Path

            assert sys.argv[1:] == ["hello there", "world"]
            for _ in range(200):
                if Path(__file__).with_name("release").exists():
                    sys.exit(7)
                time.sleep(0.005)
            sys.exit(8)
        """))
        caplog.set_level(logging.DEBUG)
        executor.execute(f"exec({sys.executable} {program} 'hello there' world) + hold(a)")
        executor.panic()
        assert backend.sequence == "a↓ a↑"
        release.touch()
        wait_until(lambda: "exited with status 7" in caplog.text)

    def test_a_failing_program_does_not_stop_the_response(self, executor, backend):
        executor.execute("exec(nonexistent) + a")
        assert backend.sequence == "a↓ a↑"


class TestPython:
    def test_python_is_executed(self, executor, tmp_path):
        target = tmp_path / "written.txt"
        executor.execute(f"python(open({str(target)!r}, 'w').write('hi'))")
        assert target.read_text() == "hi"

    def test_python_cannot_reach_into_the_package(self, executor, caplog):
        executor.execute("python(logger.warning('reached in'))")
        assert "failed" in caplog.text

    def test_broken_python_does_not_stop_the_response(self, executor, backend):
        executor.execute("python(1/0) + a")
        assert backend.sequence == "a↓ a↑"


class TestScript:
    @pytest.fixture
    def recorder(self, tmp_path, monkeypatch):
        package = tmp_path / "scripts"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "recorder.py").write_text(textwrap.dedent("""
            from threading import Event

            entered = Event()
            resume = Event()
            calls = []

            def script(*args):
                entered.set()
                resume.wait(2)
                calls.append(args)
        """))
        monkeypatch.syspath_prepend(str(tmp_path))
        import scripts.recorder

        try:
            yield scripts.recorder
        finally:
            scripts.recorder.resume.set()
            sys.modules.pop("scripts.recorder", None)
            sys.modules.pop("scripts", None)

    def test_script_precedes_its_keys_without_blocking_other_input(
        self, executor, backend, recorder
    ):
        executor.execute("script(recorder;;one;;two) + a")
        assert recorder.entered.wait(1)
        executor.execute("b")
        assert backend.sequence == "b↓ b↑"
        recorder.resume.set()
        wait_until(lambda: backend.sequence.endswith("a↑"))
        assert recorder.calls == [("one", "two")]

    def test_panic_cancels_pending_keys(self, executor, backend, recorder):
        executor.execute("hold(ctrl) + script(recorder;;hello) + hold(a)")
        assert recorder.entered.wait(1)
        worker = next(t for t in threading.enumerate() if t.name == "script")
        executor.panic()
        recorder.resume.set()
        worker.join(timeout=1)
        assert not worker.is_alive()
        assert recorder.calls == [("hello",)]
        assert backend.sequence == "ctrl↓ ctrl↑"

    def test_a_missing_script_does_not_stop_the_response(self, executor, backend, recorder):
        executor.execute("script(nonexistent;;x) + a")
        wait_until(lambda: backend.sequence == "a↓ a↑")


class TestModeSwitch:
    def test_mode_calls_the_switcher(self, backend):
        switched: list[tuple[str, bool]] = []
        executor = InputExecutor(
            backend, mode_switcher=lambda *call: switched.append(call), sleep=lambda _: None
        )

        executor.execute("mode(dictate mode)")
        executor.execute("mode(command mode)", from_program=True)
        assert switched == [("dictate mode", False), ("command mode", True)]

    def test_mode_without_a_switcher_is_reported(self, executor, caplog):
        executor.execute("mode(dictate mode)")
        assert "mode switcher" in caplog.text


class TestLockAndUnlock:
    def test_they_set_and_lift_the_lock(self, backend):
        locked: list[tuple[bool, str]] = []
        executor = InputExecutor(backend, locker=lambda *call: locked.append(call))

        executor.execute("lock(dictate mode) + unlock()")

        assert locked == [(True, "dictate mode"), (False, "")]

    def test_without_a_lock_it_is_reported(self, executor, caplog):
        executor.execute("lock()")

        assert "mode lock" in caplog.text


class TestSleepAndWake:
    """Two verbs, so a doubled ask is a no-op."""

    def test_sleep_asks_for_sleep(self, backend):
        asked: list[tuple[str, bool, object, bool]] = []
        executor = InputExecutor(backend, sleeper=lambda *call: asked.append(call))

        executor.execute("sleep(gesture)", origin=Layer.PEDAL)

        assert asked == [("gesture", True, Layer.PEDAL, False)]

    def test_wake_asks_for_the_other_direction(self, backend):
        asked: list[tuple[str, bool, object, bool]] = []
        executor = InputExecutor(backend, sleeper=lambda *call: asked.append(call))

        executor.execute("wake()")

        assert asked == [("", False, None, False)]

    def test_the_origin_does_not_leak_into_the_next_response(self, backend):
        asked: list[tuple[str, bool, object, bool]] = []
        executor = InputExecutor(backend, sleeper=lambda *call: asked.append(call))

        executor.execute("sleep()", origin=Layer.PEDAL)
        executor.execute("wake()")

        assert [call[2] for call in asked] == [Layer.PEDAL, None]

    def test_a_program_s_ask_is_marked_and_does_not_leak_either(self, backend):
        asked: list[tuple[str, bool, object, bool]] = []
        executor = InputExecutor(backend, sleeper=lambda *call: asked.append(call))

        executor.execute("wake()", from_program=True)
        executor.execute("wake()")

        assert [call[3] for call in asked] == [True, False]

    def test_without_a_switch_it_is_reported(self, executor, caplog):
        executor.execute("sleep()")

        assert "sleep switch" in caplog.text

    def test_a_switch_that_raises_does_not_take_the_thread_with_it(self, backend, caplog):
        def boom(argument, asleep, origin, from_program):
            raise RuntimeError("no")

        executor = InputExecutor(backend, sleeper=boom)

        assert executor.execute("sleep() + b") is True
        assert backend.sequence == "b↓ b↑"


def test_nested_commands_preserve_the_outer_origin(backend):
    events = []
    executor = InputExecutor(
        backend,
        mode_switcher=lambda *_: executor.execute("a"),
        sleeper=lambda *args: events.append(args),
    )
    executor.execute("mode(other) + sleep()", origin=Layer.GESTURE, from_program=True)
    assert events == [("", True, Layer.GESTURE, True)]
