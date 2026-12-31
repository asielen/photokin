"""
photokin.utils
====================

Shared utilities and data structures.

Includes:
- Config dataclass and environment defaults.
- Path normalization and existence checks.
- TOML (vocab) helpers and guardrails.
- Image I/O: TIFF→JPEG conversion, data URL creation, archival upload.
- Prompt assembly for the model.
- JSON cleanup + retry parser.

This is the shared foundation imported across the package. It is large, so it is
organized into the sections below (matching the ``# === ... ===`` dividers); jump
to a section rather than reading top-to-bottom.

Code map (by section):
- Config              the Config dataclass + environment-variable defaults
- Path helpers        normalize_path (the canonical path key) + existence checks
- Vocabulary helpers  load/flatten the keyword TOML, guardrails, vocab inserts
- Prompt helpers      load static prompt fragment files
- JSON helpers        thin JSON load wrappers
- Image helpers       TIFF→JPEG conversion, data-URL encoding, archival upload
- Prompt assembly     build_prompt_bundle + photo-context resolution
- JSON parsing        model-output cleanup and the retry-parser (_ParseLogger)
- Filename parsing    parse_media_filename: base id / part kind / variant / page;
                      canonicalize_stem / render_media_filename: the grammar's inverse;
                      casefold_filename / paths_are_same_file: the two case-folding
                      questions ("do these names collide" vs "is this the same file")
- Folder listing      list_folder_images: the image files a folder run reads
- Manifest helpers    load_manifest (shape validation)
- Metadata merge      small helpers shared by the merge step
- Response helpers    normalize/inspect provider responses
"""

from __future__ import annotations
# Public API used by other modules:
# Config, normalize_path, ensure_paths_exist, load_vocab_sections,
# flatten_known_keywords, warn_forbiddenish_keywords, note_looks_placeholder,
# insert_keyword_into_vocab_file, safe_backup, resolve_default_paths,
# build_data_url_and_size, archival_upload, build_prompt_bundle, parse_with_retry,
# parse_media_filename, canonicalize_stem, render_media_filename,
# casefold_filename, paths_are_same_file,
# list_folder_images, load_manifest,
# load_item_metadata, combine_group_metadata, part_markers_in, apply_part_keyword,
# union_keywords,
# merge_original_sources, dedupe_captions_with_source, extract_usage.
import base64
import hashlib
import importlib.util
import io
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timezone
from json import JSONDecodeError
from typing import Any, Dict, List, NamedTuple, Set, Tuple, Optional

from photokin.face_utils import face_tags_to_llm_block
from photokin.errors import ProviderApiError, extract_provider_message, extract_retry_after

try:
    import openai
except ImportError:
    openai = None

logger = logging.getLogger(__name__)

# === Config ===

# Resolve defaults relative to this file (NOT the current working directory).
_THIS_DIR = Path(__file__).resolve().parent
_DEFAULT_PROMPTS_DIR = _THIS_DIR / "prompts_photo_ai"

# The one grouping-granularity axis. Defined here rather than in ``core`` because
# ``Config.group_by`` needs the default literal and ``utils`` is the lower layer.
GROUP_BY_OBJECT = "object"
GROUP_BY_PAIR = "pair"
GROUP_BY_NONE = "none"
#: Coarsest first, which is also the order ``--help`` lists them in.
GROUP_BY_VALUES: tuple[str, ...] = (GROUP_BY_OBJECT, GROUP_BY_PAIR, GROUP_BY_NONE)

# How a set of ``-pageN`` files groups: ``document`` keeps the pages one object
# (a letter, a memoir), ``album`` makes each page its own object, and ``auto``
# decides per set from the name and the pages' keywords.
PAGE_GROUPING_AUTO = "auto"
PAGE_GROUPING_DOCUMENT = "document"
PAGE_GROUPING_ALBUM = "album"
PAGE_GROUPING_VALUES: tuple[str, ...] = (
    PAGE_GROUPING_AUTO,
    PAGE_GROUPING_DOCUMENT,
    PAGE_GROUPING_ALBUM,
)

# The ``--sidecar-md`` mode axis. Named by format rather than by feature
# (docs/document-mode-contract.md section 7): ``--sidecar-xmp`` and
# ``--sidecar-json`` are reserved spellings for the same three-value grammar,
# so a future format's flag reads this module's constants the same way this
# one does rather than growing its own vocabulary.
SIDECAR_MD_OFF = "off"
SIDECAR_MD_AUTO = "auto"
SIDECAR_MD_ALL = "all"
#: ``off`` first, which is also the default and the order ``--help`` lists them in.
SIDECAR_MD_VALUES: tuple[str, ...] = (SIDECAR_MD_OFF, SIDECAR_MD_AUTO, SIDECAR_MD_ALL)

#: The categories ``--sidecar-md auto`` (and, later, any other format's ``auto``)
#: writes a sidecar for -- the two text-first categories in
#: ``prompts_photo_ai/categories.txt``. Format-neutral on purpose (D12): a future
#: ``--sidecar-xmp auto`` reads this same frozenset rather than growing its own,
#: so widening the auto-trigger set later is a one-line change shared by every
#: sidecar format.
SIDECAR_AUTO_CATEGORIES: frozenset[str] = frozenset({"Document", "Postcard"})

#: Manifest-item key the ExifTool hydrator sets when ``-r`` asked for a file's
#: metadata and the read could not be confirmed -- the batch read failed, or
#: ExifTool returned no record for the file. The changeset emitter reads it and
#: proposes no writes for that file: unread is not empty, and a diff taken
#: against emptiness would overwrite whatever the file really holds. Defined
#: here rather than in the wrapper because the core reads it and the core
#: never imports the wrapper.
HYDRATION_FAILED_KEY = "hydration_failed"

#: Manifest item keys a run hands back unchanged on the item's result and
#: changeset records: the caller's own id for the item, and the file a crop or
#: export was made from.
ITEM_ECHO_KEYS: tuple[str, ...] = ("id", "source_path")

# The plug-in writes manifests from Lua, which passes literal true/false strings.
_MANIFEST_TRUE = frozenset({"true", "1", "yes"})
_MANIFEST_FALSE = frozenset({"false", "0", "no"})


def item_echo(raw: dict) -> dict[str, Any]:
    """Return the :data:`ITEM_ECHO_KEYS` a manifest item sets, verbatim.

    Args:
        raw: One entry of the manifest's ``items`` array.

    Returns:
        ``{key: value}`` for each echo key present and not null.
    """
    return {key: raw[key] for key in ITEM_ECHO_KEYS if raw.get(key) is not None}


def coerce_manifest_bool(
    raw: dict, key: str, path: str, report_to: logging.Logger | None
) -> bool | None:
    """Read a tri-state boolean flag from a manifest item.

    Args:
        raw: One entry of the manifest's ``items`` array.
        key: Flag name to read.
        path: Normalized item path, used only for the warning message.
        report_to: The logger an unreadable value is reported on, the
            caller's own; ``None`` for a caller resolving the same items a
            second time purely to count them.

    Returns:
        The flag value, or ``None`` when it is absent, null or unreadable -- all
        of which mean "no override". Note that ``False`` is an override and must
        therefore never be tested for truthiness by the caller.
    """
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in _MANIFEST_TRUE:
            return True
        if token in _MANIFEST_FALSE:
            return False
    if report_to is not None:
        report_to.warning("Manifest item %s: ignoring unrecognized %s value %r", path, key, value)
    return None



#: Manifest key for the keywords a file holds in some of its keyword tags but
#: not all of them (see ``exiftool.manifest.record_keywords``). The changeset
#: proposes them again so the write puts each one in every tag.
UNMIRRORED_KEYWORDS_KEY = "unmirroredKeywords"

#: Keyword photokin adds beside ``DATE: <pattern>`` when it wrote a date only
#: because of the ``date_min_confidence`` floor. While it is present the
#: ``DATE:`` keyword is photokin's, not a person's, so a later run may still
#: correct the date; a person signs the date off by removing it.
AI_INFERRED_DATE_KEYWORD = "AI Inferred Date"

#: Manifest key for a file's hierarchical keywords (``People|Ruth``), read from
#: ``XMP-lr:HierarchicalSubject``. A keyword that is a level of one is never
#: added to that tag as a flat entry, which Lightroom would read as a second,
#: top-level keyword.
HIERARCHICAL_KEYWORDS_KEY = "hierarchicalKeywords"


def is_date_keyword(keyword: object) -> bool:
    """Whether ``keyword`` is a ``DATE: <pattern>`` marker."""
    return isinstance(keyword, str) and keyword.strip().upper().startswith("DATE:")


def is_date_marker(keyword: object) -> bool:
    """Whether ``keyword`` is a ``DATE:`` marker or :data:`AI_INFERRED_DATE_KEYWORD`."""
    return is_date_keyword(keyword) or (
        isinstance(keyword, str) and keyword.strip().lower() == AI_INFERRED_DATE_KEYWORD.lower()
    )


def has_reviewed_date_keyword(keywords: list[str] | None) -> bool:
    """Whether ``keywords`` carry a ``DATE:`` marker a person has signed off.

    A ``DATE:`` keyword beside :data:`AI_INFERRED_DATE_KEYWORD` is photokin's
    own low-confidence date and does not count.

    Args:
        keywords: A file's keywords, or ``None``.

    Returns:
        True when a ``DATE:`` keyword is present and the AI marker is not.
    """
    listed = [kw for kw in keywords or [] if isinstance(kw, str)]
    inferred = AI_INFERRED_DATE_KEYWORD.lower()
    return any(map(is_date_keyword, listed)) and all(
        kw.strip().lower() != inferred for kw in listed
    )

#: The translation section a ``--translate -w`` run closes a file's
#: ``EXIF:UserComment`` with (``canonical._translation_section``). Everything
#: from its heading on is dropped from the comment forwarded to the model, so an
#: earlier run's translation is never read back as evidence about the image. The
#: language may hold brackets of its own, as in "Chinese (Simplified)".
TRANSLATION_SECTION_RE = re.compile(r"^\[Translation \(.*\)\][ \t]*$", re.MULTILINE)

