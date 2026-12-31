# Changelog

All notable changes to this project are documented here, in the style of
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.10.0]

### Added

- **`--translate LANG` translates the transcription after it is made.** Each
  group with transcribed text gets one extra text-only model call, or
  several for a very long document. Records
  gain `translations` (a map keyed by part label) and `translation`
  (`target_language`, `source_language`, `notes` and, when some parts were
  not translated, `skipped_parts` or, for ones the model returned nothing
  for, `unanswered_parts`). `caption` and `transcriptions` are never
  altered. `--dry-run` and `--show-config` show the setting.
- **The translation is written beside the transcription.** A Markdown
  sidecar gets a `## Translation (<language>)` section per part, and `-w`
  adds a `[Translation (<language>)]` section to the AI block of
  `EXIF:UserComment`, after the analysis. Library callers set
  `Config.translate_to`. A later `-w` run without `--translate` replaces the
  whole AI block, so it removes the translation from the file. With `-r`, an
  earlier translation is left out of the comment sent to the model.
- **`--translate LANG --from-results PATH` translates an earlier run.** It
  reads the transcriptions out of that run's `.ndjson` or `.json` results
  and makes one text-only call per group; no photo is sent. The same records
  come out with the translation added, and the file read is never changed.
  `-s` rewrites the Markdown sidecars, and `-w` updates `EXIF:UserComment`
  and no other tag. Library callers use `photokin.results_translation`.
- **Results say where each file belongs.** The aggregate document gains a
  `files` map with each file's `group`, plus the `id`, `source_path`,
  `sidecar_path` and `write: false` its manifest item set. An `.ndjson`
  record gains `sidecar_path` when the manifest set one.
- **A failed translation never costs the analysis.** A timeout, a lost
  connection or an unusable reply on the translation call is logged, and the
  record is emitted without a translation. A document only partly translated
  keeps what came back and names the missing parts in a warning. Running
  `--from-results` on the output sends only those parts and adds them; that
  run's `complete` record counts `groups_translated`, `groups_partial`,
  `groups_failed` and `groups_not_attempted`.
- **`--from-results` stops when the connection is down.** After three groups
  in a row that could not reach the provider, no further call is made: the
  other records are passed on untranslated, the output is written, and the
  run exits 2 with a `run: fatal` record of type `connection_lost`. An error
  every call would repeat, such as a rejected key, also keeps the
  translations already made.
- **A long translation stays out of the image file.** One over 12,000
  characters is left out of `EXIF:UserComment`, with a warning, so the
  comment cannot push a JPEG's EXIF block past 64 KB. It stays in the
  results and the Markdown sidecar.

### Fixed

- **A lost connection during the consolidation call no longer fails the
  group.** A large document's chunk answers are kept, as they already were
  for other consolidation failures.

## [0.9.1]

### Fixed

- **A Lightroom rename plan covers every catalogued photo again.** 0.9.0
  left any manifest item outside `.tif`/`.jpg`/`.png` out of the plan, so
  PSD, DNG and other raw files, HEIC and video dropped out and the
  Lightroom plug-in refused the whole folder. A manifest with `managed_by`
  now plans every item. Another manifest plans every photo, raw and video
  type, and still leaves out a hand-listed `document.pdf`, which the plan
  now reports in `left_behind` (with a plan warning) instead of only
  logging it.
- **An uncatalogued PSD, raw or video file holds its name.** A plan that
  would rename onto one is refused like a plan that would rename onto an
  uncatalogued TIFF, so Lightroom is never handed a target that is taken.

## [0.9.0]

An album's pages are no longer read as one document, and a run's
changeset now records enough to undo it.

### Changed

- **Each page of a photo album is its own object.** A `-pageN` set reads
  as an album when the name before `-pageN` holds the word `album`, or
  any page has the keyword `album`. Each page then groups with its own
  `-back` and crops. `--page-grouping {auto,document,album}` decides for
  every set instead, a manifest `group` always wins, and the plan lists
  each set it read as an album.
- **A document page keeps its own fields.** A page's title, date,
  location and keywords no longer spread to the other pages. The scans
  of one print still share theirs, so a back still gets its front's title.
