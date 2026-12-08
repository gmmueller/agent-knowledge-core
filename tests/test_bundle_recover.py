"""Bundle rebuilds (merge_topic.py / merge_staging.py `bundles`) are all-or-nothing, for writers and readers.

Guarantees checked here:
- ingest/bundles/ stays a real folder holding exactly one complete set: the previous one until the new one is
  published, then the new one. A failed, killed or overlapping rebuild never leaves it empty or mixed.
- Killing the writer at any publication step leaves a usable set *before* any recovery runs. With an atomic folder
  exchange (Linux/macOS) that holds for the path itself; with the two-rename fallback (Windows, or filesystems
  without exchange) the path is briefly missing at one step, and readers (brainlib.reading_dir, rule_status.py)
  still get the previous set.
- A reader (rule_status.py) never combines files from two rebuilds, however the rebuilds interleave.
- Unrelated files in bundles/ and existing bundle folders carry over unchanged.

Run with: python -X utf8 -m unittest tests/test_bundle_recover.py
"""
import ast
import contextlib
import errno
import io
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from unittest.mock import patch

import yaml

REPO = pathlib.Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
sys.path.insert(0, str(TOOLS))
import brainlib
import merge_staging
import merge_topic
import rule_status

WAIT = 60  # generous upper bound for anything that should happen promptly
MODES = ("exchange", "two-rename")
# Publication steps in order, plus two kill points inside steps: part-way through writing the new set, and
# part-way through deleting the previous one. The new set is live from "swapped" on.
COMMITTED = {"swapped", "synced", "mid-clean", "cleaned"}


def kill_points(mode):
    steps = [s for s in brainlib.PUBLISH_STEPS if mode == "two-rename" or s != "moved-aside"]
    return ["mid-write", *steps[:steps.index("synced") + 1], "mid-clean", *steps[steps.index("synced") + 1:]]


def os_exchange(a: pathlib.Path, b: pathlib.Path) -> bool:
    """Ask the OS directly (not brainlib) to swap two folders, so a broken brainlib can't skip its own tests."""
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux"):
            return libc.renameat2(-100, os.fsencode(a), -100, os.fsencode(b), 2) == 0  # RENAME_EXCHANGE
        if sys.platform == "darwin":
            return libc.renamex_np(os.fsencode(a), os.fsencode(b), 2) == 0  # RENAME_SWAP
    except (OSError, AttributeError, TypeError):  # TypeError: no CDLL(None) on Windows
        pass
    return False


def swap_probe(exchange) -> bool:
    with tempfile.TemporaryDirectory() as temp:
        a, b = pathlib.Path(temp, "a"), pathlib.Path(temp, "b")
        a.mkdir(), b.mkdir()
        (a / "side").write_text("a", encoding="utf-8")
        return exchange(a, b) and (b / "side").is_file() and not (a / "side").exists()


EXCHANGE = swap_probe(os_exchange)
needs_exchange = unittest.skipUnless(EXCHANGE, "no atomic folder exchange on this OS/filesystem")


def snapshot(folder: pathlib.Path) -> dict:
    """Every file under folder (hidden ones included) -> bytes; None if the folder is missing."""
    if not folder.is_dir():
        return None
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def read_snapshot(folder: pathlib.Path) -> dict:
    """What a reader gets: the complete set brainlib.reading_dir serves."""
    with brainlib.reading_dir(folder) as live:
        return snapshot(live)


def mode_patch(mode):
    return patch.object(brainlib, "_exchange", return_value=False) if mode == "two-rename" else contextlib.nullcontext()


def child_prelude(mode):
    """Source for a child process that imports the tools, forcing the two-rename fallback if asked."""
    return textwrap.dedent(f"""
        import os, pathlib, sys
        sys.path.insert(0, {str(TOOLS)!r})
        import brainlib
        if {mode!r} == "two-rename":
            brainlib._exchange = lambda a, b: False
    """)


def first_stderr_line(proc, timeout=WAIT):
    line = []
    reader = threading.Thread(target=lambda: line.append(proc.stderr.readline()), daemon=True)
    reader.start()
    reader.join(timeout)
    return line[0] if line else ""


