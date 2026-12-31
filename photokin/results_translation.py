"""
photokin.results_translation
============================

Translate the records of an earlier run, from its results file alone.

No image is opened and nothing is analyzed again: the transcriptions are in the
results. They are stored per file while a translation is made per group, so the
groups are recovered first, from what each record says about its siblings.

Code map:
- load_results                 PUBLIC: read either results format into groups
- StoredResults / ResultGroup / ResultFile  the results, by line, group and file
- plan_translation             PUBLIC: which groups need a call, and why the rest do not
- translate_results            PUBLIC: make the calls and update the records
- write_translated_sidecars    PUBLIC: rewrite the markdown sidecars from the records
- propose_translation_writes   PUBLIC: record each file's new UserComment in a changeset
- _GroupLayout                 a stored group's entries and slots, as the run saw them
"""

import json
import logging
import os
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import date
from functools import cached_property
from typing import Any

from . import core, utils
from .canonical import (
    CANONICAL_USER_COMMENT_TAG,
    FILE_TRANSLATION_KEY,
    build_canonical_patch,
    split_user_comment,
)
from .changeset import emit_changeset_record, make_run_id
from .errors import ProviderApiError

logger = logging.getLogger(__name__)

#: Every provider, with ``claude-code`` ahead of ``anthropic`` because the
#: latter's display name, "Claude", also starts the former's.
_PROVIDERS = ("claude-code", "anthropic", "gemini", "openrouter", "openai")

#: How many groups in a row may fail to reach the provider before the rest are
#: not attempted. Each one may have waited out a whole timeout.
_MAX_CONNECTION_FAILURES = 3

#: What the UserComment's AI block is built from.
_AI_BLOCK_FIELDS = ("analysis_notes", "ai_caption", "translation")


@dataclass(eq=False)
class ResultFile:
    """One file's analysis as an earlier run stored it.

    Attributes:
        path: The image's path.
        result: The analysis record, updated in place by a translation.
        placement: What the run stored about the file beside its analysis:
            ``id``, ``source_path``, ``sidecar_path`` and ``write``, where set.
        group_name: The group's key, or ``None`` when the results do not say.
        line: The whole NDJSON record, or ``None`` for an aggregate document.
        changed: Whether a translation was added.
        length_checked: Whether the translation has been checked against the
            longest a UserComment carries, which is logged once.
    """

    path: str
    result: dict[str, Any]
    placement: dict[str, Any]
    group_name: str | None
    line: dict[str, Any] | None = None
    changed: bool = False
    length_checked: bool = False

    def holds_translation_into(self, language: str) -> bool:
        """Report whether the record holds a translation into ``language``, even of some parts."""
        translation = self.result.get("translation")
        held = translation.get("target_language") if isinstance(translation, dict) else None
        return isinstance(held, str) and held.strip().casefold() == language.casefold()

    @property
    def variant_files(self) -> dict[str, Any]:
        """The group's files as the run described them; empty when it did not."""
        described = self.result.get("all_variant_files")
        return described if isinstance(described, dict) else {}


@dataclass(frozen=True)
class _GroupLayout:
    """A stored group's grouping entries and slots, as the run saw them.

    Attributes:
        stem: The group's key.
        entries: One grouping entry per file of the group.
        slots: The group's slot assignment.
        entry_of: Each stored file's own entry.
    """

    stem: str
    entries: list[dict]
    slots: core._GroupSlots
    entry_of: dict[ResultFile, dict]


