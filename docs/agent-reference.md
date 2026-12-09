# Agent & CLI Reference

This guide holds the end-to-end command sequences, full tool catalog, and platform/shell notes for AI agents and power users operating **Agent Knowledge Core**.

For agent rules and delegation policy, read [`AGENTS.md`](../AGENTS.md) first. For stage-by-stage walkthroughs and lessons learned, see [`docs/build-pipeline.md`](build-pipeline.md).

---

## Workspace setup notes (for agents)

When setting up a new private workspace:

- Ask the owner whether they want a backup and where (such as another drive or an encrypted archive). Keep the workspace off public remotes and record the choice in the workspace's own notes. Skipping the backup is fine.
- Keep `raw/` and `library/<publisher>/raw/` immutable. Fix capture issues by re-crawling.
- Initialize edit protection once per brain (`wiki_edits.py --brain <brain> record --init`), start every agent pass with `wiki_edits.py --brain <brain> begin`, and end it with `build_wiki_index.py`.

### Registering wiki writes

The orchestrator gives each worker its own draft folder outside `wiki/`, such as `<brain>/ingest/drafts/<worker>/` or a folder in the system temp directory. Save each full page there and publish it from the draft.

Before reading a page you will redraft, capture its version and keep it with the draft:

```sh
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" version "<page>"
```

It prints the page's full version (a SHA-256 digest), or `none` if the page does not exist yet. Run it **before** reading the page. If the page changes in between, the draft is only marked out of date; capturing after reading could hide a newer edit. Pass the version as `--base` when you publish:

```sh
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" write "<page>" --from "<draft-folder>/<draft>.md" --base "<version>"
```

Use the same command for `wiki/hot.md` and `wiki/log.md`. It checks for owner edits just before replacing the page and registers the published version. With `--base`, it also refuses if the page changed since you read it, including writes by another worker. In that case, capture the version again, re-read the page and redraft. If the write is refused because the page is protected, keep the draft and file it with the same version:

```sh
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" propose "<page>" --from "<draft-folder>/<draft>.md" --base "<version>" --why "<reason>"
```

The proposal records the version the draft started from (`Drafted-from`) and the page version when it was filed (`Filed-against`). If the page changed while you were drafting, `propose` still files it and warns that it is stale. Redraft from the current page instead of leaving it for review. Without `--base`, the proposal is filed with an unknown base. Edits made while you drafted cannot be detected, so review shows it as `unverified` and the owner must find newer changes in the diff. `write` without `--base` keeps its owner-edit check. The index builder and wiki maintenance tools use the same guard. For an intentional deletion, use `mark-written <page> --deleted` after removing the page.

### Reviewing proposals

Proposals are decided by the owner between agent passes. Agents may list and review them, but only the owner approves or rejects.

```sh
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" review                      # every open proposal
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" review "<page-or-proposal>"
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" reject "<page-or-proposal>" --why "<reason>"
```

`review` prints each proposal's state, its versions and a diff from the current page to the proposed page. It exits with 1 when any proposal is stale, unverified or invalid. For each proposal that can be approved, it ends the header with the command that approves exactly what you just reviewed:

```text
Approve what you reviewed: /usr/bin/python3 -X utf8 -I /home/me/agent-knowledge-core/tools/wiki_edits.py --brain /home/me/my-brains/my-topic approve ingest/proposals/wiki/topics/example.md --page-version 3fa5c0d1e2b4 --proposal-version 9c41a7e0b2d8
```

Copy everything after `Approve what you reviewed:` and run it. Printed commands name the Python interpreter, the tool and the brain by absolute path, quoted for the shell, so they work from any folder. Proposal and plan paths in them are relative to the brain, and the tool looks for them there first. On Windows, a command whose interpreter path needs quotes starts with PowerShell's `&` call operator. The `approve` line has this form:

```sh
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" approve "<proposal>" --page-version "<page version>" --proposal-version "<proposal version>"
```

`approve` requires both versions. The page version is the wiki page you compared against, or `none` for a new page. The proposal version covers the whole proposal file, header and content. Approval is refused if either one changed after your review, for example if you or an agent edited the proposal or `build_wiki_index.py` refreshed an index proposal. Review it again and use the new command. Both versions are checked again just before the page is replaced. If the proposal changes after the page is published, it stays open as a new proposal.

