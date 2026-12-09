"""Concept slugs become bundle file names, so merge_topic.py / merge_staging.py must never let one leave the folder.

A slug (from staging or via ingest/slug-map.yaml) that is a parent path, an absolute path, a Windows-style path or
otherwise not a plain portable file name is refused before anything is written: one clear error listing every bad
slug and where it came from, and the existing bundles stay byte-for-byte as they were. Valid slugs keep working.

Every check snapshots the whole temporary tree the brain sits in, with the brain nested deep enough that each
parent-path slug here would land inside that tree, and points absolute-path slugs into it too. So "nothing changed
in the tree" means nothing was written outside ingest/bundles/ either.

Final slugs (after slug-map.yaml) must also stay distinct where file names ignore case (Windows, macOS): slugs such
as Rule-A / Rule-a would overwrite each other's bundle there, so they're refused too, naming every slug involved
and where it came from. Identical final slugs are not a collision: that's how slug-map.yaml pools concepts.

Run with: python -X utf8 -m unittest tests/test_bundle_slugs.py
"""
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

import yaml

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import brainlib

WAIT = 120

VALID = ["rule-practice", "clear-prose", "a", "2024", "v1.2", "Rule_A", "snake_case", "café-règle", "x" * 250]


def invalid_cases(outside: pathlib.Path) -> dict:
    """label -> slug. `outside` is a folder inside the snapshotted tree that absolute slugs aim at."""
    windows_abs = "C:" + str(outside / "win-abs").replace("/", "\\") if os.name != "nt" else str(outside / "win-abs")
    return {
        # parent paths
        "parent": "../escaped-parent",
        "grandparent": "../../escaped-grandparent",
        "far-parent": "../../../../../../escaped-far",
        "inner-parent": "inner/../../escaped-inner",
        "dotdot": "..",
        "dot": ".",
        # absolute paths
        "absolute": str(outside / "abs-native"),
        "absolute-posix": "/" + (outside / "abs-posix").as_posix().lstrip("/"),
        "unc": "//server/share/escaped-unc",
        # Windows-style paths and names
        "win-parent": "..\\escaped-win-parent",
        "win-far-parent": "..\\..\\..\\..\\..\\..\\escaped-win-far",
        "win-absolute": windows_abs,
        "win-drive-relative": "C:escaped-drive-relative",
        "win-unc": "\\\\server\\share\\escaped-win-unc",
        "win-separator": "sub\\escaped-win-sub",
        "win-stream": "concept:hidden-stream",
        "win-device": "CON",
        "win-device-ext": "nul.notes",
        "win-reserved-char": "what?",
        # other names that aren't one plain file
        "separator": "sub/escaped-sub",
        "hidden": ".hidden",
        "underscore-collides-with-pooled": "_conflicts",
        "leading-dash": "-rf",
        "space": "two words",
        "newline": "name\nnext",
        "trailing-newline": "name\n",
        "too-long": "x" * 251,
    }


