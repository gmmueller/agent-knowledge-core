# Capture local documents

`doc_to_raw.py` captures local files with built-in or workspace adapters. Give it file paths or folders. It walks folders recursively.

```sh
python -m pip install -r requirements-docs.txt
python -X utf8 -I tools/doc_to_raw.py --workspace ../my-brains standards handbook.pdf --slug handbook-v2 --published 2026-03-01
python -X utf8 -I tools/doc_to_raw.py --workspace ../my-brains standards ./reference-files
```

Captures go in `library/<publisher>/raw/doc/`. Each one records `source_sha256` for the input bytes and `parser` for the backend and library or model. The tool registers the raw hash and updates the publisher's catalogue and crawl log. It never edits a capture, and repeat runs reuse one where they can (see [When a capture is reused](#when-a-capture-is-reused)). Use a distinct `--slug` for each edition, such as `handbook-v2`, which gives it the source ID `doc-handbook-v2`. Without a slug, the ID includes a short input hash. The source ID stays the same when you change backends for the same document.

| Format | Citation locator |
|---|---|
| PDF | `p. 3` for the third PDF page |
| PPTX | `slide 2` |
| XLSX | `Sheet1!A1` or `'Budget Q1'!A1` for a cell. Model commands can also emit `sheet 1 row 2` for a row |
| DOCX | `¶2` or `¶ 2` for a paragraph, or `p. 3` for a model reading on the third rendered page |
| TXT, Markdown, HTML, and other text | `¶2` or `¶ 2` |

Cite the actual raw path with the locator, for example `([[library/standards/raw/doc/<capture>]] @ p. 3)`. To quote a reference document without a named author, use `> "Quoted words." — ([[library/standards/raw/doc/<capture>]] @ p. 3)`.

### Word documents

The local DOCX reader captures the main document text in reading order. Each nonblank paragraph gets its own `¶N`, including each paragraph in a table cell. The reader handles the following:

- **Tables** read row by row. A merged cell is captured once, at its top-left position. Cells with the same text stay separate paragraphs.
- **Nested tables** read in place, between the paragraphs around them.
- **Content controls and custom XML** are read whether they wrap paragraphs, whole tables, rows, cells, or text within a paragraph. A control that still shows its placeholder prompt, such as "Click or tap here to enter text.", adds nothing.
- **Tracked changes** read as if all were accepted. Insertions and moved-to text are kept. Deletions, moved-from text, deleted table rows, and deleted cells are left out. A deleted paragraph mark joins its paragraph to the next one, unless a table comes next.
- **Hyperlinks and fields:** the reader captures hyperlink text and the displayed result of a field such as a cross-reference.

The reader doesn't capture the following yet:

- Headers, footers, footnotes, endnotes, and comments.
- Text boxes, equations, and characters inserted as symbols. When the Office model pass runs, it reads text boxes.
- Automatic list numbers and bullets. The reader captures the item text without its number.
- Text inside smart tags, right-to-left direction wrappers, and simple fields (`w:fldSimple`), such as a page count.

Hidden text is captured even though Word doesn't display it.

The current parser is `local:python-docx:3`. `local:python-docx` repeated merged cells and skipped content controls and tracked insertions. `local:python-docx:2` read each table cell once but still skipped content controls outside tables and tracked insertions. Captures from those parsers stay in place, and a new run reuses one when it still matches (see the next section).

### When a capture is reused

The tool never edits or deletes a capture. Each time it captures a file, it either reuses one existing capture or writes one new capture:

1. **Same input, same parser.** If a capture exists for the same input bytes and parser configuration, the tool reuses it without reading the file again. If someone edited that capture, the tool stops with `existing capture has no matching recorded hash`, because a new capture would take the same name. Restore the file, for example from version control, and run the capture again.
2. **Same input, earlier DOCX parser.** If the current parser has no capture yet, the tool reads the file and compares the result with each earlier DOCX parser's capture of the same input bytes, newest first. It reuses an earlier capture only if all of the following are true:
   - Its recorded hash matches, so it hasn't been edited. A Windows checkout that changes line endings doesn't count as an edit.
   - Every locator and its text match the new reading exactly. Changed text at the same locator doesn't match, and neither does the same text at different locators.
   - The new reading came from the local reader alone. A reading that includes an Office model pass gets its own capture.

   The tool then prints `already captured <path> (same text and locators as local:python-docx:2)`.
