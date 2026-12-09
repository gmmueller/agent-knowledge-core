"""compare_captures.py: what changed between two Word captures, and which citations can safely move.

Every .docx is generated locally with python-docx and captured with the local parser; no model or network calls.
Build the realistic example workspace used in docs/documents.md with:
    python -X utf8 tests/test_compare_captures.py --example <empty-folder>
"""
import argparse
import contextlib
import importlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import brainlib
import check_wiki
import compare_captures as compare
import doc_to_raw as docs
import library_raw as lr
import raw_guard

# The 2025 and 2026 editions of a travel policy. Each entry is a paragraph, or a table given as rows of cells.
EDITION_2025 = [
    "Travel and Expense Policy",
    "1. Booking travel",
    "Book flights at least 14 days before departure.",
    "Report a lost or stolen corporate card to the finance desk within 24 hours.",
    "Choose the lowest fare that meets the business need.",
    "2. Expense claims",
    "Submit expense claims within 30 days of the trip.",
    "Attach an itemised receipt for every expense over $25.",
    "Managers may approve their own expenses up to $200.",
    [["Expense", "Approver", "Receipt needed"],
     ["Hotel", "Line manager", "Yes"],
     ["Meals", "Line manager", "Yes"],
     ["Flights", "Finance", "Yes"]],
    "3. Cards and security",
    "Keep your card in a secure place.",
    "Lock your laptop whenever you leave it unattended.",
    "4. Working while travelling",
    "Use the company VPN on public Wi-Fi.",
    "Store work files only on company systems.",
    "Contact the IT desk if a device is lost.",
    "Staff may work remotely on Fridays after a trip.",
]
EDITION_2026 = [
    "Travel and Expense Policy",
    "1. Booking travel",
    "Book flights at least 21 days before departure.",  # wording changed
    "Book hotels at least 14 days before arrival.",  # added: holds the old flights wording
    "Choose the lowest fare that meets the business need.",
    "2. Expense claims",
    "Submit expense claims within 60 days of the trip.",  # wording changed
    "Attach an itemised receipt for every expense over $25, or a signed missing-receipt form.",  # quote kept
    # "Managers may approve ..." removed
    [["Expense", "Approver", "Receipt needed"],
     ["Hotel", "Line manager", "Yes"],
     ["Meals", "Line manager", "No"],  # changed
     ["Flights", "Finance", "Yes"],
     ["Taxis", "Line manager", "Yes"]],  # added
    "3. Cards and security",
    "Report a lost or stolen corporate card to the finance desk within 24 hours.",  # moved from section 1
    "Keep your card in a secure place.",
    "Lock your laptop whenever you leave it unattended.",
    "4. Working while travelling",
    "Use the company VPN on public Wi-Fi.",
    "Store work files only on company systems.",
    "Contact the IT desk if a device is lost.",
    "Staff may no longer work remotely on Fridays after a trip.",  # the quoted words stay; the meaning reverses
]


def cited(view):
    """(locator, text) of the cited row in a passage."""
    return next((row["at"], row["text"]) for row in view["lines"] if row["cited"])


def write_policy(path, content):
    docx = importlib.import_module("docx")
    document = docx.Document()
    for item in content:
        if isinstance(item, str):
            document.add_paragraph(item)
        else:
            table = document.add_table(rows=len(item), cols=len(item[0]))
            for r, row in enumerate(item):
                for c, text in enumerate(row):
                    table.cell(r, c).text = text
    document.save(path)


def source_page(old):
    # A reference brain's source page: claims and quotes citing the 2025 capture.
    return f"""---
type: source
sources: [{old}.md]
updated: 2026-01-10
publisher: policies
item: doc-travel-policy-2025
url: https://intranet.example.com/policies/travel
---
# Travel and Expense Policy (2025)

**Summary.** Booking, expense claim and card rules for staff travel.

## Key claims
- Flights are booked well ahead of departure. ([[{old}]] @ ¶3)
- Expense claims have a deadline after each trip. ([[{old}]] @ ¶7)
- Managers can approve some of their own expenses. ([[{old}]] @ ¶9)
- Hotel stays need a receipt. ([[{old}]] @ ¶15)
- Meals need a receipt. ([[{old}]] @ ¶18)
- Laptops must be locked when left alone. ([[{old}]] @ ¶24)

## Quotes
> "Report a lost or stolen corporate card to the finance desk within 24 hours." — ([[{old}]] @ ¶4)
> "Submit expense claims within 30 days of the trip." — ([[{old}]] @ ¶7)
> "Managers may approve their own expenses up to $200." — ([[{old}]] @ ¶9)
> "Attach an itemised receipt for every expense over $25" — ([[{old}]] @ ¶8)
> "Line manager" — ([[{old}]] @ ¶14)
"""


