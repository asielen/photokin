"""The opt-in translation pass: when it calls the model, and what it records.

Only the provider boundary is stubbed, so the real prompt assembly, tolerant
parsing, chunking and consolidation all run. The stub is the one the chunked
group tests use; a translation call is told apart by its input heading.
"""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from photokin import core, utils
from photokin.errors import ProviderApiError
from photokin.tests.test_chunked_groups import (
    _Call,
    _chunk_reply,
    _consolidation_reply,
    _provider_stubbed,
)

_INPUT_HEADING = "TRANSLATION INPUT (JSON)\n"

_USAGE = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120, "model": "m"}


def _is_translation(call: _Call) -> bool:
    return call.texts[-1].startswith(_INPUT_HEADING)


def _payload(call: _Call) -> dict[str, Any]:
    """The JSON input a translation call carried."""
    return json.loads(call.texts[-1].removeprefix(_INPUT_HEADING))


def _translate_all(call: _Call) -> dict[str, Any]:
    """A compliant reply translating every part the call sent."""
    return {
        "source_language": "nl",
        "translations": {label: f"EN {text}" for label, text in _payload(call)["parts"].items()},
        "skipped_parts": [],
        "notes": [],
    }


def _replies(
    image_reply: Callable[[_Call], Any],
    translation_reply: Callable[[_Call], Any] = _translate_all,
) -> Callable[[int, _Call], Any]:
    """Route each call to its reply: translation, consolidation or image call."""

    def _reply(_index: int, call: _Call) -> Any:
        if _is_translation(call):
            return translation_reply(call)
        return image_reply(call) if call.images else _consolidation_reply()

    return _reply


def _record_reply(**fields: Any) -> Callable[[_Call], dict[str, Any]]:
    """An image call's reply holding one record with ``fields``."""
    record = {
        "keywords": ["Letter"],
        "title": "A letter",
        "category": "Document",
        "ai_caption": "[AI Analysis]: A letter.",
        "date_guess": {"iso": "1696", "confidence": 0.9, "pattern": "Y!"},
        "location_guess": {"country": "Netherlands", "confidence": 0.8},
        "proposed_new_keywords": [],
        **fields,
    }
    return lambda _call: {"result": {"k": json.loads(json.dumps(record))}}


def _config(translate_to: str | None = "en", budget: int = 8) -> utils.Config:
    return utils.Config(
        max_edge=None, no_update_vocab=True, max_images_per_call=budget, translate_to=translate_to
    )


@pytest.fixture
def make_file(tmp_path: Path) -> Callable[[str], str]:
    """Create an empty placeholder scan and return its path."""

    def _make(name: str) -> str:
        path = tmp_path / name
        path.touch()
        return str(path)

    return _make


@pytest.fixture
def pages(make_file: Callable[[str], str]) -> list[tuple[str, list[str]]]:
    """Three one-scan page parts."""
    return [(f"Page {num}", [make_file(f"doc-page{num}.jpg")]) for num in (1, 2, 3)]


def _only_record(data: dict[str, Any]) -> dict[str, Any]:
    (record,) = data["result"].values()
    return record


def _sent_labels(call: _Call) -> list[str]:
    """The page labels an image call's note says it carries."""
    return re.findall(r"are (Page \d+) variants", call.prompt)


class _FakeSession:
    """Builds the session ``translate_record`` takes, without an analyzer run."""

    @staticmethod
    def build(config: utils.Config) -> core._ModelSession:
        return core._ModelSession(object(), "openai", "test-model", [], config, "/scans/doc.jpg")


def _translate(
    record: dict[str, Any], reply: Callable[[_Call], Any] = _translate_all
) -> list[_Call]:
    """Run the pass over ``record`` in place and return the calls it made."""
    with _provider_stubbed(lambda _index, call: reply(call)) as calls:
        core.translate_record(record, _FakeSession.build(_config()))
    return calls


# --- The analyzers ----------------------------------------------------------