@dataclass(eq=False)
class ResultGroup:
    """The files that share one transcription, and so one translation.

    Attributes:
        files: The group's files, in stored order.
        parts: The transcribed text by part label; empty when there is none.
    """

    files: list[ResultFile]
    parts: dict[str, str]

    def pending_parts(self, file: ResultFile, language: str) -> list[str]:
        """Return the labels of the parts a file has yet to settle in ``language``."""
        if not file.holds_translation_into(language):
            return list(self.parts)
        return core._unanswered_parts(self.parts, file.result)

    def untranslated(self, language: str) -> list[ResultFile]:
        """Return the files with a part still to be translated into ``language``."""
        return [file for file in self.files if self.pending_parts(file, language)]

    @property
    def name(self) -> str:
        """The first file's name, as log lines refer to the group."""
        return os.path.basename(self.files[0].path)

    @cached_property
    def layout(self) -> _GroupLayout:
        """Rebuild the group from the versions, sides and pages the record lists.

        Everything the filename grammar cannot be trusted on -- a version, a
        back or a crop the manifest stated -- is in ``all_variant_files``. A
        page-named file in a group without ``pages`` was an album page, which
        is an object of its own rather than a page of one.

        A path may be listed twice, as a photo and its Lightroom virtual copy
        are, so each listing takes the next stored file of its path.
        """
        described = self.files[0].variant_files
        variants = described.get("variants") or [{"path": file.path} for file in self.files]
        crops = {path for paths in (described.get("crops") or {}).values() for path in paths}
        has_pages = bool(described.get("pages")) or not described
        unplaced: defaultdict[str, list[ResultFile]] = defaultdict(list)
        for file in reversed(self.files):
            unplaced[file.path].append(file)
        sides = [
            {key: variant[key] for key in ("path", "is_back", "preferred") if key in variant}
            for variant in variants
        ]
        stem = self.files[0].group_name or next(
            iter(
                core.build_manifest_buckets(
                    sides,
                    page_grouping=(
                        utils.PAGE_GROUPING_DOCUMENT if has_pages else utils.PAGE_GROUPING_ALBUM
                    ),
                    log_overrides=False,
                )
            )
        )
        entries: list[dict] = []
        entry_of: dict[ResultFile, dict] = {}
        for variant, side in zip(variants, sides, strict=True):
            path = variant["path"]
            listed = unplaced[path].pop() if unplaced[path] else None
            item = {**(listed.placement if listed else {}), **side, "group": stem}
            if described:
                item |= {"version": variant.get("version") or "", "is_crop": path in crops}
            entry = core._resolve_manifest_entry(item, log_overrides=False)
            if entry is None:
                continue
            if entry["part_kind"] == "page" and not has_pages:
                entry["part_kind"], entry["page_num"] = "none", None
            entries.append(entry)
            if listed:
                entry_of[listed] = entry
        slots = core._assign_group_slots(entries, stem, log=False)
        return _GroupLayout(stem, entries, slots, entry_of)

    def file_translation(self, file: ResultFile) -> str | None:
        """Return the translation of the text on one file's own part.

        Args:
            file: A file of this group.

        Returns:
            The translation, or ``None`` when the file's part has none.
        """
        slots = self.layout.slots
        filled = slots.filled_paths
        transcriptions = file.result.get("transcriptions")
        return core._file_translation(
            core._sent_part_label(self.layout.entry_of[file], slots, filled),
            file.result.get("translations") or {},
            transcriptions if isinstance(transcriptions, dict) else {},
            len(filled) == 1,
        )


@dataclass
class StoredResults:
    """An earlier run's results file.

    Attributes:
        document: The aggregate document, or ``None`` for NDJSON. It shares
            its records with ``groups``, so a translation updates it too.
        lines: Every NDJSON line with the file it records, or ``None`` for a
            line that is not an analysis; empty for an aggregate document.
        groups: The analyzed files, by group.
        failed_files: How many files the run recorded as errors.
        knows_placement: Whether the results say which files the manifest
            marked ``write: false``. An aggregate from before 0.10.0 does not.
    """

    document: dict[str, Any] | None
    lines: list[tuple[str, ResultFile | None]] = field(default_factory=list)
    groups: list[ResultGroup] = field(default_factory=list)
    failed_files: int = 0
    knows_placement: bool = True

    @property
    def files(self) -> Iterator[ResultFile]:
        """Every analyzed file, by group."""
        return (file for group in self.groups for file in group.files)

    @property
    def extension(self) -> str:
        """The extension of the format the results are in."""
        return ".ndjson" if self.document is None else ".json"