def rule_page(old):
    return f"""---
type: rule
sources: [{old}.md]
updated: 2026-01-10
status: active
---
# Report lost cards the same day

Report a lost or stolen card quickly so finance can block it.

## Key points
- Lost cards go to the finance desk. ([[{old}|travel policy]] @ ¶4)

## Quotes
> "within 24 hours" — ([[{old}|travel policy]] @ ¶4)
"""


def topic_page(old):
    return f"""---
type: topic
sources: [{old}.md]
updated: 2026-01-10
---
# Booking lead times

## Key points
- Book early for lower fares. ([[{old}]] @ ¶5)

## Quotes
> "at least 14 days" — ([[{old}]] @ ¶3)
"""


def working_page(old):
    return f"""---
type: topic
sources: [{old}.md]
updated: 2026-01-10
---
# Working while travelling

## Key points
- Work files stay on company systems. ([[{old}|travel policy]] @ ¶27)
- Lost devices go to the IT desk. ([[{old}]] @ ¶28)
- Staff can work remotely on Fridays after travel. ([[{old}]] @ ¶29)

## Quotes
> "Use the company VPN on public Wi-Fi." — ([[{old}]] @ ¶26)
> "work remotely on Fridays" — ([[{old}]] @ ¶29)
"""


def build_example(root):
    """Capture both editions into root/library and write a reference brain citing the 2025 capture."""
    root = pathlib.Path(root).resolve()
    (root / "library").mkdir(parents=True, exist_ok=True)
    brain = root / "travel-rules"
    brainlib.write_text(brain / "brain.md", "---\nkind: topic\nevidence_model: reference\n---\n# Travel rules\n")
    lr.init(root)
    captures = []
    for year, content in (("2025", EDITION_2025), ("2026", EDITION_2026)):
        src = root / "incoming" / f"travel-policy-{year}.docx"
        src.parent.mkdir(exist_ok=True)
        write_policy(src, content)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            path = docs.capture("policies", src, slug=f"travel-policy-{year}")
        captures.append(path.relative_to(root).as_posix().removesuffix(".md"))
    old, new = captures
    brainlib.write_text(brain / "wiki" / "sources" / "travel-policy-2025.md", source_page(old))
    brainlib.write_text(brain / "wiki" / "rules" / "rule-report-lost-cards.md", rule_page(old))
    brainlib.write_text(brain / "wiki" / "topics" / "booking-lead-times.md", topic_page(old))
    brainlib.write_text(brain / "wiki" / "topics" / "working-while-travelling.md", working_page(old))
    return brain, old, new