@dataclass
class Config:
    """Runtime configuration for an analysis run, with environment-variable defaults.

    One mutable settings object threaded through the whole pipeline: provider/model
    selection, prompt/vocab paths, image-sizing limits, the confidence thresholds
    that gate date/location writes, and run flags (dry-run, sidecars, etc.).
    Defaults read from environment variables so the Lightroom plugin can configure
    a run purely via the env it sets on the subprocess.
    """

    model: str = os.getenv("OPENAI_MODEL", "gpt-4o")
    provider_name: str = os.getenv("LLM_PROVIDER_NAME", "ChatGPT")
    provider: str = os.getenv("LLM_PROVIDER", "openai")
    claude_model_name: str = os.getenv("CLAUDE_MODEL", "sonnet")
    gemini_model_name: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
    openrouter_model_name: str = os.getenv("OPENROUTER_MODEL", "moonshotai/kimi-k3")
    prompts_dir: str = str(_DEFAULT_PROMPTS_DIR)
    vocab_path: str = str(_DEFAULT_PROMPTS_DIR / "vocab_keywords_examples.toml")
    forbidden_path: str = str(_DEFAULT_PROMPTS_DIR / "forbidden_inferences.txt")
    metadata_forward_path: Optional[str] = None # path to a JSON with {"forward_fields": [...]}
    jpeg_quality: int = 80
    pretty_json: bool = False
    no_update_vocab: bool = False
    fail_on_forbidden: bool = False
    max_edge: int | None = 1024
    group_by: str = GROUP_BY_OBJECT
    page_grouping: str = PAGE_GROUPING_AUTO
    # Document mode (docs/document-mode-contract.md sections 7-8). "off" keeps
    # every existing run byte-for-byte; "all"/"auto" are wired in core.py's
    # per-file emit loop, gated on SIDECAR_AUTO_CATEGORIES in "auto".
    sidecar_md: str = SIDECAR_MD_OFF
    # Target language for the opt-in text-only translation pass (``--translate``);
    # None leaves the pass off and makes no extra model call.
    translate_to: str | None = None
    # Payload-size trigger for Phase 3 chunking, not document-specific: any
    # oversized group of parts chunks the same way. 0 disables chunking.
    max_images_per_call: int = 8
    # The most pages one document may hold before a run refuses to start; 0
    # lifts the cap. A runaway set (an album named like a document) would
    # otherwise go to the model as one object. Album pages are split off
    # first, so only a document's pages count.
    max_group_pages: int = 50
    # The two date gates are deliberately ordered: filling a date the file does
    # not have is cheap, because nothing is lost if the guess is poor and the
    # field was empty either way, while overwriting a date the file already
    # holds destroys something. So the write gate sits BELOW the override gate.
    #
    # They used to sit the other way round -- 0.7 to fill a blank, 0.6 to
    # overwrite -- which meant a 0.65 inference was too weak to fill an empty
    # date and strong enough to replace a correct one. Nothing had gone wrong to
    # produce that; the two knobs were set in different modules for different
    # reasons and never compared.
    date_confidence_threshold: float = 0.6
    # The floor under both gates. A guess at or above it is written when the
    # file has no date, or when the file's date is further from it than
    # date_override_year_gap (on an old print that date is a scan or import
    # date); below the normal gate it is written tagged AI_INFERRED_DATE_KEYWORD.
    date_min_confidence: float = 0.4
    location_confidence_threshold: float = 0.7
    # date_guess override policy (merge.py). The precise variant below stays
    # above this one: a tighter year gap buys less evidence of a real mismatch,
    # so it has to be paid for with more confidence.
    date_override_confidence_threshold: float = 0.7
    date_override_precise_confidence_threshold: float = 0.8
    date_override_year_gap: int = 20
    date_override_precise_year_gap: int = 5
    photo_context_text: str | None = None
    photo_context_file: str | None = None
    debug_dump_llm_request: bool = False
    debug_dump_hydration: bool = False
    debug_dump_dir: str | None = None
    run_batch_id: str | None = None
    # Library-only: the CLI never sets this. Its ``--dry-run`` prints the plan
    # and returns before ``process_manifest_stream``, so there is no record to
    # stamp. An embedder driving the stream directly sets it to mark the NDJSON
    # of a rehearsal run, which is the one thing it does (``core._emit``).
    dry_run: bool = False


CLAUDE_MODELS: Dict[str, str] = {
    # Undated aliases -- Anthropic's own "track the newest snapshot of this
    # generation" mechanism (see https://code.claude.com/docs/en/model-config:
    # on the direct Anthropic API, "sonnet" resolves to Sonnet 5, not 4.6).
    # A fully bare "claude-sonnet"/"sonnet" is not a model the API accepts.
    "sonnet": "claude-sonnet-5",
    "haiku": "claude-haiku-5-5",
}

DEFAULT_CLAUDE_MODEL = "sonnet"


#: Providers photokin can auto-select, mapped to the module their SDK installs.
#: OpenRouter is deliberately absent: it calls through the ``openai`` package,
#: so its presence is indistinguishable from OpenAI's -- selecting it takes an
#: explicit ``--provider``/``LLM_PROVIDER``.
PROVIDER_SDK_MODULES: Dict[str, str] = {
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "google.genai",
}

#: The API key environment variable each provider's client is built from.
#: Single source of truth for ``core._build_provider_client`` and the CLI's
#: ``--show-config``, so the two can never name a different variable for the
#: same provider.
#:
#: ``claude-code`` is deliberately absent: it takes no API key at all -- it
#: authenticates through a locally logged-in ``claude`` CLI (see
#: ``claude_code_cli_status`` below). Adding it here would force the
#: ``if not api_key: raise ...`` pattern every other provider's
#: ``_build_provider_client`` branch uses, which is the wrong check for it.
PROVIDER_API_KEY_ENV: Dict[str, str] = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}


#: Anthropic credential env vars that must NOT reach a ``claude`` subprocess
#: spawned for the ``claude-code`` provider. Confirmed by direct trial:
#: even under ``--safe-mode`` (not ``--bare``), the CLI's own
#: ``system.init`` event reports ``apiKeySource: "ANTHROPIC_API_KEY"``
#: the moment that variable is present in its environment -- it takes
#: precedence over OAuth/subscription login. A user who also uses
#: ``--provider anthropic`` (and so has ``ANTHROPIC_API_KEY`` set for that)
#: would otherwise have every claude-code call silently authenticate with
#: that key instead, defeating the entire point of this provider.
CLAUDE_CODE_CREDENTIAL_ENV_VARS: Tuple[str, ...] = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


def sanitized_claude_code_env() -> Dict[str, str]:
    """A copy of the current environment with Anthropic API credentials removed.

    Used for every subprocess this provider spawns (the ``claude auth
    status`` probe and the actual ``claude -p`` model call), so an
    ``ANTHROPIC_API_KEY``/``ANTHROPIC_AUTH_TOKEN`` set for the ``anthropic``
    provider elsewhere in the same environment can never be inherited by
    this one. See ``CLAUDE_CODE_CREDENTIAL_ENV_VARS`` for why this matters.
    """
    return {key: value for key, value in os.environ.items() if key not in CLAUDE_CODE_CREDENTIAL_ENV_VARS}


def claude_code_cli_status() -> Dict[str, Any]:
    """Probe the local ``claude`` CLI for the ``claude-code`` provider.

    Returns:
        ``{"binary_found": bool, "binary_path": str | None, "authenticated": bool | None}``.
        ``authenticated`` is ``True``/``False`` once the probe completes and
        parses an actual boolean ``loggedIn`` value -- a confirmed, deliberate
        state. It is ``None`` when the probe itself didn't complete (timeout,
        launch failure, unparsable output) OR completed with a payload that
        isn't the expected shape (not an object, or ``loggedIn`` missing/not
        a boolean -- e.g. an error object from a future CLI version): a
        one-off hiccup or unrecognized response, not confirmed evidence the
        CLI is logged out. Callers that treat "logged out" as run-fatal
        (aborting an entire batch) should NOT treat ``None`` the same way --
        this is called once per photo/group (see ``core._build_provider_client``),
        so a transient or malformed probe response must not be
        indistinguishable from a confirmed missing credential, or one flaky
        call kills an otherwise healthy run. ``authenticated`` is only
        meaningful when ``binary_found`` is True; with no binary it is
        reported ``False`` (a confirmed, non-transient state) rather than
        ``None``.
    """
    binary_path = shutil.which("claude")
    status: Dict[str, Any] = {
        "binary_found": binary_path is not None,
        "binary_path": binary_path,
        "authenticated": None,
    }
    if not binary_path:
        status["authenticated"] = False
        return status
    try:
        proc = subprocess.run(
            [binary_path, "auth", "status"],
            capture_output=True,
            timeout=15,
            env=sanitized_claude_code_env(),
        )
        payload = json.loads(proc.stdout.decode("utf-8", errors="replace") or "{}")
    except (OSError, subprocess.TimeoutExpired, JSONDecodeError):
        return status  # authenticated stays None: the probe itself was inconclusive
    logged_in = payload.get("loggedIn") if isinstance(payload, dict) else None
    if isinstance(logged_in, bool):
        status["authenticated"] = logged_in
    # else: payload wasn't the expected shape -- authenticated stays None.
    return status


def installed_provider_sdks() -> list[str]:
    """Return the providers whose SDK is importable, in ``PROVIDER_SDK_MODULES`` order.

    Detection is by ``find_spec`` rather than by importing: nothing here needs
    the SDKs executed, only known present or absent.

    Returns:
        Provider identifiers with an installed SDK; possibly empty.
    """
    installed: list[str] = []
    for provider, module in PROVIDER_SDK_MODULES.items():
        try:
            if importlib.util.find_spec(module) is not None:
                installed.append(provider)
        except (ImportError, ValueError):
            # find_spec raises for a missing parent package ("google.genai"
            # with no "google") or a module whose __spec__ is unset; both mean
            # "not usable here", which is all this function reports.
            continue
    return installed


def normalize_provider(provider: str | None) -> str:
    """Normalize provider values to supported runtime identifiers."""
    raw = (provider or "").strip().lower()
    if raw in {"claude", "anthropic"}:
        return "anthropic"
    if raw in {"claude-code", "claude_code"}:
        return "claude-code"
    if raw in {"gemini", "google"}:
        return "gemini"
    if raw == "openrouter":
        return "openrouter"
    return "openai"


def provider_display_name(provider: str | None) -> str:
    """Return the user-facing provider name used in prompts/keywords."""
    normalized = normalize_provider(provider)
    if normalized == "anthropic":
        return "Claude"
    if normalized == "claude-code":
        return "Claude Code"
    if normalized == "gemini":
        return "Gemini"
    if normalized == "openrouter":
        return "OpenRouter"
    return "ChatGPT"


def resolve_claude_model(model_or_alias: str | None, default_alias: str | None = None) -> str:
    """Resolve a Claude alias (e.g. sonnet) to a concrete Anthropic model string."""
    model_value = (model_or_alias or "").strip()
    if model_value in CLAUDE_MODELS:
        return CLAUDE_MODELS[model_value]
    if model_value.startswith("claude-"):
        return model_value
    chosen_default = (default_alias or DEFAULT_CLAUDE_MODEL).strip() or DEFAULT_CLAUDE_MODEL
    return CLAUDE_MODELS.get(chosen_default, CLAUDE_MODELS[DEFAULT_CLAUDE_MODEL])


def resolve_model_for_provider(config: Config) -> str:
    """Resolve the effective model name sent to the selected provider API."""
    provider = normalize_provider(config.provider)
    if provider in ("anthropic", "claude-code"):
        preferred = config.model if config.model.startswith("claude-") else config.claude_model_name
        return resolve_claude_model(preferred)
    if provider == "gemini":
        return config.gemini_model_name or "gemini-2.5-flash"
    if provider == "openrouter":
        return config.openrouter_model_name or "moonshotai/kimi-k3"
    return config.model.strip()


MAX_PHOTO_CONTEXT_BYTES = 200 * 1024

# Manifest fields forwarded to the model by default.
DEFAULT_METADATA_FORWARD_FIELDS: tuple[str, ...] = (
    "keywords",
    "title",
    "caption",
    "userComment",
    "instructions",
    "dateTimeOriginal",
    "location",
    "city",
    "state",
    "stateProvince",
    "country",
    "locationShown",
    "gps",
    "faceTags",
)


# === Path helpers ===

def normalize_path(p: str | None) -> str | None:
    """Normalize a path: strip surrounding quotes/space, expand ``~``, normpath.

    This is the canonical path key used throughout the pipeline (manifest items,
    result keys, exiftool inputs). Note that ``os.path.normpath`` is
    platform-dependent — it yields backslashes on Windows — so anything compared
    against these keys must be normalized the *same* way (see the ExifTool
    ``SourceFile`` handling in ``photokin.exiftool.hydrate``). Returns ``None``
    only for ``None`` input.
    """
    if p is None:
        return None
    p = p.strip()
    if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
        p = p[1:-1]
    return os.path.normpath(os.path.expanduser(p))


def ensure_paths_exist(paths: list[str]) -> None:
    """Raise ``FileNotFoundError`` for the first path that isn't an existing file.

    The common cause is a user pasting a quoted path, so the error hint calls
    that out explicitly. Empty entries are skipped.
    """
    for p in paths:
        if p and not os.path.isfile(p):
            logger.error(
                "File not found after normalization: %s\n"
                "        Tip: Don’t include surrounding quotes in the path.",
                p,
            )
            raise FileNotFoundError(p)


# === Vocabulary helpers ===

try:
    import tomllib  # Python 3.11+
    _HAS_TOMLLIB = True
except Exception:
    _HAS_TOMLLIB = False

try:
    import toml  # pip install toml
    _HAS_TOML = True
except Exception:
    _HAS_TOML = False

SECTION_IDS = [
    "people_subjects","clothing_fashion","objects_artifacts","animals_pets",
    "setting_environment","architecture_built","events_occasions","photo_format",
    "written_elements_identifiers","activities_actions","emblems_symbols_context","landscape_nature",
    "documents_records","date_reference",
]

