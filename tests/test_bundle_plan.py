"""Preview and apply for bundle rebuilds (merge_topic.py / merge_staging.py `preview`, `apply --plan ID`).

- preview lists the bundle files a rebuild would add, change and remove, writes nothing to ingest/bundles/, and
  saves a plan whose id must be passed to apply.
- apply writes exactly what the preview promised: every file's bytes match the plan, removed files are gone,
  unchanged and kept files are untouched, and the result equals a direct `bundles` run.
- apply stops, changing nothing, if staging, ingest/slug-map.yaml or ingest/bundles/ changed since the preview, if
  any other input changed what the rebuild would write, or if the id isn't the saved plan's.

- apply reports success only once bundles/ holds exactly the reviewed files, then keeps the plan marked applied.
  A failed publication keeps the plan as it was. After an interruption at any point, running apply again either
  finishes the job or recognizes that the reviewed files are already live; it never re-applies or guesses.

Run with: python -X utf8 -m unittest tests/test_bundle_plan.py
"""
import contextlib
import hashlib
import io
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from unittest.mock import patch

import yaml

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import brainlib
import bundle_plan
import merge_staging
import merge_topic

WAIT = 120


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def snapshot(folder: pathlib.Path) -> dict:
    """Every file under folder (hidden ones included) -> bytes."""
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


