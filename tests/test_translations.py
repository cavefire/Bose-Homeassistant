"""Tests for the translation files."""

import json
from pathlib import Path

from bose.select import HUMINZED_OPTIONS
import pytest

COMPONENT = Path(__file__).resolve().parent.parent / "custom_components" / "bose"
TRANSLATION_FILES = [
    COMPONENT / "strings.json",
    *sorted((COMPONENT / "translations").glob("*.json")),
]
CEC_MODES = (
    "ON",
    "OFF",
    "ALTERNATE_ON",
    "ALTMODE_3",
    "ALTMODE_4",
    "ALTMODE_5",
    "ALTMODE_6",
    "ALTMODE_7",
)


@pytest.mark.parametrize("path", TRANSLATION_FILES, ids=lambda path: path.name)
def test_every_cec_mode_has_a_label(path: Path) -> None:
    """Every CEC mode a speaker can report is shown with a label (issue #130)."""
    states = json.loads(path.read_text(encoding="utf-8"))["entity"]["select"][
        "cec_settings"
    ]["state"]

    missing = [mode for mode in CEC_MODES if HUMINZED_OPTIONS[mode] not in states]

    assert missing == []


def _strings(node, path=""):
    """Yield (path, text) for every string in a translation file."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _strings(value, f"{path}.{key}" if path else key)
    elif isinstance(node, str):
        yield path, node


@pytest.mark.parametrize("path", TRANSLATION_FILES, ids=lambda path: path.name)
def test_no_urls_in_strings(path: Path) -> None:
    """Hassfest refuses URLs in strings: links are description placeholders."""
    strings = json.loads(path.read_text(encoding="utf-8"))

    with_urls = [key for key, text in _strings(strings) if "://" in text]

    assert with_urls == []
