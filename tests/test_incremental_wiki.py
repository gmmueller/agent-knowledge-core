"""Incremental check_wiki.py: reused findings must always equal a full check's.

Run: python -I tests/test_incremental_wiki.py [--scratch <private-scratch-dir>]
"""
import argparse
import builtins
import contextlib
import io
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.dont_write_bytecode = True
TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(Path(__file__).resolve().parent))  # the benchmark's brain generator
import brainlib
import check_wiki

SCRATCH = None
TALK = "library/pub/raw/talk"

SOURCE_PAGE = f"""---
type: source
sources: [{TALK}.md]
updated: 2026-01-01
publisher: pub
item: talk
url: https://example.com/talk
---
# Talk

## Key claims
- Daily practice builds skill. ([[{TALK}]] @ 0:00)

## Quotes
> "Practice every day to build skill." — Ada Expert ([[{TALK}]] @ 0:00)
> "Keep a record of your progress." — Bo Guest ([[{TALK}]] @ 0:30)
"""
RULE_PAGE = f"""---
type: rule
sources: [{TALK}.md]
updated: 2026-01-01
status: consensus
---
# Practice daily

> "Practice every day to build skill." — Ada ([[{TALK}]] @ 0:00)
"""
CONTESTED_PAGE = f"""---
type: rule
sources: [{TALK}.md]
updated: 2026-01-01
status: contested
---
# Review weekly

See [[debate-review]].

> "Review your notes each week." — Ada Expert ([[{TALK}]] @ 1:00)
"""
DEBATE_PAGE = f"""---
type: debate
sources: [library/pub/raw/book.md]
updated: 2026-01-01
---
# How often to review

## Key points
- The book says review monthly. ([[library/pub/raw/book]] @ p. 2)
"""
LINKS_PAGE = """---
type: topic
sources: [library/pub/examples/demo.yaml]
updated: 2026-01-01
---
# Links

## Key points
- **Inference:** See the [guide](../../../outside/guide.md), [[../rules/rule-practice]] and [[other-brain/wiki/index]].
"""
EXAMPLE_PAGE = """---
type: example
sources: [library/pub/examples/demo.yaml]
updated: 2026-01-01
---
# Demo

## Key points
- The demo shows the drill. ([[library/pub/examples/demo]] @ 30s)
- It ends with a review. ([[library/pub/examples/demo]] @ 55s)
"""
PENDING_PAGE = """---
type: topic
sources: []
updated: 2026-01-01
---
# Pending

## Key points
- A lesson not captured yet. ([[raw/pending]] @ 0:00)
"""
STAGING = f"""concepts:
  - slug: practice-daily
    type: rule
    status: consensus
    quotes:
      - text: Practice every day to build skill.
        speaker: Ada
        cite: {{raw: {TALK}.md, at: "0:00"}}
items: []
"""
CARD = "---\nname: topic-brain\nkind: topic\n---\n# Topic brain\n\nStart with [[rule-practice]] and [[new-topic]].\n"
TALK_RAW = ("---\nspeakers: [Ada Expert, Bo Guest]\nduration: 120\n---\n"
            "**[0:00]** Ada Expert: Practice every day to build skill.\n"
            "**[0:30]** Bo Guest: Keep a record of your progress.\n"
            "**[1:00]** Ada Expert: Review your notes each week.\n")
NEW_TOPIC = "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n# New\n\n## Key points\n- **Inference:** New.\n"