# Old canonical spellings still found in user-customized vocab files.
_LEGACY_SECTION_HEADERS = {
    "date_reference": "date_refernce",
}

FORBIDDEN_KEYWORD_SUBSTRINGS = {
    "family","parents","siblings","mother","father","son","daughter",
    "friends","boyfriend","girlfriend","husband","wife",
    "happy","sad","angry","excited","smiling","serious"
}

# The model frequently proposes shorthand section names (e.g. "people",
# "animals") instead of the canonical compound SECTION_IDS used as TOML
# headers (e.g. "people_subjects", "animals_pets"). Map the common ones so
# those proposals aren't silently dropped.
SECTION_ALIASES = {
    "people": "people_subjects",
    "subjects": "people_subjects",
    "clothing": "clothing_fashion",
    "fashion": "clothing_fashion",
    "objects": "objects_artifacts",
    "artifacts": "objects_artifacts",
    "animals": "animals_pets",
    "pets": "animals_pets",
    "setting": "setting_environment",
    "environment": "setting_environment",
    "locations": "setting_environment",
    "location": "setting_environment",
    "architecture": "architecture_built",
    "events": "events_occasions",
    "occasions": "events_occasions",
    "format": "photo_format",
    "written": "written_elements_identifiers",
    "identifiers": "written_elements_identifiers",
    "activities": "activities_actions",
    "actions": "activities_actions",
    "emblems": "emblems_symbols_context",
    "symbols": "emblems_symbols_context",
    "landscape": "landscape_nature",
    "nature": "landscape_nature",
    "documents": "documents_records",
    "records": "documents_records",
    "date": "date_reference",
    "dates": "date_reference",
    "date_refernce": "date_reference",
}


def normalize_section_id(section: str) -> str:
    """Map a model-proposed section name to a canonical SECTION_IDS entry, if known."""
    key = (section or "").strip().lower()
    if key in SECTION_IDS:
        return key
    return SECTION_ALIASES.get(key, key)


_LOG_PARSE_INPUTS = (os.getenv("MEL_LOG_PARSE_WITH_RETRY") or "").strip().lower()
_LOG_PARSE_INPUTS_ENABLED = _LOG_PARSE_INPUTS not in {"", "0", "false", "no"}


def _load_toml(path: str) -> Dict[str, Any]:
    with open(path, "rb") as f:
        if _HAS_TOMLLIB:  # type: ignore
            return tomllib.load(f)  # type: ignore
        if _HAS_TOML:
            return toml.load(f)     # type: ignore
        raise RuntimeError("TOML support required. Use Python 3.11+ or `pip install toml`.")


def _validate_toml_file(path: str) -> None:
    try:
        _load_toml(path)
    except Exception as e:
        raise ValueError(
            f"TOML validation failed for {path}. The file may be malformed: {e}"
        ) from e


def load_vocab_sections(vocab_path: str) -> Tuple[Dict[str, List[Any]], List[Dict[str, Any]]]:
    """Load the keyword vocabulary TOML into ``(sections, new_keywords)``.

    ``sections`` maps each known ``SECTION_IDS`` id to its keyword list (empty if
    absent), and ``new_keywords`` is the running list of model-proposed additions.
    Missing/malformed sections degrade to empty lists rather than raising, so a
    partially hand-edited vocab file still loads.
    """
    data = _load_toml(vocab_path)
    sections: Dict[str, List[Any]] = {}
    for sid in SECTION_IDS:
        header = sid
        if header not in data and sid in _LEGACY_SECTION_HEADERS and _LEGACY_SECTION_HEADERS[sid] in data:
            header = _LEGACY_SECTION_HEADERS[sid]
        if header in data and isinstance(data[header], dict) and "keywords" in data[header]:
            sections[sid] = data[header]["keywords"] or []
        else:
            sections[sid] = []
    new_keywords_list = data.get("new_keywords", [])
    if not isinstance(new_keywords_list, list):
        new_keywords_list = []
    return sections, new_keywords_list


def flatten_known_keywords(sections: Dict[str, List[Any]], new_keywords_list: List[Dict[str, Any]]) -> Set[str]:
    """Collapse vocab sections + pending additions into one set of known keywords.

    Handles both shapes a section list may contain (bare strings and
    ``{"keyword": ...}`` dicts). Used to decide which model-suggested keywords are
    genuinely new and worth appending to the vocabulary.
    """
    known: Set[str] = set()
    for arr in sections.values():
        for item in arr:
            if isinstance(item, str):
                known.add(item)
            elif isinstance(item, dict) and "keyword" in item:
                known.add(item["keyword"])
    for entry in new_keywords_list:
        k = entry.get("keyword")
        if isinstance(k, str):
            known.add(k)
    return known


def warn_forbiddenish_keywords(keywords: List[str]) -> List[str]:
    """Return warning strings for keywords containing forbidden/subjective terms.

    The model is told to avoid subjective or relationship-implying keywords; this
    is a word-boundary regex guard that flags (does not remove) any that slip
    through, so a reviewer can decide. One warning per offending keyword.
    """
    warnings = []
    for k in keywords:
        if k.strip().endswith(" Analyzed"):
            # Provenance tag (e.g. "Claude claude-sonnet-4-6 Analyzed") auto-added by
            # this tool; not user/model content, so it's exempt from this check.
            continue
        low = k.strip().lower()
        for bad in FORBIDDEN_KEYWORD_SUBSTRINGS:
            if re.search(rf"\b{re.escape(bad)}\b", low):
                warnings.append(f'Keyword "{k}" appears to contain forbidden/subjective/relationship term: "{bad}".')
                break
    return warnings


_PLACEHOLDER_NOTE_FRAGMENTS = {
    "auto-added",
    "auto added",
    "provide a reason",
    "n/a",
    "todo",
    "tbd",
    "placeholder",
}


def note_looks_placeholder(note: str) -> bool:
    """Return True if a reason/note is empty or obvious filler (n/a, todo, etc.).

    The model is required to justify new keywords; this rejects non-answers so
    placeholder reasons don't get treated as real provenance. Empty notes count
    as placeholders.
    """
    note_clean = (note or "").strip().lower()
    if not note_clean:
        return True
    return any(fragment in note_clean for fragment in _PLACEHOLDER_NOTE_FRAGMENTS)


def insert_keyword_into_vocab_file(
    vocab_path: str,
    section: str,
    keyword: str,
    note: str,
) -> bool:
    """
    Insert a single keyword object into the target section's keywords list.

    This is intentionally minimal: we do not parse TOML fully. We find:
      1) The section header line: [section]
      2) The first "keywords = [" line after that header
      3) The closing "]" line of that keywords array
    Then we insert a new object line just before the closing bracket.

    Returns True if insertion occurred; False if we skip (unknown section, etc.).
    """
    kw_clean = (keyword or "").strip()
    note_clean = (note or "").strip()
    section_clean = normalize_section_id(section)

    if not kw_clean:
        logger.warning("Skipping empty keyword insert request.")
        return False
    if kw_clean.upper().startswith("PC-"):
        logger.warning('Skipping keyword "%s" (PC- prefix not allowed).', kw_clean)
        return False
    if not section_clean:
        logger.warning('Skipping keyword "%s" (missing section).', kw_clean)
        return False
    if not note_clean:
        logger.warning('Skipping keyword "%s" (missing note).', kw_clean)
        return False

    path = Path(vocab_path)
    original_text = path.read_text(encoding="utf-8")
    lines = original_text.splitlines()

    header = f"[{section_clean}]"
    header_idx = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if header_idx is None:
        logger.warning(
            'Skipping keyword "%s" (section "%s" not found).', kw_clean, section_clean
        )
        return False

    # Find the first "keywords = [" line after the header, but stop if a new section starts.
    keywords_idx = None
    for i in range(header_idx + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            break
        if stripped.startswith("keywords") and "[" in stripped:
            keywords_idx = i
            break
    if keywords_idx is None:
        logger.warning(
            'Skipping keyword "%s" (section "%s" missing keywords list).', kw_clean, section_clean
        )
        return False

    # Find the closing "]" for the keywords array. We keep it simple: look for a line that
    # contains only "]" after the keywords line.
    closing_idx = None
    for i in range(keywords_idx + 1, len(lines)):
        if lines[i].strip() == "]":
            closing_idx = i
            break
    if closing_idx is None:
        logger.warning(
            'Skipping keyword "%s" (section "%s" keywords list not closed).',
            kw_clean,
            section_clean,
        )
        return False

    # Find the last non-empty, non-comment line before the closing bracket.
    last_idx = None
    for i in range(closing_idx - 1, keywords_idx, -1):
        stripped = lines[i].strip()
        if not stripped or stripped.startswith("#"):
            continue
        last_idx = i
        break

    # Determine indentation: prefer existing entry indentation if present.
    if last_idx is not None and last_idx >= 0:
        indent_match = re.match(r"\s*", lines[last_idx])
        indent = indent_match.group(0) if indent_match else "  "
    else:
        indent = "  "

    # Ensure the previous last entry ends with a comma, so we don't break TOML arrays.
    if last_idx is not None and last_idx != keywords_idx:
        last_line = lines[last_idx].rstrip()
        if not last_line.endswith(","):
            lines[last_idx] = last_line + ","

    # Escape keyword/note safely using JSON encoding, which handles quotes and backslashes.
    kw_json = json.dumps(kw_clean)
    note_json = json.dumps(note_clean)
    new_line = f"{indent}{{ keyword = {kw_json}, note = {note_json} }},"
    lines.insert(closing_idx, new_line)

    updated_text = "\n".join(lines)
    if original_text.endswith("\n"):
        updated_text += "\n"

    path.write_text(updated_text, encoding="utf-8")

    # Validate that TOML still parses; restore original content if it doesn't.
    try:
        _load_toml(vocab_path)
    except Exception as e:
        path.write_text(original_text, encoding="utf-8")
        raise ValueError(
            f"TOML validation failed after inserting keyword into {vocab_path}: {e}"
        ) from e

    logger.info('Added keyword "%s" to section "%s".', kw_clean, section_clean)
    return True


def backup_path_for(path: str) -> Path:
    """Return where :func:`safe_backup` keeps the backup of *path*.

    Backups live under ``~/.photokin/backups`` rather than beside the file, so
    backing up the default vocab never writes into the installed package. The
    name carries a short hash of the absolute path, so two files that share a
    basename never share a backup.

    Args:
        path: The file to be backed up.

    Returns:
        The backup's path; its directory may not exist yet.
    """
    absolute = os.path.abspath(path)
    digest = hashlib.sha1(absolute.encode("utf-8", "surrogateescape")).hexdigest()[:8]
    return Path.home() / ".photokin" / "backups" / f"{os.path.basename(absolute)}.{digest}.bak"


def safe_backup(path: str) -> None:
    """Write a one-time backup of *path* before it is mutated.

    Best-effort and idempotent: it never overwrites an existing backup (so the
    first backup wins) and only warns on failure rather than raising, so backup
    trouble never blocks the primary operation. See :func:`backup_path_for`
    for where the copy goes.

    Args:
        path: The file about to be changed.
    """
    backup_path = backup_path_for(path)
    try:
        if not backup_path.exists():
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, backup_path)
    except OSError as e:
        logger.warning("Could not create backup for %s: %s", path, e)


# === Prompt helpers ===
import importlib.resources as _res

def _prompts_path(cfg: Config | None = None) -> str:
    # Photo archiver ships prompts internally; callers can override via Config.prompts_dir.
    prompts_dir = cfg.prompts_dir if cfg else Config.prompts_dir
    return str(_res.files(__package__) / prompts_dir)

def _resolve_prompt_file(name: str, cfg: Config | None = None) -> str:
    prompts_dir = cfg.prompts_dir if cfg else Config.prompts_dir
    return str(_res.files(__package__) / prompts_dir / name)