class PlanChecks:
    """Scenarios shared by both merge tools; subclasses supply the brain fixture."""
    TOOL = MODULE = EXTRAS = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bundle-plan-")
        self.addCleanup(temp.cleanup)
        self.root = pathlib.Path(temp.name).resolve()
        self.brain = self.root / "brain"
        self.out = self.brain / "ingest" / "bundles"
        self.plan_file = self.brain / "ingest" / "bundles-plan.yaml"
        self.make_brain()

    # -- fixture helpers -------------------------------------------------------------------------------------

    def make_brain(self):
        raise NotImplementedError

    def stage(self, concepts: dict, batch="b01"):
        """Write one staging batch: {slug: point text}."""
        raise NotImplementedError

    def change_other_input(self):
        """Change an input that is neither staging, the slug map nor bundles/, so the rebuild's output changes."""
        raise NotImplementedError

    def run_tool(self, *args, brain=None):
        return subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / self.TOOL), "--brain",
                               str(brain or self.brain), *args], capture_output=True, text=True, encoding="utf-8",
                              timeout=WAIT)

    def ok(self, *args, brain=None):
        result = self.run_tool(*args, brain=brain)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def refused(self, *args):
        result = self.run_tool(*args)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result.stderr

    def tree(self):
        return snapshot(self.root)

    def good_bundles(self):
        """Bundles alpha, beta (from b01) and delta (from b02), plus a hand-made file kept across rebuilds."""
        self.stage({"alpha": "Alpha point.", "beta": "Beta point."}, batch="b01")
        self.stage({"delta": "Delta point."}, batch="b02")
        self.ok("bundles")
        (self.out / "notes.txt").write_text("by hand\n", encoding="utf-8")

    def next_wave(self):
        """Staging for the next rebuild: alpha changes, beta goes, gamma is new, delta stays."""
        self.stage({"alpha": "Alpha rewritten.", "gamma": "Gamma point."}, batch="b01")

    def preview(self, *extra):
        result = self.ok("preview", *extra)
        plan = re.search(r"apply --plan ([0-9a-f]{12})", result.stdout)
        self.assertIsNotNone(plan, result.stdout)
        return plan[1], result.stdout

    def section(self, stdout, name):
        """File names listed under one preview heading (added/changed/removed)."""
        block = re.search(rf"^  {name} \(\d+\)\n((?:    .*\n)*)", stdout, re.M)
        return [line.split()[0] for line in block[1].splitlines()] if block else []

    def assert_matches_plan(self, plan, before):
        """The live bundles are exactly what the plan promised, and nothing else in bundles/ moved."""
        live = snapshot(self.out)
        changes = plan["changes"]
        self.assertEqual({n for n in live if n not in ("notes.txt",)}, set(plan["outputs"]))
        for name, digest in plan["outputs"].items():
            self.assertEqual(sha(live[name]), digest, name)
        for name in changes["added"]:
            self.assertNotIn(name, before)
        for name in changes["removed"]:
            self.assertNotIn(name, live)
        for name in changes["changed"]:
            self.assertNotEqual(live[name], before[name], name)
        for name in changes["unchanged"]:
            self.assertEqual(live[name], before[name], name)
        self.assertEqual(live["notes.txt"], before["notes.txt"])

    # -- preview ---------------------------------------------------------------------------------------------

    def test_preview_lists_changes_and_writes_nothing(self):
        self.good_bundles()
        self.next_wave()
        before = snapshot(self.out)
        plan_id, stdout = self.preview()
        self.assertEqual(snapshot(self.out), before, "preview wrote to bundles/")
        self.assertEqual(self.section(stdout, "added"), ["gamma.yaml"])
        self.assertIn("alpha.yaml", self.section(stdout, "changed"))
        self.assertEqual(self.section(stdout, "removed"), ["beta.yaml"])
        self.assertRegex(stdout, r"alpha\.yaml +points: 1 edited \(text changed\)")
        self.assertIn("kept as is, not bundles (1): notes.txt", stdout)
        self.assertIn("Nothing was written to ingest/bundles/", stdout)
        plan = brainlib.load_yaml(self.plan_file)
        self.assertEqual(plan["plan"], plan_id)
        self.assertEqual(plan["changes"]["added"], ["gamma.yaml"])
        self.assertEqual(plan["changes"]["removed"], ["beta.yaml"])
        self.assertIn("delta.yaml", plan["changes"]["unchanged"])

    def test_preview_diff_shows_each_change(self):
        self.good_bundles()
        self.next_wave()
        _, stdout = self.preview("--diff")
        self.assertIn("--- a/bundles/alpha.yaml\n+++ b/bundles/alpha.yaml\n", stdout)
        self.assertRegex(stdout, r"\n-.*Alpha point\.\n")
        self.assertRegex(stdout, r"\n\+.*Alpha rewritten\.\n")
        self.assertIn("--- /dev/null\n+++ b/bundles/gamma.yaml\n", stdout)
        self.assertIn("--- a/bundles/beta.yaml\n+++ /dev/null\n", stdout)

    def test_same_inputs_give_the_same_plan_id(self):
        self.good_bundles()
        self.next_wave()
        self.assertEqual(self.preview()[0], self.preview()[0])

    def test_up_to_date_preview_saves_no_plan(self):
        self.good_bundles()
        result = self.ok("preview")
        self.assertIn("already up to date", result.stdout)
        self.assertFalse(self.plan_file.exists())
        self.assertIn("no saved plan", self.refused("apply", "--plan", "0" * 12))

    def test_preview_refuses_bad_slugs_and_drops_any_older_plan(self):
        self.good_bundles()
        self.next_wave()
        self.preview()
        for bad in ({"Rule-A": "x", "rule-a": "y"}, {"../escaped": "x"}):
            with self.subTest(bad=bad):
                self.stage({"alpha": "Alpha rewritten.", **bad}, batch="b03")
                self.assertIn("No plan was saved; ingest/bundles/ is unchanged.", self.refused("preview"))
                self.assertFalse(self.plan_file.exists())
        self.assertFalse((self.brain / "escaped.yaml").exists() or (self.brain / "ingest" / "escaped.yaml").exists())

    # -- apply -----------------------------------------------------------------------------------------------

    def test_apply_writes_exactly_what_the_preview_promised(self):
        self.good_bundles()
        self.next_wave()
        direct = self.root.parent / (self.root.name + "-direct")
        shutil.copytree(self.root, direct)
        self.addCleanup(shutil.rmtree, direct, True)
        before = snapshot(self.out)
        plan_id, _ = self.preview()
        plan = brainlib.load_yaml(self.plan_file)
        result = self.ok("apply", "--plan", plan_id)
        self.assertIn(f"applied plan {plan_id}: 1 added, ", result.stdout)
        self.assertIn("1 removed", result.stdout)
        self.assert_matches_plan(plan, before)
        self.assertIn("applied", brainlib.load_yaml(self.plan_file), "the plan stays, marked applied")
        # Applying it again writes nothing: it reports that bundles/ already holds the reviewed files.
        tree = self.tree()
        again = self.ok("apply", "--plan", plan_id)
        self.assertIn(f"plan {plan_id} was already applied at", again.stdout)
        self.assertEqual(self.tree(), tree)
        # The same as rebuilding directly from the same inputs.
        self.ok("bundles", brain=direct / "brain")
        self.assertEqual(snapshot(self.out), snapshot(direct / "brain" / "ingest" / "bundles"))

    def test_apply_stops_when_named_inputs_changed_since_preview(self):
        def edit_staging():
            self.stage({"alpha": "Alpha edited after review.", "gamma": "Gamma point."}, batch="b01")

        def add_staging():
            self.stage({"epsilon": "New after review."}, batch="b09")

        def remove_staging():
            (self.brain / "ingest" / "staging" / "b02.yaml").unlink()

        def add_slug_map():
            brainlib.write_text(self.brain / "ingest" / "slug-map.yaml", "delta: alpha\n")

        def edit_bundle():
            (self.out / "delta.yaml").write_bytes((self.out / "delta.yaml").read_bytes() + b"# hand edit\n")

        def add_bundle():
            (self.out / "extra.yaml").write_text("slug: extra\n", encoding="utf-8")

        def remove_bundle():
            (self.out / "delta.yaml").unlink()

        def edit_kept_file():
            (self.out / "notes.txt").write_text("edited by hand\n", encoding="utf-8")

        cases = {edit_staging: "ingest/staging/b01.yaml was edited", add_staging: "ingest/staging/b09.yaml was added",
                 remove_staging: "ingest/staging/b02.yaml was removed", add_slug_map: "ingest/slug-map.yaml was added",
                 edit_bundle: "ingest/bundles/delta.yaml was edited", add_bundle: "ingest/bundles/extra.yaml was added",
                 remove_bundle: "ingest/bundles/delta.yaml was removed",
                 edit_kept_file: "ingest/bundles/notes.txt was edited"}
        for change, expected in cases.items():
            with self.subTest(change=change.__name__):
                for child in self.root.iterdir():
                    shutil.rmtree(child)
                self.make_brain()
                self.good_bundles()
                self.next_wave()
                plan_id, _ = self.preview()
                change()
                before = self.tree()
                message = self.refused("apply", "--plan", plan_id)
                self.assertIn(f"plan {plan_id} is out of date; ingest/bundles/ is unchanged", message)
                self.assertIn(f"  {expected}", message)
                self.assertIn(f"--brain {self.brain} preview", message)
                self.assertEqual(self.tree(), before, "a refused apply changed files")

    def test_slug_map_edit_and_removal_are_caught(self):
        brainlib.write_text(self.brain / "ingest" / "slug-map.yaml", "old-alpha: alpha\n")
        self.good_bundles()
        self.next_wave()
        for edit, expected in (("old-alpha: gamma\n", "edited"), (None, "removed")):
            with self.subTest(expected=expected):
                brainlib.write_text(self.brain / "ingest" / "slug-map.yaml", "old-alpha: alpha\n")
                plan_id, _ = self.preview()
                if edit is None:
                    (self.brain / "ingest" / "slug-map.yaml").unlink()
                else:
                    brainlib.write_text(self.brain / "ingest" / "slug-map.yaml", edit)
                before = self.tree()
                self.assertIn(f"  ingest/slug-map.yaml was {expected}", self.refused("apply", "--plan", plan_id))
                self.assertEqual(self.tree(), before)

    def test_apply_stops_when_any_other_input_changed_the_output(self):
        self.good_bundles()
        self.next_wave()
        plan_id, _ = self.preview()
        self.change_other_input()
        before = self.tree()
        message = self.refused("apply", "--plan", plan_id)
        self.assertIn(f"plan {plan_id} no longer matches what the rebuild would write", message)
        self.assertIn("Preview again", message)
        self.assertEqual(self.tree(), before)

    def test_apply_needs_the_reviewed_plan_id(self):
        self.good_bundles()
        self.next_wave()
        plan_id, _ = self.preview()
        before = self.tree()
        message = self.refused("apply", "--plan", "abcdefabcdef")
        self.assertIn(f"the saved plan is {plan_id}", message)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.run_tool("apply").returncode, 2)  # --plan is required
        self.assertEqual(self.run_tool("bundles", "--plan", plan_id).returncode, 2)
        self.assertEqual(self.run_tool("apply", "--plan", plan_id, "--diff").returncode, 2)
        self.assertEqual(self.tree(), before)

    def test_newer_preview_replaces_the_saved_plan(self):
        self.good_bundles()
        self.next_wave()
        first, _ = self.preview()
        self.stage({"alpha": "Alpha rewritten again."}, batch="b01")
        second, _ = self.preview()
        self.assertNotEqual(first, second)
        self.assertIn(f"the saved plan is {second}", self.refused("apply", "--plan", first))
        self.ok("apply", "--plan", second)

    def test_identical_direct_rebuild_after_preview_is_recognized(self):
        """`bundles` from unchanged inputs publishes exactly the reviewed files: apply writes nothing, says so."""
        self.good_bundles()
        self.next_wave()
        plan_id, _ = self.preview()
        plan = brainlib.load_yaml(self.plan_file)
        self.ok("bundles")
        tree = {k: v for k, v in self.tree().items() if not k.endswith("bundles-plan.yaml")}
        result = self.ok("apply", "--plan", plan_id)
        self.assertIn(f"plan {plan_id} is already live", result.stdout)
        self.assertIn("Nothing was written.", result.stdout)
        self.assertEqual({k: v for k, v in self.tree().items() if not k.endswith("bundles-plan.yaml")}, tree)
        self.assertEqual(bundle_plan.folder_digests(self.out), plan["result"])

    def test_different_direct_rebuild_after_preview_makes_the_plan_stale(self):
        self.good_bundles()
        self.next_wave()
        plan_id, _ = self.preview()
        self.stage({"alpha": "Alpha edited after review.", "gamma": "Gamma point."}, batch="b01")
        self.ok("bundles")
        tree = self.tree()
        message = self.refused("apply", "--plan", plan_id)
        self.assertIn(f"plan {plan_id} is out of date", message)
        self.assertIn("  ingest/staging/b01.yaml was edited", message)
        self.assertIn("  ingest/bundles/alpha.yaml was edited", message)
        self.assertEqual(self.tree(), tree)

    def test_failed_apply_keeps_bundles_and_plan_then_succeeds(self):
        self.good_bundles()
        self.next_wave()
        plan_id, _ = self.preview()
        plan = brainlib.load_yaml(self.plan_file)
        saved = self.plan_file.read_bytes()
        before = snapshot(self.out)
        real, written = pathlib.Path.write_bytes, []

        def disk_full(path, data):
            if len(written) == 1:
                raise OSError(28, "No space left on device")
            written.append(path)
            return real(path, data)

        with patch.object(sys, "argv", [self.TOOL, "--brain", str(self.brain), "apply", "--plan", plan_id]), \
                patch.object(pathlib.Path, "write_bytes", disk_full), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(OSError):
            self.MODULE.main()
        self.assertEqual(snapshot(self.out), before)
        self.assertEqual(self.plan_file.read_bytes(), saved, "a failed apply must keep the plan, unmarked, for a retry")
        self.ok("apply", "--plan", plan_id)
        self.assert_matches_plan(plan, before)

    def test_inputs_changing_during_preview_save_no_plan(self):
        self.good_bundles()
        self.next_wave()
        real = self.MODULE.render

        def render_while_someone_edits(brain):
            rendered = real(brain)
            self.stage({"alpha": "Edited mid-preview."}, batch="b01")
            return rendered

        with patch.object(sys, "argv", [self.TOOL, "--brain", str(self.brain), "preview"]), \
                patch.object(self.MODULE, "TOOL", self.MODULE.TOOL._replace(render=render_while_someone_edits)), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as stop:
            self.MODULE.main()
        self.assertIn("inputs changed while previewing; no plan was saved", str(stop.exception))
        self.assertIn("ingest/staging/b01.yaml was edited", str(stop.exception))
        self.assertFalse(self.plan_file.exists())

    def test_preview_waits_for_a_running_rebuild_and_compares_with_its_result(self):
        self.good_bundles()
        self.next_wave()
        inside, release = threading.Event(), threading.Event()

        def other_rebuild():  # publishes its own set while the preview waits
            with contextlib.redirect_stderr(io.StringIO()), brainlib.rebuild_dir(self.out) as fresh:
                (fresh / "from-other-run.yaml").write_text("run: other\n", encoding="utf-8")
                inside.set()
                release.wait(WAIT)

        holder = threading.Thread(target=other_rebuild)
        holder.start()
        self.addCleanup(holder.join, WAIT)
        self.addCleanup(release.set)
        self.assertTrue(inside.wait(WAIT))
        proc = subprocess.Popen([sys.executable, "-X", "utf8", "-I", str(TOOLS / self.TOOL), "--brain", str(self.brain),
                                 "preview"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(proc.kill)
        line = []
        reader = threading.Thread(target=lambda: line.append(proc.stderr.readline()), daemon=True)
        reader.start()
        reader.join(WAIT)
        self.assertIn("waiting for another run", line[0] if line else "")
        release.set()
        holder.join(WAIT)
        stdout, stderr = proc.communicate(timeout=WAIT)
        self.assertEqual(proc.returncode, 0, stdout + stderr)
        self.assertEqual(self.section(stdout, "removed"), ["from-other-run.yaml"])  # compared with the new set


    # -- publication, interruptions and retries --------------------------------------------------------------

    def reset(self):
        for child in self.root.iterdir():
            shutil.rmtree(child)
        self.make_brain()

    def reviewed(self):
        """A brain with pending changes and a saved plan; returns (id, plan)."""
        self.good_bundles()
        self.next_wave()
        plan_id, _ = self.preview()
        return plan_id, brainlib.load_yaml(self.plan_file)

    def live(self):
        return bundle_plan.folder_digests(self.out) if self.out.is_dir() else None

    def child_apply(self, plan_id, hooks="", mode="exchange", after=""):
        """apply in a child process with `hooks` installed first (e.g. one that dies via os._exit at some point)."""
        code = textwrap.dedent(f"""
            import os, pathlib, subprocess, sys
            sys.path.insert(0, {str(TOOLS)!r})
            import brainlib, bundle_plan, {self.MODULE.__name__} as tool
            if {mode!r} == "two-rename":
                brainlib._exchange = lambda a, b: False
        """) + textwrap.dedent(hooks) + textwrap.dedent(f"""
            sys.argv = [{self.TOOL!r}, "--brain", {str(self.brain)!r}, "apply", "--plan", {plan_id!r}]
            try:
                tool.main()
            finally:
        """) + textwrap.indent(textwrap.dedent(after) or "pass\n", "    ")
        return subprocess.run([sys.executable, "-X", "utf8", "-I", "-c", code], capture_output=True, text=True,
                              encoding="utf-8", timeout=WAIT)

    KILL_HOOKS = textwrap.dedent("""
        if POINT in brainlib.PUBLISH_STEPS:
            brainlib._step = lambda name: os._exit(9) if name == POINT else None
        elif POINT == "mid-write":  # the second new file is never written
            write_bytes, done = pathlib.Path.write_bytes, []
            def write_then_die(path, data):
                if done:
                    os._exit(9)
                done.append(path)
                return write_bytes(path, data)
            pathlib.Path.write_bytes = write_then_die
        elif POINT == "before-record":  # published, not yet recorded as applied
            bundle_plan.record_applied = lambda *args: os._exit(9)
        elif POINT == "after-record":  # recorded, success not yet printed
            record = bundle_plan.record_applied
            def record_then_die(*args):
                record(*args)
                os._exit(9)
            bundle_plan.record_applied = record_then_die
    """)

    def test_killed_apply_at_each_step_then_retry(self):
        for mode in ("exchange", "two-rename"):
            steps = [s for s in brainlib.PUBLISH_STEPS if mode == "two-rename" or s != "moved-aside"]
            for point in ["mid-write", *steps, "before-record", "after-record"]:
                with self.subTest(mode=mode, point=point):
                    self.reset()
                    plan_id, plan = self.reviewed()
                    saved = self.plan_file.read_bytes()
                    killed = self.child_apply(plan_id, f"POINT = {point!r}\n" + self.KILL_HOOKS, mode)
                    self.assertEqual(killed.returncode, 9, killed.stdout + killed.stderr)
                    self.assertNotIn("applied plan", killed.stdout)
                    # Before any retry: the plan is still there, and bundles/ is one complete set.
                    self.assertTrue(self.plan_file.exists(), "the plan was lost")
                    committed = point in ("swapped", "synced", "cleaned", "before-record", "after-record")
                    if point == "after-record":
                        self.assertIn("applied", brainlib.load_yaml(self.plan_file))
                    else:
                        self.assertEqual(self.plan_file.read_bytes(), saved, "the plan changed before it was applied")
                    if mode == "two-rename" and point == "moved-aside":
                        self.assertIsNone(self.live())  # the fallback's documented gap; readers get the old set
                        with brainlib.reading_dir(self.out) as folder:
                            self.assertEqual(bundle_plan.folder_digests(folder), plan["inputs"]["bundles"])
                    else:
                        self.assertEqual(self.live(), plan["result"] if committed else plan["inputs"]["bundles"])
                    # Retry: finishes the job, or recognizes it was done. Either way the reviewed files are live.
                    retry = self.ok("apply", "--plan", plan_id)
                    expected = ("was already applied at" if point == "after-record"
                                else "is already live" if committed else f"applied plan {plan_id}:")
                    self.assertIn(expected, retry.stdout)
                    self.assertEqual(self.live(), plan["result"])
                    self.assertIn("applied", brainlib.load_yaml(self.plan_file))
                    self.assertEqual([n for n in self.out.parent.iterdir() if n.name.startswith(".bundles.")
                                      and not n.name.endswith(".lock")], [])
                    tree = self.tree()
                    self.assertIn("was already applied at", self.ok("apply", "--plan", plan_id).stdout)
                    self.assertEqual(self.tree(), tree, "re-running a finished apply wrote something")

    def test_failed_publication_keeps_the_plan_and_reports_no_success(self):
        cases = {
            "exchange refused": ("exchange", """
                import errno
                def busy(a, b):
                    raise OSError(errno.EBUSY, "Device or resource busy")
                brainlib._exchange = busy
            """),
            "new set can't move in": ("two-rename", """
                rename = pathlib.Path.rename
                def refuse(path, target):
                    if path.name.startswith(".bundles.new-"):
                        raise PermissionError(13, "Access is denied")
                    return rename(path, target)
                pathlib.Path.rename = refuse
            """),
            "old set in use": ("two-rename", """
                rename = pathlib.Path.rename
                def in_use(path, target):
                    if path.name == "bundles":
                        raise PermissionError(13, "being used by another process")
                    return rename(path, target)
                pathlib.Path.rename = in_use
            """),
        }
        for label, (mode, hooks) in cases.items():
            with self.subTest(label=label):
                self.reset()
                plan_id, plan = self.reviewed()
                tree = self.tree()
                failed = self.child_apply(plan_id, hooks, mode)
                self.assertNotEqual(failed.returncode, 0)
                self.assertNotIn("applied plan", failed.stdout)
                self.assertIn("not rebuilt; kept the previous set", failed.stderr)
                self.assertEqual(self.tree(), tree, "a failed publication changed bundles/ or the plan")
                self.assertIn(f"applied plan {plan_id}:", self.ok("apply", "--plan", plan_id).stdout)
                self.assertEqual(self.live(), plan["result"])

    def test_interrupted_right_after_the_swap_says_so_and_retry_recognizes_it(self):
        plan_id, plan = self.reviewed()
        saved = self.plan_file.read_bytes()
        hooks = """
            def stop(name):
                if name == "swapped":
                    raise KeyboardInterrupt
            brainlib._step = stop
        """
        interrupted = self.child_apply(plan_id, hooks)
        self.assertNotEqual(interrupted.returncode, 0)
        self.assertNotIn("applied plan", interrupted.stdout)
        self.assertIn("bundles/ was rebuilt, but finishing up was interrupted", interrupted.stderr)
        self.assertNotIn("kept the previous set", interrupted.stderr)
        self.assertEqual(self.live(), plan["result"])
        self.assertEqual(self.plan_file.read_bytes(), saved)
        self.assertIn("is already live", self.ok("apply", "--plan", plan_id).stdout)

    def test_success_is_reported_only_if_the_live_folder_matches(self):
        """Someone drops a file into bundles/ right as it is published: no success, plan not marked applied."""
        plan_id, _ = self.reviewed()
        saved = self.plan_file.read_bytes()
        hooks = f"""
            from contextlib import contextmanager
            replace_dir = brainlib.replace_dir
            @contextmanager
            def publish_then_meddle(*args, **kwargs):
                with replace_dir(*args, **kwargs) as fresh:
                    yield fresh
                pathlib.Path({str(self.out)!r}, "stray.yaml").write_text("x: 1\\n", encoding="utf-8")
            brainlib.replace_dir = publish_then_meddle
        """
        result = self.child_apply(plan_id, hooks)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("applied plan", result.stdout)
        self.assertIn(f"published plan {plan_id}, but ingest/bundles/ doesn't hold exactly the reviewed files", result.stderr)
        self.assertIn("  ingest/bundles/stray.yaml was added", result.stderr)
        self.assertEqual(self.plan_file.read_bytes(), saved, "the plan must not be marked applied")

    def test_plan_is_recorded_before_another_preview_can_replace_it(self):
        """A preview started during apply waits, then saves its own plan; apply never removes or overwrites it."""
        plan_id, _ = self.reviewed()
        staging = self.brain / "ingest" / "staging" / "b01.yaml"
        hooks = f"""
            record = bundle_plan.record_applied
            def record_while_someone_previews(*args):
                staging = pathlib.Path({str(staging)!r})
                staging.write_text(staging.read_text(encoding="utf-8").replace("Gamma point.", "Gamma later."), encoding="utf-8")
                global other
                other = subprocess.Popen([sys.executable, "-X", "utf8", "-I", {str(TOOLS / self.TOOL)!r}, "--brain",
                                          {str(self.brain)!r}, "preview"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                         text=True, encoding="utf-8")
                print("OTHER:", other.stderr.readline().strip(), file=sys.stderr, flush=True)
                record(*args)
            bundle_plan.record_applied = record_while_someone_previews
        """
        after = """
            out, err = other.communicate(timeout=60)
            print("OTHER-EXIT:", other.returncode, file=sys.stderr)
        """
        result = self.child_apply(plan_id, hooks, after=after)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"applied plan {plan_id}:", result.stdout)
        self.assertIn("OTHER: waiting for another run", result.stderr)
        self.assertIn("OTHER-EXIT: 0", result.stderr)
        newer = brainlib.load_yaml(self.plan_file)
        self.assertNotEqual(newer["plan"], plan_id, "the newer preview's plan was lost")
        self.assertNotIn("applied", newer)
        self.assertIn(f"the saved plan is {newer['plan']}", self.refused("apply", "--plan", plan_id))

    def test_applied_plan_then_bundles_changed(self):
        plan_id, _ = self.reviewed()
        self.ok("apply", "--plan", plan_id)
        self.stage({"alpha": "Alpha third version.", "gamma": "Gamma point."}, batch="b01")
        self.ok("bundles")
        tree = self.tree()
        message = self.refused("apply", "--plan", plan_id)
        self.assertIn(f"plan {plan_id} was applied at", message)
        self.assertIn("ingest/bundles/ has changed since", message)
        self.assertIn("  ingest/bundles/alpha.yaml was edited", message)
        self.assertEqual(self.tree(), tree)

    def test_recognized_plan_notes_staging_edited_since(self):
        plan_id, plan = self.reviewed()
        killed = self.child_apply(plan_id, "POINT = 'cleaned'\n" + self.KILL_HOOKS)
        self.assertEqual(killed.returncode, 9)
        self.stage({"alpha": "Alpha edited after the crash.", "gamma": "Gamma point."}, batch="b01")
        retry = self.ok("apply", "--plan", plan_id)
        self.assertIn("is already live", retry.stdout)
        self.assertIn("note: since the preview ingest/staging/b01.yaml was edited. Preview again", retry.stdout)
        self.assertEqual(self.live(), plan["result"], "recognizing a plan must not write anything")

    def test_plan_from_an_older_version_is_refused(self):
        plan_id, plan = self.reviewed()
        del plan["result"]
        self.plan_file.write_text(yaml.safe_dump(plan), encoding="utf-8")
        tree = self.tree()
        self.assertIn("was saved by an older version", self.refused("apply", "--plan", plan_id))
        self.assertEqual(self.tree(), tree)


class TopicPlan(PlanChecks, unittest.TestCase):
    TOOL, MODULE = "merge_topic.py", merge_topic

    def make_brain(self):
        brainlib.write_text(self.brain / "brain.md", "---\nkind: topic\nexperts: [Ada]\n---\n# Topic\n")
        brainlib.write_text(self.root / "library/acme/raw/one.md", "---\npublisher: acme\nsource_id: one\n---\nX.\n")

    def stage(self, concepts, batch="b01"):
        rows = [dict(slug=slug, type="rule" if slug == "alpha" else "topic", name=slug.title(),
                     points=[dict(text=text, speaker="Ada", cite=dict(raw="library/acme/raw/one", at="1:00"))])
                for slug, text in concepts.items()]
        brainlib.write_text(self.brain / "ingest/staging" / f"{batch}.yaml", yaml.safe_dump(dict(batch=batch, concepts=rows)))

    def change_other_input(self):
        # Ada is no longer a listed expert: every bundle's `experts` changes.
        brainlib.write_text(self.brain / "brain.md", "---\nkind: topic\nexperts: [Bea]\n---\n# Topic\n")


class PersonaPlan(PlanChecks, unittest.TestCase):
    TOOL, MODULE = "merge_staging.py", merge_staging

    def make_brain(self):
        brainlib.write_text(self.brain / "brain.md", "---\nkind: course\n---\n# Course\n")
        brainlib.write_text(self.brain / "raw/main/m01/l01.md", "---\npublished: 2025-01-02\n---\nX.\n")

    def stage(self, concepts, batch="b01"):
        rows = [dict(slug=slug, type="rule" if slug == "alpha" else "topic", name=slug.title(),
                     points=[dict(text=text, cite=dict(raw="raw/main/m01/l01.md", at="0:10"))])
                for slug, text in concepts.items()]
        brainlib.write_text(self.brain / "ingest/staging" / f"{batch}.yaml", yaml.safe_dump(dict(
            lessons=[dict(id="L1", presenter="Ada")], concepts=rows)))

    def change_other_input(self):
        # The raw file's publication date feeds each entry's `date`.
        brainlib.write_text(self.brain / "raw/main/m01/l01.md", "---\npublished: 2026-06-30\n---\nX.\n")


class PlanSummaries(unittest.TestCase):
    """The one-line change descriptions a reviewer reads."""

    def test_descriptions(self):
        def d(old, new):
            return bundle_plan.describe(yaml.safe_dump(old).encode(), yaml.safe_dump(new).encode())

        point = {"text": "A.", "raw": "r", "at": "1"}
        self.assertEqual(d({"points": [point]}, {"points": [point, {**point, "text": "B."}]}), "points 1 -> 2 (+1)")
        self.assertEqual(d({"points": [point]}, {"points": [{**point, "evidence": "x"}]}), "points: 1 edited (evidence added)")
        self.assertEqual(d({"status": "bench"}, {"status": "active"}), "status bench -> active")
        self.assertEqual(d({"aliases": ["a", "b"]}, {"aliases": ["a", "c"]}), "aliases 2 -> 2 (+1 -1)")
        self.assertEqual(d({"quotes": [1, 2]}, {"quotes": [2, 1]}), "quotes reordered")
        self.assertEqual(d([1], [1, 2]), "entries 1 -> 2 (+1)")
        self.assertEqual(bundle_plan.summarize(yaml.safe_dump({"type": "rule", "points": [1], "quotes": [],
                                                               "status": "bench"}).encode()),
                         "rule, 1 point, 0 quotes, status bench")


if __name__ == "__main__":
    unittest.main()