class Fixture(unittest.TestCase):
    """A topic brain whose pages read every kind of input the checker tracks."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="incremental-wiki-", dir=SCRATCH)
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.brain = self.root / "topic-brain"
        self.cache = self.root / ".secrets" / "check-wiki" / "test.json"
        self.write("library/people.yaml", "ada: {name: Ada Expert, aliases: [Ada]}\n")
        self.write(TALK + ".md", TALK_RAW)
        self.write("library/pub/raw/book.md", "**[p. 1]**\nIntroduction.\n**[p. 2]**\nReview monthly.\n")
        self.write("library/pub/examples/demo.yaml", "duration_s: 60\n")
        self.write("outside/guide.md", "# Guide\n")
        self.write("topic-brain/brain.md", CARD)
        self.write("topic-brain/wiki/sources/pub-talk.md", SOURCE_PAGE)
        self.write("topic-brain/wiki/rules/rule-practice.md", RULE_PAGE)
        self.write("topic-brain/wiki/rules/rule-review.md", CONTESTED_PAGE)
        self.write("topic-brain/wiki/debates/debate-review.md", DEBATE_PAGE)
        self.write("topic-brain/wiki/topics/links.md", LINKS_PAGE)
        self.write("topic-brain/wiki/examples/demo.md", EXAMPLE_PAGE)
        self.write("topic-brain/wiki/topics/pending.md", PENDING_PAGE)
        self.write("topic-brain/wiki/index.md", "# Index\n")
        self.write("topic-brain/ingest/staging/pub.yaml", STAGING)

    def write(self, rel, text):
        brainlib.write_text(self.root / rel, text)

    def edit(self, rel, old, new):
        path = self.root / rel
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")

    def files(self):
        return check_wiki.default_files(self.brain)

    def full(self, files=None):
        return check_wiki.run_checks(self.brain, files or self.files())[0]

    def incremental(self, files=None):
        return check_wiki.run_checks(self.brain, files or self.files(), self.cache)

    def rel(self, paths):
        return sorted(p.relative_to(self.brain).as_posix() for p in paths)

    @contextlib.contextmanager
    def around(self, name, before=None, after=None):
        """Run callbacks just before/after the file called `name` is checked."""
        def hook(check):
            def hooked(brain, path, errors):
                if path.name == name and before:
                    before()
                check(brain, path, errors)
                if path.name == name and after:
                    after()
            return hooked
        with patch.object(check_wiki, "check_page", hook(check_wiki.check_page)), \
                patch.object(check_wiki, "check_staging", hook(check_wiki.check_staging)):
            yield

    def cli(self, *files):
        return subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"),
                               "--brain", str(self.brain), "--incremental", "--cache", str(self.cache),
                               *map(str, files)], capture_output=True, text=True, encoding="utf-8")

    def cached(self, rel):
        return self.read_cache()["files"].get(str(self.brain / rel))

    def read_cache(self):
        return check_wiki.decode_cache(self.cache.read_bytes())

    def write_cache(self, data):
        self.cache.write_bytes(check_wiki.encode_cache(data["header"], data["files"]))

    def assert_matches_full(self, checked=None):
        """Run incrementally, compare with a full check and optionally with the files expected to be rechecked."""
        errors, stats = self.incremental()
        self.assertEqual(errors, self.full())
        self.assertEqual(len(stats["checked"]) + len(stats["reused"]), len(self.files()))
        self.assertEqual(stats["changed"], [])  # nothing changed during the run, so every result is saved
        if checked is not None:
            self.assertEqual(self.rel(stats["checked"]), sorted(checked))
        return errors, stats


class IncrementalWiki(Fixture):
    def test_fixture_baseline(self):
        errors = self.full()
        self.assertEqual(len(self.files()), 9)
        self.assertIn("topic-brain/brain.md:7: unresolved wikilink: [[new-topic]]", errors)
        self.assertTrue(any("raw file not found: raw/pending" in e for e in errors))
        self.assertTrue(any(e.startswith(check_wiki.WARNING) and "leaves the brain folder" in e for e in errors))
        self.assertEqual(len(errors), 3, errors)

    def test_cold_run_checks_all_and_warm_run_reuses_all(self):
        _, stats = self.assert_matches_full()
        self.assertEqual(len(stats["checked"]), 9)
        _, stats = self.assert_matches_full(checked=[])
        self.assertEqual(len(stats["reused"]), 9)

    def test_editing_one_page_rechecks_only_that_page(self):
        self.incremental()
        self.edit("topic-brain/ingest/staging/pub.yaml", "items: []", "items: []  # reviewed")
        self.assert_matches_full(checked=["ingest/staging/pub.yaml"])
        self.edit("topic-brain/wiki/rules/rule-practice.md", "build skill.\"", "build skills.\"")
        # A contested rule looks for debate pages among all wiki pages, so any page edit rechecks it too.
        errors, _ = self.assert_matches_full(checked=["wiki/rules/rule-practice.md", "wiki/rules/rule-review.md"])
        self.assertTrue(any("rule-practice.md:9: quote not at 0:00" in e for e in errors))
        self.assert_matches_full(checked=[])

    def test_changed_source_rechecks_every_citing_file_and_nothing_else(self):
        self.incremental()
        self.edit(TALK + ".md", "Practice every day", "Practise every day")
        errors, _ = self.assert_matches_full(checked=[
            "ingest/staging/pub.yaml", "wiki/rules/rule-practice.md", "wiki/rules/rule-review.md",
            "wiki/sources/pub-talk.md"])
        self.assertEqual(sum("quote not at 0:00" in e for e in errors), 3, errors)

    def test_deleted_and_newly_captured_sources(self):
        self.incremental()
        (self.root / "library/pub/raw/book.md").unlink()
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md"])
        self.assertTrue(any("raw file not found: library/pub/raw/book" in e for e in errors))
        # A citation to a file that did not exist must start passing once the file is captured.
        self.write("topic-brain/raw/pending.md", "**[0:00]** Ada Expert: Captured at last.\n")
        errors, _ = self.assert_matches_full(checked=["wiki/topics/pending.md"])
        self.assertFalse(any("raw/pending" in e for e in errors))

    def test_brain_settings_invalidate_everything_but_card_body_only_the_card(self):
        self.incremental()
        self.edit("topic-brain/brain.md", "Start with", "Begin with")
        self.assert_matches_full(checked=["brain.md"])
        # Topic brains require named speakers and allow consensus rules; persona brains do not.
        self.edit("topic-brain/brain.md", "kind: topic", "kind: persona")
        errors, stats = self.assert_matches_full()
        self.assertEqual(len(stats["checked"]), 9)
        self.assertTrue(any("rule needs status active|bench" in e for e in errors))

    def test_speaker_aliases_in_people_yaml(self):
        self.incremental()
        self.write("library/people.yaml", "# Speakers\nada:   {name: Ada Expert, aliases: [Ada]}\n")
        self.assert_matches_full(checked=[])  # same aliases, different layout
        self.write("library/people.yaml", "ada: {name: Ada Expert, aliases: [A. Expert]}\n")
        errors, _ = self.assert_matches_full(checked=[  # every file with a speaker-checked quote
            "ingest/staging/pub.yaml", "wiki/rules/rule-practice.md", "wiki/rules/rule-review.md",
            "wiki/sources/pub-talk.md"])
        self.assertTrue(any("quote speaker 'Ada' does not match" in e for e in errors))

    def test_card_wikilinks_follow_pages_being_added_and_removed(self):
        self.incremental()
        self.write("topic-brain/wiki/topics/new-topic.md", NEW_TOPIC)
        errors, _ = self.assert_matches_full(checked=["brain.md", "wiki/rules/rule-review.md", "wiki/topics/new-topic.md"])
        self.assertFalse(any("unresolved wikilink" in e for e in errors))
        (self.brain / "wiki/rules/rule-practice.md").rename(self.brain / "wiki/rules/rule-practise.md")
        errors, _ = self.assert_matches_full(checked=["brain.md", "wiki/rules/rule-practise.md", "wiki/rules/rule-review.md"])
        self.assertIn("topic-brain/brain.md:7: unresolved wikilink: [[rule-practice]]", errors)

    def test_contested_rule_follows_debate_page_type(self):
        self.incremental()
        self.edit("topic-brain/wiki/debates/debate-review.md", "type: debate", "type: topic")
        errors, stats = self.assert_matches_full()
        self.assertIn("wiki/rules/rule-review.md", self.rel(stats["checked"]))
        self.assertTrue(any("contested rule requires a link to a debate page" in e for e in errors))

    def test_new_sibling_brain_makes_link_cross_brain(self):
        self.incremental()
        self.write("other-brain/brain.md", "# Other\n")
        errors, stats = self.assert_matches_full()
        self.assertIn("wiki/topics/links.md", self.rel(stats["checked"]))
        self.assertTrue(any("cross-brain wikilink: [[other-brain/wiki/index]]" in e for e in errors))

    def test_markdown_link_target_outside_brain(self):
        self.incremental()
        (self.root / "outside/guide.md").unlink()
        errors, _ = self.assert_matches_full(checked=["wiki/topics/links.md"])
        self.assertTrue(any("unresolved Markdown link outside the brain folder" in e for e in errors))

    def test_example_measurements(self):
        self.incremental()
        self.write("library/pub/examples/demo.yaml", "duration_s: 10\n")
        errors, _ = self.assert_matches_full(checked=["wiki/examples/demo.md"])
        self.assertTrue(any("30s is past the end" in e for e in errors))
        (self.root / "library/pub/examples/demo.yaml").unlink()
        errors, _ = self.assert_matches_full(checked=["wiki/examples/demo.md", "wiki/topics/links.md"])
        self.assertEqual(sum("frontmatter source not found" in e for e in errors), 2, errors)

    @unittest.skipIf(os.name == "nt", "creating symlinks needs extra privileges on Windows")
    def test_same_content_behind_a_symlink_leaving_raw(self):
        self.incremental()
        outside = self.root / "outside/talk.md"
        outside.write_bytes((self.root / (TALK + ".md")).read_bytes())
        (self.root / (TALK + ".md")).unlink()
        (self.root / (TALK + ".md")).symlink_to(outside)  # identical bytes, but no longer inside raw/
        errors, stats = self.assert_matches_full()
        self.assertIn("wiki/sources/pub-talk.md", self.rel(stats["checked"]))
        self.assertTrue(any("raw file not found" in e for e in errors))

    def test_content_not_timestamps_decides(self):
        self.incremental()
        path = self.brain / "wiki/sources/pub-talk.md"
        stat = path.stat()
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))  # touched, same bytes
        self.assert_matches_full(checked=[])
        # Same size, original timestamps: still detected.
        self.edit("topic-brain/wiki/sources/pub-talk.md", "every day", "every dax")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(path.stat().st_size, stat.st_size)
        errors, _ = self.assert_matches_full(checked=["wiki/rules/rule-review.md", "wiki/sources/pub-talk.md"])
        self.assertTrue(any("pub-talk.md:15: quote not at" in e for e in errors))

    def test_checker_change_discards_cache(self):
        self.incremental()
        with patch.object(check_wiki, "checker_fingerprint", return_value="other checker"):
            _, stats = self.assert_matches_full()
        self.assertEqual(len(stats["checked"]), 9)

    def test_fingerprint_covers_the_checker_code(self):
        import document_locators
        import reference_sources
        before = check_wiki.checker_fingerprint()
        self.assertEqual(check_wiki.checker_fingerprint(), before)
        for module in (check_wiki, brainlib, document_locators, reference_sources):
            with self.subTest(module=module.__name__):
                copy = self.root / "code" / Path(module.__file__).name
                brainlib.write_text(copy, Path(module.__file__).read_text(encoding="utf-8") + "\n# edited\n")
                with patch.object(module, "__file__", str(copy)):
                    self.assertNotEqual(check_wiki.checker_fingerprint(), before)

    def test_moved_brain_does_not_reuse_entries(self):
        self.incremental()
        moved = self.root / "moved"
        moved.mkdir()
        self.brain.rename(moved / "topic-brain")
        self.brain = moved / "topic-brain"
        errors, stats = self.incremental()
        self.assertEqual(len(stats["checked"]), 9)
        self.assertEqual(errors, self.full())

    def test_unreadable_or_foreign_cache_is_rebuilt(self):
        self.incremental()
        header = self.read_cache()["header"]
        malformed_entry = check_wiki.encode_cache(header, {str(self.brain / "brain.md"): {"errors": "x", "deps": []}})
        for data, note in ((b"{not json", "unreadable"), (b"[]", "older format"), (b"", "unreadable"),
                           (b'{"header": {}, "files": {}}', "older format"), (b"\xff\xfe\n", "unreadable"),
                           (malformed_entry, None)):
            with self.subTest(data=data[:20]):
                self.cache.write_bytes(data)
                with contextlib.redirect_stderr(io.StringIO()) as stderr:
                    _, stats = self.assert_matches_full()
                self.assertEqual(note is not None and note in stderr.getvalue(), note is not None, stderr.getvalue())
                self.assertTrue(stats["checked"])
                self.assert_matches_full(checked=[])

    def test_entry_without_its_own_file_is_not_reused(self):
        self.incremental()
        data = self.read_cache()
        entry = data["files"][str(self.brain / "brain.md")]
        del entry["deps"]["file"][str(self.brain / "brain.md")]
        self.write_cache(data)
        self.assert_matches_full(checked=["brain.md"])

    def test_cache_write_failure_still_reports_findings(self):
        # As on Windows when another process has the cache open at the moment it is replaced.
        with patch.object(os, "replace", side_effect=PermissionError("in use")), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            errors, stats = self.incremental()
        self.assertEqual(errors, self.full())
        self.assertIn("could not save cache", stderr.getvalue())
        self.assertEqual([p.name for p in self.cache.parent.iterdir() if p.name.endswith(".tmp")], [])
        self.assertEqual(len(self.incremental()[1]["checked"]), 9)  # nothing was cached

    def test_runs_on_subsets_share_the_cache(self):
        files = self.files()
        self.incremental(files[:4])
        self.incremental(files[4:])
        self.assert_matches_full(checked=[])
        # Entries for deleted files are dropped when the cache is saved.
        (self.brain / "wiki/topics/links.md").unlink()
        self.edit("topic-brain/brain.md", "Start", "Begin")
        self.incremental()
        self.assertNotIn(str(self.brain / "wiki/topics/links.md"),
                         self.read_cache()["files"])

    def test_explicit_missing_and_notes_files_behave_like_full(self):
        self.write("topic-brain/notes/mine.md", "No frontmatter [[missing]]\n")
        files = [self.brain / "notes/mine.md", self.brain / "wiki/topics/gone.md", self.brain / "wiki/topics/links.md"]
        self.assertEqual(self.incremental(files)[0], self.full(files))
        self.assertEqual(self.incremental(files)[0], self.full(files))
        self.assertTrue(any("gone.md: file not found" in e for e in self.full(files)))

    def test_failure_keeps_completed_results(self):
        self.write("library/pub/raw/book.md", "---\nbad: [yaml\n---\n**[p. 2]**\nReview monthly.\n")
        files = self.files()
        debate = files.index(self.brain / "wiki/debates/debate-review.md")
        with self.assertRaises(Exception) as full_failure:
            self.full()
        with self.assertRaises(type(full_failure.exception)):
            self.incremental()
        _, stats = self.incremental(files[:debate])
        self.assertEqual(stats["checked"], [])  # completed before the failure, so already cached

    def test_randomized_edits_always_match_full_check(self):
        """Revisit earlier states in a seeded random order; every run must equal a full check."""
        toggles = [
            (TALK + ".md", "Practice every day", "Practise every day"),
            (TALK + ".md", "Bo Guest: Keep", "Ada Expert: Keep"),
            ("library/people.yaml", "aliases: [Ada]", "aliases: [Ada, Expert]"),
            ("library/pub/examples/demo.yaml", "60", "20"),
            ("library/pub/raw/book.md", "Review monthly.", "Review yearly."),
            ("topic-brain/brain.md", "kind: topic", "kind: persona"),
            ("topic-brain/brain.md", "[[new-topic]]", "[[links]]"),
            ("topic-brain/wiki/debates/debate-review.md", "type: debate", "type: topic"),
            ("topic-brain/wiki/rules/rule-review.md", "[[debate-review]]", "[[debate-reviews]]"),
            ("topic-brain/ingest/staging/pub.yaml", "speaker: Ada", "speaker: Bo Guest"),
        ]
        files = [("topic-brain/raw/pending.md", "**[0:00]** Captured.\n"), ("other-brain/brain.md", "# Other\n"),
                 ("outside/guide.md", "# Guide\n"), ("topic-brain/wiki/topics/new-topic.md", NEW_TOPIC)]
        rng = random.Random(20261120)
        self.incremental()
        seen = set()
        for step in range(60):
            kind = rng.choice(("toggle", "toggle", "file"))
            if kind == "toggle":
                rel, a, b = rng.choice(toggles)
                path = self.root / rel
                text = path.read_text(encoding="utf-8")
                path.write_text(text.replace(a, b) if a in text else text.replace(b, a), encoding="utf-8", newline="\n")
            else:
                rel, text = rng.choice(files)
                path = self.root / rel
                path.unlink() if path.exists() else self.write(rel, text)
            with self.subTest(step=step, change=rel):
                errors, stats = check_wiki.run_checks(self.brain, self.files(), self.cache, explain=True,
                                                      explain_all=True)
                self.assertEqual(errors, self.full())
                seen.add(len(stats["reused"]))
                text = "\n".join(stats["explanation"])
                if " were re-checked" in text:
                    self.assertEqual(listed_once(text, stats["checked"],
                                                 lambda f: f.relative_to(self.brain).as_posix()), [], text)
        self.assertGreater(len(seen), 3)  # the sequence exercised partial reuse, not just all-or-nothing


class ChangesDuringARun(Fixture):
    """Files change while a check runs (a crawler re-captures a lesson, an editor saves a page, another run
    finishes first). A result is only cached if its inputs are still what it read, and the next run must then
    equal a full check."""

    def test_recapture_during_first_run_is_not_cached_as_current(self):
        """The first incremental run is a full pass. A lesson is re-captured with new wording halfway through."""
        raw = self.root / (TALK + ".md")
        recapture = lambda: raw.write_text(TALK_RAW.replace("Practice every day", "Practise every day"),
                                           encoding="utf-8", newline="\n")
        with self.around("rule-practice.md", after=recapture):
            errors, stats = self.incremental()
        # This run read the lesson once, before the re-capture, and reports on that version consistently.
        self.assertFalse(any("quote not at 0:00" in e for e in errors))
        # None of the results built on the superseded lesson were saved; the others were.
        self.assertEqual(self.rel(stats["changed"]), ["ingest/staging/pub.yaml", "wiki/rules/rule-practice.md",
                                                      "wiki/rules/rule-review.md", "wiki/sources/pub-talk.md"])
        errors, _ = self.assert_matches_full(checked=self.rel(stats["changed"]))
        self.assertEqual(sum("quote not at 0:00" in e for e in errors), 3, errors)

    def test_rolled_back_recapture_cannot_hide_a_broken_quote(self):
        """A quote is broken. While its page is checked, a re-capture briefly matches it and is then rolled back.
        The result read the short-lived version, so it must not be reused for the restored lesson."""
        self.edit("topic-brain/wiki/rules/rule-practice.md", '"Practice every day', '"Practise every day')
        errors, _ = self.assert_matches_full()
        self.assertTrue(any("rule-practice.md:9: quote not at 0:00" in e for e in errors))
        self.edit("topic-brain/wiki/rules/rule-practice.md", "# Practice daily", "# Practise daily")
        raw = self.root / (TALK + ".md")
        transient = TALK_RAW.replace("Practice every day", "Practise every day")
        with self.around("rule-practice.md", before=lambda: raw.write_text(transient, encoding="utf-8", newline="\n"),
                         after=lambda: raw.write_text(TALK_RAW, encoding="utf-8", newline="\n")):
            errors, stats = self.incremental()
        self.assertFalse(any("rule-practice.md:9" in e for e in errors))  # it did see the matching version
        self.assertIn("wiki/rules/rule-practice.md", self.rel(stats["changed"]))
        page = self.brain / "wiki/rules/rule-practice.md"
        current = check_wiki.digest(page.read_bytes())
        self.assertNotEqual(self.cached("wiki/rules/rule-practice.md")["deps"]["file"][str(page)], current)
        errors, _ = self.assert_matches_full(checked=["wiki/rules/rule-practice.md", "wiki/rules/rule-review.md"])
        self.assertTrue(any("rule-practice.md:9: quote not at 0:00" in e for e in errors))

    def test_page_saved_again_while_it_is_checked(self):
        """An editor saves a page, the check starts, and the author saves a second edit before it finishes."""
        self.edit("topic-brain/wiki/topics/links.md", "See the", "Read the")
        second_save = lambda: self.edit("topic-brain/wiki/topics/links.md", "Read the", "Don?t miss the")
        with self.around("links.md", after=second_save):
            errors, stats = self.incremental()
        self.assertFalse(any("possible corruption" in e for e in errors))
        # The contested rule read the first save too (it scans every page's frontmatter).
        self.assertEqual(self.rel(stats["changed"]), ["wiki/rules/rule-review.md", "wiki/topics/links.md"])
        errors, _ = self.assert_matches_full(checked=["wiki/rules/rule-review.md", "wiki/topics/links.md"])
        self.assertTrue(any("links.md:9: possible corruption" in e for e in errors))

    def test_every_file_is_read_once_per_run(self):
        """A contested rule reads its own frontmatter again when it looks for debate pages, and every page is
        also read by its own check. A save between two reads must not give results two versions of a page."""
        accessed = []
        with logging_filesystem(accessed), patch.object(check_wiki, "_save_entries", return_value=[]):
            self.incremental()  # checks every file; the save (which re-reads inputs on purpose) is left out
        reads = [path for operation, path in accessed if operation in READS]
        self.assertEqual(sorted(reads), sorted(set(reads)))
        self.assertIn(str(self.brain / "wiki/rules/rule-review.md"), reads)

    def test_slow_run_cannot_replace_a_newer_result(self):
        """A long first pass checks a page with a broken quote. Meanwhile the author fixes the page and checks
        it with a quick incremental run, which finishes first. The long pass must not put its outdated result
        back."""
        self.edit("topic-brain/wiki/rules/rule-practice.md", '"Practice every day', '"Practise every day')

        def fix_and_check():
            self.edit("topic-brain/wiki/rules/rule-practice.md", '"Practise every day', '"Practice every day')
            quick = self.cli(self.brain / "wiki/rules/rule-practice.md")
            self.assertEqual((quick.returncode, quick.stdout), (0, "ok: 1 files\n"), quick.stdout + quick.stderr)

        with self.around("rule-practice.md", after=fix_and_check):
            errors, stats = self.incremental()
        self.assertTrue(any("rule-practice.md:9: quote not at 0:00" in e for e in errors))  # the slow run's view
        self.assertEqual(self.cached("wiki/rules/rule-practice.md")["errors"], [])  # the quick run's result stays
        self.assertEqual(self.rel(stats["changed"]), ["wiki/rules/rule-practice.md", "wiki/rules/rule-review.md"])
        errors, _ = self.assert_matches_full(checked=["wiki/rules/rule-review.md"])
        self.assertFalse(any("rule-practice.md" in e for e in errors))

    def test_slow_run_of_replaced_checker_code_does_not_overwrite_the_new_cache(self):
        """The checker is updated while a long run of the old version is still going; a run of the new code
        saves first. The old run must not replace that cache with results from the old code."""
        current = check_wiki.checker_fingerprint()
        newer = lambda: self.assertEqual(self.cli().returncode, 1)  # a complete run of the current code
        with patch.object(check_wiki, "checker_fingerprint", side_effect=["old code", current]), \
                self.around("debate-review.md", after=newer), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            self.incremental()
        self.assertIn("the checker changed during this run", stderr.getvalue())
        data = self.read_cache()
        self.assertEqual((data["header"]["checker"], len(data["files"])), (current, 9))
        self.assert_matches_full(checked=[])

    def test_warning_names_the_files_to_recheck(self):
        script = (
            "import sys, pathlib, runpy\n"
            f"sys.path.insert(0, {str(TOOLS)!r})\n"
            "import check_wiki\n"
            "real = check_wiki.check_page\n"
            "def check_page(brain, path, errors):\n"
            "    real(brain, path, errors)\n"
            "    if path.name == 'links.md':\n"
            "        path.write_text(path.read_text(encoding='utf-8') + 'Saved again.\\n', encoding='utf-8')\n"
            "check_wiki.check_page = check_page\n"
            f"sys.argv = ['check_wiki.py', '--brain', {str(self.brain)!r}, '--incremental', '--cache', {str(self.cache)!r}]\n"
            "check_wiki.main()\n")
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", "-c", script],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("2 files or their sources changed while being checked", result.stderr)
        self.assertIn("\n  topic-brain/wiki/topics/links.md", result.stderr)


def relink(link, target):
    """Point a symlink somewhere else in one step, as a careful reorganisation would."""
    temporary = link.with_name(link.name + ".new")
    temporary.symlink_to(target)
    os.replace(temporary, link)


@unittest.skipIf(os.name == "nt", "creating symlinks needs extra privileges on Windows")
class Reorganization(Fixture):
    """Pages and captures move and links are re-pointed, often with the bytes unchanged. The cache must notice
    where files are and where links lead, not only what they contain."""

    BOOK = "library/pub/raw/book.md"
    EDITION = "library/pub/raw/editions/book-2025.md"

    def link_book(self):
        """book.md becomes a link to the current edition, as after adopting an editions layout."""
        book = self.root / self.BOOK
        brainlib.write_text(self.root / self.EDITION, book.read_text(encoding="utf-8"))
        book.unlink()
        book.symlink_to(self.root / self.EDITION)
        self.assert_matches_full(checked=["wiki/debates/debate-review.md"])  # same bytes, new location

    def test_page_moved_to_another_depth_keeps_its_bytes_but_not_its_links(self):
        self.incremental()
        (self.brain / "wiki/topics/links.md").rename(self.brain / "wiki/links.md")
        errors, _ = self.assert_matches_full(checked=["brain.md", "wiki/links.md", "wiki/rules/rule-review.md"])
        self.assertIn("topic-brain/wiki/links.md:9: unresolved Markdown link outside the brain folder: "
                      "../../../outside/guide.md", errors)
        self.assertNotIn(str(self.brain / "wiki/topics/links.md"),
                         self.read_cache()["files"])
        self.edit("topic-brain/wiki/links.md", "](../../../outside", "](../../outside")
        errors, _ = self.assert_matches_full(checked=["wiki/links.md", "wiki/rules/rule-review.md"])
        self.assertFalse(any("unresolved Markdown link" in e for e in errors))

    def test_moved_capture_breaks_citations_until_they_are_updated(self):
        self.incremental()
        moved = self.root / "library/pub/raw/books/book.md"
        moved.parent.mkdir()
        (self.root / self.BOOK).rename(moved)  # identical bytes
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md"])
        self.assertTrue(any("raw file not found: library/pub/raw/book" in e for e in errors))
        self.edit("topic-brain/wiki/debates/debate-review.md", "raw/book.md]", "raw/books/book.md]")
        self.edit("topic-brain/wiki/debates/debate-review.md", "raw/book]]", "raw/books/book]]")
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md", "wiki/rules/rule-review.md"])
        self.assertFalse(any("debate-review" in e for e in errors))

    def test_source_link_repointed_at_identical_bytes(self):
        self.incremental()
        self.link_book()
        book = self.root / self.BOOK
        copy = self.root / "library/pub/raw/editions/book-2025-copy.md"
        copy.write_bytes((self.root / self.EDITION).read_bytes())
        relink(book, copy)  # still inside raw/: same findings, but the link moved, so check again
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md"])
        self.assertFalse(any("debate-review" in e for e in errors))
        download = self.root / "downloads/book.md"
        brainlib.write_text(download, copy.read_text(encoding="utf-8"))
        relink(book, download)  # identical bytes, but outside raw/
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md"])
        self.assertTrue(any("debate-review.md:9: raw file not found: library/pub/raw/book" in e for e in errors))
        relink(book, self.root / self.EDITION)
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md"])
        self.assertFalse(any("debate-review" in e for e in errors))

    def test_source_directory_link_swapped_for_an_identical_tree(self):
        import shutil
        self.incremental()
        raw = self.root / "library/pub/raw"
        captures = self.root / "library/pub/captures"
        captures.mkdir()
        raw.rename(captures / "2025")
        shutil.copytree(captures / "2025", captures / "2026")
        raw.symlink_to(captures / "2025", target_is_directory=True)
        citing = ["ingest/staging/pub.yaml", "wiki/debates/debate-review.md", "wiki/rules/rule-practice.md",
                  "wiki/rules/rule-review.md", "wiki/sources/pub-talk.md"]
        self.assert_matches_full(checked=citing)
        relink(raw, captures / "2026")
        self.assert_matches_full(checked=citing)

    def test_page_moved_while_it_is_checked(self):
        """A page is moved after the run listed it, during its own check. The run must not crash."""
        self.incremental()
        self.edit("topic-brain/wiki/debates/debate-review.md", "# How often", "# How often to review notes")
        page = self.brain / "wiki/debates/debate-review.md"
        move = lambda: page.rename(self.brain / "wiki/debates/review-frequency.md")
        with self.around("debate-review.md", before=move):
            errors, stats = self.incremental()
        self.assertIn("topic-brain/wiki/debates/debate-review.md: file not found", errors)
        self.assertIn(page, stats["changed"])
        errors, _ = self.assert_matches_full()
        self.assertFalse(any(e.endswith(": file not found") for e in errors))
        self.assert_matches_full(checked=[])

    def test_source_link_replaced_non_atomically_during_a_check(self):
        """The old link is removed and a new one created, and the check reads in between. It starts that file
        again instead of crashing, and does not cache what it saw in the gap."""
        self.incremental()
        self.link_book()
        self.edit("topic-brain/wiki/debates/debate-review.md", "# How often", "# How often to review notes")
        book = self.root / self.BOOK
        second = self.root / "library/pub/raw/editions/book-2026.md"
        brainlib.write_text(second, "**[p. 1]**\nIntroduction.\n**[p. 2]**\nReview monthly.\n")
        real = check_wiki.is_file

        def is_file(path):
            found = real(path)
            if path == book and found:
                book.unlink()  # removed right after the check saw it
            return found
        with patch.object(check_wiki, "is_file", is_file), \
                self.around("debate-review.md", after=lambda: book.symlink_to(second)):
            errors, stats = self.incremental()
        self.assertTrue(any("raw file not found: library/pub/raw/book" in e for e in errors))  # the gap
        self.assertIn(self.brain / "wiki/debates/debate-review.md", stats["changed"])
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md"])
        self.assertFalse(any("debate-review" in e for e in errors))

    def test_two_checks_overlap_while_a_source_link_is_replaced(self):
        """Check A is under way and has read the book through its link. The link is replaced with a repaginated
        edition and check B runs to the end. A finishes last but must not overwrite B's results."""
        self.incremental()
        self.link_book()
        self.edit("topic-brain/wiki/debates/debate-review.md", "# How often", "# How often to review notes")
        second = self.root / "library/pub/raw/editions/book-2026.md"
        brainlib.write_text(second, "**[p. 1]**\nIntroduction.\n**[p. 3]**\nReview monthly.\n")
        outputs = {}

        def replace_link_and_run_b():
            relink(self.root / self.BOOK, second)
            outputs["B"] = self.cli()
        with self.around("debate-review.md", after=replace_link_and_run_b):
            errors_a, stats_a = self.incremental()
        broken = "topic-brain/wiki/debates/debate-review.md:9: no block 'p. 2' in library/pub/raw/book"
        self.assertNotIn(broken, errors_a)  # A read the old edition
        self.assertIn(broken, outputs["B"].stdout)  # B read the new one
        self.assertEqual(self.rel(stats_a["changed"]), ["wiki/debates/debate-review.md"])
        self.assertEqual(self.cached("wiki/debates/debate-review.md")["errors"], [broken])  # B's result stays
        errors, _ = self.assert_matches_full(checked=[])
        self.assertIn(broken, errors)
        self.edit("topic-brain/wiki/debates/debate-review.md", "@ p. 2", "@ p. 3")
        errors, _ = self.assert_matches_full(checked=["wiki/debates/debate-review.md", "wiki/rules/rule-review.md"])
        self.assertNotIn(broken, errors)