- **`_back`, `_front`, `_negative`, `_crop` and `_pageN` pair like the
  hyphen forms**, and a variant letter may follow a digit after an
  underscore (`013_b`).
- **Variant letters count only in order.** `c` is a variant only when
  the group also has a `b` scan; `a` is never required. A lone
  `013_z.tif` is its own photo, and the run says so. This also applies
  to `-b` and `5b`.
- **A run refuses to start when one document holds more than 50 pages.**
  `--max-group-pages N` raises the cap, and `0` lifts it.
- **`-w` saves each file's values from before the write** into the
  changeset as `original_data.written_tags` (changeset `schema_version`
  5), so a revert can restore exactly what was there.
- **The `complete` and `cancelled` records carry `items_recorded`**
  beside `files_recorded`, since items that share a path (Lightroom
  virtual copies) count once as files.
- **Manifest items take `id`, `source_path`, `read`, `write` and
  `sidecar_path`,** for a caller that sends exports such as Lightroom
  virtual-copy crops. `id` and `source_path` come back unchanged on the
  item's records; `read: false` keeps `-r` off the file; `write: false`
  reports the result without ExifTool writing it; `sidecar_path` places
  the Markdown sidecar. Changeset `schema_version` is 6.
- **`photokin --revert-changeset PATH` puts a run's files back**, for an
  agent or developer cleaning up a bad run. Each file's tags go back to
  their `written_tags` values; a file edited since the run is a conflict
  and left alone unless `--force`. `--revert-paths` or `--revert-match`
  narrow it, and `--dry-run` judges without writing. See
  `photokin/exiftool/README.md`.
- **A write that touches an IPTC tag recomputes the Photoshop
  `IPTCDigest`**, which ExifTool left stale, so Lightroom stops warning
  that the XMP may be out of sync.
- **CLI follow-ups.** `photokin --version` prints the version. A flag
  only `--rename` reads (`--plan-out`, `--digits`, `--order`,
  `--undated`, `--today`, `--companions`), or only `--revert-changeset`
  reads, is refused without that mode instead of being ignored.
  `--rename-undo ./scans` treats the folder as the folder, and a missing
  journal says so rather than pointing at file permissions. A
  `--plan-out` error names `--plan-out` in its remedy.
- **Rename mode is harder to wedge.** A NUL byte in a name is refused
  before anything moves; a catalog undo with nothing left to move closes
  its journal; `--rename-finish` refuses a swap it cannot verify and
  skips a companion edited since the plan; a sidecar's `source_file` is
  YAML-decoded before matching and keeps its quoting style, so undo
  restores it byte for byte; run ids carry microseconds so same-second
  journals sort by age; a manifest's non-image entries are left out; and
  case, symlinked folders and non-UTF-8 names are compared by filesystem
  identity throughout.
- **Packaging:** the license is declared as an SPDX string, and the vocab
  backup goes to `~/.photokin/backups` instead of the package folder.

## [0.8.0]

Lightroom now reads back the keywords photokin writes, and an undated scan
gets the model's date even when the model is unsure of it.

### Changed

- **Keywords go to every tag Lightroom reads.** Each keyword added or removed
  in `XMP-dc:Subject` is added or removed in `XMP-lr:HierarchicalSubject`
  (which Lightroom prefers) and `IPTC:Keywords` as well. A hierarchical entry
  such as `People|Ruth` is left as it is. A keyword IIM cannot store exactly
  (characters outside Latin, or longer than 64 bytes) goes to the XMP tags
  only. The allowlist still names only `XMP-dc:Subject`.
- **`-r` reads all three keyword tags.** A keyword held in only some of them
  is kept, and the next write puts it in the others, which repairs a file
  whose Lightroom keywords had gone stale.
- **One rule decides whether a date is written.** A guess is written from a
  confidence of 0.4 (`--date-min-confidence`) when the file has no date, or
  when the file's date is more than 20 years from the guess, since that is
  most likely a scan date. A date closer than that is replaced only on the
  old terms (0.8, for a guess down to the month or day, more than 5 years
  away). A reviewed `DATE:` keyword still locks the date.
