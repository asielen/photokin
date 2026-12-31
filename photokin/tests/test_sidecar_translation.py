"""Tests for the translation section of the markdown sidecar.

See ``docs/document-mode-contract.md`` section 4 for the rules tested here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from photokin import utils
from photokin.doc_sidecar import SidecarContext, write_markdown_sidecar


def _record(**overrides: Any) -> dict[str, Any]:
    """Build a two-page record with a translation of each page."""
    record: dict[str, Any] = {
        "title": "Register",
        "ai_caption": "[AI Analysis on 2026-08-27]: A register page.",
        "caption": "Marie oud 10 jaren\n\nPieter oud 8 jaren",
        "transcriptions": {"Page 1": "Marie oud 10 jaren", "Page 2": "Pieter oud 8 jaren"},
        "translations": {"Page 1": "Marie, aged 10 years", "Page 2": "Pieter, aged 8 years"},
        "translation": {
            "target_language": "en",
            "source_language": "nl",
            "notes": ["'voogden': sworn guardians"],
        },
        "_usage": {"model": "claude-sonnet-4-6"},
    }
    record.update(overrides)
    return record


def _render(tmp_path: Path, record: dict[str, Any], part_label: str = "Page 1") -> str:
    """Write the sidecar for *record* as *part_label* and return its content."""
    group_info = SidecarContext(
        group_id="register",
        part_label=part_label,
        group_files=("register-page1.jpg", "register-page2.jpg"),
        page_count=2,
        page_number=None,
    )
    item = {"path": str(tmp_path / "register-page1.jpg")}
    written = write_markdown_sidecar(record, item, group_info, utils.Config(provider="anthropic"))
    assert written is not None
    return Path(written).read_text(encoding="utf-8")


def _assert_untranslated(content: str) -> None:
    """Assert that neither the body nor the frontmatter mentions a translation."""
    assert "## Translation" not in content
    assert "### Translator's notes" not in content
    assert "translation_" not in content


@pytest.mark.parametrize(
    ("part_label", "own_text", "other_text"),
    [
        ("Page 1", "Marie, aged 10 years", "Pieter, aged 8 years"),
        ("Page 2", "Pieter, aged 8 years", "Marie, aged 10 years"),
    ],
)
def test_labelled_part_gets_its_own_translation(
    tmp_path: Path, part_label: str, own_text: str, other_text: str
) -> None:
    content = _render(tmp_path, _record(), part_label)

    assert content.endswith(
        f"## Translation (en) — {part_label}\n\n{own_text}\n\n"
        "### Translator's notes\n\n- 'voogden': sworn guardians\n"
    )
    assert other_text not in content
    assert 'translation_language: "en"\ntranslation_source_language: "nl"\n---\n' in content


def test_transcription_section_is_unaltered(tmp_path: Path) -> None:
    plain = _record()
    del plain["translations"], plain["translation"]

    translated_body = _render(tmp_path, _record()).split("---\n", 2)[2]
    plain_body = _render(tmp_path, plain).split("---\n", 2)[2]

    assert translated_body.startswith(plain_body)


def test_part_absent_from_translations_gets_none(tmp_path: Path) -> None:
    record = _record(translations={"Page 2": "Pieter, aged 8 years"})

    content = _render(tmp_path, record, "Page 1")

    _assert_untranslated(content)
    assert "Pieter, aged 8 years" not in content


@pytest.mark.parametrize("key", ["Page 7", "Page 1"])
def test_fallback_uses_the_single_entry_unlabelled(tmp_path: Path, key: str) -> None:
    record = _record(translations={key: "Marie and Pieter"})
    del record["transcriptions"]

    content = _render(tmp_path, record, "Page 1")

    assert "## Translation (en)\n\nMarie and Pieter\n" in content
    assert 'transcription_scope: "group"\ntranslation_language: "en"\n' in content


def test_fallback_with_several_translations_gets_none(tmp_path: Path) -> None:
    content = _render(tmp_path, _record(), "Page 9")

    assert 'transcription_scope: "group"' in content
    _assert_untranslated(content)


@pytest.mark.parametrize("notes", [[], None, "a note", [None, "  ", 3]])
def test_empty_or_malformed_notes_are_left_out(tmp_path: Path, notes: Any) -> None:
    record = _record(translation={"target_language": "en", "notes": notes})

    content = _render(tmp_path, record)

    assert content.endswith("## Translation (en) — Page 1\n\nMarie, aged 10 years\n")
    assert "translation_source_language" not in content


def test_multiline_note_stays_one_bullet(tmp_path: Path) -> None:
    record = _record(translation={"target_language": "en", "notes": ["first\n  second", 4]})

    content = _render(tmp_path, record)

    assert content.endswith("### Translator's notes\n\n- first second\n")


@pytest.mark.parametrize("meta", [{}, {"target_language": None}, None, "en"])
def test_missing_target_language_gives_a_plain_heading(tmp_path: Path, meta: Any) -> None:
    content = _render(tmp_path, _record(translation=meta))

    assert content.endswith("## Translation — Page 1\n\nMarie, aged 10 years\n")
    assert "translation_language" not in content


@pytest.mark.parametrize(
    "translations",
    [None, {}, "text", ["text"], {"Page 1": None}, {"Page 1": 7}, {"Page 1": "  "}],
)
def test_no_usable_translation_is_byte_identical(tmp_path: Path, translations: Any) -> None:
    plain = _record()
    del plain["translations"], plain["translation"]
    expected = _render(tmp_path, plain)

    content = _render(tmp_path, _record(translations=translations))

    assert content.encode("utf-8") == expected.encode("utf-8")
    _assert_untranslated(content)


def test_unseated_file_gets_no_partial_translation(tmp_path: Path) -> None:
    record = _record(translations={"Page 1": "Marie, aged 10 years"})

    content = _render(tmp_path, record, part_label="Page 9")

    _assert_untranslated(content)