class CacheRecovery(Fixture):
    """The cache is derived data: whatever happens to it (a run killed while saving it, truncation, damage,
    another brain's copy, an old backup), the next run must equal a full check and leave an intact cache."""

    def settled(self, checked=None, note=None):
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            errors, stats = self.assert_matches_full(checked=checked)
        if note:
            self.assertIn(note, stderr.getvalue())
        self.read_cache()  # intact
        self.assert_matches_full(checked=[])
        return errors, stats

    def everything(self):
        return self.rel(self.files())

    def test_truncated_at_any_length(self):
        self.incremental()
        good = self.cache.read_bytes()
        for length in (0, 1, len(good) // 3, good.index(b"\n"), good.index(b"\n") + 1, len(good) - 1):
            with self.subTest(length=length):
                self.cache.write_bytes(good[:length])
                self.settled(checked=self.everything(), note="unreadable")
                good = self.cache.read_bytes()

    def test_altered_cache_that_is_still_valid_json(self):
        self.incremental()
        data = self.cache.read_bytes()
        self.cache.write_bytes(data.replace(b'"errors":[]', b'"errors":["made-up finding"]', 1))
        errors, _ = self.settled(checked=self.everything(), note="checksum mismatch")
        self.assertNotIn("made-up finding", errors)

    def test_cache_copied_from_another_brain(self):
        other = self.root / "elsewhere/topic-brain"
        shutil.copytree(self.brain, other)
        check_wiki.run_checks(other, check_wiki.default_files(other), self.cache)
        self.settled(checked=self.everything(), note="written for another brain")

    def test_old_backup_is_reused_only_where_still_exact(self):
        self.incremental()
        backup = self.cache.read_bytes()
        self.edit("topic-brain/wiki/topics/pending.md", "not captured yet", "still to capture")
        self.edit(TALK + ".md", "Keep a record", "Keep records")
        self.incremental()
        self.cache.write_bytes(backup)
        self.settled(checked=["ingest/staging/pub.yaml", "wiki/rules/rule-practice.md", "wiki/rules/rule-review.md",
                              "wiki/sources/pub-talk.md", "wiki/topics/pending.md"])

    def test_file_format_and_permissions(self):
        self.incremental()
        first = json.loads(self.cache.read_bytes().partition(b"\n")[0])
        self.assertEqual(first["format"], check_wiki.CACHE_VERSION)
        if os.name != "nt":
            self.assertEqual(self.cache.stat().st_mode & 0o777, 0o600)  # findings quote private sources

    def start_writer(self, pause):
        """A real check_wiki.py process paused in the middle of saving the cache."""
        import reorganize_incremental_wiki as scenario
        paused, resume = self.root / "paused", self.root / "resume"
        args = ["--brain", str(self.brain), "--incremental", "--cache", str(self.cache)]
        driver = scenario.DRIVER.format(tools=str(TOOLS), pause=pause, paused=str(paused), resume=str(resume),
                                        cache=str(self.cache), args=args)
        writer = subprocess.Popen([sys.executable, "-X", "utf8", "-I", "-B", "-c", driver],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        deadline = time.time() + 60
        while not paused.exists():
            if writer.poll() is not None or time.time() > deadline:
                writer.kill()
                self.fail("the writer did not pause: " + writer.communicate()[1].decode(errors="replace"))
            time.sleep(0.02)
        self.addCleanup(lambda: (resume.touch(), writer.kill(), writer.communicate()))
        return writer, resume

    def lock_is_free(self):
        from filelock import FileLock, Timeout
        try:
            with FileLock(str(self.cache) + ".lock", timeout=0):
                return True
        except Timeout:
            return False

    def test_writer_killed_while_saving_leaves_the_previous_cache_and_no_lock(self):
        self.incremental()
        previous = self.cache.read_bytes()
        self.edit("topic-brain/brain.md", "Start with", "Begin with")
        writer, _ = self.start_writer("before-flush")
        self.assertFalse(self.lock_is_free())
        writer.kill()
        writer.communicate()
        self.assertEqual(self.cache.read_bytes(), previous)  # the new cache never replaced it
        self.assertTrue(self.lock_is_free())
        self.assertEqual(len([p for p in self.cache.parent.iterdir() if p.name.endswith(".tmp")]), 1)
        self.settled(checked=["brain.md"])
        self.assertEqual([p for p in self.cache.parent.iterdir() if p.name.endswith(".tmp")], [])

    def test_hung_writer_cannot_block_a_run_forever(self):
        """A writer suspended while holding the lock: the other run gives up saving, not reporting."""
        self.incremental()
        self.edit("topic-brain/brain.md", "Start with", "Begin with")
        writer, resume = self.start_writer("before-flush")
        from filelock import FileLock
        with patch.object(brainlib, "file_lock", lambda path: FileLock(str(path) + ".lock", timeout=1)), \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            errors, stats = self.incremental()
        self.assertEqual(errors, self.full())
        self.assertIn("could not save cache", stderr.getvalue())
        resume.touch()
        self.assertEqual(writer.wait(timeout=30), 1)  # the writer finishes normally (the card has an error)
        self.settled(checked=[])


def page(*lines):
    """A page print from body lines (each long enough to count)."""
    return check_wiki.page_print(("---\ntype: topic\n---\n" + "".join(f"- {line} for this page.\n" for line in lines)).encode())


def lines(prefix, count, start=0):
    return [f"{prefix} line number {n:02d}" for n in range(start, start + count)]


class PageMatching(unittest.TestCase):
    """match_pages names an origin only when one page clearly fits; otherwise it lists the candidates."""

    def match(self, new, old, present=()):
        old = {name: dict(value, present=name in present) for name, value in old.items()}
        return check_wiki.match_pages(new, old)

    def test_similar_pages_each_moved_and_edited(self):
        template = lines("shared template", 4)  # every rule page has these
        old = {f"old/{x}.md": page(*template, *lines(x, 8)) for x in "abc"}
        new = {f"new/{x}.md": page(*template, *lines(x, 7), f"an edited line in {x} page") for x in "abc"}
        relations = self.match(new, old)
        for x in "abc":  # own page: about 90% shared; the others: the 4 template lines (35%)
            self.assertEqual((relations[f"new/{x}.md"]["kind"], relations[f"new/{x}.md"]["from"]), ("moved", f"old/{x}.md"))

    def test_pages_too_similar_to_tell_apart(self):
        template = lines("shared template", 10)
        old = {f"old/{x}.md": page(*template, *lines(x, 2)) for x in "abc"}
        new = {"new/a.md": page(*template, *lines("a", 1), "a brand new line in this page")}
        relation = self.match(new, old)["new/a.md"]  # a: 11 of 12 lines, b and c: 10 of 12
        self.assertEqual(relation["kind"], "unclear")
        self.assertEqual([g for g, _ in relation["candidates"]], ["old/a.md", "old/b.md", "old/c.md"])

    def test_split_into_two(self):
        old = {"old/guide.md": page(*lines("guide", 20))}
        new = {"new/guide-basics.md": page(*lines("guide", 10), "basics introduction line here"),
               "new/guide-advanced.md": page(*lines("guide", 10, 10), "advanced introduction line")}
        relations = self.match(new, old)
        for name in new:
            self.assertEqual((relations[name]["kind"], relations[name]["from"]), ("split", "old/guide.md"))
        self.assertEqual(sorted(m for m, _ in relations["new/guide-basics.md"]["parts"]), sorted(new))

    def test_split_next_to_an_unrelated_move_that_quotes_it(self):
        old = {"old/guide.md": page(*lines("guide", 20)), "old/notes.md": page(*lines("notes", 12), *lines("guide", 4))}
        new = {"new/guide-basics.md": page(*lines("guide", 10)), "new/guide-advanced.md": page(*lines("guide", 10, 10)),
               "new/notes.md": page(*lines("notes", 12), *lines("guide", 4))}  # also quotes the guide
        relations = self.match(new, old)
        self.assertEqual(relations["new/guide-basics.md"]["kind"], "split")
        self.assertEqual((relations["new/notes.md"]["kind"], relations["new/notes.md"]["from"]), ("moved", "old/notes.md"))

    def test_copy_left_behind_is_reported_with_its_twin(self):
        body = lines("method", 12)
        relations = self.match({"new/method.md": page(*body), "drafts/method.md": page(*body)}, {"old/method.md": page(*body)})
        self.assertEqual(relations["new/method.md"]["kind"], "unclear")
        self.assertEqual(relations["new/method.md"]["twins"], ["drafts/method.md"])

    def test_section_split_off_a_page_that_remains(self):
        old = {"old/guide.md": page(*lines("guide", 20))}  # still there, now without the moved section
        new = {"new/guide-faq.md": page(*lines("guide", 8, 12), "a new line for the faq page")}
        relation = self.match(new, old, present={"old/guide.md"})["new/guide-faq.md"]
        self.assertEqual((relation["kind"], relation["from"], relation["present"]), ("split", "old/guide.md", True))

    def test_merge_of_two(self):
        old = {"old/words.md": page(*lines("words", 10)), "old/phrases.md": page(*lines("phrases", 10))}
        new = {"new/diction.md": page(*lines("words", 9), *lines("phrases", 9), "a line joining the two parts")}
        relation = self.match(new, old)["new/diction.md"]
        self.assertEqual(relation["kind"], "merged")
        self.assertEqual(sorted(g for g, _ in relation["from"]), sorted(old))

    def test_merge_with_a_dominant_origin_is_not_a_move(self):
        """One old page makes up most of the new one, but most of a second old page went into it too."""
        old = {"old/rule.md": page(*lines("rule", 12), *lines("shared", 4)),
               "old/glossary.md": page(*lines("glossary", 4), *lines("shared", 4))}
        new = {"new/merged.md": page(*lines("rule", 12), *lines("shared", 4), *lines("glossary", 4))}
        relation = self.match(new, old)["new/merged.md"]  # 80% of it from the rule, 40% from the glossary
        self.assertEqual(relation["kind"], "merged")
        self.assertEqual(sorted(g for g, _ in relation["from"]), ["old/glossary.md", "old/rule.md"])

    def test_no_move_when_another_page_also_went_in(self):
        """Most of the glossary is in the new page, but also in a second new page: not a clean move of the rule."""
        old = {"old/rule.md": page(*lines("rule", 12), *lines("shared", 4)),
               "old/glossary.md": page(*lines("glossary", 4), *lines("shared", 4))}
        new = {"new/merged.md": page(*lines("rule", 12), *lines("shared", 4), *lines("glossary", 4)),
               "new/glossary-copy.md": page(*lines("glossary", 4), *lines("shared", 4), *lines("notes", 4))}
        relation = self.match(new, old)["new/merged.md"]  # 80% from the rule, yet the glossary is in both
        self.assertEqual(relation["kind"], "unclear")
        self.assertEqual(sorted(g for g, _ in relation["candidates"]), ["old/glossary.md", "old/rule.md"])

    def test_page_quoting_another_moved_page_is_still_a_clear_move(self):
        """A topic page moves and gains more quotes from a source page, which itself moves unchanged. The new topic
        page is as much like the old source page (67%) as like its old self, but that page clearly went elsewhere."""
        quotes = lines("quoted", 12)
        old = {"old/topic.md": page(*lines("topic", 6), *quotes[:6]), "old/source.md": page(*quotes, *lines("source", 18))}
        new = {"new/topic.md": page(*lines("topic", 6), *quotes), "new/source.md": page(*quotes, *lines("source", 18))}
        relations = self.match(new, old)
        self.assertEqual((relations["new/topic.md"]["kind"], relations["new/topic.md"]["from"]), ("moved", "old/topic.md"))
        self.assertEqual((relations["new/source.md"]["kind"], relations["new/source.md"]["from"]), ("moved", "old/source.md"))

    def test_identical_old_pages_are_not_a_merge(self):
        body = lines("duplicated", 10)
        old = {"old/one.md": page(*body), "old/two.md": page(*body)}
        relation = self.match({"new/page.md": page(*body)}, old)["new/page.md"]
        self.assertEqual(relation["kind"], "unclear")
        self.assertEqual(sorted(g for g, _ in relation["candidates"]), sorted(old))

    def test_two_copies_of_one_page_are_not_a_split(self):
        body = lines("copied", 10)
        relations = self.match({"new/one.md": page(*body), "new/two.md": page(*body)}, {"old/page.md": page(*body)})
        self.assertEqual({r["kind"] for r in relations.values()}, {"unclear"})

    def test_same_file_name_but_rewritten(self):
        old = {"old/notes.md": page(*lines("old notes", 10)), "older/notes.md": page(*lines("older notes", 10))}
        relation = self.match({"new/notes.md": page(*lines("rewritten", 10))}, old)["new/notes.md"]
        self.assertEqual((relation["kind"], relation["same_name"]), ("unclear", True))
        self.assertEqual(sorted(g for g, _ in relation["candidates"]), sorted(old))

    def test_unrelated_page_is_new(self):
        relations = self.match({"new/a.md": page(*lines("fresh", 10))}, {"old/b.md": page(*lines("gone", 10))})
        self.assertEqual(relations["new/a.md"], {"kind": "new"})


from reorganize_incremental_wiki import listed_once, report_sections  # noqa: E402  (shared with the scenario script)


class Explaining:
    def explain(self, limit_all=True):
        errors, stats = check_wiki.run_checks(self.brain, self.files(), self.cache, explain=True,
                                              explain_all=limit_all)
        self.assertEqual(errors, self.full())
        text = "\n".join(stats["explanation"])
        if " were re-checked" in text:
            self.assertEqual(listed_once(text, stats["checked"], self.show), [], text)
        return text

    def show(self, path):
        return path.relative_to(self.brain).as_posix()


class Explain(Explaining, Fixture):
    """--explain: each changed input once, each re-checked file once with all its reasons, and guesses about
    moved, split and merged pages kept apart from the facts."""

    def test_no_cache_then_nothing_to_do(self):
        self.assertEqual(self.explain(), "incremental: all 9 files were checked: there was no cache yet")
        self.assertEqual(self.explain(), "incremental: nothing needed re-checking (9 results reused)")

    def test_own_edit_versus_a_page_that_depends_on_it(self):
        self.incremental()
        self.edit("topic-brain/wiki/rules/rule-practice.md", "# Practice daily", "# Practise daily")
        self.assertEqual(report_sections(self.explain()), {
            "inputs that changed": ["[1] wiki/rules/rule-practice.md: content changed"],
            "re-checked in place": ["own edit:", "wiki/rules/rule-practice.md",
                                    "[1]:", "wiki/rules/rule-review.md"]})  # the contested rule scans every page

    def test_own_edit_and_source_change_are_one_line_per_file(self):
        self.incremental()
        self.edit(TALK + ".md", "Keep a record", "Keep records")
        self.edit("topic-brain/wiki/sources/pub-talk.md", "# Talk", "# The talk")
        sections = report_sections(self.explain())
        self.assertEqual(sections["inputs that changed"][0], "[1] library/pub/raw/talk.md: content changed")
        self.assertEqual(sections["re-checked in place"][:2], ["own edit and [1]:", "wiki/sources/pub-talk.md"])
        self.assertIn("[1]:", sections["re-checked in place"])

    def test_moved_pages_and_a_new_one(self):
        self.incremental()
        (self.brain / "wiki/topics/links.md").rename(self.brain / "wiki/links.md")
        self.write("topic-brain/wiki/topics/new-topic.md", NEW_TOPIC)
        sections = report_sections(self.explain())
        self.assertIn("[1] wiki/topics/links.md: no longer exists (moved to wiki/links.md)", sections["inputs that changed"])
        self.assertIn("[2] the list of wiki pages: 2 added, 1 removed (see below)", sections["inputs that changed"])
        self.assertEqual(sections["pages at new paths"], [
            "moved    wiki/links.md  from wiki/topics/links.md (content unchanged)", "new      wiki/topics/new-topic.md"])

    def test_removed_page_without_a_match(self):
        self.incremental()
        (self.brain / "wiki/topics/links.md").unlink()
        self.write("topic-brain/wiki/topics/new-topic.md", NEW_TOPIC)
        sections = report_sections(self.explain())
        self.assertEqual(sections["removed"], ["removed (no new page matches): wiki/topics/links.md"])

    def test_moved_capture_says_where_its_content_went(self):
        self.incremental()
        (self.root / "library/pub/raw/2026").mkdir()
        (self.root / "library/pub/raw/book.md").rename(self.root / "library/pub/raw/2026/book-edition.md")
        self.assertIn("[1] library/pub/raw/book.md: no longer exists (its content is now at "
                      "library/pub/raw/2026/book-edition.md)", self.explain())

    @unittest.skipIf(os.name == "nt", "creating symlinks needs extra privileges on Windows")
    def test_replaced_links(self):
        self.incremental()
        book = self.root / "library/pub/raw/book.md"
        first, second = book.with_name("book-2025.md"), book.with_name("book-2026.md")
        book.rename(first)
        second.write_bytes(first.read_bytes())
        book.symlink_to(first.name)
        self.assertIn("library/pub/raw/book.md: is now a link to book-2025.md (was a regular file)", self.explain())
        relink(book, second.name)
        self.assertIn("library/pub/raw/book.md: link now points to book-2026.md (was book-2025.md)", self.explain())
        brainlib.write_text(self.root / "downloads/book.md", first.read_text(encoding="utf-8"))
        relink(book, self.root / "downloads/book.md")
        self.assertIn("library/pub/raw/book.md: link now points to downloads/book.md (was book-2026.md)", self.explain())
        book.unlink()
        first.rename(book)
        self.assertIn("library/pub/raw/book.md: is a regular file again (was a link to downloads/book.md)",
                      self.explain())

    def test_settings_aliases_brains_and_link_targets(self):
        self.incremental()
        self.edit("topic-brain/brain.md", "kind: topic", "kind: topic\ndefault_speaker: Ada Expert")
        sections = report_sections(self.explain())
        self.assertEqual(sections["inputs that changed"],
                         ["[1] brain.md settings: default_speaker '(unset)' -> 'Ada Expert'"])
        self.assertEqual(sections["re-checked in place"][:2], ["own edit:", "brain.md"])  # the card reads no settings
        self.write("library/people.yaml", "ada: {name: Ada Expert, aliases: [Ada, A.E.]}\n")
        self.assertIn("[1] speaker aliases in library/people.yaml: changed for ada", self.explain())
        self.write("other-brain/brain.md", "# Other\n")
        self.assertIn("[1] the other brains in the workspace: added other-brain", self.explain())
        (self.root / "outside/guide.md").unlink()
        self.assertIn("[1] outside/guide.md: no longer exists", self.explain())

    def test_discarded_cache(self):
        self.incremental()
        self.cache.write_bytes(self.cache.read_bytes()[:100])
        self.assertIn("all 9 files were checked: cache that is unreadable (damaged: checksum mismatch", self.explain())
        with patch.object(check_wiki, "checker_fingerprint", return_value="another version"):
            self.assertEqual(self.explain(),
                             "incremental: all 9 files were checked: cache written by a different version of the checker")

    def test_result_not_saved_last_time(self):
        self.incremental()
        self.edit("topic-brain/wiki/topics/links.md", "See the", "Read the")
        with self.around("links.md", after=lambda: self.edit("topic-brain/wiki/topics/links.md", "Read", "Follow")):
            self.incremental()
        self.assertIn("wiki/topics/links.md (its last check was not saved)", report_sections(self.explain())["re-checked in place"])

    def test_long_groups_are_shortened_unless_verbose(self):
        for n in range(12):
            self.write(f"topic-brain/wiki/topics/extra-{n:02d}.md", NEW_TOPIC)
        self.incremental()
        self.edit("topic-brain/brain.md", "kind: topic", "kind: topic\ndefault_speaker: Ada Expert")
        self.assertIn("... and 10 more (--verbose lists them all)", self.explain(limit_all=False))
        self.edit("topic-brain/brain.md", "default_speaker: Ada Expert", "default_speaker: Bo Guest")
        self.assertNotIn("more (--verbose", self.explain(limit_all=True))

    def test_command_line(self):
        self.incremental()
        self.edit("topic-brain/wiki/topics/links.md", "See the", "Read the")
        explained = self.cli("--explain")
        full = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"),
                               "--brain", str(self.brain)], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual((explained.returncode, explained.stdout), (full.returncode, full.stdout))
        self.assertIn("incremental: why 2 of 9 files were re-checked\n  inputs that changed:\n"
                      "    [1] wiki/topics/links.md: content changed\n", explained.stderr)
        bare = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"),
                               "--brain", str(self.brain), "--explain"], capture_output=True, text=True)
        self.assertEqual(bare.returncode, 2)