3. **Anything else gets a new capture** beside the earlier ones. This covers new input bytes, including a resave that changes only the document properties. It also covers changed text or locators, and an earlier capture that was edited or has no recorded hash. In the last two cases the tool warns, leaves the file as it is, and `raw_guard.py check` still reports it.

Earlier captures stay in place, so citations to them keep resolving at their own locators. A reused capture keeps its own frontmatter, including `parser` and `captured`. Once a capture is finished, a repeat run creates no files and adds nothing to the catalogue or crawl log. With `--slug`, every edition shares one catalogue entry. Without a slug, each input's source ID includes its hash, so each edition gets its own entry, listed once. Only DOCX has earlier parsers to compare against, so other formats reuse a capture only in case 1.

### Runs at the same time and runs that stop partway

Several runs can capture the same file at once, for example from two terminals or a scheduled refresh. Only one run writes each capture. It holds a lock on the capture from the write until the capture's hash, catalogue entry, and crawl log line are recorded. Another run that needs the same capture waits for the lock, then reuses the finished capture. Each capture gets one catalogue entry and one crawl log line.

If a run stops partway, for example because it was killed or the machine lost power, run the capture again:

- **Stopped before the capture was written:** the rerun writes it. It also removes the hidden staging file (`.<capture>.<random>.tmp`) that the stopped run left in the folder.
- **Stopped after writing the capture, before recording its hash:** the rerun reads the document again. If the capture is exactly what the rerun would write, apart from its `captured` date, the rerun records its hash and adds the catalogue entry and crawl log line. Otherwise the rerun stops with `existing capture has no recorded hash and differs from this reading` and leaves the file as it is. Move that file out of `raw/` and capture again.
- **Stopped after recording the hash:** the rerun adds the catalogue entry or crawl log line if either is missing.

A rerun never changes the capture itself or any earlier capture.

If someone deletes a recorded capture, the tool writes it again only if the new capture matches the recorded hash. That means the same input, captured with the same date. Otherwise the tool stops with `recorded capture is missing`. Restore the file, for example from version control.

## Choose a backend

The default `--backend local` tries workspace adapters in folder-name order, then the built-in adapters for PDF, DOCX, PPTX, XLSX, TXT, Markdown, and HTML. The first adapter that matches the lower-case file suffix and any content check handles the file. Built-in adapters extract text, spreadsheet cells, and values from supported PowerPoint charts. Chart dates read as `YYYY-MM-DD`, and multi-level categories join with ` / `, as in `2025 / Q1: 10.0`. A chart that python-pptx can't read is skipped, and the rest of the deck is still captured. For PDF pages with no text layer, the PDF adapter tries OCR if Tesseract is on PATH.

With `OPENAI_API_KEY` set, the built-in PDF adapter sends pages with fewer than 20 extracted characters to OpenAI. If PyMuPDF is installed, it also sends pages where one image covers at least 60% of the page. Without PyMuPDF, the capture is saved as partial, so a later capture with PyMuPDF installed checks those pages. Each request contains up to 50 pages and 32 mebibytes of PDF data. The slices omit annotations and navigation links. The adapter splits and retries failed slices. It keeps the extracted text for pages above the size limit and pages that still fail after two attempts on their own. A later capture can retry failed pages.

The adapter flushes a `progress:` line to stderr after each successful slice or final page failure, with a running count of pages processed.

Set `OPENAI_PDF_MODEL` to override `gpt-6.1-terra`. Set `OPENAI_BASE_URL` to change the API base URL. The adapter checks model availability before the first model request. If the key or model is unavailable, the adapter warns and uses the extracted text.

The adapter caches successful readings, including blank pages, in `<workspace>/.secrets/pdf-page-readings/`. Captures reuse cached readings for unchanged pages across editions. A nonblank model reading becomes the page's capture text and carries a `(model reading)` label. You can cite the page by number. Quote checks skip the model text.

