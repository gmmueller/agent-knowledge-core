"""Proposal review, approval, rejection and staleness for protected wiki pages."""
import contextlib
import errno
import io
import json
from pathlib import Path
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import brainlib
import build_wiki_index
import wiki_edits

TOOLS = Path(__file__).resolve().parents[1] / "tools"
PAGE = "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n# Example\n\n## Key points\n- **Inference:** A useful thought.\n"
NAME = "topics/example.md"
OPEN = "ingest/proposals/wiki/topics/example.md"
LEGACY = "ingest/proposals/example.md"
CAPTURE = object()  # propose() default: capture the page version just before drafting
JOURNAL = "ingest/approval-in-progress.json"
KILL = """
import os, sys
sys.path.insert(0, sys.argv[1])
import wiki_edits
step, _, index = sys.argv[2].partition(":")
wiki_edits.checkpoint = lambda name, at=0: os._exit(9) if (name, at) == (step, int(index or 0)) else None
sys.argv = ["wiki_edits.py", *sys.argv[3:]]
sys.exit(wiki_edits.main())
"""
APPROVE_LINE = "Approve what you reviewed: "


def split_command(line):
    """Split a printed command the way the owner's shell would: POSIX rules, or Windows argv rules
    (after PowerShell's `&` call operator) on Windows."""
    line = line.strip()
    if os.name != "nt":
        return shlex.split(line)
    import ctypes
    from ctypes import wintypes
    if line.startswith("& "):
        line = line[2:]
    to_argv = ctypes.windll.shell32.CommandLineToArgvW
    to_argv.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    to_argv.restype = ctypes.POINTER(wintypes.LPWSTR)
    count = ctypes.c_int()
    argv = to_argv(line, ctypes.byref(count))
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        ctypes.windll.kernel32.LocalFree(argv)