@unittest.skipIf(os.name == "nt", "creating symlinks needs extra privileges on Windows")
class MessyReorganization(Explaining, Fixture):
    """Several similar pages are moved and edited, one page is split, two are merged, a copy is left behind and
    a page is edited in place, all while the source they cite is re-pointed to a new capture."""

    RULE = """---
type: rule
sources: [library/pub/raw/talk.md]
updated: 2026-01-01
status: consensus
---
# {title}

## Key points
- Shared template line: every habit rule cites the talk. ([[library/pub/raw/talk]] @ 0:00)
- Shared template line: rules are reviewed each season. ([[library/pub/raw/talk]] @ 0:30)
{points}
> "Practice every day to build skill." — Ada ([[library/pub/raw/talk]] @ 0:00)
"""

    def rule(self, title, topic, count=6):
        return self.RULE.format(title=title, points="".join(
            f"- {topic} point {n}: a specific habit about {topic}. ([[library/pub/raw/talk]] @ 0:30)\n"
            for n in range(count)))

    def setUp(self):
        super().setUp()
        for topic in ("notes", "drills", "rest"):
            self.write(f"topic-brain/wiki/rules/habit-{topic}.md", self.rule(f"Habit: {topic}", topic))
        self.write("topic-brain/wiki/topics/guide.md", self.rule("Guide", "guide", 12).replace("type: rule", "type: topic")
                   .replace("status: consensus\n", ""))
        for topic in ("words", "phrases"):
            self.write(f"topic-brain/wiki/topics/{topic}.md", self.rule(topic.title(), topic).replace(
                "type: rule", "type: topic").replace("status: consensus\n", ""))
        self.write("topic-brain/wiki/methods/review.md", self.rule("Review", "review").replace(
            "type: rule", "type: method").replace("status: consensus\n", ""))
        brainlib.write_text(self.root / "library/pub/raw/talk-2026.md",
                            TALK_RAW.replace("Keep a record", "Keep a written record"))
        self.incremental()

    def reorganize(self):
        wiki = self.brain / "wiki"
        for topic in ("notes", "drills", "rest"):  # similar pages: moved into habits/ and retitled
            text = (wiki / f"rules/habit-{topic}.md").read_text(encoding="utf-8")
            (wiki / f"rules/habit-{topic}.md").unlink()
            self.write(f"topic-brain/wiki/rules/habits/{topic}.md", text.replace(f"# Habit: {topic}", f"# {topic.title()}"))
        guide = (wiki / "topics/guide.md").read_text(encoding="utf-8").splitlines(keepends=True)
        points = [l for l in guide if "guide point" in l]
        head = "".join(l for l in guide if "guide point" not in l and "Shared template" not in l)
        (wiki / "topics/guide.md").unlink()  # split in two
        self.write("topic-brain/wiki/topics/guide-basics.md", head.replace("# Guide", "# Guide basics") + "".join(points[:6]))
        self.write("topic-brain/wiki/topics/guide-advanced.md", head.replace("# Guide", "# Advanced guide") + "".join(points[6:]))
        words, phrases = ((wiki / f"topics/{t}.md").read_text(encoding="utf-8") for t in ("words", "phrases"))
        for t in ("words", "phrases"):
            (wiki / f"topics/{t}.md").unlink()
        self.write("topic-brain/wiki/topics/diction.md",  # merged
                   words.replace("# Words", "# Diction") + "".join(l + "\n" for l in phrases.splitlines() if "phrases point" in l))
        review = (wiki / "methods/review.md").read_text(encoding="utf-8")
        (wiki / "methods/review.md").unlink()  # moved, with a copy left behind
        self.write("topic-brain/wiki/methods/weekly/review.md", review)
        self.write("topic-brain/wiki/drafts/review.md", review)
        self.edit("topic-brain/wiki/sources/pub-talk.md", "# Talk", "# The talk")  # edited in place
        relink_to = self.root / "library/pub/raw/talk.md"  # the shared source is re-pointed
        relink_to.unlink()
        relink_to.symlink_to("talk-2026.md")

    def test_messy_reorganization(self):
        self.reorganize()
        text = self.explain()
        sections = report_sections(text)
        self.assertEqual(sections["inputs that changed"][0],
                         "[1] library/pub/raw/talk.md: is now a link to talk-2026.md (was a regular file); content changed")
        self.assertIn("own edit and [1]:", sections["re-checked in place"])
        new_paths = sections["pages at new paths"]
        for topic in ("drills", "notes", "rest"):
            self.assertIn(f"moved    wiki/rules/habits/{topic}.md  from wiki/rules/habit-{topic}.md "
                          "(edited; body lines unchanged); also [1]", new_paths)
        self.assertIn("split    wiki/topics/guide.md  into wiki/topics/guide-advanced.md (about 45% of it) and "
                      "wiki/topics/guide-basics.md (about 45% of it); also [1]", new_paths)
        self.assertTrue(any(line.startswith("merged   wiki/topics/diction.md  from wiki/topics/phrases.md") for line in new_paths))
        self.assertIn("unclear  wiki/drafts/review.md and wiki/methods/weekly/review.md  have nearly the same content and "
                      "could come from wiki/methods/review.md (about 100% of their lines); any of them could be the "
                      "moved page, the others copies", new_paths)
        self.assertNotIn("removed", sections)
        self.assert_matches_full(checked=[])  # the settled cache is complete

    def test_too_similar_pages_are_not_named(self):
        """Two habit pages are rewritten down to their shared template: either could be the origin."""
        wiki = self.brain / "wiki"
        template = "".join(l for l in (wiki / "rules/habit-notes.md").read_text(encoding="utf-8").splitlines(keepends=True)
                           if "notes point" not in l)
        for topic in ("notes", "drills"):
            (wiki / f"rules/habit-{topic}.md").unlink()
        self.write("topic-brain/wiki/rules/habit-basics.md", template.replace("# Habit: notes", "# Habit basics"))
        line = next(l for l in report_sections(self.explain())["pages at new paths"] if "habit-basics" in l)
        self.assertTrue(line.startswith("unclear  wiki/rules/habit-basics.md  could come from "), line)
        self.assertIn("wiki/rules/habit-drills.md", line)
        self.assertIn("wiki/rules/habit-notes.md", line)

    def test_guesses_do_not_change_what_is_reused_or_saved(self):
        self.reorganize()
        before = self.cache.read_bytes()
        _, quiet = check_wiki.run_checks(self.brain, self.files(), self.cache)
        after_quiet = self.cache.read_bytes()
        self.cache.write_bytes(before)
        _, explained = check_wiki.run_checks(self.brain, self.files(), self.cache, explain=True)
        self.assertEqual(self.cache.read_bytes(), after_quiet)
        self.assertEqual((explained["checked"], explained["reused"]), (quiet["checked"], quiet["reused"]))
        self.cache.write_bytes(before)
        with patch.object(check_wiki, "match_pages", side_effect=RuntimeError("matcher failed")):
            errors, broken = check_wiki.run_checks(self.brain, self.files(), self.cache, explain=True)
        self.assertEqual(errors, self.full())
        self.assertEqual(broken["explanation"], ["incremental: could not explain this run (RuntimeError: matcher failed)"])
        self.assertEqual(self.cache.read_bytes(), after_quiet)