def _group_files(files: list[ResultFile]) -> list[ResultGroup]:
    """Put the files that share one transcription back together.

    The list of the group's files that every record carries identifies the
    group. Without it, the run's name for the group does; without either, the
    file stands alone. Two groups may list the same path, as Lightroom virtual
    copies of one file do, so the name and the text are part of the identity,
    and a group takes a path only as often as it lists it.

    Args:
        files: The analyzed files, in stored order.

    Returns:
        The groups, in the order of their first file.
    """
    groups: dict[tuple, ResultGroup] = {}
    seen: Counter[tuple] = Counter()
    for file in files:
        parts = core._translatable_parts(file.result)
        members = tuple(file.variant_files.get("all") or (file.group_name or file.path,))
        identity = (file.group_name, members, tuple(parts.items()))
        repeat = seen[identity, file.path] // max(members.count(file.path), 1)
        seen[identity, file.path] += 1
        groups.setdefault((identity, repeat), ResultGroup([], parts)).files.append(file)
    return list(groups.values())


def _load_aggregate(document: dict[str, Any]) -> StoredResults:
    """Read an aggregate results document.

    Args:
        document: The parsed document.

    Returns:
        The results, sharing the document's records.
    """
    placements = document.get("files")
    known = isinstance(placements, dict)
    files = []
    for path, result in document["results"].items():
        if isinstance(result, dict):
            placement = dict((placements or {}).get(path) or {}) if known else {}
            files.append(ResultFile(path, result, placement, placement.pop("group", None)))
    return StoredResults(
        document,
        groups=_group_files(files),
        failed_files=len(document.get("errors") or {}),
        knows_placement=known,
    )