class CompareCaptures(unittest.TestCase):
    def setUp(self):
        try:
            importlib.import_module("docx")
        except ImportError:
            self.skipTest("python-docx is not installed")
        self.enterContext(patch.dict(os.environ))
        for variable in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_PDF_MODEL"):
            os.environ.pop(variable, None)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = pathlib.Path(folder.name).resolve()
        (self.root / "library").mkdir()
        lr.init(self.root)
        check_wiki.frontmatter.cache_clear()
        check_wiki._raw_cache.clear()

    def run_tool(self, *args):
        return subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "compare_captures.py"),
                               "--workspace", str(self.root), *map(str, args)],
                              capture_output=True, text=True, encoding="utf-8")

    def compare(self, old, new, *args):
        result = self.run_tool(old, new, "--json", *args)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        return result.returncode, json.loads(result.stdout)

    def workspace_files(self):
        return {path: path.read_bytes() for path in sorted(self.root.rglob("*")) if path.is_file()}

    def capture(self, name, content, **kwargs):
        src = self.root / "incoming" / name
        src.parent.mkdir(parents=True, exist_ok=True)
        write_policy(src, content)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            path = docs.capture("policies", src, **kwargs)
        return path.relative_to(self.root).as_posix().removesuffix(".md")

    def brain(self, name, pages):
        brain = self.root / name
        brainlib.write_text(brain / "brain.md", "---\nkind: topic\nevidence_model: reference\n---\n")
        for rel, text in pages.items():
            brainlib.write_text(brain / rel, text)
        return brain

    def capture_blocks(self, rel):
        return check_wiki.index_raw_file(self.root / f"{rel}.md")["blocks"]

    def topic(self, old, *lines):
        return (f"---\ntype: topic\nsources: [{old}.md]\nupdated: 2026-01-10\n---\n# Topic\n\n## Key points\n"
                + "".join(f"{line}\n" for line in lines))

    # The realistic example

    SOURCE = "wiki/sources/travel-policy-2025.md"
    WORKING = "wiki/topics/working-while-travelling.md"
    EXPECTED = {
        # (page, old locator, quote): (safe, reason, new locator)
        ("wiki/rules/rule-report-lost-cards.md", "¶4", None): (False, "moved", None),
        ("wiki/rules/rule-report-lost-cards.md", "¶4", "within 24 hours"): (False, "moved", None),
        (SOURCE, "¶3", None): (False, "wording changed", None),
        (SOURCE, "¶7", None): (False, "wording changed", None),
        (SOURCE, "¶9", None): (False, "removed", None),
        (SOURCE, "¶15", None): (False, "repeated text", None),
        (SOURCE, "¶18", None): (False, "repeated text", None),
        (SOURCE, "¶24", None): (True, "renumbered", "¶27"),
        (SOURCE, "¶4", "Report a lost or stolen corporate card to the finance desk within 24 hours."):
            (False, "moved", None),
        (SOURCE, "¶7", "Submit expense claims within 30 days of the trip."): (False, "wording changed", None),
        (SOURCE, "¶9", "Managers may approve their own expenses up to $200."): (False, "removed", None),
        (SOURCE, "¶8", "Attach an itemised receipt for every expense over $25"): (False, "reworded context", None),
        (SOURCE, "¶14", "Line manager"): (False, "repeated text", None),
        ("wiki/topics/booking-lead-times.md", "¶5", None): (False, "nearby text changed", None),
        ("wiki/topics/booking-lead-times.md", "¶3", "at least 14 days"): (False, "found elsewhere", None),
        (WORKING, "¶27", None): (True, "renumbered", "¶30"),
        (WORKING, "¶28", None): (False, "nearby text changed", None),
        (WORKING, "¶29", None): (False, "wording changed", None),
        (WORKING, "¶26", "Use the company VPN on public Wi-Fi."): (True, "renumbered", "¶29"),
        (WORKING, "¶29", "work remotely on Fridays"): (False, "reworded context", None),
    }

    def test_realistic_example_sorts_citations_into_safe_and_needs_review(self):
        brain, old, new = build_example(self.root)
        # The pages start valid against the older capture, as a real brain's would.
        errors = []
        for page in brainlib.wiki_pages(brain):
            check_wiki.check_page(brain, page, errors)
        self.assertEqual(errors, [])
        before = self.workspace_files()
        code, data = self.compare(old, new)
        self.assertEqual(code, 1)
        found = {(c["page"].removeprefix("travel-rules/"), c["at"], c["quote"]): (c["safe"], c["reason"], c["new_at"])
                 for c in data["citations"]}
        self.assertEqual(found, self.EXPECTED)
        self.assertEqual(data["summary"], {"safe": 3, "review": 17})
        self.assertEqual(sorted(data["pages_listing_older"]), sorted(
            f"travel-rules/{page}" for page in {page for page, _, _ in self.EXPECTED}))
        # Every review item carries its reason and the passages to compare.
        review = {(c["at"], c["quote"]): c for c in data["citations"] if not c["safe"]}
        for citation in review.values():
            self.assertTrue(citation["detail"])
            self.assertTrue(citation["older_passage"])
        claims = review[("¶7", "Submit expense claims within 30 days of the trip.")]
        self.assertEqual(claims["changes"], '"30" → "60"')
        self.assertEqual(cited(claims["newer_passages"][0]), ("¶7", "Submit expense claims within 60 days of the trip."))
        self.assertIn("older capture (¶14, ¶17) and 3 of the newer capture (¶13, ¶16, ¶22)",
                      review[("¶14", "Line manager")]["detail"])
        self.assertEqual([view["role"] for view in review[("¶14", "Line manager")]["newer_passages"]], ["match"] * 3)
        elsewhere = review[("¶3", "at least 14 days")]
        self.assertIn("now appears only at ¶4", elsewhere["detail"])
        self.assertEqual([(view["role"], cited(view)[0]) for view in elsewhere["newer_passages"]],
                         [("match", "¶4"), ("newer", "¶3")])
        self.assertEqual(review[("¶9", "Managers may approve their own expenses up to $200.")]["newer_passages"], [])
        self.assertEqual(self.workspace_files(), before)  # a report only

    def test_the_example_diff_reports_what_changed(self):
        _, old, new = build_example(self.root)
        _, data = self.compare(old, new)
        kinds = {}
        for row in data["changes"]:
            kinds.setdefault(row["kind"], []).append((row["old_at"], row["new_at"]))
        self.assertEqual(len(kinds["same"]), 4)
        self.assertEqual(len(kinds["renumbered"]), 18)
        self.assertEqual(kinds["moved"], [("¶4", "¶25")])
        self.assertEqual(kinds["reworded"], [("¶3", "¶3"), ("¶7", "¶7"), ("¶8", "¶8"), ("¶29", "¶32")])
        # The Meals row's "Yes" became "No": repeated cell text is never guessed as moved or reworded.
        self.assertEqual(kinds["removed"], [("¶9", None), ("¶18", None)])
        self.assertEqual(kinds["added"], [(None, "¶4"), (None, "¶17"), (None, "¶21"), (None, "¶22"), (None, "¶23")])

    def test_the_text_report_shows_each_decision(self):
        _, old, new = build_example(self.root)
        result = self.run_tool(old, new)
        self.assertEqual(result.returncode, 1, result.stderr)
        report = result.stdout
        self.assertIn("Citations of the older capture: 20 in 4 pages. 3 safe to move, 17 need review.", report)
        self.assertIn("Needs review: 4 wording changed, 3 moved, 3 repeated text, 2 nearby text changed, 2 removed, "
                      "2 reworded context, 1 found elsewhere.", report)
        self.assertIn("moved       ¶4 → ¶25  Report a lost or stolen corporate card", report)
        self.assertIn(f"use: ([[{new}|travel policy]] @ ¶30)", report)  # the link alias is kept
        self.assertIn("travel-rules/wiki/sources/travel-policy-2025.md  (its sources list the older capture)", report)
        self.assertEqual(report.count("NEEDS REVIEW"), 17)
        self.assertEqual(report.count("safe to move "), 3)
        # The kept quote with reversed meaning shows both passages and the changed words.
        fridays = report[report.index('¶29  reworded context  "work remotely on Fridays"'):]
        self.assertIn('changed: added "no longer"', fridays)
        self.assertIn("> ¶29   Staff may work remotely on Fridays after a trip.", fridays)
        self.assertIn("> ¶32   Staff may no longer work remotely on Fridays after a trip.", fridays)

    def test_the_documented_example_matches_the_tool(self):
        _, old, new = build_example(self.root)
        output = self.run_tool(old, new).stdout
        output = re.sub(r"doc-travel-policy-(2025|2026)-[0-9a-f]{12}-[0-9a-f]{12}", r"<\1 capture>", output)
        output = re.sub(r"captured [0-9-]+, ", "", output)
        docs_text = (TOOLS.parent / "docs" / "documents.md").read_text(encoding="utf-8")
        example = docs_text.split("### Example", 1)[1].split("```text\n", 1)[1].split("\n```", 1)[0]
        # The docs show excerpts separated by "..." lines; each must appear verbatim, in order.
        position = 0
        for excerpt in example.split("\n...\n"):
            self.assertIn(excerpt, output[position:])
            position = output.index(excerpt, position) + len(excerpt)

    def test_applied_suggestions_pass_check_wiki(self):
        brain, old, new = build_example(self.root)
        _, data = self.compare(old, new)
        for citation in data["citations"]:
            if citation["safe"]:
                page = self.root / citation["page"]
                lines = page.read_text(encoding="utf-8").split("\n")
                line = lines[citation["line"] - 1]
                scan, found = check_wiki.line_citations(line, page.name == "brain.md")
                match = next(item[0] for item in found if not isinstance(item, str)
                             and item[0][2] == citation["at"] and item[1] == citation["quote"])
                lines[citation["line"] - 1] = line[:match.start()] + citation["citation"] + line[match.end():]
                page.write_text("\n".join(lines), encoding="utf-8")
        check_wiki.frontmatter.cache_clear()
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "check_wiki.py"), "--brain", str(brain)],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout)
        moved = sum(page.read_text(encoding="utf-8").count(new) for page in brainlib.wiki_pages(brain))
        self.assertEqual(moved, 3)
        # Run again: the moved citations no longer cite the older capture, and the review items remain.
        _, data = self.compare(old, new)
        self.assertEqual(data["summary"], {"safe": 0, "review": 17})

    def test_the_checker_alone_cannot_tell_repeated_cells_apart(self):
        # Why repeated text always needs review: the Meals row now says "No", yet a move to another row's "Yes"
        # would pass check_wiki.
        brain, old, new = build_example(self.root)
        for at in ("¶20", "¶23"):
            errors = []
            check_wiki.check_cite(brain, new, at, "Yes", "", errors)
            self.assertEqual(errors, [])
        _, data = self.compare(old, new)
        meals = next(c for c in data["citations"] if c["at"] == "¶18")
        self.assertEqual((meals["safe"], meals["reason"], meals["citation"]), (False, "repeated text", None))

    # The rules behind a safe move

    def test_text_repeated_only_in_the_older_capture_is_never_moved(self):
        old = self.capture("receipts-1.docx", [[["Item", "Receipt"], ["Hotel", "Yes"], ["Meals", "Yes"]]], slug="r1")
        new = self.capture("receipts-2.docx", [[["Item", "Receipt"], ["Hotel", "No"], ["Meals", "Yes"]]], slug="r2")
        # The hotel row's "Yes" is ¶4. The newer capture has one "Yes", but it belongs to the meals row.
        self.brain("receipts", {"wiki/topics/receipts.md": self.topic(old, f'- Hotels need receipts. ([[{old}]] @ ¶4)')})
        code, data = self.compare(old, new)
        self.assertEqual(code, 1)
        (citation,) = data["citations"]
        self.assertEqual((citation["safe"], citation["reason"]), (False, "repeated text"))
        self.assertIn("2 paragraphs of the older capture (¶4, ¶6) and 1 of the newer capture (¶6)", citation["detail"])

    def test_a_quote_found_only_in_another_paragraph_needs_review(self):
        old = self.capture("pay-1.docx", ["Pay invoices within 30 days.", "Report incidents promptly."], slug="p1")
        new = self.capture("pay-2.docx", ["Pay invoices within 45 days.", "Report incidents within 30 days."],
                           slug="p2")
        self.brain("pay", {"wiki/topics/pay.md": self.topic(old, f'> "within 30 days" — ([[{old}]] @ ¶1)')})
        _, data = self.compare(old, new)
        (citation,) = data["citations"]
        self.assertEqual((citation["safe"], citation["reason"]), (False, "found elsewhere"))

    def test_unquoted_claims_need_their_whole_paragraph_unchanged(self):
        old = self.capture("claims-1.docx", ["Intro.", "Keep records for five years.", "Lock doors.", "Close windows.",
                                             "Check alarms."], slug="c1")
        # The paragraph keeps its sentence but gains a qualification the claim may not allow for.
        new = self.capture("claims-2.docx", ["Intro.", "New rule.",
                                             "Keep records for five years. Legal holds extend this.", "Lock doors.",
                                             "Close windows.", "Check alarms."], slug="c2")
        self.brain("claims", {"wiki/topics/claims.md": self.topic(
            old, f"- Records are kept. ([[{old}]] @ ¶2)", f"- Doors are locked. ([[{old}]] @ ¶3)",
            f"- Windows are closed. ([[{old}]] @ ¶4)", f'> "Keep records for five years" — ([[{old}]] @ ¶2)')})
        _, data = self.compare(old, new)
        found = {(c["at"], c["quote"]): (c["safe"], c["reason"], c["new_at"]) for c in data["citations"]}
        self.assertEqual(found, {
            ("¶2", None): (False, "wording changed", None),  # the paragraph the claim rests on changed
            ("¶3", None): (False, "nearby text changed", None),  # unchanged, but it follows the changed paragraph
            ("¶4", None): (True, "renumbered", "¶5"),  # unchanged, between unchanged paragraphs
            ("¶2", "Keep records for five years"): (False, "reworded context", None),  # quote intact, meaning may not be
        })

    def test_a_kept_quote_in_a_reworded_paragraph_needs_review(self):
        # The quoted words survive, but the sentence now says the opposite, near its end.
        before = "After a trip of at least three working days, staff in every office may work remotely on Fridays."
        after = "After a trip of at least three working days, staff in every office may no longer work remotely on Fridays."
        self.assertGreater(len(after), compare.SHOWN)
        old = self.capture("remote-1.docx", [before], slug="w1")
        new = self.capture("remote-2.docx", [after], slug="w2")
        brain = self.brain("remote", {"wiki/topics/remote.md": self.topic(
            old, f'> "work remotely on Fridays" — ([[{old}]] @ ¶1)')})
        errors = []
        check_wiki.check_cite(brain, new, "¶1", "work remotely on Fridays", "", errors)
        self.assertEqual(errors, [])  # check_wiki alone would accept the move
        _, data = self.compare(old, new)
        (citation,) = data["citations"]
        self.assertEqual((citation["safe"], citation["reason"], citation["citation"]), (False, "reworded context", None))
        self.assertEqual(citation["changes"], 'added "no longer"')
        self.assertEqual(cited(dict(lines=citation["older_passage"])), ("¶1", before))
        self.assertEqual(cited(citation["newer_passages"][0]), ("¶1", after))
        # The text report shows both cited paragraphs in full, so the change near the end isn't cut off.
        report = self.run_tool(old, new).stdout
        self.assertIn(f"> ¶1    {before}", report)
        self.assertIn(f"> ¶1    {after}", report)

    def test_unchanged_text_next_to_a_change_needs_review(self):
        cases = (
            # A table cell keeps its text while its row changes.
            ("row", [[["Expense", "Approval"], ["Hotel", "Line manager signs off"]]],
             [[["Expense", "Approval"], ["Gifts", "Line manager signs off"]]], "¶4", "before", "Gifts"),
            # A heading above an unchanged paragraph changes.
            ("heading", ["1. Employees", "Laptops may be taken abroad.", "2. Other"],
             ["1. Contractors", "Laptops may be taken abroad.", "2. Other"], "¶2", "before", "1. Contractors"),
            # A qualification is added after an unchanged paragraph.
            ("after", ["Taxis are allowed.", "Keep receipts."],
             ["Taxis are allowed.", "This applies only after 10pm.", "Keep receipts."], "¶1", "after",
             "This applies only after 10pm."),
        )
        for name, before, after, at, side, shown in cases:
            with self.subTest(name=name):
                old = self.capture(f"{name}-1.docx", before, slug=f"{name}-1")
                new = self.capture(f"{name}-2.docx", after, slug=f"{name}-2")
                quote = dict(self.capture_blocks(old))[at]
                brain = self.brain(f"near-{name}", {"wiki/topics/near.md": self.topic(
                    old, f'> "{quote}" — ([[{old}]] @ {at})')})
                _, data = self.compare(old, new, "--brain", brain)
                (citation,) = data["citations"]
                self.assertEqual((citation["safe"], citation["reason"]), (False, "nearby text changed"))
                self.assertIn(f"the paragraph {side} it changed", citation["detail"])
                self.assertIn(shown, [row["text"] for row in citation["newer_passages"][0]["lines"]])

    def test_a_moved_paragraph_needs_review_in_its_new_place(self):
        old = self.capture("move-1.docx", ["1. Employees", "Laptops may be taken abroad.", "2. Contractors",
                                           "Use loaned devices only."], slug="m1")
        new = self.capture("move-2.docx", ["1. Employees", "Use loaned devices only.", "2. Contractors",
                                           "Laptops may be taken abroad."], slug="m2")
        self.brain("move", {"wiki/topics/move.md": self.topic(
            old, f'> "Laptops may be taken abroad." — ([[{old}]] @ ¶2)')})
        _, data = self.compare(old, new)
        (citation,) = data["citations"]
        self.assertFalse(citation["safe"])
        self.assertIn(citation["reason"], ("moved", "nearby text changed"))
        # Both places are shown: the paragraph now sits under the contractors heading.
        self.assertEqual([row["text"] for row in citation["older_passage"]][0], "1. Employees")
        self.assertEqual([row["text"] for row in citation["newer_passages"][0]["lines"]][0], "2. Contractors")

    def test_repeated_text_lists_every_locator_and_shows_candidate_passages(self):
        rows = [["Item", "Receipt"]] + [[f"Item {n}", "Yes"] for n in range(1, 8)]
        old = self.capture("many-1.docx", [rows], slug="n1")
        new = self.capture("many-2.docx", ["Intro.", rows], slug="n2")
        self.brain("many", {"wiki/topics/many.md": self.topic(old, f'> "Yes" — ([[{old}]] @ ¶6)')})
        _, data = self.compare(old, new)
        (citation,) = data["citations"]
        self.assertEqual(citation["reason"], "repeated text")
        self.assertIn("7 paragraphs of the older capture (¶4, ¶6, ¶8, ¶10, ¶12, ¶14, ¶16)", citation["detail"])
        self.assertEqual(len(citation["newer_passages"]), compare.CANDIDATES)
        self.assertEqual(citation["newer_passages"][0]["lines"][0]["text"], "Item 1")  # the row label beside it

    def test_a_citation_that_already_fails_is_reported(self):
        old = self.capture("fails-1.docx", ["First.", "Second."], slug="f1")
        new = self.capture("fails-2.docx", ["First.", "Second."], slug="f2")
        self.brain("fails", {"wiki/topics/fails.md": self.topic(
            old, f'> "Second." — ([[{old}]] @ ¶1)', f"- Missing. ([[{old}]] @ ¶9)")})
        _, data = self.compare(old, new)
        reasons = {c["at"]: (c["reason"], c["detail"]) for c in data["citations"]}
        self.assertEqual(reasons["¶1"][0], "already fails")
        self.assertIn("quote not at ¶1", reasons["¶1"][1])
        self.assertEqual(reasons["¶9"][0], "already fails")
        self.assertIn("no block '¶9'", reasons["¶9"][1])

    def test_a_citation_with_a_format_error_is_never_safe(self):
        # check_wiki rejects both lines; dropping the error would report the unchanged ¶1 as safe to move.
        old = self.capture("format-1.docx", ["First.", "Second."], slug="fm1")
        new = self.capture("format-2.docx", ["First.", "Second."], slug="fm2")
        self.brain("format", {"wiki/topics/format.md": self.topic(
            old, f'> "Words in neither capture" ([[{old}]] @ ¶1)', f"- A claim. ([[{old}]] @ somewhere)")})
        _, data = self.compare(old, new)
        self.assertEqual(len(data["citations"]), 2)
        self.assertFalse(any(c["safe"] for c in data["citations"]))
        details = sorted(c["detail"] for c in data["citations"])
        self.assertTrue(details[0].startswith("quote line needs a separator dash"), details)
        self.assertTrue(details[1].startswith("raw link without a valid '@ <locator>'"), details)

    def test_a_whole_document_citation_needs_review_without_stopping_the_comparison(self):
        # "@ page text" passes check_wiki but names no block; it must not abort the other citations.
        old = self.capture("whole-1.docx", ["First.", "Second."], slug="wh1")
        new = self.capture("whole-2.docx", ["First.", "Second."], slug="wh2")
        self.brain("whole", {"wiki/topics/whole.md": self.topic(
            old, f"- A claim. ([[{old}]] @ page text)", f"- Another claim. ([[{old}]] @ ¶1)")})
        code, data = self.compare(old, new)
        self.assertEqual(len(data["citations"]), 2, data)
        whole = [c for c in data["citations"] if c["at"] == "page text"]
        self.assertEqual(len(whole), 1, data["citations"])
        self.assertFalse(whole[0]["safe"])
        self.assertEqual(whole[0]["reason"], "no block")
        self.assertTrue(any(c["safe"] for c in data["citations"] if c["at"] != "page text"))

    def test_captures_from_two_parser_versions_of_the_same_document(self):
        # After the DOCX parser stopped repeating merged cells, paragraph numbers after a merged table shift.
        docx = importlib.import_module("docx")
        src = self.root / "incoming" / "merged.docx"
        src.parent.mkdir(parents=True)
        document = docx.Document()
        table = document.add_table(rows=2, cols=2)
        table.cell(0, 0).merge(table.cell(0, 1)).text = "Schedule"
        table.cell(1, 0).text, table.cell(1, 1).text = "Monday", "Friday"
        document.add_paragraph("Reviews happen weekly.")
        document.save(src)

        def legacy(container):
            for element in container.iter_inner_content():
                if hasattr(element, "text"):
                    yield element.text
                else:
                    for row in element.rows:
                        for cell in row.cells:
                            yield from legacy(cell)

        def read_v1(path, content):
            return docs.paragraph_blocks(legacy(docx.Document(io.BytesIO(content))), "local:python-docx")

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            v1 = docs.capture("policies", src, adapters=[
                docs.Adapter("python-docx", 1, (".docx",), "local:python-docx", read_v1), docs.TEXT_DEFAULT])
            v3 = docs.capture("policies", src)
        old, new = (path.relative_to(self.root).as_posix().removesuffix(".md") for path in (v1, v3))
        self.brain("schedule", {"wiki/topics/schedule.md": self.topic(
            old, f'> "Schedule" — ([[{old}]] @ ¶1)', f'> "Reviews happen weekly." — ([[{old}]] @ ¶5)')})
        _, data = self.compare(old, new)
        found = {c["at"]: (c["safe"], c["reason"], c["new_at"]) for c in data["citations"]}
        # v1 repeated the merged "Schedule" cell, so even that quote is ambiguous in the older capture.
        self.assertEqual(found, {"¶1": (False, "repeated text", None), "¶5": (True, "renumbered", "¶4")})

    # Scope and errors

    def test_only_brain_pages_are_checked_and_brain_can_narrow_the_search(self):
        old = self.capture("scope-1.docx", ["Shared rule."], slug="s1")
        new = self.capture("scope-2.docx", ["Shared rule."], slug="s2")
        claim = f"- Rule. ([[{old}]] @ ¶1)"
        first = self.brain("first", {"wiki/topics/rule.md": self.topic(old, claim),
                                     "notes/mine.md": f"My note {claim}\n",
                                     "brain.md": f"---\nkind: topic\nevidence_model: reference\n---\n{claim}\n"})
        self.brain("second", {"wiki/topics/rule.md": self.topic(old, claim)})
        code, data = self.compare(old, new)
        self.assertEqual(code, 0)  # every citation is safe to move
        self.assertEqual(sorted(c["page"] for c in data["citations"]),
                         ["first/brain.md", "first/wiki/topics/rule.md", "second/wiki/topics/rule.md"])
        _, data = self.compare(old, new, "--brain", first)
        self.assertEqual(sorted(c["page"] for c in data["citations"]), ["first/brain.md", "first/wiki/topics/rule.md"])

    def test_refuses_edited_captures_and_bad_arguments(self):
        old = self.capture("errors-1.docx", ["Text."], slug="e1")
        new = self.capture("errors-2.docx", ["Text."], slug="e2")
        for args, message in (((old, old), "are the same file"),
                              ((old, "library/policies/raw/doc/missing"), "capture not found"),
                              ((old, "travel-rules/brain"), "capture not found")):
            with self.subTest(message=message):
                result = self.run_tool(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
        path = self.root / f"{new}.md"
        path.write_text(path.read_text(encoding="utf-8").replace("Text.", "Edited."), encoding="utf-8")
        result = self.run_tool(old, new)
        self.assertEqual(result.returncode, 2)
        self.assertIn("capture has no matching recorded hash", result.stderr)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--example", type=pathlib.Path, help="build the example workspace in this empty folder")
    args, remaining = parser.parse_known_args()
    if args.example:
        if args.example.exists() and any(args.example.iterdir()):
            parser.error(f"not an empty folder: {args.example}")
        _, old, new = build_example(args.example)
        print(f"python -X utf8 -I tools/compare_captures.py --workspace {args.example} {old} {new}")
    else:
        unittest.main(argv=[sys.argv[0], *remaining])
