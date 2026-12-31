# Translation pass and zoom review

Implementation plan for two independent, opt-in passes that run after the
existing analysis: a text-only translation of the transcription, and a
second look at hard-to-read regions of a page at full resolution.

**Target:** 0.10.0 (translation) and 0.11.0 (zoom review) · **Scope:** 2 parts,
shippable separately · **Breaking changes:** none. Both are off by default and
add only optional record keys, so `_NDJSON_SCHEMA_VERSION` stays at 3 under the
rule at `cli.py:118`.

The two in one sentence each. **Part A** (ship first): `--translate LANG` makes
one extra text-only model call per group that turns the finished transcription
into the target language and stores it beside the transcription, never in
place of it. **Part B**: `--zoom-review auto` lets the first pass flag regions
it could not read, crops those regions from the original file at native
resolution, and makes one extra call per flagged page that may correct the
transcription.

---

## 1. What exists today

- **One call per group, or chunks plus consolidation.** `analyze_photo`
  (`core.py:1018`) and `analyze_group_parts` (`core.py:1710`) build data URLs
  with `utils.build_data_url_and_size`, call `api.call_model`, and parse one
  `result` block. Groups over `max_images_per_call` are chunked and reconciled
  by a text-only consolidation call (`_run_consolidation`, `core.py:1941`).
  That consolidation call is the existing model for "a second, text-only pass
  with its own prompt file", and Part A copies its shape.
- **Images are downscaled before the model sees them.** `Config.max_edge`
  defaults to 1024 (`utils.py:264`). The sample register pages are 1500 x 2000
  with up to 40 lines of script, so the first pass reads them at roughly 25 px
  per line. That is the main reason a zoom pass will help, and it means the
  crops must come from the file on disk, not from the downscaled data URL.
- **Transcription is kept apart from interpretation.** `caption` and
  `transcriptions` (a map keyed by part label) are verbatim; `ai_caption` is
  analysis. The consolidation prompt forbids translating or correcting a
  transcription. Both parts below keep that separation.
- **Uncertainty already has a syntax.** `instructions_front_back.txt:160`
  defines `[?]`, `[illegible]`, `[illegible ~N words]`, `[remainder illegible]`
  and bracketed guesses such as `[Dec. 13? 1925?]`. Part B uses these as its
  trigger instead of inventing a confidence score.
- **Outputs.** The record goes to stdout/NDJSON, optionally to the image's
  tags (`canonical.py`, `-w`), and optionally to a Markdown sidecar
  (`doc_sidecar._build_body`) that prints `## Transcription — <part label>`.

## 2. What the sample pages need

The 19 photos are 18th-century Flemish orphan-chamber registers (Camerlynckx,
Leffinghe, Ghistele, Middelkerke, Oudenburgh, Schoore), about 1726 to 1789.
They set these requirements:

| Seen in the samples | Consequence |
| --- | --- |
| Dense pages, small script, phone photos | Zoom crops must be cut from the original file at native resolution |
| One page photographed sideways (Oostende, fol. 99), with no EXIF rotation | The first pass must report each image's rotation so crops are turned upright |
| Bleed-through, and the facing page visible in the gutter | The zoom prompt must say to read only the page already transcribed |
| Marginal notes and later additions in other hands | Regions must be able to sit outside the main text block |
| Sums such as `£ 169: 10: 10 ½ gr`, Roman-numeral ages, abbreviations (`fs`, `xbre`, `gbre`) | Translation keeps figures as written and glosses them, and does not convert |
| Names of people, parishes and aldermen on every line | Translation keeps names exactly as transcribed |

## 3. The worked example

Both passes were done by hand in an earlier agent session on these same 19
pages: photokin transcribed them with `-s` and a context file, and the agent
then enlarged doubtful spots, translated each page, and assembled one Markdown
document. This plan moves the middle two steps into photokin. What that
session showed:

- **The agent enlarged dates, ages, sums and names**, about a dozen crops
  over 19 pages, each scaled up 200 to 700 percent. Every crop but one
  confirmed photokin's reading.