def _load_ndjson(text: str) -> StoredResults:
    """Read an NDJSON results stream.

    Args:
        text: The file's text.

    Returns:
        The results, with every line kept.

    Raises:
        ValueError: A line is not a JSON object.
    """
    stored = StoredResults(None)
    group_name: str | None = None
    # Not ``splitlines``: a transcription may hold a separator it splits on,
    # such as U+2028, which JSON does not escape.
    for number, line in enumerate(text.split("\n"), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {number} is not valid JSON ({exc.msg})") from exc
        if not isinstance(record, dict):
            raise ValueError(f"line {number} is not a JSON object")  # noqa: TRY004
        file = None
        if "run" in record:
            if record["run"] in ("start", "progress"):
                group_name = record.get("group")
        elif record.get("status") == "error":
            stored.failed_files += 1
        elif isinstance(record.get("path"), str) and isinstance(record.get("result"), dict):
            placement = {
                key: record[key]
                for key in (*utils.ITEM_ECHO_KEYS, "sidecar_path", "write")
                if key in record
            }
            file = ResultFile(record["path"], record["result"], placement, group_name, record)
        stored.lines.append((line, file))
    stored.groups = _group_files([file for _line, file in stored.lines if file is not None])
    return stored


def load_results(path: str) -> StoredResults:
    """Read a results file photokin wrote, in either of its formats.

    The format is told by the content, so output redirected to a file of any
    name reads too, including what PowerShell writes as UTF-16.

    Args:
        path: The results file.

    Returns:
        The results, grouped.

    Raises:
        OSError: The file cannot be read.
        ValueError: It is not a photokin results file.
    """
    with open(path, "rb") as handle:
        raw = handle.read()
    text = raw.decode(json.detect_encoding(raw))
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        document = None
    if isinstance(document, dict) and isinstance(document.get("results"), dict):
        stored = _load_aggregate(document)
    else:
        stored = _load_ndjson(text)
    if not stored.groups and not stored.failed_files:
        raise ValueError("it holds no photokin results")
    return stored


@dataclass(frozen=True)
class TranslationPlan:
    """What a translation of stored results will do.

    Attributes:
        pending: The groups to translate, one call each.
        without_text: How many groups have no transcribed text.
        already_translated: How many groups have every part settled in this language.
    """

    pending: list[ResultGroup]
    without_text: int
    already_translated: int


def plan_translation(stored: StoredResults, language: str) -> TranslationPlan:
    """Decide which groups need a call.

    Args:
        stored: The results.
        language: The target language.

    Returns:
        The plan.
    """
    with_text = [group for group in stored.groups if group.parts]
    pending = [group for group in with_text if group.untranslated(language)]
    return TranslationPlan(
        pending, len(stored.groups) - len(with_text), len(with_text) - len(pending)
    )


def _open_session(config: utils.Config) -> core._ModelSession:
    """Build the call state every group's translation shares.

    Args:
        config: The run configuration.

    Returns:
        The session, which names no group yet.

    Raises:
        ProviderApiError: The provider's key or SDK is missing.
    """
    utils.resolve_default_paths(config)
    provider = utils.normalize_provider(config.provider)
    model_name = utils.resolve_model_for_provider(config)
    return core._ModelSession(
        core._build_provider_client(config),
        provider,
        model_name,
        utils.build_prompt_bundle(
            model_name,
            date.today().isoformat(),
            provider_name=utils.provider_display_name(provider),
            cfg=config,
        ),
        config,
        source_path="",
        only_text_passes=True,
    )


def _user_comment_patch(
    group: ResultGroup, file: ResultFile, own_comment: str | None, config: utils.Config
) -> dict[str, Any]:
    """Build the patch that puts one file's translation in its UserComment.

    Args:
        group: The file's group.
        file: The translated file.
        own_comment: The comment the file holds, whose user text is kept.
        config: The run configuration.

    Returns:
        A canonical patch of that one tag; empty when the comment would not
        change. A translation too long for the comment is left out, which is
        logged once per file.
    """
    translation = group.file_translation(file)
    if not file.length_checked:
        core._warn_if_too_long_for_comment(file.path, translation)
        file.length_checked = True
    meta = {key: file.result.get(key) for key in _AI_BLOCK_FIELDS}
    meta["userComment"] = own_comment
    meta[FILE_TRANSLATION_KEY] = translation
    return build_canonical_patch(meta, config)[0]


def _translate_group(group: ResultGroup, session: core._ModelSession) -> tuple[str, bool]:
    """Translate one group and copy the answer to every file that lacks it.

    A file partly translated into the language already keeps what it holds, and
    only the rest is sent.

    Args:
        group: The group.
        session: The run's call state.

    Returns:
        The count of :func:`translate_results` the group belongs to, and whether
        no call reached the provider. When the count is ``"groups_failed"``, no
        record was changed.
    """
    config = session.config
    language = config.translate_to or ""
    pending = group.untranslated(language)
    fullest = min(pending, key=lambda file: len(group.pending_parts(file, language)))
    answer = dict(fullest.result)
    connection_failed = core.translate_record(
        answer,
        replace(session, source_path=fullest.path),
        only_pending=fullest.holds_translation_into(language),
    )
    missing = core._unanswered_parts(group.parts, answer)
    if missing == group.pending_parts(fullest, language):
        logger.warning("Group %s: not translated; its records are unchanged.", group.name)
        return "groups_failed", connection_failed
    for file in pending:
        file.result.pop("translations", None)
        file.result.update(
            {
                key: answer[key]
                for key in ("translations", "translation", "_usage")
                if key in answer
            }
        )
        file.changed = True
        if file.line is None:
            continue
        file.line["usage"] = core._usage_summary(file.result.get("_usage"))
        # The record's own copy of the write: its user text is what the run
        # read from the file, so only the AI block is rebuilt.
        stored = (file.line.get("patch") or {}).get(CANONICAL_USER_COMMENT_TAG)
        if isinstance(stored, dict):
            user_text = split_user_comment(stored.get("value"))
            del file.line["patch"][CANONICAL_USER_COMMENT_TAG]
            file.line["patch"] |= _user_comment_patch(group, file, user_text, config)
    return "groups_partial" if missing else "groups_translated", connection_failed


def translate_results(
    stored: StoredResults,
    config: utils.Config,
    *,
    line_writer: Callable[[str], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Translate stored results into ``config.translate_to``, in place.

    One text-only call is made per group, or several for a very long one.
    Records with no text, error records and records with every part settled in
    the language are left as they are, as is every record of a group whose call
    failed. A translation into another language is replaced, and one of only some
    parts is completed by sending the rest.

    After :data:`_MAX_CONNECTION_FAILURES` groups in a row that could not reach
    the provider, no further call is made.

    Example:
        >>> stored = load_results("run.json")
        >>> translate_results(stored, Config(translate_to="en"))
        {'groups_translated': 3, 'groups_partial': 0, 'groups_failed': 0,
         'groups_not_attempted': 0, 'cancelled': False, 'aborted': False}

    Args:
        stored: The results.
        config: The run configuration, naming the target language.
        line_writer: Receives each line of an NDJSON file, in order and as
            soon as its group is done. Lines nothing changed are verbatim.
        should_cancel: Polled before each call. Once true, the rest of the
            records are passed on untranslated.

    Returns:
        ``{"groups_translated": int, "groups_partial": int, "groups_failed": int,
        "groups_not_attempted": int, "cancelled": bool, "aborted": bool}``. A
        partial group is one with parts whose call failed; each group is in one
        count. ``aborted`` says the connection looked down and the rest of the
        records were passed on untranslated.

    Raises:
        ProviderApiError: The error is one every later call would repeat, such
            as a missing key or an unknown model. When a call raised it, the
            groups translated before it keep their translation and every line
            has been passed to ``line_writer``.
        OSError: A local file the calls need could not be read or written. The
            same holds.
    """
    pending = plan_translation(stored, config.translate_to or "").pending
    session = _open_session(config) if pending else None
    counts = {"groups_translated": 0, "groups_partial": 0, "groups_failed": 0}
    cancelled = aborted = False
    fatal_error: ProviderApiError | OSError | None = None
    connection_failures = 0

    def _not_attempted() -> int:
        return len(pending) - sum(counts.values())

    def _attempt(group: ResultGroup) -> None:
        nonlocal cancelled, aborted, fatal_error, connection_failures
        if session is None or cancelled or aborted or fatal_error is not None:
            return
        if connection_failures == _MAX_CONNECTION_FAILURES:
            aborted = True
            logger.error(
                "The connection looks down: %d groups in a row could not reach the provider. "
                "%d group(s) were not attempted.",
                connection_failures,
                _not_attempted(),
            )
            return
        if should_cancel is not None and should_cancel():
            cancelled = True
            return
        logger.info(
            "Translating group %d of %d: %s.", sum(counts.values()) + 1, len(pending), group.name
        )
        try:
            outcome, connection_failed = _translate_group(group, session)
        except (ProviderApiError, OSError) as exc:
            fatal_error = exc
            return
        counts[outcome] += 1
        connection_failures = connection_failures + 1 if connection_failed else 0

    if stored.document is not None:
        for group in pending:
            _attempt(group)
    else:
        # Attempted at its first line, so every line can be written in turn.
        waiting = {file: group for group in pending for file in group.files}
        for line, file in stored.lines:
            if file is not None and (due := waiting.get(file)) is not None:
                _attempt(due)
                for member in due.files:
                    del waiting[member]
            if line_writer is not None:
                changed = file is not None and file.changed
                line_writer(utils.json_text(file.line) if file and changed else line)
    if fatal_error is not None:
        raise fatal_error
    return {
        **counts,
        "groups_not_attempted": _not_attempted(),
        "cancelled": cancelled,
        "aborted": aborted,
    }


def _as_analyzed(config: utils.Config, result: dict[str, Any]) -> utils.Config:
    """Return ``config`` naming the provider that made the analysis.

    A sidecar credits the analysis to ``config.provider``, which here is only
    the translator. The record's own provenance keyword names the analyst.

    Args:
        config: The run configuration.
        result: The analysis record.

    Returns:
        The configuration to render the sidecar with.
    """
    for keyword in reversed(result.get("keywords") or []):
        if isinstance(keyword, str) and keyword.endswith(" Analyzed"):
            for provider in _PROVIDERS:
                if keyword.startswith(f"{utils.provider_display_name(provider)} "):
                    return replace(config, provider=provider)
    return config


def write_translated_sidecars(stored: StoredResults, config: utils.Config) -> None:
    """Rewrite the markdown sidecar of every file translated into the language.

    ``config.sidecar_md`` decides which files get one, as it does in an
    analysis. A file whose image is gone gets none, unless the manifest named
    the sidecar's own path.

    Args:
        stored: The results, translated.
        config: The run configuration.
    """
    written: dict[str, str] = {}
    missing: list[str] = []
    for group in stored.groups:
        files = [
            file for file in group.files if file.holds_translation_into(config.translate_to or "")
        ]
        if not files:
            continue
        layout = group.layout
        sidecars = core._GroupSidecars.plan(layout.entries, layout.stem, layout.slots)
        for file in files:
            entry = layout.entry_of[file]
            if entry["sidecar_path"] or os.path.isfile(file.path):
                sidecars.write(file.result, entry, _as_analyzed(config, file.result), written)
            else:
                missing.append(os.path.basename(file.path))
    if missing:
        logger.warning(
            "No sidecar was written for %d image(s) no longer where the results say: %s.",
            len(missing),
            ", ".join(missing),
        )


def propose_translation_writes(
    stored: StoredResults,
    config: utils.Config,
    *,
    hydrator: Callable[[list[dict]], None],
    changeset_writer: Callable[[str], None],
) -> None:
    """Record, for every translated file, the UserComment that holds the translation.

    ``EXIF:UserComment`` is the only tag proposed. Each file's comment is read
    first, since the note above the AI block may have changed since the run; a
    file that cannot be read gets no write. A file marked ``write: false`` is
    left out.

    Args:
        stored: The results, translated.
        config: The run configuration.
        hydrator: Reads the files' metadata into manifest items, as
            ``photokin.exiftool.make_manifest_hydrator`` returns.
        changeset_writer: Receives each changeset line.
    """
    targets = [
        (group, file, entry)
        for group in stored.groups
        for file in group.files
        if file.holds_translation_into(config.translate_to or "")
        and (entry := group.layout.entry_of[file])["write"]
    ]
    items: list[dict] = [{"path": file.path} for _group, file, _entry in targets]
    hydrator(items)
    run_id = make_run_id()
    for (group, file, entry), item in zip(targets, items, strict=True):
        own_comment = (item.get("metadata") or {}).get("userComment")
        decision = core._file_write_instructions(
            _user_comment_patch(group, file, own_comment, config),
            {"userComment": own_comment},
            config,
            {**entry, utils.HYDRATION_FAILED_KEY: item.get(utils.HYDRATION_FAILED_KEY)},
            want_diff=True,
        )
        emit_changeset_record(
            changeset_writer,
            run_id=run_id,
            group_id=group.layout.stem,
            group_key=group.layout.stem,
            path=file.path,
            sent_to_model={},
            file_metadata=decision.before_snapshot or {},
            proposed_changes=decision.proposed_changes or {},
            item_fields=core._item_record_fields(entry),
        )
