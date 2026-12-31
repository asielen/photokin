"""Translation edge cases: lost connections, partial answers, copies and long texts."""

import json
import ntpath
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from PIL import Image

from photokin import canonical, core, results_translation, utils
from photokin.tests.test_chunked_groups import (
    _Call,
    _chunk_reply,
    _consolidation_reply,
    _provider_stubbed,
)
from photokin.tests.test_translate_from_results import (
    _COMMENT,
    _Cli,
    _lines,
    _records,
    _stored,
    _write_lines,
    exiftool,
    photokin,
)
from photokin.tests.test_translation_pass import (
    _config,
    _is_translation,
    _only_record,
    _payload,
    _record_reply,
    _replies,
    _sent_labels,
    _translate,
    _translate_all,
    make_file,
    pages,
)

__all__ = ["exiftool", "make_file", "pages", "photokin"]

_TOO_LONG = "x" * 12_001


def _sdk_error(module: str, name: str) -> Exception:
    """Build an SDK's connection error, skipping the test without the SDK."""
    return getattr(pytest.importorskip(module), name)(request=MagicMock())


_TRANSPORT_ERRORS: dict[str, Callable[[], Exception]] = {
    "timeout": lambda: TimeoutError("timed out"),
    "reset": lambda: ConnectionResetError("reset"),
    "openai timeout": lambda: _sdk_error("openai", "APITimeoutError"),
    "openai connection": lambda: _sdk_error("openai", "APIConnectionError"),
    "anthropic timeout": lambda: _sdk_error("anthropic", "APITimeoutError"),
    "anthropic connection": lambda: _sdk_error("anthropic", "APIConnectionError"),
}


@pytest.fixture(params=_TRANSPORT_ERRORS)
def transport_error(request: pytest.FixtureRequest) -> Exception:
    """An error a provider SDK raises when the connection fails."""
    return _TRANSPORT_ERRORS[request.param]()


def _raising(error: Exception) -> Callable[[_Call], Any]:
    def _reply(_call: _Call) -> Any:
        raise error

    return _reply


# --- A connection that fails ------------------------------------------------