- **The one correction was on a reading photokin had not marked as
  doubtful.** A death date read `1779` was `1772`; it was caught because a
  child's age did not fit, not because of a `[?]`. Uncertainty markers alone
  are therefore not a sufficient trigger. Part B also flags the facts a
  record turns on, and offers a whole-page level.
- **Corrections were applied as an exact, single-occurrence replacement**
  into photokin's text, with the rest inserted untouched and the change
  noted. Part B applies edits the same way.
- **The translation kept every `[x?]` marker and all names as written**, and
  the document carried a glossary and a note on money. Part A's rules and
  `notes` field follow that.
- **The photos were reduced copies**, so some doubts could not be settled at
  any zoom. The review prompt must be free to leave a marker in place.
- **The finished document was one file for the whole set**, with people,
  events and editor's notes. That is a third, later feature; see Decisions.

## 4. Part A: translation pass (0.10.0)

**Status: built and released in 0.10.0.** The README section "Translating
the transcription" is the user documentation; what follows is the design as
built. Part B is not started.

### Behaviour

```bash
photokin register/ -rs --translate en
```

After a group's transcription is final (after consolidation, and after zoom
review when both are on), photokin makes one text-only call carrying the
part-labelled transcriptions and returns a translation per part. Groups with
no transcribed text make no call. A part already in the target language is
returned as skipped, not echoed.

### Record shape

Two optional keys, mirroring `transcriptions`:

```json
"translations": { "Page 1": "Marie, aged 10 years, Pieter about ..." },
"translation": {
  "target_language": "en",
  "source_language": "nl",
  "notes": ["'voogden': sworn guardians appointed by the orphan chamber"],
  "skipped_parts": ["Back"],
  "unanswered_parts": ["Note"]
}
```

`skipped_parts` is optional and lists the parts that were not translated, such
as one already in the target language. `unanswered_parts` is optional and lists
the parts a usable reply returned nothing for, such as one that is only
`[illegible]`. Each is left out when empty. A part in neither list and not in
`translations` was in a call that failed, and is still pending. A reply that
held entries under wrong labels or of the wrong type settles nothing it left
out, since a dropped entry may have been the answer.

`caption`, `transcriptions` and `ai_caption` are not touched. Keys in
`translations` are validated against the group's part labels the same way
`_normalize_transcriptions` does; an unmatched key is dropped with a warning.

### Where it is written

- **NDJSON / JSON:** always, when the flag is on.
- **Markdown sidecar:** a `## Translation (<language>) — <part label>` section
  after the transcription, and `translation_language` in the frontmatter.
- **Image tags (`-w`):** written into the AI block of `EXIF:UserComment`, as a
  `[Translation (<language>)]` section after the AI analysis. It is part of the
  block a re-run replaces, so a note above the block is never touched.

### Prompt

A new `prompts_photo_ai/translation.txt`, sent the way `consolidation.txt` is,
after the shared prompt bundle so PHOTO_CONTEXT (family names, places) applies.
Its rules:

- Translate meaning faithfully and completely, part by part, keeping
  paragraph breaks and the bracket section labels.
- Copy personal and place names exactly as transcribed.
- Carry every uncertainty marker through unchanged. Never resolve a `[?]`.
- Keep dates, sums and numerals as written; a gloss goes in brackets after
  them, for example `xbre [December]`.
- Period or legal terms with no clean equivalent go in `notes`, once each.
- The input is text only. Do not add anything the transcription does not say.

### Code changes

| File | Change |
| --- | --- |
| `utils.py` | `Config.translate_to: str \| None = None` |
| `cli.py` | `--translate LANG`; plan line in `--dry-run` and `--print-config` (one extra call per group with text) |
| `core.py` | `_run_translation(...)` beside `_run_consolidation`, sharing its tolerant parse and failure handling (a failed translation logs and leaves the record otherwise intact); called from `analyze_photo` and `analyze_group_parts`; usage added through `_sum_usages` |
| `prompts_photo_ai/translation.txt` | new |
| `canonical.py` | the `[Translation (<language>)]` section in the AI block of `EXIF:UserComment` |
| `doc_sidecar.py` | translation section and frontmatter key |
| `docs/document-mode-contract.md`, both READMEs, `CHANGELOG.md` | document the flag and keys (`test_docs_alignment` enforces the flag) |
| `tests/test_translation_pass.py` | new: label validation, empty-text skip, failure leaves record intact, sidecar rendering, usage summing, flag off makes no call |