def resolve_default_paths(cfg: Config) -> None:
    """Fill in default prompt-related paths if not explicitly set in code."""
    if cfg.vocab_path is None:
        cfg.vocab_path = _resolve_prompt_file("vocab_keywords_examples.toml", cfg)
    if cfg.metadata_forward_path is None:
        mfp = Path(_resolve_prompt_file("metadata_forward.toml", cfg))
        cfg.metadata_forward_path = str(mfp) if mfp.exists() else None
    if cfg.forbidden_path is None:
        cfg.forbidden_path = _resolve_prompt_file("forbidden_inferences.txt", cfg)

# === JSON helpers ===

def _load_json(p: str) -> Any:
    with open(p, "r", encoding="utf-8") as f:
        return json.load(f)

# === Image helpers ===

try:
    from PIL import Image
    _HAS_PIL = True
except Exception:
    _HAS_PIL = False

def _is_tiff(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in (".tif", ".tiff")

def _ensure_pillow():
    if not _HAS_PIL:
        raise RuntimeError("Pillow required for resizing and TIFF conversion. Install: pip install Pillow")

def _open_image(path: str) -> Image.Image:
    _ensure_pillow()
    im = Image.open(path)
    # Auto-orient if EXIF says so
    try:
        from PIL import ImageOps
        im = ImageOps.exif_transpose(im)
    except Exception:
        pass
    return im

def _to_rgb(im: "Image.Image") -> "Image.Image":
    if im.mode not in ("RGB", "L"):
        return im.convert("RGB")
    if im.mode == "L":
        return im.convert("RGB")
    return im

def _resize_if_needed(im: "Image.Image", max_edge: int | None) -> tuple["Image.Image", bool]:
    if not max_edge or max_edge <= 0:
        return im, False
    w, h = im.size
    longest = max(w, h)
    if longest <= max_edge:
        return im, False
    scale = max_edge / float(longest)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    im2 = im.resize((new_w, new_h), resample=Image.LANCZOS)
    return im2, True

def _encode_jpeg_bytes(im: "Image.Image", quality: int) -> bytes:
    buf = io.BytesIO()
    _to_rgb(im).save(buf, format="JPEG", quality=quality, optimize=True)
    return buf.getvalue()

def build_data_url_and_size(path: str, jpeg_quality: int, max_edge: int | None = None) -> tuple[str, int, dict]:
    """
    Return (data_url, raw_bytes_len, meta_dict) for the bytes sent to the model.
    Policy:
      - If TIFF OR max_edge specified -> open via Pillow, optional resize, encode JPEG.
      - Else (JPEG/PNG and no resize) -> pass original bytes/mime.
    meta: {"mime": "...", "width": W, "height": H, "resized": bool}
    """
    if _is_tiff(path) or (max_edge is not None and max_edge > 0):
        im = _open_image(path)
        orig_w, orig_h = im.size
        im2, resized = _resize_if_needed(im, max_edge)
        raw = _encode_jpeg_bytes(im2, jpeg_quality)
        if resized:
            logger.info(
                "Downscaled %s %dx%d -> %dx%d (max_edge=%s)",
                os.path.basename(path),
                orig_w,
                orig_h,
                im2.width,
                im2.height,
                max_edge,
            )
        b64 = base64.b64encode(raw).decode("ascii")
        meta = {"mime": "image/jpeg", "width": im2.width, "height": im2.height, "resized": resized}
        return f"data:image/jpeg;base64,{b64}", len(raw), meta

    # No resize and not TIFF: keep original format
    mime, _ = mimetypes.guess_type(path)
    if mime is None:
        mime = "image/jpeg"
    with open(path, "rb") as fh:
        raw = fh.read()
    # Dimensions (best effort)
    width = height = None
    try:
        im = _open_image(path)
        width, height = im.size
    except Exception:
        pass
    b64 = base64.b64encode(raw).decode("ascii")
    meta = {"mime": mime, "width": width, "height": height, "resized": False}
    return f"data:{mime};base64,{b64}", len(raw), meta

def _create_archival_file(client, file_obj, purpose: str):
    """``client.files.create`` normalized onto ``ProviderApiError``.

    This upload runs unconditionally before the model call for every
    OpenAI-provider request, so left unwrapped, an auth/rate-limit/bad-request
    failure here would reach the caller as a raw SDK exception instead of the
    structured ``provider_message``/``retry_after`` fields the rest of the
    pipeline relies on (see ``api_openai.call_openai_model``, which this
    mirrors). ``AuthenticationError`` is an ``APIStatusError`` subclass, so a
    rejected key lands in the ``api_status`` branch below; ``BadRequestError``
    is caught ahead of it (same ordering as ``call_openai_model`` and
    ``call_openai_compat_model``) so a rejected file -- wrong extension, empty
    file, oversized upload -- lands under ``invalid_input`` like every other
    per-request validation failure, not the generic ``api_status`` bucket.
    """
    if openai is None:
        return client.files.create(file=file_obj, purpose=purpose)
    try:
        return client.files.create(file=file_obj, purpose=purpose)
    except openai.RateLimitError as exc:
        raise ProviderApiError(
            "rate_limit",
            str(exc),
            status_code=429,
            provider_message=extract_provider_message(exc),
            retry_after=extract_retry_after(exc),
        ) from exc
    except openai.BadRequestError as exc:
        raise ProviderApiError(
            "invalid_input",
            str(exc),
            status_code=getattr(exc, "status_code", None),
            provider_message=extract_provider_message(exc),
        ) from exc
    except openai.APIStatusError as exc:
        raise ProviderApiError(
            "api_status",
            str(exc),
            status_code=getattr(exc, "status_code", None),
            provider_message=extract_provider_message(exc),
        ) from exc


def archival_upload(client, path: str, jpeg_quality: int, purpose: str = "user_data") -> str:
    """Upload to Files API for archival. Returns file id. Not used in analysis request."""
    if _is_tiff(path):
        _ensure_pillow()
        im = _open_image(path)
        raw = _encode_jpeg_bytes(im, jpeg_quality)
        logger.info("TIFF -> JPEG in-memory (%s, quality=%d)", os.path.basename(path), jpeg_quality)
        bio = io.BytesIO(raw)
        bio.name = os.path.splitext(os.path.basename(path))[0] + "_upload.jpg"  # type: ignore[attr-defined]
        uploaded = _create_archival_file(client, bio, purpose)
        return uploaded.id
    with open(path, "rb") as fh:
        uploaded = _create_archival_file(client, fh, purpose)
        return uploaded.id


# === Prompt assembly ===

def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()

def build_prompt_bundle(
    model_name: str,
    today: str,
    *,
    provider_name: str | None = None,
    forwarded_meta: Optional[dict] = None,
    forward_fields: Optional[list] = None,
    cfg: Config | None = None,
) -> List[Dict[str, str]]:
    """Assemble the ordered system/instruction prompt pieces sent to the model.

    Stitches the static prompt fragments (system header, rules, vocab examples,
    output format) together with run-specific context — provider/model name,
    today's date, and any forwarded original metadata — into the list of
    role/content blocks the API layer expects. Centralizing assembly here keeps
    prompt ordering identical across single, group, and batch flows.
    """
    pieces: List[Dict[str, str]] = []

    provider = (provider_name or (cfg.provider_name if cfg else None) or "ChatGPT").strip() or "ChatGPT"
    vars_common = {"MODEL_NAME": model_name, "PROVIDER_NAME": provider}

    def add_text(text: str, vars: Dict[str, str] | None = None):
        text = text.strip()
        if vars:
            for k, v in vars.items():
                text = text.replace(f"{{{{{k}}}}}", v)
        pieces.append({"type": "input_text", "text": text})

    def add_txt(name: str, vars: Dict[str, str] | None = None):
        add_text(_read_text(_resolve_prompt_file(name, cfg)), vars)

    add_txt("system_header.txt", vars_common)
    add_txt("instructions_front_back.txt", {"TODAY": today})
    add_txt("image_rules.txt", vars_common)
    add_txt("categories.txt")

    # The rule files above refer to "the provided preferred vocabulary" and the
    # forbidden-inference guardrails, so both must actually reach the model.
    # Honor Config overrides for these two paths (they are also used by the
    # post-run validation/vocab-update steps).
    forbidden_p = (cfg.forbidden_path if cfg else None) or _resolve_prompt_file("forbidden_inferences.txt", cfg)
    add_text(_read_text(forbidden_p), vars_common)

    vocab_p = (cfg.vocab_path if cfg else None) or _resolve_prompt_file("vocab_keywords_examples.toml", cfg)
    add_text("PREFERRED VOCABULARY (TOML)\n\n" + _read_text(vocab_p))

    add_txt("output_format.txt", vars_common)

    # Optional forwarded metadata block (filtered)
    if forwarded_meta:
        effective_forward_fields = list(DEFAULT_METADATA_FORWARD_FIELDS)
        if isinstance(forward_fields, list):
            for field in forward_fields:
                if isinstance(field, str) and field not in effective_forward_fields:
                    effective_forward_fields.append(field)

        sel = {
            k: v for k, v in forwarded_meta.items() if k in effective_forward_fields and v is not None
        }
        if "state" not in sel and sel.get("stateProvince"):
            sel["state"] = sel["stateProvince"]
        try:
            meta_json = json.dumps(sel, ensure_ascii=False)
        except Exception:
            meta_json = str(sel)
        pieces.append({"type": "input_text", "text": "Forwarded metadata: " + meta_json})

        face_block = face_tags_to_llm_block(sel.get("faceTags") if isinstance(sel, dict) else None)
        if face_block:
            pieces.append({"type": "input_text", "text": "[FACE TAGS — AUTHORITATIVE]\n" + face_block})

    photo_context_text = (cfg.photo_context_text if cfg else None) if cfg else None
    if photo_context_text and photo_context_text.strip():
        pieces.append(
            {
                "type": "input_text",
                "text": "[PHOTO CONTEXT — AUTHORITATIVE]\n" + photo_context_text,
            }
        )

    # Final guardrail — provider-specific wording for known quirks.
    guardrail = "Return strictly valid JSON per the specified shape. No markdown, no commentary. Do not use triple-quote markers; use \\n."
    if provider.lower() == "gemini":
        guardrail += (
            "\n\nJSON SYNTAX REMINDERS:"
            "\n• Close arrays with ] not }. Every [ must be matched by ]."
            "\n• Separate sibling key-value pairs with commas, not colons."
            "\n• Do NOT place a comma after the last element in an array or object."
            "\n• Validate that every opening { has a matching } and every [ has a matching ]."
        )
    pieces.append({"type": "input_text", "text": guardrail})
    return pieces


def _truncate_utf8_bytes(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes]
    while truncated:
        try:
            return truncated.decode("utf-8")
        except UnicodeDecodeError:
            truncated = truncated[:-1]
    return ""


def _sanitize_photo_context_text(text: str | None, source_label: str) -> str | None:
    if not text:
        return None
    if not text.strip():
        return None
    truncated = _truncate_utf8_bytes(text, MAX_PHOTO_CONTEXT_BYTES)
    original_bytes = len(text.encode("utf-8"))
    final_bytes = len(truncated.encode("utf-8"))
    if original_bytes > MAX_PHOTO_CONTEXT_BYTES:
        logger.warning(
            "Photo context from %s exceeded %d bytes and was truncated to %d bytes.",
            source_label,
            MAX_PHOTO_CONTEXT_BYTES,
            final_bytes,
        )
    else:
        logger.info("Photo context loaded from %s (%d bytes).", source_label, final_bytes)
    return truncated


def _load_photo_context_file(path: str | None, source_label: str) -> str | None:
    normalized = normalize_path(path)
    if not normalized:
        return None
    try:
        with open(normalized, "r", encoding="utf-8") as fh:
            data = fh.read()
    except OSError as exc:
        logger.warning("Unable to read photo context file (%s): %s", normalized, exc)
        return None
    return _sanitize_photo_context_text(data, source_label)


def resolve_photo_context(
    *,
    cli_text: str | None,
    cli_file: str | None,
    manifest: dict | None,
) -> str | None:
    """Resolve the authoritative photo-context text from the highest-priority source.

    Precedence: ``--photo-context-text`` > ``--photo-context-file`` > the
    manifest's ``photo_context_text`` / context file. Returns the sanitized text,
    or ``None`` if no source supplies any. Having one resolver keeps the priority
    order consistent between CLI and manifest-driven (plugin) runs.
    """
    if cli_text and cli_text.strip():
        return _sanitize_photo_context_text(cli_text, "CLI --photo-context-text")
    if cli_file and str(cli_file).strip():
        return _load_photo_context_file(cli_file, "CLI --photo-context-file")

    if not manifest:
        return None

    manifest_text = manifest.get("photo_context_text")
    if isinstance(manifest_text, str) and manifest_text.strip():
        return _sanitize_photo_context_text(manifest_text, "manifest photo_context_text")

    manifest_path = manifest.get("photo_context_path")
    if isinstance(manifest_path, str) and manifest_path.strip():
        return _load_photo_context_file(manifest_path, "manifest photo_context_path")

    return None


# === JSON parsing ===

def _strip_diff_or_markdown_prefixes(raw: str) -> str:
    """Remove markdown list-item or unified-diff prefixes from Gemini output.

    Gemini sometimes formats JSON as markdown bullet lists (``- "key": ...``)
    or as a unified diff (lines prefixed with ``- `` or ``+ ``).  This function
    detects both patterns and strips the prefixes.

    For diff-style output (both ``-`` and ``+`` lines present), only the ``+``
    lines are kept (the "new" side of the diff) to avoid duplicated content.
    """
    if "- " not in raw and "+ " not in raw:
        return raw

    lines = raw.split("\n")
    minus_count = sum(1 for ln in lines if re.match(r"^\s*- ", ln))
    plus_count = sum(1 for ln in lines if re.match(r"^\s*\+ ", ln))
    json_start_chars = frozenset('"[{}]0123456789-tfn')

    # Diff-style: both + and - lines present — keep only + lines
    if minus_count >= 3 and plus_count >= 3:
        cleaned: list[str] = []
        for ln in lines:
            m_plus = re.match(r"^(\s*)\+ (.*)$", ln)
            if m_plus:
                rest = m_plus.group(2).lstrip()
                if rest and rest[0] in json_start_chars:
                    cleaned.append(m_plus.group(1) + m_plus.group(2))
                    continue
            m_minus = re.match(r"^(\s*)- (.*)$", ln)
            if m_minus:
                # Drop minus lines entirely (old side of diff)
                continue
            cleaned.append(ln)
        return "\n".join(cleaned)

    # Markdown list-style: only - lines
    if minus_count < 3:
        return raw

    cleaned = []
    for ln in lines:
        m = re.match(r"^(\s*)- (.*)$", ln)
        if m:
            rest = m.group(2).lstrip()
            if rest and rest[0] in json_start_chars:
                cleaned.append(m.group(1) + m.group(2))
                continue
        cleaned.append(ln)
    return "\n".join(cleaned)


def _collapse_illegible_runs(raw: str) -> str:
    """Collapse long runs of ``[?]`` or ``[ ? ]`` markers into ``[illegible]``.

    Gemini sometimes emits hundreds or thousands of ``[?]`` markers when it
    encounters bleed-through text on the reverse side of paper.  This bloats
    the JSON string (potentially causing output truncation) and is useless
    for archival purposes.  Collapse 5+ consecutive markers into a single
    ``[illegible]`` token.
    """
    # Match 5+ consecutive [?] or [ ? ] separated by optional whitespace/newlines
    raw = re.sub(
        r'(?:\[[ ]?\?[ ]?\][\s,]*){5,}',
        '[illegible] ',
        raw,
    )
    return raw


def _cleanup_model_json(raw: str) -> str:
    """Fix common model JSON generation quirks via a single-pass scan.

    Handles:
    - Markdown list-item prefixes (``- ``) injected by Gemini.
    - Literal newlines/carriage returns inside string values → \\n / \\r
    - Mismatched closing delimiter: model outputs ``}`` to close an array
      that was opened with ``[`` (a recurring Gemini output quirk).
    - ``]:`` after an array close → ``,`` (model emits `]:` instead of `],``).
    - Trailing commas before ``]`` or ``}`` (common model quirk).
    - Control characters inside strings (tab is allowed, others escaped).
    """
    if not raw:
        return raw

    raw = _strip_diff_or_markdown_prefixes(raw)
    raw = _collapse_illegible_runs(raw)

    result: list[str] = []
    in_string = False
    escape_next = False
    stack: list[str] = []  # '{' or '[' for each open container
    n = len(raw)
    i = 0

    while i < n:
        ch = raw[i]

        if escape_next:
            result.append(ch)
            escape_next = False
            i += 1
            continue

        if in_string:
            if ch == "\\":
                result.append(ch)
                escape_next = True
            elif ch == '"':
                result.append(ch)
                in_string = False
            elif ch == "\n":
                result.append("\\n")
            elif ch == "\r":
                result.append("\\r")
            elif ord(ch) < 0x20 and ch != "\t":
                # Escape other control characters that are invalid in JSON strings
                result.append(f"\\u{ord(ch):04x}")
            else:
                result.append(ch)
        else:
            if ch == '"':
                result.append(ch)
                in_string = True
            elif ch in ("{", "["):
                result.append(ch)
                stack.append(ch)
            elif ch == "}":
                # Remove trailing comma before closing delimiter
                _strip_trailing_comma(result)
                closing_an_array = stack and stack[-1] == "["
                if closing_an_array:
                    result.append("]")
                else:
                    result.append(ch)
                if stack:
                    stack.pop()
                # If we just closed an array (via mismatched }), apply the
                # same ]: -> , look-ahead as for ].
                if closing_an_array:
                    j = i + 1
                    while j < n and raw[j] in (" ", "\t"):
                        j += 1
                    if j < n and raw[j] == ":":
                        result.append(",")
                        i = j + 1
                        continue
            elif ch == "]":
                # Remove trailing comma before closing delimiter
                _strip_trailing_comma(result)
                if stack and stack[-1] == "{":
                    result.append("}")
                else:
                    result.append(ch)
                if stack:
                    stack.pop()
                # Look ahead past whitespace: if next non-space char is ':'
                # replace it with ',' (Gemini quirk: emits ]: instead of ],)
                j = i + 1
                while j < n and raw[j] in (" ", "\t"):
                    j += 1
                if j < n and raw[j] == ":":
                    result.append(",")
                    i = j + 1
                    continue
            else:
                result.append(ch)

        i += 1

    return "".join(result)


def _strip_trailing_comma(result: list[str]) -> None:
    """Remove a trailing comma (and surrounding whitespace) from the result buffer.

    Trailing commas before ``]`` or ``}`` are invalid JSON but commonly
    produced by LLMs.  Walk backwards through *result*, skipping whitespace
    characters, and pop the comma if found.
    """
    # Walk backwards skipping whitespace
    idx = len(result) - 1
    while idx >= 0 and result[idx] in (" ", "\t", "\n", "\r", "\\n", "\\r"):
        idx -= 1
    if idx >= 0 and result[idx] == ",":
        result.pop(idx)


def _extract_json_payload(raw: str) -> str:
    """
    Extract the JSON payload from model output without rewriting its contents.

    - Prefer fenced ```json blocks, otherwise a generic fenced block.
    - If unfenced and junk surrounds the object, slice from the first "{" to
      the last "}" (only when both exist and form a valid range).
    - Always return a stripped string; never alter characters inside.
    """
    s = (raw or "").strip()

    m = re.search(r"```json\s*(.*?)\s*```", s, flags=re.DOTALL | re.IGNORECASE)
    if m:
        payload = m.group(1)
    else:
        m_generic = re.search(r"```\s*(.*?)\s*```", s, flags=re.DOTALL)
        if m_generic:
            payload = m_generic.group(1)
        else:
            first = s.find("{")
            last = s.rfind("}")
            if first != -1 and last != -1 and last > first:
                payload = s[first:last + 1]
            else:
                payload = s

    return payload.strip()


class _ParseLogger:
    """Per-photo JSON parse logger that writes to the batch debug folder.

    Each photo gets its own log file in the debug directory (the same one used
    by ``_build_llm_dump_writer`` in core.py).  Entries are appended with
    timestamps so every stage of ``parse_with_retry`` is captured.
    """

    def __init__(self, config: Config | None, source_path: str | None) -> None:
        self._enabled = _LOG_PARSE_INPUTS_ENABLED
        self._path: Path | None = None
        if not self._enabled:
            return
        debug_dir = Path(
            (config.debug_dump_dir if config else None)
            or os.path.join(os.getcwd(), "debug")
        )
        batch_id = ((config.run_batch_id if config else None) or "batch").strip() or "batch"
        photo_stem = Path(source_path).stem if source_path else "unknown"
        base_name = f"{batch_id}_parse_log_{photo_stem}"
        try:
            debug_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            self._enabled = False
            return
        dest = debug_dir / f"{base_name}.txt"
        suffix = 1
        while dest.exists():
            dest = debug_dir / f"{base_name}_{suffix}.txt"
            suffix += 1
        self._path = dest

    def log(self, raw_text: str | None, label: str) -> None:
        if not self._enabled or self._path is None:
            return
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            with open(self._path, "a", encoding="utf-8") as fh:
                fh.write(f"[{stamp}] {label}\n")
                fh.write(raw_text or "")
                fh.write("\n\n---\n\n")
        except Exception:
            pass



def parse_with_retry(
    raw: str,
    caller_retry_fn,
    *,
    config: Config | None = None,
    source_path: str | None = None,
):
    """
    Parse model JSON with minimal cleanup and helpful error messages.

    Behavior:
    - If the initial raw string is empty/whitespace, call caller_retry_fn()
      once to get a replacement string (usually a re-try from the model).
    - Extract the JSON payload from fences or surrounding text.
    - First attempt: json.loads(payload, strict=True)
    - On failure: run _cleanup_model_json (fixes } vs ] mismatches, escapes
      literal newlines in strings, trailing commas), then
      json.loads(cleaned, strict=False).
    - On failure again: retry with the model once more, then re-attempt
      extraction + cleanup + parse.
    - On final failure: raise JSONDecodeError with augmented context.
    """
    logger = _ParseLogger(config, source_path)

    if not raw or not raw.strip():
        raw = caller_retry_fn()
    logger.log(raw, "parse_with_retry raw")

    payload = _extract_json_payload(raw)

    logger.log(payload, "parse_with_retry payload")

    try:
        return json.loads(payload, strict=True), payload
    except JSONDecodeError:
        pass

    # Second attempt: fix common model JSON quirks and retry.
    cleaned = _cleanup_model_json(payload)
    logger.log(cleaned, "parse_with_retry cleaned")
    try:
        return json.loads(cleaned, strict=False), cleaned
    except JSONDecodeError:
        pass

    # Third attempt: ask the model to regenerate and re-parse.
    logger.log("Retrying with model after cleanup failure", "parse_with_retry retry")
    try:
        raw2 = caller_retry_fn()
    except Exception:
        raw2 = ""
    if raw2 and raw2.strip():
        payload2 = _extract_json_payload(raw2)
        logger.log(payload2, "parse_with_retry retry_payload")
        try:
            return json.loads(payload2, strict=True), payload2
        except JSONDecodeError:
            pass
        cleaned2 = _cleanup_model_json(payload2)
        logger.log(cleaned2, "parse_with_retry retry_cleaned")
        try:
            return json.loads(cleaned2, strict=False), cleaned2
        except JSONDecodeError as e:
            # Use the retry error for the final message since it's the
            # most recent attempt.
            doc = e.doc or cleaned2
            pos = e.pos or 0
            start = max(0, pos - 80)
            end = min(len(doc), pos + 80)
            context = doc[start:end].replace("\n", "\\n")
            snippet = textwrap.shorten(context, width=200)
            augmented_msg = (
                f"{e.msg} at pos {e.pos} (line {e.lineno}, col {e.colno}). "
                f"Context around error: {snippet}"
            )
            raise JSONDecodeError(augmented_msg, e.doc, e.pos) from None

    # Retry produced empty output – report the original cleanup error.
    # Re-run cleanup to get the error details.
    try:
        json.loads(cleaned, strict=False)
    except JSONDecodeError as e:
        doc = e.doc or payload or raw or ""
        pos = e.pos or 0
        start = max(0, pos - 80)
        end = min(len(doc), pos + 80)
        context = doc[start:end].replace("\n", "\\n")
        snippet = textwrap.shorten(context, width=200)
        augmented_msg = (
            f"{e.msg} at pos {e.pos} (line {e.lineno}, col {e.colno}). "
            f"Context around error: {snippet}"
        )
        raise JSONDecodeError(augmented_msg, e.doc, e.pos) from None
    # Should not reach here, but just in case cleanup is now valid:
    return json.loads(cleaned, strict=False), cleaned

# === Filename parsing ===
# Accept common image extensions (case-insensitive)
VALID_EXTS = {".tif", ".tiff", ".jpg", ".jpeg", ".png"}

#: What rename mode renames from a manifest no catalog manages: every photo
#: and video type an archive holds, which is wider than :data:`VALID_EXTS`
#: (the set photokin can send to a model). A manifest a catalog manages is
#: not filtered at all, since the catalog renames every photo it tracks.
RENAMABLE_EXTS: frozenset[str] = frozenset(
    {
        *VALID_EXTS,
        ".psd", ".psb", ".webp", ".heic", ".heif", ".gif", ".bmp", ".jp2",
        ".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".srf", ".sr2",
        ".orf", ".rw2", ".raf", ".pef", ".srw", ".x3f", ".3fr", ".iiq", ".rwl",
        ".mp4", ".mov", ".avi", ".m4v", ".mts", ".m2ts", ".3gp", ".mpg", ".mpeg", ".wmv",
    }
)

#: The ``left_behind`` reason for a manifest item rename mode does not rename.
NOT_RENAMABLE_REASON = "not a photo or video type"

@dataclass
class ParsedName:
    """Structured result of parsing a media filename into its grouping parts.

    ``base_id`` is the shared id that groups variants/sides of the same photo;
    ``variant_id`` distinguishes versions (e.g. a trailing letter); ``part_kind``
    says whether the file is a front/back/page/negative/attached/none;
    ``page_num`` is the page index for multipage docs; ``is_crop`` flags derived
    crop files; ``attachment`` is the role of an attached object or a
    black-and-white copy (``"cover"``, ``"envelope-back"``, ``"note-2"``,
    ``"bw"``) when ``part_kind`` is ``"attached"``; ``variant_suffix`` is the
    variant letter exactly as the name spelled it (``"-b"``, ``"_b"`` or a
    digit-adjacent ``"b"``), empty when there is none; ``page_suffix`` is
    the page tag as the name spelled it (``"-page-001"``, ``"_page3"``). The
    manifest bucket loop -- which every input mode now routes through -- keys off
    these fields.
    """

    base_id: str
    variant_id: str | None
    part_kind: str  # "front"|"back"|"page"|"negative"|"attached"|"none"
    page_num: int | None
    is_crop: bool = False
    attachment: str | None = None
    variant_suffix: str = ""
    page_suffix: str = ""


#: One canonical ordering over :attr:`ParsedName.part_kind`, from "this is the
#: object" to "this is a supporting view of it". Every tie-break in the pipeline
#: that has to rank the files of a group reads it, so the file whose slot is
#: chosen first and the file whose metadata is taken first are the same file.
#: An attached object or a black-and-white copy ranks after everything that is
#: the photo itself, so the front or plain scan always stays primary.
PART_RANK: dict[str, int] = {
    "front": 0,
    "none": 1,
    "page": 2,
    "back": 3,
    "negative": 4,
    "attached": 5,
}

#: Things physically attached to a photo and scanned on their own: a studio
#: folder's or album's cover, the folder itself, the card mount, the envelope
#: it was kept in, a note clipped to it (``-note``, ``-note-2``), a sleeve. A
#: closed list on purpose: only these words split off the base id, so
#: ``smith-farm-01400`` stays photo ``smith-farm-01400`` rather than becoming
#: photo ``smith`` with a role of ``farm-01400``. Kept in step with the
#: archive's ``fha photoindex`` grammar so a file groups the same way in both.
#: A black-and-white copy (``-bw``) is read the same way: a separate print of
#: the photo that groups with it, labelled apart, with a back of its own.
ATTACHED_OBJECT_RE = re.compile(
    r"^(?P<stem>.+?)-(?P<word>bw|cover|folder|mount|envelope|sleeve|note(?:-\d+)?)$",
    re.IGNORECASE,
)

#: ``-pageN`` or ``-page-N``.
PAGE_SUFFIX_RE = re.compile(r"^(.*?)-page-?(\d+)$", re.IGNORECASE)


def attached_role_label(role: str) -> str:
    """Return the display label for an attached-object role.

    Args:
        role: The role as parsed, e.g. ``"envelope-back"`` or ``"note-2"``.

    Returns:
        The label the file travels under and its caption is filed under,
        e.g. ``"Envelope Back"``, ``"Note 2"`` or ``"Black and White Back"``.
    """
    return " ".join(
        "Black and White" if word == "bw" else word.capitalize() for word in role.split("-")
    )

#: Where an entry with no recognized ``part_kind`` sorts: alongside an untagged
#: file, which is what an unparsed one effectively is.
UNRANKED_PART = PART_RANK["none"]

#: Fidelity order for same-stem files that differ only by extension, e.g. a
#: TIFF master beside the JPEG derivative an archivist keeps for browsing. Only
#: one of them is sent to the model, so send the one that lost the least:
#: lossless first, then PNG, then the lossy formats. Alphabetical order -- the
#: fallback this sits in front of -- picks the opposite, since ".jpg" sorts
#: before ".tif", and its compression artifacts are exactly what costs a
#: transcription of faint pencil on the back of a card.
FORMAT_RANK: dict[str, int] = {".tif": 0, ".tiff": 0, ".png": 1, ".jpg": 2, ".jpeg": 2}

#: Where an extension outside :data:`FORMAT_RANK` sorts: after all of them.
UNRANKED_FORMAT = 3


class SlotFacts(NamedTuple):
    """What :func:`slot_rank_key` ranks a file by."""

    crop: bool
    preferred: bool
    part_kind: str | None
    page_num: int | None
    version: str | None
    path: str


def slot_rank_key(facts: SlotFacts) -> tuple[int, int, int, int, int, str, int, str, str]:
    """Order the files of one group, most "the object" first.

    The one rule for which of a group's files stands for it. Analysis uses it
    to pick the file sent to the model and the one a ``<stem>.md`` transcript
    belongs to; the rename planner uses it to pick which of two same-stem
    files owns that transcript. Two copies of it drifted apart once, and a
    rename then left a transcript naming a file it had moved.

    Crop-ness leads, so a real scan beats a crop of it unconditionally,
    including a crop marked ``preferred``. ``preferred`` comes next, then part
    kind, page number and unversioned-before-versioned. Format fidelity
    settles two files of one stem and part that differ only by extension, and
    the path comes last, so even two indistinguishable files resolve the same
    way every run.

    Args:
        facts: The file's ranking facts.

    Returns:
        A sort key; the smallest is the object.
    """
    extension = os.path.splitext(facts.path)[1].lower()
    return (
        1 if facts.crop else 0,
        0 if facts.preferred else 1,
        PART_RANK.get(facts.part_kind or "none", UNRANKED_PART),
        0 if facts.page_num is None else facts.page_num,
        0 if facts.version is None else 1,
        facts.version or "",
        FORMAT_RANK.get(extension, UNRANKED_FORMAT),
        facts.path.lower(),
        facts.path,
    )


#: A trailing variant letter: ``-b``, or ``b``/``_b`` directly after a digit.
#: ``suffix`` is the letter with its separator, as the name spelled it.
_VARIANT_SUFFIX_RE = re.compile(
    r"^.+?(?P<suffix>-[a-z]|(?<=\d)_?[a-z])?$", flags=re.IGNORECASE
)


def first_missing_variant(letter: str, present: set[str]) -> str | None:
    """Return the first letter before *letter* that *present* lacks, if any.

    A variant letter counts only in order: ``c`` is a variant only when the
    group also has a ``b``, and so on; ``a`` is never required, since the
    unlettered scan usually plays that part. The one rule both grouping and
    the rename planner apply.

    Args:
        letter: The variant letter being judged, lowercase.
        present: Every variant letter the group holds.

    Returns:
        The first missing letter, or ``None`` when *letter* is in order.
    """
    return next((chr(c) for c in range(ord("b"), ord(letter)) if chr(c) not in present), None)


def parse_media_filename(path: str) -> ParsedName:
    """
    Parse media filenames that may include variant letters and part suffixes.

    Rules:
    1) Strip extension, then normalize a ``_``, ``.`` or space in front of a
       crop or part word to ``-`` (:func:`canonicalize_stem`), so
       ``017_back`` reads the same as ``017-back``.
    2) Strip -crop suffix first; it stacks on top of any other tag.
    3) Detect part suffix in priority order: -negative, -back / -front,
       -pageN / -page-N.
    4) If what is left ends in an attached-object word
       (:data:`ATTACHED_OBJECT_RE`), the file is that object, and a -back
       stripped in step 3 is the object's own back: ``-envelope-back`` is the
       role ``envelope-back``, never the photo's back.
    5) After removing the part suffix, detect a trailing single-letter variant ID:
       ``-b``, ``b`` directly after a digit, or ``_b`` directly after a digit.
       Variant letters appear before part suffixes (e.g., ...025b-back-crop).
       Whether a letter really is a variant depends on its siblings, so the
       grouping step may still read it back as part of the base id.
    6) The remaining stem is the base_id.
    """
    name_stem = os.path.splitext(os.path.basename(path))[0]
    # canonicalize_stem swaps one separator character for another, so an index
    # into its result is an index into the name as written.
    stem, _ = canonicalize_stem(name_stem)
    part_kind = "none"
    page_suffix = ""
    page_num: int | None = None
    is_crop = False
    attachment: str | None = None

    lowered = stem.lower()

    # Step 2: strip -crop before anything else
    if lowered.endswith("-crop"):
        is_crop = True
        stem = stem[: -len("-crop")]
        lowered = stem.lower()

    # Step 3: detect part kind
    if lowered.endswith("-negative"):
        part_kind = "negative"
        stem = stem[: -len("-negative")]
    elif lowered.endswith("-back"):
        part_kind = "back"
        stem = stem[: -len("-back")]
    elif lowered.endswith("-front"):
        part_kind = "front"
        stem = stem[: -len("-front")]
    else:
        m_page = PAGE_SUFFIX_RE.match(stem)
        if m_page:
            part_kind = "page"
            page_suffix = name_stem[len(m_page.group(1)) : len(stem)]
            stem = m_page.group(1)
            page_num = int(m_page.group(2))

    if part_kind in ("none", "back"):
        m_attached = ATTACHED_OBJECT_RE.match(stem)
        if m_attached:
            attachment = m_attached.group("word").lower()
            if part_kind == "back":
                attachment += "-back"
            part_kind = "attached"
            stem = m_attached.group("stem")
    # NOTE: Do not infer missing "-page1" here; grouping decides whether an
    # untagged file should be treated as Page 1 only when the group contains
    # other explicit -pageN files.

    m_var = _VARIANT_SUFFIX_RE.match(stem)
    variant_suffix = (m_var.group("suffix") if m_var else None) or ""
    if variant_suffix:
        stem = stem[: -len(variant_suffix)]
    var = variant_suffix[-1:].lower() or None

    return ParsedName(
        base_id=stem,
        variant_id=var,
        part_kind=part_kind,
        page_num=page_num,
        is_crop=is_crop,
        attachment=attachment,
        variant_suffix=variant_suffix,
        page_suffix=page_suffix,
    )


def canonicalize_stem(stem: str) -> tuple[str, list[str]]:
    """Normalize part/crop separators in *stem* before parsing.

    A lenient pre-pass for :func:`parse_media_filename`, applied right to
    left the same way that parser reads a stem: the ``-crop`` suffix first,
    then the part suffix beneath it. Any of ``[_. ]`` immediately in front of
    ``crop``, ``back``, ``front``, ``negative`` or ``pageN`` is rewritten to
    ``-``, the only separator :func:`parse_media_filename` reads there --
    ``_EXPLICIT_BACK_SUFFIX_RE`` in ``core.py`` is the existing precedent for
    accepting those three separators. A separator that is already ``-`` is
    left alone, so an already-canonical stem comes back with no note.

    This function does not touch the trailing variant letter, which
    :data:`_VARIANT_SUFFIX_RE` reads in all of its spellings; both regexes
    below require the full word (``back``, not ``b``) and never match one.

    Args:
        stem: A filename stem (no extension), as read from disk.

    Returns:
        A tuple of the canonical stem and a list of human-readable notes for
        the rename preview -- currently at most one, ``"part separator
        normalized"``, present whenever any separator above was rewritten.
    """

    def _rewrite_before(text: str, word_pattern: str) -> tuple[str, bool]:
        match = re.search(rf"(?P<sep>[_. ]){word_pattern}$", text, flags=re.IGNORECASE)
        if match is None:
            return text, False
        idx = match.start("sep")
        return f"{text[:idx]}-{text[idx + 1:]}", True

    working, crop_changed = _rewrite_before(stem, "crop")

    if working.lower().endswith("-crop"):
        head, crop_tail = working[: -len("-crop")], working[-len("-crop") :]
    else:
        head, crop_tail = working, ""

    part_changed = False
    for word in ("negative", "back", "front"):
        head, part_changed = _rewrite_before(head, word)
        if part_changed:
            break
    else:
        head, part_changed = _rewrite_before(head, r"page\d+")

    canonical = head + crop_tail
    notes = ["part separator normalized"] if crop_changed or part_changed else []
    return canonical, notes


def render_media_filename(
    prefix: str, number: int, digits: int, parsed: ParsedName, ext: str
) -> str:
    """Render a filename from a rendered prefix and a parsed tail.

    The inverse of :func:`parse_media_filename`: for any *parsed* value,
    running the result back through :func:`parse_media_filename` reads out
    the same ``variant_id``, ``part_kind``, ``page_num`` and ``is_crop``
    (``base_id`` is expected to differ -- it becomes ``prefix-{number}``,
    not whatever *parsed* was originally built from). The variant letter is
    always written directly after the digits, never behind a ``-``: that is
    the digit-adjacent alternative of the parser's variant regex, so a
    dashed original (``-b``) always comes back digit-adjacent (``b``) after
    a rename, which is the "variant form normalized" case the planner
    reports -- see ``interface_notes`` on how to detect it, since this
    function does not.

    Args:
        prefix: The rendered prefix, e.g. ``"520601-bag-woodbury"``. A
            trailing ``-`` is trimmed here as well as by the caller, so this
            function never doubles the separator it adds.
        number: The 1-based position within the prefix's numbering bucket.
        digits: Zero-padded width for *number*.
        parsed: The tail to carry over -- everything but ``base_id``.
        ext: The extension, including the leading ``.``.

    Returns:
        The rendered filename, e.g. ``"520601-bag-woodbury-002b-back.tif"``.

    Raises:
        ValueError: If *prefix* is empty once its trailing ``-`` is trimmed,
            or *parsed* claims ``part_kind == "page"`` without a
            ``page_num`` to render, or ``"attached"`` without an
            ``attachment``, or the rendered name would not parse back to the
            same parts (a prefix ending in ``-page`` or ``-note``).
    """
    prefix = prefix.rstrip("-")
    if not prefix:
        raise ValueError("rendered prefix is empty after trimming trailing '-'")

    variant = parsed.variant_id or ""

    if parsed.part_kind == "front":
        part = "-front"
    elif parsed.part_kind == "back":
        part = "-back"
    elif parsed.part_kind == "negative":
        part = "-negative"
    elif parsed.part_kind == "page":
        if parsed.page_num is None:
            raise ValueError("part_kind is 'page' but page_num is None")
        part = f"-page{parsed.page_num}"
    elif parsed.part_kind == "attached":
        if not parsed.attachment:
            raise ValueError("part_kind is 'attached' but attachment is None")
        part = f"-{parsed.attachment}"
    else:
        part = ""

    crop = "-crop" if parsed.is_crop else ""

    rendered = f"{prefix}-{number:0{digits}d}{variant}{part}{crop}{ext}"
    reparsed = parse_media_filename(rendered)
    if (reparsed.variant_id, reparsed.part_kind, reparsed.page_num, reparsed.attachment) != (
        parsed.variant_id,
        parsed.part_kind,
        parsed.page_num,
        parsed.attachment,
    ):
        # A prefix ending in a part word ("scrapbook-page", "aunt-may-note")
        # turns "-001" into a page or note number, so the renamed file would
        # no longer group as the photo it is.
        raise ValueError(
            f"prefix {prefix!r} ends in a word photokin reads as part of the photo "
            f"({rendered!r}); choose a prefix that does not end in it"
        )
    return rendered


def casefold_filename(name: str) -> str:
    """Fold *name* for question (1): would two target names collide?

    Always ``str.casefold()``, on every platform, never
    ``os.path.normcase`` -- ``normcase`` is a no-op on POSIX, so a check
    built from it stops catching a collision the moment photokin runs on
    Linux or macOS, even though the plan it produced is exactly as unsafe
    there as it would be on Windows. A rename plan's duplicate-target
    check, its target-vs-bystander check, and the executor's own preflight
    duplicate check are all this question -- "do these two rendered names
    collide" -- and the answer has to be a property of the PLAN (where the
    files might later live), not of whichever OS happens to be running
    photokin right now.

    Use the return value as a comparison key, e.g.
    ``casefold_filename(a) == casefold_filename(b)`` or as a ``dict``/``set``
    key when grouping many names at once.

    Do not reach for this to answer question (2), "are these two paths the
    same file on disk" -- see :func:`paths_are_same_file` for that. A name
    collision says nothing about file identity: two *existing* files named
    ``SAME.TIF`` and ``same.tif`` on a case-sensitive filesystem really are
    two different files, and folding their names to compare would wrongly
    merge them.

    Args:
        name: A filename (or any single path component) to fold.

    Returns:
        The case-folded name, suitable for equality comparison or hashing.
    """
    return name.casefold()


def json_text(value: Any, *, indent: int | None = None) -> str:
    """Serialize *value* as JSON, keeping non-ASCII text readable where UTF-8 allows.

    A POSIX file name holding a byte that is not UTF-8 reaches Python as a
    lone surrogate, which no UTF-8 file can hold; such a document falls back
    to ``\\uXXXX`` escapes, which read back to the same string.

    Args:
        value: The JSON-serializable value.
        indent: As for ``json.dumps``.

    Returns:
        The JSON text, always encodable as UTF-8.
    """
    text = json.dumps(value, ensure_ascii=False, indent=indent)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value, indent=indent)
    return text