| State | Meaning | `approve` |
|---|---|---|
| `ready` | The page still matches the version the draft started from | Applies the reviewed proposal |
| `unverified` | The draft's base is unknown: older proposals, or `propose` without `--base` | Applies the reviewed proposal; check the diff for newer page changes the draft would undo |
| `identical` | The page already has the proposed content | Closes it without writing |
| `stale` | The page changed since the draft started (or, for an unknown base, since filing) | Refused; reject it and ask for a redraft |
| `invalid` | The proposal file cannot be parsed | Refused; reject it |

Approval is also refused while an agent pass is open. An approved page keeps owner protection; `approve` prints the `accept` command that lets agents write it directly. This includes approved index proposals, so `build_wiki_index.py` can write the index again. To change a proposal before approving it, edit the proposal file, review it again and use the new command. `approve` and `reject` move the proposal to `ingest/proposals-closed/`, recording the decision, time, any reason and the text that was decided.

### Reviewing a group of proposals

To review several proposals together, save a review plan and approve it in one command:

```sh
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" plan                                  # every open proposal
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" plan "<page-or-proposal>" "<page-or-proposal>" ...
python -X utf8 -I tools/wiki_edits.py --brain "<brain>" approve-plan "<plan>" --plan-version "<plan version>"
```

`plan` writes a Markdown file to `ingest/review-plans/` (or `--out <file>`) and prints one line per proposal. The file opens with a summary table. Each proposal then has its own section: the target page and its version, the proposal version, why it was filed, its state, anything that blocks approval, notes, and the diff. A data block at the end lists the versions that `approve-plan` checks. Planning never changes the wiki or the queue.

A proposal blocks approval if it is `stale`, `invalid`, or one of two or more selected proposals for the same page. `unverified` and `identical` proposals are noted but not blocked. If nothing is blocked, `plan` prints the command that approves exactly that file:

```text
Approve this exact plan: /usr/bin/python3 -X utf8 -I /home/me/agent-knowledge-core/tools/wiki_edits.py --brain /home/me/my-brains/my-topic approve-plan ingest/review-plans/20261206-221652.md --plan-version 79c6b0c9efb9
```

Otherwise it prints a runnable `plan` command for the proposals without blockers (`To plan only the others:`). Reject the blocked ones or ask for redrafts, as for single proposals.

`approve-plan` checks the whole plan before it publishes anything. It is refused when:

- the plan file changed after it was created (any edit changes its version),
- the plan lists blocked proposals,
- an agent pass is open, or an earlier approval is unfinished.

It stops before publishing anything when:

- two proposals target the same page,
- any proposal changed, was closed or became stale, or
- any target page changed since the plan was made.

When the checks pass, it saves the approval journal and stages every page. It then checks every page and proposal again and replaces the pages. A disk error or change found before the first replacement publishes nothing. If a page changes in the moment between two replacements, it stops there: the pages already published are recorded, the rest stay open, and the output lists both. Each approved proposal gets its own record in `ingest/proposals-closed/`, naming the plan. Approved pages keep owner protection, as with `approve`.

For a full walkthrough with every proposal state, see the [proposal review example](proposal-review-example.md).

### Recovering an interrupted approval

Before `approve` or `approve-plan` publishes anything, it saves the approval in `ingest/approval-in-progress.json`. For each proposal, the journal holds the approved text, the page versions before and after, and the record it will write. It then publishes the pages, writes the decision records, removes the proposals from the open queue, and deletes the journal. If the process is killed, the machine loses power, or the disk fills or refuses a write partway through, the journal remains. `approve` then stops with a message naming `recover`.

While the journal exists, `review` and `status` show the interrupted approval first. `approve`, `approve-plan`, `reject` and `plan` are refused. `review` reports one of four outcomes for each proposal in the approval:

```text
Interrupted approval (started 2026-05-04T10:15:02): ingest/proposals/wiki/topics/example.md for wiki/topics/example.md
  Published: yes. wiki/topics/example.md has the approved text (version 3fa5c0d1e2b4).
  Finish it: /usr/bin/python3 -X utf8 -I /home/me/agent-knowledge-core/tools/wiki_edits.py --brain /home/me/my-brains/my-topic recover
```

