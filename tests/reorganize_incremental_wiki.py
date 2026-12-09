"""Reorganise brains, interrupt and damage the cache, and compare check_wiki.py --incremental with a full check.

Run: python -I tests/reorganize_incremental_wiki.py [--explain] [--scratch <dir>] [--keep]

Builds a small course brain in a temporary workspace.
Reorganisation: moves and renames pages and captures, updates their links and replaces a lesson's link while two
checks overlap. Along the way broken wikilinks and citations appear and are fixed.
Recovery: stops one of two overlapping checks in the middle of saving the cache (killed before or after the new
cache is in place, or interrupted with Ctrl+C), then truncates the cache, alters it, replaces it with another
brain's cache and restores an old backup of it.
Messy reorganisation: on a copy of the example brain (examples/workspace), one editing pass moves and retitles
four similar rule pages, merges two pairs of pages, splits one, leaves a copy behind and edits a page in place,
while the Fowler capture most of them cite becomes a link to a re-capture. --explain must name the clear moves,
splits and merges and say "unclear" (with the candidates) where more than one origin fits.
After each step (once the runs have finished), the script checks that:
  - the incremental output and exit code equal a full check's;
  - the expected findings appear or have gone, and only the affected files were re-checked (--verbose);
  - a follow-up incremental run re-checks nothing (the cache holds a current result for every file);
  - the cache file is intact (its checksum matches), no temporary files are left and the lock is free;
  - --explain gives the expected reasons and accounts for every re-checked file (--explain also prints them).
Prints one PASS/FAIL line per step and a summary; the exit code is 1 if any step failed.
"""
import argparse
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from filelock import FileLock, Timeout

TOOLS = pathlib.Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))
import check_wiki  # noqa: E402  (only to read the cache file format)
BRAIN = "course-brain"
LESSON_M03 = "raw/main/m03/l01.md"


def source_page(raw, module, lesson, claim, quote, at="0:00"):
    cite = f"[[{raw.removesuffix('.md')}]] @ {at}"
    return (f"---\ntype: source\nsources: [{raw}]\nupdated: 2026-01-01\nproduct: main\nmodule: {module}\n"
            f"lesson: {lesson}\nduration: 60\nurl: https://example.com/{lesson.lower().replace(' ', '-')}\n---\n"
            f"# {lesson}\n\n## Key claims\n- {claim} ({cite})\n\n## Quotes\n> \"{quote}\" -- ({cite})\n")


def concept_page(kind, raws, points, extra=""):
    return (f"---\ntype: {kind}\nsources: [{', '.join(raws)}]\nupdated: 2026-01-01\n{extra}---\n# {kind.title()}\n\n"
            "## Key points\n" + "".join(f"- {point}\n" for point in points))


FILES = {
    "brain.md": "---\nname: course-brain\ndisplay_name: Practice Course (The Coach)\nkind: course\n"
                "default_speaker: The Coach\nupdated: 2026-01-01\n---\n# Practice Course\n\n"
                "Start with [[rule-practice-daily]], [[practice-habits]] and [[streak]].\n",
    "raw/main/m01/l01.md": "---\nmethod: captions\nduration: 60\n---\n"
                           "**[0:00]** Practice every day to build skill.\n**[0:30]** Keep a record of your progress.\n",
    "raw/main/m01/l02.md": "---\nmethod: captions\nduration: 60\n---\n"
                           "**[0:00]** A streak is the number of days in a row you practised.\n"
                           "**[0:30]** Protect the streak on busy days with five minutes.\n",
    "raw/_captures/2026-01/m03-l01.md": "---\nmethod: captions\nduration: 60\n---\n"
                                        "**[0:00]** Review your notes every Sunday.\n"
                                        "**[0:30]** Plan the week from your notes.\n",
    "wiki/sources/main-m01-l01.md": source_page("raw/main/m01/l01.md", "Foundations", "Daily Practice",
                                                "Daily practice builds skill.", "Practice every day to build skill."),
    "wiki/sources/main-m01-l02.md": source_page("raw/main/m01/l02.md", "Foundations", "Streaks",
                                                "Short sessions protect a streak.",
                                                "Protect the streak on busy days with five minutes.", "0:30"),
    "wiki/sources/main-m03-l01.md": source_page(LESSON_M03, "Review", "Weekly Review",
                                                "Notes are reviewed weekly.", "Review your notes every Sunday."),
    "wiki/rules/rule-practice-daily.md": concept_page(
        "rule", ["raw/main/m01/l01.md"],
        ['Practise daily. ([[raw/main/m01/l01]] @ 0:00)\n\n> "Practice every day to build skill." -- '
         "([[raw/main/m01/l01]] @ 0:00)"], "status: active\n"),
    "wiki/topics/practice-habits.md": concept_page(
        "topic", ["raw/main/m01/l01.md", LESSON_M03],
        ["Keep a record of each session. ([[raw/main/m01/l01]] @ 0:30)",
         "Review the record weekly. ([[raw/main/m03/l01]] @ 0:00)\n\n"
         '> "Review your notes every Sunday." -- ([[raw/main/m03/l01]] @ 0:00)']),
    "wiki/glossary/streak.md": concept_page(
        "glossary", ["raw/main/m01/l02.md"], ["Days in a row with practice. ([[raw/main/m01/l02]] @ 0:00)"]),
    "ingest/staging/batch-001.yaml": "concepts:\n  - slug: practice-daily\n    type: rule\n    quotes:\n"
                                     "      - text: Practice every day to build skill.\n"
                                     "        cite: {raw: raw/main/m01/l01.md, at: \"0:00\"}\n",
}

