"""Where a translation lands in a file: the AI block of its own UserComment."""

import json
from pathlib import Path
from typing import Any

import pytest

from photokin import core, utils
from photokin.canonical import (
    CANONICAL_DESCRIPTION_TAG,
    CANONICAL_USER_COMMENT_TAG,
    FILE_TRANSLATION_KEY,
    build_canonical_patch,
    canonical_values_from_metadata,
    split_user_comment,
)
from photokin.tests.test_chunked_groups import _Call, _provider_stubbed

_AI = "[AI Analysis on 2026-01-02]: A letter."


def _meta(text: str | None, comment: str | None = None, **fields: Any) -> dict[str, Any]:
    return {
        "ai_caption": _AI,
        "caption": "Beste Jan",
        "userComment": comment,
        "translation": {"target_language": "en"},
        FILE_TRANSLATION_KEY: text,
        **fields,
    }


def _comment(meta: dict[str, Any]) -> str:
    patch, _suggestions = build_canonical_patch(meta, utils.Config())
    value = patch[CANONICAL_USER_COMMENT_TAG]["value"]
    assert canonical_values_from_metadata(meta, utils.Config())[CANONICAL_USER_COMMENT_TAG] == value
    return value


def test_the_translation_closes_the_ai_block() -> None:
    assert _comment(_meta("Dear Jan\nYours", "My note")) == (
        f"My note\n\n{_AI}\n\n[Translation (en)]\nDear Jan\nYours"
    )


def test_without_a_translation_the_comment_is_unchanged() -> None:
    assert _comment(_meta(None, "My note")) == f"My note\n\n{_AI}"


def test_a_translation_without_an_analysis_still_sits_behind_the_marker() -> None:
    comment = _comment(_meta("Dear Jan", "My note", ai_caption=None))

    assert comment == "My note\n\n[AI Analysis]:\n\n[Translation (en)]\nDear Jan"
    assert split_user_comment(comment) == "My note"


def test_a_rerun_replaces_the_translation_and_keeps_the_persons_text() -> None:
    first = _comment(_meta("Dear Jan", "My note"))

    second = _comment(_meta("Dear John", first))
    without = _comment(_meta(None, second))

    assert split_user_comment(first) == "My note"
    assert second == f"My note\n\n{_AI}\n\n[Translation (en)]\nDear John"
    assert without == f"My note\n\n{_AI}"


def test_the_description_stays_the_verbatim_transcription() -> None:
    patch, _suggestions = build_canonical_patch(_meta("Dear Jan"), utils.Config())

    assert patch[CANONICAL_DESCRIPTION_TAG]["value"] == "Beste Jan"


def _comments_written(
    directory: Path,
    names: list[str],
    analysis: dict[str, Any],
    translation: dict[str, Any],
    translate_to: str | None = "en",
) -> dict[str, str]:
    """Run ``names`` as one manifest and return each file's proposed UserComment.

    Every file already holds the comment "My note". The two write vehicles, the
    record's patch and the changeset, are asserted to agree.

    Args:
        directory: Where the placeholder files are made.
        names: The file names, which decide the group's shape.
        analysis: The image call's record, beyond its AI caption.
        translation: The translation call's reply.
        translate_to: The target language, or ``None`` for a run without the pass.

    Returns:
        File name to UserComment.
    """
    items = []
    for name in names:
        (directory / name).touch()
        items.append({"path": str(directory / name), "metadata": {"userComment": "My note"}})
    record = {"ai_caption": "[AI Analysis]: A letter.", "keywords": [], **analysis}
    records: list[str] = []
    changes: list[str] = []

    def _reply(_index: int, call: _Call) -> dict[str, Any]:
        return {"result": {"k": record}} if call.images else translation

    with _provider_stubbed(_reply):
        core.process_manifest_stream(
            {"items": items},
            utils.Config(no_update_vocab=True, translate_to=translate_to),
            ndjson_writer=records.append,
            changeset_writer=changes.append,
        )

    patched = {
        Path(line["path"]).name: line["patch"][CANONICAL_USER_COMMENT_TAG]["value"]
        for line in map(json.loads, records)
    }
    assert patched == {
        Path(line["path"]).name: line["proposed_changes"]["set"][CANONICAL_USER_COMMENT_TAG]
        for line in map(json.loads, changes)
        if "proposed_changes" in line
    }
    assert {split_user_comment(comment) for comment in patched.values()} == {"My note"}
    return patched


