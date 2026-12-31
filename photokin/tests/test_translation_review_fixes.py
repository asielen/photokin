"""Translation edge cases: lost connections, partial answers, copies and long texts."""

import json
import ntpath
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock

import pytest
from PIL import Image

from photokin import canonical, core, errors, results_translation, utils
from photokin.errors import ProviderApiError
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
    _FakeSession,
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
    long = {"Front": _TOO_LONG, "Back": "achter"}
    photokin.reply = _replies(_record_reply(transcriptions=long))
    source = photokin.analyze("a.jpg", "a-back.jpg")
    photokin.reply = _replies(_record_reply(), _failing_for_part("Back"))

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


def _failing_for_part(label: str) -> Callable[[_Call], Any]:
    """Translate every call but the one that carries ``label``, whose reply is unusable."""
    return lambda call: "" if label in _payload(call)["parts"] else _translate_all(call)


def _translated_output(folder: Path, out: str) -> dict[str, dict[str, Any]]:
    """The analysis records of an output file of either format, by file name."""
    if out.endswith(".ndjson"):
        return {name: line["result"] for name, line in _records(folder / out).items()}
    results = json.loads((folder / out).read_text(encoding="utf-8"))["results"]
    return {Path(path).name: result for path, result in results.items()}


_LONG_PAGES = {f"Page {n}": f"{n}" * 12_000 for n in (1, 2, 3)}
_ONE_PAGE_HELD = {
    "transcriptions": _LONG_PAGES,
    "translations": {"Page 2": "EN two"},
    "translation": {
        "target_language": "en",
        "source_language": "nl",
        "notes": ["old", "shared"],
        "skipped_parts": [],
    },
    "_usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
}


def test_a_retry_sends_only_the_pending_parts_and_merges_the_answer(
    photokin: _Cli, exiftool: Mock
) -> None:
    record = _stored("/x/doc-page2.jpg", **_ONE_PAGE_HELD)
    comment = "Note\n\n[AI Analysis]:\n\n[Translation (en)]\nEN two"
    record["patch"] = {_COMMENT: {"op": "set", "value": comment}}
    source = _write_lines(photokin.folder / "run.ndjson", record)

    def _reply(call: _Call) -> dict[str, Any]:
        (label,) = _payload(call)["parts"]
        if label == "Page 3":
            return {"source_language": "fr", "skipped_parts": [label], "notes": ["new"]}
        return {
            "source_language": "fr",
            "translations": {label: "EN one"},
            "notes": ["shared", "newer"],
        }

    photokin.reply = _replies(_record_reply(), _reply)
    calls = photokin.translate(source)

    assert [list(_payload(call)["parts"]) for call in calls] == [["Page 1"], ["Page 3"]]
    line = json.loads(photokin.stdout)
    assert list(line["result"]["translations"].items()) == [
        ("Page 1", "EN one"),
        ("Page 2", "EN two"),
    ]
    assert line["result"]["translation"] == {
        "target_language": "en",
        "source_language": "nl",
        "notes": ["old", "shared", "newer", "new"],
        "skipped_parts": ["Page 3"],
    }
    assert line["result"]["_usage"]["prompt_tokens"] == 120
    assert line["usage"]["prompt_tokens"] == 120
    assert line["patch"][_COMMENT]["value"].startswith("Note")