def destinations_may_collide(path_a: str, path_b: str) -> bool:
    """Whether writing *path_a* and *path_b* could land in one file.

    :func:`paths_are_same_file` can only compare spellings when a file does
    not exist yet, so two destinations under different aliases of one folder
    (a symlink and its target) would pass. Their folders exist, so the folders
    are compared by identity and the names by their case-folded spelling,
    which errs toward reporting a clash.

    Args:
        path_a: One destination.
        path_b: The other.

    Returns:
        True when the two may be the same file.
    """
    a, b = os.path.abspath(path_a), os.path.abspath(path_b)
    if os.path.lexists(a) and os.path.lexists(b):
        return paths_are_same_file(a, b)
    return casefold_filename(os.path.basename(a)) == casefold_filename(
        os.path.basename(b)
    ) and paths_are_same_file(os.path.dirname(a), os.path.dirname(b))


def paths_are_same_file(path_a: str, path_b: str) -> bool:
    """Answer question (2): do *path_a* and *path_b* name the same file?

    Uses real filesystem identity, ``os.path.samefile``, whenever both
    paths can be stat'd -- correct on a case-insensitive volume (macOS,
    Windows) and on a case-sensitive one alike, and it never wrongly merges
    two genuinely distinct files that merely happen to share a casefolded
    spelling on a case-sensitive filesystem. This is what a manifest's own
    spelling of a path should be checked against what ``os.scandir``
    returned for that same file, and what a planned source should be
    checked against in an executor's preflight snapshot.

    Falls back to a case-folded string comparison only when at least one of
    the two paths does not exist (so it cannot be stat'd) -- a manifest
    entry for a file that has since vanished, or, in a pure-function
    planner test, a path that was never written to disk at all. That
    fallback is an approximation, accepted only because the alternative is
    no answer at all; it is not a substitute for the real check above when
    a real check is possible.

    Do not use :func:`casefold_filename` alone for this question: it
    answers question (1), whether two rendered names *would* collide if
    the archive later sat on a case-insensitive volume -- a property of a
    plan, not a fact about files that exist right now. Here, on a
    case-sensitive filesystem, ``SAME.TIF`` and ``same.tif`` really are two
    different files, and casefold-only matching would say otherwise.

    Args:
        path_a: One path.
        path_b: The other.

    Returns:
        Whether the two paths refer to the same file.
    """
    norm_a = os.path.normpath(path_a)
    norm_b = os.path.normpath(path_b)
    if os.path.exists(norm_a) and os.path.exists(norm_b):
        try:
            return os.path.samefile(norm_a, norm_b)
        except OSError:
            return False
    return norm_a.casefold() == norm_b.casefold()


