"""Word structure: tables, content controls and tracked changes read in order with paragraph locators that cite.

Each merged cell is captured once, and separate cells with equal text each keep a paragraph. Tracked insertions
are kept and deletions left out. Captures from earlier parsers stay unchanged and are reused when the text is
the same. Every .docx is generated locally with python-docx, plus raw WordprocessingML for structures
python-docx can't build, such as content controls, tracked changes and irregular merges. No test calls a model
or the network.
"""
import contextlib
import datetime as dt
import hashlib
import importlib
import io
import multiprocessing
import os
import pathlib
import re
import sys
import tempfile
import time
import unittest
import unittest.mock
from unittest.mock import patch

import yaml

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import brainlib
import check_wiki
import doc_to_raw as docs
import library_raw as lr
import raw_guard

BLOCK = re.compile(r"^\*\*\[(¶\d+)\]\*\* ?(.*)$")
LEGACY_PARSER = "local:python-docx"
V2_PARSER = "local:python-docx:2"


def legacy_docx_paragraphs(container):
    # The walk the local:python-docx parser used before each cell was read once.
    for element in container.iter_inner_content():
        if hasattr(element, "text"):
            yield element.text
        else:
            for row in element.rows:
                for cell in row.cells:
                    yield from legacy_docx_paragraphs(cell)


def legacy_docx_blocks(src, content):
    document = docs.dependency("python-docx").Document(io.BytesIO(content))
    return docs.paragraph_blocks(legacy_docx_paragraphs(document), LEGACY_PARSER)


def v2_children(element, tags):
    from docx.oxml.ns import qn

    for child in element.iterchildren():
        if child.tag in tags:
            yield child
        elif child.tag == qn("w:sdt"):
            content = child.find(qn("w:sdtContent"))
            if content is not None:
                yield from v2_children(content, tags)
        elif child.tag == qn("w:customXml"):
            yield from v2_children(child, tags)


def v2_table_paragraphs(table):
    from docx.oxml.ns import qn

    for row in v2_children(table, {qn("w:tr")}):
        for cell in v2_children(row, {qn("w:tc")}):
            for element in v2_children(cell, {qn("w:p"), qn("w:tbl")}):
                if element.tag == qn("w:tbl"):
                    yield from v2_table_paragraphs(element)
                else:
                    yield element.text


def v2_docx_paragraphs(container):
    for element in container.iter_inner_content():
        if hasattr(element, "text"):
            yield element.text
        else:
            yield from v2_table_paragraphs(element._tbl)


def v2_docx_blocks(src, content):
    # The local:python-docx:2 reader: each table cell once, but body content controls and tracked changes skipped.
    document = docs.dependency("python-docx").Document(io.BytesIO(content))
    return docs.paragraph_blocks(v2_docx_paragraphs(document), V2_PARSER)


def earlier_adapter(version, key, read):
    return [docs.Adapter("python-docx", version, (".docx",), key, read), docs.TEXT_DEFAULT]


# Separate capture runs for the concurrency and interruption tests.
STOPPED = 75  # exit code of a run stopped dead partway through a capture
STOPPED_DATE = "2026-01-02"  # the stopped run's capture date, so its rerun happens on a later day


def capture_in_process(root, src, hook, sync, results):
    # One capture run in its own process. hook pauses it or stops it dead at one step, as a slow or killed run would.
    lr.init(pathlib.Path(root))
    for variable in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_PDF_MODEL"):
        os.environ.pop(variable, None)

    def stop(*args, **kwargs):
        os._exit(STOPPED)  # no cleanup, no finally blocks: the process is gone

    if hook == "read, then wait for the other run":
        read = docs.docx_blocks

        def read_then_wait(*args, **kwargs):
            result = read(*args, **kwargs)
            sync.wait(timeout=60)
            return result
        docs.docx_blocks = read_then_wait
    elif hook == "pause before the hash":
        record = raw_guard.record_capture

        def pause(path):
            sync["written"].set()
            sync["release"].wait(timeout=60)
            return record(path)
        raw_guard.record_capture = pause
    elif hook == "pause before the crawl log line":
        # Stop between checking the crawl log for the capture's line and appending it.
        open_path = pathlib.Path.open

        def pause(path, mode="r", *args, **kwargs):
            if path.name == "crawl-log.md" and mode == "a":
                sync["written"].set()
                sync["release"].wait(timeout=60)
            return open_path(path, mode, *args, **kwargs)
        pathlib.Path.open = pause
    elif hook == "signal at the capture lock":
        lock = brainlib.file_lock

        def signal(path):
            if path.suffix == ".md":
                sync.set()
            return lock(path)
        brainlib.file_lock = signal
    elif hook == "signal at the crawl log step":
        log_fetch = docs.log_fetch

        def signal(*args):
            sync.set()
            return log_fetch(*args)
        docs.log_fetch = signal
    elif hook:
        docs.capture_date = lambda: STOPPED_DATE
        if hook == "stop mid-write":
            def stage_then_stop(path, text):
                with brainlib.staged_text(path, text):
                    stop()
            brainlib.atomic_write = stage_then_stop
        elif hook == "stop before the hash":
            raw_guard.record_capture = stop
        elif hook == "stop before the catalogue":
            lr.merge_catalogue = stop
        elif hook == "stop before the crawl log":
            docs.log_fetch = stop
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            path = docs.capture("standards", pathlib.Path(src))
        results.put(("ok", str(path), out.getvalue()))
    except Exception as exc:
        results.put(("error", f"{type(exc).__name__}: {exc}", out.getvalue()))


# WordprocessingML builders for content controls and tracked changes.
CHANGE = 'w:author="Reviewer" w:date="2026-01-05T09:00:00Z"'


def run(text):
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def inserted(xml, change_id=1):
    return f'<w:ins w:id="{change_id}" {CHANGE}>{xml}</w:ins>'


def deleted(text, change_id=2):
    return f'<w:del w:id="{change_id}" {CHANGE}><w:r><w:delText xml:space="preserve">{text}</w:delText></w:r></w:del>'


def moved(old, new):
    return (f'<w:moveFrom w:id="3" {CHANGE}>{run(old)}</w:moveFrom>'
            f'<w:moveTo w:id="4" {CHANGE}>{run(new)}</w:moveTo>')


DELETED_MARK = f'<w:del w:id="5" {CHANGE}/>'
MOVED_MARK = f'<w:moveFrom w:id="6" {CHANGE}/>'
INSERTED_MARK = f'<w:ins w:id="7" {CHANGE}/>'


def para(xml="", mark=""):
    # mark is a tracked change on the paragraph mark itself.
    return f"<w:p><w:pPr><w:rPr>{mark}</w:rPr></w:pPr>{xml}</w:p>"


def cell(xml, props=""):
    return f'<w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/>{props}</w:tcPr>{xml}</w:tc>'


def row(cells, props=""):
    return f"<w:tr><w:trPr>{props}</w:trPr>{cells}</w:tr>"


def table(rows, cols=1):
    grid = '<w:gridCol w:w="2000"/>' * cols
    return f"<w:tbl><w:tblPr/><w:tblGrid>{grid}</w:tblGrid>{rows}</w:tbl>"


def text_cells(*texts):
    return "".join(cell(para(run(text))) for text in texts)


def tc(text, props=""):
    paragraph = f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" if text else "<w:p/>"
    return f'<w:tc><w:tcPr><w:tcW w:w="2000" w:type="dxa"/>{props}</w:tcPr>{paragraph}</w:tc>'


def sdt(inner, placeholder=None):
    # placeholder is the showingPlcHdr element: "" for none, "<w:showingPlcHdr/>" for a prompt.
    return (f'<w:sdt><w:sdtPr><w:alias w:val="Control"/>{placeholder or ""}</w:sdtPr>'
            f'<w:sdtContent>{inner}</w:sdtContent></w:sdt>')