| `Published:` | What happened | What `recover` does |
|---|---|---|
| `yes` | The page has the approved text | Writes the decision record and closes the proposal |
| `yes, as version …` and changed since | The approval published the page, then someone edited it | Same, keeping the newer page; the record notes the later edit |
| `no` | The approval stopped before publishing | Removes the journal; the proposal stays open |
| `unconfirmed` | The page changed before the approval recorded that it had published | Keeps the page and the proposal; saves the approval text as an `.interrupted.md` record |

To recover:

1. Fix the cause if there was one, such as freeing disk space.
2. Run `python -X utf8 -I tools/wiki_edits.py --brain "<brain>" review` to see what was published.
3. Run the printed `Finish it:` command (or `python -X utf8 -I tools/wiki_edits.py --brain "<brain>" recover`). It prints the outcome and the record it wrote.
4. If the outcome was `no` or `unconfirmed`, review the proposal again. Then approve it with the new command `review` prints, or reject it. For an interrupted plan, `recover` finishes the published proposals and keeps the rest open; plan those again.

Do not re-run the old approve command and do not restore the page by hand. `recover` never writes the wiki page, so nothing is published twice and a newer edit is never overwritten. Each step can be repeated; if `recover` is itself interrupted, run it again. The decision record always holds the approved text from the journal. If the proposal changed after it was approved, for example because `build_wiki_index.py` refreshed an index proposal, it stays open as a new proposal. The page keeps owner protection like any approved page, and rebuilds leave it unrecorded until you run `accept <page>`.

If `approval-in-progress.json` is damaged, every command that reads it stops and names the file. It still holds the approved text: compare it with the page, save the decision by hand in `ingest/proposals-closed/`, then delete the file.

Closing the pass runs `check_wiki.py` page checks on matching registered content pages. Warnings print and errors keep the pass open. The close lists undeclared changes and changes that differ from registered output as `left unrecorded`. They remain protected. The owner can acknowledge them with `wiki_edits.py --brain <brain> accept <page>`. For an older pass missing a snapshot of a protected page, have the owner accept that page by name before closing.

---

## Persona brain workflow

Create a private workspace and copy `template/`:

```powershell
# Windows (PowerShell)
mkdir ..\my-brains; Copy-Item -Recurse template ..\my-brains\my-course
```

```bash
# macOS / Linux (bash)
mkdir -p ../my-brains && cp -r template ../my-brains/my-course
```

Fill in `my-course/brain.md` (scope), `sources.yaml` and `crawl.yaml` (`site`, `cdp_port`, `profile`, products, Whisper prompt), then run with the venv active:

```sh
# 1. Start the brain's dedicated Chrome profile (reads crawl.yaml, stores profile under .secrets/), log in, then map
python -X utf8 -I tools/launch_chrome.py --brain ../my-brains/my-course
python -X utf8 -I tools/kajabi_map.py --brain ../my-brains/my-course

# 2. Crawl, transcribe and assemble raw/
python -X utf8 -I tools/kajabi_lesson_assets.py --brain ../my-brains/my-course --all
python -X utf8 -I tools/whisper_transcribe.py --brain ../my-brains/my-course --all-uncaptioned
python -X utf8 -I tools/build_raw.py --brain ../my-brains/my-course
python -X utf8 -I tools/build_raw.py --brain ../my-brains/my-course --verify

# 3. Initialize edit protection once, then begin each ingest or merge pass before dispatching workers (briefs/)
python -X utf8 -I tools/wiki_edits.py --brain ../my-brains/my-course record --init
python -X utf8 -I tools/wiki_edits.py --brain ../my-brains/my-course begin
# Write and register the source pages.
python -X utf8 -I tools/check_wiki.py --brain ../my-brains/my-course
# Update and register wiki/hot.md and wiki/log.md before closing the ingest pass.
python -X utf8 -I tools/build_wiki_index.py --brain ../my-brains/my-course
python -X utf8 -I tools/wiki_edits.py --brain ../my-brains/my-course begin
python -X utf8 -I tools/merge_staging.py --brain ../my-brains/my-course survey
# Resolve duplicate slugs in ingest/slug-map.yaml.
python -X utf8 -I tools/merge_staging.py --brain ../my-brains/my-course bundles
# Write and register the concept and rule pages (briefs/pages-brief.md).
python -X utf8 -I tools/check_wiki.py --brain ../my-brains/my-course
python -X utf8 -I tools/lint_wiki.py --brain ../my-brains/my-course
# Update and register wiki/hot.md and wiki/log.md before closing the merge pass.
python -X utf8 -I tools/build_wiki_index.py --brain ../my-brains/my-course

# 4. Generate a draft skill, run evals with a fresh agent, fix gaps, then regenerate if brain.md changed
python -X utf8 -I tools/generate_persona.py --brain ../my-brains/my-course --out ~/.claude/skills

# 5. Refresh reminders across all brains
python -X utf8 -I tools/refresh_due.py --workspace ../my-brains
```