# === Folder listing ===
def _is_image_file(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in VALID_EXTS

def list_folder_images(folder: str) -> list[str]:
    """Return the image files directly inside *folder*, in a stable order.

    Listing is all this does: grouping the result into fronts, backs, variants,
    pages, negatives and crops belongs to the manifest bucket loop, which every
    input mode now routes through.

    The sort is part of the contract rather than a nicety. ``os.scandir`` order
    is filesystem-dependent, and while grouping itself is invariant under
    permutation, the ``all_variant_files`` lists and the per-file emission order
    are deliberately input-ordered -- so an unsorted listing would make a folder
    run's output differ between machines. The key mirrors the tie-break used
    everywhere else in the pipeline.

    Args:
        folder: Directory to scan. ``~`` is expanded and the path normalized.

    Returns:
        Paths spelled ``os.path.join(normalized_folder, name)``, sorted by
        ``(name.lower(), name)``.

    Raises:
        NotADirectoryError: If *folder* is not an existing directory.
    """
    folder = os.path.normpath(os.path.expanduser(folder))
    if not os.path.isdir(folder):
        raise NotADirectoryError(folder)

    # scandir over listdir: one stat per entry rather than a second one per
    # candidate path. ``is_file`` follows symlinks, as ``os.path.isfile`` did.
    with os.scandir(folder) as entries:
        names = [
            entry.name
            for entry in entries
            if entry.is_file() and _is_image_file(entry.name)
        ]
    names.sort(key=lambda name: (name.lower(), name))
    return [os.path.join(folder, name) for name in names]

#: Keywords the pipeline applies to say which part of an object a file is. They
#: are asserted per file rather than shared across the group, so every one of
#: them that does not describe *this* file has to come back off it.
PART_MARKER_KEYWORDS: frozenset[str] = frozenset({"back", "negative"})

def part_markers_in(keywords: object) -> frozenset[str]:
    """Return the part markers a keyword collection spells, case-insensitively.

    Reads the same shapes ``merge_original_sources`` accepts -- a list, a bare
    string, or nothing -- so a file's own keywords can be inspected before the
    group's are merged into them.

    Args:
        keywords: A keyword list, a single keyword, or ``None``.

    Returns:
        The subset of :data:`PART_MARKER_KEYWORDS` present, lowercased.
    """
    if isinstance(keywords, str):
        keywords = [keywords]
    if not isinstance(keywords, list):
        return frozenset()
    return frozenset(
        kw.strip().lower()
        for kw in keywords
        if isinstance(kw, str) and kw.strip().lower() in PART_MARKER_KEYWORDS
    )

def apply_part_keyword(record: dict, marker: str | None, leaked: frozenset[str]) -> dict:
    """Assert this file's part marker and strip the ones that leaked onto it.

    Only the markers in *leaked* are removed, and only when they are not
    ``marker`` itself. They are the only ones that can have arrived from another
    file: the group's metadata keywords are merged into every record, so one
    file's marker would otherwise land on all of them. Anything else spelled
    like a marker is somebody's own keyword -- a hand-tagged "Negative" on a
    print scanned from a negative, say -- and deleting it would be proposing the
    removal of user data rather than undoing a leak. ``marker`` is appended when
    it is not already present in any casing, and every other keyword keeps its
    original spelling and position.

    Args:
        record: The merged record to amend in place.
        marker: This file's own marker -- ``"back"``, ``"negative"``, or
            ``None`` for a file that is neither.
        leaked: The markers this record can only have received from a sibling:
            the ones its group applies, less the ones the file itself carried
            before the merge. A subset of :data:`PART_MARKER_KEYWORDS`.

    Returns:
        The same dict, for convenience.
    """
    kws = record.get("keywords") or []
    if isinstance(kws, str):
        kws = [kws]
    unwanted = leaked - ({marker} if marker else set())
    kept = [
        kw for kw in kws
        if not (isinstance(kw, str) and kw.strip().lower() in unwanted)
    ]
    if marker and not any(
        isinstance(kw, str) and kw.strip().lower() == marker for kw in kept
    ):
        kept.append(marker)
    record["keywords"] = kept
    return record

# === Manifest helpers ===
def load_manifest(path: str) -> dict:
    """Load and shape-validate a manifest JSON file.

    Enforces the minimal contract the rest of the pipeline relies on: an object
    with an ``items`` array. Raises ``ValueError`` on anything else so a
    malformed manifest fails fast with a clear message rather than surfacing as a
    confusing error deep in processing.
    """
    data = _load_json(path)
    if not isinstance(data, dict) or "items" not in data or not isinstance(data["items"], list):
        raise ValueError("Manifest must be an object with an 'items' array of {path, ...}.")
    return data

def load_item_metadata(it: dict) -> dict | None:
    """Return inline metadata if present, else load from metadata_path if provided."""
    if isinstance(it.get("metadata"), dict):
        return it["metadata"]
    mp = it.get("metadata_path")
    if mp:
        try:
            return _load_json(normalize_path(mp))
        except (OSError, JSONDecodeError) as exc:
            if os.getenv("MEL_VERBOSE") or os.getenv("MEL_DEBUG"):
                logger.warning("Failed to load metadata from %s: %s", mp, exc)
            return None
    return None

def combine_group_metadata(items_in_group: list[dict]) -> dict:
    """
    Combine all per-item metadata for forwarding to the model.
    Rules:
      - keywords: union (case-insensitive)
      - title/caption/date/location: first non-empty wins, but any item with preferred=true takes precedence

    First-non-empty needs a defined order to be a defined answer, and the answer
    stands for the whole object, so the scan runs from the file that most is the
    object to the file that least is. Preferred items still come first; within
    each half a crop yields to what it was cut from, then :data:`PART_RANK`
    ranks the front print ahead of its back, pages, and negatives, then the path
    settles the rest -- the same order the bucket loop uses to decide which file
    fills a slot, so the group's metadata and the group's primary scan are the
    same file.

    Ranking by path alone is not enough and is actively wrong here: ``-``
    (0x2D) sorts before ``.`` (0x2E), so every ``-back``/``-crop``/``-negative``
    sibling precedes the bare front scan and the front print's own title and
    caption would reach neither the model nor its siblings' records.

    The result is invariant under permutation of ``items_in_group``. Entries
    carrying no ``part_kind`` -- a caller passing raw manifest items rather than
    resolved ones -- all rank alike and fall through to the path, which is the
    previous behavior.
    """
    def _norm_str_set(seq) -> List[str]:
        seen = set(); out = []
        for x in (seq or []):
            if isinstance(x, str):
                k = x.strip().lower()
                if k and k not in seen:
                    seen.add(k); out.append(x.strip())
        return out

    def _scan_key(it: dict) -> tuple[int, int, int, str, str]:
        p = normalize_path(it.get("path") or "") or ""
        return (
            1 if it.get("is_crop") else 0,
            PART_RANK.get(it.get("part_kind") or "", UNRANKED_PART),
            it.get("page_num") or 0,
            p.lower(),
            p,
        )

    keywords: list[str] = []
    title = caption = date = location = state = city = country = user_comment = None
    instructions = None

    # if any preferred has values, pluck them first
    preferred = sorted((it for it in items_in_group if it.get("preferred")), key=_scan_key)
    rest = sorted((it for it in items_in_group if not it.get("preferred")), key=_scan_key)
    scan_order = preferred + rest

    for it in scan_order:
        meta = load_item_metadata(it) or {}
        ks = meta.get("keywords") or meta.get("tags") or []
        if isinstance(ks, str): ks = [ks]
        keywords.extend(ks)
        if not title:    title    = (meta.get("title") or "").strip() or None
        if not caption:  caption  = (meta.get("caption") or "").strip() or None
        if not date:     date     = (meta.get("dateTimeOriginal") or "").strip() or None
        if not location: location = (meta.get("location") or "").strip() or None
        if not state:       state = (meta.get("stateProvince") or "").strip() or None
        if not city:       city = (meta.get("city") or "").strip() or None
        if not country:       country = (meta.get("country") or "").strip() or None
        if not user_comment:
            user_comment = (
                TRANSLATION_SECTION_RE.split(meta.get("userComment") or "", maxsplit=1)[0].strip()
                or None
            )
        if not instructions:
            instructions = (meta.get("instructions") or "").strip() or None

    # dedupe keywords
    keywords = _norm_str_set(keywords)
    out: dict[str, str | list[str]] = {}
    if keywords: out["keywords"] = keywords
    if title:    out["title"] = title
    if caption:  out["caption"] = caption
    if date:
        # Two spellings of one value, deliberately. "date" is what merge.py
        # reads (the gap heuristic and the evidence block) and what
        # merge_original_sources picks; "dateTimeOriginal" is the spelling the
        # forward allowlist, metadata_forward.toml and the README all name, and
        # the one the prompt is written to receive. The rename between the two
        # used to lose the field at the last step.
        out["date"] = date
        out["dateTimeOriginal"] = date
    if location: out["location"] = location
    if state:    out["state"] = state
    if city:     out["city"] = city
    if country:  out["country"] = country
    if user_comment: out["userComment"] = user_comment
    if instructions: out["instructions"] = instructions
    return out

# === Metadata merge helpers ===
def union_keywords(*lists: list[str]) -> list[str]:
    """Case-insensitive, order-preserving union."""
    out, seen = [], set()
    for lst in lists:
        for k in (lst or []):
            if not isinstance(k, str):
                continue
            kk = k.strip()
            lk = kk.lower()
            if kk and lk not in seen:
                seen.add(lk)
                out.append(kk)
    return out

def merge_original_sources(primary: dict | None, fallback: dict | None) -> dict:
    """
    Merge two metadata sources for downstream merging with AI output.

    - keywords/tags: case-insensitive union, preserving order (primary first)
    - title/caption/date/location: prefer ``primary`` when present, else fallback

    ``date`` also reads ``dateTimeOriginal``. ``primary`` is the item's own raw
    metadata, where a hydrated date is spelled ``dateTimeOriginal``; only
    ``combine_group_metadata`` produces the ``date`` spelling. Without the alias
    no file's own date ever reaches its own record, and every file in a group
    would inherit whichever sibling the group scan happened to read first.
    ``state`` reads ``stateProvince`` for the same reason.
    """
    primary = primary or {}
    fallback = fallback or {}

    def _norm_list(val):
        if val is None:
            return []
        if isinstance(val, str):
            return [val]
        return list(val) if isinstance(val, list) else []

    pk = _norm_list(primary.get("keywords") or primary.get("tags"))
    fk = _norm_list(fallback.get("keywords") or fallback.get("tags"))
    keywords = union_keywords(pk, fk)

    aliases = {"date": "dateTimeOriginal", "state": "stateProvince"}

    def _pick(field: str):
        alias = aliases.get(field, field)
        for source in (primary, fallback):
            value = (source.get(field) or source.get(alias) or "").strip()
            if value:
                return value
        return None

    merged: dict[str, str | list[str]] = {}
    if keywords:
        merged["keywords"] = keywords
    for fld in ("title", "caption", "date", "location","state","city","country"): #TODO add notes field
        v = _pick(fld)
        if v:
            merged[fld] = v
    return merged

def dedupe_captions_with_source(items: list[dict]) -> list[dict]:
    """
    Given [{'file': ..., 'caption': '...'}, ...], drop exact-dup captions (case/whitespace-insensitive),
    keep first occurrence order.
    """
    seen, out = set(), []
    for it in items:
        cap = (it.get("caption") or "").strip()
        key = " ".join(cap.split()).lower()
        if cap and key not in seen:
            seen.add(key)
            kept = {"file": it.get("file"), "caption": cap}
            for extra in ("version", "is_back", "source"):
                if extra in it:
                    kept[extra] = it[extra]
            out.append(kept)
    return out

# === Response helpers ===
def extract_usage(resp) -> dict | None:
    """
    Pull normalized token usage from provider response objects.
    Returns None if unavailable.
    """
    try:
        usage_obj = resp.get("usage") if isinstance(resp, dict) else getattr(resp, "usage", None)
        usage_metadata_obj = None
        if not usage_obj:
            usage_metadata_obj = getattr(resp, "usage_metadata", None)
            if not usage_metadata_obj:
                return None

        usage_dict: dict[str, Any] = {}

        def _to_dict(obj: Any) -> dict[str, Any]:
            if isinstance(obj, dict):
                return obj
            if hasattr(obj, "model_dump"):
                return obj.model_dump()
            out: dict[str, Any] = {}
            for key in (
                "input_tokens",
                "output_tokens",
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "input_tokens_details",
                "output_tokens_details",
                "prompt_token_count",
                "candidates_token_count",
                "total_token_count",
            ):
                if hasattr(obj, key):
                    out[key] = getattr(obj, key)
            return out

        if usage_obj:
            usage_dict = _to_dict(usage_obj)
        else:
            gemini_dict = _to_dict(usage_metadata_obj)
            usage_dict = {
                "input_tokens": gemini_dict.get("prompt_token_count"),
                "output_tokens": gemini_dict.get("candidates_token_count"),
                "total_tokens": gemini_dict.get("total_token_count"),
                "input_tokens_details": gemini_dict.get("prompt_tokens_details"),
                "output_tokens_details": gemini_dict.get("candidates_tokens_details"),
            }

        def _as_int(val: Any) -> int | None:
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        model_name = resp.get("model") if isinstance(resp, dict) else getattr(resp, "model", None)
        # Responses API names these input/output_tokens; Chat Completions
        # (OpenRouter and other compat gateways) names them prompt/completion_tokens.
        prompt_tokens = _as_int(usage_dict.get("input_tokens"))
        if prompt_tokens is None:
            prompt_tokens = _as_int(usage_dict.get("prompt_tokens"))
        completion_tokens = _as_int(usage_dict.get("output_tokens"))
        if completion_tokens is None:
            completion_tokens = _as_int(usage_dict.get("completion_tokens"))
        result = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "input_tokens": prompt_tokens,
            "output_tokens": completion_tokens,
            "total_tokens": _as_int(usage_dict.get("total_tokens")),
            "input_tokens_details": usage_dict.get("input_tokens_details"),
            "output_tokens_details": usage_dict.get("output_tokens_details"),
            "model": model_name,
        }
        # claude-code is the only adapter whose response carries a client-side
        # cost estimate (the CLI's own total_cost_usd) -- omitted entirely
        # for every other provider's response shape rather than set to None,
        # so this stays a byte-for-byte no-op for every existing consumer.
        total_cost_usd = resp.get("total_cost_usd") if isinstance(resp, dict) else None
        if isinstance(total_cost_usd, (int, float)):
            result["total_cost_usd"] = total_cost_usd
        return result
    except Exception:
        return None