class WikiProposals(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="wiki-proposals-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.brain = self.root / "example-core"
        self.write("brain.md", "---\nkind: persona\nexperts: []\n---\n# Example\n")
        self.write(f"wiki/{NAME}", PAGE)
        self.assertEqual(self.run_tool("record", "--init").returncode, 0)
        self.owner = PAGE + "- **Inference:** Owner addition.\n"
        self.write(f"wiki/{NAME}", self.owner)  # the owner edit that protects the page
        self.proposed = self.owner + "- **Inference:** Agent addition.\n"
        self.newer = self.owner + "- **Inference:** Later owner thought.\n"

    def write(self, name, text):
        brainlib.write_text(self.brain / name, text)

    def read(self, name):
        return (self.brain / name).read_text(encoding="utf-8")

    def run_tool(self, *args, tool="wiki_edits.py"):
        return subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / tool), "--brain", str(self.brain),
                               *map(str, args)], capture_output=True, text=True, encoding="utf-8")

    def version(self, page=NAME):
        """What an agent runs before reading a page it is about to draft."""
        result = self.run_tool("version", page)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def propose(self, text=None, page=NAME, why="New evidence", base=CAPTURE):
        if base is CAPTURE:
            base = self.version(page)
        draft = self.root / "draft.md"
        brainlib.write_text(draft, self.proposed if text is None else text)
        result = self.run_tool("propose", page, "--from", draft, "--why", why,
                               *(() if base is None else ("--base", base)))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.last_propose = result
        return Path(result.stdout.strip())

    def review_command(self, target=NAME):
        """Review a proposal and return the approve arguments it prints, as the owner would copy them."""
        review = self.run_tool("review", target)
        self.assertIn(review.returncode, (0, 1), review.stderr)
        words = self.printed(review.stdout, APPROVE_LINE)
        self.assertIsNotNone(words, review.stdout)
        self.assertEqual(words[0], "approve")
        self.assertEqual(words[2::2], ["--page-version", "--proposal-version"])
        return words[1:]

    def printed(self, output, label):
        """The command after `label` in the tool's output, checked to run this tool on this brain from anywhere.

        Returns the words after `--brain <brain>`, or None if no such line was printed.
        """
        lines = [line for line in output.splitlines() if line.strip().startswith(label)]
        if not lines:
            return None
        words = split_command(lines[0].strip()[len(label):])
        self.assertEqual(words[:7], [sys.executable, "-X", "utf8", "-I", str(TOOLS / "wiki_edits.py"),
                                     "--brain", str(self.brain)])
        return words[7:]

    def approve_reviewed(self, target=NAME):
        result = self.run_tool("approve", *self.review_command(target))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def current_versions(self, proposal=OPEN, page=NAME):
        """The versions a fresh review would print, for checks that must fail for another reason."""
        return ["--page-version", wiki_edits.page_version(wiki_edits.page_hash(self.brain / "wiki" / page)),
                "--proposal-version", wiki_edits.proposal_version(self.brain / proposal)]

    def closed(self, decision):
        return sorted((self.brain / "ingest/proposals-closed").rglob(f"*.{decision}.md"))

    def assert_still_open(self, proposal_text, page_text, proposal=OPEN):
        self.assertEqual(self.read(proposal), proposal_text)
        self.assertEqual(self.closed("approved") + self.closed("rejected"), [])
        self.assertEqual(self.read(f"wiki/{NAME}"), page_text)

    def assert_stale(self, target=NAME, detail="", proposal=OPEN, page=NAME):
        review = self.run_tool("review", target)
        self.assertEqual(review.returncode, 1, review.stderr)
        self.assertIn(f"State: stale: {detail}", review.stdout)
        self.assertNotIn("Approve what you reviewed", review.stdout)
        result = self.run_tool("approve", target, *self.current_versions(proposal, page))
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("is stale", result.stderr)
        self.assertIn("would overwrite the newer changes", result.stderr)

    def assert_refused_after_review(self, args, what):
        result = self.run_tool("approve", *args)
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn(f"{what} changed after your review", result.stderr)
        self.assertIn("Review the proposal again", result.stderr)

    # Capturing and recording the draft's base version -------------------------------------------

    def test_version_prints_the_full_page_version_or_none(self):
        self.assertEqual(self.version(), wiki_edits.hashes.digest(self.brain / "wiki" / NAME))
        self.assertEqual(self.version("topics/missing.md"), "none")
        self.assertEqual(self.run_tool("version", "../notes/x.md").returncode, 2)
        draft = self.root / "draft.md"
        brainlib.write_text(draft, self.proposed)
        for command in ("propose", "write"):
            result = self.run_tool(command, NAME, "--from", draft, "--base", self.version()[:12])
            self.assertEqual(result.returncode, 2, command)
            self.assertIn("--base must be the full version", result.stderr)
        self.assertEqual(wiki_edits.proposals(self.brain), [])

    def test_propose_records_the_draft_base_and_the_filing_version(self):
        base = self.version()
        path = self.propose(base=base)
        self.assertIn(f"Drafted-from: {base}\nFiled-against: {base}\n", path.read_text(encoding="utf-8"))
        proposal = wiki_edits.read_proposal(self.brain, path)
        self.assertEqual((proposal.page, proposal.base, proposal.filed), (NAME, base, base))
        self.assertEqual((proposal.content, proposal.why), (self.proposed, "New evidence"))
        self.assertEqual(proposal.version, wiki_edits.hashes.digest(path))
        self.assertEqual(self.last_propose.stderr, "")
        new_page = wiki_edits.read_proposal(self.brain, self.propose(page="topics/new.md"))
        self.assertEqual((new_page.base, new_page.filed), (None, None))

    def test_propose_without_base_still_works_and_is_approved_through_review(self):
        path = self.propose(base=None)
        self.assertIn("filed without --base", self.last_propose.stderr)
        self.assertIn("Drafted-from: unknown\n", path.read_text(encoding="utf-8"))
        review = self.run_tool("review", NAME)
        self.assertEqual(review.returncode, 1)
        self.assertIn("State: unverified", review.stdout)
        self.assertEqual(self.run_tool("approve", NAME).returncode, 2)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.owner)
        self.approve_reviewed()
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    def test_multiline_reason_stays_one_header_line(self):
        path = self.propose(why="first line\nPage: wiki/other.md")
        proposal = wiki_edits.read_proposal(self.brain, path)
        self.assertEqual((proposal.page, proposal.why), (NAME, "first line Page: wiki/other.md"))

    # An edit while the agent is drafting ---------------------------------------------------------

    def test_owner_edit_between_reading_and_filing_makes_the_proposal_stale(self):
        base = self.version()                  # 1. the agent captures the version, then reads the page
        self.write(f"wiki/{NAME}", self.newer)  # 2. the owner edits while the agent drafts
        path = self.propose(base=base)          # 3. the agent files its draft of the older page
        self.assertIn("filed as stale", self.last_propose.stderr)
        self.assert_stale(NAME, "the page changed while the proposal was being drafted")
        review = self.run_tool("review", NAME).stdout
        self.assertIn("-- **Inference:** Later owner thought.", review)  # the diff shows what would be lost
        self.assert_still_open(path.read_text(encoding="utf-8"), self.newer)
        self.assertEqual(self.run_tool("reject", NAME, "--why", "stale").returncode, 0)

    def test_page_deleted_during_drafting_makes_the_proposal_stale(self):
        base = self.version()
        (self.brain / "wiki" / NAME).unlink()
        self.propose(base=base)
        self.assertIn("filed as stale", self.last_propose.stderr)
        self.assert_stale(NAME, "the page changed while the proposal was being drafted")
        self.assertFalse((self.brain / "wiki" / NAME).exists())

    def test_page_created_during_drafting_makes_the_proposal_stale(self):
        page = "topics/new.md"
        base = self.version(page)
        self.assertEqual(base, "none")
        self.write(f"wiki/{page}", "# Owner created it first\n")
        self.propose(text=PAGE.replace("# Example", "# New"), page=page, base=base)
        self.assertIn("filed as stale", self.last_propose.stderr)
        self.assert_stale(page, "the page changed while the proposal was being drafted",
                          proposal="ingest/proposals/wiki/topics/new.md", page=page)
        self.assertEqual(self.read(f"wiki/{page}"), "# Owner created it first\n")

    def test_write_with_base_refuses_a_page_that_changed_during_drafting(self):
        self.assertEqual(self.run_tool("accept", NAME).returncode, 0)
        self.assertEqual(self.run_tool("begin").returncode, 0)
        base = self.version()
        other = self.root / "other-worker.md"
        brainlib.write_text(other, self.owner + "- **Inference:** Other worker.\n")
        self.assertEqual(self.run_tool("write", NAME, "--from", other).returncode, 0)  # registered agent write
        draft = self.root / "draft.md"
        brainlib.write_text(draft, self.proposed)
        refused = self.run_tool("write", NAME, "--from", draft, "--base", base)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("changed since the version this write started from", refused.stderr)
        self.assertIn("Other worker", self.read(f"wiki/{NAME}"))
        created = self.run_tool("write", "topics/new.md", "--from", draft, "--base", "none")
        self.assertEqual(created.returncode, 0, created.stderr)  # still absent, so the new page is written
        self.assertEqual(self.run_tool("write", "topics/new.md", "--from", draft, "--base", "none").returncode, 2)
        result = self.run_tool("write", NAME, "--from", draft, "--base", self.version())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    def test_refused_write_tells_the_agent_to_propose_with_its_base(self):
        self.assertEqual(self.run_tool("begin").returncode, 0)
        base = self.version()
        draft = self.root / "draft.md"
        brainlib.write_text(draft, self.proposed)
        refused = self.run_tool("write", NAME, "--from", draft, "--base", base)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("protected by an owner edit", refused.stderr)
        self.assertIn("--base <version the draft started from>", refused.stderr)
        self.propose(base=base)
        self.assertEqual(self.run_tool(tool="build_wiki_index.py").returncode, 0)
        self.assertIn("State: ready", self.run_tool("review", NAME).stdout)
        self.approve_reviewed()

    # Index proposals ----------------------------------------------------------------------------

    def test_index_proposal_uses_the_version_the_rebuild_started_from(self):
        self.write("wiki/index.md", "# Owner's index\n")
        self.assertEqual(self.run_tool("accept", NAME).returncode, 0)
        result = self.run_tool(tool="build_wiki_index.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = self.brain / "ingest/proposals/wiki/index.md"
        self.assertTrue(self.read("ingest/proposals/wiki/index.md").startswith("# Proposed index rebuild"))
        proposal = wiki_edits.read_proposal(self.brain, path)
        digest = wiki_edits.hashes.digest(self.brain / "wiki/index.md")
        self.assertEqual((proposal.base, proposal.filed), (digest, digest))
        self.assertEqual(wiki_edits.proposal_state(self.brain, proposal)[0], "ready")

    def test_owner_save_during_rebuild_makes_the_index_proposal_stale(self):
        self.write("wiki/index.md", "# Owner's index\n")
        self.assertEqual(self.run_tool("accept", NAME).returncode, 0)
        protected_pages = wiki_edits.protected_pages

        def save_after_snapshot(*args, **kwargs):
            protected = protected_pages(*args, **kwargs)
            self.write("wiki/index.md", "# Owner saved during rebuild\n")
            return protected

        with (patch.object(wiki_edits, "protected_pages", side_effect=save_after_snapshot),
              contextlib.redirect_stdout(io.StringIO())):
            build_wiki_index.rebuild(self.brain)
        proposal = wiki_edits.read_proposal(self.brain, self.brain / "ingest/proposals/wiki/index.md")
        self.assertNotEqual(proposal.base, proposal.filed)
        self.assert_stale("index.md", "the page changed while the proposal was being drafted",
                          proposal="ingest/proposals/wiki/index.md", page="index.md")
        self.assertEqual(self.read("wiki/index.md"), "# Owner saved during rebuild\n")

    # Review -------------------------------------------------------------------------------------

    def test_review_prints_state_versions_diff_and_the_approval_command(self):
        path = self.propose()
        before = path.read_text(encoding="utf-8")
        page = wiki_edits.page_version(wiki_edits.page_hash(self.brain / "wiki" / NAME))
        proposal = wiki_edits.hashes.digest(path)[:12]
        for target in (NAME, f"wiki/{NAME}", OPEN, path):
            with self.subTest(target=str(target)):
                result = self.run_tool("review", target)
                self.assertEqual(result.returncode, 0, result.stderr)
                for expected in (f"Proposal: {OPEN}", f"Page: wiki/{NAME}", "Why: New evidence",
                                 f"Drafted from: {page}; filed against: {page}; page now: {page}; "
                                 f"proposal version: {proposal}", "State: ready",
                                 f"approve {OPEN} --page-version {page} --proposal-version {proposal}",
                                 f"--- wiki/{NAME} (current)", f"+++ {OPEN} (proposed)",
                                 "+- **Inference:** Agent addition.", " - **Inference:** Owner addition."):
                    self.assertIn(expected, result.stdout)
                self.assertNotIn("-- **Inference:** Owner addition.", result.stdout)
        self.assertEqual(path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.owner)

    def test_review_without_arguments_covers_every_open_proposal(self):
        self.assertIn("no open proposals", self.run_tool("review").stdout)
        self.propose()
        self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
        result = self.run_tool("review")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("State: ready"), 2)
        self.assertEqual(result.stdout.count(APPROVE_LINE), 2)
        self.assertIn("Page: wiki/topics/new.md (does not exist yet)", result.stdout)
        self.assertIn("+# New", result.stdout)

    def test_review_reports_identical_and_invalid_proposals(self):
        self.propose(text=self.owner)
        identical = self.run_tool("review", NAME)
        self.assertEqual(identical.returncode, 0, identical.stderr)
        self.assertIn("State: identical", identical.stdout)
        self.assertIn("No differences.", identical.stdout)
        self.write("ingest/proposals/broken.md", "# Proposed wiki change\n\nDate: 2026-01-01\nPage: wiki/methods/x.md\n")
        self.write("ingest/proposals/bad-base.md", f"# Proposed wiki change\n\nPage: wiki/{NAME}\n"
                   "Drafted-from: abc\n\n---\n\nText\n")
        result = self.run_tool("review")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout.count("State: invalid"), 2)
        self.assertIn("unreadable 'Drafted-from:' line", result.stdout)
        self.assertEqual(self.run_tool("approve", "ingest/proposals/broken.md",
                                       *self.current_versions("ingest/proposals/broken.md")).returncode, 2)
        self.assertEqual(self.run_tool("reject", "ingest/proposals/bad-base.md").returncode, 0)
        self.assertEqual(self.run_tool("review", "topics/missing.md").returncode, 2)

    # Approval -----------------------------------------------------------------------------------

    def test_approve_needs_both_reviewed_versions(self):
        path = self.propose()
        filed = path.read_text(encoding="utf-8")
        args = self.review_command()
        for missing in (args[:1], args[:3], args[:1] + args[3:]):
            with self.subTest(args=missing):
                result = self.run_tool("approve", *missing)
                self.assertEqual(result.returncode, 2)
                self.assertIn("approve needs the versions you reviewed", result.stderr)
        for wrong in (args[:2] + ["0" * 12] + args[3:], args[:4] + ["0" * 12], args[:4] + ["abc"]):
            with self.subTest(args=wrong):
                self.assertEqual(self.run_tool("approve", *wrong).returncode, 2)
        self.assert_still_open(filed, self.owner)
        full = args[:2] + [self.version()] + args[3:4] + [wiki_edits.hashes.digest(path)]
        self.assertEqual(self.run_tool("approve", *full).returncode, 0)  # full versions work too
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    def test_approve_applies_ready_proposal_and_keeps_owner_protection(self):
        self.propose()
        baseline = wiki_edits.manifest(self.brain).read_bytes()
        result = self.approve_reviewed()
        self.assertIn(f"approved: wrote wiki/{NAME}", result.stdout)
        self.assertIn(f"accept {NAME}", result.stdout)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)
        self.assertEqual(wiki_edits.proposals(self.brain), [])
        self.assertFalse((self.brain / "ingest/proposals/wiki").exists())
        [record] = self.closed("approved")
        self.assertTrue(record.read_text(encoding="utf-8").startswith("Decision: approved\nDecided: "))
        self.assertIn(self.proposed, record.read_text(encoding="utf-8"))
        # Approval is an owner edit: the baseline is untouched, so agents still cannot overwrite the page.
        self.assertEqual(wiki_edits.manifest(self.brain).read_bytes(), baseline)
        self.assertEqual(wiki_edits.status(self.brain), {NAME: "changed"})
        self.assertEqual(self.run_tool("begin").returncode, 0)
        self.assertEqual(wiki_edits.protected_pages(self.brain), {NAME})
        draft = self.root / "agent.md"
        brainlib.write_text(draft, PAGE)
        refused = self.run_tool("write", NAME, "--from", draft)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("protected by an owner edit", refused.stderr)

    def test_approve_creates_new_page_and_accept_releases_protection(self):
        self.assertEqual(self.run_tool("accept", NAME).returncode, 0)
        self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
        self.assertEqual(self.review_command("topics/new.md")[1:3], ["--page-version", "none"])
        self.approve_reviewed("topics/new.md")
        self.assertEqual(self.read("wiki/topics/new.md"), PAGE.replace("# Example", "# New"))
        self.assertEqual(wiki_edits.status(self.brain), {"topics/new.md": "added"})
        self.assertEqual(self.run_tool("accept", "topics/new.md").returncode, 0)
        self.assertEqual(wiki_edits.status(self.brain), {})

    def test_approve_closes_identical_proposal_without_writing(self):
        self.propose(text=self.owner)
        page = self.brain / "wiki" / NAME
        page.write_bytes(page.read_bytes().replace(b"\n", b"\r\n"))  # line endings alone are not a change
        before = page.read_bytes()
        result = self.approve_reviewed()
        self.assertIn("page already matched", result.stdout)
        self.assertEqual(page.read_bytes(), before)
        self.assertEqual(len(self.closed("approved")), 1)

    def test_approve_is_refused_while_an_agent_pass_is_open(self):
        path = self.propose()
        filed = path.read_text(encoding="utf-8")
        args = self.review_command()
        self.assertEqual(self.run_tool("begin").returncode, 0)
        result = self.run_tool("approve", *args)
        self.assertEqual(result.returncode, 2)
        self.assertIn("agent pass is open", result.stderr)
        self.assert_still_open(filed, self.owner)
        self.assertEqual(self.run_tool("review", NAME).returncode, 0)  # review is read-only and always allowed
        self.assertEqual(self.run_tool(tool="build_wiki_index.py").returncode, 0)
        self.assertEqual(self.run_tool("approve", *args).returncode, 0)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    # The page changes after review -----------------------------------------------------------------

    def test_page_changed_after_review_refuses_a_ready_proposal(self):
        path = self.propose()
        filed = path.read_text(encoding="utf-8")
        args = self.review_command()
        self.write(f"wiki/{NAME}", self.newer)
        self.assert_refused_after_review(args, f"wiki/{NAME}")
        self.assert_stale(NAME, "the page changed after the draft was started")
        self.assert_still_open(filed, self.newer)
        # Restoring the version the draft started from makes the reviewed command valid again.
        self.write(f"wiki/{NAME}", self.owner)
        self.assertEqual(self.run_tool("approve", *args).returncode, 0)

    def test_page_changed_after_review_refuses_a_proposal_without_a_known_base(self):
        self.write(LEGACY, f"# Proposed wiki change\n\nDate: 2026-01-01\nPage: wiki/{NAME}\nWhy: Old\n\n---\n\n"
                   + self.proposed)
        args = self.review_command()
        self.write(f"wiki/{NAME}", self.newer)
        self.assert_refused_after_review(args, f"wiki/{NAME}")
        self.assertEqual(self.read(f"wiki/{NAME}"), self.newer)
        self.assertTrue((self.brain / LEGACY).exists())
        # Reviewing again shows the newer page in the diff; approving that review is the owner's decision.
        self.assertIn("-- **Inference:** Later owner thought.", self.run_tool("review", NAME).stdout)
        self.approve_reviewed()
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    def test_owner_save_during_approval_is_not_overwritten(self):
        path = self.propose()
        filed = path.read_text(encoding="utf-8")
        args = self.review_command()
        mid = self.owner + "- **Inference:** Saved mid-approval.\n"
        proposal_state = wiki_edits.proposal_state

        def save_after_check(*args, **kwargs):
            state = proposal_state(*args, **kwargs)
            self.write(f"wiki/{NAME}", mid)
            return state

        with patch.object(wiki_edits, "proposal_state", side_effect=save_after_check):
            with self.assertRaisesRegex(ValueError, "changed during approval"):
                wiki_edits.approve(self.brain, path, version=args[2], reviewed=args[4])
        self.assert_still_open(filed, mid)
        self.assertEqual(list((self.brain / "wiki/topics").glob(".*.tmp")), [])

    # The proposal changes after review -------------------------------------------------------------

    def test_proposal_edited_after_review_is_refused_until_reviewed_again(self):
        path = self.propose()
        args = self.review_command()
        edited = path.read_text(encoding="utf-8").replace("Agent addition", "Owner-tuned addition")
        path.write_text(edited, encoding="utf-8")
        self.assert_refused_after_review(args, OPEN)
        self.assert_still_open(edited, self.owner)
        header_only = edited.replace("Why: New evidence", "Why: Something else")
        path.write_text(header_only, encoding="utf-8")
        self.assert_refused_after_review(self.review_command()[:4] + [args[4]], OPEN)
        # Reviewing the edit prints a new command, which publishes exactly the reviewed content.
        self.approve_reviewed()
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed.replace("Agent addition", "Owner-tuned addition"))
        self.assertIn("Why: Something else", self.closed("approved")[0].read_text(encoding="utf-8"))

    def test_line_endings_alone_do_not_change_the_proposal_version(self):
        path = self.propose()
        args = self.review_command()
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
        self.assertEqual(self.run_tool("approve", *args).returncode, 0)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    def index_proposal_after_review(self):
        """Protect the index, let the builder file a proposal, and review it."""
        self.assertEqual(self.run_tool("accept", NAME).returncode, 0)
        self.write("wiki/index.md", "# Owner's index\n")
        self.assertEqual(self.run_tool(tool="build_wiki_index.py").returncode, 0)
        return self.review_command("index.md")

    def test_index_rebuild_after_review_is_refused_until_reviewed_again(self):
        args = self.index_proposal_after_review()
        self.write("wiki/topics/added.md", PAGE.replace("# Example", "# Added"))
        self.assertEqual(self.run_tool(tool="build_wiki_index.py").returncode, 0)  # refreshes the proposal
        refreshed = self.read("ingest/proposals/wiki/index.md")
        self.assertIn("[[added]]", refreshed)
        self.assert_refused_after_review(args, "ingest/proposals/wiki/index.md")
        self.assertEqual(self.read("wiki/index.md"), "# Owner's index\n")
        self.assertEqual(self.read("ingest/proposals/wiki/index.md"), refreshed)
        self.approve_reviewed("index.md")
        self.assertIn("[[added]]", self.read("wiki/index.md"))

    def test_proposal_changed_during_approval_is_not_published(self):
        path = self.propose()
        args = self.review_command()
        swapped = path.read_text(encoding="utf-8").replace("Agent addition", "Unreviewed text")
        proposal_state = wiki_edits.proposal_state

        def swap_after_check(*args, **kwargs):
            state = proposal_state(*args, **kwargs)
            path.write_text(swapped, encoding="utf-8")
            return state

        with patch.object(wiki_edits, "proposal_state", side_effect=swap_after_check):
            with self.assertRaisesRegex(ValueError, f"{OPEN} changed during approval"):
                wiki_edits.approve(self.brain, path, version=args[2], reviewed=args[4])
        self.assert_still_open(swapped, self.owner)
        self.assertEqual(list((self.brain / "wiki/topics").glob(".*.tmp")), [])

    def test_index_rebuild_waits_for_an_approval_in_progress(self):
        args = self.index_proposal_after_review()
        path = self.brain / "ingest/proposals/wiki/index.md"
        reviewed = path.read_text(encoding="utf-8")
        proposal = wiki_edits.read_proposal(self.brain, path)
        rebuilt = threading.Event()

        def rebuild():
            build_wiki_index.write_index_proposal(self.brain, "index.md", "# Rebuilt during approval\n",
                                                  base=proposal.base)
            rebuilt.set()

        rebuilder = threading.Thread(target=rebuild)
        proposal_state = wiki_edits.proposal_state

        def rebuild_after_check(*args, **kwargs):
            state = proposal_state(*args, **kwargs)
            rebuilder.start()
            self.assertFalse(rebuilt.wait(0.5))  # blocked by the approval's edit lock
            self.assertEqual(path.read_text(encoding="utf-8"), reviewed)
            return state

        with patch.object(wiki_edits, "proposal_state", side_effect=rebuild_after_check):
            wiki_edits.approve(self.brain, path, version=args[2], reviewed=args[4])
        rebuilder.join(10)
        self.assertTrue(rebuilt.is_set())
        self.assertEqual(self.read("wiki/index.md"), proposal.content)  # the reviewed content was published
        self.assertIn("# Rebuilt during approval", path.read_text(encoding="utf-8"))  # a new proposal, unreviewed

    def test_proposal_replaced_after_publishing_stays_open_for_review(self):
        path = self.propose()
        args = self.review_command()
        replacement = path.read_text(encoding="utf-8").replace("Agent addition", "Arrived after publishing")

        def replace_after_publish(step, index=0):
            if step == "published":
                path.write_text(replacement, encoding="utf-8")

        with patch.object(wiki_edits, "checkpoint", side_effect=replace_after_publish):
            _, record, written, closed = wiki_edits.approve(self.brain, path, version=args[2], reviewed=args[4])
        self.assertTrue(written)
        self.assertFalse(closed)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)
        self.assertIn("Agent addition", record.read_text(encoding="utf-8"))  # the record keeps what was approved
        self.assertNotIn("Arrived after publishing", record.read_text(encoding="utf-8"))
        self.assertEqual(path.read_text(encoding="utf-8"), replacement)
        self.assertIn("State: stale", self.run_tool("review", NAME).stdout)

    # Rejection ----------------------------------------------------------------------------------

    def test_reject_closes_proposal_with_reason_and_allows_a_new_one(self):
        self.propose()
        self.assertEqual(self.run_tool("begin").returncode, 0)  # rejecting never touches the wiki
        result = self.run_tool("reject", OPEN, "--why", "Not supported by the sources")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.owner)
        self.assertEqual(wiki_edits.proposals(self.brain), [])
        [record] = self.closed("rejected")
        text = record.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("Decision: rejected\n"))
        self.assertIn("Reason: Not supported by the sources\n", text)
        self.assertIn("Agent addition", text)
        self.propose()
        self.assertEqual(len(wiki_edits.proposals(self.brain)), 1)
        self.assertEqual(self.run_tool("reject", NAME).returncode, 0)
        self.assertEqual(len(self.closed("rejected")), 2)
        self.assertEqual(self.run_tool("reject", NAME).returncode, 2)

    # Staleness after filing -----------------------------------------------------------------------

    def test_owner_edit_after_filing_makes_the_proposal_stale(self):
        path = self.propose()
        filed = path.read_text(encoding="utf-8")
        self.write(f"wiki/{NAME}", self.newer)
        self.assert_stale(NAME, "the page changed after the draft was started")
        self.assertIn("-- **Inference:** Later owner thought.", self.run_tool("review", NAME).stdout)
        self.assert_still_open(filed, self.newer)
        self.assertEqual(self.run_tool("reject", NAME).returncode, 0)

    def test_page_deleted_or_created_after_filing_makes_the_proposal_stale(self):
        self.propose()
        (self.brain / "wiki" / NAME).unlink()
        self.assert_stale(NAME, "the page changed after the draft was started")
        self.assertFalse((self.brain / "wiki" / NAME).exists())
        self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
        self.write("wiki/topics/new.md", "# Owner created it first\n")
        self.assert_stale("topics/new.md", "the page changed after the draft was started",
                          proposal="ingest/proposals/wiki/topics/new.md", page="topics/new.md")
        self.assertEqual(self.read("wiki/topics/new.md"), "# Owner created it first\n")

    # Older proposals ------------------------------------------------------------------------------

    def test_legacy_proposal_without_versions_is_reviewed_then_approved_or_rejected(self):
        text = f"# Proposed wiki change\n\nDate: 2026-01-01\nPage: wiki/{NAME}\nWhy: Old\n\n---\n\n" + self.proposed
        self.write(LEGACY, text)
        review = self.run_tool("review", NAME)
        self.assertEqual(review.returncode, 1)
        self.assertIn("Drafted from: unknown; filed against: unknown", review.stdout)
        self.assertIn("State: unverified", review.stdout)
        args = self.review_command()
        self.assertEqual(args[0], LEGACY)
        self.assertEqual(self.run_tool("approve", NAME).returncode, 2)
        self.assertEqual(self.run_tool("approve", *args[:2], "0" * 12, *args[3:]).returncode, 2)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.owner)
        self.assertEqual(self.run_tool("reject", LEGACY, "--why", "old").returncode, 0)
        self.assertIn("Decision: rejected", self.closed("rejected")[0].read_text(encoding="utf-8"))
        self.write(LEGACY, text)
        self.approve_reviewed(LEGACY)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)
        self.assertTrue((self.brain / "ingest/proposals").is_dir())  # the queue folder itself stays

    def test_filing_time_base_is_not_trusted_as_the_draft_base(self):
        # The earlier format recorded `Base:` when the proposal was filed, not when the draft started.
        filed = wiki_edits.hashes.digest(self.brain / "wiki" / NAME)
        text = (f"# Proposed wiki change\n\nDate: 2026-01-01\nPage: wiki/{NAME}\nBase: {filed}\nWhy: Old\n\n"
                "---\n\n" + self.proposed)
        self.write(OPEN, text)
        proposal = wiki_edits.read_proposal(self.brain, self.brain / OPEN)
        self.assertIs(proposal.base, wiki_edits.UNKNOWN_BASE)
        self.assertEqual(proposal.filed, filed)
        self.assertIn("State: unverified", self.run_tool("review", NAME).stdout)
        self.assertEqual(self.run_tool("approve", NAME).returncode, 2)
        # A change after filing proves the draft is out of date, even with a fresh review.
        self.write(f"wiki/{NAME}", self.newer)
        self.assert_stale(NAME, "the page changed after the proposal was filed")
        self.assertEqual(self.run_tool("reject", NAME, "--why", "superseded").returncode, 0)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.newer)

    def test_page_with_two_open_proposals_must_be_named_by_path(self):
        self.write(LEGACY, f"# Proposed wiki change\n\nDate: 2026-01-01\nPage: wiki/{NAME}\n"
                   "Why: Old\n\n---\n\n" + self.proposed)
        self.write("ingest/proposals/example-copy.md", self.read(LEGACY))
        result = self.run_tool("review", NAME)
        self.assertEqual(result.returncode, 2)
        self.assertIn("several open proposals", result.stderr)
        self.assertEqual(self.run_tool("reject", "ingest/proposals/example-copy.md").returncode, 0)
        self.assertIn("State: unverified", self.run_tool("review", NAME).stdout)

    # Interrupted approvals -------------------------------------------------------------------------

    def kill_approval_at(self, step, args, command="approve"):
        """Run an approval in a process that is killed (os._exit) at a checkpoint, given as `step` or
        `step:index` for the index-th proposal of the approval."""
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-c", KILL, str(TOOLS), step,
                                 "--brain", str(self.brain), command, *args],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)

    @contextlib.contextmanager
    def disk_full(self, target, *, skip=0):
        """The write after `skip` writes whose temporary name contains `target` puts half the text on disk,
        then fails with ENOSPC. Temporaries are named `.<file name>.<random>.tmp`."""
        real, seen = wiki_edits.write_synced, []

        def write(path, text):
            if target in Path(path).name:
                seen.append(path)
                if len(seen) == skip + 1:
                    Path(path).write_text(text[:len(text) // 2], encoding="utf-8")
                    raise OSError(errno.ENOSPC, "No space left on device")
            return real(path, text)

        with patch.object(wiki_edits, "write_synced", side_effect=write):
            yield
        self.assertGreater(len(seen), skip, f"{target} was never written")

    def page_identity(self, page=NAME):
        stat = (self.brain / "wiki" / page).stat()
        return stat.st_ino, stat.st_mtime_ns

    def temporaries(self):
        return sorted(p.relative_to(self.brain).as_posix() for p in self.brain.rglob(".*.tmp"))

    def reset_proposal(self):
        """A fresh owner-protected page with one reviewed proposal; returns the approve arguments."""
        self.write(f"wiki/{NAME}", self.owner)
        for path in sorted(self.brain.glob("ingest/**/*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        self.propose()
        return self.review_command()

    def assert_blocked_until_recovered(self, args):
        for command in (["approve", *args], ["reject", NAME]):
            result = self.run_tool(*command)
            self.assertEqual(result.returncode, 2, command)
            self.assertIn("was interrupted", result.stderr)
            self.assertIn("recover", result.stderr)
        self.assertEqual(self.run_tool("status").returncode, 1)
        self.assertIn("Interrupted approval", self.run_tool("status").stdout)

    def assert_finished_once(self, baseline, identity, *, page_text=None, closed=True):
        """After recovery: page not rewritten, one complete record with the approved text, protection kept."""
        self.assertFalse((self.brain / JOURNAL).exists())
        self.assertEqual(self.page_identity(), identity)  # recovery never writes the page
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed if page_text is None else page_text)
        [record] = self.closed("approved")
        text = record.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("Decision: approved\nDecided: "))
        self.assertIn(f"Page: wiki/{NAME} version {wiki_edits.hashes.digest_bytes(self.proposed.encode())[:12]}",
                      text)
        self.assertTrue(text.endswith(self.proposed))
        self.assertEqual(text.count("Agent addition"), 1)
        self.assertEqual(wiki_edits.proposals(self.brain) == [], closed)
        self.assertEqual(wiki_edits.status(self.brain), {NAME: "changed"})  # still an owner-protected page
        self.assertEqual(wiki_edits.manifest(self.brain).read_bytes(), baseline)
        self.assertEqual(self.temporaries(), [])
        self.assertIn("no interrupted approval", self.run_tool("recover").stdout)
        return text

    def test_killed_before_publishing_leaves_the_proposal_open(self):
        args = self.reset_proposal()
        filed = self.read(OPEN)
        for step in ("journal", "staged"):
            with self.subTest(step=step):
                self.kill_approval_at(step, args)
                self.assertEqual(self.read(f"wiki/{NAME}"), self.owner)
                review = self.run_tool("review")
                self.assertIn("Interrupted approval (started ", review.stdout)
                self.assertIn(f"Published: no. wiki/{NAME} still has the version from before", review.stdout)
                self.assert_blocked_until_recovered(args)
                result = self.run_tool("recover")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("nothing was approved", result.stdout)
                self.assertFalse((self.brain / JOURNAL).exists())
                self.assertEqual(self.temporaries(), [])  # a killed page write leaves no temporary behind
                self.assert_still_open(filed, self.owner)
        self.assertEqual(self.run_tool("approve", *args).returncode, 0)  # the reviewed command still works
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    def test_killed_after_publishing_is_finished_without_publishing_twice(self):
        baseline = wiki_edits.manifest(self.brain).read_bytes()
        for step in ("published", "marked", "recorded", "archived"):
            with self.subTest(step=step):
                args = self.reset_proposal()
                self.kill_approval_at(step, args)
                identity = self.page_identity()
                self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)
                review = self.run_tool("review")
                self.assertEqual(review.returncode, 1)
                self.assertIn(f"Published: yes. wiki/{NAME} has the approved text", review.stdout)
                self.assertEqual(self.printed(review.stdout, "Finish it: "), ["recover"])
                self.assert_blocked_until_recovered(args)
                self.assertEqual(self.page_identity(), identity)
                result = self.run_tool("recover")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("approval finished; the proposal was closed.", result.stdout)
                self.assertIn(f"wiki/{NAME} keeps owner protection", result.stdout)
                self.assertIn("Recovered: ", self.assert_finished_once(baseline, identity))
                self.assertEqual(self.run_tool("approve", *args).returncode, 2)  # nothing left to publish

    def test_newer_edit_after_an_interrupted_publish_is_kept(self):
        baseline = wiki_edits.manifest(self.brain).read_bytes()
        args = self.reset_proposal()
        self.kill_approval_at("marked", args)  # publication was recorded in the journal
        self.write(f"wiki/{NAME}", self.newer)
        identity = self.page_identity()
        review = self.run_tool("review").stdout
        self.assertIn(f"wiki/{NAME} changed since", review)
        self.assertIn("the newer version is kept", review)
        result = self.run_tool("recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = self.assert_finished_once(baseline, identity, page_text=self.newer)
        self.assertIn("changed after it was published; the newer version was kept", record)

    def test_newer_edit_before_publication_was_recorded_keeps_proposal_open(self):
        args = self.reset_proposal()
        filed = self.read(OPEN)
        self.kill_approval_at("published", args)  # published, but the journal does not say so yet
        self.write(f"wiki/{NAME}", self.newer)
        identity = self.page_identity()
        self.assertIn("Published: unconfirmed", self.run_tool("review").stdout)
        result = self.run_tool("recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing was approved", result.stdout)
        self.assertEqual(self.page_identity(), identity)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.newer)
        [record] = sorted((self.brain / "ingest/proposals-closed").rglob("*.interrupted.md"))
        self.assertTrue(record.read_text(encoding="utf-8").endswith(self.proposed))
        self.assertEqual(self.read(OPEN), filed)
        self.assertIn("State: stale", self.run_tool("review", NAME).stdout)
        self.assertEqual(self.run_tool("reject", NAME).returncode, 0)

    def test_rebuild_before_recovery_keeps_the_index_protected(self):
        args = self.index_proposal_after_review()
        approved = wiki_edits.read_proposal(self.brain, self.brain / "ingest/proposals/wiki/index.md")
        protection = wiki_edits.status(self.brain)
        self.assertIn("index.md", protection)
        self.kill_approval_at("published", args)
        self.assertEqual(self.read("wiki/index.md"), approved.content)
        result = self.run_tool(tool="build_wiki_index.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("left unrecorded: wiki/index.md", result.stdout)  # the rebuild did not absorb the page
        self.assertEqual(self.read("wiki/index.md"), approved.content)
        result = self.run_tool("recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("changed after it was approved and stays open", result.stdout)
        [record] = self.closed("approved")
        self.assertTrue(record.read_text(encoding="utf-8").endswith(approved.text))
        self.assertEqual(wiki_edits.status(self.brain), protection)
        self.assertIn("State: identical", self.run_tool("review", "index.md").stdout)

    def test_disk_errors_before_publishing_change_nothing(self):
        args = self.reset_proposal()
        filed = self.read(OPEN)
        for target, message in ((".approval-in-progress.json.", "Could not start the approval"),
                                (".example.md.", "Could not publish wiki/topics/example.md")):
            with self.subTest(target=target):
                with self.disk_full(target), self.assertRaisesRegex(ValueError, message) as failed:
                    wiki_edits.approve(self.brain, self.brain / OPEN, version=args[2], reviewed=args[4])
                self.assertIn("nothing was published", str(failed.exception))
                self.assertFalse((self.brain / JOURNAL).exists())
                self.assertEqual(self.temporaries(), [])
                self.assert_still_open(filed, self.owner)
        self.assertEqual(self.run_tool("approve", *args).returncode, 0)

    def test_disk_errors_after_publishing_are_finished_by_recover(self):
        baseline = wiki_edits.manifest(self.brain).read_bytes()
        real_unlink = Path.unlink

        def refuse_unlink(name):
            def unlink(path, *args, **kwargs):
                if Path(path).name == name:
                    raise PermissionError(errno.EACCES, "Permission denied", str(path))
                return real_unlink(path, *args, **kwargs)
            return patch.object(Path, "unlink", unlink)

        failures = {
            "journal update": lambda: self.disk_full(".approval-in-progress.json.", skip=1),
            "half-written record": lambda: self.disk_full(".approved.md."),
            "proposal removal": lambda: refuse_unlink("example.md"),
            "journal removal": lambda: refuse_unlink("approval-in-progress.json"),
        }
        for name, failure in failures.items():
            with self.subTest(failure=name):
                args = self.reset_proposal()
                with failure(), self.assertRaisesRegex(ValueError, "was published, but the approval could not be "
                                                                   "completed") as failed:
                    wiki_edits.approve(self.brain, self.brain / OPEN, version=args[2], reviewed=args[4])
                self.assertIn("recover", str(failed.exception))
                self.assertIn("Do not run the approve command again", str(failed.exception))
                self.assertEqual(self.temporaries(), [])  # no partial record or journal is left behind
                for record in self.closed("approved"):
                    self.assertTrue(record.read_text(encoding="utf-8").endswith(self.proposed))
                identity = self.page_identity()
                self.assertIn(f"Published: yes. wiki/{NAME} has the approved text", self.run_tool("review").stdout)
                self.assert_blocked_until_recovered(args)
                result = self.run_tool("recover")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_finished_once(baseline, identity)

    def test_unreadable_journal_stops_decisions_and_is_left_for_the_owner(self):
        args = self.reset_proposal()
        self.write(JOURNAL, "{not json")
        for command in (["review"], ["status"], ["recover"], ["approve", *args], ["reject", NAME]):
            with self.subTest(command=command[0]):
                result = self.run_tool(*command)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn("approval-in-progress.json is unreadable", result.stderr)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.owner)
        self.assertEqual(self.read(JOURNAL), "{not json")
        journal = {"version": 1, "started": "now", "proposal": "../../outside.md", "proposal_version": "x",
                   "page": NAME, "page_before": None, "page_after": "y", "record": "ingest/r.md",
                   "published": True, "text": ""}
        self.write(JOURNAL, json.dumps(journal))
        self.assertIn("is unreadable", self.run_tool("recover").stderr)

    # Review plans ----------------------------------------------------------------------------------

    def make_states(self):
        """Open proposals in every state, as a realistic queue after an agent pass. Returns {name: proposal}."""
        self.assertEqual(self.run_tool("accept", NAME).returncode, 0)
        for page in ("topics/same.md", "topics/stale.md", "topics/twice.md", "rules/legacy.md"):
            self.write(f"wiki/{page}", PAGE.replace("# Example", f"# {page}"))
            self.assertEqual(self.run_tool("accept", page).returncode, 0)
        self.write(f"wiki/{NAME}", self.owner)  # owner edit that protects the page
        proposals = {"ready": self.propose()}
        proposals["new page"] = self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
        self.write("ingest/proposals/legacy.md", "# Proposed wiki change\n\nDate: 2026-01-01\nPage: wiki/rules/legacy.md\n"
                   "Why: Older proposal\n\n---\n\n" + self.read("wiki/rules/legacy.md") + "- **Inference:** Old idea.\n")
        proposals["unverified"] = self.brain / "ingest/proposals/legacy.md"
        proposals["identical"] = self.propose(text=self.read("wiki/topics/same.md"), page="topics/same.md")
        base = self.version("topics/stale.md")
        self.write("wiki/topics/stale.md", self.read("wiki/topics/stale.md") + "- **Inference:** Owner, meanwhile.\n")
        proposals["stale"] = self.propose(text=PAGE + "- **Inference:** Agent draft.\n", page="topics/stale.md", base=base)
        self.write("ingest/proposals/broken.md", "# Proposed wiki change\n\nPage: wiki/topics/x.md\n")
        proposals["invalid"] = self.brain / "ingest/proposals/broken.md"
        proposals["twice"] = self.propose(text=PAGE + "- **Inference:** First.\n", page="topics/twice.md")
        self.write("ingest/proposals/twice-again.md", "# Proposed wiki change\n\nPage: wiki/topics/twice.md\n"
                   "Why: Second\n\n---\n\n" + PAGE + "- **Inference:** Second.\n")
        proposals["twice again"] = self.brain / "ingest/proposals/twice-again.md"
        return proposals

    def make_plan(self, *targets):
        result = self.run_tool("plan", *targets)
        self.assertIn(result.returncode, (0, 1), result.stderr)
        path = self.brain / re.search(r"^plan: (\S+)$", result.stdout, re.M)[1]
        words = self.printed(result.stdout, "Approve this exact plan: ")
        if words is not None:
            self.assertEqual((words[0], words[2]), ("approve-plan", "--plan-version"))
        return result, path, (words[1:] if words else None)

    def snapshot_wiki(self):
        return {p.relative_to(self.brain).as_posix(): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in (self.brain / "wiki").rglob("*.md")}

    def open_proposals(self):
        return {p.relative_to(self.brain).as_posix(): p.read_bytes() for p in wiki_edits.proposals(self.brain)}

    def assert_nothing_published(self, wiki, queue):
        self.assertEqual(self.snapshot_wiki(), wiki)
        self.assertEqual(self.open_proposals(), queue)
        self.assertEqual(self.closed("approved") + self.closed("rejected"), [])
        self.assertFalse((self.brain / JOURNAL).exists())
        self.assertEqual(self.temporaries(), [])

    def approvable(self, proposals):
        return [proposals[name] for name in ("ready", "new page", "unverified", "identical")]

    def test_plan_shows_every_state_with_target_diff_and_blockers(self):
        proposals = self.make_states()
        queue, wiki = self.open_proposals(), self.snapshot_wiki()
        result, path, command = self.make_plan()
        self.assertEqual(result.returncode, 1)
        self.assertIsNone(command)
        self.assertIn("This plan cannot be approved: 4 of 8 proposals are blocked.", result.stdout)
        text = path.read_text(encoding="utf-8")
        self.assertEqual(path.parent, self.brain / "ingest/review-plans")
        self.assertIn("Proposals: 8 selected; 3 would publish a page, 1 would close without writing, 4 blocked", text)
        self.assertIn("Approval: blocked.", text)
        rows = {re.search(r"`([^`]+)` \|$", line)[1]: line for line in text.splitlines()
                if line.startswith("| ") and line.endswith("` |")}
        expected = {"ready": "ready | no", "new page": "ready | no", "unverified": "unverified | no",
                    "identical": "identical | no", "stale": "stale | yes", "invalid": "invalid | yes",
                    "twice": "ready | yes", "twice again": "unverified | yes"}
        for name, cells in expected.items():
            with self.subTest(state=name):
                self.assertIn(cells, rows[proposals[name].relative_to(self.brain).as_posix()])
        for fragment in ("- Target page: `wiki/topics/example.md` (version ", "- Target page: `wiki/topics/new.md` "
                         "(does not exist yet)", "- Note: creates a new page", "- Why: New evidence",
                         "+- **Inference:** Agent addition.", "```diff\n--- wiki/topics/example.md (current)",
                         "- Blocks approval: stale: the page changed while the proposal was being drafted",
                         "- Blocks approval: cannot be read: ingest/proposals/broken.md: no '---' line",
                         "- Blocks approval: wiki/topics/twice.md is also the target of ingest/proposals/twice-again.md",
                         "- Note: the draft's starting version is unknown", "- Note: the page already has this text",
                         "-- **Inference:** Owner, meanwhile.", "## Plan data"):
            self.assertIn(fragment, text)
        self.assertEqual(self.printed(result.stdout, "To plan only the others: "), ["plan", *(
            p.relative_to(self.brain).as_posix() for p in sorted(self.approvable(proposals)))])
        self.assert_nothing_published(wiki, queue)  # planning never changes the wiki or the queue
        for out in ("wiki/plan.md", "ingest/proposals/plan.md"):
            refused = self.run_tool("plan", "--out", self.brain / out)
            self.assertEqual(refused.returncode, 2)
            self.assertIn("save the plan outside wiki/ and ingest/proposals/", refused.stderr)
            self.assertFalse((self.brain / out).exists())
        chosen = self.root / "my-plan.md"
        self.assertEqual(self.run_tool("plan", NAME, "--out", chosen).returncode, 0)
        self.assertTrue(chosen.read_text(encoding="utf-8").startswith("# Proposal review plan"))

    def test_approvable_plan_is_published_in_one_command(self):
        proposals = self.make_states()
        baseline = wiki_edits.manifest(self.brain).read_bytes()
        chosen = self.approvable(proposals)
        texts = {p: wiki_edits.read_proposal(self.brain, p) for p in chosen}
        result, path, command = self.make_plan(NAME, "topics/new.md", "rules/legacy.md", chosen[3])
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("Approval: ready.", path.read_text(encoding="utf-8"))
        approved = self.run_tool("approve-plan", *command)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertEqual(approved.stdout.count("approved: wrote "), 3)
        self.assertIn("approved: page already matched wiki/topics/same.md", approved.stdout)
        self.assertIn("approved 4 proposals from", approved.stdout)
        for proposal in texts.values():
            self.assertEqual(self.read(f"wiki/{proposal.page}"), proposal.content)
        records = self.closed("approved")
        self.assertEqual(len(records), 4)
        plan_note = f"Plan: {path.relative_to(self.brain).as_posix()} (version {command[2]})"
        for record in records:
            text = record.read_text(encoding="utf-8")
            self.assertIn(plan_note, text)
            self.assertTrue(any(text.endswith(p.text) for p in texts.values()))
        self.assertEqual(sorted(p.name for p in wiki_edits.proposals(self.brain)),
                         ["broken.md", "stale.md", "twice-again.md", "twice.md"])
        self.assertEqual(wiki_edits.manifest(self.brain).read_bytes(), baseline)
        # Approved pages keep owner protection, next to the page the owner edited while the stale draft was made.
        self.assertEqual(set(wiki_edits.status(self.brain)),
                         {NAME, "topics/new.md", "rules/legacy.md", "topics/stale.md"})
        again = self.run_tool("approve-plan", *command)
        self.assertEqual(again.returncode, 2)
        self.assertIn("is no longer open", again.stderr)

    def test_blocked_plan_is_refused_and_the_rest_can_be_planned(self):
        proposals = self.make_states()
        queue, wiki = self.open_proposals(), self.snapshot_wiki()
        result, path, _ = self.make_plan()
        version = wiki_edits.hashes.digest(path)[:12]
        refused = self.run_tool("approve-plan", path, "--plan-version", version)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("has blocked proposals", refused.stderr)
        self.assertIn("Create a new plan without them", refused.stderr)
        self.assert_nothing_published(wiki, queue)
        suggested = self.printed(result.stdout, "To plan only the others: ")[1:]
        _, _, command = self.make_plan(*suggested)
        self.assertEqual(self.run_tool("approve-plan", *command).returncode, 0)
        self.assertEqual(len(self.closed("approved")), 4)
        for name in ("stale", "invalid", "twice", "twice again"):
            self.assertTrue(proposals[name].exists(), name)

    def test_two_proposals_for_one_page_stop_before_publishing(self):
        proposals = self.make_states()
        result, path, command = self.make_plan(proposals["twice"], proposals["twice again"])
        self.assertIsNone(command)
        self.assertEqual(result.stdout.count("is also the target of"), 2)
        # A plan file made some other way, with the blockers removed and its own version given, is still stopped.
        text = path.read_text(encoding="utf-8")
        head, data = text.rsplit("```json\n", 1)
        plan = json.loads(data.split("\n```", 1)[0])
        for entry in plan["entries"]:
            entry["blockers"] = []
        crafted = self.brain / "ingest/review-plans/crafted.md"
        crafted.write_text(head + "```json\n" + json.dumps(plan, indent=2) + "\n```\n", encoding="utf-8")
        queue, wiki = self.open_proposals(), self.snapshot_wiki()
        refused = self.run_tool("approve-plan", crafted, "--plan-version", wiki_edits.hashes.digest(crafted))
        self.assertEqual(refused.returncode, 2)
        self.assertIn("Stopped before publishing anything: wiki/topics/twice.md is the target of more than one "
                      "proposal", refused.stderr)
        self.assert_nothing_published(wiki, queue)
        # Even a plan made before the clash is stopped if a proposal is retargeted at another one's page.
        queue_before = self.open_proposals()
        _, path, command = self.make_plan(proposals["ready"], proposals["new page"])
        moved = proposals["new page"].read_text(encoding="utf-8").replace("Page: wiki/topics/new.md",
                                                                          f"Page: wiki/{NAME}")
        proposals["new page"].write_text(moved, encoding="utf-8")
        wiki = self.snapshot_wiki()
        refused = self.run_tool("approve-plan", *command)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("Stopped before publishing anything", refused.stderr)
        self.assertIn("ingest/proposals/wiki/topics/new.md changed since the plan was made", refused.stderr)
        self.assertEqual(self.snapshot_wiki(), wiki)
        self.assertEqual(len(self.open_proposals()), len(queue_before))

    def test_any_change_after_planning_stops_before_publishing(self):
        def edit_page():
            self.write(f"wiki/{NAME}", self.newer)

        def edit_proposal():
            path = self.brain / OPEN
            path.write_text(path.read_text(encoding="utf-8").replace("Agent addition", "Unplanned"), "utf-8")

        def close_proposal():
            self.assertEqual(self.run_tool("reject", "topics/new.md").returncode, 0)

        def create_page():
            self.write("wiki/topics/new.md", "# Owner got there first\n")

        cases = {"page edited": (edit_page, f"wiki/{NAME} changed since the plan was made"),
                 "proposal edited": (edit_proposal, f"{OPEN} changed since the plan was made"),
                 "proposal closed": (close_proposal, "ingest/proposals/wiki/topics/new.md is no longer open"),
                 "new page created": (create_page, "wiki/topics/new.md changed since the plan was made")}
        for name, (change, message) in cases.items():
            with self.subTest(change=name):
                self.reset_proposal()
                self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
                _, _, command = self.make_plan()
                change()
                queue, wiki = self.open_proposals(), self.snapshot_wiki()
                for path in self.closed("rejected"):  # the rejection's own record, not part of this approval
                    path.unlink()
                refused = self.run_tool("approve-plan", *command)
                self.assertEqual(refused.returncode, 2)
                self.assertIn("Stopped before publishing anything", refused.stderr)
                self.assertIn(message, refused.stderr)
                self.assert_nothing_published(wiki, queue)

    def test_index_rebuild_after_planning_stops_before_publishing(self):
        self.index_proposal_after_review()
        self.propose()
        _, _, command = self.make_plan()
        self.write("wiki/topics/added.md", PAGE.replace("# Example", "# Added"))
        self.assertEqual(self.run_tool(tool="build_wiki_index.py").returncode, 0)
        queue, wiki = self.open_proposals(), self.snapshot_wiki()
        refused = self.run_tool("approve-plan", *command)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("ingest/proposals/wiki/index.md changed since the plan was made", refused.stderr)
        self.assert_nothing_published(wiki, queue)

    def test_edited_plan_file_or_wrong_version_is_refused(self):
        self.reset_proposal()
        self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
        _, path, command = self.make_plan()
        queue, wiki = self.open_proposals(), self.snapshot_wiki()
        original = path.read_text(encoding="utf-8")
        data = json.loads(original.rsplit("```json\n", 1)[1].split("\n```", 1)[0])
        del data["entries"][1]
        trimmed = original.rsplit("```json\n", 1)[0] + "```json\n" + json.dumps(data, indent=2) + "\n```\n"
        for name, text in (("diff edited", original.replace("+- **Inference:** Agent addition.", "+- Changed.")),
                           ("entry removed", trimmed)):
            with self.subTest(edit=name):
                path.write_text(text, encoding="utf-8")
                refused = self.run_tool("approve-plan", *command)
                self.assertEqual(refused.returncode, 2)
                self.assertIn("changed after it was created", refused.stderr)
        path.write_text(original, encoding="utf-8")
        for args in ([command[0]], [command[0], "--plan-version", "0" * 12], [command[0], "--plan-version", "abc"]):
            self.assertEqual(self.run_tool("approve-plan", *args).returncode, 2)
        self.write("ingest/review-plans/not-a-plan.md", "# Notes\n")
        self.assertIn("is not a readable review plan",
                      self.run_tool("approve-plan", "ingest/review-plans/not-a-plan.md", "--plan-version",
                                    "0" * 12).stderr)
        self.assert_nothing_published(wiki, queue)
        self.assertEqual(self.run_tool("approve-plan", *command).returncode, 0)  # the unedited plan still works

    def test_plan_respects_open_pass_and_interrupted_approval(self):
        self.reset_proposal()
        self.assertEqual(self.run_tool("begin").returncode, 0)
        _, path, command = self.make_plan()
        self.assertIn("Note: an agent pass is open", path.read_text(encoding="utf-8"))
        refused = self.run_tool("approve-plan", *command)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("agent pass is open", refused.stderr)
        self.assertEqual(self.run_tool(tool="build_wiki_index.py").returncode, 0)
        self.kill_approval_at("published", command, command="approve-plan")
        for args in (["plan"], ["approve-plan", *command]):
            result = self.run_tool(*args)
            self.assertEqual(result.returncode, 2, args)
            self.assertIn("was interrupted", result.stderr)
        self.assertEqual(self.run_tool("recover").returncode, 0)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)

    # Interrupted plans -------------------------------------------------------------------------------

    def three_page_plan(self):
        """A fresh ready plan over three owner-protected pages; returns (approve-plan args, {page: proposal})."""
        self.reset_proposal()
        proposals = {NAME: wiki_edits.read_proposal(self.brain, self.brain / OPEN)}
        for page in ("topics/second.md", "topics/third.md"):
            self.write(f"wiki/{page}", self.owner.replace("# Example", f"# {page}"))
            proposals[page] = wiki_edits.read_proposal(
                self.brain, self.propose(text=self.read(f"wiki/{page}") + "- **Inference:** Agent.\n", page=page))
        _, _, command = self.make_plan()
        return command, proposals

    def test_change_during_a_batch_before_publishing_publishes_nothing(self):
        command, proposals = self.three_page_plan()
        queue = self.open_proposals()

        def owner_saves(step, index=0):
            if step == "staged":
                self.write("wiki/topics/third.md", "# Owner saved while the batch was staging\n")

        wiki = None
        with patch.object(wiki_edits, "checkpoint", side_effect=owner_saves):
            with self.assertRaisesRegex(ValueError, "Stopped before publishing anything: wiki/topics/third.md "
                                                    "changed during approval"):
                wiki_edits.approve_plan(self.brain, self.brain / command[0], command[2])
        wiki = self.snapshot_wiki()
        self.assertEqual(self.read("wiki/topics/third.md"), "# Owner saved while the batch was staging\n")
        for page in (NAME, "topics/second.md"):
            self.assertNotEqual(self.read(f"wiki/{page}"), proposals[page].content)
        self.assert_nothing_published(wiki, queue)

    def test_change_between_publishes_stops_and_keeps_the_rest_open(self):
        command, proposals = self.three_page_plan()

        def owner_saves(step, index=0):
            if (step, index) == ("marked", 0):
                self.write("wiki/topics/second.md", "# Owner saved mid-batch\n")

        with patch.object(wiki_edits, "checkpoint", side_effect=owner_saves):
            with self.assertRaisesRegex(ValueError, "Stopped after publishing 1 of 3 pages") as stopped:
                wiki_edits.approve_plan(self.brain, self.brain / command[0], command[2])
        self.assertIn("wiki/topics/second.md changed during approval", str(stopped.exception))
        self.assertEqual(self.read(f"wiki/{NAME}"), proposals[NAME].content)
        self.assertEqual(self.read("wiki/topics/second.md"), "# Owner saved mid-batch\n")
        self.assertNotEqual(self.read("wiki/topics/third.md"), proposals["topics/third.md"].content)
        [record] = self.closed("approved")
        self.assertTrue(record.read_text(encoding="utf-8").endswith(proposals[NAME].text))
        self.assertEqual(sorted(p.name for p in wiki_edits.proposals(self.brain)), ["second.md", "third.md"])
        self.assertFalse((self.brain / JOURNAL).exists())
        self.assertEqual(self.temporaries(), [])
        self.assertIn("State: stale", self.run_tool("review", "topics/second.md").stdout)

    def test_killed_batch_is_finished_by_recover(self):
        baseline = wiki_edits.manifest(self.brain).read_bytes()
        cases = {"staged": 0, "published:0": 1, "published:1": 2, "marked:2": 3, "recorded:1": 3, "archived:2": 3}
        order = [NAME, "topics/second.md", "topics/third.md"]
        for step, published in cases.items():
            with self.subTest(step=step):
                command, proposals = self.three_page_plan()
                self.kill_approval_at(step, command, command="approve-plan")
                identities = {page: self.page_identity(page) for page in order}
                review = self.run_tool("review")
                self.assertIn("Interrupted approval of 3 proposals from plan ingest/review-plans/", review.stdout)
                self.assertEqual(review.stdout.count("Published: yes."), published)
                self.assertEqual(review.stdout.count("Published: no."), 3 - published)
                for args in (["approve-plan", *command], ["plan"], ["reject", "topics/third.md"]):
                    self.assertIn("was interrupted", self.run_tool(*args).stderr)
                result = self.run_tool("recover")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.count("approval finished; the proposal was closed."), published)
                self.assertEqual(result.stdout.count("nothing was approved"), 3 - published)
                self.assertEqual({page: self.page_identity(page) for page in order}, identities)
                records = {r.read_text(encoding="utf-8") for r in self.closed("approved")}
                self.assertEqual(len(records), published)
                for page in order[:published]:
                    self.assertEqual(self.read(f"wiki/{page}"), proposals[page].content)
                    self.assertEqual(sum(r.endswith(proposals[page].text) for r in records), 1)
                for page in order[published:]:
                    self.assertNotEqual(self.read(f"wiki/{page}"), proposals[page].content)
                self.assertEqual(len(wiki_edits.proposals(self.brain)), 3 - published)
                self.assertEqual(wiki_edits.manifest(self.brain).read_bytes(), baseline)
                self.assertEqual(self.temporaries(), [])
                self.assertFalse((self.brain / JOURNAL).exists())
                if published < 3:  # the rest can be planned and approved again
                    _, _, again = self.make_plan()
                    self.assertEqual(self.run_tool("approve-plan", *again).returncode, 0)
                for page in order:
                    self.assertEqual(self.read(f"wiki/{page}"), proposals[page].content)

    def test_owner_edit_after_an_interrupted_batch_keeps_the_edit_and_the_approval(self):
        command, proposals = self.three_page_plan()
        self.kill_approval_at("marked:1", command, command="approve-plan")  # two pages published and recorded
        self.write("wiki/topics/second.md", "# Owner edited the published page\n")
        review = self.run_tool("review").stdout
        self.assertIn("wiki/topics/second.md changed since", review)
        self.assertIn("the newer version is kept", review)
        result = self.run_tool("recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read("wiki/topics/second.md"), "# Owner edited the published page\n")
        self.assertEqual(self.read(f"wiki/{NAME}"), proposals[NAME].content)
        records = {r.name: r.read_text(encoding="utf-8") for r in self.closed("approved")}
        self.assertEqual(len(records), 2)
        second = next(text for text in records.values() if text.endswith(proposals["topics/second.md"].text))
        self.assertIn("changed after it was published; the newer version was kept", second)
        self.assertEqual([p.name for p in wiki_edits.proposals(self.brain)], ["third.md"])

    def test_disk_errors_in_a_batch(self):
        command, proposals = self.three_page_plan()
        queue, wiki = self.open_proposals(), self.snapshot_wiki()
        with self.disk_full(".third.md."), self.assertRaisesRegex(ValueError, "Could not publish wiki/topics/third.md"):
            wiki_edits.approve_plan(self.brain, self.brain / command[0], command[2])
        self.assert_nothing_published(wiki, queue)
        with self.disk_full(".approved.md.", skip=1), self.assertRaisesRegex(
                ValueError, "3 pages were published, but the approval could not be completed") as failed:
            wiki_edits.approve_plan(self.brain, self.brain / command[0], command[2])
        self.assertIn("Do not run the approve-plan command again", str(failed.exception))
        self.assertEqual(self.temporaries(), [])
        self.assertEqual(len(self.closed("approved")), 1)
        result = self.run_tool("recover")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("approval finished; the proposal was closed."), 3)
        self.assertEqual(len(self.closed("approved")), 3)
        for page, proposal in proposals.items():
            self.assertEqual(self.read(f"wiki/{page}"), proposal.content)

    def test_journal_from_a_single_approval_before_plans_still_recovers(self):
        args = self.reset_proposal()
        proposal = wiki_edits.read_proposal(self.brain, self.brain / OPEN)
        self.write(f"wiki/{NAME}", proposal.content)  # published, then the process died
        self.write(JOURNAL, json.dumps({
            "version": 1, "started": "2026-01-01T10:00:00", "proposal": OPEN, "proposal_version": proposal.version,
            "page": NAME, "page_before": wiki_edits.hashes.digest_bytes(self.owner.encode()),
            "page_after": wiki_edits.hashes.digest_bytes(proposal.content.encode()),
            "record": "ingest/proposals-closed/wiki/topics/example.20260101-100000.approved.md",
            "published": False, "text": proposal.text}))
        self.assertIn(f"Published: yes. wiki/{NAME} has the approved text", self.run_tool("review").stdout)
        self.assertIn("was interrupted", self.run_tool("approve", *args).stderr)
        self.assertEqual(self.run_tool("recover").returncode, 0)
        [record] = self.closed("approved")
        self.assertTrue(record.read_text(encoding="utf-8").endswith(proposal.text))
        self.assertEqual(wiki_edits.proposals(self.brain), [])

    # Printed commands and file permissions ------------------------------------------------------------

    def run_printed(self, output, label, cwd):
        """Run a printed command exactly as printed, from `cwd`."""
        lines = [line.strip() for line in output.splitlines() if line.strip().startswith(label)]
        self.assertTrue(lines, f"no {label!r} line in:\n{output}")
        self.printed(output, label)
        return subprocess.run(split_command(lines[0][len(label):]), cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8")

    def test_printed_commands_run_verbatim_from_outside_the_brain(self):
        # A brain path that needs quoting, and an owner working in another folder.
        moved = self.root / "My Brains" / "owner's core"
        moved.parent.mkdir()
        shutil.move(self.brain, moved)
        self.brain = moved
        elsewhere = self.root / "elsewhere"
        (elsewhere / "ingest/review-plans").mkdir(parents=True)
        # Single proposal: review prints the approve command; run it as printed.
        self.propose()
        review = self.run_tool("review", NAME)
        approved = self.run_printed(review.stdout, APPROVE_LINE, elsewhere)
        self.assertEqual(approved.returncode, 0, approved.stderr)
        self.assertEqual(self.read(f"wiki/{NAME}"), self.proposed)
        accepted = self.run_printed(approved.stdout, "To let agents edit it directly: ", elsewhere)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(wiki_edits.status(self.brain), {})
        # A blocked plan prints a narrower plan command, which prints the approve-plan command.
        self.write(f"wiki/{NAME}", self.owner)
        self.propose(text=self.owner + "- **Inference:** Second.\n")
        self.write("ingest/proposals/twice.md", self.read(OPEN))  # a second proposal for the same page
        self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
        blocked = self.run_tool("plan")
        self.assertEqual(blocked.returncode, 1)
        self.assertIsNone(self.printed(blocked.stdout, "Approve this exact plan: "))
        narrower = self.run_printed(blocked.stdout, "To plan only the others: ", elsewhere)
        self.assertEqual(narrower.returncode, 0, narrower.stderr)
        plan = re.search(r"^plan: (\S+)$", narrower.stdout, re.M)[1]
        # A decoy with the same relative path in the owner's folder is never used instead of the brain's plan.
        shutil.copy(self.brain / plan, elsewhere / plan)
        (elsewhere / plan).write_text((elsewhere / plan).read_text(encoding="utf-8") + "decoy\n", encoding="utf-8")
        published = self.run_printed(narrower.stdout, "Approve this exact plan: ", elsewhere)
        self.assertEqual(published.returncode, 0, published.stderr)
        self.assertIn("approved 1 proposal from", published.stdout)
        self.assertEqual(self.read("wiki/topics/new.md"), PAGE.replace("# Example", "# New"))
        accepted = self.run_printed(published.stdout, "To let agents edit it directly: ", elsewhere)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(wiki_edits.status(self.brain), {NAME: "changed"})  # only the owner's own edit is left
        self.assertEqual(self.run_tool("reject", "ingest/proposals/twice.md").returncode, 0)
        # Interrupted approval: the refusal and the review both print a working recover command.
        self.write(f"wiki/{NAME}", self.owner)
        args = self.review_command()
        self.kill_approval_at("published", args)
        refused = self.run_tool("approve", *args)
        self.assertEqual(refused.returncode, 2)
        recovered = self.run_printed(refused.stderr, "Then finish it before deciding other proposals: ", elsewhere)
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertIn("approval finished; the proposal was closed.", recovered.stdout)
        self.assertIn("no interrupted approval", self.run_tool("recover").stdout)

    def test_plan_saved_relative_to_another_folder_is_approved_from_anywhere(self):
        self.propose()
        here, elsewhere = self.root / "here", self.root / "elsewhere"
        here.mkdir(), elsewhere.mkdir()
        made = subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / "wiki_edits.py"), "--brain",
                               str(self.brain), "plan", NAME, "--out", "review.md"],
                              cwd=here, capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(made.returncode, 0, made.stdout + made.stderr)
        self.assertTrue((here / "review.md").is_file())
        published = self.run_printed(made.stdout, "Approve this exact plan: ", elsewhere)
        self.assertEqual(published.returncode, 0, published.stdout + published.stderr)
        self.assertEqual(wiki_edits.proposals(self.brain), [])

    @unittest.skipUnless(os.name == "posix", "POSIX file modes")
    def test_published_pages_keep_their_permissions(self):
        page = self.brain / "wiki" / NAME
        page.chmod(0o640)
        self.propose()
        self.approve_reviewed()
        self.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o640)  # a replaced page keeps its mode
        umask = os.umask(0o022)
        self.addCleanup(os.umask, umask)
        default = 0o644
        self.propose(text=PAGE.replace("# Example", "# New"), page="topics/new.md")
        _, plan, command = self.make_plan()
        self.assertEqual(self.run_tool("approve-plan", *command).returncode, 0)
        created = [self.brain / "wiki/topics/new.md", plan, *self.closed("approved")]
        for path in created:
            with self.subTest(path=path.name):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), default)
        # The agent write path shares the same staging helper.
        self.assertEqual(self.run_tool("accept", NAME).returncode, 0)
        self.assertEqual(self.run_tool("begin").returncode, 0)
        page.chmod(0o640)
        draft = self.root / "agent.md"
        brainlib.write_text(draft, self.proposed + "- **Inference:** Agent.\n")
        self.assertEqual(self.run_tool("write", NAME, "--from", draft).returncode, 0)
        self.assertEqual(stat.S_IMODE(page.stat().st_mode), 0o640)

    # Existing workflow --------------------------------------------------------------------------

    def test_index_proposal_round_trip_returns_index_to_the_builder(self):
        self.index_proposal_after_review()
        self.assertEqual(self.read("wiki/index.md"), "# Owner's index\n")
        self.approve_reviewed("index.md")
        self.assertIn("[[example]]", self.read("wiki/index.md"))
        self.assertEqual(self.run_tool("accept", "index.md").returncode, 0)
        self.write("wiki/topics/added.md", PAGE.replace("# Example", "# Added"))
        self.assertEqual(self.run_tool("accept", "topics/added.md").returncode, 0)
        result = self.run_tool(tool="build_wiki_index.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[[added]]", self.read("wiki/index.md"))
        self.assertEqual(wiki_edits.proposals(self.brain), [])


if __name__ == "__main__":
    unittest.main()