class DocxCaptureCase(unittest.TestCase):
    """Fixtures and capture and citation helpers for the structure and reuse tests."""

    def setUp(self):
        self.docx = self.optional("docx")
        self.enterContext(patch.dict(os.environ))
        for variable in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_PDF_MODEL"):
            os.environ.pop(variable, None)
        # Table capture is local code only: any model or network request fails the test.
        offline = AssertionError("DOCX table capture must not call a model or the network")
        self.enterContext(patch.object(docs.requests, "post", side_effect=offline))
        self.enterContext(patch.object(docs.requests, "get", side_effect=offline))
        self.enterContext(patch.object(docs, "convert_office_pdf", side_effect=offline))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name).resolve()
        self.brain = self.root / "reference"
        brainlib.write_text(self.brain / "brain.md", "---\nkind: topic\nevidence_model: reference\n---\n")
        lr.init(self.root)
        check_wiki.frontmatter.cache_clear()
        check_wiki._raw_cache.clear()

    def optional(self, name):
        try:
            return importlib.import_module(name)
        except ImportError:
            self.skipTest(f"{name} is not installed")

    # Fixtures

    def make_docx(self, name, build):
        document = self.docx.Document()
        document.add_paragraph("Before.")
        build(document)
        document.add_paragraph("After.")
        src = self.root / name
        document.save(src)
        return src

    def xml_table(self, document, rows, cols=2):
        self.add_xml(document, table(rows, cols))

    def add_xml(self, document, xml):
        # Append raw body content in order, ahead of the section properties.
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls

        body = document.element.body
        for element in list(parse_xml(f'<w:root {nsdecls("w")}>{xml}</w:root>')):
            body.find(f"{docs.W}sectPr").addprevious(element)

    def make_xml_docx(self, name, xml):
        return self.make_docx(name, lambda document: self.add_xml(document, xml))

    def plain_build(self, document):
        document.add_paragraph("Plain body text.")
        grid = document.add_table(rows=1, cols=2)
        grid.cell(0, 0).text, grid.cell(0, 1).text = "Yes", "Yes"

    # Capture and citation helpers

    def capture(self, src, *, warning=None, changed=None, unrecorded=(), **kwargs):
        # warning: a pattern that must appear on stderr. changed and unrecorded: the raw guard state the test
        # expects after editing or unrecording a capture on purpose.
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            path = docs.capture("standards", src, **kwargs)
        self.stdout = out.getvalue()
        # Besides any expected warning, only the keyless Office model notice and model-pass progress may appear.
        allowed = r"Office model pass skipped: OPENAI_API_KEY is not set$|^progress: "
        lines = err.getvalue().splitlines()
        for line in lines:
            self.assertRegex(line, allowed if warning is None else f"{allowed}|{warning}")
        if warning is not None:
            self.assertTrue(any(re.search(warning, line) for line in lines), err.getvalue())
        raw = lr.pub_dir("standards") / "raw"
        self.assertEqual(raw_guard.unrecorded(raw), list(unrecorded))
        self.assertEqual(raw_guard.check(raw), changed or {})
        front = brainlib.read_frontmatter(path)
        self.assertEqual(front["source_sha256"], hashlib.sha256(src.read_bytes()).hexdigest())
        return path

    def library_files(self):
        # Every file under library/, including the catalogue, crawl log, hash manifest and lock files.
        library = self.root / "library"
        return {path.relative_to(library).as_posix(): path.read_bytes()
                for path in sorted(library.rglob("*")) if path.is_file()}

    def catalogue_ids(self):
        # Read the TSV itself: read_catalogue returns a dict, which would hide a repeated ID.
        lines = (lr.pub_dir("standards") / "catalogue.tsv").read_text(encoding="utf-8").splitlines()
        column = lines[0].split("\t").index("id")
        return [line.split("\t")[column] for line in lines[1:] if line.strip()]

    def captures(self):
        return sorted((lr.pub_dir("standards") / "raw" / "doc").glob("*.md"))

    def assert_repeats_change_nothing(self, src, expected, runs=2, **kwargs):
        # Repeat runs return the same capture and leave every library file byte for byte as it was.
        before = self.library_files()
        for _ in range(runs):
            self.assertEqual(self.capture(src, **kwargs), expected)
            self.assertIn("already captured", self.stdout)
            self.assertEqual(self.library_files(), before)
        ids = self.catalogue_ids()
        self.assertEqual(len(ids), len(set(ids)), ids)

    def blocks(self, path):
        body = path.read_text(encoding="utf-8").split("\n---\n", 1)[1]
        return [BLOCK.match(line).groups() for line in body.splitlines() if line.strip()]

    def texts(self, path):
        return [text for _, text in self.blocks(path)]

    def cite(self, path, at, quote):
        rel = path.relative_to(self.root).as_posix()
        match = check_wiki.CITE.fullmatch(f"[[{rel}]] @ {at}")
        self.assertIsNotNone(match, at)
        errors = []
        check_wiki.check_cite(self.brain, *match.groups(), quote, "fixture", errors)
        return errors

    def assert_cites(self, path):
        # Every captured paragraph resolves at its own locator.
        for label, text in self.blocks(path):
            with self.subTest(label=label):
                self.assertEqual(self.cite(path, label, text), [])

    def assert_order(self, path, expected):
        self.assertEqual(self.texts(path), expected)
        self.assertEqual([label for label, _ in self.blocks(path)], [f"¶{i}" for i in range(1, len(expected) + 1)])
        self.assert_cites(path)

    # Shared fixture

    def combined_xml(self):
        # Body content controls, tracked changes and a wrapped table with merges, equal text and a nested table.
        notes = cell(
            para(run("Notes:"))
            + sdt(para(run("Reviewed ") + inserted(run("quarterly")) + deleted(" annually") + run(".")))
            + sdt(table(row(text_cells("Step", "Result")) + row(text_cells("Restore", "Passed")), cols=2))
            + para(run("End of notes.")))
        rows = (
            row(cell(para(run("Control matrix")), '<w:gridSpan w:val="3"/>'))
            + row(text_cells("Control", "Owner", "Tested"))
            + row(text_cells("Access", "IT", "Yes"))
            + row(text_cells("Legacy", "Ops", "Yes"), f'<w:del w:id="8" {CHANGE}/>')
            + row(cell(para(inserted(run("Backup")), INSERTED_MARK)) + text_cells("IT", "Yes"),
                  f'<w:ins w:id="9" {CHANGE}/>')
            + sdt(row(text_cells("Logging") + cell(para(run("Security")), '<w:vMerge w:val="restart"/>')
                      + text_cells("Yes")))
            + row(text_cells("Alerting") + cell(para(), "<w:vMerge/>") + text_cells("No"))
            + row(notes + cell(para(run("Yes")), '<w:gridSpan w:val="2"/>'))
            + row(text_cells("Extra") + cell(para(run("Removed cell")), f'<w:cellDel w:id="10" {CHANGE}/>')
                  + text_cells("Yes"))
        )
        return (
            sdt(para(run("Policy owner: ") + sdt(run("Security team"))))
            + para(run("Review date: ") + sdt(run("Click or tap to enter a date."), "<w:showingPlcHdr/>"))
            + para(deleted("Retired clause."), DELETED_MARK)
            + para(run("Scope covers"), DELETED_MARK) + para(run(" all staff."))
            + sdt(table(rows, cols=3))
            + para(run("Contact ") + moved("the help desk", "security@example.com"))
        )

    COMBINED = [
        "Before.", "Policy owner: Security team", "Review date:", "Scope covers all staff.",
        "Control matrix", "Control", "Owner", "Tested", "Access", "IT", "Yes", "Backup", "IT", "Yes",
        "Logging", "Security", "Yes", "Alerting", "No",
        "Notes:", "Reviewed quarterly.", "Step", "Result", "Restore", "Passed", "End of notes.", "Yes",
        "Extra", "Yes", "Contact security@example.com", "After.",
    ]
    LEFT_OUT = ("Retired clause.", "Legacy", "Ops", "annually", "Removed cell", "the help desk", "Click or tap")


