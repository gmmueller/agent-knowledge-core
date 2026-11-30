"""Offline document fixtures and citation checks."""
import hashlib
import importlib
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import yaml

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import brainlib
import check_wiki
import doc_to_raw as docs
import library_raw as lr
import raw_guard


class DocumentCapture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name).resolve()
        self.brain = self.root / "reference"
        brainlib.write_text(self.brain / "brain.md", "---\nkind: topic\nevidence_model: reference\n---\n")
        lr.init(self.root)

    def optional(self, name):
        try:
            return importlib.import_module(name)
        except ImportError:
            self.skipTest(f"{name} is not installed")

    def capture(self, src, expected):
        path = docs.capture("standards", src)
        front = brainlib.read_frontmatter(path)
        self.assertEqual(front["source_sha256"], hashlib.sha256(src.read_bytes()).hexdigest())
        self.assertTrue(front["parser"].startswith("local:"))
        self.assertIn(front["source_id"], lr.read_catalogue("standards"))
        raw = lr.pub_dir("standards") / "raw"
        self.assertEqual(raw_guard.unrecorded(raw), [])
        self.assertEqual(raw_guard.check(raw), {})
        rel = path.relative_to(self.root).as_posix()
        for label, quote in expected:
            with self.subTest(label=label):
                cite = check_wiki.CITE.fullmatch(f"[[{rel}]] @ {label}")
                self.assertIsNotNone(cite)
                errors = []
                check_wiki.check_cite(self.brain, *cite.groups(), quote, "fixture", errors)
                self.assertEqual(errors, [])
        return path, rel

    def test_pdf_uses_text_layer_and_warns_for_empty_page(self):
        pypdf = self.optional("pypdf")
        fitz = self.optional("fitz")
        src = self.root / "handbook.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 72), "Confirm the setting.")
            pdf.new_page()
            pdf.save(src)
        with patch.object(docs, "which", return_value=None), patch.object(docs.sys, "stderr") as stderr:
            path, rel = self.capture(src, [("p. 1", "Confirm the setting."), ("p. 2", None)])
        self.assertIn("no extractable text", "".join(call.args[0] for call in stderr.write.call_args_list))
        self.assertEqual(len(pypdf.PdfReader(src).pages), 2)
        errors = []
        check_wiki.check_cite(self.brain, rel, "p. 2", "Confirm the setting.", "fixture", errors)
        self.assertIn("quote not at p. 2", errors[0])
        self.assertEqual(brainlib.read_frontmatter(path)["parser"], "local:pypdf")

    def test_pdf_only_ocr_pages_without_text(self):
        fitz = self.optional("fitz")
        self.optional("pypdf")
        src = self.root / "scan.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 72), "Use the text layer.")
            pdf.new_page()
            pdf.save(src)
        with patch.object(docs, "which", return_value="tesseract"), \
                patch.object(docs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"Scanned page.")) as ocr:
            path, _ = self.capture(src, [("p. 1", "Use the text layer."), ("p. 2", "Scanned page.")])
        ocr.assert_called_once()
        self.assertTrue(ocr.call_args.kwargs["input"].startswith(b"\x89PNG"))
        self.assertEqual(brainlib.read_frontmatter(path)["parser"], "local:pypdf+tesseract")

    def test_docx_paragraphs_and_table(self):
        docx = self.optional("docx")
        src = self.root / "manual.docx"
        document = docx.Document()
        document.add_paragraph("First paragraph.")
        document.add_table(rows=1, cols=1).cell(0, 0).text = "Table text."
        document.add_paragraph("Last paragraph.")
        document.save(src)
        self.capture(src, [("¶ 1", "First paragraph."), ("¶2", "Table text."), ("¶3", "Last paragraph.")])

    def test_pptx_uses_exact_slide(self):
        pptx = self.optional("pptx")
        src = self.root / "slides.pptx"
        presentation = pptx.Presentation()
        for title in ("First slide.", "Second slide."):
            presentation.slides.add_slide(presentation.slide_layouts[0]).shapes.title.text = title
        presentation.save(src)
        _, rel = self.capture(src, [("slide 1", "First slide."), ("slide 2", "Second slide.")])
        errors = []
        check_wiki.check_cite(self.brain, rel, "slide 1", "Second slide.", "fixture", errors)
        check_wiki.check_cite(self.brain, rel, "slide 3", None, "fixture", errors)
        self.assertIn("quote not at slide 1", errors[0])
        self.assertIn("no block 'slide 3'", errors[1])
        answers = self.root / "answers.md"
        brainlib.write_text(answers, f'"Second slide." ([[{rel}]] @ slide 1)\n')
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "verify_eval_quotes.py"),
                                 "--brain", str(self.brain), str(answers)],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("quote not at slide 1", result.stdout)

    def test_pptx_chart_values_are_citable_at_the_slide(self):
        pptx = self.optional("pptx")
        from pptx.chart.data import ChartData
        from pptx.enum.chart import XL_CHART_TYPE

        src = self.root / "fruit.pptx"
        presentation = pptx.Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        data = ChartData()
        data.categories = ["Spring", "Summer", "Autumn"]
        data.add_series("pears", (12.5, None, 0))
        chart = slide.shapes.add_chart(
            XL_CHART_TYPE.BAR_CLUSTERED, 0, 0, presentation.slide_width, presentation.slide_height, data,
        ).chart
        chart.chart_title.text_frame.text = "quarterly sales"
        presentation.save(src)

        path, _ = self.capture(src, [("slide 1", "quarterly sales"), ("slide 1", "pears"),
                                     ("slide 1", "Spring: 12.5"), ("slide 1", "Autumn: 0.0")])
        self.assertNotIn("Summer:", path.read_text(encoding="utf-8"))

    def test_pptx_chart_dates_and_category_levels_keep_their_meaning(self):
        pptx = self.optional("pptx")
        import datetime
        from pptx.chart.data import ChartData
        from pptx.enum.chart import XL_CHART_TYPE

        src = self.root / "trend.pptx"
        presentation = pptx.Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        charts = []
        for name, values in (("visits", (10, 20)), ("trips", (10, 20)), ("depth", (30, 40))):
            dated = ChartData()
            dated.categories = [datetime.date(2025, 1, 1), datetime.date(2025, 2, 1)]
            dated.add_series(name, values)
            charts.append(slide.shapes.add_chart(XL_CHART_TYPE.LINE, 0, 0, 100, 100, dated).chart)
        for chart, format_code in ((charts[0], "mmm"), (charts[2], r"0\m")):  # an escaped m is a unit
            for code in chart._chartSpace.xpath(".//c:cat//c:formatCode"):
                code.text = format_code
        # The same serials in the 1904 date system name dates four years later.
        charts[1]._chartSpace.xpath("c:date1904")[0].attrib.pop("val", None)
        levels = ChartData()
        for year in ("2025", "2026"):
            levels.add_category(year).add_sub_category("Q1")
        levels.add_category("2027").add_sub_category("Q1")
        levels.add_series("orders", (10, 30, 50))
        chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, 100, 100, levels).chart
        # A blank category cell leaves no cached point, so later values must keep their own labels.
        for point in chart._chartSpace.xpath(".//c:cat//c:lvl[1]/c:pt[@idx='1']"):
            point.getparent().remove(point)
        presentation.save(src)

        path, _ = self.capture(src, [("slide 1", "2025-01-01: 10.0"), ("slide 1", "2025-02-01: 20.0"),
                                     ("slide 1", "2029-01-02: 10.0"), ("slide 1", "2025 / Q1: 10.0"),
                                     ("slide 1", "2027 / Q1: 50.0"),
                                     ("slide 1", "45658.0: 30.0")])
        self.assertNotIn("2027 / Q1: 30.0", path.read_text(encoding="utf-8"))

    def test_pptx_unreadable_chart_series_skip_only_that_chart(self):
        pptx = self.optional("pptx")
        from pptx.chart.data import ChartData
        from pptx.enum.chart import XL_CHART_TYPE

        src = self.root / "volumes.pptx"
        presentation = pptx.Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[5])
        slide.shapes.title.text = "Volume by season"
        data = ChartData()
        data.categories = ["Spring", "Summer"]
        data.add_series("apples", (3, 4))
        chart = slide.shapes.add_chart(XL_CHART_TYPE.AREA, 0, 0, 100, 100, data).chart
        # python-pptx reads 3D area plots but not their series; it can't write one, so retag the plot.
        chart.plots[0]._element.tag = chart.plots[0]._element.tag.replace("areaChart", "area3DChart")
        blank = ChartData()
        blank.categories = ["Spring", "Summer"]
        blank.add_series("pears", ("", 7))  # python-pptx can't read the empty cached value back
        slide.shapes.add_chart(XL_CHART_TYPE.LINE, 0, 0, 100, 100, blank)
        presentation.save(src)

        path, _ = self.capture(src, [("slide 1", "Volume by season")])
        self.assertNotIn("Spring:", path.read_text(encoding="utf-8"))

    def test_xlsx_cells_and_quoted_sheet_names(self):
        openpyxl = self.optional("openpyxl")
        src = self.root / "budget.xlsx"
        workbook = openpyxl.Workbook()
        workbook.active["A1"] = 0
        workbook.create_sheet("Team's Budget")["B2"] = "=Sheet!A1+5"
        workbook.save(src)
        _, rel = self.capture(src, [("Sheet!A1", "0"), ("'Team''s Budget'!B2", "=Sheet!A1+5")])
        errors = []
        check_wiki.check_cite(self.brain, rel, "Sheet!A1", "=Sheet!A1+5", "fixture", errors)
        self.assertIn("quote not at Sheet!A1", errors[0])

    def test_text_markdown_and_html_paragraphs(self):
        self.optional("bs4")
        fixtures = {"notes.txt": "First line.\n\nSecond line.",
                    "notes.md": "# Heading\n\nSecond line.",
                    "notes.html": "<head><title>Hidden</title></head><section>"
                                  "<p>First <b>line.</b></p><p>Second line.</p></section><script>Hidden</script>"}
        for name, content in fixtures.items():
            with self.subTest(name=name):
                src = self.root / name
                src.write_text(content, encoding="utf-8")
                path, _ = self.capture(src, [("¶1", "# Heading" if name.endswith(".md") else "First line."),
                                             ("¶2", "Second line.")])
                self.assertNotIn("Hidden", path.read_text(encoding="utf-8"))

    def test_model_and_local_are_distinct_immutable_captures(self):
        src = self.root / "guide.txt"
        src.write_text("Local extraction.", encoding="utf-8")
        command = self.root / "parser.py"
        command.write_text("import json, pathlib, sys\n"
                           "assert pathlib.Path(sys.argv[1]).read_bytes() == b'Local extraction.'\n"
                           "print(json.dumps({'blocks': [{'at': '\\u00b6 1', 'text': 'Model extraction.'}]}))\n",
                           encoding="utf-8")
        brainlib.write_text(self.root / "workspace.yaml", yaml.safe_dump(
            {"doc_parser": {"command": [sys.executable, "-I", str(command)], "model": "fake-model"}}))
        model = docs.model_config(self.root)
        local = docs.capture("standards", src, slug="guide-v1")
        parsed = docs.capture("standards", src, config=model, slug="guide-v1")
        self.assertNotEqual(parsed, local)
        self.assertIn("Model extraction.", parsed.read_text(encoding="utf-8"))
        front = brainlib.read_frontmatter(parsed)
        self.assertEqual(front["parser"], "model:fake-model")
        self.assertEqual(front["source_id"], brainlib.read_frontmatter(local)["source_id"])
        with patch.object(docs, "model_blocks", side_effect=AssertionError("parser should not run again")):
            self.assertEqual(parsed, docs.capture("standards", src, config=model, slug="guide-v1"))
        self.assertIn("Local extraction.", local.read_text(encoding="utf-8"))

    def test_invalid_model_locators_rejected(self):
        src = self.root / "data.xlsx"
        payload = {"blocks": [{"at": "sheet 1 row 2", "text": "A row."}]}
        with patch.object(docs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload))):
            self.assertEqual(docs.model_blocks(src, (["parser"], "fake"))[0], [("sheet 1 row 2", "A row.")])
            self.assertIsNotNone(check_wiki.CITE.fullmatch("[[library/standards/raw/data]] @ sheet 1 row 2"))
        payload["blocks"].append({"at": "sheet 1 row 2", "text": "Duplicate."})
        with patch.object(docs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(payload))):
            with self.assertRaisesRegex(ValueError, "duplicate"):
                docs.model_blocks(src, (["parser"], "fake"))

    def run_capture(self, *args):
        return subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "doc_to_raw.py"),
                               "--workspace", str(self.root), "standards", *map(str, args)],
                              capture_output=True, text=True, encoding="utf-8")

    def write_command(self, name, payload):
        script = self.root / f"{name}.py"
        brainlib.write_text(script, "import pathlib, sys\n"
                            "source = pathlib.Path(sys.argv[1])\n"
                            "assert source.is_absolute() and source.is_file()\n"
                            f"print({json.dumps(payload)!r})\n")
        return [sys.executable, "-I", str(script)]

    def write_adapter(self, name, extensions, text, *, output=None, **settings):
        payload = {"blocks": [{"at": "¶1", "text": text}], **(output or {})}
        command = self.write_command(name, payload)
        path = self.root / "capture-adapters" / name / "adapter.yaml"
        brainlib.write_text(path, yaml.safe_dump(dict(kind="command", version=1, extensions=extensions,
                                                      command=command) | settings))
        return path

    def test_folder_cli_captures_text_and_builtin_files(self):
        brainlib.write_text(self.root / "inputs" / "nested" / "guide.md", "A guide.")
        brainlib.write_text(self.root / "inputs" / "notes.log", "A log entry.")
        result = self.run_capture(self.root / "inputs")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(lr.read_catalogue("standards")), 2)
        self.assertIn("fetched:", (lr.pub_dir("standards") / "crawl-log.md").read_text(encoding="utf-8"))

    def test_csv_uses_text_default(self):
        src = self.root / "fruit.csv"
        src.write_bytes(b"\xef\xbb\xbffruit,count\r\npear,2\r\n\r\napple,3")
        path, _ = self.capture(src, [("¶1", "fruit,count pear,2"), ("¶2", "apple,3")])
        front = brainlib.read_frontmatter(path)
        self.assertEqual((front["parser"], front["adapter"], front["adapter_version"]), ("local:text", "text", 1))
        self.assertTrue(path.stem.endswith(hashlib.sha256(b"local:text").hexdigest()[:12]))
        self.assertNotIn("items", front)

    def test_text_default_cannot_reuse_a_builtin_capture_with_the_same_slug(self):
        builtin = self.root / "sample.txt"
        unmatched = builtin.with_suffix(".dat")
        for path in (builtin, unmatched):
            path.write_bytes(b"sample\0")
        docs.capture("standards", builtin, slug="sample")
        with self.assertRaisesRegex(ValueError, "binary file with no capture adapter"):
            docs.capture("standards", unmatched, slug="sample")
        unmatched.write_bytes(b"\0" * (1 << 20))
        with patch.object(pathlib.Path, "read_bytes", side_effect=AssertionError("read the whole binary")):
            with self.assertRaisesRegex(ValueError, "binary file with no capture adapter"):
                docs.capture("standards", unmatched, slug="sample")

    def test_binary_refusal_continues_folder_scan(self):
        inputs = self.root / "inputs"
        brainlib.write_text(inputs / "later.log", "Still captured.")
        (inputs / "first.dat").write_bytes(b"binary\0")
        (inputs / "invalid.dat").write_bytes(b"\xff")
        result = self.run_capture(inputs)
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertEqual(result.stderr.splitlines(), [
            "refused first.dat: binary file with no capture adapter",
            "refused invalid.dat: binary file with no capture adapter",
        ])
        captures = list((lr.pub_dir("standards") / "raw" / "doc").glob("*.md"))
        self.assertEqual([brainlib.read_frontmatter(path)["file"] for path in captures], ["later.log"])
        result = self.run_capture(inputs / "first.dat", "--slug", "binary")
        self.assertEqual(result.returncode, 3, result.stderr)
        self.assertFalse(list((lr.pub_dir("standards") / "raw" / "doc").glob("doc-binary-*.md")))

    def test_workspace_adapter_overrides_builtin_and_versions_the_capture(self):
        src = self.root / "guide.TXT"
        brainlib.write_text(src, "Built-in text.")
        settings = self.write_adapter("guide", [".txt"], "Adapter text.", version="1", model="example")
        capture = docs.capture("standards", src)
        front = brainlib.read_frontmatter(capture)
        self.assertEqual((front["adapter"], front["adapter_version"], front["parser"]), ("guide", "1", "model:example"))
        self.assertIn("Adapter text.", capture.read_text(encoding="utf-8"))
        self.assertEqual(capture, docs.capture("standards", src))
        brainlib.write_text(settings, yaml.safe_dump(brainlib.load_yaml(settings) | {"version": "2"}))
        self.assertNotEqual(capture, docs.capture("standards", src))

    def test_workspace_adapter_order_and_content_check(self):
        self.write_adapter("z-general", [".dat"], "General data.")
        self.write_adapter("a-tagged", [".dat"], "Tagged data.", content_check="(?m)^tag")
        tagged = self.root / "tagged.dat"
        tagged.write_bytes(b"tag\0\xff")
        late_tag = self.root / "late.dat"
        late_tag.write_bytes(b"x" * 65536 + b"\ntag")
        self.assertEqual(brainlib.read_frontmatter(docs.capture("standards", tagged))["adapter"], "a-tagged")
        self.assertEqual(brainlib.read_frontmatter(docs.capture("standards", late_tag))["adapter"], "z-general")

    def test_legacy_model_cli_uses_old_key_and_frontmatter(self):
        src = self.root / "guide.txt"
        brainlib.write_text(src, "Built-in text.")
        self.write_adapter("guide", [".txt"], "Workspace adapter text.")
        command = self.write_command("model", {"blocks": [{"at": "¶ 1", "text": "Model text."}],
                                               "items": [{"label": "Guide", "at": "¶1"}]})
        brainlib.write_text(self.root / "workspace.yaml", yaml.safe_dump(
            {"doc_parser": {"command": command, "model": "sample"}}))
        result = self.run_capture(src, "--backend", "model", "--slug", "guide-v1")
        self.assertEqual(result.returncode, 0, result.stderr)
        parser_hash = hashlib.sha256(json.dumps((command, "sample")).encode("utf-8")).hexdigest()[:12]
        source_hash = hashlib.sha256(src.read_bytes()).hexdigest()[:12]
        path = lr.pub_dir("standards") / "raw" / "doc" / f"doc-guide-v1-{source_hash}-{parser_hash}.md"
        self.assertIn("Model text.", path.read_text(encoding="utf-8"))
        front = brainlib.read_frontmatter(path)
        self.assertEqual(front["parser"], "model:sample")
        self.assertFalse({"adapter", "adapter_version", "items"} & front.keys())

    def test_workspace_command_items_and_warnings(self):
        src = self.root / "fruit.dat"
        brainlib.write_text(src, "Sample data.")
        self.write_adapter("fruit", [".dat"], "Sample row.", output={
            "items": [{"label": "Sample", "at": "¶ 1"}],
            "warnings": ["Some rows are empty."],
        })
        result = self.run_capture(src)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr.splitlines(), ["warning: fruit.dat: Some rows are empty."])
        raw = lr.pub_dir("standards") / "raw"
        path, = (raw / "doc").glob("*.md")
        self.assertEqual(brainlib.read_frontmatter(path)["items"], [{"label": "Sample", "at": "¶1"}])
        self.assertEqual(raw_guard.check(raw), {})

    def test_invalid_workspace_items_are_rejected(self):
        src = self.root / "fruit.dat"
        brainlib.write_text(src, "Sample data.")
        self.write_adapter("fruit", [".dat"], "Sample row.", output={"items": [{"label": "Sample", "at": "¶2"}]})
        with self.assertRaisesRegex(ValueError, "unknown block"):
            docs.capture("standards", src)
        self.assertFalse(list((lr.pub_dir("standards") / "raw" / "doc").glob("*.md")))

    def test_invalid_workspace_configuration_names_the_file(self):
        src = self.root / "fruit.dat"
        brainlib.write_text(src, "Sample data.")
        settings = self.write_adapter("fruit", [".dat"], "Parsed data.", content_check="[")
        result = self.run_capture(src)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"{settings}:", result.stderr)

    def write_agent(self, name="recipe", **settings):
        folder = self.root / "capture-adapters" / name
        brainlib.write_text(folder / "adapter.yaml", yaml.safe_dump(
            dict(kind="agent", version=1, provider="openai", model="example", extensions=[".recipe"]) | settings))
        instructions = folder / "instructions.md"
        brainlib.write_text(instructions, "Copy the ingredient lines.")
        return instructions

    def fake_provider(self, blocks, items):
        self.enterContext(patch.dict(os.environ, {"OPENAI_API_KEY": "example-key"}))
        fake = unittest.mock.Mock(return_value={"blocks": blocks, "items": items})
        self.enterContext(patch.dict(docs.PROVIDERS, {"openai": fake}))
        return fake

    def test_agent_capture_records_items_and_reuses_capture_until_instructions_change(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"ingredient: pear\n")
        instructions = self.write_agent()
        fake = self.fake_provider([{"at": "¶ 1", "text": "ingredient: pear"}],
                                  [{"label": "pear", "at": "¶ 1"}])
        path = docs.capture("standards", src)
        front = brainlib.read_frontmatter(path)
        self.assertEqual((front["adapter"], front["adapter_version"], front["parser"]),
                         ("recipe", 1, "model:openai:example"))
        self.assertEqual(front["items"], [{"label": "pear", "at": "¶1"}])
        self.assertNotIn("untraced", front)
        self.assertIn("**[¶1]** (model reading) ingredient: pear", path.read_text(encoding="utf-8"))
        self.assertEqual(path, docs.capture("standards", src))
        fake.assert_called_once_with("example", instructions.read_text(encoding="utf-8"),
                                     file_name="pear.recipe", content=src.read_bytes(), text="ingredient: pear\n")
        brainlib.write_text(instructions, "Copy the ingredient lines in order.")
        self.assertNotEqual(path, docs.capture("standards", src))
        self.assertEqual(fake.call_count, 2)

    def test_agent_trace_and_count_checks_use_the_next_matching_code_adapter(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"recipe\n")
        self.write_agent(count_check=r"(?m)^ingredient:\s+\w+")
        self.write_agent("s-model")
        self.write_adapter("z-code", [".recipe"], "ingredient:  pear\ningredient:\n apple")
        reading = "ingredient: pear".upper()
        fake = self.fake_provider([{"at": "¶1", "text": reading},
                                   {"at": "¶2", "text": "ingredient: plum"}],
                                  [{"label": "pear", "at": "¶1"}])
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            path = docs.capture("standards", src)
        self.assertEqual(stderr.getvalue().splitlines(), [
            "warning: pear.recipe: recipe returned untraced blocks: ¶2",
            "warning: pear.recipe: recipe returned 1 items; count check expected 2",
        ])
        self.assertEqual(brainlib.read_frontmatter(path)["untraced"], ["¶2"])
        self.assertIn(f"**[¶1]** (model reading) {reading}", path.read_text(encoding="utf-8"))
        self.assertIn("**[¶2]** (model reading, untraced) ingredient: plum", path.read_text(encoding="utf-8"))
        rel = path.relative_to(self.root).as_posix()
        for at, quote in (("¶1", reading), ("¶2", "ingredient: plum")):
            errors = []
            check_wiki.check_cite(self.brain, rel, at, quote, "fixture", errors)
            self.assertEqual(len(errors), 1)
        fake.assert_called_once()

    def test_agent_item_labels_do_not_count_as_quote_sources(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"recipe\n")
        self.write_agent()
        label = "a ripe pear picked in late autumn"
        self.fake_provider([{"at": "¶1", "text": "recipe"}], [{"label": label, "at": "¶1"}])
        docs.capture("standards", src)
        answers = self.root / "answers.md"
        brainlib.write_text(answers, f'"{label}"\n')
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "verify_eval_quotes.py"),
                                 "--brain", str(self.brain), str(answers)],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("1 not found", result.stdout)

    def test_agent_recaptures_when_the_api_endpoint_changes(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"recipe\n")
        self.write_agent()
        fake = self.fake_provider([{"at": "¶1", "text": "recipe"}], [])
        first = docs.capture("standards", src)
        os.environ["OPENAI_BASE_URL"] = "https://example.invalid/v1"
        self.assertNotEqual(docs.capture("standards", src), first)
        self.assertEqual(fake.call_count, 2)

    def test_agent_recaptures_when_the_trace_adapter_changes(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"recipe\n")
        self.write_agent()
        self.write_adapter("z-code", [".recipe"], "ingredient: apple")
        fake = self.fake_provider([{"at": "¶1", "text": "ingredient: pear"}], [])
        with patch("sys.stderr", new_callable=io.StringIO):
            first = docs.capture("standards", src)
            self.write_adapter("z-code", [".recipe"], "ingredient: pear", version=2)
            second = docs.capture("standards", src)
        self.assertNotEqual(first, second)
        self.assertEqual(brainlib.read_frontmatter(first)["untraced"], ["¶1"])
        self.assertNotIn("untraced", brainlib.read_frontmatter(second))
        self.assertEqual(fake.call_count, 2)

    def test_agent_page_blocks_trace_only_to_their_own_page(self):
        self.optional("pypdf")
        fitz = self.optional("fitz")
        src = self.root / "pear.pdf"
        with fitz.open() as pdf:
            pdf.new_page().insert_text((72, 72), "ingredient: pear")
            pdf.new_page().insert_text((72, 72), "ingredient: apple")
            pdf.save(src)
        self.write_agent(extensions=[".pdf"])
        self.fake_provider([{"at": "p. 1", "text": "ingredient: apple"},
                            {"at": "p. 2", "text": "ingredient: apple"},
                            {"at": "p. 3", "text": "ingredient: pear"}], [])
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            path = docs.capture("standards", src)
        self.assertIn("recipe returned untraced blocks: p. 1, p. 3", stderr.getvalue())
        self.assertEqual(brainlib.read_frontmatter(path)["untraced"], ["p. 1", "p. 3"])

    def test_agent_sends_an_ascii_pdf_as_a_file(self):
        src = self.root / "pear.pdf"
        src.write_bytes(b"%PDF-1.4\nplain text body\n")
        self.write_agent(extensions=[".pdf"])
        fake = self.fake_provider([{"at": "p. 1", "text": "ingredient: pear"}], [])
        with patch("sys.stderr", new_callable=io.StringIO):
            docs.capture("standards", src)
        self.assertIsNone(fake.call_args.kwargs["text"])

    def test_agent_cell_blocks_trace_only_to_their_own_cell(self):
        src = self.root / "pear.xlsx"
        src.write_bytes(b"workbook")
        self.write_agent(extensions=[".xlsx"])
        self.write_adapter("z-code", [".xlsx"], "", output={"blocks": [{"at": "Sheet1!A1", "text": "pear"}]})
        self.fake_provider([{"at": "Sheet1!A1", "text": "pear"}, {"at": "Sheet1!B9", "text": "pear"},
                            {"at": "sheet 1 row 1", "text": "pear"}], [])
        with patch("sys.stderr", new_callable=io.StringIO):
            path = docs.capture("standards", src)
        self.assertEqual(brainlib.read_frontmatter(path)["untraced"], ["Sheet1!B9", "sheet 1 row 1"])

    def test_agent_warns_when_an_uploaded_sheet_has_rows_past_1000(self):
        self.write_agent(extensions=[".xlsx"])
        self.fake_provider([{"at": "Sheet1!A1", "text": "pear"}], [])
        for number, late in enumerate(("Sheet1!A" + str(1001), "sheet 1 row 1001")):
            with self.subTest(late):
                src = self.root / f"pear{number}.xlsx"
                src.write_bytes(b"PK\0workbook")
                self.write_adapter("z-code", [".xlsx"], "", output={"blocks": [{"at": "Sheet1!A1", "text": "pear"},
                                                                                 {"at": late, "text": "plum"}]})
                with patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    docs.capture("standards", src)
                self.assertIn("saw only the first 1,000 rows of each sheet", stderr.getvalue())

    def test_keyless_agent_does_not_stop_a_large_binary_refusal(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"\0" * (1 << 20))
        self.write_agent()
        read_bytes = pathlib.Path.read_bytes

        def guarded(path):
            if path == src:
                raise AssertionError("read the whole binary")
            return read_bytes(path)

        with patch.dict(os.environ), patch.object(pathlib.Path, "read_bytes", guarded):
            os.environ.pop("OPENAI_API_KEY", None)
            with self.assertRaisesRegex(ValueError, "binary file with no capture adapter"):
                docs.capture("standards", src)

    def test_agent_warns_once_when_binary_has_no_extractable_text(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"recipe\0")
        self.write_agent(count_check="ingredient:")
        fake = self.fake_provider([{"at": "¶1", "text": "ingredient: pear"}], [])
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            path = docs.capture("standards", src)
        self.assertEqual(stderr.getvalue().splitlines(), [
            "warning: pear.recipe: recipe could not check source trace: no extractable text",
        ])
        self.assertIn("**[¶1]** (model reading) ingredient: pear", path.read_text(encoding="utf-8"))
        self.assertNotIn("untraced", brainlib.read_frontmatter(path))
        self.assertIsNone(fake.call_args.kwargs["text"])

    def test_agent_without_key_warns_once_and_uses_the_next_adapter(self):
        self.write_agent(extensions=[".txt", ".recipe", ".dat"])
        self.write_agent("z-model", extensions=[".txt", ".recipe", ".dat"])
        self.write_adapter("z-parser", [".dat"], "Command text.")
        for ext, expected in [(".txt", None), (".recipe", "text"), (".dat", "z-parser")]:
            with self.subTest(ext=ext):
                src = self.root / f"pear{ext}"
                src.write_bytes(b"ingredient: pear")
                with patch.dict(os.environ), patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    os.environ.pop("OPENAI_API_KEY", None)
                    path = docs.capture("standards", src)
                    self.assertEqual(stderr.getvalue().splitlines(), [
                        f"warning: pear{ext}: recipe skipped: OPENAI_API_KEY is not set",
                    ])
                self.assertEqual(brainlib.read_frontmatter(path).get("adapter"), expected)
                self.assertNotIn("(model reading)", path.read_text(encoding="utf-8"))

    def test_agent_rejects_invalid_or_duplicate_locators(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"ingredient: pear")
        self.write_agent()
        fake = self.fake_provider([], [])
        for labels in [("slide 1",), ("¶1", "¶ 1")]:
            with self.subTest(labels=labels):
                fake.return_value["blocks"] = [{"at": at, "text": "pear"} for at in labels]
                with self.assertRaisesRegex(ValueError, "invalid or duplicate document parser locator"):
                    docs.capture("standards", src)
        self.assertFalse(list((lr.pub_dir("standards") / "raw" / "doc").glob("*.md")))

    def test_agent_configuration_errors_name_the_file_and_field(self):
        for field, value in [("provider", "other"), ("model", " "), ("count_check", "[")]:
            with self.subTest(field=field):
                instructions = self.write_agent(**{field: value})
                path = instructions.with_name("adapter.yaml")
                with self.assertRaises(ValueError) as error:
                    docs.load_adapter(path)
                self.assertIn(str(path), str(error.exception))
                self.assertIn(field, str(error.exception))
        instructions = self.write_agent()
        instructions.unlink()
        with self.assertRaisesRegex(ValueError, "instructions\\.md"):
            docs.load_adapter(instructions.with_name("adapter.yaml"))

    def test_openai_provider_posts_strict_schema_and_parses_response(self):
        payload = {"blocks": [{"at": "¶1", "text": "ingredient: pear"}], "items": []}
        response = {"status": "completed", "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(payload)}]},
        ]}
        with patch.dict(os.environ, {"OPENAI_API_KEY": "example-key", "OPENAI_BASE_URL": ""}), \
                patch.object(docs.requests, "post") as post:
            post.return_value.json.return_value = response
            self.assertEqual(docs.openai_read("example", "Copy the source.", file_name="pear.recipe",
                                             content=b"ingredient: pear", text="ingredient: pear"), payload)
            self.assertEqual(post.call_args.args, ("https://api.openai.com/v1/responses",))
            request = post.call_args.kwargs
            self.assertEqual(request["headers"], {"authorization": "Bearer example-key"})
            self.assertGreater(request["timeout"], 0)
            body = request["json"]
            self.assertEqual(body["model"], "example")
            self.assertEqual(body["instructions"], "Copy the source.")
            self.assertEqual(body["input"], [{"role": "user", "content": [
                {"type": "input_text", "text": "ingredient: pear"},
            ]}])
            output_format = body["text"]["format"]
            self.assertEqual(output_format["type"], "json_schema")
            self.assertIs(output_format["strict"], True)
            schema = output_format["schema"]
            self.assertEqual(schema["required"], ["blocks", "items"])
            self.assertFalse(schema["additionalProperties"])
            for field, keys in [("blocks", ["at", "text"]), ("items", ["label", "at"])]:
                array = schema["properties"][field]
                self.assertEqual(array["type"], "array")
                self.assertEqual(array["items"]["required"], keys)
                self.assertFalse(array["items"]["additionalProperties"])
            self.assertEqual(docs.openai_read("example", "Copy the source.", file_name="pear.pdf",
                                             content=b"\x00", text=None), payload)
            self.assertEqual(post.call_args.kwargs["json"]["input"], [{"role": "user", "content": [
                {"type": "input_file", "filename": "pear.pdf", "file_data": "data:application/pdf;base64,AA=="},
            ]}])
            post.return_value.json.return_value = {"output": []}
            with self.assertRaisesRegex(ValueError, "malformed document output"):
                docs.openai_read("example", "Copy.", file_name="pear.recipe", content=b"pear", text="pear")
            post.return_value.raise_for_status.side_effect = OSError("example-key")
            with self.assertRaisesRegex(ValueError, "^openai document request failed$"):
                docs.openai_read("example", "Copy.", file_name="pear.recipe", content=b"pear", text="pear")


if __name__ == "__main__":
    unittest.main()