---

## Topic brain workflow

Copy `template-topic/` into your private workspace:

```powershell
# Windows (PowerShell)
Copy-Item -Recurse template-topic ..\my-brains\my-topic
```

```bash
# macOS / Linux (bash)
cp -r template-topic ../my-brains/my-topic
```

Fill in `my-topic/brain.md` (`experts`, `expert_aliases`, `hosts`, `evidence_types`, extraction areas, scope and boundaries) and create `../my-brains/library/<publisher>/sources.yaml` for each publisher ([`docs/library.md`](library.md)), then run with the venv active:

```sh
# 1. Catalogue a publisher (metadata only), then cut and score triage inputs
python -X utf8 -I tools/library_yt.py --workspace ../my-brains catalogue example-publisher
python -X utf8 -I tools/triage_inputs.py --brain ../my-brains/my-topic example-publisher
#    give each file in my-topic/ingest/triage/input/ to a triage agent (docs/triage.md); rows land in ingest/triage/
python -X utf8 -I tools/triage_merge.py --brain ../my-brains/my-topic

# 2. Fetch the selected items; run the speaker pass on interviews and panels
python -X utf8 -I tools/library_yt.py --workspace ../my-brains fetch example-publisher --selection ../my-brains/my-topic/selection.yaml
python -X utf8 -I tools/diarize.py --workspace ../my-brains example-publisher yt-abc123
#    a naming agent follows tools/speaker_naming.md, then:
python -X utf8 -I tools/finalize_raw.py --workspace ../my-brains example-publisher yt-abc123

# 3. Initialize edit protection once, then begin the ingest pass before dispatching batches (briefs/topic-ingest-brief.md)
python -X utf8 -I tools/wiki_edits.py --brain ../my-brains/my-topic record --init
python -X utf8 -I tools/wiki_edits.py --brain ../my-brains/my-topic begin
# Write and register the source pages.
python -X utf8 -I tools/check_wiki.py --brain ../my-brains/my-topic
# Update and register wiki/hot.md and wiki/log.md before closing the ingest pass.
python -X utf8 -I tools/build_wiki_index.py --brain ../my-brains/my-topic

# 4. Merge: survey, resolve duplicate slugs in ingest/slug-map.yaml, bundle, then write pages and debates
python -X utf8 -I tools/wiki_edits.py --brain ../my-brains/my-topic begin
python -X utf8 -I tools/merge_topic.py --brain ../my-brains/my-topic survey
python -X utf8 -I tools/merge_topic.py --brain ../my-brains/my-topic bundles
#    fill in briefs/topic-pages-brief.md and briefs/debates-brief.md; dispatch writers by page group

# 5. Audit rules, check citations, lint and index
python -X utf8 -I tools/rule_status.py --brain ../my-brains/my-topic --write
python -X utf8 -I tools/check_wiki.py --brain ../my-brains/my-topic
python -X utf8 -I tools/lint_wiki.py --brain ../my-brains/my-topic --fix-slug-map
# Update and register wiki/hot.md and wiki/log.md before closing the merge pass.
python -X utf8 -I tools/build_wiki_index.py --brain ../my-brains/my-topic

# 6. Generate a draft skill, run cold evals with a fresh agent, check quotes, fix gaps, then regenerate
python -X utf8 -I tools/generate_persona.py --brain ../my-brains/my-topic --out ~/.claude/skills
python -X utf8 -I tools/verify_eval_quotes.py --brain ../my-brains/my-topic answers.md
```

### Books and text-only sources

Skip the speaker pass for single-author books and articles (`speaker_method: single`). Capture PDFs with `book_to_raw.py` (which also updates `catalogue.tsv` and `crawl-log.md`) and web chapters with `web_to_raw.py fetch`:

