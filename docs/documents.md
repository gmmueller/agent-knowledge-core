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
| DOCX, TXT, Markdown, HTML, and other text | `¶2` or `¶ 2` |

Cite the actual raw path with the locator, for example `([[library/standards/raw/doc/<capture>]] @ p. 3)`. To quote a reference document without a named author, use `> "Quoted words." — ([[library/standards/raw/doc/<capture>]] @ p. 3)`.

## Choose a backend

The default `--backend local` tries workspace adapters in folder-name order, then the built-in adapters for PDF, DOCX, PPTX, XLSX, TXT, Markdown, and HTML. The first adapter that matches the lower-case file suffix and any content check handles the file. Built-in adapters extract text, spreadsheet cells, and values from supported PowerPoint charts. Chart dates read as `YYYY-MM-DD`, and multi-level categories join with ` / `, as in `2025 / Q1: 10.0`. A chart that python-pptx can't read is skipped, and the rest of the deck is still captured. For PDF pages with no text layer, the PDF adapter tries OCR if Tesseract is on PATH.

If no adapter matches, the tool reads UTF-8 text, accepts a UTF-8 byte order mark, and splits paragraphs as it does for TXT. It refuses files with NUL bytes or invalid UTF-8, reports each refusal on stderr, and continues the scan. The tool exits with code 3 if it refused any file and code 2 on other errors.

Use `--backend model` when scans or difficult layouts need a model. Configure the command in the private workspace's `workspace.yaml`. This flag gives that command precedence for every file.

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

Workspace commands can return `items` and `warnings`. Each item pairs a label with the locator of a returned block. Items go in the capture frontmatter, and warnings print to stderr. Workspace adapters and the text fallback also record `adapter` and `adapter_version`. Update `version` when the command's behavior changes so the tool writes a new capture.