def test_a_lost_connection_leaves_the_photo_analyzed_and_untranslated(
    make_file: Callable[[str], str],
    transport_error: Exception,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reply = _replies(_record_reply(transcriptions={"Front": "a"}), _raising(transport_error))

    with _provider_stubbed(reply):
        record = _only_record(core.analyze_photo(make_file("a.jpg"), None, _config()))

    assert record["transcriptions"] == {"Front": "a"}
    assert "translation" not in record
    assert f"could not be made ({type(transport_error).__name__}: " in caplog.text


def test_a_lost_connection_in_consolidation_keeps_the_chunk_answers(
    pages: list[tuple[str, list[str]]],
) -> None:
    def _reply(_index: int, call: _Call) -> Any:
        if not call.images:
            raise TimeoutError("timed out")
        return _chunk_reply(_sent_labels(call))

    with _provider_stubbed(_reply):
        record = _only_record(core.analyze_group_parts(pages, _config(None, budget=2)))

    assert list(record["transcriptions"]) == ["Page 1", "Page 2", "Page 3"]


def test_a_lost_connection_on_the_image_call_still_fails_the_photo(
    make_file: Callable[[str], str], transport_error: Exception
) -> None:
    with (
        _provider_stubbed(_replies(_raising(transport_error))),
        pytest.raises(type(transport_error)),
    ):
        core.analyze_photo(make_file("a.jpg"), None, _config())


@pytest.mark.parametrize("out", ["run.ndjson", "run.json"])
def test_a_lost_connection_fails_one_stored_group_and_the_run_goes_on(
    photokin: _Cli, transport_error: Exception, out: str
) -> None:
    source = photokin.analyze("a.jpg", "b.jpg", out=out)
    calls_left = iter([_raising(transport_error)])
    photokin.reply = _replies(
        _record_reply(), lambda call: next(calls_left, _translate_all)(call)
    )

    calls = photokin.translate(source, "--output-file", f"en-{out}")

    assert len(calls) == 2
    written = photokin.folder / f"en-{out}"
    results = (
        {name: line["result"] for name, line in _records(written).items()}
        if out.endswith(".ndjson")
        else {Path(p).name: r for p, r in json.loads(written.read_text())["results"].items()}
    )
    assert {name: "translations" in result for name, result in results.items()} == {
        "a.jpg": False,
        "b.jpg": True,
    }


# --- A translation that is only partly there --------------------------------

_PARTIAL = {
    "transcriptions": {"Front": "voor", "Back": "achter"},
    "translations": {"Front": "EN voor"},
    "translation": {"target_language": "en"},
}


def test_a_partly_translated_group_is_translated_again(photokin: _Cli) -> None:
    source = _write_lines(photokin.folder / "run.ndjson", _stored("/x/a.jpg", **_PARTIAL))

    calls = photokin.translate(source)

    assert len(calls) == 1
    result = json.loads(photokin.stdout)["result"]
    assert result["translations"] == {"Front": "EN voor", "Back": "EN achter"}


@pytest.mark.parametrize(
    "answered",
    [
        {"translations": {"Front": "a", "Back": "b"}},
        {"translation": {"target_language": "EN", "skipped_parts": ["Back"]}},
    ],
)
def test_a_group_with_every_part_answered_is_left_alone(
    photokin: _Cli, answered: dict[str, Any]
) -> None:
    source = _write_lines(
        photokin.folder / "run.ndjson", _stored("/x/a.jpg", **{**_PARTIAL, **answered})
    )

    assert photokin.translate(source) == []


def test_a_group_that_ends_partial_is_counted_apart_and_names_its_missing_parts(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    source = photokin.analyze("a.jpg", "a-back.jpg")
    photokin.reply = _replies(_record_reply(), lambda _call: {"translations": {"Front": "f"}})

    photokin.translate(source, "--output-file", "en.ndjson", "-s")

    assert (
        "Group a-back.jpg: only partly translated; no translation came back for Back."
        in caplog.text
    )
    assert "Translated 0 group(s); 1 only partly; 0 failed." in caplog.text
    last = _lines(photokin.folder / "en.ndjson")[-1]
    assert last["run"] == "complete"
    assert (last["groups_translated"], last["groups_partial"], last["groups_failed"]) == (0, 1, 0)
    assert "## Translation (en)" in (photokin.folder / "scans" / "a.md").read_text("utf-8")


# --- One path listed twice --------------------------------------------------


@pytest.mark.parametrize("envelope", [True, False])
def test_a_master_and_its_virtual_copy_keep_their_own_placement(
    photokin: _Cli, exiftool: Mock, envelope: bool
) -> None:
    folder = photokin.folder
    Image.new("RGB", (4, 4)).save(folder / "a.jpg")
    path = str(folder / "a.jpg")
    copy = {"write": False, "sidecar_path": str(folder / "copy.md")}
    items = [
        {"path": path, "id": "master", "group": "g1"},
        {"path": path, "id": "copy", "group": "g2", **copy},
    ]
    (folder / "batch.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    source = folder / "run.ndjson"
    photokin.run(folder / "batch.json", "--output-file", source)
    if not envelope:
        _write_lines(source, *(line for line in _lines(source) if "run" not in line))

    photokin.translate(source, "-s", "-w", "--output-file", "en.ndjson")

    assert sorted(sidecar.name for sidecar in folder.glob("*.md")) == ["a.md", "copy.md"]
    (change,) = _lines(folder / "en_changeset.ndjson")
    assert change["id"] == "master"
    assert _COMMENT in change["proposed_changes"]["set"]


def test_a_path_listed_twice_in_one_group_takes_one_call(photokin: _Cli, exiftool: Mock) -> None:
    path = "/x/a.jpg"
    listed = {"variants": [{"path": path}, {"path": path}], "all": [path, path]}
    record = _stored(path, transcriptions={"Front": "a"}, all_variant_files=listed)
    source = _write_lines(
        photokin.folder / "run.ndjson", {**record, "id": 1}, {**record, "id": 2, "write": False}
    )

    calls = photokin.translate(source, "-w", "--output-file", "en.ndjson")

    assert len(calls) == 1
    assert [change["id"] for change in _lines(photokin.folder / "en_changeset.ndjson")] == [1]


# --- Results from another operating system ----------------------------------


def test_paths_spelled_for_another_system_are_still_matched(
    photokin: _Cli, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = results_translation.load_results(str(photokin.analyze("a.jpg", "a-back.jpg")))
    monkeypatch.setattr(utils, "normalize_path", lambda path: path and ntpath.normpath(path))

    with _provider_stubbed(photokin.reply):
        outcome = results_translation.translate_results(stored, _config())

    assert outcome["groups_translated"] == 1
    comments = {
        Path(file.path).name: file.line["patch"][_COMMENT]["value"]
        for file in stored.files
        if file.line is not None
    }
    assert comments["a.jpg"].endswith("[Translation (en)]\nEN Beste Jan")
    assert comments["a-back.jpg"].endswith("[Translation (en)]\nEN xbre 1696")


# --- Translation keys the analysis reply invented ---------------------------

_INVENTED = {"translations": {"Front": "?"}, "translation": {"target_language": "en"}}


@pytest.mark.parametrize("translate_to", [None, "en"])
@pytest.mark.parametrize("budget", [8, 2])
def test_invented_translation_keys_do_not_survive_a_group(
    pages: list[tuple[str, list[str]]], translate_to: str | None, budget: int
) -> None:
    def _reply(_index: int, call: _Call) -> Any:
        if _is_translation(call):
            return ""
        reply = _chunk_reply(_sent_labels(call)) if call.images else _consolidation_reply()
        for record in reply["result"].values():
            record.update(_INVENTED)
        return reply

    with _provider_stubbed(_reply):
        record = _only_record(core.analyze_group_parts(pages, _config(translate_to, budget)))

    assert not _INVENTED.keys() & record.keys()


def test_invented_translation_keys_do_not_survive_a_photo_with_the_pass_off(
    make_file: Callable[[str], str],
) -> None:
    reply = _replies(_record_reply(transcriptions={"Front": "a"}, **_INVENTED))

    with _provider_stubbed(reply):
        record = _only_record(core.analyze_photo(make_file("a.jpg"), None, _config(None)))

    assert not _INVENTED.keys() & record.keys()


# --- A translation too long for the UserComment -----------------------------


def test_the_limit_is_on_the_translation_itself() -> None:
    def _comment(text: str) -> str:
        meta = {
            "ai_caption": "[AI Analysis]: A letter.",
            "translation": {"target_language": "en"},
            canonical.FILE_TRANSLATION_KEY: text,
        }
        patch, _suggestions = canonical.build_canonical_patch(meta, utils.Config())
        return patch[_COMMENT]["value"]

    assert canonical.MAX_COMMENT_TRANSLATION_CHARS == len(_TOO_LONG) - 1
    assert _comment(_TOO_LONG[1:]).endswith(_TOO_LONG[1:])
    assert _comment(_TOO_LONG) == "[AI Analysis]: A letter."


def _long_front(call: _Call) -> dict[str, Any]:
    return {"translations": {**_payload(call)["parts"], "Front": _TOO_LONG}}


def _assert_only_the_front_is_left_out(
    photokin: _Cli, out: str, log: str, front: str = "a.jpg"
) -> None:
    changes = {
        Path(line["path"]).name: line["proposed_changes"]["set"][_COMMENT]
        for line in _lines(photokin.folder / f"{out}_changeset.ndjson")
    }
    records = _records(photokin.folder / f"{out}.ndjson")
    patches = {name: line["patch"][_COMMENT]["value"] for name, line in records.items()}
    for comments in (changes, patches):
        assert "[Translation (en)]" not in comments[front]
        assert comments["a-back.jpg"].endswith("[Translation (en)]\nxbre 1696")
    assert records[front]["result"]["translations"]["Front"] == _TOO_LONG
    assert _TOO_LONG in (photokin.folder / "scans" / "a.md").read_text("utf-8")
    assert log.count("left out of EXIF:UserComment") == 1
    assert f"{front}: its translation is 12001 characters, over the 12000 " in log


def test_an_inline_run_leaves_a_long_translation_out_of_the_comment(
    photokin: _Cli, exiftool: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    transcriptions = {"Front": "Beste Jan", "Back": "xbre 1696"}
    photokin.reply = _replies(_record_reply(transcriptions=transcriptions), _long_front)

    photokin.analyze("a.jpg", "a-back.jpg", flags=("--translate", "en", "-s", "-w"))

    _assert_only_the_front_is_left_out(photokin, "run", caplog.text)


def test_from_results_leaves_a_long_translation_out_of_the_comment(
    photokin: _Cli, exiftool: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    source = photokin.analyze("a.jpg", "a-back.jpg")
    photokin.reply = _replies(_record_reply(), _long_front)

    photokin.translate(source, "-s", "-w", "--output-file", "en.ndjson")

    _assert_only_the_front_is_left_out(photokin, "en", caplog.text)


def test_a_stored_patch_keeps_no_earlier_translation_when_the_new_one_is_too_long(
    photokin: _Cli,
) -> None:
    record = _stored(
        "/x/a.jpg",
        transcriptions={"Front": "a"},
        translations={"Front": "FR a"},
        translation={"target_language": "fr"},
    )
    old_comment = "Note\n\n[AI Analysis]:\n\n[Translation (fr)]\nFR a"
    record["patch"] = {_COMMENT: {"op": "set", "value": old_comment}}
    source = _write_lines(photokin.folder / "run.ndjson", record)
    photokin.reply = _replies(_record_reply(), _long_front)

    photokin.translate(source)

    assert json.loads(photokin.stdout)["patch"] == {}


# --- Text beside an empty section -------------------------------------------


@pytest.mark.parametrize(
    "caption",
    [
        "[Photo]\nBeste Jan\n[Back]\n[No text visible]",
        "Beste Jan\n[Back]\n[No text visible]",
        "[Page 1]\n[No text visible]\n[Page 2]\nBeste Jan",
        "[Front]\n[No text visible]\n[Envelope Back] Beste Jan",
        "[Note in pencil: Beste Jan]\n[Back]\nnone",
    ],
)
def test_text_beside_an_empty_section_is_translated(caption: str) -> None:
    record: dict[str, Any] = {"caption": caption}

    (call,) = _translate(record)

    assert _payload(call)["parts"] == {"Full text": caption}


@pytest.mark.parametrize(
    "caption",
    [
        "[Photo A]\n[No text visible]\n[Photo B]\nblank",
        "[Page 1]\n[No text visible]\n\n[Page 2]\n[No text\nvisible]",
        "[Black and White] none\n[Note 2 Back]: n/a\n[Negative]\n",
    ],
)
def test_a_caption_of_empty_sections_only_makes_no_call(caption: str) -> None:
    assert _translate({"caption": caption}) == []