def test_a_retry_that_fails_in_part_loses_nothing_the_record_held(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    source = _write_lines(photokin.folder / "run.ndjson", _stored("/x/a.jpg", **_ONE_PAGE_HELD))
    photokin.reply = _replies(_record_reply(), _failing_for_part("Page 1"))

    calls = photokin.translate(source)

    assert len(calls) == 2
    assert list(json.loads(photokin.stdout)["result"]["translations"]) == ["Page 2", "Page 3"]
    assert "Translated 0 group(s); 1 only partly; 0 failed." in caplog.text


def test_a_retry_that_fails_whole_leaves_the_record_unchanged(photokin: _Cli) -> None:
    source = _write_lines(photokin.folder / "run.ndjson", _stored("/x/a.jpg", **_ONE_PAGE_HELD))
    photokin.reply = _replies(_record_reply(), lambda _call: "")

    photokin.translate(source, code=2)

    assert photokin.stdout == source.read_text(encoding="utf-8")


def test_a_retry_starts_from_the_record_that_holds_most(photokin: _Cli) -> None:
    listed = {"all_variant_files": {"all": ["/x/a.jpg", "/x/b.jpg"]}}
    source = _write_lines(
        photokin.folder / "run.ndjson",
        _stored("/x/a.jpg", transcriptions=_LONG_PAGES, **listed),
        _stored("/x/b.jpg", **_ONE_PAGE_HELD, **listed),
    )

    calls = photokin.translate(source)

    assert [list(_payload(call)["parts"]) for call in calls] == [["Page 1"], ["Page 3"]]
    results = [json.loads(line)["result"] for line in photokin.stdout.splitlines()]
    assert [list(r["translations"]) for r in results] == [list(_LONG_PAGES)] * 2
    assert results[0]["translations"]["Page 2"] == "EN two"


def test_another_language_sends_every_part_again(photokin: _Cli) -> None:
    held = {**_ONE_PAGE_HELD, "translation": {"target_language": "fr", "notes": ["old"]}}
    source = _write_lines(photokin.folder / "run.ndjson", _stored("/x/a.jpg", **held))

    calls = photokin.translate(source)

    assert len(calls) == 3
    result = json.loads(photokin.stdout)["result"]
    assert result["translations"] == {k: f"EN {text}" for k, text in _LONG_PAGES.items()}
    assert result["translation"]["notes"] == []


# --- A part the model returned nothing for ----------------------------------


@pytest.mark.parametrize("empty", [{}, {"Back": ""}, {"Back": None}])
def test_a_part_a_usable_reply_omits_is_settled(
    photokin: _Cli, caplog: pytest.LogCaptureFixture, empty: dict[str, Any]
) -> None:
    stored = _stored("/x/a.jpg", transcriptions={"Front": "voor", "Back": "[illegible]"})
    source = _write_lines(photokin.folder / "run.ndjson", stored)
    photokin.reply = _replies(
        _record_reply(), lambda _call: {"translations": {"Front": "front", **empty}}
    )

    photokin.translate(source, "--output-file", "en.ndjson")

    (line,) = _records(photokin.folder / "en.ndjson").values()
    assert line["result"]["translations"] == {"Front": "front"}
    assert line["result"]["translation"]["unanswered_parts"] == ["Back"]
    assert (
        "Group a.jpg: the model returned nothing for Back; it will not be retried automatically."
        in caplog.text
    )
    assert "Translated 1 group(s); 0 only partly; 0 failed." in caplog.text
    assert photokin.translate(photokin.folder / "en.ndjson") == []


def test_a_photo_whose_only_part_is_omitted_is_settled(photokin: _Cli) -> None:
    source = _write_lines(
        photokin.folder / "run.ndjson", _stored("/x/a.jpg", transcriptions={"Front": "[illegible]"})
    )
    photokin.reply = _replies(
        _record_reply(), lambda _call: {"translations": {}, "skipped_parts": []}
    )

    photokin.translate(source, "--output-file", "en.ndjson", "-s")

    (line,) = _records(photokin.folder / "en.ndjson").values()
    assert "translations" not in line["result"]
    assert line["result"]["translation"]["unanswered_parts"] == ["Front"]
    assert photokin.translate(photokin.folder / "en.ndjson") == []


def test_a_part_whose_answer_was_dropped_stays_pending() -> None:
    record: dict[str, Any] = {"transcriptions": {"Front": "a", "Back": "b"}}

    _translate(record, lambda _call: {"translations": {"Front": "A", "back side": "B"}})

    assert "unanswered_parts" not in record["translation"]
    assert core._unanswered_parts(record["transcriptions"], record) == ["Back"]


def test_a_failed_call_beside_an_omitted_part_keeps_the_two_apart() -> None:
    record: dict[str, Any] = {
        "transcriptions": {"Page 1": _TOO_LONG, "Page 2": "a", "Page 3": "[stamp]"}
    }

    def _reply(call: _Call) -> Any:
        return "" if "Page 1" in _payload(call)["parts"] else {"translations": {"Page 2": "A"}}

    _translate(record, _reply)

    assert record["translation"]["unanswered_parts"] == ["Page 3"]
    assert core._unanswered_parts(record["transcriptions"], record) == ["Page 1"]


# --- A local file error is not a failed call --------------------------------


def _dumping(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the stubbed calls write their request dump, as every adapter does."""
    answer = core.call_model

    def _call_model(*args: Any, dump_request: Any = None, **kwargs: Any) -> Any:
        if dump_request:
            dump_request({})
        return answer(*args, **kwargs)

    monkeypatch.setattr(core, "call_model", _call_model)


def test_only_connection_errors_count_as_a_failed_call() -> None:
    failed = errors.failed_call_types()

    assert issubclass(TimeoutError, failed)
    assert issubclass(ConnectionResetError, failed)
    assert not issubclass(PermissionError, failed)
    assert not issubclass(OSError, failed)


def test_a_dump_folder_that_cannot_be_made_is_not_a_failed_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").touch()
    config = _config()
    config.debug_dump_llm_request = True
    config.debug_dump_dir = str(tmp_path / "file" / "debug")

    with _provider_stubbed(_replies(_record_reply())):
        _dumping(monkeypatch)
        with pytest.raises((NotADirectoryError, FileExistsError)):
            core.translate_record({"caption": "a"}, _FakeSession.build(config))


def test_a_dump_writer_that_cannot_be_built_is_not_a_failed_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core, "_build_llm_dump_writer", Mock(side_effect=TimeoutError("share")))

    with pytest.raises(TimeoutError):
        _translate({"caption": "a"})


# --- A connection that stays down, or an error fatal to the run -------------


def _many(out: str, folder: Path, names: str) -> Path:
    """A results file of either format holding one single-file group per letter."""
    lines = [_stored(f"/x/{name}.jpg", transcriptions={"Front": name}) for name in names]
    if out.endswith(".ndjson"):
        return _write_lines(folder / f"run-{out}", *lines)
    document = {"results": {line["path"]: line["result"] for line in lines}, "files": {}}
    (folder / f"run-{out}").write_text(json.dumps(document), encoding="utf-8")
    return folder / f"run-{out}"


def _raising_for(names: str, error: Exception) -> Callable[[_Call], Any]:
    def _reply(call: _Call) -> Any:
        if _payload(call)["parts"]["Front"] in names:
            raise error
        return _translate_all(call)

    return _reply


def _wrapped_timeout() -> ProviderApiError:
    """A connection failure as the Gemini adapter reports it."""
    error = ProviderApiError("api_error", "timed out")
    error.__cause__ = TimeoutError("timed out")
    return error


@pytest.mark.parametrize("out", ["en.ndjson", "en.json"])
@pytest.mark.parametrize("error", [TimeoutError("timed out"), _wrapped_timeout()])
def test_three_lost_connections_in_a_row_stop_the_run(
    photokin: _Cli, caplog: pytest.LogCaptureFixture, out: str, error: Exception
) -> None:
    source = _many(out, photokin.folder, "abcdefg")
    photokin.reply = _replies(_record_reply(), _raising_for("bcdefg", error))

    calls = photokin.translate(source, "--output-file", out, code=2)

    assert len(calls) == 4
    results = _translated_output(photokin.folder, out)
    assert ["translations" in result for result in results.values()] == [True] + [False] * 6
    message = (
        "The connection looks down: 3 groups in a row could not reach the provider. "
        "3 group(s) were not attempted."
    )
    assert caplog.text.count(message) == 1
    if out == "en.ndjson":
        last = _lines(photokin.folder / out)[-1]
        assert last["run"] == "fatal"
        assert last["error"]["type"] == "connection_lost"
        assert last["groups_translated"] == 1
        assert last["groups_failed"] == 3
        assert last["groups_not_attempted"] == 3


def test_a_stopped_run_still_writes_the_sidecars_of_what_it_translated(photokin: _Cli) -> None:
    names = ("a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg")
    source = photokin.analyze(*names)
    replies = iter([_translate_all])
    photokin.reply = _replies(
        _record_reply(), lambda call: next(replies, _raising(TimeoutError()))(call)
    )

    photokin.translate(source, "-s", "--output-file", "en.ndjson", code=2)

    assert [path.name for path in (photokin.folder / "scans").glob("*.md")] == ["a.md"]


@pytest.mark.parametrize(
    "between", [_translate_all, _raising(ProviderApiError("rate_limit", "slow down"))]
)
def test_any_answer_resets_the_count_of_lost_connections(
    photokin: _Cli, between: Callable[[_Call], Any]
) -> None:
    source = _many("en.ndjson", photokin.folder, "abcdef")
    lost = _raising(TimeoutError("timed out"))
    replies = iter([lost, lost, between, lost, lost, _translate_all])
    photokin.reply = _replies(_record_reply(), lambda call: next(replies)(call))

    calls = photokin.translate(source, "--output-file", "en.ndjson")

    assert len(calls) == 6
    last = _lines(photokin.folder / "en.ndjson")[-1]
    assert (last["run"], last["groups_not_attempted"]) == ("complete", 0)


@pytest.mark.parametrize("out", ["en.ndjson", "en.json"])
@pytest.mark.parametrize(
    "error", [ProviderApiError("api_status", "bad key", status_code=401), PermissionError("debug")]
)
def test_an_error_fatal_to_the_run_keeps_what_was_translated(
    photokin: _Cli, out: str, error: Exception
) -> None:
    source = _many(out, photokin.folder, "abcd")
    photokin.reply = _replies(_record_reply(), _raising_for("bcd", error))

    calls = photokin.translate(source, "--output-file", out, code=2)

    assert len(calls) == 2
    results = _translated_output(photokin.folder, out)
    assert ["translations" in result for result in results.values()] == [True, False, False, False]


def test_a_fatal_error_on_the_first_call_leaves_an_earlier_output_alone(photokin: _Cli) -> None:
    source = _many("en.json", photokin.folder, "ab")
    output = photokin.folder / "en.json"
    output.write_text("{}", encoding="utf-8")
    photokin.reply = _replies(
        _record_reply(), _raising(ProviderApiError("model_not_found", "gone"))
    )

    photokin.translate(source, "--output-file", output, code=2)

    assert output.read_text(encoding="utf-8") == "{}"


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