- **`DATE: <pattern>` is added only when a date is written.** The model no
  longer adds it; a file whose date was not written no longer gets a keyword
  describing a date it does not hold. A date written below the usual bar
  (0.6 for a file with no date, 0.7 to replace one) also gets the keyword
  `AI Inferred Date`. While that keyword is there, the `DATE:` keyword beside
  it does not lock the date: a later run can replace it on the same terms as
  any date in the file. Remove `AI Inferred Date` once you have checked the
  date. Date keywords are per file; a group's scans no longer share them.
- **Files from earlier versions.** photokin 0.7 and earlier kept the model's
  `DATE:` keyword even when no date was written. That keyword now counts as
  reviewed and locks the date; remove it from an undated file to let
  photokin date it.
- Changeset `schema_version` is now 4: `proposed_changes` may carry
  `keywords_in_hierarchy`, the added keywords already present as a level of
  a hierarchical keyword, which are not added to
  `XMP-lr:HierarchicalSubject`.

## [0.7.0]

Every field the Lightroom plug-in asks for can now be written to the file
through photokin, so Lightroom can re-read the file without losing anything.

### Changed

- **`EXIF:UserComment` keeps your note.** The analysis is appended below the
  file's own comment instead of replacing it. On a re-run only the previous
  `[AI Analysis]` block is replaced, so notes are never duplicated or lost.
  A run with no analysis text proposes no comment change. The merge needs
  `-r` to see the file's comment.
- **Location is written to XMP too.** Each IPTC location tag is also written
  to the XMP tag Lightroom reads (`XMP-photoshop:Country` / `State` / `City`,
  `XMP-iptcCore:Location`). Without it, Lightroom ignored the new IPTC values.
- **The date is written to Date Created too.** `EXIF:DateTimeOriginal` is
  joined by `XMP-photoshop:DateCreated` at the precision the model claimed,
  so a year-only guess stays a year. A complete date also goes to
  `IPTC:DateCreated`/`TimeCreated`. The changeset carries
  `XMP-photoshop:DateCreated` beside every capture-date change; the allowlist
  still names only `EXIF:DateTimeOriginal`.
- **`-r` reads location and Date Created.** Location comes from XMP, then
  IPTC, and a location already in the file beats the model's guess. A date
  set only in Date Created counts as the file's own date.
- **Instruction tags no longer feed `userComment`.** The standalone manifest
  reader maps them to a new `instructions` key, which is still forwarded to
  the model.
- Changeset `schema_version` is now 3.

### Fixed

- **Accented and non-Latin text survives, and so do accented folders.** On
  Windows, ExifTool read its command line in the system code page: a value
  like `Grand-mère` or `Łódź` (caption, note, keyword, place) was written as
  `Grand-m?re` / `L?dz`, and a photo under a folder like `Grand-mère` could
  not be read or written at all. A command holding any non-ASCII text now
  reaches ExifTool as a UTF-8 argument file, and `-r` decodes ExifTool's
  output as UTF-8.
- **A rename prefix ending in `-page` or `-note`** is refused instead of
  producing names that would regroup as pages or notes.

### Added

- **Scans of things attached to a photo group with it.** A file ending in
  `-cover`, `-folder`, `-mount`, `-envelope`, `-sleeve`, `-note` or
  `-note-N` (optionally followed by `-back`, then `-crop`) joins the photo's
  group, is sent in the same call, and ranks after the back. A studio
  imprint on a cover now informs the portrait's date and place. Only these
  words group, so `smith-farm-01400` stays one name. This regroups folders
  that already hold such files.