With the same key, model, and page cache, the built-in Office adapters capture text that the local readers may miss. A DOCX with a text box or an inline or floating picture of at least 12 square inches gets rendered to PDF. The adapter sends all rendered pages because DOCX paragraph locations do not reliably map to pages. For PPTX, the adapter sends only slides with a picture that takes up at least 60% of the slide area, or slides with a picture and fewer than 20 extracted characters. A picture set as the slide background counts as covering the whole slide. Native charts alone do not trigger the model pass. The export includes hidden slides to preserve the original slide numbers.

The Office adapters keep the code text and chart values first and append `(model reading)` blocks. DOCX uses `p. N` for rendered PDF pages while keeping the numbered paragraph locators. PPTX uses the same `slide N` locator for the code text and its supplemental reading. Quote checks use the code text.

Install the `soffice` executable on PATH to enable conversion. It runs headless with a temporary profile and a 60-second timeout. Linux uses `bwrap` or `unshare` for a separate network namespace. macOS uses `sandbox-exec` when available to deny network access. On Windows or any host without a supported network sandbox, the adapter keeps the original code-only capture. A missing key, converter, or sandbox produces a warning.

If no adapter matches, the tool reads UTF-8 text, accepts a UTF-8 byte order mark, and splits paragraphs as it does for TXT. It refuses files with NUL bytes or invalid UTF-8, reports each refusal on stderr, and continues the scan. The tool exits with code 3 if it refused any file and code 2 on other errors.

Use `--backend model` to run a configured parser for every input. Configure the command in the private workspace's `workspace.yaml`. This flag gives that command precedence for every file.

```yaml
doc_parser:
  command: ["python", "/path/to/your_document_parser.py"]
  model: example
```

## Add a workspace adapter

Create `<workspace>/capture-adapters/<name>/adapter.yaml` for each adapter. The folder name identifies the adapter.

```yaml
kind: command
version: 1
extensions: [".dat"]
content_check: "^fruit"
command: ["python", "/path/to/parse_fruit.py"]
model: fruit-parser
```

Use `kind: command`, a string or integer `version`, an `extensions` list of dot-prefixed suffixes, and a `command` argument list. The optional `content_check` is a regular expression searched in the first 65,536 bytes, decoded as UTF-8 with replacement for invalid bytes. The optional `model` labels the parser and defaults to the folder name.

The tool appends the absolute input path to the argument list and runs the command without a shell. Write UTF-8 JSON to stdout with a non-empty `blocks` array of `{at, text}` objects in document order. Use the locators in the table and `¶N` for other extensions. For PDF or PPTX, preserve the original page or slide numbers.

```json
{
  "blocks": [{"at": "¶1", "text": "pear count: 2"}],
  "items": [{"label": "pear count", "at": "¶1"}],
  "warnings": ["Some rows are empty."]
}
```

Workspace commands can return `items` and `warnings`. Each item pairs a label with the locator of a returned block. Items and their count, `item_count`, go in the capture frontmatter, and warnings print to stderr. Workspace adapters and the text fallback also record `adapter` and `adapter_version`. Update `version` when the command's behavior changes so the tool writes a new capture.

## Add an agent adapter

Create `<workspace>/capture-adapters/recipe/` with `adapter.yaml` and `instructions.md`. For example, a `.recipe` file might start with `recipe` and list each ingredient on its own line.

```yaml
kind: agent
version: 1
provider: openai
model: your-model-id
extensions: [".recipe"]
content_check: '(?m)^recipe$'
count_check: '\bingredient:'
```

Use a string or integer `version` and list the suffixes in `extensions`. Set `provider` to `openai` and replace `your-model-id` with the model to call. The optional `content_check` works as it does for command adapters.

In `instructions.md`, describe the format, what to copy, and how to assign locators.

```text
Copy each ingredient line verbatim into its own block, in file order.
Use ¶1 for the first ingredient, ¶2 for the second, and so on.
Return one item per ingredient. Use the ingredient name as its label
and the matching block locator as its at field.
```

Set `OPENAI_API_KEY` in the environment that runs the capture. On a cache miss, the adapter sends the file to the provider as text or as a binary attachment. With no key, the tool warns once per file and continues through the adapter order. Set `OPENAI_BASE_URL` to use a different API base URL.