def test_flag_off_makes_one_call_and_adds_no_keys(make_file: Callable[[str], str]) -> None:
    reply = _replies(_record_reply(transcriptions={"Front": "Beste Jan"}))

    with _provider_stubbed(reply) as calls:
        record = _only_record(core.analyze_photo(make_file("a.jpg"), None, _config(None)))

    assert len(calls) == 1
    assert "TRANSLATION PASS" not in calls[0].prompt
    assert not {"translations", "translation"} & record.keys()


@pytest.mark.parametrize("translate_to", [None, "", "   "])
def test_flag_off_makes_no_extra_call_for_a_chunked_group(
    pages: list[tuple[str, list[str]]], translate_to: str | None
) -> None:
    reply = _replies(lambda call: _chunk_reply(_sent_labels(call)))

    with _provider_stubbed(reply) as calls:
        core.analyze_group_parts(pages, _config(translate_to, budget=2))

    assert not any(map(_is_translation, calls))
    assert len(calls) == 3


def test_single_photo_is_translated_from_a_text_only_call(make_file: Callable[[str], str]) -> None:
    transcriptions = {"Front": "Beste Jan", "Back": "xbre 1696"}
    reply = _replies(_record_reply(transcriptions=transcriptions))

    with _provider_stubbed(reply) as calls:
        record = _only_record(
            core.analyze_photo(make_file("a.jpg"), make_file("a-back.jpg"), _config("  English "))
        )

    assert [len(call.images) for call in calls] == [2, 0]
    assert calls[1].texts[: len(calls[0].texts)] == calls[0].texts
    assert "TRANSLATION PASS" in calls[1].texts[-2]
    assert _payload(calls[1]) == {
        "target_language": "English",
        "about_the_object": {
            "title": "A letter",
            "category": "Document",
            "date": "1696",
            "location": {"country": "Netherlands", "confidence": 0.8},
        },
        "parts": transcriptions,
    }
    assert record["translations"] == {"Front": "EN Beste Jan", "Back": "EN xbre 1696"}
    assert record["translation"] == {
        "target_language": "English",
        "source_language": "nl",
        "notes": [],
    }


def test_the_transcription_fields_are_the_same_as_without_the_pass(
    make_file: Callable[[str], str],
) -> None:
    reply = _replies(_record_reply(transcriptions={"Front": "Beste Jan"}))
    path = make_file("a.jpg")

    with _provider_stubbed(reply):
        plain = _only_record(core.analyze_photo(path, None, _config(None)))
        translated = _only_record(core.analyze_photo(path, None, _config()))

    added = {"translations", "translation"}
    assert translated.keys() - plain.keys() == added
    untouched = plain.keys() - {"_usage"}
    assert {key: translated[key] for key in untouched} == {key: plain[key] for key in untouched}


def test_single_call_group_is_translated_and_its_usage_summed(
    pages: list[tuple[str, list[str]]],
) -> None:
    reply = _replies(_record_reply(transcriptions={"Page 1": "een", "Page 3": "drie"}))

    with _provider_stubbed(reply) as calls:
        record = _only_record(core.analyze_group_parts(pages, _config()))

    assert len(calls) == 2
    assert record["translations"] == {"Page 1": "EN een", "Page 3": "EN drie"}
    assert record["_usage"]["prompt_tokens"] == 20
    assert record["_usage"]["completion_tokens"] == 10


def test_chunked_group_is_translated_once_after_consolidation(
    pages: list[tuple[str, list[str]]],
) -> None:
    reply = _replies(lambda call: _chunk_reply(_sent_labels(call)))

    with _provider_stubbed(reply) as calls:
        record = _only_record(core.analyze_group_parts(pages, _config(budget=2)))

    assert [bool(call.images) for call in calls] == [True, True, False, False]
    assert [_is_translation(call) for call in calls] == [False, False, False, True]
    assert _payload(calls[3])["about_the_object"]["title"] == "The whole document"
    assert record["translations"] == {f"Page {n}": f"EN text of Page {n}" for n in (1, 2, 3)}
    assert record["_usage"]["total_tokens"] == 60