- **`-bw`** marks a black-and-white copy of the same photo (`-bw-back` is
  that copy's back); it groups with the photo and never leads it. **`-page-N`**
  is accepted beside `-pageN`, matching the archive's `fha photoindex`.

## [0.6.4]

### Fixed

- **A new Claude model that rejects `temperature` or a manual thinking
  budget no longer fails every request.** photokin guesses both from the
  model id, and a wrong guess used to be fatal (Haiku 5.5 hit both until
  0.6.3 special-cased it). The Claude backend now does what the OpenAI one
  already did: on a 400 rejecting `temperature` it retries once without it,
  and on a 400 rejecting `thinking.type.enabled` it retries once with
  adaptive thinking. Other 400s still fail immediately, and a retry that
  hits the same rejection fails rather than looping.

### Added

- **`--provider claude-code` (experimental)**: runs Claude models through a
  locally-installed [Claude Code](https://claude.com/claude-code) CLI instead
  of the Anthropic API, needing no `ANTHROPIC_API_KEY` — just a `claude` CLI
  authenticated via `claude setup-token`/`claude auth login`. Shares Claude's
  own `--claude-model`/`CLAUDE_MODEL` setting. Like OpenRouter, it is never
  auto-selected and always takes an explicit `--provider claude-code` or
  `LLM_PROVIDER=claude-code`. **Whether this bills against a Claude
  subscription's included usage or as separate metered API-rate usage is
  disputed and unconfirmed** — see the "Claude Code CLI" section under
  [Providers](README.md#providers) for the open GitHub issues, setup, and
  other tradeoffs (subscription-style usage limits instead of API rate
  limits if it does draw from the subscription, slower per-photo due to
  two subprocess spawns per call).

## [0.6.3]

Released from 0.6.2 plus the changes below only; the 0.6.4
`--provider claude-code` work above was merged first but is not in 0.6.3.

### Changed

- **`CLAUDE_MODELS["haiku"]` now resolves to `claude-haiku-5-5`**, not
  Haiku 4.5, matching how `sonnet` tracks the newest Sonnet.

### Fixed

- **Claude Haiku 5.5 (`claude-haiku-5-5`) no longer fails every request.**
  The Haiku special cases in `api_claude.py` were written for Haiku 4.5 and
  matched any `claude-haiku*` id: requests sent `temperature=0` (Haiku 5.5
  400s with "`temperature` is deprecated for this model") and, with thinking
  on, a manual `thinking.type.enabled` budget (Haiku 5.5 accepts only
  `adaptive`). Both now apply to Haiku 4.x only; Haiku 5.5 is treated like
  Sonnet 5 -- no temperature, adaptive thinking.

## [0.6.2]

### Added

- **`--show-config`**: prints this invocation's fully resolved settings
  (provider, models, image/grouping/confidence settings, ExifTool config,
  and which provider API key env vars are set) as JSON and exits, before any
  input is required — the same timing as `--capabilities`, but answering
  "what will this exact command line use" rather than "what can this build
  do." Each API key is reported `set`/not only; the value itself is never
  read into the output.
- **A settings-only invocation with no input now says how to make it a
  standing default.** `photokin --claude-model sonnet` used to just refuse
  with "no input was given." When every flag on the line has an environment
  variable equivalent (`--provider`, `--openai-model`, `--claude-model`,
  `--gemini-model`, `--openrouter-model`, `--exiftool-write`,
  `--exiftool-fields`, `--exiftool-path`), the refusal now also names it and
  shows how to set it for the session.

### Changed

- **`CLAUDE_MODELS["sonnet"]` now resolves to `claude-sonnet-5`**, not the
  previous generation's `claude-sonnet-4-6`. Per Anthropic's own model
  aliasing on the direct API, `sonnet` means Sonnet 5; the pin had simply
  never been bumped since Sonnet 5 shipped.
- **Claude's base output budget is `max_tokens=16384`**, up from `4096`.
  Even without extended thinking requested, a model can spend part of its
  budget on internal reasoning before any answer text exists (observed on
  Sonnet 5) — 4096 was tight enough for a text-dense document to run out
  mid-reasoning. Gemini now sets the same `max_output_tokens=16384` (it had
  no cap before); OpenRouter already used it. All three retry once at a 64k
  ceiling if the base budget still truncates, rather than raising it for
  every call regardless of whether the content needed it — providers bill
  for tokens generated, not the ceiling, so this only costs more on the
  rare call that actually needed the room. OpenAI is intentionally left
  uncapped, since it never had this problem and a photokin-chosen ceiling
  there would only add a new way to truncate that doesn't exist today.
- **Gemini and OpenRouter now retry once without `temperature` if a model
  rejects it**, matching OpenAI and Claude's existing behavior. Neither
  provider has a naming pattern to predict it in advance the way
  `gpt-5`/`claude-opus-4-7` do, so both detect it reactively from the error
  instead.
- Removed the `[INFO] Skipping archival upload for provider X (Files API
  unsupported)` log line, printed on every single file for the three of
  four providers that don't support it — never new information after the
  first occurrence, and never actionable.

### Fixed

- **A Claude response that ran out of budget while still "thinking," before
  any answer text existed, no longer crashes downstream as an opaque
  `JSONDecodeError`.** `extract_claude_output_text` checked whether any
  text was found before checking whether the response was truncated,
  so a text-less truncation fell through to returning the response
  object's own `repr()`, which then failed JSON parsing with an error
  pointing nowhere useful. The truncation check now runs first, raising
  the same clear `length` error a partial-text truncation already got.
  Gemini and OpenRouter now carry the equivalent check (Gemini had no
  truncation detection at all before this).
- Anthropic's SDK has, on at least one observed install, dropped
  `temperature` from `Messages.stream()`'s accepted parameters entirely —
  a client-side `TypeError` raised before any request is sent, not the
  server-side 400 the existing model-name heuristic was written to avoid.
  `call_claude_model` now retries once with `temperature` omitted when this
  happens, regardless of model name.

## [0.6.0]

### Added

- **Rename mode: `--rename PREFIX`.** A grammar-aware mass rename of a
  folder or manifest's files: it keeps every variant tag the naming
  grammar already understands (`-b`/`5b`, `-front`/`-back`/`-negative`,
  `-pageN`, `-crop`), closes the gaps in the numbering, and follows the
  folder's current order.
  ```
  file102.tif          ->  newname-001.tif
  file105.tif          ->  newname-002.tif
  file105b.tif          ->  newname-002b.tif
  file105b-back.tif     ->  newname-002b-back.tif
  ```
  `--rename` alone previews; **photokin renames files on disk only with
  `-w`.** The prefix can be a template — `{date}`, `{today}`, `{folder}`,
  `{orig}` — so `--rename "{date:yymmdd}-bag" -w` restarts the numbering
  per date and `--rename "{orig}" -w` just renumbers and cleans up in
  place. Every apply is journalled before it touches a file, two-phase
  through hidden temporary names so a gap-closing renumber never
  collides, and reversible: `--rename-undo` reverses the latest applied
  run in a folder, `--rename-resume` finishes one an interruption left
  half-done. `--rename-finish` is the one on-disk operation a catalog
  wrapper needs from photokin: it renames only the companions and
  rewrites sidecars for images the catalog application has already
  renamed itself. Companions sharing an image's stem come along, and a
  `.md` transcript two same-stem images share — a TIFF master beside its
  JPEG derivative — follows the same image the analysis half wrote it
  against, so its `source_file:` line is rewritten rather than left
  naming a file the rename moved away. **A folder tracked by a catalog
  application (Lightroom and the like) must be renamed through that
  application, not through photokin directly** — photokin cannot tell
  such a folder apart from an ordinary one on its own, so every
  `--rename` preview says so, and a
  manifest a catalog application exported (`managed_by`) makes `-w` a
  usage error rather than a guess. See "Rename mode: `--rename`" in
  README.md, `docs/rename-mode.md` for the full specification, and
  `docs/rename-contract.md` for the plan and changeset shapes a wrapper
  reads.

### Changed

- **`--rename --dry-run --plan-out PATH` now exits 2 when `PATH` cannot be
  written**, instead of exiting 0 and printing the plan. The dry run used to
  skip that check on the grounds that it writes nothing, which made it a
  weaker rehearsal than the command it stands in for -- `--output-file` and
  `--generate-manifest` have always been checked under `--dry-run`, and
  `--plan-out` now matches them. A dry run that passes is now evidence that
  the real run's destinations are usable.
- **A destination that differs from a file the run needs only by letter case
  is now refused even on a case-sensitive filesystem.** The guard asks
  `utils.paths_are_same_file`, which can only fall back to a case-folded
  comparison when one of the two paths does not exist yet -- and a
  destination that has not been created is the ordinary case. So on Linux,
  `--plan-out scans/BOX3_017.JSON` beside an existing `scans/box3_017.json`
  is now a usage error although those really are two different files there.
  Refusing a contrived spelling is the side to err on when the alternative is
  destroying a file's only copy; spell the destination as something that is
  not a case-variant of a file the run touches.

### Fixed

- **No destination photokin writes may be a file the run depends on, in any
  mode.** Six review rounds each closed one instance of the same defect — a
  write that never asked what was already at its destination — as a one-off
  patch. There is now one guard, asked at the one seam every user-supplied
  destination already passes through: `--plan-out` and the rename changeset
  are checked against every photo and companion the run would rename, a file
  it reports left behind, an earlier run's journal, the input manifest, and
  the names it is about to rename onto; `--output-file`, `--generate-manifest`
  and `--log-file` are checked against the input manifest, `--meta`,
  `--photo-context-file`, an `--output-sidecars` destination and a
  `--sidecar-md` transcript; and two of a run's own destinations landing on
  each other is refused the same way. Matching is filesystem identity, not
  string equality, so a relative path, a `..` detour, a symlink or a hard
  link onto one of those files is caught too. Attempting it is a usage error
  (exit 2) naming both the destination and what it is, whether or not `-w`
  was given and under `--dry-run` alike — previously, `--log-file` reached no
  such check at all and could empty an input photo under a `--dry-run`
  preview that exited 0. The seam covers the `photokin` command only:
  `python -m photokin.exiftool.apply --output PATH` reaches a different
  `main()` in a different module and is deliberately not guarded, so
  `--changeset c.ndjson --output c.ndjson` there still truncates its own
  input.
- **`--rename-undo`/`--rename-resume JOURNAL` resolve a symlinked journal
  before reading it**, so a journal reached through a link is read, appended
  to, and operated on at the folder it really describes rather than the
  folder holding the link — previously, pointing one at a link left its
  bookkeeping and its file moves on two different folders.

## [0.5.0]

### Changed

- **A multipage document's `XMP-dc:Description` now holds each page's own
  transcription, not the whole book.** A group of views of one object — a
  print, its back, a rescan — still gets one shared block written
  byte-identically to every file, exactly as before. A group that is instead
  an ordered sequence of pages gives each file only its own page's text,
  unlabelled, so a `.md` sidecar and its image's Description now cover the
  same page rather than disagreeing about scope the way they did in 0.4.0.
  They agree on scope, not forever on content: Description is merged and a
  sidecar is overwritten, so a later run that rewords a page leaves both
  readings in Description and only the newest in the sidecar.
  A file whose own page never arrived in the model's reply keeps the group's
  whole block as before, and the record now says which of the two it got via
  a new `caption_scope` key (`"part"` or `"group"`). **The migration cost:**
  an archive already processed under an earlier release keeps the
  whole-document caption it already holds — re-running does not clear it —
  so a folder you re-run after upgrading ends up mixed, with newly analyzed
  documents holding per-page captions and previously analyzed ones still
  holding the whole book. See "Documents get their own page, not the whole
  book" in README.md.
- **A long document's transcription now writes.** ExifTool used to receive
  every tag value inline on its own command line, which Windows' roughly
  32,767-character command-line ceiling made unwritable past about 20
  handwritten pages of transcription. A value over 4,000 characters now
  routes through a small temporary file that ExifTool reads directly instead,
  with no change to the value it writes, the flags you pass, or anything
  under that threshold.

## [0.4.0]

### Added

- **Markdown transcript sidecars.** `--sidecar-md {off,auto,all}` (default `off`)
  writes `<stem>.md` beside each analyzed image: YAML frontmatter carrying that
  file's own group, part, page, title, category, keywords, date, location and
  provenance, and a body holding that page's own markdown transcription.
  `all` writes one for every emitted file except crops; `auto` writes one only
  for a group whose category comes back `Document` or `Postcard`. A single-file
  transcript is one flag: `photokin letter.jpg --sidecar-md all`. See
  "A readable transcript beside each scan" and "Markdown transcript sidecars"
  in README.md.
- **Per-part transcription in the response schema.** The model may now return
  `transcriptions`, a map of part label (`"Front"`, `"Back"`, `"Page 1"`, ...)
  to that part's own transcription, alongside or instead of the single
  `caption` string. When present, `caption` is synthesized from it
  deterministically, and it is what lets a sidecar attribute a transcription
  to the one file it belongs to rather than to the whole group. Fully
  optional and tolerant: a response with only `caption` is handled exactly as
  before.
- **Large-document chunking.** `--max-images-per-call N` (default `8`, `0`
  disables) caps the images sent in one model call. A group whose page images
  exceed it is split into contiguous, part-aware chunks (a front/back pair
  and a part's own variant scans are never separated across chunks), each
  sent as its own call, followed by one text-only consolidation call that
  reconciles the chunks' metadata into a single answer and judges page order.
  A group at or under the cap is unaffected. See "Large documents:
  `--max-images-per-call`" in README.md for the full cost/benefit accounting.
- **Page-order findings, recorded not acted on.** For a chunked document, the
  consolidation pass's verdict on page order is written into the record and
  into each sidecar's `page` frontmatter field (with the filename's own
  number kept alongside as `page_from_filename` when the two disagree), and a
  disagreement with the filenames logs a warning naming the group. Nothing is
  ever renamed, reordered, or renumbered.
- `sidecar-xmp` and `sidecar-json` are reserved spellings in the `--sidecar-*`
  family, for standard XMP sidecars and for `--output-sidecars` to fold into
  later — not yet flags photokin accepts.

### Changed

- **A group of more than 8 images now makes more than one model call.**
  `--max-images-per-call` defaults to `8` rather than to no limit, so this
  applies to existing archives without anyone opting in: a 20-page group that
  was one call is now three chunk calls plus one text-only consolidation call.
  The number of images sent is unchanged — what is new is the prompt bundle
  repeated once per chunk, plus the consolidation call's own tokens. Groups at
  or under 8 images, which is nearly every photo group, are untouched and take
  a byte-identical single call. `--max-images-per-call 0` restores the old
  behavior at any size.

- **Transcription conventions now apply to every scan, not just documents.**
  The formatting-aware rules that document mode needed are the same rules
  every transcription now follows: crossed-out text as `~~struck~~` followed
  by its replacement, underlines as `_underlined_`, margin notes as
  blockquotes, footnotes after a `---` rule, and — the sharpest change —
  prose that flows within a paragraph instead of reproducing the object's
  physical line-wrap breaks. Deliberate breaks (lists, poems, addresses,
  salutations, sign-offs, letterheads, forms) are still kept. These marks
  reach `XMP-dc:Description` byte-identically with any `.md` sidecar, because
  they are one transcription, not two.

  **This changes what re-running an already-processed archive produces.**
  Feeding an older caption back in under `-rw` and getting a freshly
  transcribed one back is not new — see "What happens to a caption you
  already have" in README.md — but a re-run under this release is more
  likely to trip it, because the new conventions can genuinely reword a line
  that was transcribed correctly before (a joined paragraph, a newly marked
  strikethrough). Same rule as always decides what happens to the old text:
  where the difference is only in punctuation, spacing or casing, the stored
  line is kept and the new one is dropped; where it changes a word — which a
  flowed paragraph or a newly noticed strikethrough usually does — the old
  line is kept and the new one is added beside it under the same label,
  never silently overwritten. Nothing is lost, but an archive re-run with
  `-rw` after upgrading should expect its captions to grow rather than stay
  byte-identical the way a same-version re-run does.

Earlier history lives in the git log; this file starts recording from 0.4.0
rather than reconstructing releases nobody watched happen.

0.4.0 was merged but never tagged or published, so 0.5.0 is the first release
on PyPI that carries document mode. Its compare link below therefore spans from
0.3.2, and 0.4.0's points at the pull request it landed in rather than at a tag
that does not exist.

[0.6.0]: https://github.com/asielen/photokin/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/asielen/photokin/compare/v0.3.2...v0.5.0
[0.4.0]: https://github.com/asielen/photokin/pull/9
