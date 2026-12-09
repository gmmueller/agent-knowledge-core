# Capture local documents

`doc_to_raw.py` captures local files with built-in or workspace adapters. Give it file paths or folders. It walks folders recursively.

```sh
python -m pip install -r requirements-docs.txt
python -X utf8 -I tools/doc_to_raw.py --workspace ../my-brains standards handbook.pdf --slug handbook-v2 --published 2026-03-01
python -X utf8 -I tools/doc_to_raw.py --workspace ../my-brains standards ./reference-files
```

Captures go in `library/<publisher>/raw/doc/`. Each one records `source_sha256` for the input bytes and `parser` for the backend and library or model. The tool registers the raw hash and updates the publisher's catalogue and crawl log. It reuses an identical recorded capture. New bytes or a different parser configuration get a new raw file. Use a distinct `--slug` for each edition, such as `handbook-v2`, which gives it the source ID `doc-handbook-v2`. Without a slug, the ID includes a short input hash. The source ID stays the same when you change backends for the same document.

| Format | Citation locator |
|---|---|
| PDF | `p. 3` for the third PDF page |
| PPTX | `slide 2` |
| XLSX | `Sheet1!A1` or `'Budget Q1'!A1` for a cell. Model commands can also emit `sheet 1 row 2` for a row |
| DOCX | `¶2` or `¶ 2` for a paragraph, or `p. 3` for a model reading on the third rendered page |
| TXT, Markdown, HTML, and other text | `¶2` or `¶ 2` |

Cite the actual raw path with the locator, for example `([[library/standards/raw/doc/<capture>]] @ p. 3)`. To quote a reference document without a named author, use `> "Quoted words." — ([[library/standards/raw/doc/<capture>]] @ p. 3)`.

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