The capture path acts as the cache. Capture runs reuse the recorded file when the source bytes and adapter key match. The key includes the adapter name, kind, version, provider, API base URL, model, instructions hash, and `count_check` pattern, plus the key of the code adapter used for the checks below.

The capture records `adapter`, `adapter_version`, `items`, and `item_count` in frontmatter and uses `model:<provider>:<model>` as the parser. Each block carries a `(model reading)` label. The tool compares the block text with text from the next matching code adapter, ignoring case and collapsing whitespace. If the text fails to match, the tool warns, labels the block `(model reading, untraced)`, and lists its locator under `untraced` in frontmatter. A page, slide, cell or row locator must match the extracted text at that same locator. A `¶` locator can match anywhere in the file.

Each block also has a `reading` field, which is a string or null. Use it when the instructions ask the model to explain a block in plain words, such as a condition written in code. The capture writes a nonblank reading right after its block, under the same locator, labeled `(model reading, untraced)`. The block text stays as returned and goes through the trace check. The reading is not traced.

When a provider reports usage, the capture records it in `model_usage` in frontmatter. Each `<provider>:<model>` entry totals `calls`, `input_tokens`, `cached_input_tokens`, and `output_tokens`. Cached input tokens are part of the input token total. The totals cover only calls made to write that capture, including retries that report usage. A reused capture keeps the usage of the run that wrote it.

When an XLSX file goes to the provider as an attachment, the model sees only the first 1,000 rows of each sheet. If any sheet has more rows, the tool warns.

The optional `count_check` counts regular expression matches in the extracted text, with its line breaks kept. Use `(?m)^` to match at the start of each line. It warns if the count differs from the number of returned items. If the tool cannot extract text, it warns and skips both checks. The tool keeps all blocks when either check warns. Quote checks skip text labeled `(model reading)` or `(model reading, untraced)`.

## Move citations to a newer capture

When a document gets a new edition, or a newer parser reads it differently, compare the two captures before you change any citations:

```sh
python -X utf8 -I tools/compare_captures.py --workspace ../my-brains library/policies/raw/doc/<older> library/policies/raw/doc/<newer>
```

The command changes no files. It prints what changed between the captures, then checks every citation of the older capture in `brain.md` and the wiki pages of each brain in the workspace. Add `--brain <folder>`, once per brain, to check only those brains. Add `--json` for the same report as JSON. The command exits with 0 when every citation is safe to move, 1 when any needs review, and 2 on errors, such as a capture whose recorded hash doesn't match.

A citation is **safe to move** only when all of the following are true:

- It passes `check_wiki.py` against the older capture.
- Its quoted text appears in exactly one paragraph of the older capture and exactly one paragraph of the newer capture. A citation without a quote needs its whole cited paragraph, unchanged, exactly once in each capture.
- That newer paragraph is the cited paragraph, unchanged, at the same or a renumbered locator.
- The paragraphs on each side of it read the same in both captures.
- The suggested citation passes `check_wiki.py` against the newer capture.

These rules are strict because `check_wiki.py` only checks that the quoted words appear in the cited paragraph. It would accept any of these moves, and each can change what a citation means:

- **A repeated quote.** A quote that now appears once can still have appeared in several older paragraphs, such as equal table cells. The single newer match can be the other row's cell.
- **A quote in a different paragraph.** The quote can now appear only in a different paragraph than the one cited.
- **A kept quote in reworded wording.** The quote can survive while the wording around it changes its meaning. For example, "Staff may work remotely on Fridays" becomes "Staff may no longer work remotely on Fridays".
- **Changed surroundings.** A cited paragraph can stay the same while a table row's label, the heading above it, or an exception right after it changes. A paragraph moved into another section reads in new surroundings too.

Every other citation needs review. The report gives the reason and shows both passages: the cited paragraph with the paragraphs on each side in the older capture (`older`), and the same view in the newer capture. The view is marked `newer` for what became of the cited paragraph, and `match` for a newer paragraph that holds the cited text. `>` marks the cited paragraph, which the report never shortens. For reworded paragraphs, a `changed:` line lists the changed words.

