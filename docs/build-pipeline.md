# Build pipeline

Two kinds of brain, two pipelines. A **persona brain** (a course or community) crawls its own sources into `raw/`. A **topic brain** (`kind: topic`) selects items from the shared library. Both end in the same checks, evals and generated skill. See `docs/architecture.md` for the difference and `docs/token-budget.md` for keeping orchestrator and worker token costs low across phases.

Run Python tools with `python -X utf8 -I <framework>/tools/<tool>.py …` (with the venv active). Tools that work on one brain take `--brain <brain-folder>`. Tools that only touch the library take `--workspace <workspace>`. `--help` on any tool lists its options.

Assign each worker a draft folder and publish wiki pages with [`wiki_edits.py write`](agent-reference.md#registering-wiki-writes). The index rebuild closes the pass after checking its content pages.

## Persona brain pipeline

| # | Step | Output | Who |
|---|---|---|---|
| 1 | **Scope.** Who or what, what's in and out, list every source and how to access it | `brain.md` (scope section), `sources.yaml` | orchestrator with user |
| 2 | **Map.** For courses, walk the course outline: modules, lessons, URLs, video host and IDs, attachments | `sources.yaml` filled, `crawl-log.md` | Volume worker (one browser driver per session) |
| 3 | **Crawl.** Download captions or transcripts, lesson text and attachments; parallelize where the session allows it | `raw/<module>/<lesson>.md`, `media/` | Volume workers |
| 4 | **Transcribe.** For videos without captions, transcribe locally with faster-whisper and keep timestamps | `raw/...md` | script run by a subagent |
| 5 | **Verify crawl.** Compare counts against the outline, check for empty or short transcripts, retry failures | `crawl-log.md` | Mechanical worker / script |
| 6 | **Ingest.** Run `wiki_edits.py begin` (after `record --init` once), pass protected pages to workers, and assign one module per task in parallel. Check the wave once with `wave_report.py`, then update `hot.md` and `log.md` and close the pass with `build_wiki_index.py` before starting a merge pass. Review proposals with the user (`wiki_edits.py review`, then the `approve` command it prints or `reject`) | `wiki/` | Volume workers; orchestrator merges |
| 7 | **Extract rules.** Principles, frameworks and rules with quotes; bench vs active | `brain.md`, `wiki/rules/` | orchestrator |
| 8 | **Generate.** Write a thin skill from `brain.md` into `--out` or `AGENT_KNOWLEDGE_CORE_SKILLS_DIR`. Add `consider skill.guidance:` suggestions that fit and regenerate. Use `--check` to detect drift in an installed copy | agent files | orchestrator |
| 9 | **Evaluate.** 5–10 questions with known answers; check citations, drift and inference labels | `evals.md` | orchestrator + user |
| 10 | **Search.** Set up qmd collections `<brain>-wiki` and `<brain>-raw`. Without qmd, the skill uses grep | qmd collections | script |

## Topic brain pipeline

library → catalogue → triage → fetch → speaker pass → ingest waves → merge → debates → rule audit → draft skill → evals → skill

| # | Step | Tools and briefs | Output | Who |
|---|---|---|---|---|
| 1 | **Scope.** Experts, extraction areas, evidence types, exclusions, hand-offs to sibling brains. Register each publisher | `template-topic/`; `library/<publisher>/sources.yaml` | `brain.md`, `sources.yaml` per publisher | orchestrator with user |
| 2 | **Catalogue.** List every item of each publisher, metadata only | `library_yt.py catalogue`, `web_to_raw.py list`, `book_to_raw.py` | `catalogue.tsv` | volume worker / script |
| 3 | **Triage.** Score rows against the brain's extraction areas, then merge into tiers | `triage_inputs.py`, `docs/triage.md`, `triage_merge.py`, `selection_override.py` | `ingest/triage/*.tsv`, `selection.yaml` | low-cost volume workers; orchestrator spot-checks |
| 4 | **Fetch.** Fetch the selected items into raw (or staging for multi-speaker items) | `library_yt.py fetch --selection …`, `web_to_raw.py fetch`, `book_to_raw.py` | `library/<publisher>/raw/` | volume worker |
| 5 | **Speaker pass.** Diarize multi-speaker items, name the speakers, finalize (skip for single-author text) | `diarize.py`, `speaker_naming.md`, `finalize_raw.py` | raw with `speakers`, `people.yaml` | script + naming agents |
| 6 | **Examples** (optional). Measure demonstration videos, then annotate them | `example_frames.py`, `check_examples.py`, `link_examples.py` | `library/<publisher>/examples/`, `wiki/examples/` | script + volume workers |
| 7 | **Ingest waves.** Start each pass with `wiki_edits.py begin` (after `record --init` once). Workers write source pages and staging and propose updates to protected pages, passing the version each draft started from (`version`, then `propose --base`). Check each publisher group's wave once with `wave_report.py`, then update `hot.md` and `log.md` and close the pass with `build_wiki_index.py` | `wiki_edits.py begin`, `briefs/topic-ingest-brief.md`, `check_wiki.py`, `wave_report.py` | `wiki/sources/`, `ingest/staging/` | volume workers |
| 8 | **Merge.** Start with `wiki_edits.py begin`; survey concepts, fix duplicate slugs, write bundles, `page-groups.yaml` and `item-pages.tsv`, then concept pages (propose updates to protected pages), checking the whole wave once with `check_wiki.py` over the assigned concept pages (`wave_report.py` covers ingest waves only) | `wiki_edits.py begin`, `merge_topic.py survey`, `ingest/slug-map.yaml`, `merge_topic.py bundles`, `briefs/topic-pages-brief.md`, `check_wiki.py` | `ingest/bundles/`, `wiki/{topics,principles,…}/` | volume workers; orchestrator plans groups |
| 9 | **Debates.** One page per question on which sources disagree (propose updates to protected pages) | `briefs/debates-brief.md` | `wiki/debates/` | volume workers |
| 10 | **Rule audit.** Recount rule status by independent voice, check citations, lint, update `hot.md` and `log.md`, then rebuild both indexes to close the pass. Review open proposals with the user and approve each with the command `review` prints, or reject it | `rule_status.py --write`, `check_wiki.py`, `lint_wiki.py --fix-slug-map`, `build_wiki_index.py`, `wiki_edits.py review` | `wiki/rules/`, `wiki/index.md`, `wiki/sources-index.md` | orchestrator |
| 11 | **Rubrics** (optional). Calibrate scoring checklists with two cold graders | `rubric_agreement.py` | `wiki/rubrics/`, `rubric-calibration/` | volume workers + orchestrator |
| 12 | **Draft skill and evaluate.** Generate a draft skill; read any `consider skill.guidance:` suggestions, add what fits to `brain.md`, and regenerate; run cold evals with a fresh agent (including traps), check quotes, fix gaps | `generate_persona.py`, `evals.md`, `verify_eval_quotes.py` | draft skill, `evals-run-<date>.md` | orchestrator |
| 13 | **Final skill and search.** Use `--check` and regenerate if the skill differs. Set up `<brain>-wiki` and the shared `library` qmd collection | `generate_persona.py`, qmd | skill, qmd collections | orchestrator / script |
| 14 | **Keep current.** Re-catalogue, triage the new rows, ingest a new wave | `docs/updates.md`, `refresh_due.py` | updated wiki | as above |

Work in waves: ingest the best-covered publishers first, run the merge pass on what you have, and check the gate and the evals before adding the next wave. Each wave adds source pages and staging; each merge pass rebuilds bundles and concept pages from all staging so far.

**Books and text-only sources:** capture PDFs with `book_to_raw.py` (which writes raw, updates `catalogue.tsv` and appends to `crawl-log.md`; pass `--pages 1-12,40-55` to select pages while keeping original PDF page numbers) and web chapters with `web_to_raw.py fetch` (pass `--from-heading` / `--to-heading` to select a section before capture). Skip step 5 (speaker pass) for single-author text (`speaker_method: single`). For a small fixed set of books you already plan to ingest in full, capture first and record the rows in `selection.yaml` (via `triage_merge.py` or by hand). See `examples/README.md` for a complete text-only topic brain.

**Merge planning files:** before dispatching page and debate writers, the orchestrator writes two small files under `<brain>/ingest/`:

- `page-groups.yaml`:
  ```yaml
  groups:
    - name: group-one
      slugs: [concept-a, concept-b, rule-example]
  debates:
    - slug: debate-example
      title: "Question the sources disagree on?"
      concepts: [concept-a, rule-example]
  ```
- `item-pages.tsv`: two-column UTF-8 TSV with header `item<TAB>page`, mapping `<publisher>/<source_id>` to each source or example page slug (multi-chapter items repeat `item` across rows). Build it from the union of `item`, `items` and each `sources:` raw file's `publisher/source_id`.

## Raw file format (transcripts)

Persona brains:

```markdown
---
source_id: m03-l02
title: <lesson title>
module: <module title>
url: <lesson url>
video: <host>:<id>
duration: 14:32
captured: YYYY-MM-DD
method: captions | whisper | page-text
---
**[0:00]** text…
**[0:31]** text…
```

Paragraph roughly every 30 seconds, with timestamps kept so citations can deep-link. Library raw files (topic brains) add `publisher`, `kind`, `published`, `speakers` and `speaker_method`; see `docs/library.md`.

## Membership sites (logged-in content)

- Use a **real Chrome window the user logs into**: launch it on any OS with `python -X utf8 -I <framework>/tools/launch_chrome.py --brain <brain> [--chrome <executable>]`, which reads `site`, `cdp_port` and `profile` (default `chrome-<brain>`) from `crawl.yaml` and stores the profile under `<workspace>/.secrets/`. Agents attach over CDP (Playwright `connect_over_cdp`). This gets past Cloudflare and avoids automation fingerprints. The user does the login and any 2FA; agents never handle the password.
- Prefer the platform's own JSON/API calls made from inside the logged-in page over HTML scraping.
- Video hosts behind course platforms (Wistia, Vimeo, Kajabi's player) often expose captions or a media ID that yt-dlp can fetch. Try captions first, then audio download plus whisper.
- Crawl politely: sequential requests with small delays, no hammering.

## Tool entry points

Run Python tools with `python -X utf8 -I <framework>/tools/<tool>.py --brain <workspace>/my-course` (or `--workspace <workspace>` for library tools). Isolated mode is supported; tools add their own sibling helper directory to the import path.

**Map and crawl (persona brains)**
- Launch, map and inspect: `launch_chrome.py` (`--brain <brain> [--chrome <executable>]`), `cdp_status.py`, `cdp_probe.py`, `cdp_lesson_probe.py`, `kajabi_map.py`.
- Skool communities: `skool_session.py` (attach to the logged-in tab), `skool_classroom_map.py`, `skool_classroom_crawl.py`, `skool_feed_index.py`, `skool_feed_stats.py`, `skool_thread_tiers.py`, `skool_thread_crawl.py`, `skool_thread.py`, `skool_attachments.py`, `skool_bulk.py` (chains phases and resumes after a cooldown), `skool_next.py`, `skool_verify.py`, `skool_ingest_batches.py`, `skool_probe.py`, `skool_text.py` (shared parsing). Settings come from `<brain>/crawl.yaml` with `platform: skool`.
- Capture and transcribe: `kajabi_lesson_assets.py`, `wistia_to_raw.py`, `whisper_transcribe.py`, `build_raw.py`, `attachment_to_raw.py`, `yt_to_raw.py`, `whisper_lines.py`, `mux_captions.py`.

**Library (topic brains)**
- Catalogue and fetch: `library_yt.py`, `web_to_raw.py` (`--from-heading` / `--to-heading` select sections before capture on paragraph pages; `--recapture` writes a dated capture), `book_to_raw.py` (`--published` accepts `YYYY`, `YYYY-MM` or `YYYY-MM-DD`; `--pages 1-12,40-55` keeps original PDF page numbers; updates `catalogue.tsv` and appends to `crawl-log.md`; helpers in `library_raw.py`).
- Speaker pass: `diarize.py`, `speaker_naming.md` (the naming agent's brief), `finalize_raw.py`.
- Examples: `example_frames.py`, `check_examples.py`, `link_examples.py` (skips protected pages when adding example links).
- Triage: `triage_inputs.py`, `triage_merge.py`, `selection_override.py`.

**Ingest and merge**
- Edit protection (every pass): initialize once with `wiki_edits.py --brain <path> record --init` (and `raw_guard.py --brain <path> record --init` or `--workspace <workspace> record --init` once when adopting on existing raw files). Start every ingest, merge, page-writing or refresh pass with `wiki_edits.py --brain <path> begin`. Hand its protected list to workers so they can propose updates. Workers capture each page's `version` before reading it and pass it as `--base` to `write` or `propose` ([register agent writes](agent-reference.md#registering-wiki-writes)). End with `build_wiki_index.py` and review unrecorded changes and open proposals with the user before reporting done. `wiki_edits.py review` prints an `approve` command tied to the reviewed page and proposal versions; the user runs it or `reject`. For many proposals, `wiki_edits.py plan` saves one review plan, and the user approves it with the `approve-plan` command it prints.
- Ingest: fill `briefs/ingest-brief.md` (persona) or `briefs/topic-ingest-brief.md` (topic), dispatch isolated batches, run `check_wiki.py` on their source pages and staging.
- Merge, persona brain: `merge_staging.py --brain <path> survey`, resolve duplicate slugs in `ingest/slug-map.yaml`, then `merge_staging.py --brain <path> bundles`. Fill `briefs/pages-brief.md` for concept writers.
- Merge, topic brain: `merge_topic.py --brain <path> survey`, then `slug-map.yaml`, then `merge_topic.py --brain <path> bundles`. Write `ingest/page-groups.yaml` and `ingest/item-pages.tsv`, then fill `briefs/topic-pages-brief.md` for concept writers and `briefs/debates-brief.md` for debate writers.
- Rule status, topic brain: `rule_status.py --brain <path> [--write]`.

**Check, generate, evaluate**
- Run `check_wiki.py` on the files you changed. With no file arguments it checks `brain.md`, wiki content pages and staging. It flags corrupt text, checks every source link and locator, verifies quotes, and requires citations or inference labels on bullets in the main claim sections (uncited prose and Evidence notes print as `warning:` lines without failing the check). Fill in Key claims or Key points on source pages. Keep brain card wikilinks inside the vault. On large brains add `--incremental`. It re-checks only the files whose inputs changed: the file itself, a cited capture, `brain.md` settings, `people.yaml`, or the set of wiki pages. It reuses the cached findings for everything else and prints the same output as a full check. The cache lives in `<workspace>/.secrets/check-wiki/`. Moving or renaming pages and captures and re-pointing links are noticed even when the bytes stay the same. `--verbose` names the re-checked files, and `--explain` says why each one was re-checked. It describes each changed input once, such as a re-captured or moved source, a re-pointed link, the `brain.md` settings or `people.yaml`. It then lists each file once with all its reasons, for example "own edit and [1]". For pages at new paths, it guesses from their content whether they were moved, split or merged. It says "unclear" and lists the candidates when more than one old page could match. Results are never reused on a guess. If a capture or page changes during the check, those results are not cached and a warning names the files to re-check. Overlapping runs, such as parallel workers or a long pass alongside quick checks, never store results older than the files. A run killed while saving leaves the previous cache and no lock. A damaged cache, or one copied from another brain, is noted and rebuilt. A plain run still checks everything.
- Run `wave_report.py --brain <brain> --batches <brain-relative yaml> [--wave KEY] [--max-lines 25]` to check staging, pages and protected files for an ingest wave. The batch's nonempty staging must list each assignment under `lessons` (persona) or `items` (topic). An item's explicit raw path must match a page's `sources` entry. A Q&A digest can match by page ID.
- Run `lint_wiki.py` for links and capture integrity. Broken links and changed or missing captures cause it to fail. Human edits and proposals remain warnings. `raw_guard.py --workspace <path> check` checks the recorded hashes of brains and library publishers, including publishers whose `raw/` directory is missing.
- Re-anchor timestamps, paragraphs and pages with `requote.py`. Use `wiki_edits.py` to record a baseline, begin a pass, read status, capture page versions, propose or accept edits, list proposals, review, approve or reject them (one at a time or as a saved plan), and `recover` an interrupted approval. Update `wiki/hot.md` and `wiki/log.md` before running `build_wiki_index.py`, which records the baseline, lists `notes/` and closes the pass. File a proposal for either log page if it is protected.
- Measure: `token_report.py --workspace <path> [--since YYYY-MM-DD] [--claude-dir D] [--codex-dir D] [--t3-db F] [--ctx-warn 200000] [--top 30] [--json]` (reads Claude Code transcripts, Codex sessions and optional T3 Code DB; prints context size, token breakdown and cost by trigger).
- Obsidian: `obsidian_setup.py --brain <path>` or `--workspace <workspace> --all [--gitignore-hub] [--reset]`.
- Evaluate with `verify_eval_quotes.py --brain <path> <answers.md>`. It exits 1 on quote problems. Compare rubric scores with `rubric_agreement.py <grader-a.tsv> <grader-b.tsv>`.
- Generate with `generate_persona.py --brain <path> --out <skills-directory> [--relative-to <dir>]`. Add `--check` to compare both generated files without writing. It exits 1 if either file is missing or differs.
- Remind: `refresh_due.py --workspace <workspace> --all`.
- Search: qmd (`tools/install_qmd.ps1` on Windows; `npm install -g @tobilu/qmd` on macOS/Linux, after `brew install sqlite` on macOS).

The builder lists concepts in `wiki/index.md` and links to `wiki/sources-index.md`, where each source gets its own bullet. Both indexes are covered by the wiki baseline and human-edit protection. Product headings in `wiki/sources-index.md` use registry titles in `sources.yaml` order, with `outline.yaml` titles as fallback. Associate a source with its product using `product:` or `code:`, `crawl.yaml`'s `source_id`, a matching outline product URL, or legacy `(product code main)` notes. Unregistered product codes are still listed.

## Port checks

Run `python -I tests/test_wiki_tools.py --scratch <workspace>/.secrets/scratch` for the targeted offline checks, and `tests/test_topic_checkers.py`, `tests/test_library_tools.py`, `tests/test_skool_tools.py`, `tests/test_obsidian_setup.py`, `tests/test_edit_guards.py` and `tests/test_incremental_wiki.py` for the topic, library, Skool, Obsidian, edit-guard and incremental-check tools. `tests/benchmark_incremental_wiki.py` times incremental against full checks on a generated brain, and `tests/reorganize_incremental_wiki.py` runs reorganisation and cache-recovery sequences and prints a pass/fail summary against full checks. On Windows, subprocess output uses the system encoding even under `-I`; the checks decode with that encoding rather than assuming UTF-8. Scratch fixtures are deleted automatically.

## Rule status and independence

For a document-based topic brain, set `evidence_model: reference` in `brain.md` and register each edition in `sources.yaml`. [Set up reference sources](agent-reference.md#reference-topic-brains) and [capture documents](documents.md). Skip the speaker pass for documents. Cite the title and version or publication date when known.

One current source marked `authority: official` or `authority: primary` makes a reference rule `active`. Without one, the usual independence test applies (two publishers or three items), so expert material in a mixed brain keeps its status. A hand-set `contested` holds while current evidence still opposes the rule. Opposing evidence from a different current authoritative source makes it `contested`. Link its debate page. `consensus` still needs two listed experts with no opposition. Older editions named by `supersedes` do not count. `rule_status.py` warns when only superseded sources support a rule. `status_locked: true` takes precedence.

Persona brains: `merge_staging.py` keeps a provisional status: one distinct lesson is `bench`, two or more are `active`. The orchestrator reviews independence before accepting a promotion. A lesson and its case-study follow-up count as one source; independent modules or courses provide stronger evidence (or three or more independently supporting lessons). Count an attachment with its lesson, and count community threads as one source kind.

Topic brains count supporting points and quotes. On a rule's evidence, `stance` defaults to `supports`. Use `nuances` for partial or conditional support and `opposes` for explicit disagreement with the rule itself. Hosts are excluded. `consensus` needs support from two or more listed experts after `expert_aliases` and no opposition from a listed expert. Both tools report listed opposition as a contested candidate for review. Page writers set `contested` and link the debate page.

By default, `active` needs supporting items from at least two publishers or at least three distinct supporting items. With `rule_status: voices` in `brain.md`, `active` instead needs at least two distinct supporting speakers after `expert_aliases` (a duo can count once) and `voice_aliases` (platform staff can count as the platform). The fallback status is `bench`. For a page without a bundle, the audit treats its attributed quotes as support.

`merge_topic.py` and `rule_status.py` preserve `status_locked: true` page statuses and existing `contested` statuses in expert brains. Names alone cannot establish independence. Note known borrowing or citation chains in prose and lock the status with a `status_note` when the voices are dependent. Run the audit without `--write` to preview changes and spot explicit status mismatches or dissent that challenges a computed consensus. With `--write`, each update uses the wiki write guard.

## Lessons learned

Each line says what to do and what happened. They are grouped by stage.

### Crawl

- **Kajabi:** read lesson HTML with in-page `fetch()` + DOMParser (fast, same result as navigating). Attachments 302 to signed S3 URLs that in-page fetch can't follow (CORS): use the context's `ctx.request.get(url, max_redirects=0)` with the browser's User-Agent, then fetch the `location`. Kajabi gives each lesson its own download id for the same file, so dedupe by sha256.
- **Wistia:** `fast.wistia.com/embed/{medias,captions}/<id>.json` are public; captions there are good enough to skip Whisper.
- **Skool access:** fetch `_next/data/<buildId>/<path>.json` and `api2.skool.com` from inside the logged-in tab; course URLs answer with a `__N_REDIRECT` to `?md=<module>`. Page comments with `created-gt=<last>`, not `after`. `POST /files/<id>/download-url?expire=N` returns a signed attachment URL as plain text. Staff roles come from the members list filtered to admins; the gamification role field is not admin.
- **Skool rate limits:** a CDN firewall returned 403 after about 280 requests in 6 minutes. Pacing at 5–7 seconds per request with a 10-minute rest every 60 requests ran about 1,700 requests without a block. Crawlers stop on `RateLimited`; `skool_bulk.py` chains phases and resumes after a cooldown.
- **Video on Skool:** YouTube embeds have good auto-captions; Skool-native video is Mux with an English caption track in the HLS manifest (it needs `Referer` and `Origin` headers); Loom needs Whisper (and some clips are silent intros).
- **Thread files:** two posts can share a date and title slug, so a filename collision must not be treated as an edit. Suffix the post id. `skool_verify.py` checks counts, comment completeness and false `supersedes:`.
- **Lesson ids shift:** ids derived from course position change when the platform inserts lessons at the top. Keep ids in a state file, seeded from the outline, and give new lessons max + 1. A tree-only map has no lesson body, so write a null `content_hash` and compare a hash of the fetched body instead.
- **Refresh runs:** `skool_ingest_batches.py --only-new` skips items already cited or batched and marks edited lessons and existing digests `update: true`. The feed refresh's `changed` list predates the crawls that follow it, so skip threads whose captured count, last comment and hash already match the index.
- **YouTube metadata:** `--flat-playlist` lists a whole channel fast but has no dates or descriptions (short-video tabs especially). Full metadata costs about 3 seconds per video, so fetch details only where triage needs them. Expect 429s and age-gates; `library_yt.py` backs off and logs them.
- **Catalogue TSV:** fields are whitespace-cleaned, so read and write with plain tab splitting. The csv module's escaping round-trip multiplied backslashes on every rewrite.
- **Web pages:** trafilatura handles blogs and docs. JS-rendered or bot-blocked pages need `web_to_raw.py fetch --browser`, which renders them in headless system Chrome.
- **Vendor terms behind accordions:** some legal sections aren't in the served HTML, even with `--browser`. Note the gap on the page rather than paraphrasing the requirement from memory.
- **Check user-supplied PDFs before ingesting.** Look at the first pages. A "book PDF" turned out to be a third-party summary (not primary), another file was a different book with a shared subtitle, and a "full audiobook" video duplicated a book already in the library.
- **Ebook PDF quirks:** shadow-library PDFs stamp a watermark line on every page; drop it with `book_to_raw.py --drop-line "<regex>"`. pypdf returns typographic ligatures and unmapped glyphs as NUL bytes, which make Read and Edit refuse the file; `book_to_raw.py` expands ligatures and maps NUL to U+FFFD. Symbol-font glyphs (game tiles, music notation, chess diagrams) come out as stray letters: tell workers to quote prose only.
- **Papers and scans:** text-layer PDFs convert with pdftotext or pypdf (`raw/paper/`, `@ p. N`). For scanned PDFs, don't have a model transcribe them verbatim: a model copying a copyrighted article page by page was stopped by the API content filter. OCR locally instead (two-column order rebuilt from box positions), set `method: pdf-ocr-model`, and check the scan before quoting.
- **Re-crawls:** after re-crawling a raw file, re-anchor wiki quotes with `requote.py --brain <path> <raw-rel-path> <files...>` (it handles timestamps, `¶N` paragraph and `p. N` page locators; review similarity matches before `--apply`, then check exact quotes) instead of re-ingesting.
- **Select before capture; never edit raw:** use `book_to_raw.py --pages 1-12,40-55` for PDF page ranges and `web_to_raw.py fetch --from-heading "Start" --to-heading "End"` for HTML sections (start inclusive, end exclusive, exact unique headings, renumbered from `¶1`; cannot combine with `--transcript`). Never edit a raw file after capture.

### Transcripts and speakers

- **Whisper (faster-whisper):** uses CUDA when available, otherwise CPU (no Apple GPU backend). On Windows, add the `nvidia/*/bin` wheel dirs with `os.add_dll_directory` (done automatically by `whisper_runtime.py`), and load 16 kHz WAV with numpy (the bundled PyAV decoder breaks). Always scan output for repeated phrases (`(.{8,80}?)\1{2,}`), not just repeated segments; fix loops with `whisper_transcribe.py --anti-loop` (keeps punctuation). `--no-prev-text` removes loops but loses punctuation.
- **Prefer a publisher's own transcript** (named speakers, timestamps, punctuation) over captions plus diarization. YouTube auto-captions mark turns with `>>` but carry no word offsets.
- **Diarization is about 85% right at turn edges.** Turn-aware ECAPA diarization (`diarize.py`) is the default. Whisper word alignment (`--whisper-words`) did not beat it, so it stays opt-in. Ingest reads quotes in context and logs `speaker_doubts` rather than trusting labels.
- **Duo hosts sound alike to the machine.** When a label is clearly one of two co-hosts but no anchor says which, name it with the duo's name, and map both hosts to that name in `expert_aliases` so the duo counts once.
- **Single-speaker channels play clips of other people.** A block labelled with the channel owner may be a clip. Check that the words are the narrator's before quoting them under their name.
- **Quotes need context.** Exact-match checks miss context flips ("X is dangerous" when the speaker is quoting others). Read rule quotes in context. Label every non-primary speaker on the quote line (`— Other Speaker ([[raw/...]] @ t)`); mixed-presenter Q&As need a speaker pass against the raw text.
- **Host questions are not the guest's claims,** and neither are audience lines.
- **`web_to_raw.py --transcript`** treats any `Label:` at a paragraph start as a speaker, so bullet lists like "Key idea: …" in an interview become fake speakers. For short Q&A articles, capture as a post and note the interviewer prefix in the crawl log.
- **Reader comments** can sit below a page's text. Note the paragraph range in the crawl log and quote only the author's own text.

### Triage

- **Calibrate triage agents.** Split agents score the same channel differently (one gave relevance 3 to 4 items, another to 25, mostly changelogs). Spot-check each file and fix with `selection_override.py`.
- **`selection_override.py` only edits items already in `selection.yaml`.** Append items added by hand outside triage (guest voices, single videos) directly, with `override: A` and a `why`.
- **Excluded content class:** if a whole kind of material is off limits, put the exclusion in the triage brief (relevance 0), filter the obvious titles mechanically before triage, and repeat it as a hard rule in the worker brief and in each batch note that touches such items. Prefer teaching material built on a stand-in.
- **Pre-filter thousands of short videos** to the top by views plus the top per year before any model sees them (`triage_inputs.py --shorts-prefilter`).
- **Example videos:** PySceneDetect's AdaptiveDetector (ratio 3, floor 15, minimum shot 0.1 s) catches jump cuts without flagging handheld shake. A labelled contact sheet per video lets a model read the opening frame, on-screen text and rhythm at a glance.

### Ingest

- **Parallel batch workers write source pages and staging only;** a merge pass builds shared pages from per-concept bundles. Give workers a gold example page, a seed slug vocabulary and `check_wiki.py` as the acceptance gate (it verifies frontmatter, citation resolution, verbatim quotes at the cited block, speaker match and cited claims; it does not enforce minimum quote counts, coverage depth or prose quality, so spot-check brief minimums separately).
- **Cap batches by words and by pages** (at most about 50 source pages per batch). Tell workers to reuse slugs from finished staging files; this kept 1,771 concept entries to 262 slugs.
- **Digest community threads** (for example one monthly Q&A digest) instead of writing one page per thread, so member threads stay as context. `check_wiki.py` verifies thread quotes by comment author (`@ c:<id8>`).
- **Recency:** for fast-moving tool brains, tag every staging point `freshness` (evergreen or tool-version or platform), let `merge_staging.py` attach source dates, and give tool pages a **Current vs dated** section. Limit member threads by age and keep all expert material.
- **Dated facts carry their capture date in the text:** "listed at $174.99 (2026-10-16)".
- **Cut slug sprawl at the source.** Two big books produced 140 new slugs, most of them single-chapter sub-ideas. Budget for a heavy `slug-map.yaml` pass, or tell workers to put sub-parts in the points of one principle slug per chapter.
- **Map items to pages from every field.** Source pages that combine several raw files list one `item`, so a map built from `item` or `items` alone leaves bundle items unmapped. Build `item-pages.tsv` from the union of `item`, `items` and each `sources:` raw file's `publisher/source_id`, then check that every bundle item maps.
- **Write UTF-8.** `check_wiki.py` scans whole files for replacement patterns like `expert?s`, `30?45` and `"..." ? ([[raw/...]] @ 3:38)`. It skips lines containing URLs during that scan and checks quote separators separately.
- **No placeholders in paths.** A writer that shortened long raw paths to tokens and planned to substitute them at the end left broken frontmatter when it was stopped. Tell writers to write final paths directly. Then a stopped run can resume by keeping every page that passes the check.
- **Python on Windows:** `python3` is the Microsoft Store alias stub and hangs in agent shells. Tell workers to use the venv's `python -I`, never `python3`. A bare `python -` (script on stdin) with no heredoc also hangs: workers left stuck background jobs that way. Tell them to write a script file or use `-c`.
- **`sed -i` in Git Bash** rewrites CRLF files as LF, and with `autocrlf=true` every file it touches shows as modified. Run it only on the files that need the change, never on a glob.
- **Stalled delegates:** a delegated run can stall silently (status "running", no thread activity). If a batch has written nothing after about 20 minutes, check the child thread's last update, cancel it and rerun it on another provider.
- **Spend limit mid-wave:** a monthly org limit killed a fifth of the workers mid-run. Their work was saved: after the reset, resume each worker with a message that states which pages and staging files already exist, instead of starting new agents.
- **Scale:** dozens of page-writing workers (33 page groups plus 7 debates, up to 23 at once) ran with no rate-limit failures. Each group passed the gate the first time it reported.
- **Missing edit tracking:** agent writes made without `begin` or left unregistered during a pass stay protected. Use `wiki_edits.py --brain <path> status` to inspect them, then ask the owner to acknowledge the intended changes with `accept <page>`.
- **Review once per wave:** in measured builds, the orchestrator's growing context accounted for most of the cost while worker reading was a smaller share; wait until the last worker lands before calling tools, then run `wave_report.py` once (see `docs/token-budget.md`).

### Merge

- **Order matters:** launch debates once their concept groups finish, and variant or hub pages last (they link every page of their variant).
- **Journalists relay researchers.** Voice counting treats a journalist who retells a listed expert's study as a second voice. Tell workers to write "X, relaying Y" in the point text, and lock relayed agreements with `status_locked` after the recount.
- **One author repeating a rule is one voice.** Counting "2+ publishers or 3+ items" promoted 26 rules that a single author repeated across a book and talks. Count voices (`rule_status: voices`), then recount with `rule_status.py --write` and grep the rule pages for prose that still names the old status.
- **Partial agreement.** Mark partial support `stance: nuances` when staging. If a legacy bundle lacks that distinction, add it on the next ingest or lock the page status with a `status_note`.
- **Debate-listed rules aren't contested by default.** Set `contested` only when a source argues against the rule itself. Debate writers report a recommended status. Check an ingest "conflict" before building a debate on it: an apparent disagreement can turn out to be agreement on a closer read.
- **Slug drift:** source pages written before the slug map keep links to merged slugs. Run `lint_wiki.py --fix-slug-map` before closing the merge pass. It skips protected pages.
- **Quotes with inner quote marks:** `check_wiki.py` finds the closing mark by the `— Speaker` that follows it, so quotes that contain quotation marks parse.

### Evals and rubrics

- **Calibrate every rubric.** A 0/1/2 scale without anchors gives different scores from different graders. Use 8 to 10 non-overlapping criteria, each with a concrete **Test** and cited 0/1/2 anchors (experts' own before/after examples for the low end, annotated examples for the high end), plus a calibration set. Have two cold graders score held-out items and synthetic items written to spread scores, compare with `rubric_agreement.py`, and turn each disagreement into an edge-case rule. Expect three runs to reach 83 to 100% exact agreement per criterion.
- **A rubric is a gate and a diagnosis, not a forecast.** Test it on the owner's real content too: in one trial, hook scores did not predict views but cut rhythm did.
- **Run evals cold.** Generate a draft skill, then have a fresh agent with only that skill answer each item. Grade pass, partial or fail against `must include` and `must not` points, run `verify_eval_quotes.py` on the answers and fix gaps. Use `generate_persona.py --check` to see whether the skill needs regenerating.
- **Include trap items:** a question with a missing premise, a request that breaks a hard rule, a claim the research doesn't support, and a premise that is wrong.
- **Fix the eval when the eval is wrong.** If a graded failure traces to an eval criterion that contradicts the sources, correct the criterion and say so in the run file.
- **A rebuilt wiki must score at least as well** as the one it replaces.

### Skills and search

- **Read at use time.** The skill loads `brain.md` and the concept index `wiki/index.md`. Search with qmd or grep for relevant pages. Open `wiki/sources-index.md` to locate a specific source.
- **`generate_persona.py --out` takes the skills parent folder.** Passing the skill folder itself writes a nested `<brain>/<brain>/` copy. Then run your sync step.
- **Sync scripts that mirror a whole skills folder** also copy other people's in-place edits. When only brain skills changed, copy those folders instead.
- **qmd:** on Windows, Node crashes (access violation) when loading `sqlite-vec`, so run it under Bun (`tools/install_qmd.ps1` installs qmd and rewrites the npm shims; re-run it after every upgrade, and register MCP as `bun <npm>\node_modules\@tobilu\qmd\dist\cli\qmd.js mcp`). On macOS/Linux, install with `npm install -g @tobilu/qmd` (on macOS, run `brew install sqlite` first). Index each persona brain as two collections, `<brain>-wiki` and `<brain>-raw`, each with a `qmd context`. Topic brains get `<brain>-wiki` only and share the `library` collection.