class DocxTableStructure(DocxCaptureCase):
    # Merged cells

    def test_horizontal_merge_is_captured_once(self):
        def build(document):
            table = document.add_table(rows=2, cols=3)
            table.cell(0, 0).merge(table.cell(0, 2)).text = "Quarterly totals"
            for column, text in enumerate(("Q1", "Q2", "Q3")):
                table.cell(1, column).text = text

        path = self.capture(self.make_docx("wide.docx", build))
        self.assertEqual(brainlib.read_frontmatter(path)["parser"], docs.DOCX_PARSER)
        self.assert_order(path, ["Before.", "Quarterly totals", "Q1", "Q2", "Q3", "After."])
        # Paragraph numbers after the table don't drift, so a wrong locator still fails.
        self.assertIn("quote not at ¶2", self.cite(path, "¶2", "Q1")[0])
        self.assertIn("no block '¶7'", self.cite(path, "¶7", "After.")[0])

    def test_vertical_merge_reads_once_at_its_first_row(self):
        def build(document):
            table = document.add_table(rows=3, cols=2)
            table.cell(0, 0).merge(table.cell(2, 0)).text = "Region North"
            for row, text in enumerate(("Jan", "Feb", "Mar")):
                table.cell(row, 1).text = text

        path = self.capture(self.make_docx("tall.docx", build))
        self.assert_order(path, ["Before.", "Region North", "Jan", "Feb", "Mar", "After."])

    def test_block_merge_across_rows_and_columns_is_captured_once(self):
        def build(document):
            table = document.add_table(rows=3, cols=3)
            table.cell(0, 0).merge(table.cell(1, 1)).text = "Block"
            table.cell(0, 2).text = "Top right"
            table.cell(1, 2).text = "Middle right"
            for column in range(3):
                table.cell(2, column).text = f"Bottom {column + 1}"

        path = self.capture(self.make_docx("block.docx", build))
        self.assert_order(path, ["Before.", "Block", "Top right", "Middle right",
                                 "Bottom 1", "Bottom 2", "Bottom 3", "After."])

    def test_merged_cell_keeps_each_of_its_paragraphs_once(self):
        def build(document):
            table = document.add_table(rows=2, cols=2)
            merged = table.cell(0, 0).merge(table.cell(1, 0))
            merged.text = "Step one."
            merged.add_paragraph("Step two.")
            table.cell(0, 1).text = "Note A"
            table.cell(1, 1).text = "Note B"

        path = self.capture(self.make_docx("steps.docx", build))
        self.assert_order(path, ["Before.", "Step one.", "Step two.", "Note A", "Note B", "After."])

    def test_irregular_merges_keep_text_and_do_not_stop_the_capture(self):
        # python-docx raises on a continuation with no cell above it; Word and other writers still produce them.
        continue_first_row = f'<w:tr>{tc("Orphan start", "<w:vMerge/>")}{tc("B1")}</w:tr><w:tr>{tc("A2")}{tc("B2")}</w:tr>'
        continue_no_cell_above = f'<w:tr>{tc("Short row")}</w:tr><w:tr>{tc("A2")}{tc("B2", "<w:vMerge/>")}</w:tr>'
        restart = tc("Legacy wide", '<w:hMerge w:val="restart"/>')
        legacy_hmerge = f'<w:tr>{restart}{tc("", "<w:hMerge/>")}</w:tr><w:tr>{tc("A2")}{tc("B2")}</w:tr>'
        grid_offsets = (f'<w:tr><w:trPr><w:gridBefore w:val="1"/></w:trPr>{tc("Indented")}</w:tr>'
                        f'<w:tr><w:trPr><w:gridAfter w:val="1"/></w:trPr>{tc("Early end")}</w:tr>')
        cases = (
            ("first-row.docx", continue_first_row, ["Orphan start", "B1", "A2", "B2"]),
            ("no-cell-above.docx", continue_no_cell_above, ["Short row", "A2", "B2"]),
            ("legacy-hmerge.docx", legacy_hmerge, ["Legacy wide", "A2", "B2"]),
            ("grid-offsets.docx", grid_offsets, ["Indented", "Early end"]),
        )
        for name, rows, expected in cases:
            with self.subTest(name=name):
                path = self.capture(self.make_docx(name, lambda document: self.xml_table(document, rows)))
                self.assert_order(path, ["Before.", *expected, "After."])

    # Equal text in separate cells

    def test_separate_cells_with_equal_text_each_persist(self):
        def build(document):
            table = document.add_table(rows=3, cols=2)
            table.cell(0, 0).text, table.cell(0, 1).text = "Control", "Status"
            for row in (1, 2):
                table.cell(row, 0).text = f"Control {row}"
                table.cell(row, 1).text = "Yes"

        path = self.capture(self.make_docx("checklist.docx", build))
        self.assert_order(path, ["Before.", "Control", "Status", "Control 1", "Yes", "Control 2", "Yes", "After."])
        # Each "Yes" is its own citable block, tied to its own row.
        self.assertEqual(self.cite(path, "¶5", "Yes"), [])
        self.assertEqual(self.cite(path, "¶7", "Yes"), [])
        self.assertIn("quote not at ¶6", self.cite(path, "¶6", "Yes")[0])

    def test_merged_duplicates_drop_while_equal_text_in_other_cells_stays(self):
        # Two "Total" cells in the first row: one spans two columns, one does not. The old walk gave three; a
        # text-based dedupe would give one across the whole table.
        def build(document):
            table = document.add_table(rows=2, cols=3)
            table.cell(0, 0).merge(table.cell(0, 1)).text = "Total"
            table.cell(0, 2).text = "Total"
            for column in range(3):
                table.cell(1, column).text = "Total"

        src = self.make_docx("totals.docx", build)
        path = self.capture(src)
        self.assert_order(path, ["Before.", *["Total"] * 5, "After."])
        legacy = legacy_docx_blocks(src, src.read_bytes())
        self.assertEqual([text for _, text in legacy.blocks].count("Total"), 6)

    # Nested tables

    def test_nested_tables_keep_reading_order(self):
        def build(document):
            outer = document.add_table(rows=2, cols=2)
            cell = outer.cell(0, 0)
            cell.text = "Outer start."
            inner = cell.add_table(rows=2, cols=2)
            inner.cell(0, 0).merge(inner.cell(0, 1)).text = "Inner header"
            inner.cell(1, 0).text = "Inner left"
            deepest = inner.cell(1, 1)
            deepest.text = "Inner right"
            deepest.add_table(rows=1, cols=2)
            deepest.tables[0].cell(0, 0).text = "Deep one"
            deepest.tables[0].cell(0, 1).text = "Deep two"
            deepest.add_paragraph("Inner right end.")
            cell.add_paragraph("Outer end.")
            outer.cell(0, 1).text = "Outer right."
            outer.cell(1, 0).text = "Second row left."
            outer.cell(1, 1).text = "Second row right."

        path = self.capture(self.make_docx("nested.docx", build))
        self.assert_order(path, [
            "Before.", "Outer start.", "Inner header", "Inner left", "Inner right", "Deep one", "Deep two",
            "Inner right end.", "Outer end.", "Outer right.", "Second row left.", "Second row right.", "After.",
        ])

    def test_nested_table_inside_a_merged_cell_is_captured_once(self):
        def build(document):
            outer = document.add_table(rows=2, cols=2)
            merged = outer.cell(0, 0).merge(outer.cell(1, 1))
            merged.text = "Summary:"
            inner = merged.add_table(rows=1, cols=2)
            inner.cell(0, 0).text, inner.cell(0, 1).text = "Metric", "Value"
            merged.add_paragraph("End of summary.")

        path = self.capture(self.make_docx("merged-nest.docx", build))
        self.assert_order(path, ["Before.", "Summary:", "Metric", "Value", "End of summary.", "After."])

    # Wrappers python-docx skips

    def test_content_controls_and_custom_xml_in_tables_are_kept_in_order(self):
        nested = ('<w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="1000"/></w:tblGrid>'
                  f'<w:tr>{tc("Nested in control")}</w:tr></w:tbl><w:p/>')
        rows = (
            f'<w:tr>{tc("A1")}{sdt(tc("B1 in control"))}</w:tr>'
            + sdt(f'<w:tr>{tc("A2 in control row")}{tc("B2")}</w:tr>')
            + f'<w:customXml w:element="item"><w:tr>{tc("A3 in custom XML")}{tc("B3")}</w:tr></w:customXml>'
            + '<w:tr><w:tc><w:tcPr/><w:p><w:r><w:t>A4 top</w:t></w:r></w:p>'
            + sdt("<w:p><w:r><w:t>A4 control paragraph</w:t></w:r></w:p>") + sdt(nested)
            + f'<w:p><w:r><w:t>A4 bottom</w:t></w:r></w:p></w:tc>{tc("B4")}</w:tr>'
        )
        path = self.capture(self.make_docx("controls.docx", lambda document: self.xml_table(document, rows)))
        self.assert_order(path, [
            "Before.", "A1", "B1 in control", "A2 in control row", "B2", "A3 in custom XML", "B3",
            "A4 top", "A4 control paragraph", "Nested in control", "A4 bottom", "B4", "After.",
        ])

    # Compatibility and citations

    def test_plain_tables_read_exactly_as_before(self):
        # Without merges or wrappers the text and paragraph numbers match the previous parser.
        def build(document):
            first = document.add_table(rows=2, cols=2)
            for row in range(2):
                for column in range(2):
                    first.cell(row, column).text = f"r{row}c{column}"
            first.cell(1, 1).add_paragraph("Second paragraph in a cell.")
            document.add_paragraph("Between tables.")
            second = document.add_table(rows=1, cols=2)
            second.cell(0, 0).text = "Holder"
            second.cell(0, 0).add_table(rows=1, cols=1).cell(0, 0).text = "Nested plain"
            second.cell(0, 1).text = "Yes"
            document.add_table(rows=1, cols=2)  # an empty table adds no blocks

        src = self.make_docx("plain.docx", build)
        current = docs.docx_blocks(src, src.read_bytes())
        self.assertEqual(current.blocks, legacy_docx_blocks(src, src.read_bytes()).blocks)
        self.assertEqual(current.parser, docs.DOCX_PARSER)

    def test_wiki_page_citations_resolve_against_the_table_capture(self):
        def build(document):
            table = document.add_table(rows=3, cols=2)
            table.cell(0, 0).merge(table.cell(0, 1)).text = "Access review"
            table.cell(1, 0).text, table.cell(1, 1).text = "Admin accounts", "Quarterly"
            table.cell(2, 0).text, table.cell(2, 1).text = "Service accounts", "Quarterly"

        path = self.capture(self.make_docx("review.docx", build))
        rel = path.relative_to(self.root).as_posix().removesuffix(".md")
        front = {"type": "source", "sources": [f"{rel}.md"], "updated": dt.date.today(),
                 "publisher": "standards", "item": brainlib.read_frontmatter(path)["source_id"],
                 "url": "https://example.com/review"}

        def page(lines):
            page_path = self.brain / "wiki" / "sources" / "review.md"
            brainlib.write_text(page_path, "---\n" + yaml.safe_dump(front) + "---\n\n## Key claims\n" + lines)
            check_wiki.frontmatter.cache_clear()
            errors = []
            check_wiki.check_page(self.brain, page_path, errors)
            return errors

        self.assertEqual(page(
            f"- Admin accounts are reviewed quarterly. ([[{rel}]] @ ¶3)\n"
            f"- Service accounts are reviewed quarterly too. ([[{rel}]] @ ¶5)\n\n"
            f'> "Access review" — ([[{rel}]] @ ¶2)\n'
            f'> "Quarterly" — ([[{rel}]] @ ¶4)\n'
            f'> "Quarterly" — ([[{rel}]] @ ¶6)\n'
        ), [])
        errors = page(f'- Access review. ([[{rel}]] @ ¶2)\n\n> "Service accounts" — ([[{rel}]] @ ¶3)\n')
        self.assertEqual(len(errors), 1)
        self.assertIn("quote not at ¶3", errors[0])
        self.assertIn("found elsewhere: fix the paragraph", errors[0])

    def test_tables_never_trigger_the_office_model_pass(self):
        # Even with a key set, a table-only document stays a local capture under the code parser's name.
        os.environ["OPENAI_API_KEY"] = "offline-test"

        def build(document):
            table = document.add_table(rows=2, cols=2)
            table.cell(0, 0).merge(table.cell(0, 1)).text = "Header"
            table.cell(1, 0).text, table.cell(1, 1).text = "Left", "Right"

        src = self.make_docx("keyed.docx", build)
        path = self.capture(src)
        self.assertEqual(brainlib.read_frontmatter(path)["parser"], docs.DOCX_PARSER)
        parser_hash = hashlib.sha256(docs.DOCX_PARSER.encode("utf-8")).hexdigest()[:12]
        self.assertTrue(path.name.endswith(f"-{parser_hash}.md"))
        self.assert_order(path, ["Before.", "Header", "Left", "Right", "After."])


    # Content controls and tracked changes

    def test_combined_controls_tracked_changes_and_tables_read_in_order(self):
        src = self.make_xml_docx("combined.docx", self.combined_xml())
        path = self.capture(src)
        self.assertEqual(brainlib.read_frontmatter(path)["parser"], docs.DOCX_PARSER)
        self.assert_order(path, self.COMBINED)
        text = path.read_text(encoding="utf-8")
        for gone in self.LEFT_OUT:
            with self.subTest(left_out=gone):
                self.assertNotIn(gone, text)
        # The merged header, the vertically merged owner and the spanning "Yes" each appear once; the five
        # separate "Yes" cells each keep their own paragraph.
        texts = self.texts(path)
        self.assertEqual((texts.count("Control matrix"), texts.count("Security"), texts.count("Yes")), (1, 1, 5))
        labels = [label for label, text in self.blocks(path) if text == "Yes"]
        self.assertEqual(labels, ["¶11", "¶14", "¶17", "¶27", "¶29"])
        for label in labels:
            self.assertEqual(self.cite(path, label, "Yes"), [])
        self.assertIn("quote not at ¶12", self.cite(path, "¶12", "Yes")[0])
        # Deleted text can't be cited anywhere, so the error gives no "found elsewhere" hint.
        errors = self.cite(path, "¶21", "Reviewed quarterly annually.")
        self.assertIn("quote not at ¶21", errors[0])
        self.assertNotIn("found elsewhere", errors[0])
        # The earlier reader dropped the body control, the wrapped table and the insertions.
        earlier = [text for _, text in v2_docx_blocks(src, src.read_bytes()).blocks]
        self.assertEqual(earlier, ["Before.", "Review date: ", "Scope covers", " all staff.",
                                   "Contact ", "After."])

    def test_tracked_changes_keep_insertions_and_leave_out_deletions(self):
        nested_deleted = table(row(text_cells("Old step"), f'<w:del w:id="11" {CHANGE}/>')
                               + row(text_cells("Old result"), f'<w:del w:id="12" {CHANGE}/>'))
        cases = (
            ("insertion", para(run("Keep ") + inserted(run("added ")) + run("end.")), ["Keep added end."]),
            ("deletion", para(run("Keep ") + deleted("removed ") + run("end.")), ["Keep end."]),
            ("insertion later deleted", para(run("Keep ") + inserted(run("new ") + deleted("brief ")) + run("end.")),
             ["Keep new end."]),
            ("move", para(run("Call ") + moved("Ops", "IT")), ["Call IT"]),
            ("insertion in a hyperlink", para(run("See ") + '<w:hyperlink w:anchor="x">' + run("the ")
                                              + inserted(run("new ")) + run("guide") + "</w:hyperlink>"),
             ["See the new guide"]),
            ("inserted paragraph", para(inserted(run("Added paragraph.")), INSERTED_MARK), ["Added paragraph."]),
            ("deleted paragraph", para(deleted("Gone paragraph."), DELETED_MARK), []),
            ("deleted paragraph mark joins", para(run("One"), DELETED_MARK) + para(run(" sentence.")),
             ["One sentence."]),
            ("moved paragraph mark joins", para(run("Two"), MOVED_MARK) + para(run(" parts.")), ["Two parts."]),
            ("joins stop at a table", para(run("Lead in"), DELETED_MARK) + table(row(text_cells("Cell"))),
             ["Lead in", "Cell"]),
            ("deleted row with unmarked text", table(row(text_cells("Kept"))
                                                     + row(text_cells("Dropped"), f'<w:del w:id="13" {CHANGE}/>')),
             ["Kept"]),
            ("deleted cell", table(row(text_cells("Left") + cell(para(run("Gone")), f'<w:cellDel w:id="14" {CHANGE}/>')
                                       + text_cells("Right")), cols=3), ["Left", "Right"]),
            ("inserted row", table(row(text_cells("First"))
                                   + row(cell(para(inserted(run("Second")))), f'<w:ins w:id="15" {CHANGE}/>')),
             ["First", "Second"]),
            ("deleted nested table", table(row(cell(para(run("Above")) + nested_deleted + para(run("Below"))))),
             ["Above", "Below"]),
            ("joins inside a cell", table(row(cell(para(run("Cell start"), DELETED_MARK) + para(run(" and end.")))
                                              + cell(para(run("Tail"), DELETED_MARK))), cols=2),
             ["Cell start and end.", "Tail"]),
        )
        for name, xml, expected in cases:
            with self.subTest(name=name):
                path = self.capture(self.make_xml_docx(f"{name.replace(' ', '-')}.docx", xml))
                self.assert_order(path, ["Before.", *expected, "After."])
                for gone in ("removed", "brief", "Ops", "Gone", "Dropped", "Old step", "Old result"):
                    self.assertNotIn(gone, path.read_text(encoding="utf-8"))

    def test_content_controls_at_every_level_keep_their_text_in_order(self):
        prompt = "<w:showingPlcHdr/>"
        cases = (
            ("paragraph", sdt(para(run("In a control."))), ["In a control."]),
            ("several paragraphs", sdt(para(run("First.")) + para(run("Second."))), ["First.", "Second."]),
            ("control in a control", sdt(para(run("Outer.")) + sdt(para(run("Inner.")))), ["Outer.", "Inner."]),
            ("whole table", sdt(table(row(text_cells("A1", "B1")), cols=2)), ["A1", "B1"]),
            ("inline", para(run("Name: ") + sdt(run("Ada")) + run(".")), ["Name: Ada."]),
            ("inline in a cell", table(row(cell(para(run("Due ") + sdt(run("Friday")))))), ["Due Friday"]),
            ("custom XML", '<w:customXml w:element="clause">' + para(run("Tagged ")
                                                                      + '<w:customXml w:element="term">'
                                                                      + run("term") + "</w:customXml>")
             + "</w:customXml>", ["Tagged term"]),
            ("placeholder block", sdt(para(run("Click or tap here to enter text.")), prompt), []),
            ("placeholder inline", para(run("Date: ") + sdt(run("Enter a date."), prompt)), ["Date:"]),
            ("placeholder turned off", sdt(para(run("Filled in.")), '<w:showingPlcHdr w:val="0"/>'), ["Filled in."]),
            ("empty control", '<w:sdt><w:sdtPr/></w:sdt>' + para(run("Next.")), ["Next."]),
        )
        for name, xml, expected in cases:
            with self.subTest(name=name):
                path = self.capture(self.make_xml_docx(f"{name.replace(' ', '-')}.docx", xml))
                self.assert_order(path, ["Before.", *expected, "After."])
                self.assertNotIn("Click or tap", path.read_text(encoding="utf-8"))

    def test_wiki_page_quotes_controls_and_insertions_but_not_deletions(self):
        path = self.capture(self.make_xml_docx("combined.docx", self.combined_xml()))
        rel = path.relative_to(self.root).as_posix().removesuffix(".md")
        front = {"type": "source", "sources": [f"{rel}.md"], "updated": dt.date.today(),
                 "publisher": "standards", "item": brainlib.read_frontmatter(path)["source_id"],
                 "url": "https://example.com/policy"}
        page_path = self.brain / "wiki" / "sources" / "policy.md"

        def errors(lines):
            brainlib.write_text(page_path, "---\n" + yaml.safe_dump(front) + "---\n\n## Key claims\n" + lines)
            check_wiki.frontmatter.cache_clear()
            found = []
            check_wiki.check_page(self.brain, page_path, found)
            return found

        self.assertEqual(errors(
            f"- The security team owns the policy. ([[{rel}]] @ ¶2)\n"
            f"- Restores are tested. ([[{rel}]] @ ¶25)\n\n"
            f'> "Policy owner: Security team" — ([[{rel}]] @ ¶2)\n'
            f'> "Scope covers all staff." — ([[{rel}]] @ ¶4)\n'
            f'> "Reviewed quarterly." — ([[{rel}]] @ ¶21)\n'
            f'> "Backup" — ([[{rel}]] @ ¶12)\n'
            f'> "Contact security@example.com" — ([[{rel}]] @ ¶30)\n'
        ), [])
        found = errors(f'- Reviews. ([[{rel}]] @ ¶21)\n\n> "Reviewed annually." — ([[{rel}]] @ ¶21)\n')
        self.assertEqual(len(found), 1)
        self.assertIn("quote not at ¶21", found[0])



