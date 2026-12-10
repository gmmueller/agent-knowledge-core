"""Read-only library audit on clean and inconsistent local workspaces.

Run with: python -X utf8 -I tests/test_library_audit.py [--scratch <directory>]

Each test builds a small private workspace with the real library writers (catalogue merge and immutable
raw capture, which also records capture hashes), checks that it audits clean, then breaks one thing.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import brainlib
import library_audit as audit
import library_raw as lr

SCRATCH = None
EXAMPLE_WORKSPACE = REPO / "examples" / "workspace"
ALPHA = "library/acme/raw/web/00000000-alpha.md"
BETA = "library/acme/raw/web/00000000-beta.md"
HANDBOOK = "library/bravo/raw/book/handbook.md"


def write(path, text):
    brainlib.write_text(path, text)
    return path


def snapshot(root):
    """Every file and folder (hidden ones included) with its bytes and modification time."""
    state = {}
    for directory, folders, files in os.walk(root):
        for name in folders + files:
            path = Path(directory) / name
            stat = path.lstat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
            state[path.relative_to(root).as_posix()] = (digest, stat.st_mtime_ns)
    return state

# The text report for LibraryAudit.build_mixed(): a deleted recapture whose older capture is still valid, a
# catalogue that is not UTF-8, an unrecorded capture and a pending item. The workspace prints as <ws>.
# The "what needs attention" section for LibraryAudit.build_attention_example(): two brains sharing captures;
# a deleted recapture beside a valid older capture, a lost item, an edited book capture, an item both brains
# name that the catalogue lacks, and pending work. The workspace prints as <ws>.
ATTENTION_SNAPSHOT = """\
What needs attention: 4 confirmed problems, 1 pending item
  Problems (each fixed by the checklist steps named)
    A1 CONFIRMED PROBLEM: P1 capture-deleted: acme/web-alpha: a recorded capture was deleted
        brains: topic-a, topic-b; steps: S5, S6, S8, S11
    A2 CONFIRMED PROBLEM: P2 capture-deleted: acme/web-beta: a recorded capture was deleted
        brains: topic-a, topic-b; steps: S3, S8, S9, S11
    A3 CONFIRMED PROBLEM: P3 item-not-in-catalogue: acme/web-ghost: brains name an item the catalogue does not list
        brains: topic-a, topic-b; steps: S1, S11
    A4 CONFIRMED PROBLEM: P4 capture-changed: bravo/book-handbook: capture was edited after capture
        brains: topic-b; steps: S2, S4, S7, S8, S11
    A5 PENDING WORK: P5 item-not-captured: acme/web-delta: selected, not captured yet
        brains: topic-a; steps: N1
  Repair checklist: in order; a step waits for the steps named after it. Recommendations only: the audit runs none of them; commands run from the repository root, <placeholders> are yours to fill in
    [ ] S1 DECIDE: acme/web-ghost: `web-ghost` is not in library/acme/catalogue.tsv. Correct or remove it where it is named, or catalogue it if it is right
          for P3; brains: topic-a, topic-b
          - topic-a: selection.yaml (tier A)
          - topic-b: selection.yaml (tier A)
    [ ] S2 MOVE: Move library/bravo/raw/book/handbook.md out of library/ (keep it for reference, outside the workspace): book_to_raw.py will not overwrite the same file name. Raw files are never edited
          for P4; brains: topic-b
    [ ] S3 CAPTURE: Capture acme/web-beta again (once, for topic-a, topic-b)
          for P2; brains: topic-a, topic-b
          $ python -X utf8 -I tools/web_to_raw.py --workspace <ws> fetch acme --items web-beta
    [ ] S4 CAPTURE: Capture bravo/book-handbook again from its PDF  (after S2)
          for P4; brains: topic-b
          $ python -X utf8 -I tools/book_to_raw.py --workspace <ws> bravo <book.pdf> --slug handbook --title Handbook --author <author> --published 1920 --url https://bravo.example/handbook
    [ ] S5 EDIT: In topic-b, point the citations of library/acme/raw/web/00000000-alpha-recapture-20260102.md at library/acme/raw/web/00000000-alpha.md by editing the pages directly (this brain has no edit protection)
          for P1; brains: topic-b
          - wiki/topics/newer.md: replace [[library/acme/raw/web/00000000-alpha-recapture-20260102]] with [[library/acme/raw/web/00000000-alpha]] (and `library/acme/raw/web/00000000-alpha-recapture-20260102.md` with `library/acme/raw/web/00000000-alpha.md` in `sources:`, if it is listed there)
    [ ] S6 REQUOTE: Re-anchor topic-b's quotes on library/acme/raw/web/00000000-alpha.md: the first command lists what it would change, --apply changes what matches closely enough (lower matches are listed for you to fix)  (after S5)
          for P1; brains: topic-b
          $ python -X utf8 -I tools/requote.py --brain <ws>/topic-b library/acme/raw/web/00000000-alpha.md <ws>/topic-b/wiki/topics/newer.md
          $ python -X utf8 -I tools/requote.py --brain <ws>/topic-b library/acme/raw/web/00000000-alpha.md <ws>/topic-b/wiki/topics/newer.md --apply
    [ ] S7 REQUOTE: Re-anchor topic-b's quotes on library/bravo/raw/book/handbook.md: the first command lists what it would change, --apply changes what matches closely enough (lower matches are listed for you to fix)  (after S2, S4)
          for P4; brains: topic-b
          $ python -X utf8 -I tools/requote.py --brain <ws>/topic-b library/bravo/raw/book/handbook.md <ws>/topic-b/wiki/topics/shared.md
          $ python -X utf8 -I tools/requote.py --brain <ws>/topic-b library/bravo/raw/book/handbook.md <ws>/topic-b/wiki/topics/shared.md --apply
    [ ] S8 RECORD: Re-record capture hashes once every flagged capture is repaired or knowingly accepted. --init accepts every file now in raw/: review `raw_guard.py check` first  (after S2, S3, S4)
          for P1, P2, P4
          $ python -X utf8 -I tools/raw_guard.py --workspace <ws> record --init
    [ ] S9 CHECKPOINT: Run the audit again: what the steps before this one produced decides the next steps, so follow the new checklist from here  (after S3)
          for P2
          $ python -X utf8 -I tools/library_audit.py --workspace <ws>
    [ ] S10 CHECK: Check topic-b's citations and quotes (after the checkpoint: its pages cite a capture that the next checklist brings back; check_wiki.py fails until then)  (after S6, S7, S9)
          for P1, P4; brains: topic-b
          $ python -X utf8 -I tools/check_wiki.py --brain <ws>/topic-b
    [ ] S11 AUDIT: Run the audit again to confirm the repairs  (after every step above)
          for P1, P2, P3, P4
          $ python -X utf8 -I tools/library_audit.py --workspace <ws>
  Next work (not repairs)
    [ ] N1 CAPTURE: Capture acme/web-delta
          for P5; brains: topic-a
          $ python -X utf8 -I tools/web_to_raw.py --workspace <ws> fetch acme --items web-delta
"""
MIXED_SNAPSHOT = """\
Library audit of <ws> (read-only: nothing was changed)

Publishers
  acme: 4 catalogued, 3 captured, 1 not captured, 3 raw files, hashes recorded
  bravo: catalogue could not be read, 1 raw file, hashes recorded

Brains
  topic-a (topic): 4 selected (A 2, B 1, C 1), 2 captured, 1 pending, 3 library references to 2 files, affected by 1 confirmed problem and 0 open questions
  topic-b (topic): 2 selected (A 2), 1 captured, 0 pending, 1 unchecked, 3 library references to 3 files, affected by 1 confirmed problem and 1 open question

What needs attention: 2 confirmed problems, 1 warning, 1 pending item
  Problems (each fixed by the checklist steps named)
    A1 CONFIRMED PROBLEM: P1 capture-deleted: acme/web-alpha: a recorded capture was deleted
        brains: topic-a, topic-b; steps: S3, S4, S5, S8
    A2 CONFIRMED PROBLEM: P2, U1 file-not-utf8: library/bravo/catalogue.tsv: file is not UTF-8 text
        brains: topic-b; steps: S1, S2, S6, S8
    A3 WARNING: P3 capture-unrecorded: library/acme/.capture-hashes.json: captures without a recorded hash
        brains: none (library only); steps: S5, S8
    A4 PENDING WORK: P4 item-not-captured: acme/web-delta: selected, not captured yet
        brains: topic-a; steps: N1
  Repair checklist: in order; a step waits for the steps named after it. Recommendations only: the audit runs none of them; commands run from the repository root, <placeholders> are yours to fill in
    [ ] S1 DECIDE: Make library/bravo/catalogue.tsv readable (invalid byte at offset 8): it held back catalogue rows; matching raw captures to catalogue items; people.yaml and brain references to bravo items
          for U1; brains: topic-b
    [ ] S2 FIX: Fix library/bravo/catalogue.tsv: save it as UTF-8 text
          for P2
    [ ] S3 EDIT: In topic-b, point the citations of library/acme/raw/web/00000000-alpha-recapture-20260102.md at library/acme/raw/web/00000000-alpha.md by editing the pages directly (this brain has no edit protection)
          for P1; brains: topic-b
          - wiki/topics/newer.md: replace [[library/acme/raw/web/00000000-alpha-recapture-20260102]] with [[library/acme/raw/web/00000000-alpha]] (and `library/acme/raw/web/00000000-alpha-recapture-20260102.md` with `library/acme/raw/web/00000000-alpha.md` in `sources:`, if it is listed there)
    [ ] S4 REQUOTE: Re-anchor topic-b's quotes on library/acme/raw/web/00000000-alpha.md: the first command lists what it would change, --apply changes what matches closely enough (lower matches are listed for you to fix)  (after S3)
          for P1; brains: topic-b
          $ python -X utf8 -I tools/requote.py --brain <ws>/topic-b library/acme/raw/web/00000000-alpha.md <ws>/topic-b/wiki/topics/newer.md
          $ python -X utf8 -I tools/requote.py --brain <ws>/topic-b library/acme/raw/web/00000000-alpha.md <ws>/topic-b/wiki/topics/newer.md --apply
    [ ] S5 RECORD: Re-record capture hashes once every flagged capture is repaired or knowingly accepted. --init accepts every file now in raw/: review `raw_guard.py check` first
          for P1, P3
          $ python -X utf8 -I tools/raw_guard.py --workspace <ws> record --init
    [ ] S6 CHECKPOINT: Run the audit again: what the steps before this one produced decides the next steps, so follow the new checklist from here  (after S1)
          for U1
          $ python -X utf8 -I tools/library_audit.py --workspace <ws>
    [ ] S7 CHECK: Check topic-b's citations and quotes (after the checkpoint: its pages cite a capture that the next checklist brings back; check_wiki.py fails until then)  (after S4, S6)
          for P1; brains: topic-b
          $ python -X utf8 -I tools/check_wiki.py --brain <ws>/topic-b
    [ ] S8 AUDIT: Run the audit again to confirm the repairs  (after every step above)
          for P1, P2, P3, U1
          $ python -X utf8 -I tools/library_audit.py --workspace <ws>
  Next work (not repairs)
    [ ] N1 CAPTURE: Capture acme/web-delta
          for P4; brains: topic-a
          $ python -X utf8 -I tools/web_to_raw.py --workspace <ws> fetch acme --items web-delta