# Check A runs the real check_wiki.py in its own process and pauses at one point until told to go on (or is
# stopped there). Files serve as barriers, so the interleaving is the same on every run.
#   after-check:<file>  after checking that file
#   before-flush        saving: the new cache is in its temporary file, not yet flushed or in place
#   after-replace       saving: the new cache is in place, the lock not yet released
DRIVER = """
import os, pathlib, sys, time
sys.path.insert(0, {tools!r})
import check_wiki
paused, resume, cache = pathlib.Path({paused!r}), pathlib.Path({resume!r}), {cache!r}
def pause():
    paused.touch()
    deadline = time.time() + 60
    while not resume.exists():
        if time.time() > deadline:
            raise SystemExit("check A was never resumed")
        time.sleep(0.02)
mode, _, name = {pause!r}.partition(":")
if mode == "after-check":
    real_check = check_wiki.check_page
    def check_page(brain, path, errors):
        real_check(brain, path, errors)
        if path.name == name:
            pause()
    check_wiki.check_page = check_page
elif mode == "before-flush":
    real_fsync = os.fsync
    def fsync(descriptor):
        pause()
        real_fsync(descriptor)
    os.fsync = fsync
elif mode == "after-replace":
    real_replace = os.replace
    def replace(source, target, **options):
        real_replace(source, target, **options)
        if str(target) == cache:
            pause()
    os.replace = replace
sys.argv = ["check_wiki.py", *{args!r}]
check_wiki.main()
"""