class CaptureReuseAcrossParsers(DocxCaptureCase):
    """A capture is reused only when it is unedited and matches the new text and locators."""


    def test_repeat_capture_reuses_the_existing_file(self):
        src = self.make_xml_docx("combined.docx", self.combined_xml())
        first = self.capture(src)
        first_bytes = first.read_bytes()
        second = self.capture(src)
        self.assertIn("already captured", self.stdout)
        self.assertEqual(second, first)
        self.assertEqual(first.read_bytes(), first_bytes)
        self.assertEqual(list(first.parent.glob("*.md")), [first])
        log = (lr.pub_dir("standards") / "crawl-log.md").read_text(encoding="utf-8")
        self.assertEqual(log.count("fetched:"), 1)
        self.assert_order(first, self.COMBINED)

    def test_unchanged_text_reuses_an_earlier_parser_capture(self):
        def plain(document):
            document.add_paragraph("Plain body text.")
            grid = document.add_table(rows=1, cols=2)
            grid.cell(0, 0).text, grid.cell(0, 1).text = "Yes", "Yes"

        def merged(document):
            grid = document.add_table(rows=2, cols=2)
            grid.cell(0, 0).merge(grid.cell(0, 1)).text = "Header"
            grid.cell(1, 0).text, grid.cell(1, 1).text = "Yes", "Yes"

        cases = (
            ("v1-plain.docx", plain, 1, LEGACY_PARSER, legacy_docx_blocks),
            ("v2-merged.docx", merged, 2, V2_PARSER, v2_docx_blocks),
        )
        for key_set in (False, True):
            for name, build, version, parser, read in cases:
                with self.subTest(key_set=key_set, name=name):
                    os.environ.pop("OPENAI_API_KEY", None)
                    src = self.make_docx(f"{'keyed-' if key_set else ''}{name}", build)
                    earlier = self.capture(src, adapters=earlier_adapter(version, parser, read))
                    earlier_bytes = earlier.read_bytes()
                    if key_set:
                        os.environ["OPENAI_API_KEY"] = "offline-test"
                    for _ in range(2):
                        self.assertEqual(self.capture(src), earlier)
                        self.assertIn("already captured", self.stdout)
                    self.assertEqual(earlier.read_bytes(), earlier_bytes)
                    self.assertEqual(brainlib.read_frontmatter(earlier)["parser"], parser)
                    self.assertEqual(len(list(earlier.parent.glob(f"{earlier.name[:-16]}*.md"))), 1)
                    self.assert_cites(earlier)

    def test_newest_matching_earlier_capture_is_reused(self):
        src = self.make_docx("both.docx", lambda document: document.add_paragraph("Same in every version."))
        v1 = self.capture(src, adapters=earlier_adapter(1, LEGACY_PARSER, legacy_docx_blocks))
        v2 = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        self.assertNotEqual(v1, v2)
        self.assertEqual(self.capture(src), v2)
        self.assertEqual(sorted(v1.parent.glob("*.md")), sorted([v1, v2]))

    def test_changed_text_writes_a_new_capture_and_keeps_earlier_ones(self):
        src = self.make_xml_docx("combined.docx", self.combined_xml())
        v1 = self.capture(src, adapters=earlier_adapter(1, LEGACY_PARSER, legacy_docx_blocks))
        v2 = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        earlier = {path: path.read_bytes() for path in (v1, v2)}
        # The earlier captures split the joined paragraph and miss the controls, table and insertions.
        self.assertEqual(self.cite(v2, "¶3", "Scope covers"), [])
        self.assertEqual(self.cite(v2, "¶5", "Contact"), [])
        self.assertEqual(self.cite(v1, "¶6", "After."), [])

        current = self.capture(src)
        self.assertNotIn(current, earlier)
        self.assert_order(current, self.COMBINED)
        for path, data in earlier.items():
            self.assertEqual(path.read_bytes(), data)
            self.assert_cites(path)
        self.assertEqual(self.capture(src), current)
        self.assertEqual(sorted(current.parent.glob("*.md")), sorted([v1, v2, current]))
        self.assertEqual(raw_guard.check(lr.pub_dir("standards") / "raw"), {})

    def test_existing_capture_is_untouched_and_its_citations_still_resolve(self):
        def build(document):
            table = document.add_table(rows=2, cols=2)
            table.cell(0, 0).merge(table.cell(0, 1)).text = "Header"
            table.cell(1, 0).text, table.cell(1, 1).text = "Left", "Right"

        src = self.make_docx("edition.docx", build)
        # Write the capture the previous parser produced, under its own parser key and name.
        legacy = [docs.Adapter("python-docx", 1, (".docx",), LEGACY_PARSER, legacy_docx_blocks), docs.TEXT_DEFAULT]
        old = self.capture(src, adapters=legacy)
        source_hash = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
        legacy_hash = hashlib.sha256(LEGACY_PARSER.encode("utf-8")).hexdigest()[:12]
        self.assertEqual(old.name, f"doc-edition-docx-{source_hash}-{legacy_hash}.md")
        old_bytes = old.read_bytes()
        self.assertEqual(self.texts(old), ["Before.", "Header", "Header", "Left", "Right", "After."])
        old_citations = [("¶4", "Left"), ("¶6", "After.")]

        new = self.capture(src)
        self.assertNotEqual(new, old)
        self.assertEqual(old.read_bytes(), old_bytes)
        self.assertEqual(self.texts(new), ["Before.", "Header", "Left", "Right", "After."])
        for at, quote in old_citations:
            self.assertEqual(self.cite(old, at, quote), [])
        self.assertEqual(self.cite(new, "¶3", "Left"), [])
        self.assertEqual(self.cite(new, "¶5", "After."), [])
        # Both captures share the source ID, so the catalogue keeps one entry.
        self.assertEqual(brainlib.read_frontmatter(old)["source_id"], brainlib.read_frontmatter(new)["source_id"])
        self.assertEqual(list(lr.read_catalogue("standards")), [brainlib.read_frontmatter(new)["source_id"]])
        # A rerun reuses the new capture rather than writing a third file.
        self.assertEqual(self.capture(src), new)
        self.assertEqual(sorted(path.name for path in old.parent.glob("*.md")), sorted([old.name, new.name]))
        self.assertEqual(old.read_bytes(), old_bytes)

    # Repeat runs

    def test_repeat_runs_create_no_files_and_no_catalogue_duplicates(self):
        scenarios = (
            ("current.docx", None, {}),
            ("reuses-v1.docx", (1, LEGACY_PARSER, legacy_docx_blocks), {}),
            ("reuses-v2.docx", (2, V2_PARSER, v2_docx_blocks), {}),
            ("slug.docx", (2, V2_PARSER, v2_docx_blocks), {"slug": "handbook"}),
        )
        for name, earlier, kwargs in scenarios:
            for key_set in (False, True):
                with self.subTest(name=name, key_set=key_set):
                    os.environ.pop("OPENAI_API_KEY", None)
                    src = self.make_docx(f"{'keyed-' if key_set else ''}{name}", self.plain_build)
                    kwargs = {**kwargs, "slug": f"{kwargs['slug']}-keyed"} if key_set and kwargs else kwargs
                    first = (self.capture(src, adapters=earlier_adapter(*earlier), **kwargs) if earlier
                             else self.capture(src, **kwargs))
                    if key_set:
                        os.environ["OPENAI_API_KEY"] = "offline-test"
                    self.assert_repeats_change_nothing(src, first, runs=3, **kwargs)
        self.assertEqual(len(self.captures()), 8)
        self.assertEqual(len(self.catalogue_ids()), 8)

    def test_repeat_cli_runs_over_a_folder_change_nothing(self):
        import subprocess

        folder = self.root / "incoming"
        folder.mkdir()
        plain = self.make_docx("plain.docx", self.plain_build)
        combined = self.make_xml_docx("combined.docx", self.combined_xml())
        for src in (plain, combined):
            src.rename(folder / src.name)
        # An earlier capture that still matches and one that no longer does.
        self.capture(folder / "plain.docx", adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        self.capture(folder / "combined.docx", adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))

        def run():
            result = subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "doc_to_raw.py"),
                                     "--workspace", str(self.root), "standards", str(folder)],
                                    capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        first = run()
        self.assertIn("already captured", first)
        self.assertIn("(same text and locators as local:python-docx:2)", first)
        self.assertEqual(first.count("wrote "), 1)
        after_first = self.library_files()
        for _ in range(2):
            again = run()
            self.assertEqual(again.count("already captured"), 2)
            self.assertNotIn("wrote ", again)
            self.assertEqual(self.library_files(), after_first)
        self.assertEqual(len(self.captures()), 3)
        self.assertEqual(sorted(self.catalogue_ids()), sorted(set(self.catalogue_ids())))

    # What counts as a match

    def test_changed_document_gets_a_new_capture_beside_the_old_one(self):
        def edition(text, author="Author"):
            def build(document):
                document.core_properties.author = author
                document.add_paragraph(text)
            return build

        src = self.make_docx("policy.docx", edition("Retain records for five years."))
        old = self.capture(src, slug="policy", adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        old_bytes = old.read_bytes()

        # New words in a new edition.
        self.make_docx("policy.docx", edition("Retain records for seven years."))
        revised = self.capture(src, slug="policy")
        self.assertNotEqual(revised, old)
        self.assertEqual(self.cite(revised, "¶2", "Retain records for seven years."), [])
        # New bytes with the same words: the capture records the input's hash, so it is also new.
        self.make_docx("policy.docx", edition("Retain records for seven years.", author="Editor"))
        resaved = self.capture(src, slug="policy")
        self.assertNotIn(resaved, (old, revised))
        self.assertEqual(self.blocks(resaved), self.blocks(revised))

        self.assertEqual(old.read_bytes(), old_bytes)
        self.assertEqual(self.cite(old, "¶2", "Retain records for five years."), [])
        self.assertIn("quote not at ¶2", self.cite(old, "¶2", "seven years")[0])
        # A slug keeps one source ID across editions.
        self.assertEqual(self.catalogue_ids(), ["doc-policy"])
        self.assertEqual(len(self.captures()), 3)
        self.assert_repeats_change_nothing(src, resaved, slug="policy")

        # Without a slug each input is its own source, listed once.
        unslugged = self.make_docx("manual.docx", edition("First words."))
        first = self.capture(unslugged, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        self.make_docx("manual.docx", edition("Second words."))
        second = self.capture(unslugged)
        self.assertNotEqual(second, first)
        ids = self.catalogue_ids()
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(set(ids)), 3)
        self.assert_repeats_change_nothing(unslugged, second)

    def test_changed_text_at_the_same_locators_gets_a_new_capture(self):
        src = self.make_xml_docx("insert.docx", para(run("Keep ") + inserted(run("added ")) + run("end.")))
        old = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        old_bytes = old.read_bytes()
        new = self.capture(src)
        self.assertNotEqual(new, old)
        old_blocks, new_blocks = self.blocks(old), self.blocks(new)
        self.assertEqual([label for label, _ in old_blocks], [label for label, _ in new_blocks])
        self.assertEqual((old_blocks[1][1], new_blocks[1][1]), ("Keep end.", "Keep added end."))
        self.assertEqual(old.read_bytes(), old_bytes)
        self.assertEqual(self.cite(old, "¶2", "Keep end."), [])
        self.assertEqual(self.cite(new, "¶2", "Keep added end."), [])
        self.assertIn("quote not at ¶2", self.cite(old, "¶2", "Keep added end.")[0])
        self.assert_repeats_change_nothing(src, new)

    def test_same_text_at_different_locators_gets_a_new_capture(self):
        def words(path):
            return " ".join(text for _, text in self.blocks(path)).split()

        # A deleted paragraph mark: the earlier reader split the sentence over two locators.
        src = self.make_xml_docx("joined.docx", para(run("One"), DELETED_MARK) + para(run(" sentence.")))
        split = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        joined = self.capture(src)
        self.assertNotEqual(joined, split)
        self.assertEqual(words(split), words(joined))
        self.assertEqual(self.texts(split)[1:3], ["One", "sentence."])
        self.assertEqual(self.cite(split, "¶3", "sentence."), [])
        self.assertEqual(self.cite(joined, "¶2", "One sentence."), [])
        self.assertEqual(self.cite(joined, "¶3", "After."), [])

        # Identical text in identical order, numbered differently by an earlier reader.
        def gapped(src, content):
            blocks = docs.docx_blocks(src, content).blocks
            return docs.CaptureResult([(f"¶{index + (index > 1)}", text) for index, (_, text) in
                                       enumerate(blocks, 1)], V2_PARSER)

        src = self.make_docx("numbered.docx", self.plain_build)
        shifted = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, gapped))
        current = self.capture(src)
        self.assertNotEqual(current, shifted)
        self.assertEqual(self.texts(shifted), self.texts(current))
        self.assertNotEqual([label for label, _ in self.blocks(shifted)], [label for label, _ in self.blocks(current)])
        self.assertEqual(self.cite(shifted, "¶3", "Plain body text."), [])
        self.assertEqual(self.cite(current, "¶2", "Plain body text."), [])
        self.assert_repeats_change_nothing(src, current)

    def test_a_model_pass_capture_never_reuses_a_local_capture(self):
        fitz = self.optional("pymupdf")
        # A text box sends the document through the Office model pass. A fake in-process provider (no network)
        # reads the rendered page as blank, so the text and locators equal the local reading, but the capture
        # is a model-pass capture and gets its own file.
        box = ('<w:r><w:pict xmlns:v="urn:schemas-microsoft-com:vml"><v:shape><v:textbox><w:txbxContent>'
               '<w:p><w:r><w:t>Box text</w:t></w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict></w:r>')
        src = self.make_xml_docx("boxed.docx", para(run("Body text.") + box))
        earlier = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        earlier_bytes = earlier.read_bytes()
        with fitz.open() as pdf:
            pdf.new_page()
            rendered = pdf.tobytes()
        os.environ["OPENAI_API_KEY"] = "offline-test"
        self.enterContext(patch.object(docs, "convert_office_pdf", return_value=rendered))
        self.enterContext(patch.object(docs.requests, "get")).return_value.status_code = 200
        blank = unittest.mock.Mock(return_value={"pages": [{"page": 1, "text": None}]})
        self.enterContext(patch.dict(docs.PROVIDERS, {"openai": blank}))

        current = self.capture(src)
        blank.assert_called_once()
        self.assertNotEqual(current, earlier)
        self.assertTrue(brainlib.read_frontmatter(current)["parser"].startswith(f"{docs.DOCX_PARSER}+model:openai:"))
        self.assertEqual(self.blocks(current), self.blocks(earlier))
        self.assertEqual(earlier.read_bytes(), earlier_bytes)
        self.assert_repeats_change_nothing(src, current)
        blank.assert_called_once()

    # Edited captures

    def test_edited_earlier_captures_are_never_reused(self):
        def merged(document):
            grid = document.add_table(rows=2, cols=2)
            grid.cell(0, 0).merge(grid.cell(0, 1)).text = "Header"
            grid.cell(1, 0).text, grid.cell(1, 1).text = "Left", "Right"

        def replace(old, new):
            def edit(path):
                data = path.read_bytes()
                self.assertEqual(data.count(old.encode()), 1)
                path.write_bytes(data.replace(old.encode(), new.encode()))
            return edit

        raw = lr.pub_dir("standards") / "raw"

        def unrecord(path):
            files = raw_guard.hashes.load(raw_guard.manifest(raw))
            del files[path.relative_to(raw).as_posix()]
            raw_guard.hashes.save(raw_guard.manifest(raw), files)

        cases = (
            # Hand-edited to read exactly like the new capture: the text matches, but the file is not the capture.
            ("edited to match", merged, (1, LEGACY_PARSER, legacy_docx_blocks),
             replace("**[¶2]** Header\n\n**[¶3]** Header\n\n**[¶4]** Left\n\n**[¶5]** Right\n\n**[¶6]** After.",
                     "**[¶2]** Header\n\n**[¶3]** Left\n\n**[¶4]** Right\n\n**[¶5]** After."), "changed"),
            ("text edited", self.plain_build, (2, V2_PARSER, v2_docx_blocks),
             replace("Plain body text.", "Edited body text."), "changed"),
            ("frontmatter edited", self.plain_build, (2, V2_PARSER, v2_docx_blocks),
             replace("kind: doc", "kind: document"), "changed"),
            ("hash not recorded", self.plain_build, (2, V2_PARSER, v2_docx_blocks), unrecord, "unrecorded"),
        )
        changed, unrecorded = {}, []
        for name, build, earlier, edit, state in cases:
            with self.subTest(name=name):
                src = self.make_docx(f"{name.replace(' ', '-')}.docx", build)
                old = self.capture(src, adapters=earlier_adapter(*earlier), changed=changed, unrecorded=unrecorded)
                edit(old)
                rel = old.relative_to(raw).as_posix()
                if state == "changed":
                    changed[rel] = "changed"
                else:
                    unrecorded.append(rel)
                edited_bytes = old.read_bytes()
                if name == "edited to match":
                    # Every locator and its text now equal the new reading; only the recorded hash tells them apart.
                    self.assertEqual(self.blocks(old), list(docs.docx_blocks(src, src.read_bytes()).blocks))
                new = self.capture(src, warning=f"{re.escape(old.name)}: earlier capture has no matching recorded "
                                                "hash; writing a new capture", changed=changed, unrecorded=unrecorded)
                self.assertNotEqual(new, old)
                self.assertEqual(brainlib.read_frontmatter(new)["parser"], docs.DOCX_PARSER)
                self.assertEqual(old.read_bytes(), edited_bytes)
                self.assert_cites(new)
                # The new capture is reused from now on; the edited file is not consulted again.
                self.assert_repeats_change_nothing(src, new, changed=changed, unrecorded=unrecorded)

    def test_an_edited_current_capture_stops_the_capture(self):
        src = self.make_docx("current.docx", self.plain_build)
        path = self.capture(src)
        path.write_bytes(path.read_bytes().replace(b"Plain body", b"Edited body"))
        edited = self.library_files()
        # The current capture's name is taken, so the tool refuses rather than writing beside it.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "existing capture has no matching recorded hash"):
                docs.capture("standards", src)
        self.assertEqual(self.library_files(), edited)

    def test_windows_line_endings_are_not_an_edit(self):
        # A Windows checkout can turn LF into CRLF; the recorded hash and the text comparison both allow it.
        src = self.make_docx("crlf.docx", self.plain_build)
        earlier = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
        earlier.write_bytes(earlier.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(self.capture(src), earlier)
        self.assertIn("same text and locators as local:python-docx:2", self.stdout)
        self.assert_cites(earlier)

        other = self.make_docx("crlf-current.docx", lambda document: document.add_paragraph("Only current."))
        current = self.capture(other)
        current.write_bytes(current.read_bytes().replace(b"\n", b"\r\n"))
        self.assert_repeats_change_nothing(other, current)



class ConcurrentAndInterruptedCaptures(DocxCaptureCase):
    """Runs at the same time share one capture, and a rerun finishes a run that stopped partway."""

    def setUp(self):
        super().setUp()
        self.context = multiprocessing.get_context("spawn")  # the same process start on every platform
        self.results = self.context.Queue()

    def start(self, src, hook=None, sync=None):
        process = self.context.Process(target=capture_in_process,
                                       args=(str(self.root), str(src), hook, sync, self.results))
        process.start()
        self.addCleanup(process.kill)
        return process

    def finish(self, *processes):
        for process in processes:
            process.join(timeout=120)
            self.assertFalse(process.is_alive(), "capture run did not finish")
        return [self.results.get(timeout=10) for process in processes if process.exitcode == 0]

    def crawl_lines(self, path):
        log = (lr.pub_dir("standards") / "crawl-log.md")
        rel = path.relative_to(self.root / "library").as_posix()
        text = log.read_text(encoding="utf-8") if log.exists() else ""
        return [line for line in text.splitlines() if f" fetched: library/{rel} (" in line]

    def manifest(self):
        return raw_guard.hashes.load(raw_guard.manifest(lr.pub_dir("standards") / "raw")) or {}

    def assert_one_finished_capture(self, path, source_id):
        # A single recorded capture with one catalogue entry and one crawl log line, and citations that resolve.
        raw = lr.pub_dir("standards") / "raw"
        self.assertEqual(raw_guard.unrecorded(raw), [])
        self.assertEqual(raw_guard.check(raw), {})
        self.assertIn(path.relative_to(raw).as_posix(), self.manifest())
        ids = self.catalogue_ids()
        self.assertEqual(len(ids), len(set(ids)), ids)
        self.assertEqual(ids.count(source_id), 1)
        self.assertEqual(len(self.crawl_lines(path)), 1)
        self.assert_cites(path)

    # Two runs at once

    def test_two_runs_that_read_at_once_share_one_capture(self):
        cases = (
            ("new.docx", self.plain_build, None),
            # Both runs compare against an earlier capture that still matches, so neither writes.
            ("earlier-matches.docx", self.plain_build, True),
            # The earlier capture differs, so both runs try to write the new capture.
            ("earlier-differs.docx", lambda document: self.add_xml(document, self.combined_xml()), True),
        )
        for name, build, earlier in cases:
            with self.subTest(name=name):
                src = self.make_docx(name, build)
                old = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks)) if earlier else None
                old_bytes = old.read_bytes() if old else None
                barrier = self.context.Barrier(2)
                first, second = self.start(src, "read, then wait for the other run", barrier), \
                    self.start(src, "read, then wait for the other run", barrier)
                results = self.finish(first, second)
                self.assertEqual([status for status, _, _ in results], ["ok", "ok"], results)
                paths = {pathlib.Path(path) for _, path, _ in results}
                self.assertEqual(len(paths), 1)
                path = paths.pop()
                output = "".join(out for _, _, out in results)
                if name == "earlier-matches.docx":
                    self.assertEqual(path, old)
                    self.assertEqual(output.count("already captured"), 2)
                else:
                    self.assertNotEqual(path, old)
                    self.assertEqual((output.count("wrote "), output.count("already captured")), (1, 1))
                if old:
                    self.assertEqual(old.read_bytes(), old_bytes)
                    self.assert_cites(old)
                self.assert_one_finished_capture(path, brainlib.read_frontmatter(path)["source_id"])
                self.assert_repeats_change_nothing(src, path)

    def test_a_run_that_arrives_mid_write_waits_for_the_finished_capture(self):
        src = self.make_docx("arrives.docx", self.plain_build)
        sync = {"written": self.context.Event(), "release": self.context.Event()}
        writer = self.start(src, "pause before the hash", sync)
        self.assertTrue(sync["written"].wait(timeout=60))
        capture = next((lr.pub_dir("standards") / "raw" / "doc").glob("*.md"))
        self.assertNotIn(capture.relative_to(lr.pub_dir("standards") / "raw").as_posix(), self.manifest())
        waiting = self.context.Event()
        reader = self.start(src, "signal at the capture lock", waiting)
        # The second run reaches the capture's lock while the first run holds it, and waits there.
        self.assertTrue(waiting.wait(timeout=60), "the second run never reached the capture's lock")
        time.sleep(0.5)
        self.assertTrue(reader.is_alive())
        sync["release"].set()
        results = self.finish(writer, reader)
        self.assertEqual([status for status, _, _ in results], ["ok", "ok"], results)
        self.assertEqual({pathlib.Path(path) for _, path, _ in results}, {capture})
        output = "".join(out for _, _, out in results)
        self.assertEqual((output.count("wrote "), output.count("already captured")), (1, 1))
        self.assert_one_finished_capture(capture, brainlib.read_frontmatter(capture)["source_id"])

    def test_runs_finishing_the_same_capture_log_it_once(self):
        src = self.make_docx("logged.docx", self.plain_build)
        sync = {"written": self.context.Event(), "release": self.context.Event()}
        writer = self.start(src, "pause before the crawl log line", sync)
        self.assertTrue(sync["written"].wait(timeout=60))
        capture, = self.captures()
        self.assertEqual(self.crawl_lines(capture), [])
        # The capture is recorded, so a second run reuses it and finishes the same crawl log step.
        waiting = self.context.Event()
        reader = self.start(src, "signal at the crawl log step", waiting)
        self.assertTrue(waiting.wait(timeout=60), "the second run never reached the crawl log step")
        time.sleep(0.5)
        self.assertTrue(reader.is_alive(), "the second run didn't wait for the crawl log lock")
        sync["release"].set()
        results = self.finish(writer, reader)
        self.assertEqual([status for status, _, _ in results], ["ok", "ok"], results)
        self.assert_one_finished_capture(capture, brainlib.read_frontmatter(capture)["source_id"])

    def test_many_cli_runs_at_once_share_one_capture_per_document(self):
        import subprocess

        folder = self.root / "incoming"
        folder.mkdir()
        for name, build in (("plain.docx", self.plain_build),
                            ("combined.docx", lambda document: self.add_xml(document, self.combined_xml())),
                            ("merged.docx", lambda document: document.add_table(rows=1, cols=2).cell(0, 0)
                             .merge(document.tables[-1].cell(0, 1)).add_paragraph("Merged"))):
            self.make_docx(name, build).rename(folder / name)
        command = [sys.executable, "-X", "utf8", "-I", str(TOOLS / "doc_to_raw.py"),
                   "--workspace", str(self.root), "standards", str(folder)]
        runs = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
                for _ in range(4)]
        outputs = [run.communicate(timeout=120) for run in runs]
        self.assertEqual([run.returncode for run in runs], [0] * 4, outputs)
        stdout = "".join(out for out, _ in outputs)
        self.assertEqual((stdout.count("wrote "), stdout.count("already captured")), (3, 9))
        captures = self.captures()
        self.assertEqual(len(captures), 3)
        for path in captures:
            self.assert_one_finished_capture(path, brainlib.read_frontmatter(path)["source_id"])

    # A run that stops partway

    def test_a_stopped_run_is_finished_by_the_next_run(self):
        steps = ("stop before the hash", "stop before the catalogue", "stop before the crawl log")
        for step in steps:
            with self.subTest(step=step):
                src = self.make_xml_docx(f"{step.replace(' ', '-')}.docx", self.combined_xml())
                # An earlier capture that no longer matches, so the stopped run was writing a new one.
                old = self.capture(src, adapters=earlier_adapter(2, V2_PARSER, v2_docx_blocks))
                old_bytes = old.read_bytes()
                stopped = self.start(src, step)
                self.assertEqual(self.finish(stopped), [])
                self.assertEqual(stopped.exitcode, STOPPED)
                path = next(path for path in self.captures() if path != old and step.replace(" ", "-") in path.name)
                stopped_bytes = path.read_bytes()
                front = brainlib.read_frontmatter(path)
                self.assertEqual(str(front["captured"]), STOPPED_DATE)
                rel = path.relative_to(lr.pub_dir("standards") / "raw").as_posix()
                # What the stopped run left undone.
                self.assertEqual(rel in self.manifest(), step != "stop before the hash")
                self.assertEqual(self.catalogue_ids().count(front["source_id"]), 1)  # listed by the earlier capture
                self.assertEqual(self.crawl_lines(path), [])

                finished = self.capture(src)  # the helper then checks every capture is recorded and unchanged
                self.assertEqual(finished, path)
                self.assertIn("already captured", self.stdout)
                self.assertEqual("(finished an interrupted capture)" in self.stdout, step == "stop before the hash")
                self.assertEqual(path.read_bytes(), stopped_bytes)
                self.assertEqual(old.read_bytes(), old_bytes)
                self.assert_cites(old)
                self.assert_one_finished_capture(path, front["source_id"])
                self.assert_order(path, self.COMBINED)
                self.assert_repeats_change_nothing(src, path)

    def test_a_run_stopped_mid_write_leaves_no_capture_and_the_rerun_writes_it(self):
        src = self.make_docx("mid-write.docx", self.plain_build)
        stopped = self.start(src, "stop mid-write")
        self.finish(stopped)
        self.assertEqual(stopped.exitcode, STOPPED)
        folder = lr.pub_dir("standards") / "raw" / "doc"
        self.assertEqual(self.captures(), [])
        staging = list(folder.glob(".*.tmp"))
        self.assertEqual(len(staging), 1)
        self.assertEqual(raw_guard.unrecorded(lr.pub_dir("standards") / "raw"), [])  # hidden, so not a capture
        path = self.capture(src)
        self.assertIn("wrote ", self.stdout)
        self.assertEqual(list(folder.glob(".*.tmp")), [])
        self.assert_one_finished_capture(path, brainlib.read_frontmatter(path)["source_id"])
        self.assert_repeats_change_nothing(src, path)

    def test_a_stopped_capture_that_no_longer_matches_is_left_alone(self):
        raw = lr.pub_dir("standards") / "raw"
        src = self.make_docx("edited-after-stop.docx", self.plain_build)
        stopped = self.start(src, "stop before the hash")
        self.finish(stopped)
        self.assertEqual(stopped.exitcode, STOPPED)
        path, = self.captures()
        rel = path.relative_to(raw).as_posix()
        path.write_bytes(path.read_bytes().replace(b"Plain body text.", b"Edited body text."))
        before = self.library_files()
        # An unrecorded file that isn't exactly this run's capture may be anything, so the run refuses to use it.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "has no recorded hash and differs from this reading"):
                docs.capture("standards", src)
        # filelock removes its .lock file on release on Windows but not on POSIX, so compare without lock files.
        unlocked = lambda files: {name: data for name, data in files.items() if not name.endswith(".lock")}
        self.assertEqual(unlocked(self.library_files()), unlocked(before))
        self.assertEqual(raw_guard.unrecorded(raw), [rel])

        # A changed document is a new input with its own capture; the stopped one stays as it was.
        self.make_docx("edited-after-stop.docx", lambda document: document.add_paragraph("A new edition."))
        new = self.capture(src, unrecorded=[rel])
        self.assertNotEqual(new, path)
        self.assertEqual(self.library_files()[f"standards/raw/{rel}"], before[f"standards/raw/{rel}"])
        self.assert_repeats_change_nothing(src, new, unrecorded=[rel])

    def test_a_deleted_capture_is_only_restored_with_its_recorded_hash(self):
        src = self.make_docx("deleted.docx", self.plain_build)
        with patch.object(docs, "capture_date", return_value=STOPPED_DATE):
            path = self.capture(src)
        original = path.read_bytes()
        recorded = self.manifest()
        path.unlink()
        # A later day's capture would not match the recorded hash, so the tool refuses to write it.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "recorded capture is missing"):
                docs.capture("standards", src)
        self.assertFalse(path.exists())
        self.assertEqual(self.manifest(), recorded)
        # The same bytes restore it exactly.
        with patch.object(docs, "capture_date", return_value=STOPPED_DATE):
            self.assertEqual(self.capture(src), path)
        self.assertEqual(path.read_bytes(), original)
        self.assert_one_finished_capture(path, brainlib.read_frontmatter(path)["source_id"])

        # A hash recorded from a Windows checkout (CRLF bytes) restores the same capture too.
        raw = lr.pub_dir("standards") / "raw"
        name = path.relative_to(raw).as_posix()
        raw_guard.hashes.save(raw_guard.manifest(raw), {
            **self.manifest(), name: hashlib.sha256(original.replace(b"\n", b"\r\n")).hexdigest()})
        path.unlink()
        with patch.object(docs, "capture_date", return_value=STOPPED_DATE):
            self.assertEqual(self.capture(src), path)
        self.assertEqual(path.read_bytes(), original)

if __name__ == "__main__":
    unittest.main()