Affected items (2): each item's data, confirmed problems and open questions
  acme/web-alpha: captured (a valid capture remains; another capture is missing)
      catalogue:  line 4: Alpha
      captures:   raw/web/00000000-alpha.md: valid (hash verified)
                  raw/web/00000000-alpha-recapture-20260102.md: MISSING (confirmed as this item's)
                    existed: capture-hash manifest recorded raw/web/00000000-alpha-recapture-20260102.md
                    existed: topic-b cites raw/web/00000000-alpha-recapture-20260102.md
      confirmed:  P1 capture-deleted
      uncertain:  none
      used by:    topic-a (selection.yaml (tier A), wiki/sources/acme-alpha.md (frontmatter item), ...); topic-b (selection.yaml (tier A))
  bravo/book-handbook: UNCHECKED: could not be checked
      catalogue:  unreadable
      captures:   raw/book/handbook.md: valid (hash verified)
      confirmed:  none
      uncertain:  U1 could-not-check: invalid byte at offset 8
      used by:    topic-b (selection.yaml (tier A))

Confirmed problems (2)
  P1 [acme] capture-deleted: acme/web-alpha: recorded capture is missing from raw/ (deleted after capture); it was a capture of acme/web-alpha, which still has a valid capture: raw/web/00000000-alpha.md (re-anchor citations with requote.py, or re-crawl)
      file:      library/acme/raw/web/00000000-alpha-recapture-20260102.md
      brains:    topic-a (3 references), topic-b (1 citation, 1 reference); also library/people.yaml (appearance of Ada Expert)
      citations: topic-b wiki/topics/newer.md:6
  P2 [bravo] file-not-utf8: library/bravo/catalogue.tsv: not UTF-8 text (invalid byte at offset 8)

Uncertain: needs review (1); the audit cannot decide these, so nothing here is counted as a confirmed problem
  Could not check (1)
    U1 [bravo] library/bravo/catalogue.tsv: not-utf8: invalid byte at offset 8
        skipped:   catalogue rows; matching raw captures to catalogue items; people.yaml and brain references to bravo items
        items:     bravo/book-handbook
        brains:    topic-b (1 reference); also library/people.yaml (appearance of Bo Author)

Warnings (1)
  P3 [acme] capture-unrecorded: library/acme/.capture-hashes.json: 1 raw file has no capture hash yet (review, then raw_guard.py record)
      from:      raw/web/00000000-gamma.md

Not captured yet (pending work) (1)
  P4 [acme] item-not-captured: acme/web-delta: catalogued, not captured yet; selected tier A by topic-a

Result: integrity-issues: 2 confirmed problems, 1 open question (0 undecidable, 1 could not be checked), 1 warning, 1 pending item
"""


class Workspace:
    """A clean two-publisher, two-brain workspace. Both brains share the library."""

    def __init__(self, root: Path):
        self.root = root
        self.library = root / "library"
        self.library.mkdir()
        lr.init(root)
        write(self.library / "acme" / "sources.yaml",
              "publisher: acme\ndisplay_name: Acme\ndefault_speaker: Ada Expert\nsources:\n"
              "- id: acme-blog\n  type: blog\n  url: https://acme.example/blog\n  format: solo\n"
              "- id: acme-yt\n  type: youtube-channel\n  url: https://www.youtube.com/@acme\n  format: interview\n")
        write(self.library / "bravo" / "sources.yaml",
              "publisher: bravo\ndisplay_name: Bravo\ndefault_speaker: Bo Author\nsources:\n"
              "- id: bravo-book\n  type: book\n  url: https://bravo.example/handbook\n")
        lr.merge_catalogue("acme", [self.row("web-alpha", "Alpha"), self.row("web-beta", "Beta"),
                                    self.row("web-gamma", "Gamma")])
        lr.merge_catalogue("bravo", [{"id": "book-handbook", "kind": "book", "title": "Handbook",
                                      "published": "1920", "url": "https://bravo.example/handbook",
                                      "source": "bravo-book"}])
        self.capture("acme", "web", "web-alpha", "Alpha")
        self.capture("acme", "web", "web-beta", "Beta")
        lr.write_raw(self.library / "bravo" / "raw" / "book" / "handbook.md",
                     {"source_id": "book-handbook", "publisher": "bravo", "title": "Handbook",
                      "url": "https://bravo.example/handbook", "kind": "book", "published": "1920",
                      "method": "pdf", "speakers": ["Bo Author"], "speaker_method": "single"},
                     lr.render_pages(["Handbook page one."]))
        write(self.library / "people.yaml",
              "ada:\n  name: Ada Expert\n  aliases: []\n  appearances:\n  - item: acme/web-alpha\n    role: author\n"
              "bo:\n  name: Bo Author\n  appearances:\n  - item: bravo/book-handbook\n    role: author\n")
        self.brain("topic-a", {"acme/web-alpha": "A", "acme/web-beta": "B", "acme/web-gamma": "C"})
        write(self.root / "topic-a" / "wiki" / "sources" / "acme-alpha.md",
              f"---\ntype: source\nsources:\n- {ALPHA}\nupdated: 2026-01-01\npublisher: acme\n"
              "item: acme/web-alpha\nurl: https://acme.example/alpha\n---\n# Alpha\n\n## Key claims\n\n"
              f"- Alpha matters. ([[{ALPHA[:-3]}]] @ ¶1)\n")
        write(self.root / "topic-a" / "wiki" / "topics" / "beta-topic.md",
              "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n# Beta\n\n"
              f"> \"Beta words.\" — Ada Expert ([[{BETA[:-3]}|Beta]] @ ¶1)\n")
        write(self.root / "topic-a" / "ingest" / "item-pages.tsv", "item\tpage\nacme/web-alpha\tacme-alpha\n")
        self.brain("topic-b", {"acme/web-alpha": "A", "bravo/book-handbook": "A"})
        write(self.root / "topic-b" / "wiki" / "topics" / "shared.md",
              "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n# Shared\n\n"
              f"- Both sources agree. ([[{ALPHA[:-3]}]] @ ¶1; [[{HANDBOOK}]] @ p. 1)\n")

    @staticmethod
    def row(item, title, **extra):
        return {"id": item, "kind": "post", "title": title, "url": f"https://acme.example/{item[4:]}",
                "source": "acme-blog", **extra}

    def capture(self, publisher, sub, item, title, name=None, **front):
        path = (self.library / publisher / "raw" / sub / name) if name else lr.raw_path(publisher, sub, "", title)
        return lr.write_raw(path, {"source_id": item, "publisher": publisher, "title": title,
                                   "url": f"https://acme.example/{item[4:]}", "kind": "post", "published": "",
                                   "method": "page-text", "speakers": ["Ada Expert"], "speaker_method": "single",
                                   **front},
                            lr.render_paragraphs([f"{title} words.", "More text."]))

    def brain(self, name, selection):
        folder = self.root / name
        write(folder / "brain.md",
              f"---\nname: {name}\nkind: topic\nstatus: ready\n---\n# {name}\n\n"
              "Citation form, not a citation: `[[library/acme/raw/web/20240101-example]] @ ¶3`\n\n"
              "```text\n([[library/nobody/raw/yt/20240101-abc-example]] @ 1:02)\n```\n")
        items = "".join(f"- item: {item}\n  tier: {tier}\n  why: fixture\n" for item, tier in selection.items())
        write(folder / "selection.yaml", f"brain: {name}\ntriage_version: 1\nitems:\n{items}")
        return folder

    def select(self, brain, item, tier):
        path = self.root / brain / "selection.yaml"
        path.write_text(path.read_text(encoding="utf-8") + f"- item: {item}\n  tier: {tier}\n", encoding="utf-8")

    def append_catalogue(self, publisher, line):
        path = self.library / publisher / "catalogue.tsv"
        path.write_text(path.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")


class LibraryAudit(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="library-audit-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.ws = Workspace(Path(self.temp.name).resolve())
        self.root = self.ws.root

    def run_audit(self, *args, root=None):
        """Run the CLI in-process: (exit code, parsed JSON report)."""
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = audit.main(["--workspace", str(root or self.root), "--json", *args])
        return code, json.loads(output.getvalue())

    def text(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = audit.main(["--workspace", str(self.root), *args])
        return code, output.getvalue()

    def codes(self, report, severity=None):
        return sorted({f["code"] for f in report["findings"] if severity in (None, f["severity"])})

    def finding(self, report, code, **match):
        hits = [f for f in report["findings"] if f["code"] == code and all(f.get(k) == v for k, v in match.items())]
        self.assertEqual(len(hits), 1, f"expected one {code} {match}; got {report['findings']}")
        return hits[0]

    def citations(self, finding):
        """(brain, where) for every citation a problem affects."""
        return [(c["brain"], c["where"]) for c in finding["affects"]["citations"]]

    def publisher(self, report, name):
        return next(p for p in report["publishers"] if p["name"] == name)

    def brain(self, report, name):
        return next(b for b in report["brains"] if b["name"] == name)

    # --- clean workspaces --------------------------------------------------------------------------

    def test_clean_workspace_reports_nothing(self):
        code, report = self.run_audit()
        self.assertEqual(code, 0)
        self.assertEqual(report["findings"], [])
        self.assertEqual(report["summary"], {"status": "clean", "confirmed_problems": 0, "open_questions": 0,
                                             "integrity": 0, "uncertain": 0, "warning": 0, "pending": 0,
                                             "unchecked": 0, "changed_during_audit": 0, "publishers": 2, "brains": 2,
                                             "affected_items": 0, "needs_attention": 0})
        self.assertEqual((report["affected_items"], report["missing_captures"]), ([], []))
        acme = self.publisher(report, "acme")
        self.assertEqual((acme["catalogued"], acme["captured"], acme["uncaptured"], acme["lost"]), (3, 2, 1, 0))
        self.assertEqual(acme["uncaptured_items"], ["web-gamma"])  # catalogued, unselected: counted, not flagged
        self.assertTrue(acme["hash_manifest"])
        topic_a = self.brain(report, "topic-a")
        self.assertEqual(topic_a["selected"], {"A": 1, "B": 1, "C": 1})
        self.assertEqual((topic_a["captured"], topic_a["pending"], topic_a["lost"]), (2, 0, 0))
        # Citations without `.md`, with an alias, and frontmatter paths group into one entry per file;
        # the examples in inline code and in a fenced block are documentation, not citations.
        self.assertEqual(topic_a["cited_files"], 2)
        self.assertEqual(self.brain(report, "topic-b")["cited_files"], 2)

    def test_clean_text_report(self):
        code, text = self.text()
        self.assertEqual(code, 0)
        self.assertIn("read-only: nothing was changed", text)
        self.assertIn("acme: 3 catalogued, 2 captured, 1 not captured, 2 raw files, hashes recorded", text)
        self.assertIn("topic-a (topic): 3 selected (A 1, B 1, C 1), 2 captured, 0 pending", text)
        self.assertIn("Result: clean: 0 confirmed problems, 0 open questions", text)
        self.assertNotIn("Confirmed problems", text)
        self.assertNotIn("Uncertain", text)

    def test_bundled_example_workspace_has_no_integrity_issues(self):
        code, report = self.run_audit(root=EXAMPLE_WORKSPACE)
        self.assertEqual(code, 0)
        self.assertEqual(report["summary"]["integrity"], 0)
        self.assertEqual(report["summary"]["pending"], 0)
        # The example library predates capture hashing; that is the only thing reported.
        self.assertEqual(self.codes(report), ["capture-hashes-missing"])
        brain = self.brain(report, "plain-writing")
        self.assertEqual((brain["captured"], brain["pending"], brain["cited_files"]), (8, 0, 8))

    # --- read-only ---------------------------------------------------------------------------------

    def test_audit_never_writes_to_the_workspace(self):
        (self.root / "library" / "acme" / "raw" / "web" / "00000000-beta.md").unlink()
        with open(self.root / ALPHA, "a", encoding="utf-8") as handle:
            handle.write("edited\n")
        self.ws.append_catalogue("acme", "web-orphan\tpost\tOrphan")
        before = snapshot(self.root)
        self.assertEqual(self.run_audit()[0], 1)
        self.text("--verbose")
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "library_audit.py"),
                                 "--workspace", str(self.root)], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(snapshot(self.root), before)

    # --- not captured yet versus integrity ---------------------------------------------------------

    def test_selected_uncaptured_item_is_pending_not_an_error(self):
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        code, report = self.run_audit()
        self.assertEqual(code, 0)
        self.assertEqual(report["summary"]["status"], "pending")
        self.assertEqual(self.codes(report), ["item-not-captured"])
        self.assertEqual(self.finding(report, "item-not-captured")["severity"], "pending")
        self.assertEqual(self.brain(report, "topic-a")["pending"], 1)

    def test_tier_c_and_unselected_uncaptured_items_are_not_flagged(self):
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-b", "acme/web-delta", "C")
        code, report = self.run_audit()
        self.assertEqual((code, report["findings"]), (0, []))
        self.assertEqual(self.publisher(report, "acme")["uncaptured_items"], ["web-delta", "web-gamma"])

    def test_item_in_staging_awaits_the_speaker_pass(self):
        self.ws.append_catalogue("acme", "yt-abcdefghijk\tvideo\tPanel\t2024-05-12\t600\t\t"
                                 "https://www.youtube.com/watch?v=abcdefghijk\tacme-yt\t")
        write(self.ws.library / "acme" / "staging" / "yt-abcdefghijk.lines.json", '{"item": "yt-abcdefghijk"}')
        self.ws.select("topic-a", "acme/yt-abcdefghijk", "A")
        code, report = self.run_audit()
        self.assertEqual(code, 0)
        self.assertEqual(self.finding(report, "item-awaiting-speakers")["severity"], "pending")
        self.assertEqual(self.publisher(report, "acme")["awaiting_speaker_items"], ["yt-abcdefghijk"])

    def test_deleted_recorded_capture_is_lost_not_pending(self):
        (self.root / ALPHA).unlink()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertNotIn("item-not-captured", self.codes(report))
        self.assertEqual(self.codes(report, "pending"), [])
        # One problem, not one per brain: the deleted file, which was web-alpha's only capture.
        self.assertEqual(self.codes(report, "integrity"), ["capture-deleted"])
        deleted = self.finding(report, "capture-deleted", path=ALPHA)
        self.assertEqual(deleted["item"], "acme/web-alpha")
        self.assertIn("deleted after capture", deleted["message"])
        self.assertIn("so acme/web-alpha is lost", deleted["message"])
        self.assertEqual(deleted["affects"]["brains"], ["topic-a", "topic-b"])  # both brains that share it
        self.assertEqual(self.citations(deleted), [("topic-a", "wiki/sources/acme-alpha.md (frontmatter sources)"),
                                                   ("topic-a", "wiki/sources/acme-alpha.md:14"),
                                                   ("topic-b", "wiki/topics/shared.md:8")])
        self.assertEqual(self.publisher(report, "acme")["lost_items"].keys(), {"web-alpha"})
        self.assertIn("capture-hash manifest recorded raw/web/00000000-alpha.md",
                      self.publisher(report, "acme")["lost_items"]["web-alpha"])
        self.assertEqual(self.brain(report, "topic-a")["lost"], 1)

    def test_missing_capture_without_hashes_is_lost_when_the_wiki_used_it(self):
        (self.ws.library / "acme" / ".capture-hashes.json").unlink()
        (self.root / BETA).unlink()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        missing = self.finding(report, "reference-missing-file", path=BETA)
        self.assertEqual(missing["item"], "acme/web-beta")
        self.assertIn("so acme/web-beta is lost", missing["message"])
        self.assertIn("topic-a cites raw/web/00000000-beta.md", self.publisher(report, "acme")["lost_items"]["web-beta"])
        self.assertNotIn("item-capture-lost", self.codes(report))  # the missing file explains it; listed once
        self.assertNotIn("item-not-captured", self.codes(report))

    def test_page_written_from_an_uncaptured_item_is_lost(self):
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        write(self.root / "topic-a" / "wiki" / "sources" / "acme-delta.md",
              "---\ntype: source\nsources: []\nupdated: 2026-01-01\npublisher: acme\nitem: acme/web-delta\n---\n# D\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertIn("wrote wiki/sources/acme-delta.md", self.finding(report, "item-capture-lost")["message"])

    # --- publisher: catalogue against raw ----------------------------------------------------------

    def test_raw_capture_missing_from_catalogue(self):
        self.ws.capture("acme", "web", "web-orphan", "Orphan")
        drifted = self.ws.capture("acme", "web", "web-renamed", "Renamed", url="https://acme.example/gamma")
        code, report = self.run_audit("--publisher", "acme")
        self.assertEqual(code, 1)
        self.finding(report, "raw-not-in-catalogue", item="acme/web-orphan")
        hint = self.finding(report, "raw-not-in-catalogue", item="acme/web-renamed")
        self.assertIn("catalogue lists its URL as `web-gamma`", hint["message"])
        self.assertEqual(hint["path"], drifted.relative_to(self.root).as_posix())

    def test_a_capture_catalogued_during_the_audit_is_uncertain(self):
        self.ws.capture("acme", "web", "web-orphan", "Orphan")
        _, during = self.audit_with_change("after topic-b", lambda: self.ws.append_catalogue(
            "acme", "web-orphan\tpost\tOrphan\t\t\t\thttps://acme.example/orphan\tacme-blog\t"))
        orphan = self.finding(during, "raw-not-in-catalogue", item="acme/web-orphan")
        self.assertEqual(orphan["certainty"], "uncertain")  # its row was added while the audit ran
        self.assertIn("its inputs changed during the audit", orphan["message"])

    def test_raw_changed_after_capture(self):
        with open(self.root / BETA, "a", encoding="utf-8") as handle:
            handle.write("**[¶3]** Added by hand.\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertEqual(self.finding(report, "capture-changed")["item"], "acme/web-beta")

    def test_unrecorded_capture_is_a_warning(self):
        write(self.ws.library / "acme" / "raw" / "web" / "00000000-gamma.md",
              "---\nsource_id: web-gamma\npublisher: acme\nurl: https://acme.example/gamma\nkind: post\n---\n\n"
              "**[¶1]** Gamma.\n")
        code, report = self.run_audit()
        self.assertEqual(code, 0)
        warning = self.finding(report, "capture-unrecorded")
        self.assertEqual((warning["severity"], warning["refs"]), ("warning", ["raw/web/00000000-gamma.md"]))
        self.assertEqual(self.run_audit("--strict")[0], 1)

    def test_catalogue_rows_that_cannot_be_trusted(self):
        self.ws.append_catalogue("acme", "web-alpha\tpost\tAlpha again\t\t\t\thttps://acme.example/alpha\tacme-blog\t")
        self.ws.append_catalogue("acme", "web-tabbed\tpost\tTitle\twith tab\t\t\t\thttps://x.example\tacme-blog\t")
        self.ws.append_catalogue("acme", "web-short\tpost\tShort row")
        self.ws.append_catalogue("acme", "web-unknown\tpost\tX\t\t\t\thttps://acme.example/u\tno-such-source\t")
        self.ws.append_catalogue("acme", "\tpost\tNo id\t\t\t\t\t\t")
        self.ws.append_catalogue("acme", "odd-1\tmovie\tOdd\t12/05/2024\t\t\t\t\t")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertRegex(self.finding(report, "catalogue-duplicate-id", item="acme/web-alpha")["message"], r"lines \d+ and \d+")
        shapes = {f["severity"] for f in report["findings"] if f["code"] == "catalogue-row-shape"}
        self.assertEqual(shapes, {"integrity", "warning"})  # extra field vs dropped trailing fields
        self.finding(report, "catalogue-unknown-source", item="acme/web-unknown")
        self.finding(report, "catalogue-empty-id")
        for code_name in ("catalogue-id-format", "catalogue-kind", "catalogue-date"):
            self.assertEqual(self.finding(report, code_name, item="acme/odd-1")["severity"], "warning")

    def test_raw_frontmatter_problems(self):
        raw = self.ws.library / "acme" / "raw" / "web"
        write(raw / "00000000-no-front.md", "**[¶1]** Text only.\n")
        write(raw / "00000000-no-id.md", "---\npublisher: acme\ntitle: X\n---\n\n**[¶1]** X.\n")
        write(raw / "00000000-moved.md", "---\nsource_id: web-gamma\npublisher: bravo\n---\n\n**[¶1]** X.\n")
        write(raw / "00000000-broken.md", "---\nsource_id: [unclosed\n---\n\n**[¶1]** X.\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        folder = "library/acme/raw/web/"
        self.assertEqual(self.finding(report, "raw-frontmatter", path=folder + "00000000-no-front.md")["message"],
                         "raw file has no frontmatter")
        self.assertIn("invalid frontmatter YAML",
                      self.finding(report, "raw-frontmatter", path=folder + "00000000-broken.md")["message"])
        self.finding(report, "raw-missing-source-id", path=folder + "00000000-no-id.md")
        self.assertIn("library/acme/", self.finding(report, "raw-publisher-mismatch")["message"])
        self.assertEqual(self.codes(report, "warning"), ["capture-unrecorded"])

    def test_revisions_superseded_and_duplicate_captures(self):
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        code, report = self.run_audit()
        self.assertEqual(code, 0)  # a recapture chain is fine; citing the old file is only stale
        stale = self.finding(report, "reference-superseded")  # once, though both brains cite the old file
        self.assertEqual(stale["affects"]["brains"], ["topic-a", "topic-b"])
        self.assertEqual(len(stale["affects"]["citations"]), 3)
        self.assertIn(newer.name, stale["message"])
        self.ws.capture("acme", "web", "web-beta", "Beta", name="00000000-beta-copy.md")
        self.ws.capture("acme", "web", "web-gamma", "Gamma", supersedes="00000000-gone.md")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertEqual(self.finding(report, "raw-multiple-captures")["item"], "acme/web-beta")
        self.finding(report, "raw-supersedes-missing", item="acme/web-gamma")

    def test_metadata_drift_between_raw_and_catalogue(self):
        self.ws.capture("acme", "web", "web-gamma", "Gamma", url="https://acme.example/moved", kind="doc")
        code, report = self.run_audit()
        self.assertEqual(code, 0)
        drift = self.finding(report, "raw-metadata-drift", item="acme/web-gamma")
        self.assertIn("url `https://acme.example/moved`", drift["message"])
        self.assertIn("kind `doc`", drift["message"])

    def test_publisher_folder_states(self):
        write(self.ws.library / "newcomer" / "sources.yaml", "publisher: newcomer\nsources: []\n")
        self.ws.capture("nocat", "web", "web-x", "X")
        write(self.ws.library / "stray" / "notes.txt", "not a publisher")
        write(self.ws.library / "acme" / "examples" / "yt-zzzzzzzzzzz.yaml", "cuts: []\n")
        write(self.ws.library / "acme" / "staging" / "yt-yyyyyyyyyyy.lines.json", "{}")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertEqual(self.finding(report, "not-catalogued", publisher="newcomer")["severity"], "pending")
        self.finding(report, "catalogue-missing", publisher="nocat")
        self.finding(report, "sources-yaml-missing", publisher="nocat")
        self.finding(report, "publisher-empty", publisher="stray")
        self.finding(report, "example-not-in-catalogue", item="acme/yt-zzzzzzzzzzz")
        self.assertEqual(self.finding(report, "staging-not-in-catalogue")["severity"], "warning")

    def test_sources_yaml_problems(self):
        write(self.ws.library / "bravo" / "sources.yaml",
              "publisher: brava\nsources:\n- id: bravo-book\n- id: bravo-v2\n  supersedes: bravo-v0\n"
              "- id: bravo-v3\n  supersedes: acme/acme-blog\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.finding(report, "sources-supersedes-unknown", publisher="bravo")  # acme/acme-blog resolves
        self.assertEqual(self.finding(report, "sources-publisher-mismatch")["severity"], "warning")
        write(self.ws.library / "bravo" / "sources.yaml", "sources: [unclosed\n")
        code, report = self.run_audit()
        self.finding(report, "sources-yaml-invalid", publisher="bravo")
        self.assertNotIn("catalogue-unknown-source", self.codes(report))  # unknown, not wrong

    # --- brains: selection, citations and pages ----------------------------------------------------

    def test_selection_points_at_items_that_do_not_exist(self):
        self.ws.select("topic-a", "acme/web-ghost", "A")
        self.ws.select("topic-a", "nobody/web-x", "B")
        self.ws.select("topic-a", "not-an-address", "A")
        self.ws.select("topic-a", "acme/web-beta", "Z")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.finding(report, "item-not-in-catalogue", item="acme/web-ghost")
        self.finding(report, "item-unknown-publisher", item="nobody/web-x")
        self.finding(report, "item-invalid", item="not-an-address")
        self.finding(report, "selection-duplicate", item="acme/web-beta")
        self.finding(report, "selection-unknown-tier", item="acme/web-beta")
        self.assertEqual(self.brain(report, "topic-a")["problems"], 3)

    def test_invalid_selection_file(self):
        write(self.root / "topic-b" / "selection.yaml", "items: [unclosed\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.finding(report, "selection-invalid", brain="topic-b")

    def test_citations_to_files_that_do_not_exist(self):
        write(self.root / "topic-b" / "wiki" / "topics" / "broken.md",
              "---\ntype: topic\nsources:\n- library/acme/raw/web/00000000-missing.md\nupdated: 2026-01-01\n---\n"
              "- A. ([[library/acme/raw/web/00000000-missing]] @ ¶1)\n"
              "- B. ([[library/ghost/raw/web/00000000-x]] @ ¶1)\n"
              "- C. ([[library/acme/examples/yt-qqqqqqqqqqq]] @ 1.5s)\n"
              "- D. ([[library/acme/raw/../../bravo/raw/book/handbook]] @ p. 1)\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        missing = self.finding(report, "reference-missing-file", path="library/acme/raw/web/00000000-missing.md")
        self.assertEqual(self.citations(missing), [("topic-b", "wiki/topics/broken.md (frontmatter sources)"),
                                                   ("topic-b", "wiki/topics/broken.md:7")])
        self.assertIn("publisher `ghost`", self.finding(report, "reference-missing-file", publisher="ghost")["message"])
        self.finding(report, "reference-missing-file", path="library/acme/examples/yt-qqqqqqqqqqq.yaml")
        self.finding(report, "reference-invalid")

    def test_wiki_uses_an_item_that_is_not_selected(self):
        self.ws.capture("acme", "web", "web-gamma", "Gamma")  # tier C in topic-a, absent from topic-b
        write(self.root / "topic-a" / "wiki" / "topics" / "gamma.md",
              "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n- G. ([[library/acme/raw/web/00000000-gamma]] @ ¶1)\n")
        write(self.root / "topic-b" / "wiki" / "sources" / "acme-beta.md",
              f"---\ntype: source\nsources:\n- {BETA}\nupdated: 2026-01-01\npublisher: acme\nitem: acme/web-beta\n---\n")
        code, report = self.run_audit()
        self.assertEqual(code, 0)
        self.assertIn("tier C", self.finding(report, "used-not-selected", brain="topic-a")["message"])
        self.assertIn("not in selection.yaml", self.finding(report, "used-not-selected", brain="topic-b")["message"])

    def test_item_pages_and_people_references(self):
        write(self.root / "topic-a" / "ingest" / "item-pages.tsv",
              "item\tpage\nacme/web-alpha\tacme-alpha\nacme/web-beta\tno-such-page\nacme/web-ghost\tacme-alpha\n")
        people = self.ws.library / "people.yaml"
        people.write_text(people.read_text(encoding="utf-8") + "cy:\n  name: Cy Guest\n  appearances:\n"
                          "  - item: acme/web-ghost\n    role: guest\n", encoding="utf-8")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.finding(report, "item-pages-unknown-page", item="acme/web-beta")
        # One problem for the unknown item, whether a brain or people.yaml names it.
        ghost = self.finding(report, "item-not-in-catalogue", item="acme/web-ghost")
        self.assertEqual([(r["brain"], r["where"]) for r in ghost["affects"]["references"]],
                         [(None, "library/people.yaml (appearance of Cy Guest)"),
                          ("topic-a", "ingest/item-pages.tsv:4")])
        self.assertEqual(ghost["affects"]["brains"], ["topic-a"])

    # --- damaged input: report what could not be checked, keep checking the rest ----------------

    def assert_no_internal_errors(self, report):
        """Anticipated damage is handled where it happens, never by the last-resort error guard."""
        self.assertEqual([u for u in report["unchecked"] if u["reason"] == "error"], [])

    def unchecked(self, report, **match):
        hits = [u for u in report["unchecked"] if all(u.get(k) == v for k, v in match.items())]
        self.assertEqual(len(hits), 1, f"expected one unchecked entry {match}; got {report['unchecked']}")
        return hits[0]

    def test_broken_yaml_is_reported_and_the_rest_is_still_checked(self):
        write(self.ws.library / "acme" / "sources.yaml", "sources: [unclosed\n")
        write(self.ws.library / "people.yaml", "ada: {name: Ada\n")
        write(self.root / "topic-b" / "selection.yaml", "items:\n  - item: acme/web-alpha\n tier: A\n")
        card = self.root / "topic-a" / "brain.md"
        card.write_text(card.read_text(encoding="utf-8").replace("kind: topic", "kind: [topic"), encoding="utf-8")
        page = self.root / "topic-a" / "wiki" / "sources" / "acme-alpha.md"
        page.write_text(page.read_text(encoding="utf-8").replace("updated: 2026-01-01", "updated: 2026-13-45"),
                        encoding="utf-8")
        with open(self.root / HANDBOOK, "a", encoding="utf-8") as handle:  # unrelated damage elsewhere
            handle.write("edited\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assert_no_internal_errors(report)
        for code_name, path in (("sources-yaml-invalid", "library/acme/sources.yaml"),
                                ("people-yaml-invalid", "library/people.yaml"),
                                ("selection-invalid", "topic-b/selection.yaml"),
                                ("brain-frontmatter", "topic-a/brain.md"),
                                ("page-frontmatter", "topic-a/wiki/sources/acme-alpha.md")):
            self.assertEqual(self.finding(report, code_name, path=path)["severity"], "integrity")
            self.assertEqual(self.unchecked(report, path=path)["reason"], "invalid")
        self.assertIn("month must be in 1..12", self.finding(report, "page-frontmatter")["message"])
        self.assertIn("body citations were still checked",
                      self.unchecked(report, path="topic-a/wiki/sources/acme-alpha.md")["skipped"])
        self.finding(report, "capture-changed", item="bravo/book-handbook")  # other checks carried on
        self.assertEqual(self.publisher(report, "acme")["coverage"]["sources"], "invalid")
        self.assertEqual(self.brain(report, "topic-b")["coverage"]["selection"], "invalid")
        # The damaged page's body citation still counts; only its frontmatter references were skipped.
        self.assertEqual(self.brain(report, "topic-a")["cited_files"], 2)
        self.assertEqual(report["summary"]["unchecked"], 5)

    def test_wrong_yaml_shapes_do_not_crash(self):
        write(self.ws.library / "people.yaml", "ada:\n  name: Ada\n  appearances: 5\nbo: just text\n")
        write(self.ws.library / "bravo" / "sources.yaml", "sources:\n- id: bravo-book\n  supersedes: [a, b]\n- 7\n")
        write(self.root / "topic-b" / "selection.yaml", "items: {acme/web-alpha: A}\n")
        write(self.root / "topic-a" / "wiki" / "topics" / "odd.md",
              f"---\ntype: topic\nsources: {ALPHA}\nitem: [acme/web-alpha]\nitems: 5\nupdated: 2026-01-01\n---\n# Odd\n")
        self.ws.capture("acme", "web", "web-gamma", "Gamma", supersedes=["00000000-alpha.md"], source_id={"a": 1})
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assert_no_internal_errors(report)
        self.assertIn("`appearances` of Ada is not a list", self.finding(report, "people-yaml-invalid")["message"])
        self.finding(report, "sources-yaml-invalid", publisher="bravo")  # the entry `7`
        self.finding(report, "sources-supersedes-unknown", publisher="bravo")
        self.finding(report, "selection-invalid", brain="topic-b")
        self.finding(report, "raw-missing-source-id", path="library/acme/raw/web/00000000-gamma.md")
        # A single string in `sources:` is one reference, not a list of characters.
        refs = audit.Audit(self.root).load_brain(self.root / "topic-a")
        self.assertIn("wiki/topics/odd.md (frontmatter sources)", refs["files"][ALPHA])

    def test_broken_hash_records(self):
        manifest = self.ws.library / "acme" / ".capture-hashes.json"
        good = manifest.read_text(encoding="utf-8")
        for label, text in (("not JSON", "{version: 1"), ("a JSON list", "[1, 2]"),
                            ("wrong version", '{"version": 2, "files": {}}'),
                            ("files is a list", '{"version": 1, "files": []}'),
                            ("not UTF-8", b"\xff\xfe{}")):
            with self.subTest(label):
                if isinstance(text, bytes):
                    manifest.write_bytes(text)
                else:
                    manifest.write_text(text, encoding="utf-8")
                code, report = self.run_audit()
                self.assertEqual(code, 1)
                self.assert_no_internal_errors(report)
                self.assertIn("capture-hash comparison",
                              self.unchecked(report, path="library/acme/.capture-hashes.json")["skipped"])
                broken = "file-not-utf8" if label == "not UTF-8" else "capture-manifest-invalid"
                self.finding(report, broken, path="library/acme/.capture-hashes.json")
                # Nothing is claimed about captures the record could not vouch for.
                for claim in ("capture-changed", "capture-deleted", "capture-unrecorded", "item-capture-lost"):
                    self.assertNotIn(claim, self.codes(report))
                self.assertNotEqual(self.publisher(report, "acme")["coverage"]["capture_hashes"], "ok")
        data = json.loads(good)
        data["files"]["web/../escape.md"] = "0" * 64
        data["files"]["web/00000000-gone.md"] = 5
        data["files"]["web/00000000-beta.md"] = "not-a-digest"
        manifest.write_text(json.dumps(data), encoding="utf-8")
        with open(self.root / ALPHA, "a", encoding="utf-8") as handle:
            handle.write("edited\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        bad = self.finding(report, "capture-manifest-invalid")
        self.assertEqual(sorted(bad["refs"]), ["web/../escape.md", "web/00000000-beta.md", "web/00000000-gone.md"])
        self.finding(report, "capture-changed", item="acme/web-alpha")  # good entries are still compared
        self.assertNotIn("capture-deleted", self.codes(report))  # a malformed entry proves nothing
        self.assertNotIn("capture-unrecorded", self.codes(report))  # beta has an entry, just a broken one
        self.assertIn("every other entry was checked", self.unchecked(report, reason="invalid")["skipped"])

    def test_text_that_is_not_utf8(self):
        (self.ws.library / "bravo" / "catalogue.tsv").write_bytes(b"id\tkind\n\xff\xfebook-handbook\tbook\n")
        raw = self.ws.library / "acme" / "raw" / "web" / "00000000-gamma.md"
        raw.write_bytes(b"---\nsource_id: web-gamma\n---\n\xe9t\xe9\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assert_no_internal_errors(report)
        self.finding(report, "file-not-utf8", path="library/bravo/catalogue.tsv")
        self.finding(report, "file-not-utf8", path="library/acme/raw/web/00000000-gamma.md")
        self.assertEqual(self.publisher(report, "bravo")["coverage"]["catalogue"], "unreadable")
        # The unreadable catalogue makes bravo references unknown, not "missing from the catalogue".
        self.assertNotIn("item-not-in-catalogue", self.codes(report))
        self.assertNotIn("people-unknown-item", self.codes(report))
        # One entry for the unreadable catalogue, marking every reference that depended on it.
        catalogue = self.unchecked(report, path="library/bravo/catalogue.tsv")
        self.assertEqual(catalogue["affects"]["items"], ["bravo/book-handbook"])
        self.assertEqual(catalogue["affects"]["brains"], ["topic-b"])
        self.assertEqual([(r["brain"], r["where"]) for r in catalogue["affects"]["references"]],
                         [(None, "library/people.yaml (appearance of Bo Author)"),
                          ("topic-b", "selection.yaml (tier A)")])
        self.assertEqual([u["path"] for u in report["unchecked"] if u.get("publisher") == "bravo"],
                         ["library/bravo/catalogue.tsv"])
        self.assertEqual(self.publisher(report, "acme")["unchecked_items"],
                         {"web-gamma": ["raw/web/00000000-gamma.md"]})

    def test_unreadable_files(self):
        targets = {self.ws.library / "bravo" / "catalogue.tsv", self.root / BETA,
                   self.root / "topic-a" / "wiki" / "topics" / "beta-topic.md"}
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        real = Path.read_bytes

        def read_bytes(path):
            if path in targets:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with patch.object(Path, "read_bytes", read_bytes):
            code, report = self.run_audit()
        self.assertEqual(code, 2)  # nothing wrong was found, but the audit is incomplete
        self.assertEqual(report["summary"]["status"], "incomplete")
        self.assert_no_internal_errors(report)
        self.assertEqual(self.codes(report, "integrity"), [])
        for path in targets:
            entry = self.unchecked(report, path=path.relative_to(self.root).as_posix())
            self.assertEqual((entry["reason"], entry["detail"]), ("unreadable", "Permission denied"))
        # Beta's capture exists but could not be read: neither captured nor lost, and its hash is not "deleted".
        acme = self.publisher(report, "acme")
        self.assertEqual(acme["coverage"]["unreadable_files"], ["raw/web/00000000-beta.md"])
        self.assertEqual(acme["unchecked_items"], {"web-beta": ["raw/web/00000000-beta.md"]})
        self.assertEqual(self.brain(report, "topic-a")["unchecked"], 1)
        self.finding(report, "item-not-captured", item="acme/web-delta")  # the rest was still checked

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs POSIX permissions and a non-root user")
    def test_unreadable_file_and_folder_on_disk(self):
        folder = self.ws.library / "acme" / "raw" / "web"
        catalogue = self.ws.library / "bravo" / "catalogue.tsv"
        catalogue.chmod(0)
        folder.chmod(0)
        try:
            code, report = self.run_audit()
        finally:
            folder.chmod(0o755)
            catalogue.chmod(0o644)
        self.assertEqual(code, 2)
        self.assert_no_internal_errors(report)
        self.assertEqual(self.unchecked(report, path="library/acme/raw/web")["reason"], "unreadable")
        self.assertEqual(self.unchecked(report, path="library/bravo/catalogue.tsv")["reason"], "unreadable")
        # Recorded captures inside the unlisted folder are not "deleted", and their items are not "lost".
        self.assertEqual(self.codes(report, "integrity"), [])
        self.assertEqual(sorted(self.publisher(report, "acme")["unchecked_items"]), ["web-alpha", "web-beta", "web-gamma"])

    def test_unlisted_folder(self):
        blocked = self.ws.library / "acme" / "raw" / "web"
        real = os.scandir

        def scandir(path="."):
            if Path(path) == blocked:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with patch.object(os, "scandir", scandir):
            code, report = self.run_audit()
        self.assertEqual(code, 2)
        self.assert_no_internal_errors(report)
        self.assertEqual(self.codes(report, "integrity"), [])
        self.assertEqual(self.publisher(report, "acme")["coverage"]["unlisted_folders"], ["raw/web"])
        self.assertEqual(self.publisher(report, "acme")["unchecked_items"]["web-alpha"],
                         ["raw/web/ (folder could not be listed)"])
        folder = self.unchecked(report, path="library/acme/raw/web")  # one entry, every dependent citation
        self.assertEqual(sorted({c["file"] for c in folder["affects"]["citations"]}), [ALPHA, BETA])
        self.assertEqual(folder["affects"]["brains"], ["topic-a", "topic-b"])
        self.assertEqual(self.brain(report, "topic-b")["lost"], 0)

    def test_files_disappearing_during_the_scan(self):
        gone = {self.root / ALPHA, self.root / "topic-b" / "wiki" / "topics" / "shared.md"}
        real = Path.read_bytes

        def read_bytes(path):
            if path in gone:
                path.unlink()  # another process removes it between listing and reading
            return real(path)

        with patch.object(Path, "read_bytes", read_bytes):
            code, report = self.run_audit()
        self.assertEqual(code, 2)
        self.assert_no_internal_errors(report)
        for path in gone:
            entry = self.unchecked(report, path=path.relative_to(self.root).as_posix())
            self.assertEqual(entry["reason"], "vanished")
            self.assertIn("run the audit again", entry["detail"])
        # Mid-scan removal is not reported as a deleted capture or a lost item: the next run will tell.
        self.assertEqual(self.codes(report, "integrity"), [])
        # A file that vanished mid-scan is a change during the audit: web-alpha's status is not settled.
        self.assertEqual(self.publisher(report, "acme")["changed_items"],
                         {"web-alpha": ["library/acme/raw/web/00000000-alpha.md"]})
        # Each vanished file also changed its folder's listing; that entry names exactly what disappeared.
        self.assertEqual(report["summary"]["changed_during_audit"], 4)
        self.assertIn("disappeared: 00000000-alpha.md", self.unchecked(report, path="library/acme/raw/web")["detail"])
        self.assertIn("disappeared: shared.md", self.unchecked(report, path="topic-b/wiki/topics")["detail"])

    def test_folders_disappearing_during_the_scan(self):
        library, ghost = self.ws.library, self.ws.library / "ghost"
        real_iterdir, real_scandir = Path.iterdir, os.scandir
        folder = self.ws.library / "acme" / "raw" / "web"

        def iterdir(path):
            entries = list(real_iterdir(path))
            return iter(entries + [ghost]) if path == library else iter(entries)

        removing = []

        def scandir(path="."):
            # shutil.rmtree scans too (by file descriptor on POSIX, by path on Windows), so skip its own calls.
            if (not removing and isinstance(path, (str, os.PathLike)) and Path(path) == folder
                    and folder.exists()):
                removing.append(folder)
                shutil.rmtree(folder)  # removed by another process just as the walk reaches it
            return real_scandir(path)

        with patch.object(Path, "iterdir", iterdir), patch.object(os, "scandir", scandir):
            code, report = self.run_audit()
        self.assertEqual(code, 2)
        self.assert_no_internal_errors(report)
        self.assertEqual(self.unchecked(report, path="library/ghost")["reason"], "vanished")
        self.assertEqual(self.unchecked(report, path="library/acme/raw/web")["reason"], "vanished")
        # Its recorded captures are really gone now, but a folder vanishing mid-scan is not evidence of
        # deletion after capture: no "deleted", "missing" or "lost" claims until an audit sees a stable tree.
        self.assertEqual(self.codes(report, "integrity"), [])
        self.assertEqual(self.publisher(report, "acme")["unchecked"], 3)

    def test_paths_that_are_folders_or_files_of_the_wrong_kind(self):
        catalogue = self.ws.library / "bravo" / "catalogue.tsv"
        catalogue.unlink()
        catalogue.mkdir()
        manifest = self.ws.library / "acme" / ".capture-hashes.json"
        manifest.unlink()
        manifest.mkdir()
        selection = self.root / "topic-a" / "selection.yaml"
        selection.unlink()
        selection.mkdir()
        code, report = self.run_audit()
        self.assertEqual(code, 2)
        self.assert_no_internal_errors(report)
        for path in ("library/bravo/catalogue.tsv", "library/acme/.capture-hashes.json", "topic-a/selection.yaml"):
            self.assertEqual(self.unchecked(report, path=path)["reason"], "unreadable")
        self.assertEqual(self.brain(report, "topic-a")["coverage"]["selection"], "unreadable")

    def test_unexpected_errors_stay_contained(self):
        real = audit.Audit.load_catalogue

        def load_catalogue(run, pub, path):
            if pub.name == "bravo":
                raise RuntimeError("simulated defect")
            return real(run, pub, path)

        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        with patch.object(audit.Audit, "load_catalogue", load_catalogue):
            code, report = self.run_audit()
        self.assertEqual(code, 2)
        error = self.unchecked(report, reason="error")
        self.assertEqual((error["path"], error["detail"]), ("library/bravo", "RuntimeError: simulated defect"))
        self.assertEqual(self.publisher(report, "bravo")["coverage"]["catalogue"], "error")
        self.finding(report, "item-not-captured", item="acme/web-delta")  # acme and the brains still checked
        self.assertEqual(self.codes(report, "integrity"), [])  # no false "missing" claims about bravo
        # The error entry itself marks what depended on bravo: topic-b's selection and citation.
        self.assertEqual(error["affects"]["brains"], ["topic-b"])
        self.assertEqual(error["affects"]["items"], ["bravo/book-handbook"])
        self.assertEqual([c["file"] for c in error["affects"]["citations"]], [HANDBOOK])

    @unittest.skipIf(os.name == "nt" or sys.platform == "darwin", "needs a file system that allows any bytes")
    def test_file_names_with_undecodable_bytes_and_newlines(self):
        folder = self.ws.library / "acme" / "raw" / "web"
        write(Path(os.fsdecode(bytes(folder) + b"/00000000-bad-\xff-name.md")), "no frontmatter\n")
        write(folder / "00000000-line\nbreak.md", "no frontmatter\n")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            audit.main(["--workspace", str(self.root), "--json"])
        report = json.loads(output.getvalue())
        paths = sorted(f["path"] for f in report["findings"] if f["code"] == "raw-frontmatter")
        self.assertEqual(paths, ["library/acme/raw/web/00000000-bad-\\xff-name.md",
                                 "library/acme/raw/web/00000000-line\nbreak.md"])
        code, text = self.text()
        self.assertIn("00000000-bad-\\xff-name.md", text)
        self.assertIn("00000000-line\\x0abreak.md", text)
        self.assertTrue(all(line == "" or not line.startswith("break.md") for line in text.split("\n")))

    # --- missing captures: several candidate items, valid older captures -----------------------

    def test_missing_capture_matching_several_items_is_not_attributed(self):
        self.ws.append_catalogue("acme", "web-guide\tpost\tGuide\t\t\t\thttps://acme.example/guide\tacme-blog\t")
        self.ws.append_catalogue("acme", "web-guide-2\tpost\tGuide 2\t\t\t\thttps://acme.example/guide-2\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-guide", "A")
        self.ws.select("topic-a", "acme/web-guide-2", "A")
        self.ws.capture("acme", "web", "web-guide-2", "Guide 2").unlink()  # recorded, then deleted
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        deleted = self.finding(report, "capture-deleted", path="library/acme/raw/web/00000000-guide-2.md")
        self.assertNotIn("item", deleted)
        self.assertEqual(deleted["candidates"], ["acme/web-guide", "acme/web-guide-2"])
        self.assertIn("whose capture it was is uncertain: acme/web-guide, acme/web-guide-2 all fit", deleted["message"])
        self.assertEqual(deleted["certainty"], "confirmed")  # the deletion is a fact; the owner is not
        owner = self.finding(report, "capture-owner-unclear")
        self.assertEqual((owner["certainty"], owner["candidates"]), ("uncertain", ["acme/web-guide", "acme/web-guide-2"]))
        # Neither item is lost, neither is plain pending work: one open question names both.
        self.assertNotIn("item-capture-lost", self.codes(report))
        self.assertNotIn("item-not-captured", self.codes(report))
        self.assertEqual(self.codes(report, "uncertain"), ["capture-owner-unclear"])
        self.assertEqual(owner["affects"]["items"], ["acme/web-guide", "acme/web-guide-2"])
        self.assertEqual(owner["affects"]["brains"], ["topic-a"])
        self.assertIn("it fits acme/web-guide, acme/web-guide-2 and nothing decides which", owner["message"])
        acme = self.publisher(report, "acme")
        self.assertEqual(acme["unattributed_missing_captures"],
                         {"raw/web/00000000-guide-2.md": {"owner": "ambiguous", "candidates": ["web-guide", "web-guide-2"]}})
        self.assertEqual(acme["lost_items"], {})
        self.assertEqual(sorted(acme["unclear_items"]), ["web-guide", "web-guide-2"])
        self.assertEqual(self.brain(report, "topic-a")["unclear"], 2)

    def test_a_captured_item_keeps_a_missing_capture_ambiguous(self):
        # `00000000-alpha-2.md` fits both web-alpha (version counter) and web-alpha-2. web-alpha already has a
        # valid capture, but that does not make web-alpha-2 the owner: no guessing.
        self.ws.append_catalogue("acme", "web-alpha-2\tpost\tAlpha 2\t\t\t\thttps://acme.example/alpha-2\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-alpha-2", "A")
        self.ws.capture("acme", "web", "web-alpha-2", "Alpha 2").unlink()
        code, report = self.run_audit()
        self.assertEqual(self.finding(report, "capture-deleted")["candidates"], ["acme/web-alpha", "acme/web-alpha-2"])
        self.assertNotIn("item-capture-lost", self.codes(report))
        owner = self.finding(report, "capture-owner-unclear")
        self.assertEqual(owner["affects"]["items"], ["acme/web-alpha", "acme/web-alpha-2"])
        acme = self.publisher(report, "acme")
        self.assertEqual(acme["unclear_items"], {"web-alpha-2": ["raw/web/00000000-alpha-2.md"]})
        self.assertEqual(acme["items_with_missing_captures"], {})  # not attributed to web-alpha either
        self.assertEqual(self.brain(report, "topic-a")["captured"], 2)

    def test_a_wiki_page_can_settle_which_item_a_missing_capture_was(self):
        self.ws.append_catalogue("acme", "web-guide\tpost\tGuide\t\t\t\thttps://acme.example/guide\tacme-blog\t")
        self.ws.append_catalogue("acme", "web-guide-2\tpost\tGuide 2\t\t\t\thttps://acme.example/guide-2\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-guide", "A")
        self.ws.select("topic-a", "acme/web-guide-2", "A")
        path = self.ws.capture("acme", "web", "web-guide-2", "Guide 2")
        write(self.root / "topic-a" / "wiki" / "sources" / "acme-guide-2.md",
              "---\ntype: source\nsources:\n- library/acme/raw/web/00000000-guide-2.md\nupdated: 2026-01-01\n"
              "publisher: acme\nitem: acme/web-guide-2\n---\n# Guide 2\n")
        path.unlink()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertEqual(self.finding(report, "capture-deleted")["item"], "acme/web-guide-2")
        self.assertIn("so acme/web-guide-2 is lost", self.finding(report, "capture-deleted")["message"])
        self.finding(report, "item-not-captured", item="acme/web-guide")  # still plain pending work
        self.assertEqual(self.codes(report, "uncertain"), [])

    def test_conflicting_page_evidence_is_not_attributed(self):
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        self.ws.capture("acme", "web", "web-gamma", "Gamma").unlink()  # the name says gamma...
        write(self.root / "topic-a" / "wiki" / "sources" / "acme-delta.md",  # ...a page says delta
              "---\ntype: source\nsources:\n- library/acme/raw/web/00000000-gamma.md\nupdated: 2026-01-01\n"
              "publisher: acme\nitem: acme/web-delta\n---\n# Delta\n")
        code, report = self.run_audit()
        self.assertEqual(self.finding(report, "capture-deleted")["candidates"], ["acme/web-delta", "acme/web-gamma"])
        # Delta is still lost: the page was written from it. The file itself is not pinned on either item.
        lost = self.finding(report, "item-capture-lost", item="acme/web-delta")
        self.assertNotIn("manifest recorded", lost["message"])
        self.assertEqual(self.publisher(report, "acme")["unattributed_missing_captures"],
                         {"raw/web/00000000-gamma.md": {"owner": "conflicting", "candidates": ["web-delta", "web-gamma"]}})
        conflict = self.finding(report, "capture-owner-conflict")
        self.assertEqual((conflict["severity"], conflict["certainty"]), ("uncertain", "uncertain"))
        self.assertIn("file name says acme/web-gamma; topic-a wiki/sources/acme-delta.md says acme/web-delta",
                      conflict["message"])

    def test_exact_names_are_attributed_without_ambiguity(self):
        for vid in ("abcdefghijk", "abcdefghijl"):
            self.ws.append_catalogue("acme", f"yt-{vid}\tvideo\tPanel\t2024-05-12\t600\t\t"
                                     f"https://www.youtube.com/watch?v={vid}\tacme-yt\t")
            self.ws.select("topic-a", f"acme/yt-{vid}", "A")
        lr.write_raw(self.ws.library / "acme" / "raw" / "yt" / "20240512-abcdefghijk-panel.md",
                     {"source_id": "yt-abcdefghijk", "publisher": "acme", "title": "Panel"}, "**[0:00]** Hi.\n")
        (self.ws.library / "acme" / "raw" / "yt" / "20240512-abcdefghijk-panel.md").unlink()
        code, report = self.run_audit()
        self.assertEqual(self.finding(report, "capture-deleted")["item"], "acme/yt-abcdefghijk")
        self.assertIn("so acme/yt-abcdefghijk is lost", self.finding(report, "capture-deleted")["message"])
        self.assertEqual(self.brain(report, "topic-a")["lost"], 1)
        self.finding(report, "item-not-captured", item="acme/yt-abcdefghijl")

    def test_a_lost_video_is_rebuilt_from_its_retained_speaker_pass_files(self):
        # library_yt.py fetch skips an item whose staging lines exist: rebuild from them instead of fetching.
        self.ws.append_catalogue("acme", "yt-abcdefghijk\tvideo\tPanel\t2024-05-12\t600\t\t"
                                 "https://www.youtube.com/watch?v=abcdefghijk\tacme-yt\t")
        self.ws.select("topic-a", "acme/yt-abcdefghijk", "A")
        raw = self.ws.library / "acme" / "raw" / "yt" / "20240512-abcdefghijk-panel.md"
        lr.write_raw(raw, {"source_id": "yt-abcdefghijk", "publisher": "acme", "title": "Panel"}, "**[0:00]** Hi.\n")
        raw.unlink()
        staging = self.ws.library / "acme" / "staging"
        write(staging / "yt-abcdefghijk.lines.json", '{"item": "yt-abcdefghijk"}')
        _, report = self.run_audit()
        self.finding(report, "capture-deleted")
        ws = self.root.as_posix()
        step = self.step(report, "capture", do="acme/yt-abcdefghijk")
        self.assertIn("from its retained speaker-pass files", step["do"])
        self.assertEqual(step["commands"], [f"python -X utf8 -I tools/diarize.py --workspace {ws} acme yt-abcdefghijk",
                                            f"python -X utf8 -I tools/finalize_raw.py --workspace {ws} acme yt-abcdefghijk"])
        self.assertFalse([c for c in self.commands_of(report) if "library_yt.py" in c])
        write(staging / "yt-abcdefghijk.diar.json", "{}")
        write(staging / "yt-abcdefghijk.names.yaml", "speakers: {}\n")
        _, report = self.run_audit()
        step = self.step(report, "capture", do="acme/yt-abcdefghijk")
        self.assertEqual(step["commands"], [f"python -X utf8 -I tools/finalize_raw.py --workspace {ws} acme yt-abcdefghijk"])
        self.assert_commands_are_real(report)

    def test_valid_older_capture_is_kept_apart_from_a_missing_recapture(self):
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        write(self.root / "topic-b" / "wiki" / "topics" / "newer.md",
              "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n"
              f"- New. ([[library/acme/raw/web/{newer.stem}]] @ ¶1)\n")
        newer.unlink()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        deleted = self.finding(report, "capture-deleted")
        self.assertEqual(deleted["item"], "acme/web-alpha")
        self.assertIn("still has a valid capture: raw/web/00000000-alpha.md", deleted["message"])
        # The deletion and topic-b's citation of it are one problem.
        self.assertEqual(deleted["path"], f"library/acme/raw/web/{newer.name}")
        self.assertIn("re-anchor citations with requote.py", deleted["message"])
        self.assertEqual(self.citations(deleted), [("topic-b", "wiki/topics/newer.md:6")])
        self.assertNotIn("reference-missing-file", self.codes(report))
        # The item is captured (by its older file), not lost and not pending; the older file is not stale.
        for code_name in ("item-capture-lost", "item-not-captured", "item-capture-unclear", "reference-superseded"):
            self.assertNotIn(code_name, self.codes(report))
        acme = self.publisher(report, "acme")
        self.assertEqual(acme["items_with_missing_captures"],
                         {"web-alpha": {"valid": ["raw/web/00000000-alpha.md"], "changed": [],
                                        "missing": [f"raw/web/{newer.name}"]}})
        self.assertEqual((acme["captured"], acme["lost"]), (2, 0))
        self.assertEqual(self.brain(report, "topic-b")["captured"], 2)

    def test_missing_older_capture_with_a_valid_newer_one(self):
        self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                        supersedes="00000000-alpha.md")
        (self.root / ALPHA).unlink()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.finding(report, "raw-supersedes-missing", item="acme/web-alpha")
        self.assertIn("00000000-alpha-recapture-20260102.md", self.finding(report, "capture-deleted")["message"])
        deleted = self.finding(report, "capture-deleted")
        self.assertIn("still has a valid capture", deleted["message"])
        self.assertEqual(deleted["affects"]["brains"], ["topic-a", "topic-b"])  # both cite the older file
        self.assertNotIn("item-capture-lost", self.codes(report))
        self.assertEqual(self.publisher(report, "acme")["items_with_missing_captures"]["web-alpha"]["missing"],
                         ["raw/web/00000000-alpha.md"])

    def test_missing_capture_that_matches_no_item(self):
        self.ws.capture("acme", "web", "web-zeta", "Zeta").unlink()
        code, report = self.run_audit()
        deleted = self.finding(report, "capture-deleted")
        self.assertNotIn("candidates", deleted)
        self.assertIn("no catalogue item matches its name", deleted["message"])
        self.assertEqual(self.publisher(report, "acme")["unattributed_missing_captures"],
                         {"raw/web/00000000-zeta.md": {"owner": "none", "candidates": []}})
        self.assertEqual(self.codes(report, "uncertain"), [])  # no candidate item: nothing to be unsure about

    # --- command line ------------------------------------------------------------------------------

    def test_filters_limit_the_report(self):
        (self.root / HANDBOOK).unlink()
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        _, full = self.run_audit()
        code, report = self.run_audit("--publisher", "acme")
        self.assertEqual((code, self.codes(report)), (0, ["item-not-captured"]))
        self.assertEqual([p["name"] for p in report["publishers"]], ["acme"])
        # Filtering selects; it never recomputes. topic-b still shows its lost bravo item, as in the full report.
        self.assertEqual(self.brain(report, "topic-b"), self.brain(full, "topic-b"))
        self.assertEqual(self.brain(report, "topic-b")["lost"], 1)
        code, report = self.run_audit("--brain", "topic-a")
        self.assertEqual([b["name"] for b in report["brains"]], ["topic-a"])
        self.assertNotIn("capture-deleted", self.codes(report))  # the deleted handbook affects topic-b only
        code, report = self.run_audit("--brain", "topic-b")
        self.assertEqual((code, self.brain(report, "topic-b")["lost"]), (1, 1))
        self.assertEqual(self.finding(report, "capture-deleted"), self.finding(full, "capture-deleted"))

    def test_text_report_sections_and_limits(self):
        for letter in "defgh":
            self.ws.append_catalogue("acme", f"web-{letter}x\tpost\t{letter}\t\t\t\thttps://acme.example/{letter}\tacme-blog\t")
            self.ws.select("topic-a", f"acme/web-{letter}x", "A")
        (self.root / BETA).unlink()
        code, text = self.text("--limit", "2")
        self.assertEqual(code, 1)
        self.assertIn("Confirmed problems (", text)
        self.assertIn("Not captured yet (pending work) (5)", text)
        self.assertIn("... 3 more lines (see --json)", text)
        self.assertIn("acme: 8 catalogued, 1 captured, 6 not captured, 1 LOST", text)
        self.assertIn("Result: integrity-issues: ", text)
        code, text = self.text("--verbose", "--publisher", "acme")
        self.assertIn("    not captured: web-gamma", text)

    def test_usage_errors_exit_2(self):
        with contextlib.redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(audit.main(["--workspace", str(self.root), "--publisher", "nobody"]), 2)
            self.assertEqual(audit.main(["--workspace", str(self.root), "--brain", "library"]), 2)
            self.assertEqual(audit.main(["--workspace", str(self.root / "library" / "acme" / "raw")]), 2)
        self.assertIn("unknown publisher(s): nobody", errors.getvalue())


    # --- overlapping problems: one answer per item, confirmed kept apart from uncertain --------------

    def dossier(self, report, item):
        hits = [d for d in report["affected_items"] if d["item"] == item]
        self.assertEqual(len(hits), 1, f"expected one dossier for {item}; got {[d['item'] for d in report['affected_items']]}")
        return hits[0]

    def assert_separated(self, report):
        """Nothing uncertain is ever counted as a confirmed problem, and vice versa."""
        for finding in report["findings"]:
            self.assertEqual(finding["certainty"], "uncertain" if finding["severity"] == "uncertain" else "confirmed")
        undecided = {m["file"] for m in report["missing_captures"] if m["owner"] in ("ambiguous", "conflicting")}
        for pub in report["publishers"]:
            for item, evidence in pub["lost_items"].items():  # an undecided file never makes an item lost
                self.assertFalse(any(f in e for f in undecided for e in evidence), (item, evidence))
            for item, info in pub["items_with_missing_captures"].items():
                self.assertFalse(set(info["missing"]) & undecided)
        for dossier in report["affected_items"]:
            self.assertTrue(all(e["code"] in {f["code"] for f in report["findings"]} | {"could-not-check"}
                                for e in dossier["confirmed"] + dossier["uncertain"]))
            self.assertFalse({e["code"] for e in dossier["confirmed"]} &
                             {"capture-owner-conflict", "capture-owner-unclear", "item-capture-unclear"})

    def test_overlap_valid_older_capture_and_missing_recapture(self):
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        newer.unlink()
        code, report = self.run_audit()
        self.assert_separated(report)
        alpha = self.dossier(report, "acme/web-alpha")
        self.assertEqual(alpha["state"], "captured")
        self.assertEqual([(c["file"], c["status"], c.get("hash"), c.get("owner")) for c in alpha["captures"]],
                         [("raw/web/00000000-alpha.md", "valid", "verified", None),
                          (f"raw/web/{newer.name}", "missing", None, "attributed")])
        self.assertEqual([e["code"] for e in alpha["confirmed"]], ["capture-deleted"])
        self.assertEqual(alpha["uncertain"], [])
        self.assertEqual(sorted(alpha["used_by"]), ["topic-a", "topic-b"])
        self.assertEqual(alpha["catalogue"]["status"], "listed")
        _, text = self.text()
        self.assertIn("acme/web-alpha: captured (a valid capture remains; another capture is missing)", text)
        self.assertIn("raw/web/00000000-alpha.md: valid (hash verified)", text)
        self.assertIn(f"raw/web/{newer.name}: MISSING (confirmed as this item's)", text)

    def test_overlap_edited_older_capture_is_not_called_valid(self):
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        newer.unlink()
        with open(self.root / ALPHA, "a", encoding="utf-8") as handle:
            handle.write("edited\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assert_separated(report)
        self.assertNotIn("still has a valid capture", json.dumps(report["findings"]))
        self.assertIn("other captures were edited after capture", self.finding(report, "capture-deleted")["message"])
        changed = self.finding(report, "capture-changed")  # one problem: the edit, and what it damaged
        self.assertIn("acme/web-alpha has no unedited capture left, so it is damaged", changed["message"])
        self.assertEqual(changed["affects"]["brains"], ["topic-a", "topic-b"])
        alpha = self.dossier(report, "acme/web-alpha")
        self.assertEqual(alpha["state"], "damaged")
        self.assertEqual([(c["status"], c.get("hash")) for c in alpha["captures"]],
                         [("changed", "changed"), ("missing", None)])
        self.assertEqual(self.publisher(report, "acme")["items_with_missing_captures"]["web-alpha"],
                         {"valid": [], "changed": ["raw/web/00000000-alpha.md"], "missing": [f"raw/web/{newer.name}"]})
        self.assertEqual(self.brain(report, "topic-a")["damaged"], 1)

    def test_overlap_conflicting_evidence_next_to_confirmed_loss(self):
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        self.ws.capture("acme", "web", "web-gamma", "Gamma").unlink()
        write(self.root / "topic-a" / "wiki" / "sources" / "acme-delta.md",
              "---\ntype: source\nsources:\n- library/acme/raw/web/00000000-gamma.md\nupdated: 2026-01-01\n"
              "publisher: acme\nitem: acme/web-delta\n---\n# Delta\n")
        write(self.root / "topic-b" / "wiki" / "sources" / "acme-beta-notes.md",  # a second brain disagrees too
              "---\ntype: source\nsources:\n- library/acme/raw/web/00000000-gamma.md\nupdated: 2026-01-01\n"
              "publisher: acme\nitem: acme/web-beta\n---\n# Beta notes\n")
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assert_separated(report)
        missing = next(m for m in report["missing_captures"] if m["file"] == "raw/web/00000000-gamma.md")
        self.assertEqual((missing["owner"], missing["item"], missing["recorded"]), ("conflicting", None, True))
        self.assertEqual(missing["cited_by"], ["topic-a", "topic-b"])
        self.assertEqual(missing["pointers"], [
            {"source": "file name", "says": ["acme/web-gamma"]},
            {"source": "topic-a wiki/sources/acme-delta.md", "says": ["acme/web-delta"]},
            {"source": "topic-b wiki/sources/acme-beta-notes.md", "says": ["acme/web-beta"]}])
        # Delta is confirmed lost on its own evidence (a page was written from it); the file stays undecided.
        delta = self.dossier(report, "acme/web-delta")
        self.assertEqual(delta["state"], "lost")
        self.assertEqual([e["code"] for e in delta["confirmed"]], ["item-capture-lost"])
        self.assertEqual([e["code"] for e in delta["uncertain"]], ["capture-owner-conflict"])
        self.assertNotIn("00000000-gamma.md", self.finding(report, "item-capture-lost")["message"])
        # Beta keeps its valid capture: the conflicting page does not make it lose anything.
        beta = self.dossier(report, "acme/web-beta")
        self.assertEqual(beta["state"], "captured")
        # The undecided file is listed as possibly beta's, never among beta's captures.
        self.assertEqual([c["status"] for c in beta["captures"]], ["valid"])
        self.assertEqual([(c["file"], c["owner"]) for c in beta["possible_captures"]],
                         [("raw/web/00000000-gamma.md", "conflicting")])
        # Only the (true) note that topic-b uses beta without selecting it; no confirmed integrity problem.
        self.assertEqual([(e["code"], e["severity"]) for e in beta["confirmed"]], [("used-not-selected", "warning")])
        self.assertEqual([e["code"] for e in beta["uncertain"]], ["capture-owner-conflict"])
        gamma = self.dossier(report, "acme/web-gamma")
        self.assertEqual((gamma["state"], gamma["confirmed"]), ("unclear", []))
        _, text = self.text()
        self.assertIn("Uncertain: needs review (1)", text)
        self.assertIn("file name says acme/web-gamma; topic-a wiki/sources/acme-delta.md says acme/web-delta; "
                      "topic-b wiki/sources/acme-beta-notes.md says acme/web-beta", text)
        self.assertIn("raw/web/00000000-gamma.md: MISSING (OWNER UNCERTAIN: evidence conflicts)", text)

    def test_overlap_unreadable_capture_and_deleted_recapture(self):
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        newer.unlink()
        real = Path.read_bytes

        def read_bytes(path):
            if path == self.root / ALPHA:
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with patch.object(Path, "read_bytes", read_bytes):
            code, report = self.run_audit()
        self.assertEqual(code, 1)  # the deleted recapture is a confirmed problem
        self.assert_separated(report)
        self.assertIn("it was the capture of acme/web-alpha", self.finding(report, "capture-deleted")["message"])
        # The older capture might be fine, so web-alpha is not called lost: that part is an open question.
        self.assertNotIn("item-capture-lost", self.codes(report))
        alpha = self.dossier(report, "acme/web-alpha")
        self.assertEqual(alpha["state"], "unchecked")
        self.assertEqual([(c["file"], c["status"]) for c in alpha["captures"]], [(f"raw/web/{newer.name}", "missing")])
        self.assertEqual([(c["file"], c["status"], c["owner"]) for c in alpha["possible_captures"]],
                         [("raw/web/00000000-alpha.md", "unreadable", "unknown")])
        self.assertEqual([e["code"] for e in alpha["confirmed"]], ["capture-deleted"])
        self.assertEqual({e["code"] for e in alpha["uncertain"]}, {"could-not-check"})

    def test_overlap_duplicate_catalogue_rows_and_ambiguous_missing_capture(self):
        self.ws.append_catalogue("acme", "web-alpha-2\tpost\tAlpha 2\t\t\t\thttps://acme.example/alpha-2\tacme-blog\t")
        self.ws.append_catalogue("acme", "web-alpha-2\tpost\tAlpha 2 again\t\t\t\thttps://acme.example/alpha-2\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-alpha-2", "A")
        self.ws.capture("acme", "web", "web-alpha-2", "Alpha 2").unlink()
        code, report = self.run_audit()
        self.assert_separated(report)
        dup = self.dossier(report, "acme/web-alpha-2")
        self.assertEqual(dup["catalogue"]["status"], "duplicate")
        self.assertEqual(len(dup["catalogue"]["lines"]), 2)
        self.assertEqual(dup["state"], "unclear")
        self.assertEqual([e["code"] for e in dup["confirmed"]], ["catalogue-duplicate-id"])
        self.assertEqual([e["code"] for e in dup["uncertain"]], ["capture-owner-unclear"])
        alpha = self.dossier(report, "acme/web-alpha")  # still captured; only a possible owner of the file
        self.assertEqual((alpha["state"], alpha["confirmed"]), ("captured", []))
        _, text = self.text()
        self.assertIn("lines 5, 6 (DUPLICATE id): Alpha 2 again", text)

    # --- several brains sharing one library: each problem once, every brain and citation marked -----

    def assert_each_problem_once(self, report):
        seen = [(f["code"], f.get("path"), f.get("item"), f.get("brain")) for f in report["findings"]]
        self.assertEqual(len(seen), len(set(seen)), f"a problem is listed twice: {seen}")
        paths = [u["path"] for u in report["unchecked"]]
        self.assertEqual(len(paths), len(set(paths)), f"an unchecked cause is listed twice: {paths}")

    def share_pending_and_unknown_items(self):
        for brain in ("topic-a", "topic-b"):
            self.ws.select(brain, "acme/web-delta", "A" if brain == "topic-a" else "B")
            self.ws.select(brain, "acme/web-ghost", "A")
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        people = self.ws.library / "people.yaml"
        people.write_text(people.read_text(encoding="utf-8") + "cy:\n  name: Cy Guest\n  appearances:\n"
                          "  - item: acme/web-ghost\n    role: guest\n", encoding="utf-8")

    def test_shared_problems_are_listed_once(self):
        (self.root / ALPHA).unlink()  # cited by both brains
        self.share_pending_and_unknown_items()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assert_each_problem_once(report)
        self.assertEqual(self.codes(report), ["capture-deleted", "item-not-captured", "item-not-in-catalogue"])
        deleted = self.finding(report, "capture-deleted")
        self.assertEqual(deleted["affects"]["brains"], ["topic-a", "topic-b"])
        self.assertEqual({c["brain"] for c in deleted["affects"]["citations"]}, {"topic-a", "topic-b"})
        pending = self.finding(report, "item-not-captured")
        self.assertIn("selected tier A by topic-a; tier B by topic-b", pending["message"])
        self.assertEqual(pending["affects"]["brains"], ["topic-a", "topic-b"])
        ghost = self.finding(report, "item-not-in-catalogue")
        self.assertEqual([(r["brain"], r["where"]) for r in ghost["affects"]["references"]],
                         [(None, "library/people.yaml (appearance of Cy Guest)"),
                          ("topic-a", "selection.yaml (tier A)"), ("topic-b", "selection.yaml (tier A)")])
        for brain in ("topic-a", "topic-b"):  # each brain row counts what reaches it
            self.assertEqual(self.brain(report, brain)["affected_by"]["integrity"], 2)
            self.assertEqual(self.brain(report, brain)["affected_by"]["pending"], 1)
        _, text = self.text()
        problems = text.split("\nConfirmed problems", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(problems.count("capture-deleted: "), 1)  # listed once as a problem ...
        attention = text.split("\nWhat needs attention", 1)[1].split("\n\n", 1)[0]
        self.assertEqual(attention.count("capture-deleted: "), 1)  # ... and once as something to act on
        self.assertIn("brains:    topic-a (2 citations, 3 references), topic-b (1 citation, 1 reference)", text)

    def brains_disagree(self):
        """Both brains cite one deleted file, and their pages name different owners for it."""
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.capture("acme", "web", "web-gamma", "Gamma").unlink()
        for brain, item in (("topic-a", "acme/web-delta"), ("topic-b", "acme/web-gamma")):
            write(self.root / brain / "wiki" / "sources" / "gamma-notes.md",
                  "---\ntype: source\nsources:\n- library/acme/raw/web/00000000-gamma.md\nupdated: 2026-01-01\n"
                  f"publisher: acme\nitem: {item}\n---\n# G\n\n- G. ([[library/acme/raw/web/00000000-gamma]] @ ¶1)\n")

    def test_brains_that_disagree_about_a_missing_file(self):
        self.brains_disagree()
        code, report = self.run_audit()
        self.assert_each_problem_once(report)
        self.assert_separated(report)
        deleted = self.finding(report, "capture-deleted")  # the fact: once, with both brains' citations
        self.assertEqual(deleted["affects"]["brains"], ["topic-a", "topic-b"])
        self.assertEqual(len(deleted["affects"]["citations"]), 4)
        conflict = self.finding(report, "capture-owner-conflict")  # the question: once, both sides kept
        self.assertIn("topic-a wiki/sources/gamma-notes.md says acme/web-delta", conflict["message"])
        self.assertIn("topic-b wiki/sources/gamma-notes.md says acme/web-gamma", conflict["message"])
        self.assertEqual(conflict["affects"]["items"], ["acme/web-delta", "acme/web-gamma"])
        self.assertEqual(conflict["affects"]["brains"], ["topic-a", "topic-b"])
        missing = next(m for m in report["missing_captures"] if m["file"] == "raw/web/00000000-gamma.md")
        self.assertEqual([p["source"] for p in missing["pointers"]],
                         ["file name", "topic-a wiki/sources/gamma-notes.md", "topic-b wiki/sources/gamma-notes.md"])
        # Each brain's own claim makes the item it named lost; neither is blamed on the disputed file.
        for item, brain in (("acme/web-delta", "topic-a"), ("acme/web-gamma", "topic-b")):
            lost = self.finding(report, "item-capture-lost", item=item)
            self.assertIn(f"{brain} wrote wiki/sources/gamma-notes.md", lost["message"])
            self.assertNotIn("00000000-gamma.md", lost["message"].replace("gamma-notes", ""))
        # Filtered to either brain, the conflict is the same entry, with the other brain's side still visible.
        for brain in ("topic-a", "topic-b"):
            _, filtered = self.run_audit("--brain", brain)
            self.assertEqual(self.finding(filtered, "capture-owner-conflict"), conflict)
            self.assertEqual(self.finding(filtered, "capture-deleted"), deleted)

    def assert_subset(self, full, filtered, label):
        """Every entry of a filtered report is the same entry of the full report: filters only select."""
        for key in ("findings", "unchecked", "publishers", "brains", "affected_items", "missing_captures"):
            for entry in filtered[key]:
                self.assertIn(entry, full[key], f"{label}: {key} entry differs from the full report")
        for key in ("tool", "version", "workspace", "read_only"):
            self.assertEqual(filtered[key], full[key])

    def test_filters_select_from_the_full_report_without_changing_it(self):
        (self.root / ALPHA).unlink()
        self.share_pending_and_unknown_items()
        self.brains_disagree()
        (self.ws.library / "bravo" / "catalogue.tsv").write_bytes(b"id\tkind\n\xffbook-handbook\tbook\n")
        _, full = self.run_audit()
        self.assertTrue(full["findings"] and full["unchecked"])
        filters = {"brain topic-a": ["--brain", "topic-a"], "brain topic-b": ["--brain", "topic-b"],
                   "publisher acme": ["--publisher", "acme"], "publisher bravo": ["--publisher", "bravo"],
                   "topic-b and bravo": ["--brain", "topic-b", "--publisher", "bravo"],
                   "both brains": ["--brain", "topic-a", "--brain", "topic-b"]}
        for label, args in filters.items():
            with self.subTest(label):
                _, filtered = self.run_audit(*args)
                self.assert_subset(full, filtered, label)
                brains = set(args[1::2]) if args[0] == "--brain" else set()
                publishers = {args[n + 1] for n, a in enumerate(args) if a == "--publisher"}
                for entry in full["findings"] + full["unchecked"]:  # and nothing that concerns it is left out
                    affects = entry["affects"]
                    in_scope = ((not brains or set(affects["brains"]) & brains)
                                and (not publishers or set(affects["publishers"]) & publishers))
                    if in_scope and affects["brains"]:
                        self.assertIn(entry, filtered["findings"] + filtered["unchecked"], f"{label}: {entry['id']}")
        _, both = self.run_audit("--brain", "topic-a", "--brain", "topic-b")
        self.assertEqual(both["findings"], full["findings"])  # every problem here reaches one of the brains
        _, only_b = self.run_audit("--brain", "topic-b")
        self.assertIn("library/bravo/catalogue.tsv", [u["path"] for u in only_b["unchecked"]])
        _, only_a = self.run_audit("--brain", "topic-a")
        self.assertNotIn("library/bravo/catalogue.tsv", [u["path"] for u in only_a["unchecked"]])

    # --- the workspace changing while the audit runs ----------------------------------------------

    NOTES = "library/acme/raw/web/00000000-notes.md"

    def missing_notes_both_brains_claim(self, claim_a="acme/web-delta", claim_b="acme/web-delta"):
        """A deleted capture both brains cite, each page naming an owner for it."""
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.capture("acme", "web", "web-delta", "Delta", name="00000000-notes.md").unlink()
        for brain, claim in (("topic-a", claim_a), ("topic-b", claim_b)):
            self.claim(brain, claim)

    def claim(self, brain, item):
        write(self.root / brain / "wiki" / "sources" / "notes.md",
              f"---\ntype: source\nsources:\n- {self.NOTES}\nupdated: 2026-01-01\npublisher: acme\nitem: {item}\n---\n"
              f"# Notes\n\n- N. ([[{self.NOTES[:-3]}]] @ ¶1)\n")

    def rename_shared_capture(self):
        """The capture both brains cite moves; topic-b's citation follows it (the other brain's does not)."""
        (self.root / ALPHA).rename(self.root / "library/acme/raw/web/00000000-alpha-2.md")
        page = self.root / "topic-b" / "wiki" / "topics" / "shared.md"
        page.write_text(page.read_text(encoding="utf-8").replace("00000000-alpha]]", "00000000-alpha-2]]"),
                        encoding="utf-8")

    def audit_with_change(self, moment, change, *args):
        """Run the real audit (JSON) with `change()` made once, at an exact moment of the run:
        `after <brain>` (that brain was just read), `before brains` (raw files read, brains not yet),
        or `analysis` (everything read; the findings are being worked out)."""
        done = []

        def once():
            if not done:
                done.append(change())

        real_load, real_discover, real_missing = (audit.Audit.load_brain, audit.Audit.discover_brains,
                                                  audit.Audit.find_missing)

        def load_brain(run, brain):
            result = real_load(run, brain)
            if moment == f"after {brain.name}":
                once()
            return result

        def discover_brains(run):
            if moment == "before brains":
                once()
            return real_discover(run)

        def find_missing(run, pub, refs):
            if moment == "analysis":
                once()
            return real_missing(run, pub, refs)

        with patch.object(audit.Audit, "load_brain", load_brain), \
                patch.object(audit.Audit, "discover_brains", discover_brains), \
                patch.object(audit.Audit, "find_missing", find_missing):
            result = self.run_audit(*args)
        self.assertEqual(done, [None], "the change was not made during the run")
        return result

    @staticmethod
    def confirmed(report):
        """What a report confirms: each problem by code and subject."""
        return {(f["code"], f.get("path") or f.get("item")) for f in report["findings"] if f["certainty"] == "confirmed"}

    def assert_settled_only(self, during, before, after):
        """A run that overlapped a change confirms nothing that neither settled state confirms."""
        stray = self.confirmed(during) - (self.confirmed(before) | self.confirmed(after))
        self.assertEqual(stray, set(), "confirmed from a mix of versions")

    def test_an_unknown_item_is_uncertain_when_the_catalogue_changes_during_the_audit(self):
        self.ws.select("topic-a", "acme/web-ghost", "A")
        _, before = self.run_audit()
        self.assertEqual(self.finding(before, "item-not-in-catalogue")["certainty"], "confirmed")
        _, during = self.audit_with_change("after topic-b", lambda: self.ws.append_catalogue(
            "acme", "web-ghost\tpost\tGhost\t\t\t\thttps://acme.example/ghost\tacme-blog\t"))
        ghost = self.finding(during, "item-not-in-catalogue")
        self.assertEqual(ghost["certainty"], "uncertain")  # the item was added while the audit ran
        self.assertIn("its inputs changed during the audit", ghost["message"])

    def test_claim_changed_after_it_was_read(self):
        self.missing_notes_both_brains_claim()
        _, before = self.run_audit()
        self.assertEqual(self.finding(before, "capture-deleted")["item"], "acme/web-delta")  # settled: agreed owner
        code, during = self.audit_with_change("after topic-b", lambda: self.claim("topic-b", "acme/web-gamma"))
        _, after = self.run_audit()
        self.assert_settled_only(during, before, after)
        self.assert_each_problem_once(during)
        # The deletion is proven by the stable hash record: confirmed. Whose it was is not.
        deleted = self.finding(during, "capture-deleted")
        self.assertEqual((deleted["certainty"], deleted.get("item")), ("confirmed", None))
        self.assertIn("its evidence changed during the audit", deleted["message"])
        owner = self.finding(during, "capture-owner-changed")
        self.assertEqual(owner["certainty"], "uncertain")
        self.assertIn("(topic-b/wiki/sources/notes.md)", owner["message"])
        self.assertIn("topic-a wiki/sources/notes.md says acme/web-delta", owner["message"])  # as read
        self.assertNotIn("item-capture-lost", self.codes(during))  # no loss from a claim in flux
        missing = next(m for m in during["missing_captures"] if m["file"] == "raw/web/00000000-notes.md")
        self.assertEqual((missing["owner"], missing["item"]), ("changed", None))
        # Delta is unsettled: the file whose owner is in flux, the page that changed, and the other page in the
        # same group of claims (its claim is set aside too, as it can no longer be weighed against the other).
        self.assertEqual(self.publisher(during, "acme")["changed_items"]["web-delta"],
                         ["library/acme/raw/web/00000000-notes.md", "topic-a/wiki/sources/notes.md",
                          "topic-b/wiki/sources/notes.md"])
        # topic-b's note rests on its changed page; topic-a's on its stable page.
        self.assertEqual(self.finding(during, "used-not-selected", brain="topic-b")["severity_as_read"], "warning")
        self.assertEqual(self.finding(during, "used-not-selected", brain="topic-a")["certainty"], "confirmed")
        self.assertEqual(self.unchecked(during, path="topic-b/wiki/sources/notes.md")["reason"], "changed")
        self.assertEqual(code, 1)
        # Once settled, the disagreement is an ordinary conflict.
        self.assertEqual(self.finding(after, "capture-owner-conflict")["certainty"], "uncertain")

    def test_same_size_change_with_the_same_timestamp_is_still_caught(self):
        """Timestamps can be coarse: a same-length edit within one tick keeps size, mtime and inode. Small
        files are compared by content too, so the claim change is still seen."""
        self.missing_notes_both_brains_claim(claim_b="acme/web-delta")
        page = self.root / "topic-b" / "wiki" / "sources" / "notes.md"

        def same_size_edit():
            info = page.stat()
            with open(page, "r+b") as handle:  # in place: same file, same length
                data = handle.read()
                handle.seek(0)
                edited = data.replace(b"acme/web-delta", b"acme/web-gamma")  # a claim of the same length
                self.assertEqual(len(edited), len(data))
                handle.write(edited)
            os.utime(page, ns=(info.st_atime_ns, info.st_mtime_ns))
            after = page.stat()
            self.assertEqual((after.st_size, after.st_mtime_ns, after.st_ino),
                             (info.st_size, info.st_mtime_ns, info.st_ino))

        _, during = self.audit_with_change("after topic-b", same_size_edit)
        self.assertEqual(self.unchecked(during, path="topic-b/wiki/sources/notes.md")["reason"], "changed")
        self.finding(during, "capture-owner-changed")
        self.assertNotIn("item-capture-lost", self.codes(during))

    def test_claim_changed_before_it_was_read_gives_the_settled_answer(self):
        self.missing_notes_both_brains_claim()
        _, during = self.audit_with_change("after topic-a", lambda: self.claim("topic-b", "acme/web-gamma"))
        _, after = self.run_audit()
        self.assertEqual(during, after)  # every read saw the new version: nothing changed under the audit

    def test_shared_capture_renamed_during_the_audit(self):
        self.missing_notes_both_brains_claim()
        _, before = self.run_audit()
        code, during = self.audit_with_change("before brains", self.rename_shared_capture)
        _, after = self.run_audit()
        self.assert_settled_only(during, before, after)
        alpha2 = "library/acme/raw/web/00000000-alpha-2.md"
        missing = self.finding(during, "reference-missing-file", path=alpha2)
        self.assertEqual((missing["certainty"], missing["severity_as_read"]), ("uncertain", "integrity"))
        self.assertEqual(missing["changed_during_audit"], [alpha2])
        self.finding(during, "capture-owner-changed", path=alpha2)
        self.assertNotIn("still has a valid capture",
                         json.dumps([f["message"] for f in during["findings"] if f["certainty"] == "confirmed"]))
        alpha = self.dossier(during, "acme/web-alpha")
        self.assertEqual(alpha["state"], "changed")
        self.assertEqual([c.get("changed_during_audit") for c in alpha["captures"]], [True])
        self.assertIn("appeared: 00000000-alpha-2.md; disappeared: 00000000-alpha.md",
                      self.unchecked(during, path="library/acme/raw/web")["detail"])
        # The unrelated missing capture in the same folder stays settled: agreed owner, confirmed loss.
        self.assertEqual(self.finding(during, "capture-deleted", path=self.NOTES)["item"], "acme/web-delta")
        self.assertEqual(code, 1)
        # Once settled, the rename is confirmed (a recorded capture is gone, a new one is unrecorded).
        self.assertEqual(self.finding(after, "capture-deleted", path=ALPHA)["certainty"], "confirmed")

    def test_shared_capture_replaced_after_it_was_read(self):
        _, before = self.run_audit()

        def replace():
            replacement = self.root / "library/acme/raw/web/.incoming"
            replacement.write_text((self.root / ALPHA).read_text(encoding="utf-8") + "**[¶3]** New text.\n",
                                   encoding="utf-8")
            replacement.replace(self.root / ALPHA)  # atomic replace of the shared capture

        code, during = self.audit_with_change("before brains", replace)
        _, after = self.run_audit()
        self.assert_settled_only(during, before, after)
        self.assertNotIn("capture-changed", self.codes(during))  # the version read matched its record
        self.assertEqual(self.unchecked(during, path=ALPHA)["detail"], "was modified or replaced after the audit read it")
        self.assertEqual(self.dossier(during, "acme/web-alpha")["state"], "changed")
        self.assertEqual(code, 2)  # nothing confirmed wrong, but not settled
        self.assertEqual(self.finding(after, "capture-changed")["certainty"], "confirmed")  # settled: edited

    def test_change_during_analysis_is_caught_afterwards(self):
        self.missing_notes_both_brains_claim()
        _, before = self.run_audit()
        _, during = self.audit_with_change("analysis", lambda: self.claim("topic-b", "acme/web-gamma"))
        _, after = self.run_audit()
        self.assert_settled_only(during, before, after)
        self.finding(during, "capture-owner-changed")
        self.assertNotIn("item-capture-lost", self.codes(during))
        deleted = self.finding(during, "capture-deleted")
        self.assertNotIn("so acme/web-delta is lost", deleted["message"] if deleted["certainty"] == "confirmed" else "")

    def test_text_report_of_a_run_that_overlapped_a_change(self):
        self.missing_notes_both_brains_claim()
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(self, "run_audit", lambda *a: (
                audit.main(["--workspace", str(self.root), *a]), None)):
            self.audit_with_change("before brains", self.rename_shared_capture)
        text = output.getvalue()
        parts = text.split("\nUncertain: needs review")
        self.assertEqual(len(parts), 2)
        self.assertIn("Changed during the audit (", parts[1])
        self.assertIn("00000000-alpha-2.md: changed: appeared while the audit was running", parts[1])
        self.assertIn("(as read it would be integrity)", parts[1])
        self.assertNotIn("00000000-alpha-2.md", parts[0].split("Confirmed problems")[-1])
        self.assertIn("acme/web-alpha: CHANGED DURING THE AUDIT: not settled, run the audit again", text)
        self.assertIn("; run the audit again for a settled answer", text.rstrip().split("\n")[-1])

    # --- what needs attention: the repair checklist ----------------------------------------------

    def build_attention_example(self, protect_b=False):
        """Two brains sharing captures, with one confirmed problem of each kind the checklist repairs."""
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        write(self.root / "topic-b" / "wiki" / "topics" / "newer.md",  # 1. a recapture deleted; the older stays
              "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n"
              f"- New. ([[library/acme/raw/web/{newer.stem}]] @ ¶1)\n")
        newer.unlink()
        write(self.root / "topic-b" / "wiki" / "topics" / "beta-notes.md",  # 2. beta's only capture deleted
              f"---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n- Beta. ([[{BETA[:-3]}]] @ ¶2)\n")
        (self.root / BETA).unlink()
        with open(self.root / HANDBOOK, "a", encoding="utf-8") as handle:  # 3. edited after capture
            handle.write("**[p. 2]** Added by hand.\n")
        for brain in ("topic-a", "topic-b"):  # 4. both brains name an item the catalogue does not list
            self.ws.select(brain, "acme/web-ghost", "A")
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")  # 5. pending work
        if protect_b:  # topic-b uses wiki edit protection: its edits go through an edit pass
            subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "wiki_edits.py"), "--brain",
                            str(self.root / "topic-b"), "record", "--init"], check=True, capture_output=True)

    def commands_of(self, report):
        return [c for s in report["checklist"] + report["next_work"] for c in s["commands"]]

    def assert_commands_are_real(self, report):
        """Every recommended command names a tool that exists, with options that tool (or its subcommand)
        accepts exactly: recommendations cannot drift from the real command lines."""
        helps = {}
        checked = 0
        names = lambda text: set(re.findall(r"(?<![\w-])(--[A-Za-z][\w-]*)", text))
        for cmd in self.commands_of(report):
            parts = shlex.split(cmd)
            self.assertEqual(parts[:4], ["python", "-X", "utf8", "-I"], cmd)
            tool = REPO / parts[4]
            self.assertTrue(tool.is_file(), f"no such tool: {parts[4]}")
            args = [("x" if a.startswith("<") and a.endswith(">") else a) for a in parts[5:]]
            top = subprocess.run([sys.executable, "-X", "utf8", "-I", str(tool), "--help"], capture_output=True,
                                 text=True, encoding="utf-8").stdout
            positional = top.split("positional arguments:", 1)[1].split("\n\n")[0] if "positional arguments:" in top else ""
            choices = re.search(r"^\s+\{([\w,-]+)\}", positional, re.M)
            head, sub = args, None
            if choices:
                sub = next((n for n, a in enumerate(args) if a in choices.group(1).split(",")), None)
                self.assertIsNotNone(sub, f"{cmd}: no subcommand")
                head = args[:sub + 1]
            key = (parts[4], tuple(head))
            if key not in helps:
                helps[key] = subprocess.run([sys.executable, "-X", "utf8", "-I", str(tool), *head, "--help"],
                                            capture_output=True, text=True, encoding="utf-8")
            self.assertEqual(helps[key].returncode, 0, f"{cmd}: {helps[key].stderr[-300:]}")
            split = len(head) - 1 if sub is not None else 0
            for n, option in enumerate(args):
                if option.startswith("--"):
                    self.assertIn(option, names(top if n < split else helps[key].stdout), f"{cmd}: {option}")
            checked += 1
        return checked

    def step(self, report, kind, **match):
        hits = [s for s in report["checklist"] + report["next_work"] if s["kind"] == kind
                and all(value in (s.get(k) if not isinstance(s.get(k), list) else " ".join(s[k]))
                        for k, value in match.items())]
        self.assertEqual(len(hits), 1, f"expected one {kind} step {match}; got {[s['id'] + ' ' + s['do'][:60] for s in hits]}")
        return hits[0]

    def test_checklist_shares_steps_across_brains_and_problems(self):
        self.build_attention_example()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        steps = report["checklist"]
        # One capture per source, however many brains need it.
        beta = self.step(report, "capture", do="acme/web-beta")
        self.assertEqual(beta["brains"], ["topic-a", "topic-b"])
        self.assertIn("(once, for topic-a, topic-b)", beta["do"])
        self.assertEqual(beta["commands"], [f"python -X utf8 -I tools/web_to_raw.py --workspace {self.root.as_posix()} fetch acme "
                                            "--items web-beta"])
        # One check per brain, one re-recording of hashes, one final audit.
        self.assertEqual(sorted(s["brains"][0] for s in steps if s["kind"] == "check"), ["topic-b"])
        self.assertEqual([s["kind"] for s in steps].count("record"), 1)
        self.assertEqual([s["kind"] for s in steps][-1], "audit")
        # Every problem names the steps that fix it; every step names the problems it fixes.
        by_id = {s["id"]: s for s in steps + report["next_work"]}
        for entry in report["attention"]:
            self.assertTrue(entry["steps"], entry)
            for step_id in entry["steps"]:
                self.assertTrue(set(entry["entries"]) & set(by_id[step_id]["fixes"]), (entry["id"], step_id))
        # Pending work is next work, not a repair, and holds nothing up.
        pending = self.step(report, "capture", do="acme/web-delta")
        self.assertTrue(pending["id"].startswith("N"))
        self.assertFalse(any(pending["id"] in s["after"] for s in steps))

    def test_checklist_order_and_blockers(self):
        self.build_attention_example()
        _, report = self.run_audit()
        steps = report["checklist"]
        position = {s["id"]: n for n, s in enumerate(steps)}
        for step in steps:  # a step only waits for steps listed before it
            self.assertTrue(all(position[a] < position[step["id"]] for a in step["after"]), step)
        move = self.step(report, "move", do="library/bravo/raw/book/handbook.md")
        book = self.step(report, "capture", do="bravo/book-handbook")
        self.assertIn(move["id"], book["after"])  # book_to_raw.py will not overwrite: move the edited file first
        self.assertIn("book_to_raw.py will not overwrite the same file name", move["do"])
        requote = self.step(report, "requote", do="library/bravo/raw/book/handbook.md")
        self.assertIn(book["id"], requote["after"])  # the new capture lands on the same path: re-anchor on it
        edit = self.step(report, "edit", do="topic-b")
        alpha = self.step(report, "requote", do="library/acme/raw/web/00000000-alpha.md")
        self.assertIn(edit["id"], alpha["after"])
        check = self.step(report, "check", do="topic-b")
        self.assertLessEqual({requote["id"], alpha["id"]}, set(check["after"]))
        checkpoint = self.step(report, "checkpoint")
        # topic-b still cites the beta capture the checkpoint's follow-up brings back: check_wiki.py would fail
        # before that, so its check waits for the checkpoint.
        self.assertIn(checkpoint["id"], check["after"])
        beta = self.step(report, "capture", do="acme/web-beta")
        self.assertEqual(checkpoint["after"], [beta["id"]])  # its new file name comes from the page: audit again
        record = self.step(report, "record")
        self.assertLessEqual({move["id"], book["id"], beta["id"]}, set(record["after"]))
        # Nothing here needs deciding before a loss is accepted, so hashes are re-recorded before the checkpoint:
        # the checkpoint's audit then already shows the recorded state.
        self.assertNotIn(checkpoint["id"], record["after"])
        self.assertLess(steps.index(record), steps.index(checkpoint))
        self.assertEqual(record["commands"], [f"python -X utf8 -I tools/raw_guard.py --workspace {self.root.as_posix()} record --init"])
        audit_step = steps[-1]
        self.assertEqual(set(audit_step["after"]), {s["id"] for s in steps[:-1]})

    def test_checklist_does_not_guess(self):
        self.build_attention_example()
        _, report = self.run_audit()
        everything = json.dumps(report["checklist"])
        # The lost beta capture is captured again; what its citations need depends on the file it gets,
        # so no edit or re-anchoring is planned for it before the checkpoint.
        self.assertNotIn("00000000-beta.md at", everything)
        self.assertFalse(any("<new-capture>" in c for c in self.commands_of(report)))
        self.assertFalse(any(s["kind"] == "requote" and "00000000-beta" in s["do"] for s in report["checklist"]))
        for step in report["checklist"]:  # decisions are the owner's: facts, no commands
            if step["kind"] == "decide":
                self.assertEqual(step["commands"], [])
        ghost = self.step(report, "decide", do="acme/web-ghost")
        self.assertEqual(ghost["details"], ["topic-a: selection.yaml (tier A)", "topic-b: selection.yaml (tier A)"])

    def test_checklist_edits_follow_each_brains_edit_protection(self):
        self.build_attention_example(protect_b=True)
        _, report = self.run_audit()
        begin = self.step(report, "begin", do="topic-b")  # one pass for every edit of the brain in this checklist
        self.assertEqual(begin["commands"], [f"python -X utf8 -I tools/wiki_edits.py --brain {self.root.as_posix()}/topic-b begin"])
        edit = self.step(report, "edit", do="topic-b")
        self.assertIn("in its wiki edit pass", edit["do"])
        self.assertIn(begin["id"], edit["after"])
        self.assertEqual(edit["commands"], [  # no second begin: wiki_edits.py refuses one while a pass is open
            f"python -X utf8 -I tools/wiki_edits.py --brain {self.root.as_posix()}/topic-b write wiki/topics/newer.md --from <draft.md>"])
        begins = [c for c in self.commands_of(report) if c.endswith(" begin")]
        self.assertEqual(begins, begin["commands"])
        close = self.step(report, "close", do="topic-b")
        requotes = [s["id"] for s in report["checklist"] if s["kind"] == "requote"]
        self.assertLessEqual(set(requotes), set(close["after"]))  # close the pass after re-anchoring
        self.assertEqual(close["commands"], [f"python -X utf8 -I tools/build_wiki_index.py --brain {self.root.as_posix()}/topic-b"])
        _, plain = self.run_audit()
        self.assertTrue(self.commands_of(plain))
        (self.root / "topic-b" / "wiki" / ".agent-baseline.json").unlink()
        _, unprotected = self.run_audit()
        edit = self.step(unprotected, "edit", do="topic-b")
        self.assertIn("by editing the pages directly (this brain has no edit protection)", edit["do"])
        self.assertEqual(edit["commands"], [])
        self.assertFalse([s for s in unprotected["checklist"] if s["kind"] == "close"])

    def test_checklist_proposes_changes_to_owner_edited_pages(self):
        # wiki_edits.py write refuses a page its owner edited: the checklist proposes the change instead.
        self.build_attention_example(protect_b=True)
        with open(self.root / "topic-b" / "wiki" / "topics" / "newer.md", "a", encoding="utf-8", newline="\n") as f:
            f.write("- An owner's note.\n")
        _, report = self.run_audit()
        edit = self.step(report, "edit", do="topic-b")
        self.assertEqual(edit["commands"], [
            f"python -X utf8 -I tools/wiki_edits.py --brain {self.root.as_posix()}/topic-b propose wiki/topics/newer.md "
            "--from <draft.md> --why <why>"])
        self.assertIn("wiki/topics/newer.md: its owner edited it, so the change is proposed, not written; the owner "
                      "reviews it (wiki_edits.py review, then approve or reject)", edit["details"])
        self.assert_commands_are_real(report)

    def test_checklist_does_not_recapture_an_item_that_already_has_a_new_capture(self):
        # An edited web capture, already captured again (a dated recapture that supersedes it): the edited file
        # stays, so capture-changed stays until the hashes are re-recorded. Recapturing again would loop forever.
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        with open(self.root / ALPHA, "a", encoding="utf-8") as handle:
            handle.write("edited\n")
        _, report = self.run_audit()
        self.assertFalse([s for s in report["checklist"] if s["kind"] == "capture"])
        edits = [s for s in report["checklist"] if s["kind"] == "edit"]
        self.assertEqual(sorted(s["brains"][0] for s in edits), ["topic-a", "topic-b"])  # off the edited file
        self.assertTrue(all(change["to"] == f"library/acme/raw/web/{newer.name}" for s in edits for change in s["changes"]))
        self.step(report, "record")

    def test_checklist_does_not_repoint_citations_at_an_edited_recapture(self):
        # The cited capture is intact; its newer recapture was edited after capture. Pointing citations at the
        # damaged file (or recording its hashes) would accept the damage: capture the item again first.
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "raw_guard.py"), "--workspace",
                        str(self.root), "record", "--init"], check=True, capture_output=True)
        with open(newer, "a", encoding="utf-8") as handle:
            handle.write("edited\n")
        _, report = self.run_audit()
        self.finding(report, "capture-changed")
        everything = json.dumps(report["checklist"])
        self.assertNotIn(f"at library/acme/raw/web/{newer.name}", everything)  # no repoint to the damaged file
        self.assertFalse([s for s in report["checklist"] if s["kind"] in ("edit", "requote")])
        capture = self.step(report, "capture", do="acme/web-alpha")
        self.assertIn("--recapture", capture["commands"][0])
        record = self.step(report, "record")
        self.assertIn(capture["id"], record["after"])
        superseded = {f["id"] for f in report["findings"] if f["code"] == "reference-superseded"}
        self.assertTrue(superseded)
        self.assertLessEqual(superseded, set(capture["fixes"]))  # the citations wait for the new capture

    def test_checklist_does_not_publish_the_brain_card_as_a_wiki_page(self):
        # The card cites the deleted beta capture, which has a recapture: its citation is repointed by hand,
        # not by wiki_edits.py write (that would create wiki/brain.md and leave the card unchanged).
        self.build_attention_example(protect_b=True)
        with open(self.root / "topic-b" / "brain.md", "a", encoding="utf-8", newline="\n") as handle:
            handle.write(f"\n- Rule. ([[{BETA[:-3]}]] @ ¶1)\n")
        self.ws.capture("acme", "web", "web-beta", "Beta", name="00000000-beta-recapture-20260102.md",
                        supersedes="00000000-beta.md")
        _, report = self.run_audit()
        edit = self.step(report, "edit", do="topic-b")
        self.assertIn("brain.md", [c["page"] for c in edit["changes"]])
        self.assertFalse([c for c in edit["commands"] if " brain.md " in c])
        self.assertIn("brain.md: the brain card is not a wiki page; edit it directly (wiki_edits.py only publishes "
                      "pages inside wiki/)", edit["details"])
        self.assertTrue(all(" wiki/" in c for c in edit["commands"]), edit["commands"])

    def test_a_superseding_capture_is_found_in_the_cited_captures_folder(self):
        # Same file name in raw/web/ and raw/pod/, each recaptured: the web citation's replacement is the web one.
        pod = self.ws.capture("acme", "pod", "pod-alpha", "Pod Alpha", name="00000000-alpha.md")
        self.ws.capture("acme", "pod", "pod-alpha", "Pod Alpha", name="00000000-alpha-recapture-20260101.md",
                        supersedes=pod.name)
        web = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                              supersedes="00000000-alpha.md")
        _, report = self.run_audit()
        superseded = [f for f in report["findings"] if f["code"] == "reference-superseded"]
        self.assertTrue(superseded)
        for finding in superseded:
            self.assertIn(f"superseded by raw/web/{web.name}", finding["message"])
        targets = {c["to"] for s in report["checklist"] if s["kind"] == "edit" for c in s["changes"]}
        self.assertEqual(targets, {f"library/acme/raw/web/{web.name}"})

    def test_commands_quote_workspace_values_that_look_like_placeholders(self):
        # A publisher folder (or catalogue title) is workspace data: it is quoted even when it looks like <this>.
        line = audit.command("web_to_raw", "fetch", "<x;touch PWN;\\>", "--items", "web-a")
        self.assertEqual(shlex.split(line)[6], "<x;touch PWN;\\>")
        self.assertIn("'<x;touch PWN;\\>'", line)
        self.assertTrue(audit.command("wiki_edits", "--from", audit.DRAFT).endswith(" --from <draft.md>"))

    def test_quoted_values_reach_the_tool_unchanged_in_bash_and_powershell(self):
        values = ["Ada's Handbook", "safe'; Set-Content PWN owned; 'x", "<x;touch PWN;\\>", "$HOME and `date`",
                  "a;b c", "plain"]
        mixed = "it's $HOME; touch PWN"  # an apostrophe and a $: bash's form (PowerShell splits it, runs nothing)
        script = self.root / "argv.py"
        script.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
        head = f"{audit.shell_quote(Path(sys.executable).as_posix())} {audit.shell_quote(script.as_posix())}"
        shells = []
        if os.name != "nt" and shutil.which("bash"):
            shells.append(("bash", ["bash", "-c"], head))
        powershell = shutil.which("pwsh") or (shutil.which("powershell") if os.name == "nt" else None)
        if powershell:
            shells.append(("powershell", [powershell, "-NoProfile", "-NonInteractive", "-Command"], "& " + head))
        if not shells:
            self.skipTest("no bash or PowerShell")
        for name, run, start in shells:
            with self.subTest(shell=name):
                line = " ".join([start, *map(audit.shell_quote, values + [mixed])])
                out = subprocess.run([*run, line], cwd=self.root, capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(out.returncode, 0, out.stderr)
                got = json.loads(out.stdout)
                self.assertEqual(got[:len(values)], values)
                if name == "bash":
                    self.assertEqual(got[len(values):], [mixed])
                self.assertFalse((self.root / "PWN").exists())

    def test_an_unclosed_frontmatter_block_is_reported_not_read_as_empty(self):
        page = self.root / "topic-b" / "wiki" / "topics" / "open-front.md"
        write(page, f"---\ntype: topic\nsources:\n- {BETA}\nupdated: 2026-01-01\n# Open\n")
        _, report = self.run_audit()
        finding = self.finding(report, "page-frontmatter")
        self.assertEqual(finding["path"], "topic-b/wiki/topics/open-front.md")
        self.assertIn("frontmatter is not closed", finding["message"])
        self.assertIn("topic-b/wiki/topics/open-front.md", [u["path"] for u in report["unchecked"]])

    def test_a_wiki_page_fix_goes_through_edit_protection(self):
        # topic-b uses edit protection: a broken page is corrected in an edit pass, and an owner-edited one is
        # proposed for the owner to review.
        page = self.root / "topic-b" / "wiki" / "topics" / "shared.md"
        text = page.read_text(encoding="utf-8")
        page.write_text(text.replace("updated: 2026-01-01", "updated: 2026-13-45"), encoding="utf-8", newline="\n")
        subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "wiki_edits.py"), "--brain",
                        str(self.root / "topic-b"), "record", "--init"], check=True, capture_output=True)
        _, report = self.run_audit()
        ws = self.root.as_posix()
        fix = self.step(report, "fix", do="topic-b/wiki/topics/shared.md")
        begin = self.step(report, "begin", do="topic-b")
        self.assertIn(begin["id"], fix["after"])
        self.assertIn(fix["id"], self.step(report, "close", do="topic-b")["after"])
        self.assertEqual(fix["commands"], [f"python -X utf8 -I tools/wiki_edits.py --brain {ws}/topic-b write "
                                           "wiki/topics/shared.md --from <draft.md>"])
        self.assert_commands_are_real(report)
        with open(page, "a", encoding="utf-8", newline="\n") as handle:  # its owner edits it
            handle.write("- An owner's note.\n")
        _, report = self.run_audit()
        fix = self.step(report, "fix", do="topic-b/wiki/topics/shared.md")
        self.assertEqual(fix["commands"], [f"python -X utf8 -I tools/wiki_edits.py --brain {ws}/topic-b propose "
                                           "wiki/topics/shared.md --from <draft.md> --why <why>"])
        self.assertIn("the owner reviews it", fix["do"])

    def test_a_re_anchoring_on_its_own_begins_an_edit_pass(self):
        # topic-b's only repair is re-anchoring on an edited book capture (same path once captured again):
        # requote.py registers its writes only in an open pass, so the checklist begins one first.
        subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "wiki_edits.py"), "--brain",
                        str(self.root / "topic-b"), "record", "--init"], check=True, capture_output=True)
        with open(self.root / HANDBOOK, "a", encoding="utf-8") as handle:
            handle.write("**[p. 2]** Added by hand.\n")
        _, report = self.run_audit()
        self.assertFalse([s for s in report["checklist"] if s["kind"] == "edit"])
        begin = self.step(report, "begin", do="topic-b")
        requote = self.step(report, "requote", do="library/bravo/raw/book/handbook.md")
        self.assertIn(begin["id"], requote["after"])
        self.assertIn(requote["id"], self.step(report, "close", do="topic-b")["after"])
        self.assertFalse([c for c in requote["commands"] if " propose " in c])
        # Its owner edits the page: requote.py --apply would skip it, so its quotes are proposed.
        with open(self.root / "topic-b" / "wiki" / "topics" / "shared.md", "a", encoding="utf-8", newline="\n") as f:
            f.write("- An owner's note.\n")
        _, report = self.run_audit()
        requote = self.step(report, "requote", do="library/bravo/raw/book/handbook.md")
        self.assertEqual(requote["commands"][2:], [
            f"python -X utf8 -I tools/wiki_edits.py --brain {self.root.as_posix()}/topic-b propose "
            "wiki/topics/shared.md --from <draft.md> --why <why>"])
        self.assertIn("wiki/topics/shared.md: requote.py --apply skips it (its owner edited it): draft its "
                      "re-anchored quotes and propose them; the owner reviews them (wiki_edits.py review, then "
                      "approve or reject)", requote["details"])
        self.assert_commands_are_real(report)

    def test_checklist_with_an_edit_pass_already_open(self):
        self.build_attention_example(protect_b=True)
        subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "wiki_edits.py"), "--brain",
                        str(self.root / "topic-b"), "begin"], check=True, capture_output=True)
        _, report = self.run_audit()
        self.assertFalse([s for s in report["checklist"] if s["kind"] == "begin"])  # it would be refused
        close = self.step(report, "close", do="topic-b")
        captures = {s["id"] for s in report["checklist"] if s["kind"] in ("capture", "move")}
        self.assertLessEqual(captures, set(close["after"]))  # its pages must pass check_wiki.py before it closes
        self.assertIn(close["id"], self.step(report, "check", do="topic-b")["after"])

    def test_checklist_asks_one_ownership_question(self):
        self.missing_notes_both_brains_claim(claim_b="acme/web-gamma")
        _, report = self.run_audit()
        self.assertEqual(self.codes(report, "uncertain"), ["capture-owner-conflict"])
        owner = [s for s in report["checklist"] if s["kind"] == "decide" and s["do"].startswith("Decide whose capture")]
        self.assertEqual(len(owner), 1)  # the deletion, the conflict and the disputed losses are one decision
        lost = {f["id"] for f in report["findings"] if f["code"] == "item-capture-lost"}
        self.assertEqual(set(owner[0]["fixes"]), {self.finding(report, "capture-deleted")["id"],
                                                  self.finding(report, "capture-owner-conflict")["id"]} | lost)
        self.assertIn("Decide whose capture library/acme/raw/web/00000000-notes.md was", owner[0]["do"])
        self.assertEqual(owner[0]["details"], ["topic-a wiki/sources/notes.md says acme/web-delta",
                                               "topic-b wiki/sources/notes.md says acme/web-gamma"])
        self.assertIn(owner[0]["id"], self.step(report, "checkpoint")["after"])
        # Delta and gamma are "lost" only by those disputed claims: neither is captured before the decision.
        self.assertFalse([s for s in report["checklist"] if s["kind"] == "capture"])
        # The deleted file was recorded: its loss is not accepted (hashes re-recorded) before it is decided.
        record = self.step(report, "record")
        self.assertIn(self.step(report, "checkpoint")["id"], record["after"])

    def test_checklist_captures_a_source_once_for_every_problem_and_brain(self):
        # web-alpha's original (cited by topic-a) and its recapture (cited by topic-b) are both deleted: two
        # problems, two brains, one source. It is captured once.
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        write(self.root / "topic-b" / "wiki" / "topics" / "shared.md",
              f"---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n- N. ([[library/acme/raw/web/{newer.stem}]] @ ¶1)\n")
        (self.root / ALPHA).unlink()
        newer.unlink()
        _, report = self.run_audit()
        deleted = [f for f in report["findings"] if f["code"] == "capture-deleted"]
        self.assertEqual(len(deleted), 2)
        captures = [s for s in report["checklist"] if s["kind"] == "capture"]
        self.assertEqual(len(captures), 1)
        self.assertEqual(captures[0]["brains"], ["topic-a", "topic-b"])
        self.assertEqual(sorted(captures[0]["fixes"]), sorted(f["id"] for f in deleted))

    def test_checklist_closes_a_pass_only_after_the_checkpoint_its_pages_wait_on(self):
        self.missing_notes_both_brains_claim(claim_b="acme/web-gamma")
        subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "wiki_edits.py"), "--brain",
                        str(self.root / "topic-b"), "record", "--init"], check=True, capture_output=True)
        _, report = self.run_audit()
        steps = report["checklist"]
        position = {s["id"]: n for n, s in enumerate(steps)}
        for step in steps:  # the order follows what each step waits for, not just its kind
            self.assertTrue(all(position[a] < position[step["id"]] for a in step["after"]), step)
        close = self.step(report, "close", do="topic-b")
        checkpoint = self.step(report, "checkpoint")
        self.assertIn(checkpoint["id"], close["after"])
        self.assertGreater(position[close["id"]], position[checkpoint["id"]])
        self.assertIn("after the checkpoint", close["do"])

    def test_checklist_does_not_capture_again_what_was_captured_again_under_the_same_name(self):
        # The recorded alpha capture was deleted, then captured again under the same name (as a capture tool
        # does when the name is free). Its hash record is older than the new file: "changed". The crawl log
        # shows two captures of that path, so the checklist asks the owner and re-records; it does not capture
        # a third time.
        (self.root / ALPHA).unlink()
        lr.write_raw(self.root / ALPHA, {"source_id": "web-alpha", "publisher": "acme", "title": "Alpha",
                                         "url": "https://acme.example/alpha", "kind": "post", "published": "",
                                         "method": "page-text", "speakers": ["Ada Expert"], "speaker_method": "single"},
                     "**[¶1]** Alpha words, as the page reads now.\n")  # the page changed since the first capture
        log = self.ws.library / "acme" / "crawl-log.md"
        # The second line is how capture tools logged the path on Windows before they used forward slashes.
        windows = ALPHA.replace("/", "\\")
        log.write_text(f"- 2026-01-01T00:00:00 fetched: {ALPHA}; 4 words\n"
                       f"- 2026-02-01T00:00:00 fetched: {windows}; 4 words\n", encoding="utf-8")
        _, report = self.run_audit()
        self.finding(report, "capture-changed", path=ALPHA)
        self.assertFalse([s for s in report["checklist"] if s["kind"] == "capture"])
        decide = self.step(report, "decide", do=f"{ALPHA} differs from its recorded hash")
        self.assertIn("captured 2 times under this name", decide["do"])
        self.assertEqual(len(decide["details"]), 2)
        record = self.step(report, "record")
        self.assertIn(decide["id"], record["after"])
        # Without that evidence, an edit after capture is the only explanation: capture again.
        log.write_text(f"- 2026-01-01T00:00:00 fetched: {ALPHA}; 4 words\n", encoding="utf-8")
        _, report = self.run_audit()
        self.step(report, "capture", do="acme/web-alpha")

    def test_checklist_text_example(self):
        self.build_attention_example()
        _, text = self.text()
        section = text.split("\nWhat needs attention", 1)[1].split("\nAffected items", 1)[0]
        self.assertEqual(("What needs attention" + section).replace(self.root.as_posix(), "<ws>").replace(str(self.root), "<ws>"), ATTENTION_SNAPSHOT)

    def test_checklist_text_and_json_agree(self):
        self.build_attention_example(protect_b=True)
        _, report = self.run_audit()
        _, text = self.text()
        for step in report["checklist"] + report["next_work"]:
            self.assertIn(f"[ ] {step['id']} {step['kind'].upper()}: {step['do']}", text)
            for cmd in step["commands"]:
                self.assertIn(f"$ {cmd}", text)
        for entry in report["attention"]:
            self.assertIn(f"steps: {', '.join(entry['steps'])}", text)

    def test_checklist_follows_filters_and_stays_the_same_steps(self):
        self.build_attention_example()
        _, full = self.run_audit()
        for args in (["--brain", "topic-a"], ["--brain", "topic-b"], ["--publisher", "bravo"]):
            _, view = self.run_audit(*args)
            for key in ("attention", "checklist", "next_work"):
                for entry in view[key]:
                    self.assertIn(entry, full[key])
            steps = view["checklist"] + view["next_work"]
            ids = {s["id"] for s in steps}
            for step in steps:  # no step waits for one the view leaves out (the final re-audit only orders it)
                if step["kind"] != "audit":
                    self.assertLessEqual(set(step["after"]), ids, (args, step["do"]))
        _, only_b = self.run_audit("--brain", "topic-b")
        _, only_bravo = self.run_audit("--publisher", "bravo")
        for view in (only_b, only_bravo):  # topic-a's new capture is not topic-b's or bravo's work
            self.assertFalse([s for s in view["next_work"] if "acme/web-delta" in s["do"]])

    def test_a_filtered_checklist_keeps_what_re_recording_hashes_waits_for(self):
        # Re-recording capture hashes covers the whole workspace: topic-a's view keeps that step, so it keeps
        # bravo's repair too. Recording first would accept topic-b's edited handbook as a good capture.
        self.build_attention_example()
        _, full = self.run_audit()
        record = self.step(full, "record")
        for args in (["--brain", "topic-a"], ["--brain", "topic-b"], ["--publisher", "acme"],
                     ["--publisher", "bravo"]):
            _, view = self.run_audit(*args)
            ids = {s["id"] for s in view["checklist"] + view["next_work"]}
            if record["id"] in ids:
                waits, todo = set(), list(record["after"])
                while todo:
                    step = todo.pop()
                    waits.add(step)
                    todo += self.step_by_id(full, step)["after"]
                self.assertLessEqual(waits, ids, args)
        _, only_a = self.run_audit("--brain", "topic-a")
        self.assertIn(record["id"], {s["id"] for s in only_a["checklist"]})
        self.step(only_a, "capture", do="bravo/book-handbook")
        self.step(only_a, "move", do="library/bravo/raw/book/handbook.md")

    def test_a_filtered_checklist_keeps_what_closing_a_brain_waits_for(self):
        # topic-b (protected) cites an acme capture a recapture supersedes, and a bravo capture that is gone with
        # no recorded hash. acme's view keeps topic-b's close and check steps: check_wiki.py fails while the
        # bravo citation is unresolved, so the view keeps bravo's capture step (and whatever it waits for) too.
        self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                        supersedes="00000000-alpha.md")
        manifest = self.ws.library / "bravo" / ".capture-hashes.json"
        write(manifest, re.sub(r'\s*"[^"]*handbook\.md"\s*:\s*"[^"]*",?', "", manifest.read_text(encoding="utf-8")))
        (self.root / HANDBOOK).unlink()
        subprocess.run([sys.executable, "-X", "utf8", "-I", str(REPO / "tools" / "wiki_edits.py"), "--brain",
                        str(self.root / "topic-b"), "record", "--init"], check=True, capture_output=True)
        _, full = self.run_audit()
        self.assertTrue(any("handbook" in s["do"] for s in full["checklist"] if s["kind"] == "capture"))
        for args in (["--publisher", "acme"], ["--publisher", "bravo"], ["--brain", "topic-a"],
                     ["--brain", "topic-b"]):
            _, view = self.run_audit(*args)
            steps = view["checklist"] + view["next_work"]
            ids = {s["id"] for s in steps}
            for step in steps:
                if step["kind"] in ("close", "check"):
                    self.assertLessEqual(set(step["after"]), ids, (args, step["do"]))
        _, acme = self.run_audit("--publisher", "acme")
        self.step(acme, "close", do="topic-b")
        self.step(acme, "capture", do="bravo/book-handbook")

    def step_by_id(self, report, step_id):
        return next(s for s in report["checklist"] + report["next_work"] if s["id"] == step_id)

    def test_checklist_waits_for_a_quiet_workspace(self):
        _, clean = self.run_audit()
        self.assertEqual((clean["attention"], clean["checklist"], clean["next_work"]), ([], [], []))
        self.assertNotIn("What needs attention", self.text()[1])
        self.missing_notes_both_brains_claim()
        (self.root / BETA).unlink()  # a confirmed problem besides the change
        _, during = self.audit_with_change("after topic-b", lambda: self.claim("topic-b", "acme/web-gamma"))
        quiet = during["checklist"][0]
        self.assertEqual(quiet["kind"], "quiet")
        self.assertEqual(quiet["commands"], [f"python -X utf8 -I tools/library_audit.py --workspace {self.root.as_posix()}"])
        self.assertTrue(all(quiet["id"] in s["after"] for s in during["checklist"][1:]))
        moved = [a for a in during["attention"] if a["group"] == "changed during the audit"]
        self.assertEqual(len(moved), 1)
        self.assertIn(quiet["id"], moved[0]["steps"])

    def test_checklist_names_only_the_brain_a_problem_belongs_to(self):
        write(self.root / "topic-b" / "wiki" / "sources" / "alpha-notes.md",
              f"---\ntype: source\nsources:\n- {ALPHA}\nupdated: 2026-01-01\npublisher: acme\nitem: acme/web-beta\n---\n")
        _, report = self.run_audit()
        entry = next(a for a in report["attention"] if a["code"] == "used-not-selected")
        self.assertEqual(entry["brains"], ["topic-b"])
        decide = self.step(report, "decide", do="topic-b's wiki uses acme/web-beta")
        self.assertEqual(decide["brains"], ["topic-b"])
        self.assertNotIn("topic-a", decide["do"])

    def test_recommended_commands_are_real_tool_lines(self):
        """Many kinds of problem at once, so most of the advice is produced and checked against the tools."""
        self.build_attention_example(protect_b=True)
        self.share_pending_and_unknown_items()
        self.ws.append_catalogue("acme", "yt-abcdefghijk\tvideo\tPanel\t2024-05-12\t600\t\t"
                                 "https://www.youtube.com/watch?v=abcdefghijk\tacme-yt\t")
        write(self.ws.library / "acme" / "staging" / "yt-abcdefghijk.lines.json", '{"item": "yt-abcdefghijk"}')
        self.ws.select("topic-a", "acme/yt-abcdefghijk", "A")  # awaiting the speaker pass
        self.ws.append_catalogue("acme", "yt-bcdefghijkl\tvideo\tTalk\t2024-05-13\t600\t\t"
                                 "https://www.youtube.com/watch?v=bcdefghijkl\tacme-yt\t")
        self.ws.select("topic-b", "acme/yt-bcdefghijkl", "A")  # a video to fetch
        self.ws.capture("acme", "web", "web-orphan", "Orphan")
        _, report = self.run_audit()
        self.assertIn(f"python -X utf8 -I tools/library_yt.py --workspace {self.root.as_posix()} fetch acme --items yt-bcdefghijkl",
                      self.commands_of(report))
        self.assertGreater(self.assert_commands_are_real(report), 10)

    def test_commands_quote_paths_with_spaces(self):
        spaced = Path(self.temp.name).resolve() / "my workspace"  # resolved: no 8.3 short names (RUNNER~1)
        shutil.copytree(self.root, spaced)
        (spaced / BETA).unlink()
        _, report = self.run_audit(root=spaced)
        capture = self.step(report, "capture", do="acme/web-beta")
        self.assertEqual(capture["commands"], [
            f"python -X utf8 -I tools/web_to_raw.py --workspace {shlex.quote(spaced.as_posix())} fetch acme --items web-beta"])
        self.assertEqual(shlex.split(capture["commands"][0])[5:7], ["--workspace", spaced.as_posix()])

    # --- report formats ----------------------------------------------------------------------------

    def build_mixed(self):
        """One of each: integrity issue, unchecked file, warning and pending item."""
        newer = self.ws.capture("acme", "web", "web-alpha", "Alpha", name="00000000-alpha-recapture-20260102.md",
                                supersedes="00000000-alpha.md")
        write(self.root / "topic-b" / "wiki" / "topics" / "newer.md",
              "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n"
              f"- New. ([[library/acme/raw/web/{newer.stem}]] @ ¶1)\n")
        newer.unlink()
        self.ws.append_catalogue("acme", "web-delta\tpost\tDelta\t\t\t\thttps://acme.example/delta\tacme-blog\t")
        self.ws.select("topic-a", "acme/web-delta", "A")
        write(self.ws.library / "acme" / "raw" / "web" / "00000000-gamma.md",
              "---\nsource_id: web-gamma\npublisher: acme\nurl: https://acme.example/gamma\nkind: post\n---\n\n"
              "**[¶1]** Gamma.\n")
        (self.ws.library / "bravo" / "catalogue.tsv").write_bytes(b"id\tkind\n\xffbook-handbook\tbook\n")

    def test_json_report_structure(self):
        self.build_mixed()
        code, report = self.run_audit()
        self.assertEqual(code, 1)
        self.assertEqual(list(report), ["tool", "version", "workspace", "read_only", "filters", "summary",
                                        "attention", "checklist", "next_work", "publishers", "brains",
                                        "affected_items", "missing_captures", "findings", "unchecked"])
        self.assertEqual((report["tool"], report["version"], report["read_only"]), ("library_audit", 3, True))
        self.assertEqual(report["workspace"], str(self.root))
        self.assertEqual(report["filters"], {"publishers": [], "brains": []})
        summary = report["summary"]
        self.assertEqual(summary["status"], "integrity-issues")
        for severity in audit.SEVERITIES:  # counts match the lists they summarise
            self.assertEqual(summary[severity], sum(f["severity"] == severity for f in report["findings"]))
        self.assertEqual(summary["unchecked"], len(report["unchecked"]))
        self.assertEqual(summary["confirmed_problems"], summary["integrity"])
        self.assertEqual(summary["open_questions"], summary["uncertain"] + summary["unchecked"])
        self.assertEqual(summary["affected_items"], len(report["affected_items"]))
        self.assertEqual((summary["publishers"], summary["brains"]), (len(report["publishers"]), len(report["brains"])))
        self.assertTrue(all(summary[s] for s in ("integrity", "warning", "pending", "unchecked")))
        for finding in report["findings"]:  # certainty follows severity: only `uncertain` findings are undecided
            self.assertEqual(finding["certainty"], "uncertain" if finding["severity"] == "uncertain" else "confirmed")
        order = [audit.SEVERITIES.index(f["severity"]) for f in report["findings"]]
        self.assertEqual(order, sorted(order))
        finding_keys = {"id", "severity", "certainty", "code", "message", "publisher", "brain", "item", "path",
                        "refs", "candidates", "affects"}
        for finding in report["findings"]:
            self.assertLessEqual({"id", "severity", "certainty", "code", "message", "affects"}, set(finding))
            self.assertEqual(set(finding["affects"]), {"items", "brains", "publishers", "citations", "references"})
            self.assertLessEqual(set(finding), finding_keys)
            self.assertTrue(all(value not in (None, []) for value in finding.values()))  # absent, not null
        self.assertEqual([f["id"] for f in report["findings"]], [f"P{n}" for n in range(1, len(report["findings"]) + 1)])
        for entry in report["unchecked"]:
            self.assertLessEqual({"id", "path", "reason", "detail", "skipped", "affects"}, set(entry))
            self.assertIn(entry["reason"], {"unreadable", "vanished", "not-utf8", "invalid", "unknown", "error"})
        self.assertEqual([p["name"] for p in report["publishers"]], ["acme", "bravo"])
        acme = self.publisher(report, "acme")
        self.assertEqual(set(acme), {"name", "catalogued", "captured", "uncaptured", "awaiting_speakers", "lost",
                                     "damaged", "unclear", "unchecked", "changed", "raw_files", "hash_manifest",
                                     "coverage", "changed_items",
                                     "uncaptured_items", "awaiting_speaker_items", "lost_items", "unclear_items",
                                     "unchecked_items", "items_with_missing_captures",
                                     "unattributed_missing_captures", "brains"})
        self.assertEqual(acme["coverage"], {"sources": "ok", "catalogue": "ok", "capture_hashes": "ok",
                                            "unreadable_files": [], "unlisted_folders": [], "changed_during_audit": []})
        self.assertEqual(self.publisher(report, "bravo")["coverage"]["catalogue"], "unreadable")
        topic_a = self.brain(report, "topic-a")
        self.assertEqual(set(topic_a), {"name", "kind", "coverage", "selected", "captured", "pending", "lost",
                                        "damaged", "unclear", "unchecked", "changed", "problems", "citations",
                                        "cited_files",
                                        "publishers", "affected_by", "items"})
        self.assertEqual(topic_a["affected_by"], {"integrity": 1, "uncertain": 0, "warning": 0, "pending": 1,
                                                  "unchecked": 0})
        self.assertIn({"item": "acme/web-delta", "tier": "A", "state": "uncaptured"}, topic_a["items"])
        self.assertIn({"item": "bravo/book-handbook", "tier": "A", "state": "unchecked"},
                      self.brain(report, "topic-b")["items"])
        self.assertEqual([d["item"] for d in report["affected_items"]], ["acme/web-alpha", "bravo/book-handbook"])
        for dossier in report["affected_items"]:
            self.assertEqual(set(dossier), {"item", "state", "catalogue", "captures", "possible_captures",
                                            "confirmed", "uncertain", "used_by", "brains"})
        self.assertEqual([(m["file"], m["owner"], m["item"]) for m in report["missing_captures"]],
                         [("raw/web/00000000-alpha-recapture-20260102.md", "attributed", "acme/web-alpha")])
        # Stable output: the same workspace gives byte-identical JSON.
        first = io.StringIO()
        second = io.StringIO()
        for stream in (first, second):
            with contextlib.redirect_stdout(stream):
                audit.main(["--workspace", str(self.root), "--json"])
        self.assertEqual(first.getvalue(), second.getvalue())

    def test_json_report_with_filters(self):
        self.build_mixed()
        code, report = self.run_audit("--publisher", "bravo")
        self.assertEqual((code, report["summary"]["status"]), (1, "integrity-issues"))
        self.assertEqual(report["filters"], {"publishers": ["bravo"], "brains": []})
        self.assertEqual(self.codes(report), ["file-not-utf8"])  # acme's findings are filtered out
        self.assertEqual({u["publisher"] for u in report["unchecked"]}, {"bravo"})
        self.assertEqual([b["name"] for b in report["brains"]], ["topic-b"])  # topic-a uses nothing from bravo
        code, report = self.run_audit("--brain", "topic-a")
        self.assertTrue(all("topic-a" in f["affects"]["brains"] or not f["affects"].get("brains")
                            for f in report["findings"]))
        self.assertEqual([b["name"] for b in report["brains"]], ["topic-a"])
        self.assertEqual([p["name"] for p in report["publishers"]], ["acme"])

    def test_text_and_json_reports_agree(self):
        self.build_mixed()
        _, report = self.run_audit()
        _, text = self.text("--limit", "0")
        for finding in report["findings"]:
            subject = finding.get("item") or finding.get("path")
            self.assertIn(f"{finding['code']}: {subject}: {finding['message']}", text)
        for entry in report["unchecked"]:
            self.assertIn(f"{entry['id']} ", text)
            self.assertIn(f"{entry['path']}: {entry['reason']}: {entry['detail']}", text)
            self.assertRegex(text, r"skipped:\s+" + re.escape(entry["skipped"]))
        for finding in report["findings"]:  # every affected brain is named in that problem's block of text
            block = self.text_block(text, finding["id"])
            for brain in finding["affects"]["brains"]:
                self.assertIn(brain, block, finding["id"])
        summary = report["summary"]
        self.assertIn(f"{summary['confirmed_problems']} confirmed problems", text)
        self.assertIn(f"{summary['unchecked']} could not be checked)", text)
        for dossier in report["affected_items"]:
            self.assertIn(f"  {dossier['item']}: ", text)
            for capture in dossier["captures"]:
                self.assertIn(f"{capture['file']}: ", text)

    @staticmethod
    def text_block(text, entry_id):
        """The lines of one problem in the text report: its heading line and the indented lines under it."""
        lines = text.split("\n")
        start = next(n for n, line in enumerate(lines) if re.match(rf"\s+{entry_id} ", line))
        indent = len(lines[start]) - len(lines[start].lstrip())
        block = [lines[start]]
        for line in lines[start + 1:]:
            if not line.strip() or len(line) - len(line.lstrip()) <= indent:
                break
            block.append(line)
        return "\n".join(block)

    def test_text_report_clean_snapshot(self):
        code, text = self.text()
        self.assertEqual(code, 0)
        self.assertEqual(text.replace(self.root.as_posix(), "<ws>").replace(str(self.root), "<ws>"), """\
Library audit of <ws> (read-only: nothing was changed)

Publishers
  acme: 3 catalogued, 2 captured, 1 not captured, 2 raw files, hashes recorded
  bravo: 1 catalogued, 1 captured, 0 not captured, 1 raw file, hashes recorded

Brains
  topic-a (topic): 3 selected (A 1, B 1, C 1), 2 captured, 0 pending, 3 library references to 2 files
  topic-b (topic): 2 selected (A 2), 2 captured, 0 pending, 2 library references to 2 files

Result: clean: 0 confirmed problems, 0 open questions (0 undecidable, 0 could not be checked), 0 warnings, \
0 pending items
""")

    def test_text_report_mixed_snapshot(self):
        self.build_mixed()
        code, text = self.text()
        self.assertEqual(code, 1)
        self.assertEqual(text.replace(self.root.as_posix(), "<ws>").replace(str(self.root), "<ws>"), MIXED_SNAPSHOT)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, help="existing private scratch directory (default: system temp)")
    args, remaining = parser.parse_known_args()
    if args.scratch is not None:
        SCRATCH = args.scratch.resolve()
        if not SCRATCH.is_dir():
            parser.error("--scratch must be an existing private scratch directory")
    unittest.main(argv=[sys.argv[0], *remaining])