class SlugRules(unittest.TestCase):
    """brainlib.slug_problem / slug_file on their own."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="slug-rules-")
        self.addCleanup(temp.cleanup)
        self.folder = pathlib.Path(temp.name).resolve() / "bundles"
        self.folder.mkdir()

    def test_valid_slugs_map_to_a_file_directly_in_the_folder(self):
        for slug in [*VALID, 7]:
            with self.subTest(slug=slug):
                self.assertIsNone(brainlib.slug_problem(slug))
                path = brainlib.slug_file(self.folder, slug)
                self.assertEqual(path.parent, self.folder)
                self.assertEqual(path.name, f"{slug}.yaml")

    def test_invalid_slugs_are_refused_with_a_reason(self):
        cases = {**invalid_cases(self.folder.parent / "outside"),
                 "missing": None, "empty": "", "bool": True, "list": ["a"], "mapping": {"a": 1}, "float": 1.5}
        for label, slug in cases.items():
            with self.subTest(label=label, slug=slug):
                self.assertIsNotNone(brainlib.slug_problem(slug))
                with self.assertRaisesRegex(ValueError, "slug"):
                    brainlib.slug_file(self.folder, slug)

    def test_reasons_name_the_problem(self):
        expect = {"../x": "parent", "/x": "absolute", "C:\\x": "absolute", "C:x": "absolute", "a\\b": "separator",
                  "a/b": "separator", "ab:c": "':'", "a:b": "drive", "CON": "device", "a\tb": "control", "two words": "letters, digits",
                  "x" * 251: "too long", None: "missing"}
        for slug, word in expect.items():
            with self.subTest(slug=slug):
                self.assertIn(word, brainlib.slug_problem(slug))


class CollisionRules(unittest.TestCase):
    """brainlib.name_key / slug_report on their own."""

    def test_names_one_file_on_windows_or_macos(self):
        same = [("Rule-A.yaml", "rule-a.yaml"), ("Rule-A.yaml", "RULE-a.yaml"), ("Éclair.yaml", "éclair.yaml"),
                ("caf\u00e9.yaml", "cafe\u0301.yaml"), ("ΣΊΣΥΦΟΣ.yaml", "σίσυφος.yaml"), ("Notes.YAML", "notes.yaml")]
        for a, b in same:
            with self.subTest(a=a, b=b):
                self.assertEqual(brainlib.name_key(a), brainlib.name_key(b))

    def test_distinct_names_stay_distinct(self):
        distinct = [("rule-a.yaml", "rule-b.yaml"), ("rule-a.yaml", "rule-a-2.yaml"), ("v1.2.yaml", "v1-2.yaml"),
                    ("rule_a.yaml", "rule-a.yaml"), ("cafe.yaml", "café.yaml"), ("i.yaml", "ı.yaml")]
        for a, b in distinct:
            with self.subTest(a=a, b=b):
                self.assertNotEqual(brainlib.name_key(a), brainlib.name_key(b))

    def test_report(self):
        clean = {"Rule-A": "staging b01", "rule-b": "staging b01", "2024": "staging b02"}
        self.assertIsNone(brainlib.slug_report("t", clean, "x"))
        self.assertIsNone(brainlib.slug_report("t", clean, "x", existing=["notes.txt", ".gitkeep"]))
        report = brainlib.slug_report("t", {**clean, "rule-A": "staging b03", 2024: "staging b04"}, "x")
        self.assertIn("t: 2 slug collisions", report)
        self.assertIn("'Rule-A.yaml' and 'rule-A.yaml' would be the same file", report)
        self.assertIn("'2024.yaml' and '2024.yaml' would be the same file", report)  # YAML number and text
        for line in ("    'Rule-A' (staging b01)", "    'rule-A' (staging b03)", "    '2024' (staging b02)",
                     "    2024 (staging b04)"):
            self.assertIn(line, report)
        kept = brainlib.slug_report("t", clean, "x", existing=["RULE-A.yaml"])
        self.assertIn("    existing file (in ingest/bundles/, kept across rebuilds)", kept)
        both = brainlib.slug_report("t", {**clean, "rule-a": "staging b05", "../x": "staging b05"}, "x")
        self.assertIn("t: 1 invalid concept slug and 1 slug collision", both)


class SlugChecks:
    """End-to-end through each merge tool's CLI; subclasses supply the brain fixture."""
    TOOL = EXTRAS = None

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="bundle-slugs-")
        self.addCleanup(temp.cleanup)
        self.tree = pathlib.Path(temp.name).resolve()
        self.root = self.tree / "l1" / "l2" / "l3" / "workspace"  # deep enough for every ../ case to stay in tree
        self.brain = self.root / "brain"
        self.out = self.brain / "ingest" / "bundles"
        self.outside = self.tree / "outside"
        self.outside.mkdir()
        self.make_brain()

    def make_brain(self):
        raise NotImplementedError

    def stage(self, slugs, batch="b01"):
        raise NotImplementedError

    def run_tool(self, *args):
        return subprocess.run([sys.executable, "-X", "utf8", "-I", str(TOOLS / self.TOOL), "--brain", str(self.brain),
                               *args], capture_output=True, text=True, encoding="utf-8", timeout=WAIT)

    def tree_snapshot(self):
        """Every file and folder under the temporary tree, with file contents."""
        return {p.relative_to(self.tree).as_posix(): (p.read_bytes() if p.is_file() else None)
                for p in sorted(self.tree.rglob("*"))}

    def slug_map(self, mapping):
        brainlib.write_text(self.brain / "ingest" / "slug-map.yaml", yaml.safe_dump(mapping, allow_unicode=True))

    def good_bundles(self):
        """Bundles from a successful run, plus a hand-made file in the folder."""
        self.stage(["kept-concept", "second-concept"])
        result = self.run_tool("bundles")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (self.out / "notes.txt").write_text("by hand\n", encoding="utf-8")
        return {p.name for p in self.out.iterdir()}

    def assert_refused(self, result, *slugs, where=None):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(f"{self.TOOL}: {len(slugs)} invalid concept slug", result.stderr)
        self.assertIn("Nothing was written; ingest/bundles/ is unchanged.", result.stderr)
        for slug in slugs:
            self.assertIn(f"  {slug!r} {brainlib.slug_problem(slug)}", result.stderr)
        if where:
            self.assertIn(where, result.stderr)
        self.assertNotIn("wrote ", result.stdout)

    def test_each_invalid_slug_is_refused_and_nothing_changes(self):
        self.good_bundles()
        for label, slug in invalid_cases(self.outside).items():
            with self.subTest(label=label):
                self.stage(["kept-concept", slug])
                before = self.tree_snapshot()
                result = self.run_tool("bundles")
                self.assert_refused(result, slug, where="staging b01")
                self.assertEqual(self.tree_snapshot(), before, "a refused rebuild changed files")

    def test_slug_map_cannot_map_to_an_invalid_slug(self):
        self.good_bundles()
        for label, slug in [("parent", "../../escaped-mapped"), ("absolute", str(self.outside / "mapped-abs")),
                            ("windows", "..\\..\\escaped-mapped-win")]:
            with self.subTest(label=label):
                self.stage(["kept-concept", "legit-old-name"])
                self.slug_map({"legit-old-name": slug})
                before = self.tree_snapshot()
                result = self.run_tool("bundles")
                self.assert_refused(result, slug, where="slug-map.yaml maps 'legit-old-name' to it")
                self.assertEqual(self.tree_snapshot(), before)

    def test_every_invalid_slug_is_reported_at_once(self):
        self.good_bundles()
        bad = ["../escaped-one", str(self.outside / "escaped-two"), "..\\escaped-three"]
        self.stage(["kept-concept", *bad])
        before = self.tree_snapshot()
        self.assert_refused(self.run_tool("bundles"), *bad)
        self.assertEqual(self.tree_snapshot(), before)

    def test_first_run_with_an_invalid_slug_creates_nothing(self):
        self.stage(["kept-concept", "../../escaped-first"])
        before = self.tree_snapshot()
        self.assert_refused(self.run_tool("bundles"), "../../escaped-first")
        after = self.tree_snapshot()
        created = set(after) - set(before)
        # Only the rebuild's own lock files (in ingest/, next to the folder) may appear.
        self.assertTrue(all(name.startswith("l1/l2/l3/workspace/brain/ingest/.bundles") and name.endswith(".lock")
                            for name in created), created)
        self.assertFalse(self.out.exists())

    def test_survey_warns_without_writing(self):
        self.good_bundles()
        self.stage(["kept-concept", "../escaped-survey"])
        before = self.tree_snapshot()
        result = self.run_tool("survey")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("'../escaped-survey' refers to a parent", result.stderr)
        self.assertIn("`bundles` will refuse to run", result.stderr)
        self.assertIn("kept-concept", result.stdout)
        self.assertNotIn("escaped-survey", result.stdout)
        self.assertEqual(self.tree_snapshot(), before)

    def test_valid_slugs_still_build_and_fixing_a_bad_slug_recovers(self):
        valid = [s for s in VALID if len(s) < 100]  # very long names can exceed Windows path limits on CI
        self.good_bundles()
        self.stage([*valid, "../escaped-until-fixed"])
        self.assertEqual(self.run_tool("bundles").returncode, 1)
        self.stage(valid)
        outside_bundles = {k: v for k, v in self.tree_snapshot().items() if "/ingest/bundles" not in k}
        result = self.run_tool("bundles")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"wrote {len(valid)} bundles", result.stdout)
        names = {p.name for p in self.out.iterdir()}
        self.assertEqual(names, {f"{s}.yaml" for s in valid} | self.EXTRAS | {"notes.txt"})
        for slug in valid:
            self.assertEqual(str(brainlib.load_yaml(self.out / f"{slug}.yaml")["slug"]), slug)
        after = {k: v for k, v in self.tree_snapshot().items() if "/ingest/bundles" not in k}
        self.assertEqual(after, outside_bundles, "a normal rebuild wrote outside ingest/bundles/")

    def test_yaml_number_slug_still_works(self):
        """`slug: 2024` is a YAML int; it has always produced 2024.yaml."""
        self.stage([2024])
        result = self.run_tool("bundles")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(brainlib.load_yaml(self.out / "2024.yaml")["slug"], 2024)


    # -- names that would be one file on Windows or macOS ----------------------------------------------------

    def assert_collision(self, result, *members):
        """members: (label as shown, where it came from) for every slug (or kept file) in the one collision."""
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(f"{self.TOOL}: 1 slug collision", result.stderr)
        self.assertIn("would be the same file on Windows or macOS", result.stderr)
        self.assertIn("Nothing was written; ingest/bundles/ is unchanged.", result.stderr)
        for label, where in members:
            self.assertIn(f"    {label} ({where})", result.stderr)
        self.assertNotIn("wrote ", result.stdout)

    def refuse_and_compare(self, *members):
        before = self.tree_snapshot()
        self.assert_collision(self.run_tool("bundles"), *members)
        self.assertEqual(self.tree_snapshot(), before, "a refused rebuild changed files")

    def test_case_variants_across_batches_are_refused(self):
        self.good_bundles()
        self.stage(["kept-concept", "Rule-A"], batch="b01")
        self.stage(["Rule-a"], batch="b02")
        self.refuse_and_compare(("'Rule-A'", "staging b01"), ("'Rule-a'", "staging b02"))

    def test_case_variants_in_one_batch_are_refused(self):
        self.good_bundles()
        for label, slugs in {"two": ["rule-a", "RULE-A"], "three": ["Rule-A", "rule-a", "RULE-a"],
                             "accented": ["Éclair-rule", "éclair-rule"]}.items():
            with self.subTest(label=label):
                self.stage(["kept-concept", *slugs])
                self.refuse_and_compare(*[(repr(slug), "staging b01") for slug in slugs])

    def test_yaml_number_and_text_slug_are_refused(self):
        """`slug: 2024` and `slug: "2024"` both write 2024.yaml, on every OS."""
        self.good_bundles()
        self.stage([2024], batch="b01")
        self.stage(["2024"], batch="b02")
        self.refuse_and_compare(("2024", "staging b01"), ("'2024'", "staging b02"))

    def test_slug_map_into_a_case_variant_is_refused(self):
        self.good_bundles()
        self.stage(["kept-concept", "old-rule"], batch="b01")
        self.stage(["rule-a"], batch="b02")
        self.slug_map({"old-rule": "Rule-A"})
        self.refuse_and_compare(("'Rule-A'", "staging b01; slug-map.yaml maps 'old-rule' to it"),
                                ("'rule-a'", "staging b02"))

    def test_two_slugs_mapped_to_case_variants_are_refused(self):
        self.good_bundles()
        self.stage(["first-old", "second-old"])
        self.slug_map({"first-old": "Rule-A", "second-old": "rule-a"})
        self.refuse_and_compare(("'Rule-A'", "staging b01; slug-map.yaml maps 'first-old' to it"),
                                ("'rule-a'", "staging b01; slug-map.yaml maps 'second-old' to it"))

    def test_two_slugs_mapped_to_the_same_name_are_pooled(self):
        """Not a collision: mapping duplicates to one canonical slug is what slug-map.yaml is for."""
        self.stage(["first-old"], batch="b01")
        self.stage(["second-old", "rule-a"], batch="b02")
        self.slug_map({"first-old": "rule-a", "second-old": "rule-a"})
        result = self.run_tool("bundles")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("wrote 1 bundles", result.stdout)
        self.assertEqual({p.name for p in self.out.iterdir()}, {"rule-a.yaml"} | self.EXTRAS)
        bundle = brainlib.load_yaml(self.out / "rule-a.yaml")
        self.assertEqual(len(bundle["points"]), 3)
        self.assertEqual({p["batch"] for p in bundle["points"]}, {"b01", "b02"})

    @unittest.skipIf(os.name == "nt", "Windows already treats Notes.YAML as a bundle file and replaces it")
    def test_case_variant_of_a_kept_file_is_refused(self):
        self.good_bundles()
        (self.out / "Notes.YAML").write_text("by hand\n", encoding="utf-8")  # not *.yaml here: kept by rebuilds
        self.stage(["kept-concept", "notes"])
        self.refuse_and_compare(("'notes'", "staging b01"), ("existing file", "in ingest/bundles/, kept across rebuilds"))

    def test_distinct_names_still_build(self):
        distinct = ["Rule-A", "rule-b", "rule-a-2", "RULE-C", "rule_a", "v1.2", "v1-2", "Éclair", "cafe"]
        self.good_bundles()
        self.stage(distinct, batch="b01")
        self.stage(["Rule-A"], batch="b02")  # the same slug again is the same concept, not a collision
        outside_bundles = {k: v for k, v in self.tree_snapshot().items() if "/ingest/bundles" not in k}
        result = self.run_tool("bundles")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual({p.name for p in self.out.iterdir()},
                         {f"{s}.yaml" for s in distinct} | self.EXTRAS | {"notes.txt"})
        self.assertEqual(len(brainlib.load_yaml(self.out / "Rule-A.yaml")["points"]), 2)
        self.assertEqual({k: v for k, v in self.tree_snapshot().items() if "/ingest/bundles" not in k}, outside_bundles)

    def test_survey_warns_about_collisions_without_writing(self):
        self.good_bundles()
        self.stage(["kept-concept", "Rule-A", "rule-a"])
        before = self.tree_snapshot()
        result = self.run_tool("survey")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("'Rule-A.yaml' and 'rule-a.yaml' would be the same file", result.stderr)
        self.assertIn("`bundles` will refuse to run", result.stderr)
        self.assertEqual(self.tree_snapshot(), before)

    def test_invalid_slugs_and_collisions_are_reported_together(self):
        self.good_bundles()
        self.stage(["kept-concept", "Rule-A", "rule-a", "../escaped"])
        before = self.tree_snapshot()
        result = self.run_tool("bundles")
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{self.TOOL}: 1 invalid concept slug and 1 slug collision", result.stderr)
        self.assertIn("'../escaped' refers to a parent", result.stderr)
        self.assertIn("    'rule-a' (staging b01)", result.stderr)
        self.assertEqual(self.tree_snapshot(), before)

    def test_normal_rebuild_after_the_collision_is_fixed(self):
        self.good_bundles()
        self.stage(["kept-concept", "Rule-A"], batch="b01")
        self.stage(["rule-a"], batch="b02")
        before = self.tree_snapshot()
        self.assertEqual(self.run_tool("bundles").returncode, 1)
        self.assertEqual(self.tree_snapshot(), before)
        for fix in ("pool", "rename"):
            with self.subTest(fix=fix):
                if fix == "pool":  # the same concept: map both spellings to one slug
                    self.slug_map({"Rule-A": "rule-a"})
                    expected = {"kept-concept.yaml", "rule-a.yaml"}
                else:  # different concepts: give one a distinct name
                    self.slug_map({})
                    self.stage(["rule-a-variant"], batch="b02")
                    expected = {"kept-concept.yaml", "Rule-A.yaml", "rule-a-variant.yaml"}
                outside_bundles = {k: v for k, v in self.tree_snapshot().items() if "/ingest/bundles" not in k}
                result = self.run_tool("bundles")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual({p.name for p in self.out.iterdir()}, expected | self.EXTRAS | {"notes.txt"})
                self.assertEqual({k: v for k, v in self.tree_snapshot().items() if "/ingest/bundles" not in k},
                                 outside_bundles)
                self.assertEqual(sorted(p.name for p in self.out.parent.iterdir() if p.name.startswith(".bundles.")
                                        and not p.name.endswith(".lock")), [])