A group whose transcription is too long for one reply is split by part into
several translation calls using `chunking.partition_parts`.

### Translating an earlier run

Built in `photokin/results_translation.py`. `--translate en --from-results
run.ndjson` takes the place of the input: it reads a previous results file and
makes only the translation calls. The results file is the right source because
it holds the per-part map and the part labels; image tags hold only the
flattened caption.

- **Input and output.** Both results formats are read, told apart by content,
  and the output keeps the format. NDJSON is written as groups finish; lines
  nothing changed, the earlier run's envelope included, are copied verbatim.
- **Groups.** Records are per file, so the group is recovered from
  `all_variant_files.all`, which every record carries, together with the text
  itself. One call is made per group and its answer copied to each file.
- **Kept without a call.** Records with no text, error records, and records
  with every part settled in the target language. A failed call leaves its
  group unchanged.
- **Retries.** A partly translated group sends only its pending parts, and the
  answer is merged over what it holds. Another target language replaces it all.
- **Stopping early.** An error every call would repeat (bad key, unknown model)
  stops the run, and so do three groups in a row that could not reach the
  provider. The output still holds every record, with the translations made
  so far.
- **Which part is a file's own.** The grouping entries are rebuilt from the
  versions, sides, crops and pages in `all_variant_files`, and go through the
  same slot assignment the analysis uses (`_assign_group_slots`).
- **`-s`** goes through the same sidecar code as an analysis. The group name
  comes from the NDJSON `progress` records or the aggregate's `files` map.
  In an older aggregate it is derived from the filenames, so a group a
  manifest named, or one made by `--group-by pair` or `none`, can show
  another `group:` in the frontmatter.
- **`-w`** reads each file's current comment, then proposes
  `EXIF:UserComment` alone through the usual changeset.

## 5. Part B: zoom review (0.11.0)

### Step 0: measure before building

Run the 19 sample pages three ways and compare against a hand-checked
transcription of two or three of them:

1. Today's default (`--max-edge 1024`).
2. `--max-edge 2000` with nothing else changed.
3. Full-width strips at native resolution, cut by hand.

If run 2 closes most of the gap, the cheaper fix is a higher default
`max_edge` for text-heavy groups, and zoom review becomes the remedy only for
what is left. Providers also downscale large images themselves, so run 3 shows
the ceiling that only crops can reach. This step needs an API key and decides
the defaults below.

### Flow

```
first pass  ->  flagged regions  ->  crop from original  ->  review call  ->  edits applied
```

1. **Flag.** With `--zoom-review auto`, the first-pass prompt gains one
   optional output key:

   ```json
   "review_regions": [
     {"part": "Page 1", "top": 0.42, "bottom": 0.50, "reason": "faded sum and alderman names"}
   ],
   "image_rotation": {"Page 1": 90}
   ```

   Regions are **full-width horizontal bands**, given as fractions of page
   height. Models place a vertical position far more reliably than a tight
   box, handwriting runs in lines, and a full line gives the context needed
   to read one word in it. A margin note is flagged with an optional
   `left`/`right`. The model is told to flag, in this order: every
   uncertainty marker or bracketed guess; then the dates, ages and sums the
   record turns on, whether or not it doubted them; then names it is not
   sure of.

2. **Trigger without a flag.** A part whose transcription contains
   uncertainty markers but came back with no regions gets its whole page
   split into overlapping bands. This keeps the feature working on models
   that ignore the new key. `--zoom-review all` does this for every page
   with text: a full second reading in bands, at the highest cost.

3. **Crop.** A new `utils.crop_region_data_url(path, band, rotation,
   jpeg_quality)` opens the original through `_open_image`, rotates, pads the
   band by a fixed margin, merges overlapping bands, and encodes without
   downscaling. A band cut from a small photo is scaled up (Lanczos) to a
   fixed working width, as the hand-made crops were. `--zoom-max-regions N` (default 6 per page) caps the count;
   the widest-uncertainty bands win.