def test_a_chunks_unattributed_text_is_reported_as_untranslated(
    pages: list[tuple[str, list[str]]], caplog: pytest.LogCaptureFixture
) -> None:
    def _image_reply(call: _Call) -> dict[str, Any]:
        labels = _sent_labels(call)
        return _chunk_reply(labels) if "Page 1" in labels else _record_reply(caption="drie")(call)

    with _provider_stubbed(_replies(_image_reply)):
        record = _only_record(core.analyze_group_parts(pages, _config(budget=2)))

    assert list(record["translations"]) == ["Page 1", "Page 2"]
    assert "[Unattributed] belongs to no part and is not translated" in caplog.text


@pytest.mark.parametrize("error_type", ["rate_limit", "model_not_found"])
def test_a_provider_failure_leaves_the_record_as_the_flag_off_run_has_it(
    make_file: Callable[[str], str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error_type: str,
) -> None:
    reply = _replies(_record_reply(transcriptions={"Front": "Beste Jan"}))
    path = make_file("a.jpg")

    with _provider_stubbed(reply):
        plain = core.analyze_photo(path, None, _config(None))
        answer = core.call_model

        def _fail_translation(client: object, model: str, items: list, urls: list, **kw: Any):
            if not urls:
                raise ProviderApiError(error_type, "no")
            return answer(client, model, items, urls, **kw)

        monkeypatch.setattr(core, "call_model", _fail_translation)
        translated = core.analyze_photo(path, None, _config())

    assert translated == plain
    assert "the translation pass could not be made" in caplog.text


def test_a_truncated_translation_reply_does_not_fail_the_photo(
    make_file: Callable[[str], str], caplog: pytest.LogCaptureFixture
) -> None:
    def _truncated(_call: _Call) -> None:
        raise ProviderApiError("length", "Model output was truncated by max_tokens.")

    reply = _replies(_record_reply(transcriptions={"Front": "Beste Jan"}), _truncated)

    with _provider_stubbed(reply):
        record = _only_record(core.analyze_photo(make_file("a.jpg"), None, _config()))

    assert "translations" not in record
    assert record["transcriptions"] == {"Front": "Beste Jan"}
    assert record["_usage"]["total_tokens"] == 30
    assert "truncated" in caplog.text


# --- The pass on its own ----------------------------------------------------


def test_a_record_without_a_part_map_sends_its_whole_caption() -> None:
    record = {"caption": "[Front]\nBeste Jan\n[Back]\nxbre"}

    (call,) = _translate(record)

    assert _payload(call)["parts"] == {"Full text": "[Front]\nBeste Jan\n[Back]\nxbre"}
    assert record["translations"] == {"Full text": "EN [Front]\nBeste Jan\n[Back]\nxbre"}


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"caption": None},
        {"caption": "  \n"},
        {"caption": "[No text visible]"},
        {"caption": "[Front]\n[No text visible]\n[Back]\nnone"},
        {"caption": "", "transcriptions": {"Front": "  "}},
        {"transcriptions": {"Page 1": "[Blank]"}},
    ],
)
def test_nothing_transcribed_makes_no_call(fields: dict[str, Any]) -> None:
    record = {**fields, "_usage": dict(_USAGE)}

    calls = _translate(record)

    assert calls == []
    assert record == {**fields, "_usage": _USAGE}


def test_an_empty_part_is_not_sent() -> None:
    record = {"transcriptions": {"Front": "[No text visible]", "Back": "Beste Jan"}}

    (call,) = _translate(record)

    assert _payload(call)["parts"] == {"Back": "Beste Jan"}


def test_unknown_labels_and_non_text_values_are_dropped(
    caplog: pytest.LogCaptureFixture,
) -> None:
    record = {"transcriptions": {"Front": "a", "Back": "b"}}
    reply = {
        "source_language": 7,
        "translations": {"Front": "A", "Back": ["b"], "Page 9": "ghost"},
        "skipped_parts": ["Envelope", 3],
        "notes": ["kept", None, "kept"],
    }

    _translate(record, lambda _call: reply)

    assert record["translations"] == {"Front": "A"}
    assert record["translation"] == {
        "target_language": "en",
        "source_language": None,
        "notes": ["kept"],
    }
    assert "'Back', 'Envelope', 'Page 9'" in caplog.text
    assert "no translation came back for Back" in caplog.text


