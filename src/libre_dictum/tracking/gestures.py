from __future__ import annotations

import logging
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..meters import Gate, GestureMeter, Reading
from .hands import HAND_FEATURES

logger = logging.getLogger(__name__)

Scores = Mapping[str, float]

GestureDefinition = Mapping[str, Any]

HOLD_KEY = "hold"

GATE_GRACE_SECONDS = 0.1
MAX_PAUSE_SECONDS = 0.1
OVERLAP_SECONDS = 0.12
HAND_OVERLAP_SECONDS = 0.2
HAND_TRANSITION_SECONDS = 0.1


@dataclass(frozen=True, slots=True)
class HoldFloor:
    seconds: float = 0.0
    gated: frozenset[str] = frozenset()
    mode: str | None = None
    asleep: bool = False


NO_FLOOR = HoldFloor()

FACE_FEATURES: tuple[str, ...] = (
    "_neutral",
    "browDownLeft",
    "browDownRight",
    "browInnerUp",
    "browOuterUpLeft",
    "browOuterUpRight",
    "cheekPuff",
    "cheekSquintLeft",
    "cheekSquintRight",
    "eyeBlinkLeft",
    "eyeBlinkRight",
    "eyeLookDownLeft",
    "eyeLookDownRight",
    "eyeLookInLeft",
    "eyeLookInRight",
    "eyeLookOutLeft",
    "eyeLookOutRight",
    "eyeLookUpLeft",
    "eyeLookUpRight",
    "eyeSquintLeft",
    "eyeSquintRight",
    "eyeWideLeft",
    "eyeWideRight",
    "jawForward",
    "jawLeft",
    "jawOpen",
    "jawRight",
    "mouthClose",
    "mouthDimpleLeft",
    "mouthDimpleRight",
    "mouthFrownLeft",
    "mouthFrownRight",
    "mouthFunnel",
    "mouthLeft",
    "mouthLowerDownLeft",
    "mouthLowerDownRight",
    "mouthPressLeft",
    "mouthPressRight",
    "mouthPucker",
    "mouthRight",
    "mouthRollLower",
    "mouthRollUpper",
    "mouthShrugLower",
    "mouthShrugUpper",
    "mouthSmileLeft",
    "mouthSmileRight",
    "mouthStretchLeft",
    "mouthStretchRight",
    "mouthUpperUpLeft",
    "mouthUpperUpRight",
    "noseSneerLeft",
    "noseSneerRight",
)


@dataclass(frozen=True, slots=True)
class FeatureCondition:
    """One feature's activation window and its release value."""

    feature: str
    minimum: float | None = None
    maximum: float | None = None
    release: float | None = None

    @classmethod
    def from_config(cls, feature: str, limits: Mapping[str, float]) -> FeatureCondition:
        return cls(
            feature=feature,
            minimum=limits.get("min"),
            maximum=limits.get("max"),
            release=limits.get("release"),
        )

    def holds(self, score: float) -> bool:
        """Whether the score is inside the activation window."""
        above_minimum = self.minimum is None or score >= self.minimum
        below_maximum = self.maximum is None or score <= self.maximum
        return above_minimum and below_maximum

    def released(self, score: float) -> bool:
        if self.minimum is not None and self.maximum is not None:
            if self.release is not None:
                if self.release < self.minimum:
                    return score <= self.release or score > self.maximum
                if self.release > self.maximum:
                    return score >= self.release or score < self.minimum
            return not self.holds(score)
        if self.minimum is not None:
            threshold = self.minimum if self.release is None else self.release
            return score < 1.0 and score <= threshold
        if self.maximum is not None:
            threshold = self.maximum if self.release is None else self.release
            return score > 0.0 and score >= threshold
        return False

    def describe(self, score: float) -> str:
        requirements = []
        if self.minimum is not None:
            requirements.append(f">{self.minimum}")
        if self.maximum is not None:
            requirements.append(f"<{self.maximum}")
        return f"{self.feature}: {score:.2f} ({','.join(requirements)})"

    def reading(self, scores: Scores) -> Reading:
        """This condition's live value, for a display."""
        return Reading(
            feature=self.feature,
            score=scores.get(self.feature),
            minimum=self.minimum,
            maximum=self.maximum,
        )


@dataclass(slots=True)
class _Hold:
    started: float
    paused: float | None = None
    lost: float = 0.0

    def elapsed(self, now: float) -> float:
        return (self.paused if self.paused is not None else now) - self.started - self.lost

    def resume(self, now: float) -> None:
        if self.paused is not None:
            self.lost += now - self.paused
            self.paused = None
            if self.lost > MAX_PAUSE_SECONDS:
                self.started, self.lost = now, 0.0