4. **Review call.** One call per flagged page: the downscaled page for
   orientation, the labelled crops, and that part's first-pass transcription.
   New prompt `zoom_review.txt`. The reply is a list of edits, not a new
   transcription:

   ```json
   {"edits": [{"region": 2, "find": "pieter [?]", "replace": "pieter de Schepper"}]}
   ```

5. **Apply.** An edit is applied only when `find` occurs exactly once in that
   part's transcription. Anything else is logged and dropped. The review
   call can therefore fix what it was shown and cannot lose or rewrite text
   it was not shown. The caption is re-synthesized from the corrected parts
   with `_synthesize_caption`.

6. **Record.** An optional `zoom_review` key lists the regions, the edits
   applied and the edits rejected, so every change to a transcription is
   auditable. The sidecar frontmatter gains `zoom_reviewed: true`. With `-v`
   the crops are saved in the debug folder.

### Order of passes

```
chunk calls -> zoom review (per page) -> consolidation -> translation -> merge / emit
```

Zoom review runs before consolidation and translation so both read the
corrected text.

### Cost

At most one extra call per page; under `auto`, only for pages with flagged
regions or uncertainty markers. `--dry-run` reports the worst case (one per page). Crops
count against `max_images_per_call`.

### Code changes

| File | Change |
| --- | --- |
| `utils.py` | `Config.zoom_review`, `Config.zoom_max_regions`; `crop_region_data_url` |
| `cli.py` | `--zoom-review {off,auto,all}`, `--zoom-max-regions N`; plan lines |
| `core.py` | `_normalize_review_regions`, `_run_zoom_review`, `_apply_review_edits`; hook in `_analyze_parts_once` and `analyze_photo` |
| `prompts_photo_ai/output_format.txt`, `instructions_front_back.txt` | the optional `review_regions` / `image_rotation` keys, included only when the flag is on |
| `prompts_photo_ai/schema/photo_analysis.schema.json` | the two optional properties |
| `prompts_photo_ai/zoom_review.txt` | new |
| `doc_sidecar.py`, docs, READMEs, `CHANGELOG.md` | as for Part A |
| `tests/test_zoom_review.py` | new: band padding and merging, rotation, region cap, edit applied on a unique match, edit rejected on zero or several matches, marker-triggered fallback, flag off sends the unchanged prompt |

## 6. Risks

- **A review edit makes a transcription worse.** A crop without context can
  be misread with more confidence. Mitigations: the whole page rides along,
  edits are recorded, and the prompt says to leave the marker in place when
  the crop does not settle it.
- **Model-reported positions are wrong.** Bands are padded, and the
  marker-triggered fallback covers the whole page.
- **Translation presented as source.** It lives under its own keys, its own
  sidecar heading and its own labelled section of the AI block in
  `UserComment`, and is never merged into `caption`.
- **Strict-schema providers.** New optional keys must pass OpenAI strict
  mode the way `transcriptions` and `proposed_new_keywords` already do.
- **Cost surprise on large folders.** Both flags are off by default and both
  appear in the `--dry-run` plan.

## 7. Decisions

1. **`-w` writes the translation into the image file in 0.10.0**, as a
   `[Translation (<language>)]` section in the AI block of `EXIF:UserComment`.
   `XMP-dc:Description` stays transcription only.
2. **After-the-fact translation reads a previous results file**
   (`--from-results`).
3. **One target language per run.**
4. **The combined document is a later feature:** one Markdown file for the set,
   each page's transcription and translation together plus a glossary, built
   from the results file once Parts A and B exist. The editor's notes on
   people and events in the worked example were research across pages and are
   out of scope here.

## 8. Build order

1. Part A inline pass, sidecar section, tests, docs. Release 0.10.0.
2. Part A `--from-results`. Also in 0.10.0.
3. Part B step 0 measurement on the sample pages; settle the band defaults
   and whether `max_edge` should rise for text-heavy groups.
4. Part B flagging and cropping, with crops dumped under `-v` and no review
   call yet, to check band placement by eye.
5. Part B review call, edit application, tests, docs. Release 0.11.0.