def test_a_part_already_in_the_target_language_is_recorded_as_skipped() -> None:
    record = {"transcriptions": {"Front": "a", "Back": "Hello"}}
    reply = {"source_language": "nl", "translations": {"Front": "A"}, "skipped_parts": ["Back"]}

    _translate(record, lambda _call: reply)

    assert record["translations"] == {"Front": "A"}
    assert record["translation"]["skipped_parts"] == ["Back"]


def test_every_part_skipped_leaves_no_translations_map() -> None:
    record = {"transcriptions": {"Front": "Hello"}}

    _translate(record, lambda _call: {"source_language": "en", "skipped_parts": ["Front"]})

    assert "translations" not in record
    assert record["translation"]["skipped_parts"] == ["Front"]


@pytest.mark.parametrize(
    "reply",
    ["", "  ", "not json", "[1, 2]", {}, {"translations": "text"}, {"translations": {"X": "y"}}],
)
def test_an_unusable_reply_leaves_the_record_without_translation_keys(
    reply: Any, caplog: pytest.LogCaptureFixture
) -> None:
    fields = {"caption": "a", "transcriptions": {"Front": "a"}, "ai_caption": "x"}
    record = dict(fields)

    _translate(record, lambda _call: reply)

    assert {key: value for key, value in record.items() if key != "_usage"} == fields
    assert any(entry.levelname == "WARNING" for entry in caplog.records)


def test_translation_keys_the_analysis_reply_invented_are_not_kept() -> None:
    record = {"transcriptions": {"Front": "a"}, "translations": {"Front": "?"}, "translation": 1}

    _translate(record, lambda _call: "")

    assert not {"translations", "translation"} & record.keys()


def test_long_text_is_split_by_part_and_the_answers_merged() -> None:
    page = "x" * (core._TRANSLATION_CALL_MAX_CHARS // 2)
    record = {"transcriptions": {f"Page {n}": page for n in (1, 2, 3)}}

    def _reply(call: _Call) -> dict[str, Any]:
        labels = list(_payload(call)["parts"])
        return {**_translate_all(call), "notes": ["shared", f"note {labels[0]}"]}

    calls = _translate(record, _reply)

    assert [list(_payload(call)["parts"]) for call in calls] == [["Page 1", "Page 2"], ["Page 3"]]
    assert list(record["translations"]) == ["Page 1", "Page 2", "Page 3"]
    assert record["translation"]["notes"] == ["shared", "note Page 1", "note Page 3"]


def test_one_failed_call_of_several_keeps_the_others(caplog: pytest.LogCaptureFixture) -> None:
    page = "x" * core._TRANSLATION_CALL_MAX_CHARS
    record = {"transcriptions": {"Page 1": page, "Page 2": page}}

    _translate(
        record, lambda call: "" if "Page 1" in _payload(call)["parts"] else _translate_all(call)
    )

    assert list(record["translations"]) == ["Page 2"]
    assert "no translation came back for Page 1" in caplog.text


@pytest.mark.parametrize(
    ("lengths", "expected"),
    [
        ([], []),
        ([3, 3, 4], [[0, 1, 2]]),
        ([3, 3, 5], [[0, 1], [2]]),
        ([4, 25, 4], [[0], [1], [2]]),
    ],
)
def test_parts_are_packed_whole_and_in_order(lengths: list[int], expected: list[list[int]]) -> None:
    parts = {str(index): "x" * length for index, length in enumerate(lengths)}

    batches = core._batch_parts_by_length(parts, 10)

    assert [[int(label) for label in batch] for batch in batches] == expected


def test_cost_is_summed_only_when_the_record_already_had_one() -> None:
    call_usage = {**_USAGE, "total_cost_usd": 0.5}

    with_cost = core._usage_with_extra_calls({**_USAGE, "total_cost_usd": 0.25}, [call_usage])
    without_cost = core._usage_with_extra_calls(_USAGE, [call_usage])

    assert with_cost["total_cost_usd"] == 0.75
    assert with_cost["total_tokens"] == 240
    assert "total_cost_usd" not in without_cost