| Reason | Meaning |
|---|---|
| repeated text | The cited text appears in more than one paragraph of either capture. The report lists every locator and shows up to five newer matches. |
| removed | The cited text isn't in the newer capture, and the paragraph has no reworded counterpart. |
| wording changed | The cited paragraph was reworded and no longer holds the cited text. |
| reworded context | The quote is still in the cited paragraph, but the words around it changed. |
| found elsewhere | The cited text appears once in the newer capture, in a different paragraph than the cited one. |
| moved | The cited paragraph is unchanged but now sits somewhere else. |
| nearby text changed | The cited paragraph is unchanged, but the paragraph before or after it changed. |
| already fails | The citation fails `check_wiki.py` against the older capture. |
| no text | The cited block holds only a model reading, such as a DOCX `p. N` page. Compare the rendered pages by hand. |

A move counts only for text that appears once in each capture, so the comparison never guesses where a repeated cell went.

### Example

In this example, the 2025 and 2026 editions of a travel policy are captured with `--slug travel-policy-2025` and `--slug travel-policy-2026`, and a reference brain cites the 2025 capture in 20 places. To build the same workspace, run `python -X utf8 tests/test_compare_captures.py --example <empty-folder>`.

The 2026 edition makes these changes:

- Moves the lost-card rule to the cards section.
- Changes the flight lead time and the claims deadline.
- Deletes the rule that let managers approve their own expenses.
- Extends the receipts sentence.
- Adds a hotel booking sentence.
- Changes the meals row of the approval table from "Yes" to "No" and adds a taxis row.
- Reverses the Fridays rule while keeping its words.

The excerpts below come from the report. `...` marks skipped lines.

```text
Older capture: library/policies/raw/doc/<2025 capture>
  source doc-travel-policy-2025, parser local:python-docx:3, 29 blocks
Newer capture: library/policies/raw/doc/<2026 capture>
  source doc-travel-policy-2026, parser local:python-docx:3, 32 blocks

What changed
  unchanged   4 blocks at the same locator
  renumbered  18 blocks with the same text: ¶10→¶9, ¶11→¶10, ¶12→¶11, ¶13→¶12, ¶14→¶13, ¶15→¶14, ¶16→¶15, ¶17→¶16, and 10 more
  moved       ¶4 → ¶25  Report a lost or stolen corporate card to the finance desk within 24 hours.
  reworded    ¶3 → ¶3  Book flights at least 14 days before departure.
              now: Book flights at least 21 days before departure.
  reworded    ¶7 → ¶7  Submit expense claims within 30 days of the trip.
              now: Submit expense claims within 60 days of the trip.
  reworded    ¶8 → ¶8  Attach an itemised receipt for every expense over $25.
              now: Attach an itemised receipt for every expense over $25, or a signed missing-receipt form.
  reworded    ¶29 → ¶32  Staff may work remotely on Fridays after a trip.
              now: Staff may no longer work remotely on Fridays after a trip.
  removed     ¶9  Managers may approve their own expenses up to $200.
  removed     ¶18  Yes
  added       ¶4  Book hotels at least 14 days before arrival.
  added       ¶17  No
  added       ¶21  Taxis
  added       ¶22  Line manager
  added       ¶23  Yes

Citations of the older capture: 20 in 4 pages. 3 safe to move, 17 need review.
Needs review: 4 wording changed, 3 moved, 3 repeated text, 2 nearby text changed, 2 removed, 2 reworded context, 1 found elsewhere.
Safe means the cited text appears once in each capture, and the cited paragraph and the paragraphs on each side of it read the same in both.
...
  line 18   NEEDS REVIEW   ¶18  repeated text  claim without a quote
            the cited paragraph's text appears in 3 paragraphs of the older capture (¶15, ¶18, ¶21) and 3 of the newer capture (¶14, ¶20, ¶23), so which one is meant is ambiguous. Choose by hand
            older   ¶17   Line manager
                  > ¶18   Yes
                    ¶19   Flights
            match   ¶13   Line manager
                  > ¶14   Yes
                    ¶15   Meals
            match   ¶19   Finance
                  > ¶20   Yes
                    ¶21   Taxis
            match   ¶22   Line manager
                  > ¶23   Yes
                    ¶24   3. Cards and security
...
  line 25   NEEDS REVIEW   ¶8  reworded context  "Attach an itemised receipt for every expense over $25"
            the quoted text is still at ¶8, but the paragraph around it was reworded, which can change what the quote means
            changed: "$25." → "$25, or a signed missing-receipt form."
            older   ¶7    Submit expense claims within 30 days of the trip.
                  > ¶8    Attach an itemised receipt for every expense over $25.
                    ¶9    Managers may approve their own expenses up to $200.
            newer   ¶7    Submit expense claims within 60 days of the trip.
                  > ¶8    Attach an itemised receipt for every expense over $25, or a signed missing-receipt form.
                    ¶9    Expense
...
travel-rules/wiki/topics/working-while-travelling.md  (its sources list the older capture)
  line 9    safe to move   ¶27 → ¶30 (renumbered)  claim without a quote
            use: ([[library/policies/raw/doc/<2026 capture>|travel policy]] @ ¶30)
  line 10   NEEDS REVIEW   ¶28  nearby text changed  claim without a quote
            the paragraph is unchanged, but the paragraph after it changed, which can change its meaning
            older   ¶27   Store work files only on company systems.
                  > ¶28   Contact the IT desk if a device is lost.
                    ¶29   Staff may work remotely on Fridays after a trip.
            newer   ¶30   Store work files only on company systems.
                  > ¶31   Contact the IT desk if a device is lost.
                    ¶32   Staff may no longer work remotely on Fridays after a trip.
  line 11   NEEDS REVIEW   ¶29  wording changed  claim without a quote
            the cited paragraph's text is not in the newer capture; the paragraph was reworded and is now ¶32
            changed: added "no longer"
            older   ¶28   Contact the IT desk if a device is lost.
                  > ¶29   Staff may work remotely on Fridays after a trip.
            newer   ¶31   Contact the IT desk if a device is lost.
                  > ¶32   Staff may no longer work remotely on Fridays after a trip.
  line 14   safe to move   ¶26 → ¶29 (renumbered)  "Use the company VPN on public Wi-Fi."
            use: ([[library/policies/raw/doc/<2026 capture>]] @ ¶29)
  line 15   NEEDS REVIEW   ¶29  reworded context  "work remotely on Fridays"
            the quoted text is still at ¶32, but the paragraph around it was reworded, which can change what the quote means
            changed: added "no longer"
            older   ¶28   Contact the IT desk if a device is lost.
                  > ¶29   Staff may work remotely on Fridays after a trip.
            newer   ¶31   Contact the IT desk if a device is lost.
                  > ¶32   Staff may no longer work remotely on Fridays after a trip.
```