class GestureRecognizer:
    """Tracks which gestures are active and reports the ones that just fired."""

    def __init__(self, definitions: Mapping[str, GestureDefinition]) -> None:
        self.conditions: dict[str, tuple[FeatureCondition, ...]] = {
            name: tuple(
                FeatureCondition.from_config(feature, limits)
                for feature, limits in features.items()
                if feature != HOLD_KEY
            )
            for name, features in definitions.items()
        }
        self._uses_hands = {
            name
            for name, group in self.conditions.items()
            if any(c.feature in HAND_FEATURES for c in group)
        }
        self._one_hand = {
            name: side
            for name in self._uses_hands
            for side in ("Left", "Right")
            if all(c.feature.startswith(side.lower() + "Hand") for c in self.conditions[name])
        }
        self._last_release: dict[str, tuple[str, float]] = {}
        self.holds: dict[str, float] = {
            name: float(features.get(HOLD_KEY, 0)) / 1000.0
            for name, features in definitions.items()
        }
        self.suppressors: dict[str, frozenset[str]] = _suppressors(self.conditions)
        self._order: tuple[str, ...] = tuple(
            sorted(self.conditions, key=lambda name: -len(self.conditions[name]))
        )
        self.active: set[str] = set()
        self.floor = 0.0
        self._pending: dict[str, _Hold] = {}

    def update(
        self, scores: Scores, now: float = 0.0, floor: float = 0.0, *, fresh_hands: bool = True
    ) -> tuple[list[str], list[str]]:
        """Feed one frame of scores; return the gestures that just fired and just released."""
        self.floor = floor
        fired: list[str] = []
        released: list[str] = []
        for name in self._order:
            conditions = self.conditions[name]
            side = self._one_hand.get(name)
            if (
                not self.active.isdisjoint(self.suppressors[name])
                or (
                    side
                    and scores.get("bothHandsPresent") == 0
                    and scores.get("handIs" + side) == 0
                )
                or any(c.feature not in scores for c in conditions)
            ):
                self._release(name, released)
                self._pending.pop(name, None)
                continue

            if name in self.active:
                if any(c.released(scores[c.feature]) for c in conditions):
                    self._release(name, released)
                continue

            pending = self._pending.get(name)
            if not all(c.holds(scores[c.feature]) for c in conditions):
                if pending is None:
                    continue
                if pending.paused is None:
                    pending.paused = now
                if pending.lost + (now - pending.paused) > MAX_PAUSE_SECONDS or any(
                    c.released(scores[c.feature]) for c in conditions
                ):
                    del self._pending[name]
                continue

            if not fresh_hands and name in self._uses_hands:
                continue
            if pending is None:
                pending = self._pending[name] = _Hold(now)
            pending.resume(now)
            hold = self.hold_of(name)
            if pending.elapsed(now) < hold or self._wait_for_overlap(name, pending, now, hold):
                continue
            del self._pending[name]
            self.active.add(name)
            fired.append(name)
        for name in released:
            if side := self._one_hand.get(name):
                self._last_release[side] = (name, now)
        return fired, released

    def _wait_for_overlap(self, name: str, pending: _Hold, now: float, hold: float) -> bool:
        """Check for a recent hand transition or a more specific gesture."""
        if not hold:
            return False
        if (side := self._one_hand.get(name)) and (last := self._last_release.get(side)):
            previous, at = last
            if (
                previous != name
                and pending.started >= at
                and now - at < hold + HAND_TRANSITION_SECONDS
            ):
                return True
        overlap = HAND_OVERLAP_SECONDS if name in self._uses_hands else OVERLAP_SECONDS
        if pending.elapsed(now) >= hold + overlap:
            return False
        return any(
            other in self._pending
            and self.hold_of(other) == hold
            and self._pending[other].elapsed(now) >= hold - overlap
            for other in self.suppressors[name]
        )

    def hold_of(self, name: str) -> float:
        """Seconds the gesture holds before it fires, the floor included."""
        return max(self.holds[name], self.floor)

    def gate(self, scores: Scores, now: float, names: Container[str]) -> Gate | None:
        """The gesture among names furthest into its hold past the grace, or None."""
        waiting = [
            Gate(
                name=name,
                elapsed=pending.elapsed(now),
                hold=self.hold_of(name),
                readings=tuple(condition.reading(scores) for condition in self.conditions[name]),
            )
            for name, pending in self._pending.items()
            if name in names and pending.elapsed(now) >= GATE_GRACE_SECONDS
        ]
        return max(waiting, key=lambda gate: gate.progress, default=None)

    def _release(self, name: str, released: list[str]) -> None:
        """Drop one gesture from the active set, noting it only if it was in there."""
        if name in self.active:
            self.active.discard(name)
            released.append(name)

    def reset(self) -> None:
        self.active.clear()
        self.cancel_pending()

    def cancel_pending(self) -> None:
        self._pending.clear()
        self._last_release.clear()

    def meters(self, scores: Scores) -> tuple[GestureMeter, ...]:
        """Every gesture's live reading, in the order the configuration declares them."""
        return tuple(
            GestureMeter(
                name=name,
                readings=tuple(condition.reading(scores) for condition in conditions),
                active=name in self.active,
                hold=self.hold_of(name),
            )
            for name, conditions in self.conditions.items()
        )

    def describe(self, scores: Scores, names: Iterable[str]) -> str:
        """One line of live scores for ht_debug_gestures."""
        parts = []
        for name in names:
            conditions = self.conditions.get(name)
            if conditions is None:
                parts.append(f"{name}: {_reading(scores.get(name))}")
                continue
            state = "[ACTIVE]" if name in self.active else "[IDLE]"
            features = " | ".join(
                condition.describe(scores.get(condition.feature, 0.0)) for condition in conditions
            )
            parts.append(f"{state} {name} -> {features}")
        return " || ".join(parts)


def _suppressors(
    conditions: Mapping[str, tuple[FeatureCondition, ...]],
) -> dict[str, frozenset[str]]:
    """Per gesture, the gestures that ask for strictly more than it does."""
    features = {
        name: frozenset(condition.feature for condition in group)
        for name, group in conditions.items()
    }
    return {
        name: frozenset(other for other, wider in features.items() if wider > mine)
        for name, mine in features.items()
    }


def _reading(score: float | None) -> str:
    """One score for the debug line, or `--` when unreported."""
    return "--" if score is None else f"{score:.2f}"