```sh
python -X utf8 -I tools/book_to_raw.py --workspace ../my-brains example-author book.pdf --slug example-book --title "Example Book" --author "Example Author" --published 1920 --pages 1-12,40-55
python -X utf8 -I tools/web_to_raw.py --workspace ../my-brains fetch example-author --urls https://example.com/chapter-1 --from-heading "Chapter 1" --to-heading "Chapter 2"
```

See [`examples/README.md`](../examples/README.md) for a complete text-only topic brain.

---

### Reference topic brains

Use `kind: topic` and `evidence_model: reference` in `brain.md`. Keep `experts` only if you want to count expert consensus. Update the task loop and `skill` text to describe how the brain uses documents and cites editions. Use [document capture](documents.md) for local files.

Register editions in `library/<publisher>/sources.yaml` or in the brain's `sources.yaml` for brain-local `raw/`. Match `id` to the capture's `source_id`. A library catalogue row can also point to a source through its `source` column. Use `authority: official` for the issuing body and `authority: primary` for another firsthand source you accept as authoritative. The existing `brain.md` `official` list also recognizes named issuing bodies, and raw marked `evidence: official` counts as official.

```yaml
sources:
  - id: doc-handbook-v1
    authority: official
    version: "1.0"
    published: 2024-03-01
  - id: doc-handbook-v2
    authority: official
    version: "2.0"
    published: 2026-03-01
    supersedes: doc-handbook-v1
```

`supersedes` can be a source ID in the same file, a `publisher/source-id` for a library entry, or an ISO date (YYYY-MM-DD) matching exactly one `published` entry in the same file. Use an ID when editions share a date. A later date or higher version alone does not retire an edition. Before moving citations to a new edition's capture, run `compare_captures.py` (see [move citations to a newer capture](documents.md#move-citations-to-a-newer-capture)). Use `stance: opposes` on dissenting rule evidence in staging, or add it after the citation on a rule quote when there is no bundle.

## Tools catalog

### Map and crawl (persona brains)

| Tool | Does |
|---|---|
| `launch_chrome.py` | Launch a brain's dedicated Chrome/Chromium profile (`--brain <brain> [--chrome <exe>]`), reading `site`, `cdp_port` and `profile` from `crawl.yaml` and keeping profiles under `<workspace>/.secrets/` |
| `kajabi_map.py`, `kajabi_lesson_assets.py`, `cdp_*.py` | Map a Kajabi site; fetch lesson page text and attachments through the logged-in browser (CDP) |
| `skool_*.py` | Map, crawl, verify and batch a Skool community through the logged-in browser (settings in `crawl.yaml`) |
| `wistia_to_raw.py`, `yt_to_raw.py`, `mux_captions.py` | Video-host captions → timestamped transcript |
| `whisper_transcribe.py`, `whisper_lines.py` | Local Whisper (`faster-whisper`) for videos without captions; `--anti-loop` against repetition loops |
| `build_raw.py`, `attachment_to_raw.py` | Assemble one raw file per lesson (transcript + page text) and per PDF; `--verify` checks counts and words per minute |

### Library (topic brains)

