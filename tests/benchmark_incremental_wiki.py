"""Benchmark check_wiki.py --incremental against the full check on a generated brain.

Run: python -I tests/benchmark_incremental_wiki.py [--lessons 300] [--concepts 120] [--repeat 3] [--scratch <dir>]

Generates a deterministic course brain (seeded), then times each scenario through the real command line
(interpreter start-up included, as a user runs it). Each timing is the median of --repeat runs, and every
incremental run starts from a warm cache. Before timing anything, each scenario checks that the incremental run
prints the same output and exits with the same code as the full check on the same files.
"""
import argparse
import pathlib
import random
import re
import statistics
import subprocess
import sys
import tempfile
import time

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import brainlib  # noqa: E402

WORDS = ("attention reader sentence clause verb subject detail example habit practice revision draft margin "
         "rhythm emphasis order balance plain concrete vivid active voice paragraph topic summary outline "
         "claim evidence source quote record review weekly daily steady patient careful").split()
TYPES = ("topic", "principle", "method", "rule", "glossary")


def ts(seconds):
    return f"{seconds // 60}:{seconds % 60:02d}"


class Generator:
    def __init__(self, root, lessons, concepts, blocks, seed):
        self.root, self.brain = root, root / "bench-course"
        self.rng = random.Random(seed)
        self.lessons, self.concepts, self.blocks = lessons, concepts, blocks
        self.sentences = {}

    def write(self, rel, text):
        brainlib.write_text(self.brain / rel, text)

    def raw_rel(self, lesson):
        return f"raw/main/m{lesson // 20 + 1:02d}/l{lesson % 20 + 1:02d}"

    def sentence(self, lesson, block):
        return f"Lesson {lesson} part {block}: " + " ".join(self.rng.choice(WORDS) for _ in range(14)) + "."

    def cite(self, lesson, block):
        return f"([[{self.raw_rel(lesson)}]] @ {ts(block * 30)})"

    def pick(self):
        lesson, block = self.rng.randrange(self.lessons), self.rng.randrange(self.blocks)
        return lesson, block, self.sentences[lesson][block]

    def build(self):
        slugs = [f"{TYPES[i % len(TYPES)]}-{i:04d}" for i in range(self.concepts)]
        for lesson in range(self.lessons):
            self.sentences[lesson] = [self.sentence(lesson, b) for b in range(self.blocks)]
            body = "".join(f"**[{ts(b * 30)}]** {s}\n" for b, s in enumerate(self.sentences[lesson]))
            self.write(self.raw_rel(lesson) + ".md",
                       f"---\nmethod: captions\nduration: {self.blocks * 30}\n---\n{body}")
        for lesson in range(self.lessons):
            self.source_page(lesson, self.rng.sample(slugs, 2))
        for i, slug in enumerate(slugs):
            self.concept_page(slug, TYPES[i % len(TYPES)])
        rules = [s for s in slugs if s.startswith("rule-")]
        self.card(rules[:12], slugs[:30])
        for batch in range(max(1, self.lessons // 40)):
            self.staging(batch)

    def source_page(self, lesson, related):
        claims, quotes = [], []
        for block in self.rng.sample(range(self.blocks), 6):
            claims.append(f"- {self.sentences[lesson][block][:40]}... {self.cite(lesson, block)}")
            quotes.append(f'> "{self.sentences[lesson][block]}" -- {self.cite(lesson, block)}')
        self.write(f"wiki/sources/main-l{lesson:04d}.md", (
            f"---\ntype: source\nsources: [{self.raw_rel(lesson)}.md]\nupdated: 2026-01-01\nproduct: main\n"
            f"module: Module {lesson // 20 + 1}\nlesson: Lesson {lesson}\nduration: {self.blocks * 30}\n"
            f"url: https://example.com/lesson/{lesson}\n---\n# Lesson {lesson}\n\n"
            f"**Summary.** Related: [[{related[0]}]], [[{related[1]}]].\n\n## Key claims\n" + "\n".join(claims) +
            "\n\n## Quotes\n" + "\n".join(quotes) + "\n"))

    def concept_page(self, slug, kind):
        points, quotes, sources = [], [], []
        for _ in range(self.rng.randint(4, 8)):
            lesson, block, text = self.pick()
            points.append(f"- {text[:50]}... {self.cite(lesson, block)}")
            quotes.append(f'> "{text}" -- {self.cite(lesson, block)}')
            sources.append(f"{self.raw_rel(lesson)}.md")
        status = f"status: {self.rng.choice(('active', 'bench'))}\n" if kind == "rule" else ""
        self.write(f"wiki/{kind}s/{slug}.md" if kind != "glossary" else f"wiki/glossary/{slug}.md", (
            f"---\ntype: {kind}\nsources: [{', '.join(sorted(set(sources)))}]\nupdated: 2026-01-01\n{status}---\n"
            f"# {slug}\n\n## Key points\n" + "\n".join(points) + "\n\n## Quotes\n" + "\n".join(quotes) + "\n"))

    def card(self, rules, links):
        rows = []
        for n, slug in enumerate(rules, 1):
            lesson, block, text = self.pick()
            rows.append(f'| {n} | [[{slug}]] | "{text}" -- {self.cite(lesson, block)} |')
        self.write("brain.md", (
            "---\nname: bench-course\ndisplay_name: Bench Course (The Expert)\nkind: course\n"
            "default_speaker: The Expert\nupdated: 2026-01-01\n---\n# Bench Course\n\n"
            "Start with " + ", ".join(f"[[{s}]]" for s in links) + ".\n\n## Rules\n\n"
            "| # | Rule | Evidence |\n|---|---|---|\n" + "\n".join(rows) + "\n"))

    def staging(self, batch):
        concepts = []
        for c in range(5):
            lesson, block, text = self.pick()
            concepts.append(
                f"  - slug: staged-{batch}-{c}\n    type: principle\n    quotes:\n"
                f"      - text: \"{text}\"\n        cite: {{raw: {self.raw_rel(lesson)}.md, at: \"{ts(block * 30)}\"}}\n")
        self.write(f"ingest/staging/batch-{batch:03d}.yaml", "concepts:\n" + "".join(concepts))


class Scenario:
    """A change applied to a warm cache; revert() restores the generated files exactly."""

    def __init__(self, name, brain, change):
        self.name, self.brain, self.change, self.saved = name, brain, change, {}

    def apply(self):
        self.saved = {}
        self.change(self)

    def edit(self, rel, transform):
        path = self.brain / rel
        self.saved.setdefault(path, path.read_bytes() if path.exists() else None)
        brainlib.write_text(path, transform(path.read_text(encoding="utf-8") if path.exists() else ""))

    def revert(self):
        for path, data in self.saved.items():
            path.unlink() if data is None else path.write_bytes(data)


def scenarios(brain):
    concept = sorted((brain / "wiki/topics").glob("*.md"))
    lesson = "raw/main/m01/l01.md"

    def edit_two_pages(s):
        for path in concept[:2]:
            s.edit(path.relative_to(brain), lambda t: t + "\nA closing remark for readers.\n")

    def recapture_lesson(s):  # a re-capture with changed wording breaks every quote from that lesson
        s.edit(lesson, lambda t: t.replace(" part ", " section "))

    def add_page(s):
        s.edit("wiki/topics/topic-new.md", lambda _: "---\ntype: topic\nsources: []\nupdated: 2026-01-01\n---\n"
               "# New\n\n## Key points\n- **Inference:** A new page.\n")

    def card_body(s):
        s.edit("brain.md", lambda t: t + "\nA note for readers of the card.\n")

    def settings(s):
        s.edit("brain.md", lambda t: t.replace("default_speaker: The Expert", "default_speaker: The Teacher"))

    return [Scenario("no changes", brain, lambda s: None),
            Scenario("edit 2 concept pages", brain, edit_two_pages),
            Scenario("re-capture 1 lesson (quotes break)", brain, recapture_lesson),
            Scenario("add 1 wiki page", brain, add_page),
            Scenario("edit brain.md body", brain, card_body),
            Scenario("edit brain.md settings (worst case)", brain, settings)]


def run(brain, *args):
    start = time.perf_counter()
    result = subprocess.run([sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"),
                             "--brain", str(brain), *args], capture_output=True, text=True, encoding="utf-8")
    return time.perf_counter() - start, result


def summary(result):
    match = re.search(r"^incremental: (\d+ checked, \d+ reused)", result.stderr, re.M)
    return match[1] if match else "?"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lessons", type=int, default=300, help="raw lesson transcripts, one source page each")
    ap.add_argument("--concepts", type=int, default=120, help="concept pages (topics, principles, rules, ...)")
    ap.add_argument("--blocks", type=int, default=60, help="timestamped blocks per transcript")
    ap.add_argument("--repeat", type=int, default=3, help="timed runs per scenario (median reported)")
    ap.add_argument("--seed", type=int, default=20261120)
    ap.add_argument("--scratch", type=pathlib.Path, help="private scratch directory (default: system temp)")
    args = ap.parse_args()

    with tempfile.TemporaryDirectory(prefix="bench-incremental-", dir=args.scratch) as temp:
        root = pathlib.Path(temp).resolve()
        generator = Generator(root, args.lessons, args.concepts, args.blocks, args.seed)
        generator.build()
        brain = generator.brain
        cache = root / "cache.json"
        incremental = ("--incremental", "--cache", str(cache))
        files = len(list(brain.joinpath("wiki").rglob("*.md"))) + len(list(brain.glob("ingest/staging/*.yaml"))) + 1
        raw_mb = sum(p.stat().st_size for p in brain.joinpath("raw").rglob("*.md")) / 1e6
        print(f"Generated brain: {files} checked files, {args.lessons} transcripts ({raw_mb:.1f} MB raw), "
              f"seed {args.seed}, median of {args.repeat} runs\n")

        full, cold = [], []
        for _ in range(args.repeat):
            seconds, result = run(brain)
            if result.returncode:
                raise SystemExit("generated brain should pass the full check:\n" + result.stdout[-2000:])
            full.append(seconds)
            cache.unlink(missing_ok=True)
            seconds, cold_result = run(brain, *incremental)
            if (cold_result.returncode, cold_result.stdout) != (result.returncode, result.stdout):
                raise SystemExit("cold incremental output differs from the full check")
            cold.append(seconds)
        print(f"Cold cache (first --incremental run, records inputs): {statistics.median(cold):.2f}s "
              f"vs full {statistics.median(full):.2f}s; cache file {cache.stat().st_size / 1e6:.1f} MB\n")

        rows = []
        for scenario in scenarios(brain):
            full_times, incremental_times = [], []
            for _ in range(args.repeat):
                run(brain, *incremental)  # warm the cache for the unchanged brain
                scenario.apply()
                try:
                    inc_seconds, inc = run(brain, *incremental)
                    full_seconds, full = run(brain)
                finally:
                    scenario.revert()
                if (inc.returncode, inc.stdout) != (full.returncode, full.stdout):
                    raise SystemExit(f"{scenario.name}: incremental output differs from the full check")
                full_times.append(full_seconds)
                incremental_times.append(inc_seconds)
            full_s, inc_s = statistics.median(full_times), statistics.median(incremental_times)
            problems = sum(1 for line in full.stdout.splitlines() if not line.startswith(("ok:", "warning:")))
            rows.append((scenario.name, summary(inc), problems, full_s, inc_s))

        header = ("scenario", "incremental work", "errors", "full", "incremental", "speed-up")
        widths = (36, 26, 6, 7, 11, 8)
        print("  ".join(h.ljust(w) for h, w in zip(header, widths)))
        print("  ".join("-" * w for w in widths))
        for name, work, problems, full_s, inc_s in rows:
            cells = (name, work, str(problems), f"{full_s:.2f}s", f"{inc_s:.2f}s", f"{full_s / inc_s:.1f}x")
            print("  ".join(c.ljust(w) for c, w in zip(cells, widths)))
        print("\nEvery incremental run above matched the full check's output and exit code.")


if __name__ == "__main__":
    main()