Here is what the report shows:

- **Safe to move (3):** the laptop, VPN, and work-files citations. Each cited paragraph and the paragraphs on each side of it are unchanged. Only the numbering moved. The `use:` line keeps the link's alias.
- **Reworded context:** the Fridays quote still appears word for word, but its sentence now says "no longer". The receipts quote survives inside a longer sentence that adds an alternative to receipts.
- **Repeated text:** the meals claim cites a "Yes" cell. In 2026 the meals row says "No", while the hotel, flights, and taxis rows still say "Yes". The passages show each candidate with the cells beside it.
- **Nearby text changed:** the IT desk paragraph is unchanged, but the Fridays rule right after it changed. The fare paragraph now follows a new hotel sentence.
- **Moved:** the lost-card rule is unchanged, and both of its places are shown.
- **Found elsewhere:** the short quote "at least 14 days" now appears only in the new hotel sentence.
- **Wording changed and removed:** the other deleted or changed rules. For wording changed, the report also shows the new wording.

To act on the report, replace each safe citation with the `use:` text, and decide each review item by hand. Edit pages through the usual wiki edit flow, because `wiki_edits.py` protects pages a person has edited. When none of a page's citations point at the older capture anymore, update the page's `sources` frontmatter. The report marks pages whose `sources` list the older capture. Run the comparison again to confirm that only the review items remain, then run `check_wiki.py`. Record the new edition in `sources.yaml` with `supersedes` (see [reference topic brains](agent-reference.md#reference-topic-brains)).

`requote.py` serves a different case: it re-anchors quotes by similarity after a raw file is re-crawled in place. Document captures keep each edition in its own file, so use `compare_captures.py` for them.
