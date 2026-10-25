from __future__ import annotations

import json
from collections.abc import Callable, Iterable

from ..settings import Command

UNKNOWN_TOKEN = "[unk]"


def build_vocabulary(commands: Iterable[Command], extra_phrases: Iterable[str] = ()) -> list[str]:
    """Every phrase the recognizer may return, {numeric} expanded to digit words."""
    phrases: list[str] = []
    for command in commands:
        phrases.extend(command.pattern.grammar_variants())
    phrases.extend(extra_phrases)
    return phrases


def unknown_words(vocabulary: Iterable[str], known: Callable[[str], bool]) -> dict[str, list[str]]:
    """Each word that known() rejects, mapped to the phrases that contain it."""
    verdicts: dict[str, bool] = {}
    missing: dict[str, list[str]] = {}
    for phrase in dict.fromkeys(vocabulary):
        for word in dict.fromkeys(phrase.split()):
            if word == UNKNOWN_TOKEN or word.startswith("{"):
                continue
            if word not in verdicts:
                verdicts[word] = known(word)
            if not verdicts[word]:
                missing.setdefault(word, []).append(phrase)
    return missing


def build_grammar(vocabulary: Iterable[str]) -> str:
    """Serialise a vocabulary into the JSON grammar KaldiRecognizer expects."""
    return json.dumps([*vocabulary, UNKNOWN_TOKEN])
