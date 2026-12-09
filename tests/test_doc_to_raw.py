"""Offline document fixtures and citation checks."""
import datetime as dt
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
        self.enterContext(patch.dict(os.environ))
        for variable in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_PDF_MODEL"):
            os.environ.pop(variable, None)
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

    def make_pdf(self, name, pages):
        self.optional("pypdf")
        fitz = self.optional("pymupdf")
        src = self.root / name
        with fitz.open() as pdf:
            for text, image_fraction in pages:
                page = pdf.new_page(width=240, height=320)
                if image_fraction:
                    pixels = fitz.Pixmap(fitz.csRGB, 10, 10, bytes(range(100)) * 3, False)
                    bounds = (0, 0, page.rect.width * image_fraction, page.rect.height)
                    page.insert_image(bounds, pixmap=pixels)
                if text:
                    page.insert_text((20, 20), text)
            src.write_bytes(pdf.tobytes())
        return src

    def fake_pdf_provider(self, side_effect=None, status=200):
        os.environ.update(OPENAI_API_KEY="offline-test", OPENAI_BASE_URL="https://example.invalid/v1/")
        get = self.enterContext(patch.object(docs.requests, "get"))
        get.return_value.status_code = status
        fake = unittest.mock.Mock(side_effect=side_effect or self.fake_page_readings)
        self.enterContext(patch.dict(docs.PROVIDERS, {"openai": fake}))
        self.enterContext(patch.object(docs, "which", return_value=None))
        return fake, get

    def fake_page_readings(self, model, instructions, *, file_name, content, text, schema, usage):
        self.assertIsNone(text)
        self.assertEqual(file_name, "pages.pdf")
        self.assertLessEqual(len(content), docs.PDF_MAX_SLICE_BYTES)
        pages = self.optional("pypdf").PdfReader(io.BytesIO(content)).pages
        self.assertLessEqual(len(pages), docs.PDF_MAX_SLICE_PAGES)
        self.assertEqual(schema["required"], ["pages"])
        self.assertFalse(schema["additionalProperties"])
        shape = schema["properties"]["pages"]
        self.assertEqual((shape["minItems"], shape["maxItems"]), (len(pages), len(pages)))
        self.assertEqual(shape["items"]["required"], ["page", "text"])
        self.assertFalse(shape["items"]["additionalProperties"])
        return {"pages": [{"page": index, "text": f"Model read the page {page.extract_text().strip() or 'scan'}."}
                          for index, page in enumerate(pages, 1)]}

    def test_pdf_model_flags_scans_and_large_images_and_excludes_readings_from_quote_checks(self):
        plain = "(model reading) can appear in ordinary text."
        mixed = "A long text layer beside an image."
        src = self.make_pdf("guide.pdf", [(plain, 0), ("", 1), (mixed, 0.7)])
        fake, get = self.fake_pdf_provider()
        with patch.object(docs, "which", return_value="tesseract"), patch.object(
            docs.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"An OCR line with enough text.")
        ) as ocr:
            path, rel = self.capture(src, [("p. 1", plain), ("p. 2", None), ("p. 3", None)])
        ocr.assert_called_once()
        fake.assert_called_once()
        self.assertEqual(fake.call_args.args[0], "gpt-6.1-terra")
        get.assert_called_once_with("https://example.invalid/v1/models/gpt-6.1-terra",
                                    headers={"authorization": "Bearer offline-test"}, timeout=15,
                                    allow_redirects=False)
        expected = "Model read the page scan."
        body = path.read_text(encoding="utf-8")
        self.assertIn(f"**[p. 1]** {plain}", body)
        self.assertIn(f"**[p. 2]** (model reading) {expected}", body)
        self.assertIn(f"**[p. 3]** (model reading) Model read the page {mixed}.", body)
        front = brainlib.read_frontmatter(path)
        self.assertEqual(front["parser"], "local:pypdf+tesseract+model:openai:gpt-6.1-terra")
        self.assertEqual(front["model_readings"], ["p. 2", "p. 3"])
        for at in ("p. 2", "page text"):
            errors = []
            check_wiki.check_cite(self.brain, rel, at, expected, "fixture", errors)
            self.assertEqual(len(errors), 1)
            self.assertNotIn("found elsewhere", errors[0])
        answers = self.root / "answers.md"
        brainlib.write_text(answers, f'"{expected}" ([[{rel}]] @ p. 2)\n"{expected}"\n')
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "verify_eval_quotes.py"),
                                 "--brain", str(self.brain), str(answers)],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("1 attributed quotes checked, 1 problems", result.stdout)
        self.assertIn("1 quoted phrases checked against all raw text, 1 not found", result.stdout)

    def test_pdf_model_checks_only_short_text_without_the_image_detector(self):
        plain = "A sentence with enough extracted text."
        src = self.make_pdf("guide.pdf", [(plain, 1), ("Short.", 0)])
        fake, _ = self.fake_pdf_provider()
        dependency = docs.dependency

        def without_renderer(package):
            if package == "pymupdf":
                raise ValueError("renderer not installed")
            return dependency(package)

        with patch.object(docs, "dependency", side_effect=without_renderer):
            path = docs.capture("standards", src)
        fake.assert_called_once()
        body = path.read_text(encoding="utf-8")
        self.assertIn(f"**[p. 1]** {plain}", body)
        self.assertIn("**[p. 2]** (model reading) Model read the page Short.", body)
        # Installing the detector later redoes the capture instead of reusing it.
        complete = docs.capture("standards", src)
        self.assertNotEqual(complete, path)
        self.assertIn(f"**[p. 1]** (model reading) Model read the page {plain}", complete.read_text(encoding="utf-8"))

    def test_pdf_model_slices_and_bisects_request_and_validation_failures(self):
        src = self.make_pdf("guide.pdf", [(f"Page {number}.", 0) for number in range(1, 6)])
        attempts = []

        def read(*args, **kwargs):
            payload = self.fake_page_readings(*args, **kwargs)
            pages = payload["pages"]
            attempts.append([page["text"] for page in pages])
            if len(pages) == 2:
                if len(attempts) == 1:
                    raise OSError("request failed")
                pages.reverse()
            return payload

        fake, get = self.fake_pdf_provider(read)
        with patch.object(docs, "PDF_MAX_SLICE_PAGES", 2):
            path = docs.capture("standards", src)
        self.assertEqual([len(pages) for pages in attempts], [2, 1, 1, 2, 1, 1, 1])
        self.assertEqual(fake.call_count, 7)
        get.assert_called_once()
        body = path.read_text(encoding="utf-8")
        for number in range(1, 6):
            self.assertIn(f"**[p. {number}]** (model reading) Model read the page Page {number}.", body)

    def test_pdf_model_reports_progress_after_each_completed_slice(self):
        src = self.make_pdf("guide.pdf", [(f"Page {number}", 0) for number in range(1, 6)])

        def read(*args, **kwargs):
            payload = self.fake_page_readings(*args, **kwargs)
            if any(page["text"] == "Model read the page Page 4." for page in payload["pages"]):
                raise OSError("request failed")
            return payload

        self.fake_pdf_provider(read)
        with patch.object(docs, "PDF_MAX_SLICE_PAGES", 2), patch("sys.stderr", new_callable=io.StringIO) as stderr:
            docs.capture("standards", src)
        self.assertEqual(stderr.getvalue().splitlines(), [
            "progress: guide.pdf: read 2 of 5 pages with the model",
            "progress: guide.pdf: read 3 of 5 pages with the model",
            "progress: guide.pdf: read 4 of 5 pages with the model",
            "progress: guide.pdf: read 5 of 5 pages with the model",
            "warning: guide.pdf: p. 4: PDF model reading failed (could not read the page); using quick text",
        ])

    def test_pdf_model_slice_omits_unselected_pages_referenced_by_links(self):
        src = self.make_pdf("guide.pdf", [("Short.", 0), ("A separate page linked from the short page.", 0)])
        pymupdf = self.optional("pymupdf")
        with pymupdf.open(stream=src.read_bytes(), filetype="pdf") as pdf:
            pdf[0].insert_link({"kind": pymupdf.LINK_GOTO, "from": pdf[0].rect,
                                "page": 1, "to": pymupdf.Point(0, 0)})
            src.write_bytes(pdf.tobytes())
        pypdf = self.optional("pypdf")
        fake, _ = self.fake_pdf_provider()
        docs.capture("standards", src)
        fake.assert_called_once()
        reader = pypdf.PdfReader(io.BytesIO(fake.call_args.kwargs["content"]))
        page_objects = [obj for number in reader.xref[0] if number
                        if isinstance(obj := reader.get_object(number), pypdf.generic.DictionaryObject)
                        and obj.get("/Type") == "/Page"]
        self.assertEqual(len(page_objects), 1)

    def test_pdf_model_respects_pdf_byte_limit_and_skips_oversize_pages(self):
        src = self.make_pdf("guide.pdf", [("First.", 0), ("Page too large.", 1), ("Third.", 0)])
        pypdf = self.optional("pypdf")
        reader = pypdf.PdfReader(src)
        byte_limit = max(len(docs.pdf_slice(pypdf, reader, [index])) for index in (0, 2))
        fake, _ = self.fake_pdf_provider()
        with patch.object(docs, "PDF_MAX_SLICE_BYTES", byte_limit), patch("sys.stderr", new_callable=io.StringIO) as stderr:
            path = docs.capture("standards", src)
        self.assertEqual(fake.call_count, 2)
        self.assertIn("p. 2: PDF model reading failed", stderr.getvalue())
        self.assertIn("**[p. 2]** Page too large.", path.read_text(encoding="utf-8"))

    def test_pdf_model_retries_single_page_and_preserves_quick_text_on_failure(self):
        src = self.make_pdf("guide.pdf", [("Keep this line.", 0)])
        fake, _ = self.fake_pdf_provider()
        fake.side_effect = None
        fake.return_value = {"pages": [{"page": 1, "text": "   "}]}
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            partial = docs.capture("standards", src)
        self.assertEqual(fake.call_count, 2)
        self.assertEqual([line for line in stderr.getvalue().splitlines() if not line.startswith("progress: ")], [
            "warning: guide.pdf: p. 1: PDF model reading failed (could not read the page); using quick text",
        ])
        self.assertIn("**[p. 1]** Keep this line.", partial.read_text(encoding="utf-8"))
        fake.side_effect = self.fake_page_readings
        complete = docs.capture("standards", src)
        self.assertEqual(fake.call_count, 3)
        self.assertNotEqual(partial, complete)
        self.assertIn("**[p. 1]** (model reading)", complete.read_text(encoding="utf-8"))
        self.assertEqual(docs.capture("standards", src), complete)
        self.assertEqual(fake.call_count, 3)

    def test_pdf_model_usage_includes_retried_slice(self):
        src = self.make_pdf("guide.pdf", [("Short text.", 0)])
        fake, _ = self.fake_pdf_provider(side_effect=docs.openai_read)
        with patch.object(docs.requests, "post") as post:
            response = post.return_value
            response.status_code = 200
            response.json.side_effect = [
                {"output": [], "usage": {"input_tokens": 20, "output_tokens": 4}},
                {"output": [{"type": "message", "content": [
                    {"type": "output_text", "text": '{"pages": [{"page": 1, "text": "Model text."}]}'},
                ]}], "usage": {"input_tokens": 22, "input_tokens_details": {"cached_tokens": 8},
                               "output_tokens": 6}},
            ]
            path = docs.capture("standards", src)
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(brainlib.read_frontmatter(path)["model_usage"], {
            f"openai:{docs.PDF_MODEL_DEFAULT}": {
                "calls": 2, "input_tokens": 42, "cached_input_tokens": 8, "output_tokens": 10,
            },
        })
        self.assertIn("**[p. 1]** (model reading) Model text.", path.read_text(encoding="utf-8"))

    def test_pdf_model_caches_unchanged_and_blank_pages_across_pdf_editions(self):
        src = self.make_pdf("guide.pdf", [("Same.", 0), ("Before.", 0), ("", 0)])

        def read(*args, **kwargs):
            payload = self.fake_page_readings(*args, **kwargs)
            for row in payload["pages"]:
                if row["text"] == "Model read the page scan.":
                    row["text"] = None
            return payload

        fake, get = self.fake_pdf_provider(read)
        first = docs.capture("standards", src)
        self.make_pdf(src.name, [("", 0), ("After.", 0), ("Same.", 0)])
        revised = docs.capture("standards", src)
        self.assertNotEqual(first, revised)
        self.assertEqual([len(self.optional("pypdf").PdfReader(io.BytesIO(call.kwargs["content"])).pages)
                          for call in fake.call_args_list], [3, 1])
        self.assertEqual(get.call_count, 2)
        body = revised.read_text(encoding="utf-8")
        self.assertIn("**[p. 1]** \n", body)
        self.assertIn("**[p. 2]** (model reading) Model read the page After.", body)
        self.assertIn("**[p. 3]** (model reading) Model read the page Same.", body)
        cache = self.root / ".secrets" / "pdf-page-readings"
        self.assertEqual(len(list(cache.glob("*.json"))), 4)

        self.make_pdf(src.name, [("Same.", 0), ("After.", 0), ("", 0)])
        docs.capture("standards", src)
        self.assertEqual(fake.call_count, 2)
        self.assertEqual(get.call_count, 2)

        os.environ["OPENAI_PDF_MODEL"] = "test-model"
        self.assertNotEqual(docs.capture("standards", src), revised)
        self.assertEqual(fake.call_args.args[0], "test-model")
        self.assertEqual(get.call_args.args, ("https://example.invalid/v1/models/test-model",))

    def test_pdf_model_unavailable_once_per_run(self):
        sources = [self.make_pdf(name, [("Quick text.", 0)]) for name in ("first.pdf", "second.pdf")]
        fake, get = self.fake_pdf_provider(status=404)
        adapters = docs.capture_adapters(self.root, None)
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            for src in sources:
                path = docs.capture("standards", src, adapters=adapters)
                self.assertIn("**[p. 1]** Quick text.", path.read_text(encoding="utf-8"))
                self.assertEqual(brainlib.read_frontmatter(path)["parser"], "local:pypdf")
        self.assertEqual(stderr.getvalue().splitlines(), [
            "warning: first.pdf: PDF model gpt-6.1-terra is unavailable; using quick text",
        ])
        get.assert_called_once()
        fake.assert_not_called()

    def test_pdf_model_unavailable_keeps_cached_page_readings(self):
        src = self.make_pdf("guide.pdf", [("Same.", 0)])
        fake, get = self.fake_pdf_provider()
        docs.capture("standards", src)
        self.make_pdf(src.name, [("Same.", 0), ("Other.", 0)])
        get.return_value.status_code = 404
        with patch("sys.stderr", new_callable=io.StringIO):
            path = docs.capture("standards", src)
        fake.assert_called_once()
        body = path.read_text(encoding="utf-8")
        self.assertIn("**[p. 1]** (model reading) Model read the page Same.", body)
        self.assertIn("**[p. 2]** Other.", body)

    def test_pdf_without_key_keeps_parent_capture_name_and_bytes(self):
        literal = "(model reading) is a label."
        src = self.make_pdf("guide.pdf", [("Quick text.", 0), (literal, 0)])
        with patch.object(docs, "which", return_value=None), patch("sys.stderr", new_callable=io.StringIO) as stderr, \
                patch.object(docs.requests, "get") as get:
            path = docs.capture("standards", src, slug="guide")
        get.assert_not_called()
        self.assertEqual(stderr.getvalue().splitlines(), [
            "warning: guide.pdf: PDF model pass skipped: OPENAI_API_KEY is not set",
        ])
        source_hash = hashlib.sha256(src.read_bytes()).hexdigest()
        parser_hash = hashlib.sha256(b"local:pypdf").hexdigest()[:12]
        self.assertEqual(path.name, f"doc-guide-{source_hash[:12]}-{parser_hash}.md")
        expected = lr.render_front({
            "source_id": "doc-guide", "publisher": "standards", "title": "guide", "kind": "doc",
            "file": "guide.pdf", "method": "document", "parser": "local:pypdf",
            "source_sha256": source_hash, "captured": dt.date.today().isoformat(),
        }) + f"**[p. 1]** Quick text.\n\n**[p. 2]** {literal}\n"
        self.assertEqual(path.read_bytes(), expected.encode("utf-8"))
        rel = path.relative_to(self.root).as_posix()
        errors = []
        check_wiki.check_cite(self.brain, rel, "p. 2", literal, "fixture", errors)
        self.assertEqual(errors, [])
        self.assertFalse((self.root / ".secrets").exists())

    def test_docx_paragraphs_and_table(self):
        docx = self.optional("docx")
        src = self.root / "manual.docx"
        document = docx.Document()
        document.add_paragraph("First paragraph.")
        document.add_table(rows=1, cols=1).cell(0, 0).text = "Table text."
        document.add_paragraph("Last paragraph.")
        document.save(src)
        self.capture(src, [("¶ 1", "First paragraph."), ("¶2", "Table text."), ("¶3", "Last paragraph.")])

    def office_picture(self):
        fitz = self.optional("pymupdf")
        return io.BytesIO(fitz.Pixmap(fitz.csRGB, 10, 10, bytes(range(100)) * 3, False).tobytes("png"))

    def make_office_docx(self, name, *, textbox=False, picture=None, floating=False, vml=None,
                         text="A paragraph of code text."):
        docx = self.optional("docx")
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls, qn

        src = self.root / name
        document = docx.Document()
        paragraph = document.add_paragraph(text)
        if textbox:
            paragraph.add_run()._element.append(parse_xml(
                f'<w:pict {nsdecls("w")} xmlns:v="urn:schemas-microsoft-com:vml">'
                '<v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>Box text.</w:t></w:r></w:p>'
                '</w:txbxContent></v:textbox></v:shape></w:pict>'
            ))
        if vml:
            paragraph.add_run()._element.append(parse_xml(
                f'<w:pict {nsdecls("w", "r")} xmlns:v="urn:schemas-microsoft-com:vml">'
                f'<v:shape style="position:absolute;width:{vml * 72}pt;height:{vml * 72}pt">'
                '<v:imagedata r:id="rId99"/></v:shape></w:pict>'
            ))
        if picture:
            inline = document.add_picture(self.office_picture(), width=picture * 914400)._inline
            if floating:
                inline.tag = qn("wp:anchor")
        document.save(src)
        return src

    def test_docx_uses_model_for_text_boxes_and_large_pictures(self):
        # Skip the whole test without python-docx: a skip inside each subTest below would leave the
        # conversion-count assertions after the loop to fail on zero conversions.
        self.optional("docx")
        pdf = self.make_pdf("rendered.pdf", [("Box text.", 0), ("Scan labels.", 0)]).read_bytes()
        fake, get = self.fake_pdf_provider()
        with patch.object(docs, "convert_office_pdf", return_value=pdf) as convert:
            cases = (
                ("plain.docx", {}, False),
                ("logo.docx", {"picture": 1}, False),
                ("vml-logo.docx", {"vml": 1}, False),
                ("vml.docx", {"vml": 6}, True),
                ("box.docx", {"textbox": True}, True),
                ("inline.docx", {"picture": 4}, True),
                ("floating.docx", {"picture": 4, "floating": True}, True),
                ("scan.docx", {"textbox": True, "picture": 4}, True),
            )
            for name, features, flagged in cases:
                with self.subTest(name=name):
                    src = self.make_office_docx(name, **features)
                    citations = [("¶1", "A paragraph of code text.")]
                    if not flagged:
                        path, _ = self.capture(src, citations)
                        self.assertEqual(brainlib.read_frontmatter(path)["parser"], "local:python-docx")
                        continue
                    path, rel = self.capture(src, [*citations, ("p. 1", None), ("p. 2", None)])
                    body = path.read_text(encoding="utf-8")
                    self.assertLess(body.index("**[¶1]**"), body.index("**[p. 1]** (model reading)"))
                    self.assertIn("**[p. 2]** (model reading) Model read the page Scan labels..", body)
                    errors = []
                    check_wiki.check_cite(self.brain, rel, "p. 1", "Model read the page Box text.", "fixture", errors)
                    self.assertEqual(len(errors), 1)
                    self.assertEqual(docs.capture("standards", src), path)
        self.assertEqual(convert.call_count, 5)
        get.assert_called_once()
        fake.assert_called_once()  # The five conversions use the same rendered pages.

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

        fake, get = self.fake_pdf_provider()
        with patch.object(docs, "convert_office_pdf") as convert:
            path, _ = self.capture(src, [("slide 1", "quarterly sales"), ("slide 1", "pears"),
                                         ("slide 1", "Spring: 12.5"), ("slide 1", "Autumn: 0.0")])
        convert.assert_not_called()
        fake.assert_not_called()
        get.assert_not_called()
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

    def test_pptx_sends_slides_with_picture_backgrounds(self):
        pptx = self.optional("pptx")
        from pptx.oxml import parse_xml
        from pptx.oxml.ns import nsdecls

        presentation = pptx.Presentation()
        for _ in range(2):
            presentation.slides.add_slide(presentation.slide_layouts[6])
        presentation.slides[1].element.cSld.insert(0, parse_xml(
            f'<p:bg {nsdecls("p", "a", "r")}><p:bgPr><a:blipFill><a:blip r:embed="rId99"/></a:blipFill>'
            '<a:effectLst/></p:bgPr></p:bg>'
        ))
        content = io.BytesIO()
        presentation.save(content)
        pages = []
        docs.pptx_blocks(None, content.getvalue(), with_model=lambda quick, selected: pages.extend(selected))
        self.assertEqual(pages, [1])

    def test_pptx_sends_only_picture_slides_and_keeps_code_text(self):
        pptx = self.optional("pptx")
        src = self.root / "charts.pptx"
        presentation = pptx.Presentation()
        code_quote = "(model reading) is a label printed on the chart."
        for text, picture_fraction in (("Overview", 0), (code_quote, 0.7), ("chart", 0.2),
                                       ("A long caption next to a small image.", 0.2)):
            slide = presentation.slides.add_slide(presentation.slide_layouts[6])
            slide.shapes.add_textbox(0, 0, presentation.slide_width, 100000).text = text
            if picture_fraction:
                slide.shapes.add_picture(self.office_picture(), 0, 100000,
                                         int(presentation.slide_width * picture_fraction), presentation.slide_height)
        presentation.slides[1].element.set("show", "0")
        presentation.save(src)
        pdf = self.make_pdf("rendered.pdf", [(text, 0) for text in ("Overview", "Large", "Small", "Caption")])
        fake, get = self.fake_pdf_provider()
        mismatched = self.make_pdf("short.pdf", [("Overview", 0)]).read_bytes()
        with patch.object(docs, "convert_office_pdf", return_value=mismatched), \
                patch("sys.stderr", new_callable=io.StringIO) as err:
            fallback, _ = self.capture(src, [("slide 2", code_quote)])
        fallback_bytes = fallback.read_bytes()
        self.assertIn("converted PDF page count does not match", err.getvalue())
        self.assertEqual(brainlib.read_frontmatter(fallback)["parser"], docs.PPTX_PARSER)
        fake.assert_not_called()
        get.assert_not_called()
        with patch.object(docs, "convert_office_pdf", return_value=pdf.read_bytes()) as convert:
            path, rel = self.capture(src, [("slide 1", "Overview"), ("slide 2", code_quote), ("slide 3", "chart")])
        self.assertNotEqual(path, fallback)
        self.assertEqual(fallback.read_bytes(), fallback_bytes)
        convert.assert_called_once_with(src, src.read_bytes(), self.root)
        get.assert_called_once()
        fake.assert_called_once()
        body = path.read_text(encoding="utf-8")
        self.assertEqual(brainlib.read_frontmatter(path)["model_readings"], ["slide 2", "slide 3"])
        self.assertLess(body.index("**[slide 4]**"), body.index("**[slide 2]** (model reading) Model"))
        quote = "Model read the page Large."
        self.assertIn(f"**[slide 2]** (model reading) {quote}", body)
        self.assertIn("**[slide 3]** (model reading) Model read the page Small.", body)
        errors = []
        check_wiki.check_cite(self.brain, rel, "slide 2", quote, "fixture", errors)
        self.assertEqual(len(errors), 1)
        from verify_eval_quotes import quote_source_text
        corpus = quote_source_text(path)
        self.assertIn(code_quote.lower(), corpus)
        self.assertNotIn(quote.lower(), corpus)

    def test_office_fallback_keeps_original_capture_name_and_bytes(self):
        pptx = self.optional("pptx")
        docx_src = self.make_office_docx("office.docx", textbox=True, text="")
        pptx_src = self.root / "office.pptx"
        presentation = pptx.Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, 1000000, 100000).text = "A slide of code text."
        slide.shapes.add_picture(self.office_picture(), 0, 0, presentation.slide_width, presentation.slide_height)
        presentation.save(pptx_src)
        fake, get = self.fake_pdf_provider()
        for missing in ("key", "converter", "sandbox"):
            if missing == "key":
                os.environ.pop("OPENAI_API_KEY")
            else:
                os.environ["OPENAI_API_KEY"] = "offline-test"
            for src, parser, body in (
                (docx_src, "local:python-docx", ""),
                (pptx_src, docs.PPTX_PARSER, "**[slide 1]** A slide of code text.\n"),
            ):
                with self.subTest(missing=missing, suffix=src.suffix):
                    slug = f"{src.suffix[1:]}-{missing}"
                    bin_paths = {"soffice": "/bin/soffice"} if missing == "sandbox" else {}
                    for _ in range(2):  # the second run reuses the code-only capture and still warns
                        with patch.object(docs.sys, "platform", "linux"), patch.object(
                            docs, "which", side_effect=bin_paths.get
                        ), patch.object(docs.subprocess, "run") as run, patch(
                            "sys.stderr", new_callable=io.StringIO
                        ) as err:
                            path = docs.capture("standards", src, slug=slug)
                        run.assert_not_called()
                        warning, = err.getvalue().splitlines()
                        self.assertIn({"key": "OPENAI_API_KEY is not set", "converter": "soffice is not available",
                                       "sandbox": "no supported network sandbox is available"}[missing], warning)
                    source_hash = hashlib.sha256(src.read_bytes()).hexdigest()
                    parser_hash = hashlib.sha256(parser.encode()).hexdigest()[:12]
                    self.assertEqual(path.name, f"doc-{slug}-{source_hash[:12]}-{parser_hash}.md")
                    expected = lr.render_front({
                        "source_id": f"doc-{slug}", "publisher": "standards", "title": src.stem, "kind": "doc",
                        "file": src.name, "method": "document", "parser": parser,
                        "source_sha256": source_hash, "captured": dt.date.today().isoformat(),
                    }) + body
                    self.assertEqual(path.read_bytes(), expected.encode("utf-8"))
        fake.assert_not_called()
        get.assert_not_called()

    def test_office_converter_uses_network_sandbox_and_cleans_up(self):
        src = self.root / "slides.pptx"
        paths = {"soffice": "/bin/soffice", "bwrap": "/bin/bwrap"}

        def convert(command, **kwargs):
            scratch = kwargs["cwd"]
            self.assertEqual(command[:8], ["/bin/bwrap", "--unshare-net", "--bind", "/", "/",
                                          "--die-with-parent", "--", "/bin/soffice"])
            self.assertEqual(command[8], f"-env:UserInstallation={(scratch / 'profile').as_uri()}")
            self.assertIn('"ExportHiddenSlides"', command[command.index("--convert-to") + 1])
            self.assertEqual(pathlib.Path(command[-1]).read_bytes(), b"office bytes")
            self.assertNotIn("OPENAI_API_KEY", kwargs["env"])
            self.assertEqual(kwargs["timeout"], docs.OFFICE_CONVERSION_TIMEOUT)
            pathlib.Path(command[-2], "input.pdf").write_bytes(b"converted")

        self.fake_pdf_provider()
        with patch.object(docs.sys, "platform", "linux"), patch.object(docs, "which", side_effect=paths.get), \
                patch.object(docs.subprocess, "run", side_effect=convert) as run:
            self.assertEqual(docs.convert_office_pdf(src, b"office bytes", self.root), b"converted")
        self.assertFalse(run.call_args.kwargs["cwd"].exists())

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
        reported = {"openai:example": {
            "calls": 1, "input_tokens": 20, "cached_input_tokens": 8, "output_tokens": 6,
        }}

        def read(model, instructions, *, file_name, content, text, usage):
            usage.update(reported)
            return fake.return_value

        fake.side_effect = read
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            path = docs.capture("standards", src)
        self.assertIn(", 1 model call, 20 input tokens, 6 output tokens)", stdout.getvalue())
        front = brainlib.read_frontmatter(path)
        self.assertEqual((front["adapter"], front["adapter_version"], front["parser"]),
                         ("recipe", 1, "model:openai:example"))
        self.assertEqual(front["items"], [{"label": "pear", "at": "¶1"}])
        self.assertEqual(front["item_count"], 1)
        self.assertEqual(front["model_usage"], reported)
        self.assertNotIn("untraced", front)
        capture = path.read_text(encoding="utf-8")
        self.assertIn("**[¶1]** (model reading) ingredient: pear", capture)
        with patch("sys.stdout", new_callable=io.StringIO) as stdout:
            self.assertEqual(path, docs.capture("standards", src))
        self.assertTrue(stdout.getvalue().startswith("already captured "))
        self.assertNotIn("model call", stdout.getvalue())
        self.assertEqual(path.read_text(encoding="utf-8"), capture)
        fake.assert_called_once_with("example", instructions.read_text(encoding="utf-8"),
                                     file_name="pear.recipe", content=src.read_bytes(), text="ingredient: pear\n",
                                     usage=reported)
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

    def test_agent_readings_follow_their_blocks_untraced(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"ingredient: pear\n\nstep: slice\n")
        self.write_agent()
        reading = "Cut the pear into thin pieces."
        self.fake_provider([{"at": "¶1", "text": "ingredient: pear", "reading": None},
                            {"at": "¶ 2", "text": "step: slice", "reading": f"  {reading}\n"},
                            {"at": "¶3", "text": "ingredient: pear", "reading": " "}], [])
        with patch("sys.stderr", new_callable=io.StringIO) as stderr:
            path = docs.capture("standards", src)
        self.assertEqual(stderr.getvalue(), "")
        front = brainlib.read_frontmatter(path)
        self.assertEqual(front["item_count"], 0)
        self.assertNotIn("untraced", front)
        body = path.read_text(encoding="utf-8")
        self.assertIn(f"**[¶2]** (model reading) step: slice\n\n**[¶2]** (model reading, untraced) {reading}\n\n"
                      "**[¶3]** (model reading) ingredient: pear", body)
        self.assertEqual(body.count("(model reading, untraced)"), 1)
        errors = []
        check_wiki.check_cite(self.brain, path.relative_to(self.root).as_posix(), "¶2", reading, "fixture", errors)
        self.assertEqual(len(errors), 1)

    def test_agent_rejects_a_reading_that_is_not_text(self):
        src = self.root / "pear.recipe"
        src.write_bytes(b"recipe\n")
        self.write_agent()
        self.fake_provider([{"at": "¶1", "text": "recipe", "reading": 3}], [])
        with self.assertRaisesRegex(ValueError, "reading must be a string or null"):
            docs.capture("standards", src)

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
            self.assertEqual(schema["properties"]["blocks"]["items"]["properties"]["reading"],
                             {"type": ["string", "null"]})
            for field, keys in [("blocks", ["at", "text", "reading"]), ("items", ["label", "at"])]:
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

    def test_openai_provider_records_usage_before_rejecting_output(self):
        usage = {}
        with (
            patch.dict(os.environ, {"OPENAI_API_KEY": "example-key"}),
            patch.object(docs.requests, "post") as post,
        ):
            post.return_value.status_code = 200
            post.return_value.json.return_value = {
                "output": [], "usage": {"input_tokens": 18, "input_tokens_details": {"cached_tokens": False},
                                        "output_tokens": "unknown"},
            }
            with self.assertRaisesRegex(ValueError, "malformed document output"):
                docs.openai_read("example", "Copy.", file_name="pear.recipe", content=b"pear", text="pear",
                                 usage=usage)
        self.assertEqual(usage, {"openai:example": {
            "calls": 1, "input_tokens": 18, "cached_input_tokens": 0, "output_tokens": 0,
        }})


if __name__ == "__main__":
    unittest.main()