class ReorganizationScript(unittest.TestCase):
    def test_sequence_passes(self):
        script = Path(__file__).resolve().parent / "reorganize_incremental_wiki.py"
        args = ["--scratch", str(SCRATCH)] if SCRATCH else []
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(script), *args],
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0 failed", result.stdout)


class OverlappingRunsStress(unittest.TestCase):
    """Realistic load on a generated course brain: a long incremental pass runs while lessons are re-captured
    and rolled back, pages are broken and fixed, and quick incremental runs check single pages. Whatever the
    timing, the cache must afterwards give exactly the full check's output."""

    def test_edits_and_quick_runs_during_a_long_pass(self):
        import benchmark_incremental_wiki as bench
        with tempfile.TemporaryDirectory(prefix="incremental-stress-", dir=SCRATCH) as temp:
            root = Path(temp).resolve()
            generator = bench.Generator(root, lessons=80, concepts=40, blocks=40, seed=7)
            generator.build()
            brain, cache = generator.brain, root / "cache.json"
            pages = sorted((brain / "wiki/topics").glob("*.md")) + sorted((brain / "wiki/rules").glob("*.md"))
            lessons = sorted((brain / "raw").rglob("*.md"))
            originals = {path: path.read_bytes() for path in pages + lessons}
            rng = random.Random(11)

            def cli(*args):
                return [sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"),
                        "--brain", str(brain), *map(str, args)]

            for round_ in range(4):
                long_pass = subprocess.Popen(cli("--incremental", "--cache", cache),
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                while long_pass.poll() is None:
                    path = rng.choice(pages + lessons)
                    text = path.read_text(encoding="utf-8")
                    if path.read_bytes() != originals[path]:
                        path.write_bytes(originals[path])  # roll back
                    elif path in lessons:
                        path.write_text(text.replace(" part ", " section "), encoding="utf-8", newline="\n")
                    else:
                        path.write_text(text.replace(" -- ([[", " -- ([[raw/main/m99/l99]] @ 0:00) ([[", 1),
                                        encoding="utf-8", newline="\n")
                    if path in pages and rng.random() < 0.5:
                        subprocess.run(cli("--incremental", "--cache", cache, path), capture_output=True)
                with self.subTest(round=round_):
                    incremental = subprocess.run(cli("--incremental", "--cache", cache), capture_output=True,
                                                 text=True, encoding="utf-8")
                    full = subprocess.run(cli(), capture_output=True, text=True, encoding="utf-8")
                    self.assertEqual((incremental.returncode, incremental.stdout), (full.returncode, full.stdout))
                    again = subprocess.run(cli("--incremental", "--cache", cache), capture_output=True,
                                           text=True, encoding="utf-8")
                    self.assertIn(" 0 checked,", again.stderr)
                    self.assertEqual(again.stdout, full.stdout)


class DependencyAudit(Fixture):
    """Every filesystem access during a tracked check must be a recorded input. A read added to the checker
    without the recording helpers could otherwise let a stale result be reused."""

    def setUp(self):
        super().setUp()
        self.write("topic-brain/raw/pending.md", "**[0:00]** Captured.\n")
        self.write("other-brain/brain.md", "# Other\n")

    def tracked_check(self, f):
        """Check one file as run_checks does: fresh caches, one read per file."""
        check_wiki.reset_caches()
        with patch.object(check_wiki, "_contents", {}):
            return check_wiki.tracked_check(self.brain, f)

    def unrecorded_reads(self):
        """{checked file name: [(operation, path), ...]} for accesses no recorded observation accounts for."""
        unrecorded = {}
        for f in self.files():
            accessed = []
            with logging_filesystem(accessed):
                _, deps = self.tracked_check(f)
            missing = sorted({(operation, path) for operation, path in accessed
                              if not self.recorded(deps, operation, path)})
            if missing:
                unrecorded[f.name] = missing
        return unrecorded

    def test_each_file_is_read_once_and_recorded_as_read(self):
        """Two reads of one file could see two versions; recorded values must match a fresh read."""
        for f in self.files():
            with self.subTest(file=f.name):
                accessed = []
                with logging_filesystem(accessed):
                    _, deps = self.tracked_check(f)
                reads = [path for operation, path in accessed if operation in READS]
                self.assertEqual(sorted(reads), sorted(set(reads)), "a file was read twice")
                self.assertTrue(check_wiki._Snapshot().unchanged(deps), deps)

    def recorded(self, deps, operation, path):
        """Whether an observation of the right kind covers this access."""
        wiki = str(self.brain / "wiki")
        if "wiki" in deps and (path == wiki or path.startswith(wiki + os.sep)):
            return True  # walking the wiki folder is the page listing
        if "siblings" in deps and path == str(self.root) and operation == "glob":
            return True  # the workspace's */brain.md glob
        if path in deps.get("yaml", {}):
            return True  # a YAML file recorded by its parsed value covers every way of loading it
        kinds = {"resolve": ("resolve",), "exists": ("exists",), "is_file": ("isfile",)}.get(
            operation, ("file", "frontmatter") if operation in READS else ())
        return any(path in deps.get(kind, {}) for kind in kinds)

    def test_unresolvable_link_is_recorded(self):
        self.write("topic-brain/wiki/topics/odd-links.md", NEW_TOPIC + "\n[Odd](bad%00name.md)\n")
        errors, _ = self.assert_matches_full()
        self.assertTrue(any("odd-links.md:11: invalid Markdown link path" in e for e in errors), errors)
        self.assertEqual(self.unrecorded_reads(), {})
        self.assert_matches_full(checked=[])

    def test_every_filesystem_read_is_recorded(self):
        self.maxDiff = None
        self.assertEqual(self.unrecorded_reads(), {}, "filesystem reads without a recording helper")

    def test_audit_catches_an_unrecorded_read(self):
        """The audit itself works: drop one kind of record and it must report the reads."""
        real = check_wiki.record
        for hidden, page in (("exists", "links.md"), ("file", "pub-talk.md"), ("isfile", "pub-talk.md"),
                             ("resolve", "demo.md"), ("resolve", "pending.md"), ("frontmatter", "pub-talk.md"),
                             ("wiki", "brain.md"), ("siblings", "links.md"), ("yaml", "pub-talk.md")):
            with self.subTest(hidden=hidden), patch.object(
                    check_wiki, "record", lambda kind, key, value: None if kind == hidden else real(kind, key, value)):
                self.assertIn(page, self.unrecorded_reads())


READS = {"read_text", "read_bytes", "open"}  # file contents: recorded as "file" (or "frontmatter") values
LISTINGS = {"glob", "rglob", "iterdir", "walk"}


@contextlib.contextmanager
def logging_filesystem(accessed):
    """Log (operation, path) for the outermost filesystem calls (not, say, the stat() inside Path.resolve())."""
    depth = [0]

    def logged(original, name):
        def wrapper(path, *args, **kwargs):
            if depth[0] == 0:
                accessed.append((name, str(path)))
            depth[0] += 1
            try:
                result = original(path, *args, **kwargs)
            finally:
                depth[0] -= 1
            return iterate(result) if name in LISTINGS else result
        return wrapper

    def iterate(results):  # glob() and walk() do their work while the caller iterates
        while True:
            depth[0] += 1
            try:
                item = next(results)
            except StopIteration:
                return
            finally:
                depth[0] -= 1
            yield item

    with contextlib.ExitStack() as stack:
        for name in ("read_text", "read_bytes", "open", "exists", "is_file", "is_dir", "stat", "lstat",
                     "is_symlink", "glob", "rglob", "iterdir", "resolve"):
            stack.enter_context(patch.object(Path, name, logged(getattr(Path, name), name)))
        stack.enter_context(patch.object(builtins, "open", logged(builtins.open, "open")))
        stack.enter_context(patch.object(os, "walk", logged(os.walk, "walk")))
        yield


class CommandLine(Fixture):
    def run_tool(self, *args):
        return subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"),
                               "--brain", str(self.brain), *map(str, args)],
                              cwd=self.root, capture_output=True, text=True, encoding="utf-8")

    def test_output_and_exit_code_match_full_check(self):
        full = self.run_tool()
        self.assertEqual(full.returncode, 1)
        cold, warm = self.run_tool("--incremental"), self.run_tool("--incremental")
        for result, summary in ((cold, "9 checked, 0 reused"), (warm, "0 checked, 9 reused")):
            self.assertEqual((result.returncode, result.stdout), (full.returncode, full.stdout))
            self.assertIn(f"incremental: {summary}", result.stderr)
        self.assertTrue((self.root / ".secrets/check-wiki/topic-brain.json").is_file())
        self.assertEqual(full.stderr, "")

    def test_passing_run_and_custom_cache(self):
        self.edit("topic-brain/brain.md", " and [[new-topic]]", "")
        self.write("topic-brain/raw/pending.md", "**[0:00]** Captured.\n")
        cache = self.root / "elsewhere/cache.json"
        for summary in ("9 checked", "0 checked"):
            result = self.run_tool("--incremental", "--cache", cache)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertTrue(result.stdout.startswith("warning: topic-brain/wiki/topics/links.md:"), result.stdout)
            self.assertTrue(result.stdout.endswith("\nok: 9 files (1 warnings)\n"), result.stdout)
            self.assertIn(summary, result.stderr)
        self.assertTrue(cache.is_file())

    def test_parallel_runs_keep_each_others_results(self):
        files = self.files()
        runs = [subprocess.Popen([sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"),
                                  "--brain", str(self.brain), "--incremental", *map(str, files[i::3])],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for i in range(3)]
        for run in runs:
            run.wait()
        result = self.run_tool("--incremental")
        self.assertIn("0 checked, 9 reused", result.stderr)

    def test_cache_requires_incremental(self):
        self.assertEqual(self.run_tool("--cache", self.root / "x.json").returncode, 2)


class ConflictingObservations(unittest.TestCase):
    def test_an_input_seen_with_two_values_in_one_check_is_never_current(self):
        # Two links to one outside file: it is created between their existence checks. The findings mix both
        # versions, so the result must not be saved, whatever the file looks like afterwards.
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "guide.md"
            with check_wiki.capture() as inputs:
                check_wiki.exists(target)
                target.write_text("now here\n", encoding="utf-8", newline="\n")
                check_wiki.exists(target)
            self.assertEqual(inputs["exists"][str(target)], check_wiki.CONFLICTING)
            self.assertFalse(check_wiki._Snapshot().unchanged(inputs))
            # Repeating the same value is no conflict.
            with check_wiki.capture() as inputs:
                check_wiki.exists(target)
                check_wiki.exists(target)
            self.assertTrue(check_wiki._Snapshot().unchanged(inputs))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, help="private scratch directory (default: the system temp folder)")
    args, remaining = parser.parse_known_args()
    if args.scratch:
        SCRATCH = args.scratch.resolve()
        if not SCRATCH.is_dir():
            parser.error("--scratch must be an existing private scratch directory")
    unittest.main(argv=[sys.argv[0], *remaining])