class TopicSlugs(SlugChecks, unittest.TestCase):
    TOOL = "merge_topic.py"
    EXTRAS = {f"_{k}.yaml" for k in ("conflicts", "examples", "speaker_doubts", "findings", "tropes", "equipment")}

    def make_brain(self):
        brainlib.write_text(self.brain / "brain.md", "---\nkind: topic\n---\n# Topic\n")
        brainlib.write_text(self.root / "library/acme/raw/one.md", "---\npublisher: acme\nsource_id: one\n---\nX.\n")

    def stage(self, slugs, batch="b01"):
        point = dict(text="X.", speaker="Ada", cite=dict(raw="library/acme/raw/one", at="1:00"))
        concepts = [dict(slug=s, type="rule", points=[point]) for s in slugs]
        brainlib.write_text(self.brain / "ingest/staging" / f"{batch}.yaml",
                            yaml.safe_dump(dict(batch=batch, concepts=concepts), allow_unicode=True))

    def test_concept_without_slug_is_still_skipped(self):
        self.stage(["kept-concept", None])
        result = self.run_tool("bundles")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("wrote 1 bundles", result.stdout)


class PersonaSlugs(SlugChecks, unittest.TestCase):
    TOOL = "merge_staging.py"
    EXTRAS = {"_voice.yaml", "_conflicts.yaml"}

    def make_brain(self):
        brainlib.write_text(self.brain / "brain.md", "---\nkind: course\n---\n# Course\n")
        brainlib.write_text(self.brain / "raw/main/m01/l01.md", "---\npublished: 2025-01-02\n---\nX.\n")

    def stage(self, slugs, batch="b01"):
        point = dict(text="X.", cite=dict(raw="raw/main/m01/l01.md", at="0:10"))
        concepts = [dict(slug=s, type="rule", points=[point]) for s in slugs]
        brainlib.write_text(self.brain / "ingest/staging" / f"{batch}.yaml", yaml.safe_dump(
            dict(lessons=[dict(id="L1", presenter="Ada")], concepts=concepts), allow_unicode=True))

    def test_concept_without_slug_gets_a_clear_error(self):
        """It used to crash with a KeyError traceback."""
        self.good_bundles()
        point = dict(text="X.", cite=dict(raw="raw/main/m01/l01.md", at="0:10"))
        brainlib.write_text(self.brain / "ingest/staging/b01.yaml", yaml.safe_dump(
            dict(concepts=[dict(slug="kept-concept", type="rule", points=[point]), dict(type="rule", points=[point])])))
        before = self.tree_snapshot()
        self.assert_refused(self.run_tool("bundles"), None)
        self.assertEqual(self.tree_snapshot(), before)


if __name__ == "__main__":
    unittest.main()