def _translations_in(comments: dict[str, str]) -> dict[str, str | None]:
    """The text under each comment's translation heading, or ``None`` without one."""
    sections = {
        name: comment.partition("\n\n[Translation (en)]\n") for name, comment in comments.items()
    }
    return {name: text if heading else None for name, (_, heading, text) in sections.items()}


def test_each_page_gets_its_own_translation(tmp_path: Path) -> None:
    names = [
        "d_001-page1.jpg",
        "d_001b-page1.jpg",
        "d_001-page2.jpg",
        "d_001-page3.jpg",
        "d_001-page1-crop.jpg",
    ]

    comments = _comments_written(
        tmp_path,
        names,
        {"transcriptions": {"Page 1": "een", "Page 2": "two", "Page 3": "drie"}},
        {"translations": {"Page 1": "one", "Page 3": "three"}, "skipped_parts": ["Page 2"]},
    )

    assert _translations_in(comments) == {
        "d_001-page1.jpg": "one",
        "d_001b-page1.jpg": "one",
        "d_001-page1-crop.jpg": "one",
        "d_001-page2.jpg": None,
        "d_001-page3.jpg": "three",
    }


def test_a_front_and_its_back_get_their_own_sides(tmp_path: Path) -> None:
    comments = _comments_written(
        tmp_path,
        ["p.jpg", "p-back.jpg"],
        {"transcriptions": {"Front": "voor", "Back": "achter"}},
        {"translations": {"Front": "front text", "Back": "back text"}},
    )

    assert _translations_in(comments) == {"p.jpg": "front text", "p-back.jpg": "back text"}


def test_a_side_without_text_gets_no_translation(tmp_path: Path) -> None:
    comments = _comments_written(
        tmp_path,
        ["p.jpg", "p-back.jpg"],
        {"transcriptions": {"Back": "achter"}},
        {"translations": {"Back": "back text"}},
    )

    assert _translations_in(comments) == {"p.jpg": None, "p-back.jpg": "back text"}


def test_a_file_that_lost_its_slot_does_not_take_the_winners_translation(tmp_path: Path) -> None:
    comments = _comments_written(
        tmp_path,
        ["p.jpg", "p-front.jpg", "p-back.jpg"],
        {"transcriptions": {"Front": "voor", "Back": "achter"}},
        {"translations": {"Front": "front text", "Back": "back text"}},
    )

    assert _translations_in(comments) == {
        "p.jpg": None,
        "p-front.jpg": "front text",
        "p-back.jpg": "back text",
    }


def test_a_back_scanned_alone_gets_the_translation_of_its_only_text(tmp_path: Path) -> None:
    comments = _comments_written(
        tmp_path,
        ["p-back.jpg"],
        {"transcriptions": {"Front": "achter"}},
        {"translations": {"Front": "back text"}},
    )

    assert _translations_in(comments) == {"p-back.jpg": "back text"}


def test_a_caption_with_no_part_map_puts_its_one_translation_on_every_file(tmp_path: Path) -> None:
    comments = _comments_written(
        tmp_path,
        ["d_001-page1.jpg", "d_001-page2.jpg"],
        {"caption": "een twee"},
        {"translations": {"Full text": "one two"}},
    )

    assert set(_translations_in(comments).values()) == {"one two"}


def test_with_the_pass_off_a_stray_translation_is_not_written(tmp_path: Path) -> None:
    comments = _comments_written(
        tmp_path,
        ["p.jpg"],
        {
            "transcriptions": {"Front": "voor"},
            "translations": {"Front": "stray"},
            "translation": {"target_language": "en"},
        },
        {},
        translate_to=None,
    )

    assert _translations_in(comments) == {"p.jpg": None}


@pytest.mark.parametrize("language", ["en", "Chinese (Simplified)"])
def test_an_earlier_translation_is_not_forwarded_to_the_model(language: str) -> None:
    comment = _comment(_meta("Dear Jan", "My note", translation={"target_language": language}))

    forwarded = utils.combine_group_metadata(
        [{"path": "a.jpg", "metadata": {"userComment": comment}}]
    )

    assert f"[Translation ({language})]" in comment
    assert forwarded["userComment"] == f"My note\n\n{_AI}"