| Tool | Does |
|---|---|
| `library_yt.py` | Catalogue YouTube channels and feeds; fetch captions or audio into raw or staging |
| `web_to_raw.py` | Catalogue and capture blogs, docs and transcript pages (`--browser` for JS-built pages; `--from-heading` / `--to-heading` select sections before capture on paragraph pages) |
| `book_to_raw.py` | User-supplied book or paper PDF → one raw file, one block per page (`--published` accepts `YYYY`, `YYYY-MM` or `YYYY-MM-DD`; `--pages 1-12,40-55` keeps original PDF page numbers); updates `catalogue.tsv` and appends to `crawl-log.md` |
| `doc_to_raw.py` | Capture local PDF, DOCX, PPTX, XLSX, TXT, Markdown or HTML with the local parser or a configured model command. See [document capture](documents.md) |
| `diarize.py`, `finalize_raw.py`, `speaker_naming.md` | Speaker pass: cluster voices, name them (the naming agent's brief), write raw with speakers |
| `example_frames.py`, `check_examples.py`, `link_examples.py` | Measure demonstration videos (cuts, frames); check that example pages cite only their own video; link examples from concept pages |
| `library_raw.py` | Shared helpers: paths, slugs, catalogue read and write, raw writing |

### Triage, ingest and merge

| Tool | Does |
|---|---|
| `triage_inputs.py`, `triage_merge.py`, `selection_override.py` | Cut catalogues into triage inputs; merge scores into `selection.yaml`; hand overrides |
| `check_wiki.py` | Check `brain.md`, wiki pages and staging for corrupt text, invalid locators, misquotes, speaker attribution and uncited claims in key sections. `--incremental` re-checks only files whose inputs changed; `--explain` says why each was re-checked |
| `wave_report.py` | Check a finished wave (`--batches`, `--wave`). Match assignments to staging and pages, run `check_wiki.py` on both, and check protected pages |
| `requote.py` | Re-anchor quotes (timestamps, `¶N` paragraph and `p. N` page locators) after a raw file is re-crawled |
| `compare_captures.py` | Compare an older document capture with a newer one: what changed, and which citations are safe to move or need review. Changes no files. See [move citations to a newer capture](documents.md#move-citations-to-a-newer-capture) |
| `merge_staging.py` (persona), `merge_topic.py` (topic) | Pool ingest staging by concept → per-concept bundles. Every concept slug (after `slug-map.yaml`) must be a plain file name: letters, digits, `-`, `_`, `.`, starting with a letter or digit, and no two may differ only in letter case (one file on Windows and macOS; map true duplicates to one slug to pool them). Otherwise `bundles` lists the bad slugs and where they came from and writes nothing (`survey` warns) |
| `rule_status.py` | Recount rule status using expert evidence or current authoritative documents |
| `skool_ingest_batches.py` | Cut a Skool brain into ingest batches (`--only-new` for refreshes) |

### Check, evaluate and generate

| Tool | Does |
|---|---|
| `lint_wiki.py`, `build_wiki_index.py` | Broken links, orphans, rule status, slug drift (`--fix-slug-map`), human edit and proposal warnings, errors for changed captures; rebuild `wiki/index.md` (concepts, plus `notes/` under **Your notes**) and `wiki/sources-index.md` (sources), and record the wiki baseline |
| `obsidian_setup.py` | Configure a brain folder in place as its own Obsidian vault (`.obsidian/` settings, `notes/`, topic-brain `library` link, `.gitignore`; `--workspace <ws> --all [--gitignore-hub] [--reset]` also writes `.cores-hub/`) |
| `wiki_edits.py` | Detect and protect human edits in `wiki/` (`record --init`, `begin`, `status`, `version`, `write`, `mark-written`, `record`, `propose`, `proposals`, `accept`) and let the owner decide proposals (`review`, `approve`, `reject`, `plan` and `approve-plan` for several at once, and `recover` for an interrupted approval) |
| `raw_guard.py` | Record capture hashes and check for edited, deleted or unrecorded captures. Workspace checks cover the library and each brain |
| `library_audit.py` | Read-only workspace audit: each publisher's catalogue against its raw captures, sources and capture hashes, plus every brain's `selection.yaml`, library citations and source-page items. Keeps confirmed problems (`integrity`, `warning`, `pending`) apart from open questions (`uncertain` ownership of a missing capture, files it could not check), and shows each affected item's data, captures and evidence in one place, as text or `--json`. Brains sharing the library see each problem once, marked with every affected brain, item and citation; `--brain` / `--publisher` only select from the full report. Files that change while it runs are listed as "changed during the audit", and no confirmed loss, owner or problem rests on them. A "what needs attention" repair checklist (text and JSON) lists confirmed problems first with the brains they reach, then shared, ordered steps (one capture per source, one edit pass per brain) with what each waits for, as commands for these tools; where an outcome decides the next steps it stops at a checkpoint instead of guessing. The audit never runs them; `tests/walkthrough_library_audit.py` follows a checklist to a clean workspace. Damaged files never stop it. Exits `1` on confirmed integrity problems (`--strict`: warnings too), otherwise `2` if a question is open or on usage errors. Never repairs; `tests/verify_library_audit.py` checks it end to end |
| `content_hashes.py` | Shared SHA-256 hash-manifest and file-lock helpers used by `wiki_edits.py` and `raw_guard.py` |
| `verify_eval_quotes.py`, `rubric_agreement.py` | Fail on reported eval quote problems, or compare two graders' rubric scores |
| `generate_persona.py` | `brain.md` → subject-neutral skill (`SKILL.md` + agent metadata), persona or topic version; reads optional `skill.guidance` and `skill.boundaries` from `brain.md`, prints `consider skill.guidance:` hints when none are set, links `wiki/examples/` when present (`--relative-to <dir>` writes portable relative paths; `--check` reports drift without writing) |
| `refresh_due.py` | Report which brains, sources or tool pages are due for a refresh (per-brain on/off switch, per-source cadence) |
| `token_report.py` | Measure token usage and input-equivalent cost across Claude Code transcripts, Codex sessions and optional T3 Code DB (`--workspace`, `--since`, `--ctx-warn`, `--json`) |
| `install_qmd.ps1` | Install qmd and run it under Bun on Windows (macOS/Linux: `npm install -g @tobilu/qmd`) |

`requirements.txt` installs `requirements-core.txt` by default; optional heavy groups (Whisper, torch/diarization, OpenCV/frames) are commented inside `requirements.txt`. External programs `yt-dlp` and `ffmpeg` must be on `PATH`.

### Refresh results

- `library_yt.py catalogue` retains the existing source, kind and URL of known videos while refreshing title, publication date, duration, views and description. Use `library_yt.py add --source <source>` to deliberately assign a video to a different source.
- `web_to_raw.py fetch --catalogue` advances `last_crawled` after an error-free run over the full catalogue, and only for sources with at least one page fetched. `--urls`, `--items`, `--match`, and a truncating `--limit` leave freshness dates unchanged. Fetch exits `1` if any selected item fails and `0` on success, including successful subset and cache-only runs.
- `skool_feed_index.py` exits `0` after a complete scan and `3` after a page-cap, rate-limit or request-budget stop. `skool_bulk.py` retries rate limits after a cooldown, up to eight retries. Bulk exits `0` when all phases finish, `1` on failure or exhausted rate-limit retries, `2` when login is needed, and `3` with `INCOMPLETE` after a page-cap or budget stop.
- `raw_guard.py check` exits `0` for clean captures, `1` for changed, deleted or unrecorded captures, and `2` on usage or read errors. Retrying library YouTube or web fetch records a missing hash for an existing capture without rewriting it. Use `raw_guard.py record` to adopt other reviewed files without hashes in a workspace with an existing manifest, or `record --init` for first-time adoption.

---

## Platform & shell notes

- **Python flags:** Run tools with `-X utf8 -I` (UTF-8 I/O and isolated mode) on Windows, macOS and Linux. The tools add their own folder to the import path.
- **`python` vs `python3`:** Use `python3` only to create the venv on macOS and Linux. On Windows, never use the `python3` Microsoft Store alias (it hangs in agent shells), and never pipe a script into a bare `python -`.
- **Chrome:** Use `python -X utf8 -I tools/launch_chrome.py --brain <brain> [--chrome <executable>]` on every OS to open the brain's dedicated system Chrome/Chromium profile with remote debugging. `web_to_raw.py fetch --browser` tries system Chrome first and falls back to Playwright's bundled Chromium (from `python -m playwright install chromium`).
- **Selected-item YouTube sources (`type: youtube-selected`):** Use `refresh: manual` for hand-curated video lists; `library_yt.py add` records `last_crawled` when all requested videos succeed.
- **qmd:** On Windows, Node crashes loading `sqlite-vec`, so run `tools/install_qmd.ps1` to run qmd under Bun. On macOS and Linux, install with `npm install -g @tobilu/qmd`; on macOS, run `brew install sqlite` first (per [tobi/qmd](https://github.com/tobi/qmd)).
- **Whisper:** Uses CUDA when available, otherwise CPU (no Apple GPU backend). On Windows, the NVIDIA cuBLAS/cuDNN wheels' DLL folders are registered automatically.
- **External tools:** `yt-dlp` and `ffmpeg` must be installed and on `PATH` for video/audio fetching and transcription.
- **CI:** The test suite runs automatically on Windows, macOS and Linux. More details are in the lessons-learned section of [`docs/build-pipeline.md`](build-pipeline.md).