class BundleRebuild:
    """Scenarios shared by both merge tools; subclasses supply the brain fixture."""
    TOOL = MODULE = EXTRAS = None
    UNRELATED = {".gitkeep": b"", "README.txt": b"notes by hand\n", "extra/kept.yaml": b"nested: kept\n"}

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bundle-recover-")
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()
        self.brain = self.root / "brain"
        self.out = self.brain / "ingest" / "bundles"
        self.make_brain()

    def reset(self):
        for child in self.root.iterdir():
            shutil.rmtree(child)
        self.make_brain()

    # -- fixture helpers -------------------------------------------------------------------------------------

    def make_brain(self):
        raise NotImplementedError

    def stage(self, concepts: dict, batch="b01"):
        """Write one staging batch: {slug: point text}."""
        raise NotImplementedError

    def run_tool(self, *args, check=True):
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / self.TOOL), "--brain", str(self.brain),
                                 *args], capture_output=True, text=True, encoding="utf-8", timeout=WAIT * 2)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def run_main(self, *args):
        """In process, so failures can be injected with patches; output is swallowed."""
        with patch.object(sys, "argv", [self.TOOL, "--brain", str(self.brain), *args]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                self.MODULE.main()
            finally:
                self.stderr = err.getvalue()

    def kill_writer(self, mode, point):
        """Run `bundles` in a child process that dies via os._exit at `point`: no finally/except cleanup runs."""
        code = child_prelude(mode) + f"import {self.MODULE.__name__} as tool\nPOINT = {point!r}\n" + textwrap.dedent("""
            if POINT in brainlib.PUBLISH_STEPS:
                brainlib._step = lambda name: os._exit(9) if name == POINT else None
            elif POINT == "mid-write":  # the new set is half written
                write_bytes = pathlib.Path.write_bytes
                def write_then_die(path, *args, **kwargs):
                    if path.name == "gamma.yaml":
                        os._exit(9)
                    return write_bytes(path, *args, **kwargs)
                pathlib.Path.write_bytes = write_then_die
            elif POINT == "mid-clean":  # the previous set is half deleted
                def delete_one_then_die(path):
                    next(p for p in sorted(path.iterdir()) if p.is_file()).unlink()
                    os._exit(9)
                brainlib._remove_tree = delete_one_then_die
        """) + f"sys.argv = [{self.TOOL!r}, '--brain', {str(self.brain)!r}, 'bundles']\ntool.main()\nos._exit(0)\n"
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-c", code], capture_output=True, text=True,
                                encoding="utf-8", timeout=WAIT * 2)
        self.assertEqual(result.returncode, 9, f"writer should have died at {point}\n{result.stdout}{result.stderr}")

    def leftovers(self):
        """Rebuild scratch folders next to bundles/ (lock files are expected to stay)."""
        return sorted(p.name for p in self.out.parent.iterdir()
                      if p.name.startswith(".bundles.") and not p.name.endswith(".lock"))

    def expected_names(self, slugs):
        return {f"{s}.yaml" for s in slugs} | self.EXTRAS

    def good_run(self, unrelated=True):
        """A successful rebuild plus hand-added unrelated files; returns its snapshot (the set to preserve).

        Staging is then changed so the next rebuild would differ: alpha changes, beta goes, gamma appears.
        """
        self.stage({"alpha": "Alpha point.", "beta": "Beta point."})
        self.run_main("bundles")
        for rel, data in (self.UNRELATED if unrelated else {}).items():
            (self.out / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.out / rel).write_bytes(data)
        before = snapshot(self.out)
        self.assertEqual(set(before), self.expected_names(["alpha", "beta"]) | (set(self.UNRELATED) if unrelated else set()))
        self.stage({"alpha": "Alpha rewritten.", "gamma": "Gamma point."})
        return before

    def assert_kept(self, before):
        self.assertEqual(snapshot(self.out), before, "previous bundles were changed by a failed rebuild")
        self.assertEqual(self.leftovers(), [])

    def assert_new_set(self):
        after = snapshot(self.out)
        self.assertEqual(set(after), self.expected_names(["alpha", "gamma"]) | set(self.UNRELATED))
        self.assertEqual({rel: after[rel] for rel in self.UNRELATED}, self.UNRELATED)
        self.assertEqual(self.bundle_text("alpha"), "Alpha rewritten.")
        self.assertEqual(self.leftovers(), [])
        return after

    def bundle_text(self, slug):
        return "\n".join(p["text"] for p in brainlib.load_yaml(self.out / f"{slug}.yaml")["points"])

    # -- successful runs -------------------------------------------------------------------------------------

    def test_first_run_writes_the_complete_set(self):
        self.stage({"alpha": "Alpha point.", "beta": "Beta point."})
        result = self.run_tool("bundles")
        self.assertIn("wrote 2 bundles", result.stdout)
        self.assertEqual(set(snapshot(self.out)), self.expected_names(["alpha", "beta"]))
        self.assertEqual(self.bundle_text("alpha"), "Alpha point.")
        self.assertTrue(self.out.is_dir() and not self.out.is_symlink())
        self.assertEqual(self.leftovers(), [])

    def test_existing_folder_keeps_unrelated_files_in_both_modes(self):
        for mode in MODES:
            with self.subTest(mode=mode), mode_patch(mode):
                self.reset()
                # A folder left by the old tools: yaml next to hand-made files, no lock or scratch siblings.
                for rel, data in {**self.UNRELATED, "stale-slug.yaml": b"old: 1\n"}.items():
                    (self.out / rel).parent.mkdir(parents=True, exist_ok=True)
                    (self.out / rel).write_bytes(data)
                self.stage({"alpha": "Alpha rewritten.", "gamma": "Gamma point."})
                self.run_main("bundles")
                self.assert_new_set()
                self.assertTrue(self.out.is_dir() and not self.out.is_symlink())

    def test_rerun_with_same_staging_is_byte_identical(self):
        self.stage({"alpha": "Alpha point.", "beta": "Beta point."})
        self.run_tool("bundles")
        first = snapshot(self.out)
        self.run_tool("bundles")
        self.assertEqual(snapshot(self.out), first)

    def test_survey_never_touches_bundles_or_waits(self):
        before = self.good_run()

        class Abandon(Exception):
            pass

        # A rebuild in progress (abandoned afterwards, so it publishes nothing) must not block a read-only survey.
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(Abandon):
            with brainlib.rebuild_dir(self.out):
                result = self.run_tool("survey")
                raise Abandon
        self.assertIn("gamma", result.stdout)
        self.assert_kept(before)

    # -- injected failures -----------------------------------------------------------------------------------

    def test_unwritable_bundle_keeps_previous_set(self):
        before = self.good_run()
        self.stage({"alpha": "Alpha rewritten.", "nested/slug": "A slug the bundle folder can't hold."})
        result = self.run_tool("bundles", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("kept the previous set", result.stderr)
        self.assert_kept(before)

    def test_corrupt_staging_keeps_previous_set(self):
        before = self.good_run()
        (self.brain / "ingest" / "staging" / "b02.yaml").write_text("concepts: [unclosed\n", encoding="utf-8")
        self.assertNotEqual(self.run_tool("bundles", check=False).returncode, 0)
        self.assert_kept(before)

    def test_disk_full_after_some_files_keeps_previous_set(self):
        before = self.good_run()
        real, written = pathlib.Path.write_bytes, []

        def flaky(path, *args, **kwargs):
            if len(written) == 2:
                raise OSError(errno.ENOSPC, "No space left on device")
            written.append(path)
            return real(path, *args, **kwargs)

        with patch.object(pathlib.Path, "write_bytes", flaky), self.assertRaises(OSError):
            self.run_main("bundles")
        self.assertEqual(len(written), 2, "the failure should land after part of the new set was written")
        self.assert_kept(before)

    def test_interrupt_mid_write_keeps_previous_set(self):
        before = self.good_run()
        real = pathlib.Path.write_bytes

        def interrupted(path, *args, **kwargs):
            if path.name == "gamma.yaml":
                raise KeyboardInterrupt
            return real(path, *args, **kwargs)

        with patch.object(pathlib.Path, "write_bytes", interrupted), self.assertRaises(KeyboardInterrupt):
            self.run_main("bundles")
        self.assert_kept(before)

    # -- failed publication ----------------------------------------------------------------------------------

    def test_failed_exchange_keeps_previous_set(self):
        before = self.good_run()
        busy = OSError(errno.EBUSY, "Device or resource busy")
        with patch.object(brainlib, "_exchange", side_effect=busy), self.assertRaises(OSError):
            self.run_main("bundles")
        self.assertIn("kept the previous set", self.stderr)
        self.assert_kept(before)
        self.assertEqual(read_snapshot(self.out), before)

    def test_failed_second_rename_rolls_back(self):
        before = self.good_run()
        real = pathlib.Path.rename

        def refuse_publish(path, target):
            if path.name.startswith(".bundles.new-"):
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(path, target)

        with mode_patch("two-rename"), patch.object(pathlib.Path, "rename", refuse_publish), \
                self.assertRaises(PermissionError):
            self.run_main("bundles")
        self.assert_kept(before)

    def test_previous_set_in_use_keeps_it(self):
        """Windows refuses to move a folder while a file in it is open."""
        before = self.good_run()
        real = pathlib.Path.rename

        def in_use(path, target):
            if path.name == "bundles":
                raise PermissionError(errno.EACCES, "The process cannot access the file because it is being used")
            return real(path, target)

        with mode_patch("two-rename"), patch.object(pathlib.Path, "rename", in_use), \
                self.assertRaises(PermissionError):
            self.run_main("bundles")
        self.assertIn("kept the previous set", self.stderr)
        self.assert_kept(before)

    def test_failed_rollback_still_serves_previous_set_to_readers(self):
        """Worst case of the fallback: the new set can't go in and the old one can't go back."""
        before = self.good_run()
        real = pathlib.Path.rename

        def stuck(path, target):
            if path.name.startswith((".bundles.new-", ".bundles.old-")):
                raise PermissionError(errno.EACCES, "Access is denied")
            return real(path, target)

        with mode_patch("two-rename"), patch.object(pathlib.Path, "rename", stuck), \
                self.assertRaises(PermissionError):
            self.run_main("bundles")
        self.assertIsNone(snapshot(self.out))
        self.assertEqual(read_snapshot(self.out), before, "readers must still get the last complete set")
        self.run_main("bundles")
        self.assertIn("restored bundles/", self.stderr)
        self.assert_new_set()

    # -- killed writer: inspect before any recovery, then recover --------------------------------------------

    def check_kill_points(self, mode):
        for point in kill_points(mode):
            with self.subTest(mode=mode, point=point):
                self.reset()
                before = self.good_run()
                self.kill_writer(mode, point)
                # Nothing has run since the kill: this is what users and readers see right now.
                on_disk, served = snapshot(self.out), read_snapshot(self.out)
                if mode == "two-rename" and point == "moved-aside":
                    self.assertIsNone(on_disk, "the one documented gap of the fallback")
                    self.assertEqual(served, before, "readers must get the previous set during the gap")
                else:
                    self.assertIsNotNone(on_disk, "bundles/ must never be missing with an atomic exchange")
                    self.assertEqual(served, on_disk)
                    self.assertTrue(self.out.is_dir() and not self.out.is_symlink())
                    if point not in COMMITTED:
                        self.assertEqual(on_disk, before)
                # Recovery: the next run cleans up and publishes; a committed kill already showed that set.
                self.run_tool("bundles")
                after = self.assert_new_set()
                if point in COMMITTED:
                    self.assertEqual(on_disk, after)
                else:
                    self.assertNotEqual(after, before)

    @needs_exchange
    def test_killed_at_each_step_with_exchange(self):
        self.check_kill_points("exchange")

    def test_killed_at_each_step_with_two_renames(self):
        self.check_kill_points("two-rename")

    def test_recovery_holds_even_if_the_next_run_fails(self):
        before = self.good_run()
        self.kill_writer("two-rename", "moved-aside")
        (self.brain / "ingest" / "staging" / "b02.yaml").write_text("concepts: [unclosed\n", encoding="utf-8")
        result = self.run_tool("bundles", check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restored bundles/", result.stderr)
        self.assert_kept(before)

    # -- overlapping writers ---------------------------------------------------------------------------------

    def test_overlapping_run_waits_then_builds_from_latest_staging(self):
        self.good_run(unrelated=False)
        inside, release = threading.Event(), threading.Event()

        def other_run():  # a rebuild already in progress, publishing a set of its own
            with brainlib.rebuild_dir(self.out) as fresh:
                (fresh / "from-other-run.yaml").write_text("run: other\n", encoding="utf-8")
                inside.set()
                release.wait(WAIT)

        holder = threading.Thread(target=other_run)
        holder.start()
        self.addCleanup(holder.join, WAIT)
        self.addCleanup(release.set)
        self.assertTrue(inside.wait(WAIT))
        proc = subprocess.Popen([sys.executable, "-X", "utf8", "-I", str(TOOLS / self.TOOL), "--brain", str(self.brain),
                                 "bundles"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(proc.kill)
        self.assertIn("waiting for another run", first_stderr_line(proc))
        self.assertIsNone(proc.poll())
        # Staging changes while the second run waits; it must build from this, not from what it saw at launch.
        self.stage({"alpha": "Alpha final.", "delta": "Delta point."})
        release.set()
        holder.join(WAIT)
        self.assertEqual(set(snapshot(self.out)), {"from-other-run.yaml"})  # the first run's set, whole
        out, err = proc.communicate(timeout=WAIT)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertEqual(set(snapshot(self.out)), self.expected_names(["alpha", "delta"]))
        self.assertEqual(self.bundle_text("alpha"), "Alpha final.")
        self.assertEqual(self.leftovers(), [])

    def test_simultaneous_runs_all_succeed_with_one_consistent_set(self):
        self.stage({"alpha": "Alpha point.", "beta": "Beta point."})
        self.run_tool("bundles")
        expected = snapshot(self.out)
        cmd = [sys.executable, "-X", "utf8", "-I", str(TOOLS / self.TOOL), "--brain", str(self.brain), "bundles"]
        procs = [subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
                 for _ in range(4)]
        for proc in procs:
            out, err = proc.communicate(timeout=WAIT * 2)
            self.assertEqual(proc.returncode, 0, out + err)
        self.assertEqual(snapshot(self.out), expected)
        self.assertEqual(self.leftovers(), [])


class TopicBundles(BundleRebuild, unittest.TestCase):
    TOOL, MODULE = "merge_topic.py", merge_topic
    EXTRAS = {f"_{k}.yaml" for k in ("conflicts", "examples", "speaker_doubts", "findings", "tropes", "equipment")}

    def make_brain(self):
        brainlib.write_text(self.brain / "brain.md", "---\nkind: topic\nexperts: [Ada]\n---\n# Topic\n")
        brainlib.write_text(self.root / "library/acme/raw/one.md", "---\npublisher: acme\nsource_id: one\n---\nText.\n")

    def stage(self, concepts, batch="b01"):
        rows = [dict(slug=slug, type="rule" if slug == "alpha" else "topic", name=slug.title(), evidence="direct",
                     points=[dict(text=text, speaker="Ada", cite=dict(raw="library/acme/raw/one", at="1:00"))])
                for slug, text in concepts.items()]
        brainlib.write_text(self.brain / "ingest/staging" / f"{batch}.yaml",
                            yaml.safe_dump(dict(batch=batch, concepts=rows, conflicts=[dict(text="A vs B")])))


class PersonaBundles(BundleRebuild, unittest.TestCase):
    TOOL, MODULE = "merge_staging.py", merge_staging
    EXTRAS = {"_voice.yaml", "_conflicts.yaml"}

    def make_brain(self):
        brainlib.write_text(self.brain / "brain.md", "---\nkind: course\n---\n# Course\n")
        brainlib.write_text(self.brain / "raw/main/m01/l01.md", "---\npublished: 2025-01-02\n---\nText.\n")
        brainlib.write_text(self.brain / "ingest/batches.yaml",
                            yaml.safe_dump({"b01": {"items": [{"raw": "raw/main/m01/l01.md", "id": "L1"}]}}))

    def stage(self, concepts, batch="b01"):
        rows = [dict(slug=slug, type="rule" if slug == "alpha" else "topic", name=slug.title(),
                     points=[dict(text=text, cite=dict(raw="raw/main/m01/l01.md", at="0:10"))])
                for slug, text in concepts.items()]
        brainlib.write_text(self.brain / "ingest/staging" / f"{batch}.yaml", yaml.safe_dump(dict(
            lessons=[dict(id="L1", presenter="Ada")], concepts=rows,
            voice=[dict(text="Hello.", cite=dict(raw="raw/main/m01/l01.md", at="0:00"))])))


class ExampleBrain(unittest.TestCase):
    """The git-tracked example brain: its existing bundles/ folder is rebuilt in place, as a real folder."""

    def build(self, workspace, mode):
        code = child_prelude(mode) + textwrap.dedent(f"""
            import merge_topic
            sys.argv = ["merge_topic.py", "--brain", {str(workspace / "plain-writing")!r}, "bundles"]
            merge_topic.main()
        """)
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-c", code], capture_output=True,
                                text=True, encoding="utf-8", timeout=WAIT * 2)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return workspace / "plain-writing" / "ingest" / "bundles"

    def test_rebuild_in_place_matches_a_fresh_build(self):
        with tempfile.TemporaryDirectory(prefix="bundle-example-") as temp:
            fresh_ws = pathlib.Path(temp, "fresh")
            shutil.copytree(REPO / "examples" / "workspace", fresh_ws)
            shutil.rmtree(fresh_ws / "plain-writing" / "ingest" / "bundles")
            expected = snapshot(self.build(fresh_ws, "two-rename"))
            for mode in MODES if EXCHANGE else MODES[1:]:
                with self.subTest(mode=mode):
                    workspace = pathlib.Path(temp, mode)
                    shutil.copytree(REPO / "examples" / "workspace", workspace)
                    tracked = snapshot(workspace / "plain-writing" / "ingest" / "bundles")
                    bundles = self.build(workspace, mode)
                    self.assertEqual(snapshot(bundles), {**expected, ".gitkeep": tracked[".gitkeep"]})
                    self.assertEqual(set(snapshot(bundles)), set(tracked))
                    self.assertTrue(bundles.is_dir() and not bundles.is_symlink())


class Readers(unittest.TestCase):
    """Readers get one complete rebuild per read, while rebuilds keep publishing around them."""
    FILES, REBUILDS = 20, 40

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bundle-readers-")
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()

    def check_reader_during_rebuilds(self, mode):
        target = self.root / "ingest" / "bundles"
        with contextlib.redirect_stderr(io.StringIO()), brainlib.rebuild_dir(target) as fresh:
            for i in range(self.FILES):
                (fresh / f"b{i:02}.yaml").write_text("gen: -1\n", encoding="utf-8")
            (fresh / ".gitkeep").write_text("", encoding="utf-8")
        writer = subprocess.Popen([sys.executable, "-X", "utf8", "-I", "-c", child_prelude(mode) + textwrap.dedent(f"""
            target = pathlib.Path({str(target)!r})
            for gen in range({self.REBUILDS}):
                with brainlib.rebuild_dir(target) as fresh:
                    for i in range({self.FILES}):
                        (fresh / f"b{{i:02}}.yaml").write_text(f"gen: {{gen}}\\n", encoding="utf-8")
        """)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(writer.kill)
        seen, reads = [], 0
        while writer.poll() is None:
            with brainlib.reading_dir(target) as live:
                files = sorted(live.glob("*.yaml"))
                gens = set()
                for f in files:
                    gens.add(f.read_text(encoding="utf-8"))
                    time.sleep(0.0005)  # widen the read so rebuilds land in the middle of it
                keep = (live / ".gitkeep").exists()
            reads += 1
            self.assertEqual(len(files), self.FILES, f"read {reads} got an incomplete set")
            self.assertEqual(len(gens), 1, f"read {reads} mixed rebuilds: {sorted(gens)}")
            self.assertTrue(keep)
            seen.append(int(yaml.safe_load(gens.pop())["gen"]))
        out, err = writer.communicate(timeout=WAIT)
        self.assertEqual(writer.returncode, 0, out + err)
        self.assertEqual(seen, sorted(seen), "a reader went back to an older rebuild")
        self.assertGreaterEqual(len(set(seen)), 3, "reads didn't overlap the rebuilds; the test proved nothing")

    @needs_exchange
    def test_reader_gets_one_complete_rebuild_with_exchange(self):
        self.check_reader_during_rebuilds("exchange")

    def test_reader_gets_one_complete_rebuild_with_two_renames(self):
        self.check_reader_during_rebuilds("two-rename")

    @unittest.skipIf(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX permissions")
    def test_read_only_brain_is_readable_without_a_lock(self):
        target = self.root / "ingest" / "bundles"
        with contextlib.redirect_stderr(io.StringIO()), brainlib.rebuild_dir(target) as fresh:
            (fresh / "b0.yaml").write_text("gen: 0\n", encoding="utf-8")
        for lock in target.parent.glob("*.lock"):
            lock.unlink()
        target.parent.chmod(0o555)
        self.addCleanup(target.parent.chmod, 0o755)
        self.assertEqual(read_snapshot(target), {"b0.yaml": b"gen: 0\n"})


class RuleStatusReader(unittest.TestCase):
    """rule_status.py reads every bundle from one merge_topic.py rebuild, never two."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bundle-rule-status-")
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()
        self.brain = self.root / "topic"
        self.out = self.brain / "ingest" / "bundles"
        brainlib.write_text(self.brain / "brain.md", "---\nkind: topic\n---\n# Topic\n")
        for slug in ("rule-one", "rule-two"):
            brainlib.write_text(self.brain / "wiki/rules" / f"{slug}.md", "---\ntype: rule\nstatus: bench\n---\n# Rule\n")
        for item in ("a", "b", "c"):
            brainlib.write_text(self.root / f"library/acme/raw/{item}.md", f"---\npublisher: acme\nsource_id: {item}\n---\nX.\n")

    def stage(self, version):
        """Version "active": each rule backed by 3 items; "bench": by 1. A mixed read shows as one of each."""
        items = ("a", "b", "c") if version == "active" else ("a",)
        concepts = [dict(slug=slug, type="rule", points=[dict(text="X.", speaker="Visitor",
                                                              cite=dict(raw=f"library/acme/raw/{i}", at="1:00"))
                                                         for i in items])
                    for slug in ("rule-one", "rule-two")]
        brainlib.write_text(self.brain / "ingest/staging/b01.yaml", yaml.safe_dump(dict(concepts=concepts)))

    def tool(self, name, *args, mode="exchange"):
        code = child_prelude(mode) + textwrap.dedent(f"""
            import {name}
            sys.argv = [{name + ".py"!r}, "--brain", {str(self.brain)!r}, *{list(args)!r}]
            {name}.main()
        """)
        return subprocess.Popen([sys.executable, "-X", "utf8", "-I", "-c", code], stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, encoding="utf-8")

    def statuses(self, stdout):
        return ast.literal_eval(stdout.strip().splitlines()[-1])

    def audit(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rule_status.audit(self.brain, write=False)
        return self.statuses(out.getvalue())

    def merge(self, version, mode="exchange"):
        self.stage(version)
        proc = self.tool("merge_topic", "bundles", mode=mode)
        out, err = proc.communicate(timeout=WAIT)
        self.assertEqual(proc.returncode, 0, out + err)

    def test_rebuild_finishing_mid_read_waits_for_the_reader(self):
        self.merge("active")
        self.stage("bench")
        real, writer = brainlib.load_yaml, []

        def read_then_rebuild(path, *args, **kwargs):
            data = real(path, *args, **kwargs)
            if path.parent.name == "bundles" and not writer:
                # After the first bundle is read, a complete rebuild tries to publish before the second one is.
                writer.append(self.tool("merge_topic", "bundles"))
                line = first_stderr_line(writer[0])
                self.assertIn("waiting for readers of bundles/", line, "the rebuild published mid-read")
            return data

        with patch.object(brainlib, "load_yaml", read_then_rebuild):
            counts = self.audit()
        self.assertEqual(counts, {"active": 2}, "one read combined two rebuilds")
        out, err = writer[0].communicate(timeout=WAIT)
        self.assertEqual(writer[0].returncode, 0, out + err)
        self.assertEqual(self.audit(), {"bench": 2})

    def test_rule_status_during_repeated_rebuilds(self):
        self.merge("active")
        for mode in MODES if EXCHANGE else MODES[1:]:
            with self.subTest(mode=mode):
                done, failures = threading.Event(), []

                def rebuild_repeatedly():
                    try:
                        for n in range(8):
                            self.merge("bench" if n % 2 == 0 else "active", mode)
                    except BaseException as e:  # surfaced below
                        failures.append(e)
                    finally:
                        done.set()

                writer = threading.Thread(target=rebuild_repeatedly)
                writer.start()
                seen = []
                while not done.is_set():
                    proc = self.tool("rule_status")
                    out, err = proc.communicate(timeout=WAIT)
                    self.assertEqual(proc.returncode, 0, out + err)
                    seen.append(self.statuses(out))
                writer.join(WAIT)
                self.assertEqual(failures, [])
                self.assertGreaterEqual(len(seen), 3)
                for counts in seen:
                    self.assertIn(counts, ({"active": 2}, {"bench": 2}), "rule_status combined two rebuilds")

    def test_rule_status_right_after_a_killed_two_rename_swap(self):
        self.merge("active")
        self.stage("bench")
        code = child_prelude("two-rename") + textwrap.dedent(f"""
            import merge_topic
            brainlib._step = lambda name: os._exit(9) if name == "moved-aside" else None
            sys.argv = ["merge_topic.py", "--brain", {str(self.brain)!r}, "bundles"]
            merge_topic.main()
        """)
        result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-c", code], capture_output=True, text=True,
                                encoding="utf-8", timeout=WAIT)
        self.assertEqual(result.returncode, 9, result.stdout + result.stderr)
        self.assertFalse(self.out.exists())
        # No recovery run yet: statuses still come from the last complete rebuild, not page-only fallbacks.
        proc = self.tool("rule_status")
        out, err = proc.communicate(timeout=WAIT)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertEqual(self.statuses(out), {"active": 2})


class RebuildDir(unittest.TestCase):
    """brainlib.rebuild_dir / recover_dir directly: step order, locking and recovery edge cases."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="rebuild-dir-")
        self.addCleanup(temp.cleanup)
        self.target = pathlib.Path(temp.name).resolve() / "bundles"

    def publish(self, tag, count=3):
        with brainlib.rebuild_dir(self.target) as fresh, contextlib.redirect_stderr(io.StringIO()):
            for i in range(count):
                (fresh / f"b{i}.yaml").write_text(f"run: {tag}\n", encoding="utf-8", newline="\n")

    def runs_in_target(self):
        return {p.read_text(encoding="utf-8") for p in self.target.glob("*.yaml")}

    def siblings(self):
        return sorted(p.name for p in self.target.parent.iterdir() if not p.name.endswith(".lock"))

    def test_kill_tests_cover_every_publication_step(self):
        self.publish("first")
        for mode in MODES if EXCHANGE else MODES[1:]:
            with self.subTest(mode=mode), mode_patch(mode):
                steps = []
                with patch.object(brainlib, "_step", steps.append):
                    self.publish(mode)
                self.assertEqual(steps, [s for s in kill_points(mode) if s in brainlib.PUBLISH_STEPS])
        self.assertTrue(set(brainlib.PUBLISH_STEPS) <= set(kill_points("two-rename")))

    def test_exchange_is_used_wherever_the_os_supports_it(self):
        self.assertEqual(swap_probe(brainlib._exchange), EXCHANGE)

    def test_concurrent_rebuilds_run_one_at_a_time_and_never_mix(self):
        active, peak, errors, lock = [0], [0], [], threading.Lock()

        def run(tag):
            try:
                with brainlib.rebuild_dir(self.target) as fresh, contextlib.redirect_stderr(io.StringIO()):
                    with lock:
                        active[0] += 1
                        peak[0] = max(peak[0], active[0])
                    for i in range(5):
                        (fresh / f"b{i}.yaml").write_text(f"run: {tag}\n", encoding="utf-8")
                        time.sleep(0.005)
                    with lock:
                        active[0] -= 1
            except BaseException as e:  # surfaced below
                errors.append(e)

        threads = [threading.Thread(target=run, args=(n,)) for n in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(WAIT)
        self.assertEqual(errors, [])
        self.assertEqual(peak[0], 1, "two rebuilds of the same folder overlapped")
        self.assertEqual(len(self.runs_in_target()), 1, "bundles/ mixes files from different runs")
        self.assertEqual(len(list(self.target.glob("*.yaml"))), 5)
        self.assertEqual(self.siblings(), ["bundles"])

    def test_overlapping_writer_gives_up_after_timeout_without_changes(self):
        self.publish("first")
        inside, release = threading.Event(), threading.Event()

        def holder():
            with brainlib.rebuild_dir(self.target):
                inside.set()
                release.wait(WAIT)

        t = threading.Thread(target=holder)
        t.start()
        self.addCleanup(t.join, WAIT)
        self.addCleanup(release.set)
        self.assertTrue(inside.wait(WAIT))
        body_ran = False
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stop:
            with brainlib.rebuild_dir(self.target, timeout=0.2):
                body_ran = True
        self.assertFalse(body_ran)
        self.assertIn("waiting for another run", err.getvalue())
        self.assertIn("still waiting", str(stop.exception))
        self.assertEqual(self.runs_in_target(), {"run: first\n"})

    def test_long_reader_makes_writer_give_up_without_changes(self):
        self.publish("first")
        with brainlib.reading_dir(self.target):
            result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-c", child_prelude("exchange") + textwrap.dedent(f"""
                target = pathlib.Path({str(self.target)!r})
                with brainlib.rebuild_dir(target, timeout=0.3) as fresh:
                    (fresh / "b0.yaml").write_text("run: second\\n", encoding="utf-8")
            """)], capture_output=True, text=True, encoding="utf-8", timeout=WAIT)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("waiting for readers of bundles/", result.stderr)
            self.assertEqual(self.runs_in_target(), {"run: first\n"})
        self.assertEqual(self.siblings(), ["bundles"])

    def test_recover_restores_newest_previous_set_when_target_is_missing(self):
        for name, tag in ((".bundles.old-00000000000000000001-1", "older"),
                          (".bundles.old-00000000000000000002-1", "newer")):
            (self.target.parent / name).mkdir(parents=True)
            (self.target.parent / name / "b0.yaml").write_text(f"run: {tag}\n", encoding="utf-8", newline="\n")
        (self.target.parent / ".bundles.new-00000000000000000003-1").mkdir()
        self.assertEqual(read_snapshot(self.target), {"b0.yaml": b"run: newer\n"})  # served before recovery
        notes = brainlib.recover_dir(self.target)
        self.assertEqual(self.runs_in_target(), {"run: newer\n"})
        self.assertEqual(self.siblings(), ["bundles"])
        self.assertEqual(len(notes), 3)

    def test_recover_never_replaces_a_live_set(self):
        self.publish("live")
        stale = self.target.parent / ".bundles.old-00000000000000000001-1"
        stale.mkdir()
        (stale / "b0.yaml").write_text("run: stale\n", encoding="utf-8", newline="\n")
        self.assertEqual(read_snapshot(self.target)["b0.yaml"], b"run: live\n")
        brainlib.recover_dir(self.target)
        self.assertEqual(self.runs_in_target(), {"run: live\n"})
        self.assertFalse(stale.exists())

    def test_recover_with_nothing_to_do(self):
        self.assertEqual(brainlib.recover_dir(self.target), [])
        self.publish("live")
        self.assertEqual(brainlib.recover_dir(self.target), [])

    def test_reading_before_anything_was_built(self):
        target = self.target.parent / "ingest" / "bundles"
        self.assertIsNone(read_snapshot(target))
        self.assertFalse(target.parent.exists(), "a reader must not create folders")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_rebuild_keeps_folder_permissions(self):
        for mode in MODES if EXCHANGE else MODES[1:]:
            with self.subTest(mode=mode), mode_patch(mode):
                self.publish("first")
                self.target.chmod(0o750)
                self.publish("second")
                self.assertEqual(self.target.stat().st_mode & 0o777, 0o750)


if __name__ == "__main__":
    unittest.main()
