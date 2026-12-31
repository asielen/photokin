"""``--translate LANG --from-results PATH``: translating an earlier run's results.

The results files are written by the real CLI with only the provider stubbed,
so they are exactly what a run leaves behind. The images are then deleted
unless a test needs them, which is what proves none is opened.
"""

import json
import logging
import shutil
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from PIL import Image

from photokin import cli, results_translation, utils
from photokin.errors import ProviderApiError
from photokin.tests.test_chunked_groups import _Call, _provider_stubbed
from photokin.tests.test_translation_pass import (
    _is_translation,
    _payload,
    _record_reply,
    _replies,
    _translate_all,
)

_COMMENT = "EXIF:UserComment"
_LETTER = {"Front": "Beste Jan", "Back": "xbre 1696"}


class _Cli:
    """Runs the CLI in a folder against canned replies."""

    def __init__(self, folder: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
        self.folder = folder
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        self.stdout = ""
        self.reply: Callable[[int, _Call], Any] = _replies(_record_reply(transcriptions=_LETTER))

    def run(self, *argv: str | Path, code: int | None = None) -> list[_Call]:
        """Run ``photokin`` and return the model calls it made.

        Args:
            *argv: The arguments; the provider is added.
            code: The exit code expected, ``None`` for a plain return.

        Returns:
            The captured calls.
        """
        arguments = ["photokin", "--provider", "openai", "--no-update-vocab", *map(str, argv)]
        self.monkeypatch.setattr("sys.argv", arguments)
        self.capsys.readouterr()
        with _provider_stubbed(self.reply) as calls:
            if code is None:
                cli.main()
            else:
                with pytest.raises(SystemExit) as exit_info:
                    cli.main()
                assert exit_info.value.code == code
        self.stdout = self.capsys.readouterr().out
        return calls

    def translate(self, results: Path, *argv: str | Path, code: int | None = None) -> list[_Call]:
        """Run ``--translate en --from-results results``."""
        return self.run("--translate", "en", "--from-results", results, *argv, code=code)

    def analyze(self, *names: str, out: str = "run.ndjson", flags: tuple[str, ...] = ()) -> Path:
        """Analyze files of these names in a ``scans`` folder and return the results file."""
        scans = self.folder / "scans"
        shutil.rmtree(scans, ignore_errors=True)
        scans.mkdir()
        for name in names:
            Image.new("RGB", (4, 4)).save(scans / name)
        results = self.folder / out
        self.run(scans, "--output-file", results, *flags)
        return results

    def delete_images(self) -> None:
        """Remove every analyzed image."""
        shutil.rmtree(self.folder / "scans")


@pytest.fixture
def photokin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any) -> Iterator[_Cli]:
    for name in ("EXIFTOOL_FIELDS", "EXIFTOOL_WRITE_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    yield _Cli(tmp_path, monkeypatch, capsys)
    # The CLI's handler holds this test's captured stderr, which pytest closes.
    package_logger = logging.getLogger("photokin")
    for handler in list(package_logger.handlers):
        if handler.get_name() == cli._LOG_HANDLER_NAME:
            package_logger.removeHandler(handler)


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _records(path: Path) -> dict[str, dict[str, Any]]:
    """The ``ok`` records of an NDJSON file, by file name."""
    return {Path(line["path"]).name: line for line in _lines(path) if line.get("status") == "ok"}


def _write_lines(path: Path, *records: dict[str, Any]) -> Path:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    return path


def _stored(path: str, **result: Any) -> dict[str, Any]:
    """A hand-made ``ok`` record of a file alone in its group."""
    return {"path": path, "status": "ok", "result": result}


# --- Round trips ------------------------------------------------------------


def test_ndjson_in_gives_the_same_records_translated(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg", "a-back.jpg", "b.jpg")
    before = source.read_bytes()
    photokin.delete_images()

    calls = photokin.translate(source, "--output-file", "en.ndjson")

    assert [call.images for call in calls] == [[], []]
    assert all(map(_is_translation, calls))
    assert _payload(calls[0])["parts"] == _LETTER
    assert source.read_bytes() == before
    old, new = _records(source), _records(photokin.folder / "en.ndjson")
    assert list(new) == list(old)
    for name, record in new.items():
        result = record["result"]
        assert result.pop("translations") == {
            "Front": "EN Beste Jan",
            "Back": "EN xbre 1696",
        }
        assert result.pop("translation")["target_language"] == "en"
        assert result.pop("_usage")["total_tokens"] == 30
        assert record["usage"]["total_tokens"] == 30
        del old[name]["result"]["_usage"]
        assert result == old[name]["result"]


def test_the_earlier_envelope_is_kept_verbatim_inside_this_runs_own(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg")

    photokin.translate(source, "--output-file", "en.ndjson")

    written = (photokin.folder / "en.ndjson").read_text(encoding="utf-8").splitlines()
    envelope = [line for line in source.read_text("utf-8").splitlines() if '"run"' in line]
    assert [line for line in written[2:-1] if '"run"' in line] == envelope
    first, plan, last = (json.loads(written[index]) for index in (0, 1, -1))
    assert (first["run"], plan["run"], last["run"]) == ("start", "plan", "complete")
    assert plan["plan"]["groups_to_translate"] == 1
    assert (last["groups_translated"], last["groups_failed"]) == (1, 0)


def test_aggregate_in_gives_an_aggregate_with_everything_else_equal(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg", "a-back.jpg", out="run.json")
    photokin.delete_images()

    calls = photokin.translate(source, "--output-file", "en.json")

    assert len(calls) == 1
    old = json.loads(source.read_text("utf-8"))
    new = json.loads((photokin.folder / "en.json").read_text("utf-8"))
    for path, result in new["results"].items():
        assert result.pop("translations")["Back"] == "EN xbre 1696"
        del result["translation"], result["_usage"], old["results"][path]["_usage"]
    assert new == old


@pytest.mark.parametrize("out", ["run.ndjson", "run.json"])
def test_stdout_carries_the_input_format(photokin: _Cli, out: str) -> None:
    source = photokin.analyze("a.jpg", out=out)

    photokin.translate(source)

    documents = (
        [json.loads(photokin.stdout)]
        if out.endswith(".json")
        else [json.loads(line) for line in photokin.stdout.splitlines()]
    )
    assert "EN Beste Jan" in json.dumps(documents)


def test_redirected_utf16_output_and_unusual_separators_are_read(photokin: _Cli) -> None:
    record = _stored("/x/a.jpg", transcriptions={"Front": "een\u2028twee"})
    source = photokin.folder / "run.txt"
    source.write_text(json.dumps(record, ensure_ascii=False) + "\r\n", encoding="utf-16")

    (call,) = photokin.translate(source, "--output-file", "en.ndjson")

    assert _payload(call)["parts"] == {"Front": "een\u2028twee"}


def test_the_photo_context_reaches_the_translator(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg")

    (call,) = photokin.translate(source, "--photo-context-text", "The De Schepper family")

    assert "The De Schepper family" in call.prompt


# --- Equivalence with the inline pass ---------------------------------------

_PAGES = {"Page 1": "een", "Page 2": "twee", "Page 3": "drie"}
_SHAPES = {
    "front and back": (("a.jpg", "a-back.jpg"), _LETTER),
    "lone back": (("a-back.jpg",), {"Front": "Beste"}),
    "document with an untagged first page": (
        ("doc.jpg", "doc-page2.jpg", "doc-page2_b.jpg", "doc-page3.jpg"),
        _PAGES,
    ),
    "album page and its back": (("x-album-page1.jpg", "x-album-page1-back.jpg"), _LETTER),
    "crop and displaced master": (("a.jpg", "a.tif", "a-crop.jpg", "a_b.jpg"), {"Front": "Beste"}),
    "untagged file unseated by a front": (("a.jpg", "a-front.jpg", "a-back.jpg"), _LETTER),
    "attached object": (("a.jpg", "a-envelope.jpg"), {"Front": "Beste", "Envelope": "Aan"}),
    "caption only": (("a.jpg", "a-back.jpg"), None),
}


@pytest.mark.parametrize("out", ["run.ndjson", "run.json"])
@pytest.mark.parametrize("shape", _SHAPES)
def test_sidecars_and_patches_equal_the_inline_ones(
    photokin: _Cli, monkeypatch: pytest.MonkeyPatch, shape: str, out: str
) -> None:
    names, transcriptions = _SHAPES[shape]
    text = {"transcriptions": transcriptions} if transcriptions else {"caption": "Beste Jan"}
    photokin.reply = _replies(_record_reply(**text))
    scans = photokin.folder / "scans"

    def _sidecars() -> dict[str, str]:
        return {path.name: path.read_text("utf-8") for path in scans.glob("*.md")}

    inline_file = photokin.analyze(*names, out=out, flags=("-s", "--translate", "en"))
    inline = _sidecars(), inline_file.read_text("utf-8")
    source = photokin.analyze(*names, out=out, flags=("-s",))
    plain = _sidecars()

    photokin.translate(source, "--output-file", f"en-{out}", "-s")

    assert _sidecars() == inline[0]
    assert _sidecars() != plain
    if out == "run.ndjson":
        inline_file.write_text(inline[1], encoding="utf-8")
        old, new = _records(inline_file), _records(photokin.folder / "en-run.ndjson")
        assert {n: r["patch"] for n, r in new.items()} == {n: r["patch"] for n, r in old.items()}
        assert new == old


def test_a_sidecar_still_credits_the_analysis_to_its_own_provider(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg", flags=("-s",))

    photokin.translate(source, "--provider", "anthropic", "-s")

    sidecar = (photokin.folder / "scans" / "a.md").read_text("utf-8")
    assert "analyzed_by: \"ChatGPT test-model" in sidecar
    assert "## Translation (en)" in sidecar


# --- One call per group, and none where it is not needed --------------------


def test_a_group_of_several_files_takes_one_call(photokin: _Cli) -> None:
    photokin.reply = _replies(_record_reply(transcriptions=_PAGES))
    source = photokin.analyze("doc-page1.jpg", "doc-page2.jpg", "doc-page3.jpg")

    calls = photokin.translate(source, "--output-file", "en.ndjson")

    assert len(calls) == 1
    assert len(_records(photokin.folder / "en.ndjson")) == 3


def test_records_with_nothing_to_translate_pass_through_verbatim(photokin: _Cli) -> None:
    done = {"target_language": "EN", "source_language": "en", "skipped_parts": ["Front"]}
    kept = [
        _stored("/x/blank.jpg", caption="[No text visible]"),
        {"path": "/x/bad.jpg", "status": "error", "error": {"type": "rate_limit"}},
        _stored("/x/done.jpg", transcriptions={"Front": "a"}, translation=done),
    ]
    source = _write_lines(photokin.folder / "run.ndjson", *kept)

    calls = photokin.translate(source)

    assert calls == []
    assert photokin.stdout == source.read_text("utf-8")


def test_another_language_is_translated_again_and_replaced(photokin: _Cli) -> None:
    record = _stored(
        "/x/a.jpg",
        transcriptions={"Front": "a", "Back": "b"},
        translations={"Front": "FR a", "Back": "FR b"},
        translation={"target_language": "fr", "source_language": "nl", "notes": ["old"]},
    )
    source = _write_lines(photokin.folder / "run.ndjson", record)
    photokin.reply = _replies(
        _record_reply(), lambda _call: {"translations": {"Front": "EN a"}, "skipped_parts": ["Back"]}
    )

    photokin.translate(source)

    result = json.loads(photokin.stdout)["result"]
    assert result["translations"] == {"Front": "EN a"}
    assert result["translation"] == {
        "target_language": "en",
        "source_language": None,
        "notes": [],
        "skipped_parts": ["Back"],
    }


def test_groups_with_the_same_text_are_not_confused(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg", "b.jpg")

    assert len(photokin.translate(source)) == 2


# --- Failures ---------------------------------------------------------------


def _failing_for(text: str, error: str) -> Callable[[_Call], Any]:
    """A translation reply that fails for the group holding ``text``."""

    def _reply(call: _Call) -> Any:
        if text in _payload(call)["parts"].values():
            raise ProviderApiError(error, "no")
        return _translate_all(call)

    return _reply


def test_a_failed_group_is_left_untouched_and_logged(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    records = [_stored(f"/x/{n}.jpg", transcriptions={"Front": n}) for n in ("a", "b")]
    source = _write_lines(photokin.folder / "run.ndjson", *records)
    photokin.reply = _replies(_record_reply(), _failing_for("a", "rate_limit"))

    photokin.translate(source)

    first, second = map(json.loads, photokin.stdout.splitlines())
    assert first == records[0]
    assert second["result"]["translations"] == {"Front": "EN b"}
    assert "Group a.jpg: not translated; its records are unchanged." in caplog.text


def test_every_group_failing_exits_2_with_the_records_written(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    source = _write_lines(
        photokin.folder / "run.ndjson", _stored("/x/a.jpg", transcriptions={"Front": "a"})
    )
    photokin.reply = _replies(_record_reply(), _failing_for("a", "rate_limit"))

    photokin.translate(source, "--output-file", "en.ndjson", code=2)

    assert "nothing was translated" in caplog.text
    assert _records(photokin.folder / "en.ndjson") == _records(source)
    assert _lines(photokin.folder / "en.ndjson")[-1]["run"] == "fatal"


def test_a_run_fatal_error_stops_at_the_first_call(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    records = [_stored(f"/x/{n}.jpg", transcriptions={"Front": n}) for n in ("a", "b")]
    source = _write_lines(photokin.folder / "run.ndjson", *records)
    photokin.reply = _replies(_record_reply(), _failing_for("a", "model_not_found"))

    calls = photokin.translate(source, "--output-file", "en.ndjson", code=2)

    assert len(calls) == 1
    assert "model_not_found" in caplog.text
    assert _lines(photokin.folder / "en.ndjson")[-1]["error"]["type"] == "model_not_found"


def test_a_cancel_file_passes_the_rest_on_untranslated(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg", "b.jpg")
    stop = photokin.folder / "stop"

    def _then_cancel(call: _Call) -> Any:
        stop.touch()
        return _translate_all(call)

    photokin.reply = _replies(_record_reply(), _then_cancel)
    calls = photokin.translate(source, "--output-file", "en.ndjson", "--cancel-file", stop)

    written = _records(photokin.folder / "en.ndjson")
    assert len(calls) == 1
    assert ["translations" in record["result"] for record in written.values()] == [True, False]
    assert _lines(photokin.folder / "en.ndjson")[-1]["run"] == "cancelled"


# --- Refusals and the plan --------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--from-results", "run.ndjson"], "`--from-results` only works with --translate"),
        (["scans", "--translate", "en", "--from-results", "run.ndjson"], "`scans` was given too"),
        (
            ["--folder", "scans", "--translate", "en", "--from-results", "run.ndjson"],
            "`scans` was given too",
        ),
        (["--translate", "en", "--from-results", "gone.ndjson"], "gone.ndjson` not found"),
        (["--translate", "en", "--from-results", "notes.txt"], "line 1 is not valid JSON"),
        (["--translate", "en", "--from-results", "empty.json"], "it holds no photokin results"),
        (
            ["--translate", "en", "--from-results", "run.ndjson", "--output-file", "en.json"],
            "is not .ndjson, the format of the results",
        ),
        (
            ["--translate", "en", "--from-results", "run.ndjson", "-r"],
            "`-r` belongs to an analysis",
        ),
        (
            ["--translate", "en", "--from-results", "run.ndjson", "--back", "b.jpg"],
            "`--back b.jpg` only applies to a single photo",
        ),
        (
            ["--translate", "en", "--from-results", "run.ndjson", "--generate-manifest", "m.json"],
            "`--generate-manifest` and `--from-results` each run on their own",
        ),
        (
            ["--translate", "en", "--from-results", "run.ndjson", "--revert-changeset", "c"],
            "`--revert-changeset` and `--from-results` each run on their own",
        ),
        (
            [
                *("--translate", "en", "--from-results", "run.ndjson", "-w"),
                *("--exiftool-fields", "XMP-dc:Title"),
            ],
            "leaves out EXIF:UserComment",
        ),
    ],
)
def test_usage_errors(
    photokin: _Cli, caplog: pytest.LogCaptureFixture, argv: list[str], message: str
) -> None:
    photokin.analyze("a.jpg")
    (photokin.folder / "notes.txt").write_text("Dear diary", encoding="utf-8")
    (photokin.folder / "empty.json").write_text('{"items": []}', encoding="utf-8")

    calls = photokin.run(*argv, code=2)

    assert calls == []
    assert message in caplog.text


@pytest.mark.parametrize("spelling", ["run.ndjson", "scans/../run.ndjson"])
def test_the_results_file_cannot_be_the_output(
    photokin: _Cli, caplog: pytest.LogCaptureFixture, spelling: str
) -> None:
    source = photokin.analyze("a.jpg")
    before = source.read_bytes()

    calls = photokin.translate(source, "--output-file", spelling, code=2)

    assert calls == []
    assert source.read_bytes() == before
    assert "--output-file names the results this run reads" in caplog.text


def test_dry_run_plans_the_calls_and_writes_nothing(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    done = {"target_language": "en", "skipped_parts": ["Front"]}
    source = _write_lines(
        photokin.folder / "run.ndjson",
        _stored("/x/a.jpg", transcriptions={"Front": "a"}),
        _stored("/x/done.jpg", transcriptions={"Front": "a"}, translation=done),
        _stored("/x/blank.jpg", caption=""),
        {"path": "/x/bad.jpg", "status": "error", "error": {}},
    )

    calls = photokin.translate(source, "--dry-run", "--output-file", "en.ndjson", "-s")

    assert calls == []
    assert photokin.stdout == ""
    assert not (photokin.folder / "en.ndjson").exists()
    assert "(earlier results, 3 file(s) in 3 group(s))" in caplog.text
    assert "translate : 1 group(s) into en, one text-only model call each" in caplog.text
    assert (
        "skipped   : 1 group(s) with no transcribed text, 1 group(s) already in en, "
        "1 file(s) the earlier run recorded as errors"
    ) in caplog.text
    assert "stopping here; no model call" in caplog.text


def test_show_config_needs_no_results_file(photokin: _Cli) -> None:
    photokin.translate(Path("gone.ndjson"), "--show-config")

    assert json.loads(photokin.stdout)["translate_to"] == "en"


# --- Sidecars and writes ----------------------------------------------------


def test_no_sidecar_is_left_where_an_image_is_gone(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    source = photokin.analyze("a.jpg", "b.jpg")
    scans = photokin.folder / "scans"
    (scans / "b.jpg").unlink()

    photokin.translate(source, "-s")

    assert [path.name for path in scans.glob("*.md")] == ["a.md"]
    assert "No sidecar was written for 1 image(s)" in caplog.text


@pytest.mark.parametrize("out", ["run.ndjson", "run.json"])
def test_a_manifests_sidecar_path_and_write_mark_are_honored(
    photokin: _Cli, exiftool: Mock, out: str
) -> None:
    items = []
    for name, extra in (
        ("named.jpg", {"sidecar_path": str(photokin.folder / "elsewhere.md"), "id": 7}),
        ("export.jpg", {"write": False}),
    ):
        path = photokin.folder / name
        Image.new("RGB", (4, 4)).save(path)
        items.append({"path": str(path), "group": name[:3], **extra})
    manifest = photokin.folder / "batch.json"
    manifest.write_text(json.dumps({"items": items}), encoding="utf-8")
    source = photokin.folder / out
    photokin.run(manifest, "--output-file", source)

    photokin.translate(source, "-s", "-w", "--output-file", f"en-{out}")

    assert [path.name for path in photokin.folder.glob("*.md")] == ["elsewhere.md"]
    assert "group: \"nam\"" in (photokin.folder / "elsewhere.md").read_text("utf-8")
    (change,) = _lines(photokin.folder / "en-run_changeset.ndjson")
    assert (Path(change["path"]).name, change["id"], change["group_id"]) == ("named.jpg", 7, "nam")
    exiftool.assert_called_once()


@pytest.fixture
def exiftool(monkeypatch: pytest.MonkeyPatch) -> Iterator[Mock]:
    """Stand in for ExifTool: every file holds a note above an old AI block."""

    def _hydrate(items: list[dict]) -> None:
        for item in items:
            if "locked" in item["path"]:
                item[utils.HYDRATION_FAILED_KEY] = True
            else:
                item["metadata"] = {
                    "userComment": "Oma's letter\n\n[AI Analysis]: old",
                    "keywords": ["Family"],
                    "title": "Mine",
                }

    monkeypatch.setattr(cli, "resolve_exiftool_path", lambda _cfg: "exiftool")
    monkeypatch.setattr(cli, "make_manifest_hydrator", lambda _cfg: _hydrate)
    with patch.object(cli, "apply_changeset", return_value={"files_written": 1}) as apply:
        yield apply


def test_write_changes_the_user_comment_and_nothing_else(photokin: _Cli, exiftool: Mock) -> None:
    source = photokin.analyze("a.jpg", "a-back.jpg", "locked.jpg")

    photokin.translate(source, "-w", "--output-file", "en.ndjson")

    changes = {
        Path(line["path"]).name: line["proposed_changes"]
        for line in _lines(photokin.folder / "en_changeset.ndjson")
    }
    analysis = _records(source)["a.jpg"]["result"]["ai_caption"]
    assert changes["a-back.jpg"] == {
        "set": {
            _COMMENT: f"Oma's letter\n\n{analysis}\n\n[Translation (en)]\nEN xbre 1696",
        },
        "keywords_add": [],
        "keywords_remove": [],
    }
    assert changes["a.jpg"]["set"][_COMMENT].endswith("[Translation (en)]\nEN Beste Jan")
    assert changes["locked.jpg"] == {
        "set": {},
        "keywords_add": [],
        "keywords_remove": [],
        "suppressed": "hydration_failed",
    }
    assert exiftool.call_args.kwargs["fields"] == (_COMMENT,)
    assert _lines(photokin.folder / "en.ndjson")[-2]["run"] == "exiftool_apply"


def test_a_changeset_alone_applies_nothing_and_spares_the_earlier_one(
    photokin: _Cli, exiftool: Mock
) -> None:
    source = photokin.analyze("a.jpg", flags=("--changeset", "true"))
    earlier = (photokin.folder / "run_changeset.ndjson").read_bytes()

    photokin.translate(source, "--changeset", "true")

    exiftool.assert_not_called()
    assert (photokin.folder / "run_changeset.ndjson").read_bytes() == earlier
    assert len(_lines(photokin.folder / "run_translation_changeset.ndjson")) == 1


def test_an_already_translated_record_still_gets_its_outputs(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg", flags=("--translate", "en"))

    calls = photokin.translate(source, "-s")

    assert calls == []
    assert "EN Beste Jan" in (photokin.folder / "scans" / "a.md").read_text("utf-8")


def test_an_aggregate_without_placements_warns_before_writing(
    photokin: _Cli, caplog: pytest.LogCaptureFixture
) -> None:
    source = photokin.analyze("a.jpg", out="run.json")
    document = json.loads(source.read_text("utf-8"))
    del document["files"]
    source.write_text(json.dumps(document), encoding="utf-8")

    photokin.translate(source, "-s", "--output-file", "en.json")

    assert "does not record which files a manifest marked write: false" in caplog.text
    assert "group: \"a\"" in (photokin.folder / "scans" / "a.md").read_text("utf-8")


@pytest.mark.skipif(shutil.which("exiftool") is None, reason="needs a real ExifTool")
def test_a_real_write_keeps_the_note_and_the_other_tags(photokin: _Cli) -> None:
    source = photokin.analyze("a.jpg")
    photo = photokin.folder / "scans" / "a.jpg"
    tags = ["-EXIF:UserComment=Oma's letter", "-XMP-dc:Title=Mine"]
    subprocess.run(["exiftool", "-overwrite_original", *tags, photo], check=True)

    photokin.translate(source, "-w")

    read = subprocess.run(
        ["exiftool", "-j", "-UserComment", "-Title", "-Description", "-Subject", photo],
        check=True,
        capture_output=True,
    )
    (held,) = json.loads(read.stdout)
    assert held.pop("UserComment").startswith("Oma's letter")
    del held["SourceFile"]
    assert held == {"Title": "Mine"}


# --- The library entry points -----------------------------------------------


def test_the_library_translates_a_loaded_file_in_place(photokin: _Cli) -> None:
    stored = results_translation.load_results(str(photokin.analyze("a.jpg", out="run.json")))

    with _provider_stubbed(photokin.reply):
        outcome = results_translation.translate_results(stored, utils.Config(translate_to="en"))

    assert outcome == {
        "groups_translated": 1,
        "groups_partial": 0,
        "groups_failed": 0,
        "groups_not_attempted": 0,
        "cancelled": False,
        "aborted": False,
    }
    assert stored.document is not None
    (result,) = stored.document["results"].values()
    assert result["translations"]["Front"] == "EN Beste Jan"