class Workspace:
    def __init__(self, root, name=BRAIN):
        self.root, self.name, self.brain = root, name, root / name
        self.cache = root / ".secrets" / "check-wiki" / f"{name}.json"
        self.notes = []

    def write(self, rel, text):
        path = self.brain / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def edit(self, rel, old, new):
        path = self.brain / rel
        text = path.read_text(encoding="utf-8")
        if old not in text:
            raise AssertionError(f"{rel}: {old!r} not found")
        path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")

    def move(self, old, new):
        (self.brain / new).parent.mkdir(parents=True, exist_ok=True)
        (self.brain / old).rename(self.brain / new)

    def relink(self, link, target):
        """Point a symlink elsewhere in one step (no moment without a link)."""
        link = self.brain / link
        link.parent.mkdir(parents=True, exist_ok=True)
        temporary = link.with_name(link.name + ".new")
        temporary.symlink_to(os.path.relpath(target, link.parent))
        os.replace(temporary, link)

    def arguments(self, incremental=True):
        extra = ["--incremental", "--verbose", "--explain", "--cache", str(self.cache)] if incremental else []
        return ["--brain", str(self.brain), *extra]

    def command(self, incremental=True):
        return [sys.executable, "-X", "utf8", "-I", "-B", str(TOOLS / "check_wiki.py"), *self.arguments(incremental)]

    def run(self, incremental=True):
        return subprocess.run(self.command(incremental=incremental), capture_output=True, text=True,
                              encoding="utf-8")

    def start_a(self, pause):
        """Start check A and wait until it has paused at `pause`."""
        paused, resume = self.root / "a-paused", self.root / "a-resume"
        paused.unlink(missing_ok=True)
        resume.unlink(missing_ok=True)
        driver = DRIVER.format(tools=str(TOOLS), pause=pause, paused=str(paused), resume=str(resume),
                               cache=str(self.cache), args=self.arguments())
        a = subprocess.Popen([sys.executable, "-X", "utf8", "-I", "-B", "-c", driver], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8")
        deadline = time.time() + 60
        while not paused.exists():
            if a.poll() is not None or time.time() > deadline:
                a.kill()
                raise RuntimeError(f"check A did not reach {pause}: " + a.communicate()[1])
            time.sleep(0.02)
        return a, resume

    def leftovers(self):
        return sorted(p.name for p in self.cache.parent.iterdir() if p.name.endswith(".tmp"))

    def lock_is_free(self):
        try:
            with FileLock(str(self.cache) + ".lock", timeout=0):
                return True
        except Timeout:
            return False

    def cache_problems(self):
        try:
            data = check_wiki.decode_cache(self.cache.read_bytes())
        except (OSError, ValueError) as e:
            return [f"the cache is not intact: {e}"]
        problems = [] if data["header"].get("brain") == str(self.brain) else ["the cache is for another brain"]
        if self.leftovers():
            problems.append(f"temporary files left behind: {self.leftovers()}")
        if not self.lock_is_free():
            problems.append("the cache lock is still held")
        return problems


def rechecked(result, name=BRAIN):
    prefix = f"incremental: checked {name}/"
    return sorted(line.removeprefix(prefix) for line in result.stderr.splitlines() if line.startswith(prefix))


def explanation(result):
    """The --explain lines: everything after the summary that is not a --verbose "checked" line."""
    lines = result.stderr.splitlines()
    start = next((i + 1 for i, line in enumerate(lines) if re.match(r"incremental: \d+ checked", line)), len(lines))
    return [line for line in lines[start:] if not line.startswith("incremental: checked ")]


def report_sections(text):
    """{section title: [lines]} of an --explain report (titles are the two-space-indented lines)."""
    sections, current = {}, None
    for line in text.splitlines()[1:]:
        if line.startswith("  ") and not line.startswith("   "):
            current = line.strip().split(" (")[0].rstrip(":")
            sections[current] = [] if line.rstrip().endswith(":") else [line.strip()]
        elif current:
            sections[current].append(line.strip())
    return sections


def listed_once(report, checked, display=str):
    """Problems if a re-checked file is not named exactly once as re-checked in an --explain report. (A file can
    also be named as the origin of a split or merge, or as a changed input: those are not counts of re-checked
    files.)"""
    if "more (--verbose" in report or " were re-checked" not in report:
        return []  # shortened lists name only some files; "all files were checked" names none
    sections = report_sections(report)
    named = [line.split(" (its last check")[0] for line in sections.get("re-checked in place", [])
             if not line.endswith(":")]
    for line in sections.get("pages at new paths", []):
        if line.startswith("split"):
            named += re.findall(r"(\S+) \(about \d+% of it\)", line.split("  into ", 1)[1])
        else:
            match = re.match(r"(?:moved|merged|unclear|new)\s+(.+?)(?:  |$)", line)
            named += match[1].split(" and ") if match else []
    return [f"{display(f)} named {named.count(display(f))} times as re-checked"
            for f in checked if named.count(display(f)) != 1]


def findings(result):
    return [line for line in result.stdout.splitlines() if not line.startswith(("ok:", "warning:"))]


class Step:
    def __init__(self, title, change, rechecked, broken=(), fixed=(), note=None, needs=None, explains=()):
        self.title, self.change = title, change
        self.expected = rechecked if isinstance(rechecked, int) else sorted(rechecked)  # files, or how many
        self.broken, self.fixed, self.note, self.explains = broken, fixed, note, explains
        self.needs = needs  # "symlinks" or "signals": skipped where the platform lacks them


def overlap_checks(ws, old_quote):
    """Step 6: check A has read lesson m03 through its old link when the link is replaced; check B then runs to
    the end. Returns the problems found (empty if A and B behaved as required)."""
    a, resume = ws.start_a("after-check:main-m03-l01.md")
    ws.relink(LESSON_M03, ws.brain / "raw/_captures/2026-03/m03-l01.md")  # the re-recorded lesson
    b = ws.run()
    resume.touch()
    a_out, a_err = a.communicate(timeout=60)
    problems = []
    broken = f"quote not at 0:00 in raw/main/m03/l01: \"{old_quote}\""
    if any(broken in line for line in a_out.splitlines()):
        problems.append("check A should report the lesson as it read it (before the link changed)")
    if not any(broken in line for line in b.stdout.splitlines()):
        problems.append("check B should report the broken quote")
    if "changed while being checked" not in a_err or "main-m03-l01.md" not in a_err:
        problems.append("check A should warn that main-m03-l01.md changed during its run")
    ws.notes.append(f"check A (paused mid-run): {len(findings(subprocess.CompletedProcess([], 0, a_out)))} errors, "
                    "warned about main-m03-l01.md; check B: "
                    f"{len(findings(b))} errors")
    return problems


def interrupted_save(ws, pause, stop, edit, then=None):
    """Check A re-checks the card and is stopped while saving the cache. Check B, with results of its own to save
    (the card too, or the file changed by `then`), waits for the lock and must then finish promptly with the full
    check's output. A run with nothing to save never takes the lock."""
    ws.edit("brain.md", *edit)
    a, resume = ws.start_a(pause)
    if then:
        then()
    problems = []
    if ws.lock_is_free():
        problems.append("check A should hold the cache lock while it saves")
    held = ws.leftovers()  # before-flush: A's temporary file
    b = subprocess.Popen(ws.command(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    time.sleep(1.5)  # B re-checks one page in well under a second, then waits for the lock
    if b.poll() is not None:
        problems.append("check B finished while A held the lock")
    if stop == "kill":
        a.kill()  # SIGKILL / TerminateProcess: no cleanup code runs in A
    else:
        a.send_signal(signal.SIGINT)  # Ctrl+C
    stopped = time.time()
    try:
        b_out, b_err = b.communicate(timeout=30)
    except subprocess.TimeoutExpired:
        b.kill()
        resume.touch()
        return problems + ["check B was still waiting 30 s after A stopped (stuck lock)"]
    waited = time.time() - stopped
    a.communicate(timeout=30)
    resume.touch()
    full = ws.run(incremental=False)
    if (b.returncode, b_out) != (full.returncode, full.stdout):
        problems.append("check B's output differs from the full check")
    if "could not save cache" in b_err:
        problems.append("check B could not save the cache: " + b_err)
    state = f"with its new cache in {held[0]}, not yet in place" if held else "after replacing the cache"
    ws.notes.append(f"A held the lock {state}; B waited, then finished {waited:.2f} s after A was "
                    f"{'killed' if stop == 'kill' else 'interrupted'} (exit {b.returncode}, as the full check)")
    return problems


def steps(ws, symlinks):
    old_quote, new_quote = "Review your notes every Sunday.", "Review your notes every Saturday."
    capture_2026 = "raw/_captures/2026-03/m03-l01.md"
    download = ws.root / "downloads/m03-l01.md"

    def rename_glossary():
        ws.move("wiki/glossary/streak.md", "wiki/glossary/practice-streak.md")

    def move_capture():
        ws.move("raw/main/m01/l02.md", "raw/main/m02/l01.md")

    def update_citations():
        for page in ("wiki/sources/main-m01-l02.md", "wiki/glossary/practice-streak.md"):
            ws.edit(page, "raw/main/m01/l02", "raw/main/m02/l01")
        ws.edit("wiki/sources/main-m01-l02.md", "module: Foundations", "module: Habits")
        ws.move("wiki/sources/main-m01-l02.md", "wiki/sources/main-m02-l01.md")

    def rerecord_lesson_during_overlapping_checks():  # noqa: E306
        ws.write(capture_2026, (ws.brain / "raw/_captures/2026-01/m03-l01.md").read_text(encoding="utf-8")
                 .replace(old_quote, new_quote))
        ws.edit("wiki/sources/main-m03-l01.md", "updated: 2026-01-01", "updated: 2026-03-01")
        ws.run()  # the page edit is picked up; now both checks start from the same cache
        ws.edit("wiki/sources/main-m03-l01.md", "# Weekly Review", "# Weekly Review (2026)")
        return overlap_checks(ws, old_quote)

    def link_to_download():
        download.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ws.brain / capture_2026, download)  # identical bytes, outside raw/
        ws.relink(LESSON_M03, download)

    def fix_link_and_quotes():
        ws.relink(LESSON_M03, ws.brain / capture_2026)
        for page in ("wiki/methods/practice-habits.md", "wiki/sources/main-m03-l01.md"):  # moved in step 1
            ws.edit(page, old_quote, new_quote)

    m03_pages = ["wiki/methods/practice-habits.md", "wiki/sources/main-m03-l01.md"]
    not_found = "raw file not found: raw/main/m01/l02"
    return [
        Step("Move a topic page to methods/ (bytes unchanged)",
             lambda: ws.move("wiki/topics/practice-habits.md", "wiki/methods/practice-habits.md"),
             ["brain.md", "wiki/methods/practice-habits.md"], explains=[
                 "moved    wiki/methods/practice-habits.md  from wiki/topics/practice-habits.md (content unchanged)",
                 "[1] the list of wiki pages: 1 added, 1 removed (see below)\n  re-checked in place"
                 " (each file once, with all its reasons):\n    [1]:\n      brain.md"]),
        Step("Rename the streak glossary page; the card still links [[streak]]", rename_glossary,
             ["brain.md", "wiki/glossary/practice-streak.md"], broken=["unresolved wikilink: [[streak]]"],
             explains=["moved    wiki/glossary/practice-streak.md  from wiki/glossary/streak.md (content unchanged)"]),
        Step("Update the card's link to [[practice-streak]]",
             lambda: ws.edit("brain.md", "[[streak]]", "[[practice-streak]]"),
             ["brain.md"], fixed=["unresolved wikilink"],
             explains=["    own edit:\n      brain.md"]),
        Step("Move lesson m01/l02 to m02/l01 (bytes unchanged)", move_capture,
             ["wiki/glossary/practice-streak.md", "wiki/sources/main-m01-l02.md"], broken=[not_found], explains=[
                 "[1] raw/main/m01/l02.md: no longer exists (its content is now at raw/main/m02/l01.md)"]),
        Step("Update its citations and rename the source page", update_citations,
             ["brain.md", "wiki/glossary/practice-streak.md", "wiki/sources/main-m02-l01.md"], fixed=[not_found],
             explains=["moved    wiki/sources/main-m02-l01.md  from wiki/sources/main-m01-l02.md (edited",
                       "    own edit:\n      wiki/glossary/practice-streak.md"]),
        Step("Replace lesson m03's link with a re-recording while two checks overlap",
             rerecord_lesson_during_overlapping_checks, [], broken=["quote not at 0:00 in raw/main/m03/l01"],
             needs="symlinks", explains=["nothing needed re-checking"]),
        Step("Point the link at an identical copy outside raw/", link_to_download, m03_pages,
             broken=["raw file not found: raw/main/m03/l01"], needs="symlinks", explains=[
                 "[1] raw/main/m03/l01.md: link now points to downloads/m03-l01.md (was raw/_captures/2026-03/m03-l01.md)"]),
        Step("Point it back into raw/ and update both quotes", fix_link_and_quotes, m03_pages,
             fixed=["raw/main/m03/l01"], needs="symlinks", explains=[
                 "[1] raw/main/m03/l01.md: link now points to raw/_captures/2026-03/m03-l01.md (was downloads/m03-l01.md)",
                 "    own edit and [1]:\n      wiki/methods/practice-habits.md\n      wiki/sources/main-m03-l01.md"]),
    ] + recovery_steps(ws, symlinks)


def recovery_steps(ws, symlinks):
    everything = ["brain.md", "ingest/staging/batch-001.yaml", "wiki/glossary/practice-streak.md",
                  "wiki/methods/practice-habits.md", "wiki/rules/rule-practice-daily.md",
                  "wiki/sources/main-m01-l01.md", "wiki/sources/main-m02-l01.md", "wiki/sources/main-m03-l01.md"]

    def truncate():  # as after a power cut on a file system that loses unflushed data
        data = ws.cache.read_bytes()
        ws.cache.write_bytes(data[:len(data) // 2])

    def alter():  # still valid JSON: a sync conflict or an edit by hand invents a finding
        data = ws.cache.read_bytes()
        ws.cache.write_bytes(data.replace(b'"errors":[]', b'"errors":["made-up finding"]', 1))

    def copy_from_other_brain():
        other = Workspace(ws.root / "elsewhere")
        for rel, text in FILES.items():
            other.write(rel, text)
        other.write(LESSON_M03, FILES["raw/_captures/2026-01/m03-l01.md"])
        other.run()
        shutil.copyfile(other.cache, ws.cache)

    def restore_backup():  # the cache as it was before the reorganisation began
        shutil.copyfile(ws.backup, ws.cache)

    # Moved or edited since the backup (staging in step 10); the rule, lesson 1's source page and their inputs
    # are unchanged, so their old results are still exact and are reused.
    changed_since_backup = ["brain.md", "ingest/staging/batch-001.yaml", "wiki/glossary/practice-streak.md",
                            "wiki/methods/practice-habits.md", "wiki/sources/main-m02-l01.md"]
    changed_since_backup += ["wiki/sources/main-m03-l01.md"] * symlinks
    return [
        Step("Kill check A while saving (new cache not yet in place); check B waits, then finishes",
             lambda: interrupted_save(ws, "before-flush", "kill", ("Start with", "Begin with")), [],
             explains=["nothing needed re-checking"]),
        Step("Kill check A after it replaced the cache, still holding the lock; check B finishes",
             lambda: interrupted_save(ws, "after-replace", "kill", ("Begin with", "Start with"), then=lambda: ws.edit(
                 "ingest/staging/batch-001.yaml", "concepts:", "# reviewed\nconcepts:")), []),
        Step("Press Ctrl+C in check A while it saves; check B finishes",
             lambda: interrupted_save(ws, "before-flush", "interrupt", ("Start with", "Begin with")), [],
             needs="signals"),
        Step("Truncate the cache (as after a power cut)", truncate, everything,
             explains=["all 8 files were checked: cache that is unreadable"]),
        Step("Alter the cache but keep it valid JSON (a made-up finding)", alter, everything,
             fixed=["made-up finding"], explains=["checksum mismatch"]),
        Step("Replace the cache with one copied from another brain", copy_from_other_brain, everything,
             explains=["all 8 files were checked: cache written for another brain"]),
        Step("Restore an old backup of this brain's cache (from before step 1)", restore_backup,
             changed_since_backup, explains=[
                 "moved    wiki/sources/main-m02-l01.md  from wiki/sources/main-m01-l02.md (edited; body lines unchanged); also [1]"]),
    ]


REPO = TOOLS.parent
FOWLER = "library/fowler/raw/web/00000000-the-king-s-english-part-1-chapter-1-wikisource-the-free-onli-recapture"


def messy_reorganisation(ws):
    """One editing pass over the plain-writing example brain (see the module docstring)."""
    wiki, slugs = ws.brain / "wiki", {}

    def text(rel):
        return (wiki / rel).read_text(encoding="utf-8")

    def write(rel, body):
        ws.write(f"wiki/{rel}", body)

    def remove(*rels):
        for rel in rels:
            (wiki / rel).unlink()

    def sections(body):  # frontmatter, title part, {"## heading": text}
        front, rest = re.match(r"(---\n.*?\n---\n)(.*)", body, re.S).groups()
        parts = re.split(r"(?m)^(## .*)$", rest)
        return front, parts[0], {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}

    # four similar rule pages move into rules/word-choice/ and get shorter titles
    for old, new, title in (("rule-prefer-active-voice", "active-voice", "Active voice"),
                            ("rule-prefer-concrete-words", "concrete-words", "Concrete words"),
                            ("rule-prefer-familiar-words", "familiar-words", "Familiar words"),
                            ("rule-omit-needless-words", "needless-words", "Needless words")):
        write(f"rules/word-choice/{new}.md", re.sub(r"(?m)^# .*$", f"# {title}", text(f"rules/{old}.md"), count=1))
        remove(f"rules/{old}.md")
        slugs[old] = new
    # the parallel-form rule and the parallelism glossary entry (which share half their lines) become one page
    front, head, rule = sections(text("rules/rule-preserve-parallel-form.md"))
    glossary = sections(text("glossary/parallelism.md"))[2]
    write("rules/parallel-form.md", front + head.replace("# Preserve parallel form", "# Parallel form")
          + "".join(name + body for name, body in rule.items()) + "\n## From the glossary\n" + glossary["## Key points"])
    remove("rules/rule-preserve-parallel-form.md", "glossary/parallelism.md")
    slugs["rule-preserve-parallel-form"] = slugs["parallelism"] = "parallel-form"
    # clear-prose is split into a page on sentences and a page on words
    front, head, parts = sections(text("topics/clear-prose.md"))
    points = [line for line in parts["## Key points"].splitlines() if line.startswith("- ")]
    quotes = [line for line in parts["## In their words"].splitlines() if line.startswith(">")]
    write("topics/clear-prose-sentences.md", front + "\n# Clear sentences\n\n## Key points\n\n" + "\n".join(points[:2])
          + "\n\n## In their words\n\n" + "\n\n".join(quotes[:3]) + "\n")
    write("topics/clear-prose-words.md", front + "\n# Clear words\n\n## Key points\n\n" + points[2]
          + "\n\n## In their words\n\n" + "\n\n".join(quotes[3:]) + "\n\n## Related\n" + parts["## Related"]
          + "## Sources\n" + parts["## Sources"])
    remove("topics/clear-prose.md")
    slugs["clear-prose"] = "clear-prose-sentences"
    # two glossary entries merge into one
    _, _, wordiness = sections(text("glossary/circumlocution.md"))
    front, _, concrete = sections(text("glossary/concrete-language.md"))
    write("glossary/plain-diction.md", front + "\n# Plain diction\n\n" + "".join(n + b for n, b in concrete.items())
          + "\n## Wordiness\n" + "".join(n.replace("## ", "### ") + b for n, b in wordiness.items()))
    remove("glossary/circumlocution.md", "glossary/concrete-language.md")
    slugs["circumlocution"] = slugs["concrete-language"] = "plain-diction"
    # revision-pass moves into methods/revision/, but a copy is left behind in drafts/
    body = text("methods/revision-pass.md")
    write("methods/revision/pass.md", body)
    write("drafts/revision-pass.md", body)
    remove("methods/revision-pass.md")
    slugs["revision-pass"] = "pass"
    # a topic page that cites Fowler is edited in place
    write("topics/diction-and-register.md", re.sub(r"(?m)^# (.*)$", r"# \1 (revised)", text("topics/diction-and-register.md"), count=1))
    # links to the moved pages are updated everywhere
    for path in [*wiki.rglob("*.md"), ws.brain / "brain.md"]:
        body = path.read_text(encoding="utf-8")
        updated = re.sub(r"\[\[(" + "|".join(slugs) + r")(\||\]\])", lambda m: f"[[{slugs[m[1]]}{m[2]}", body)
        if updated != body:
            path.write_text(updated, encoding="utf-8", newline="\n")
    # meanwhile the Fowler chapter most of these pages cite is re-captured, and its path becomes a link to the capture
    old, new = ws.root / f"{FOWLER}-20261120.md", ws.root / f"{FOWLER}-20261201.md"
    new.write_text(re.sub(r"(?m)^captured: .*$", "captured: 2026-12-01", old.read_text(encoding="utf-8"), count=1),
                   encoding="utf-8", newline="\n")
    link = old.with_name(old.name + ".new")
    link.symlink_to(new.name)
    os.replace(link, old)


def messy_steps(ws):
    fowler = FOWLER.rsplit("/", 1)[1]
    return [
        Step("Check a copy of the example brain (plain-writing) for the first time", lambda: None, 45,
             explains=["all 45 files were checked: there was no cache yet"]),
        Step("In one pass: move 4 similar rule pages, merge 2 pairs, split 1, leave a copy behind, edit in place; "
             "meanwhile the Fowler capture they cite is re-pointed", lambda: messy_reorganisation(ws), 34,
             needs="symlinks", explains=[
                 f"[1] {FOWLER}-20261120.md: is now a link to {fowler}-20261201.md (was a regular file); content changed",
                 "[2] the list of wiki pages: 10 added, 10 removed (see below)",
                 "    own edit and [1]:\n      wiki/debates/debate-economy-and-beauty.md",
                 "    [2]:\n      brain.md",
                 *[f"moved    wiki/rules/word-choice/{new}.md  from wiki/rules/{old}.md (edited, about {kept} of its lines kept)"
                   for new, old, kept in (("active-voice", "rule-prefer-active-voice", "95%"),
                                          ("concrete-words", "rule-prefer-concrete-words", "90%"),
                                          ("familiar-words", "rule-prefer-familiar-words", "90%"),
                                          ("needless-words", "rule-omit-needless-words", "95%"))],
                 "merged   wiki/rules/parallel-form.md  from wiki/rules/rule-preserve-parallel-form.md (about 75% of the "
                 "result) and wiki/glossary/parallelism.md (about 50% of the result); the merged pages already shared "
                 "about 55% of their lines",
                 "merged   wiki/glossary/plain-diction.md  from wiki/glossary/circumlocution.md (about 60% of the result) "
                 "and wiki/glossary/concrete-language.md (about 55% of the result); the merged pages already shared "
                 "about 35% of their lines; also [1]",
                 "split    wiki/topics/clear-prose.md  into wiki/topics/clear-prose-sentences.md (about 60% of it) and "
                 "wiki/topics/clear-prose-words.md (about 40% of it); also [1]",
                 "unclear  wiki/drafts/revision-pass.md and wiki/methods/revision/pass.md  have nearly the same content "
                 "and could come from wiki/methods/revision-pass.md (about 100% of their lines); any of them could be "
                 "the moved page, the others copies"]),
    ]


def can_symlink(root):
    try:
        (root / "probe-link").symlink_to(root)
        (root / "probe-link").unlink()
        return True
    except OSError:
        return False


def run_step(ws, step):
    problems = step.change() or []
    incremental, full = ws.run(), ws.run(incremental=False)
    if (incremental.returncode, incremental.stdout) != (full.returncode, full.stdout):
        problems.append("incremental output differs from the full check:\n"
                        f"--- incremental\n{incremental.stdout}--- full\n{full.stdout}")
    for text in step.broken:
        if not any(text in line for line in findings(full)):
            problems.append(f"expected a finding containing {text!r}")
    for text in step.fixed:
        if any(text in line for line in findings(full)):
            problems.append(f"expected no finding containing {text!r}")
    done = rechecked(incremental, ws.name)
    if (len(done) if isinstance(step.expected, int) else done) != step.expected:
        problems.append(f"re-checked {done}, expected {step.expected}")
    if "changed while being checked" in incremental.stderr:
        problems.append("a settled run should not see changes")
    explained = "\n".join(explanation(incremental))
    for text in step.explains:
        if text not in explained:
            problems.append(f"expected the explanation to contain {text!r}")
    problems += [f"explanation: {problem}" for problem in listed_once(explained, done)]
    again = ws.run()
    if rechecked(again, ws.name):
        problems.append(f"follow-up run re-checked {rechecked(again, ws.name)}")
    problems += ws.cache_problems()
    errors = len(findings(full))
    counts = re.search(r"incremental: (\d+) checked, (\d+) reused", incremental.stderr)
    total = int(counts[1]) + int(counts[2]) if counts else "?"
    summary = (f"full check: {'ok' if not errors else f'{errors} error' + 's' * (errors != 1)}; "
               f"incremental re-checked {len(done)} of {total} files")
    ws.explained = explanation(incremental)
    return problems, summary


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scratch", type=pathlib.Path, help="private scratch directory (default: system temp)")
    ap.add_argument("--keep", action="store_true", help="keep the workspace for inspection")
    ap.add_argument("--explain", action="store_true", help="print why each step's files were re-checked")
    args = ap.parse_args()
    root = pathlib.Path(tempfile.mkdtemp(prefix="reorganize-", dir=args.scratch)).resolve()
    try:
        ws = Workspace(root)
        for rel, text in FILES.items():
            ws.write(rel, text)
        symlinks = can_symlink(root)
        if symlinks:
            ws.relink(LESSON_M03, ws.brain / "raw/_captures/2026-01/m03-l01.md")
        else:
            ws.write(LESSON_M03, FILES["raw/_captures/2026-01/m03-l01.md"])
        start = ws.run()
        if start.returncode or start.stdout != ws.run(incremental=False).stdout or ws.cache_problems():
            print("FAIL: the starting brain should pass both checks and leave an intact cache:\n"
                  + start.stdout + start.stderr + "\n".join(ws.cache_problems()))
            return 1
        ws.backup = root / "cache-backup.json"
        shutil.copyfile(ws.cache, ws.backup)
        print(f"Reorganising {BRAIN} and recovering its cache: incremental check vs full check after each step\n"
              f"workspace: {root}\n")
        available = {"symlinks": symlinks, "signals": os.name != "nt", None: True}
        example = Workspace(root / "example", "plain-writing")
        shutil.copytree(REPO / "examples" / "workspace", example.root)
        plan = [(ws, step) for step in steps(ws, symlinks)] + [(example, step) for step in messy_steps(example)]
        headings = {1: "Reorganisation", 9: "\nRecovery", 16: "\nMessy reorganisation (a copy of the example brain)"}
        results = []
        for number, (ws, step) in enumerate(plan, 1):
            if number in headings:
                print(headings[number])
            if not available[step.needs]:
                results.append("SKIP")
                print(f"{number:2}. SKIP  {step.title} ({step.needs} are not available here)")
                continue
            try:
                problems, summary = run_step(ws, step)
            except Exception as e:  # report it as this step's failure and go on with the next
                problems, summary = [f"the step raised {type(e).__name__}: {e}"], "did not complete"
            results.append("FAIL" if problems else "PASS")
            print(f"{number:2}. {results[-1]}  {step.title}\n          {summary}")
            for note in ws.notes:
                print(f"          {note}")
            if args.explain:
                print("".join(f"          | {line}\n" for line in getattr(ws, "explained", [])), end="")
            ws.notes.clear()
            for problem in problems:
                print("          problem: " + problem.replace("\n", "\n          "))
        passed, failed = results.count("PASS"), results.count("FAIL")
        print(f"\n{passed} passed, {failed} failed, {results.count('SKIP')} skipped: "
              f"{'PASS' if not failed else 'FAIL'}")
        return 1 if failed else 0
    finally:
        if args.keep:
            print(f"kept {root}")
        else:
            shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
