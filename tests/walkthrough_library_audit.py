"""Walk through the library audit's repair checklist on a temporary workspace, step by step.

Run from the repository root with the project's Python (dependencies from requirements-core.txt):

    python -X utf8 -I tests/walkthrough_library_audit.py [--keep] [--quiet]

The workspace is a copy of examples/workspace in a folder whose path contains spaces (so every command's
quoting is tested), plus:
  - a second brain, `plain-writing-2`, with wiki edit protection on (the example brain has none), that shares
    captures with the example brain;
  - a small web publisher, `plain-press`, served by a local web server, so captures and recaptures run the
    real web_to_raw.py offline.
Then it breaks things: a capture both brains cite is deleted; a capture is edited after capture; a newer
capture of a strunk chapter is deleted while the older one stays; the two brains disagree about whose a
deleted capture was; both brains select an item the catalogue does not list; and a chapter is selected but
not captured yet.

The walk: audit; do each checklist step in order (commands run with bash exactly as printed; the owner's
own actions, such as editing a page or deciding, are done by this script and described); audit again after
every step and show what cleared and what still needs attention; at a checkpoint, follow the new checklist.
The only placeholder filled in is <draft.md> (the draft file of an edited page). Every audit run is checked
to leave the workspace unchanged. Exit code 0 when the workspace ends clean and every check passed.
"""
import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import library_raw as lr  # noqa: E402  (setup only: an older capture written the way a capture tool writes it)
import yaml  # noqa: E402

EXAMPLE = REPO / "examples" / "workspace"
BRAIN1, BRAIN2 = "plain-writing", "plain-writing-2"
RULES = "web-the-elements-of-style-rules-wikisource-the-free-online-libra"
RULES_FILE = f"library/strunk/raw/web/00000000-{RULES[4:]}.md"
RULES_NEWER = f"library/strunk/raw/web/00000000-{RULES[4:]}-recapture-20270101.md"
PAGES = {  # the plain-press site: path -> (title, paragraphs)
    "/guide": ("Guide", ["Plain words carry meaning to the reader without delay.",
                         "A short sentence keeps one idea in view at a time."]),
    "/notes": ("Notes", ["Revise for the reader, not for the writer.",
                         "Cut every word that does no work in the sentence."]),
    "/appendix": ("Appendix", ["A list of common wordy phrases follows.",
                               "Use the short form whenever the meaning stays the same."]),
    "/reference": ("Reference", ["Look words up before you use them in print.",
                                 "A dictionary settles most questions of usage."]),
    "/new-chapter": ("New Chapter", ["Every chapter should begin with its main point.",
                                     "Details follow the point they support."]),
}
PRESS = "library/plain-press/raw/web"


class Site(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        title, paragraphs = PAGES.get(self.path, (None, None))
        if title is None:
            self.send_response(404)
            self.end_headers()
            return
        body = (f"<html><head><title>{title}</title></head><body><article><h1>{title}</h1>"
                + "".join(f"<p>{p}</p>" for p in paragraphs) + "</article></body></html>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Walk:
    def __init__(self, root, quiet=False):
        self.root = root
        self.ws = root / "audit walkthrough" / "my workspace"
        self.drafts = root / "drafts"
        self.outside = root / "moved out of the library"
        self.quiet = quiet
        self.passed = self.failed = 0
        self.failures = []
        self.captures = {}  # source -> how many times the walk captured it

    # --- reporting --------------------------------------------------------------------------------

    def say(self, text=""):
        print(text)

    def check(self, label, ok, detail=""):
        ok = bool(ok)
        self.passed += ok
        self.failed += not ok
        print(f"      {'PASS' if ok else 'FAIL'}  {label}")
        if not ok:
            self.failures.append(label)
            if detail:
                print(f"            {detail}")
        return ok

    # --- running things ---------------------------------------------------------------------------

    def tool(self, *args):
        """Run a repository tool (setup and the owner's own actions)."""
        return subprocess.run([sys.executable, "-X", "utf8", "-I", *map(str, args)], cwd=REPO, capture_output=True,
                              text=True, encoding="utf-8")

    def shell(self, cmd):
        """Run a checklist command exactly as printed (bash parses the quoting), with the project's Python."""
        line = cmd.replace("python -X utf8 -I ", f"{shlex.quote(sys.executable)} -X utf8 -I ", 1)
        return subprocess.run(["bash", "-c", line], cwd=REPO, capture_output=True, text=True, encoding="utf-8")

    def fingerprint(self):
        state = {}
        for directory, folders, files in os.walk(self.ws):
            for name in folders + files:
                path = Path(directory) / name
                info = path.lstat()
                state[path.relative_to(self.ws).as_posix()] = (
                    hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "folder", info.st_mtime_ns)
        return state

    def audit(self):
        before = self.fingerprint()
        result = self.tool(REPO / "tools" / "library_audit.py", "--workspace", self.ws, "--json")
        same = self.fingerprint() == before
        if not same:
            self.check("the audit itself changed nothing in the workspace", False)
        return result.returncode, json.loads(result.stdout)

    # --- the workspace ------------------------------------------------------------------------------

    def setup(self, port):
        shutil.copytree(EXAMPLE, self.ws)
        press = self.ws / "library" / "plain-press"
        press.mkdir(parents=True)
        (press / "sources.yaml").write_text(
            "publisher: plain-press\ndisplay_name: Plain Press\ndefault_speaker: Pat Plain\nsources:\n"
            f"- id: plain-press-site\n  type: blog\n  url: http://127.0.0.1:{port}/\n  format: solo\n  refresh: never\n"
            "  last_crawled: null\n", encoding="utf-8")
        urls = [f"http://127.0.0.1:{port}{p}" for p in ("/guide", "/notes", "/appendix", "/reference")]
        result = self.tool(REPO / "tools" / "web_to_raw.py", "--workspace", self.ws, "fetch", "plain-press",
                           "--urls", *urls)
        assert result.returncode == 0, result.stderr
        PAGES["/guide"] = ("Guide", ["Plain words carry meaning to the reader without delay.",
                                     "A short sentence keeps a single idea in view at a time."])
        result = self.tool(REPO / "tools" / "web_to_raw.py", "--workspace", self.ws, "fetch", "plain-press", "--items",
                           "web-guide", "--recapture")  # the site revised the guide: a dated recapture
        assert result.returncode == 0, result.stderr
        self.guide_recapture = next((self.ws / PRESS).glob("00000000-guide-recapture-*.md")).relative_to(self.ws).as_posix()
        lr.init(self.ws)
        lr.merge_catalogue("plain-press", [{"id": "web-new-chapter", "kind": "post", "title": "New Chapter",
                                            "url": f"http://127.0.0.1:{port}/new-chapter", "source": "plain-press-site"}])
        # A newer capture of the Rules chapter, written the way a recapture writes it (it supersedes the older).
        older = (self.ws / RULES_FILE).read_text(encoding="utf-8")
        front, body = older.split("\n---\n", 1)
        lr.write_raw(self.ws / RULES_NEWER, {**yaml.safe_load(front.removeprefix("---\n")),
                                             "supersedes": Path(RULES_FILE).name, "captured": "2027-01-01"}, body)
        self.second_brain()
        self.cite_press_in_example()
        result = self.tool(REPO / "tools" / "raw_guard.py", "--workspace", self.ws, "record", "--init")
        assert result.returncode == 0, result.stderr
        result = self.tool(REPO / "tools" / "wiki_edits.py", "--brain", self.ws / BRAIN2, "record", "--init")
        assert result.returncode == 0, result.stderr

    def second_brain(self):
        brain = self.ws / BRAIN2
        (brain / "wiki" / "topics").mkdir(parents=True)
        (brain / "wiki" / "sources").mkdir(parents=True)
        (brain / "brain.md").write_text(
            f"---\nname: {BRAIN2}\ndisplay_name: Plain Writing 2\nkind: topic\nstatus: ready\n"
            "experts:\n- William Strunk Jr.\n- Pat Plain\nevidence_types:\n- practitioner\n---\n\n"
            "# Plain Writing 2\n\nA second brain sharing the library's captures.\n", encoding="utf-8")
        (brain / "selection.yaml").write_text(
            f"brain: {BRAIN2}\ntriage_version: 1\nitems:\n"
            f"- item: strunk/{RULES}\n  tier: A\n- item: plain-press/web-guide\n  tier: A\n"
            "- item: plain-press/web-notes\n  tier: A\n- item: plain-press/web-appendix\n  tier: A\n"
            "- item: plain-press/web-reference\n  tier: A\n", encoding="utf-8")
        (brain / "wiki" / "topics" / "plain-practice.md").write_text(topic_page(
            "Plain practice", [
                ("Short sentences keep a single idea in view.", self.guide_recapture[:-3], 3),
                ("Revising for the reader comes first.", f"{PRESS}/00000000-notes", 2),
                ("Parallel form suits parallel ideas.", RULES_NEWER[:-3], 28),
            ], quotes=[("Plain words carry meaning to the reader without delay.", "Pat Plain",
                        self.guide_recapture[:-3], 2),
                       ("Revise for the reader, not for the writer.", "Pat Plain", f"{PRESS}/00000000-notes", 2)]),
            encoding="utf-8")
        (brain / "wiki" / "sources" / "plain-press-appendix.md").write_text(source_page(
            "Appendix notes", "plain-press", "plain-press/web-appendix", f"{PRESS}/00000000-appendix",
            "A list of common wordy phrases follows.", "Pat Plain"), encoding="utf-8")

    def cite_press_in_example(self):
        brain = self.ws / BRAIN1
        (brain / "wiki" / "topics" / "press-practice.md").write_text(topic_page(
            "Press practice", [("Plain words reach the reader without delay.", f"{PRESS}/00000000-guide", 2)],
            quotes=[("Use the short form whenever the meaning stays the same.", "Pat Plain",
                     f"{PRESS}/00000000-appendix", 3)]), encoding="utf-8")
        (brain / "wiki" / "sources" / "plain-press-appendix.md").write_text(source_page(
            "Appendix", "plain-press", "plain-press/web-appendix", f"{PRESS}/00000000-appendix",
            "A list of common wordy phrases follows.", "Pat Plain"), encoding="utf-8")
        with open(brain / "selection.yaml", "a", encoding="utf-8") as handle:
            handle.write("- item: plain-press/web-guide\n  tier: A\n  why: walkthrough\n"
                         "- item: plain-press/web-appendix\n  tier: A\n  why: walkthrough\n")


def topic_page(title, points, quotes=()):
    cited = sorted({f"{path}.md" for _, path, _ in points} | {f"{path}.md" for *_, path, _ in quotes})
    lines = ["---", "type: topic", "sources:", *[f"- {c}" for c in cited], "updated: '2027-01-01'", "---", "",
             f"# {title}", "", "## Key points", ""]
    lines += [f"- {text} ([[{path}]] @ ¶{n})" for text, path, n in points]
    if quotes:
        lines += ["", "## Quotes", ""]
        lines += [f'> "{text}" — {speaker} ([[{path}]] @ ¶{n})' for text, speaker, path, n in quotes]
    return "\n".join(lines) + "\n"


def source_page(title, publisher, item, path, claim, speaker):
    return "\n".join([
        "---", "type: source", "sources:", f"- {path}.md", "updated: '2027-01-01'", f"publisher: {publisher}",
        f"item: {item}", "url: http://127.0.0.1/", f"title: {title}", "evidence: practitioner", "freshness: evergreen",
        "---", "", f"# {title}", "", "## Key claims", "", f"- {claim} ([[{path}]] @ ¶2)", ""])


# --- breaking things ------------------------------------------------------------------------------

def break_workspace(walk):
    ws = walk.ws
    (ws / PRESS / "00000000-guide.md").unlink()                          # 1. both captures of the guide:
    (ws / walk.guide_recapture).unlink()                                 #    each brain cites a different one
    with open(ws / PRESS / "00000000-notes.md", "a", encoding="utf-8") as handle:  # 2. edited after capture,
        handle.write("\n**[¶4]** A line added by hand.\n")                           # and the site has since
    PAGES["/notes"] = ("Notes", ["Revise for your reader, not for the writer.",      # revised the page: its
                                 "Cut every word that does no work in the sentence."])  # recapture words a quote differently
    (ws / RULES_NEWER).unlink()                                          # 3. newer capture gone, older stays
    page = "wiki/sources/plain-press-appendix.md"                        # 4. the brains come to disagree whose
    text = (ws / BRAIN2 / page).read_text(encoding="utf-8").replace(    #    a capture was (a registered edit,
        "plain-press/web-appendix", "plain-press/web-reference")          #    like an agent pass), then it is
    walk.protected_write(BRAIN2, page, text)                             #    deleted
    (ws / PRESS / "00000000-appendix.md").unlink()
    for brain in (BRAIN1, BRAIN2):                                       # 5. an item no catalogue lists
        with open(ws / brain / "selection.yaml", "a", encoding="utf-8") as handle:
            handle.write("- item: plain-press/web-ghost\n  tier: A\n")
    with open(ws / BRAIN2 / "selection.yaml", "a", encoding="utf-8") as handle:  # 6. selected, not captured
        handle.write("- item: plain-press/web-new-chapter\n  tier: B\n")


# --- the owner's own actions ------------------------------------------------------------------------

def protected_write(self, brain, page, text, commands=None, leave_open=False):
    """Edit a page of a brain with wiki edit protection through an edit pass: begin, write from a draft,
    close with build_wiki_index.py (unless left open for the checklist to close). With `commands` (a checklist
    step's), those exact commands are run."""
    self.drafts.mkdir(parents=True, exist_ok=True)
    draft = self.drafts / f"{brain} {Path(page).name}"
    draft.write_text(text, encoding="utf-8")
    brain_dir = self.ws / brain
    begin = f"python -X utf8 -I tools/wiki_edits.py --brain {shlex.quote(str(brain_dir))} begin"
    write = (f"python -X utf8 -I tools/wiki_edits.py --brain {shlex.quote(str(brain_dir))} write {page} "
             f"--from <draft.md>")
    close = f"python -X utf8 -I tools/build_wiki_index.py --brain {shlex.quote(str(brain_dir))}"
    in_pass = (brain_dir / "wiki" / ".agent-pass.json").is_file()
    default = ([] if in_pass else [begin]) + [write] + ([] if leave_open else [close])
    for cmd in (default if commands is None else commands):
        if "<draft.md>" in cmd:
            cmd = cmd.replace("<draft.md>", shlex.quote(str(draft)))
        result = self.shell(cmd)
        self.say(f"        $ {cmd.replace(str(self.ws), '<ws>').replace(str(self.drafts), '<drafts>')}")
        self.say(f"          exit {result.returncode}: {(result.stdout.strip().splitlines() or [''])[-1][:100]}")
        if result.returncode:
            raise RuntimeError(f"{cmd}: {result.stderr or result.stdout}")


Walk.protected_write = protected_write


def edit_page(walk, brain, page, transform, step=None, leave_open=False):
    """The owner edits a page: in an edit pass when the brain has edit protection, directly otherwise."""
    path = walk.ws / brain / page
    text = transform(path.read_text(encoding="utf-8"))
    if (walk.ws / brain / "wiki" / ".agent-baseline.json").is_file():
        if step is None:  # a decision: write into the pass the checklist began (closed by its close step)
            walk.protected_write(brain, page, text, leave_open=leave_open)
        else:  # the checklist's own commands for this page, as printed (a stray begin would fail here)
            mine = [c for c in step["commands"] if f" write {page} " in c or " write " not in c]
            walk.protected_write(brain, page, text, commands=mine)
    else:
        path.write_text(text, encoding="utf-8")


def do_decide(walk, step):
    text = step["do"]
    owner = re.match(r"Decide whose capture (\S+) was", text)
    if owner:
        missing = owner.group(1)
        name = Path(missing).name
        log = (walk.ws / "library" / "plain-press" / "crawl-log.md").read_text(encoding="utf-8")
        written = [line for line in log.splitlines() if f"fetched: {missing}" in line]
        catalogue = {row.split("\t")[0]: row.split("\t") for row in
                     (walk.ws / "library" / "plain-press" / "catalogue.tsv").read_text(encoding="utf-8").splitlines()[1:]}
        item = next(f"plain-press/{i}" for i, row in catalogue.items() if name == f"00000000-{i[4:]}.md")
        walk.say(f"      the owner reads library/plain-press/crawl-log.md: \"{written[0].strip()[:90]}...\"")
        walk.say(f"      that file is {item}'s capture (its catalogue title makes that file name); the claims "
                 "that say otherwise are corrected:")
        for fact in step["details"]:
            source, claimed = fact.rsplit(" says ", 1)
            if claimed != item and source != "file name":
                brain, page = source.split(" ", 1)
                edit_page(walk, brain, page, lambda t: t.replace(f"item: {claimed}", f"item: {item}"), leave_open=True)
                protected = (walk.ws / brain / "wiki" / ".agent-pass.json").is_file()
                walk.say(f"        {brain} {page}: item {claimed} -> {item}"
                         + (" (written in an edit pass left open: the page cites a capture not yet back)"
                            if protected else ""))
        return True
    rehash = re.match(r"(\S+) differs from its recorded hash, but the crawl log shows", text)
    if rehash:
        walk.say(f"      the owner checks: {rehash.group(1)} is the capture an earlier step wrote, and nothing has "
                 "edited it since, so its hash can be re-recorded (the record step)")
        return True
    unknown = re.match(r"(\S+): .* is not in library/", text)
    if unknown:
        address = unknown.group(1)
        walk.say(f"      the owner decides {address} was a mistake and removes it where it is named:")
        for fact in step["details"]:
            brain, where = fact.split(": ", 1)
            if where.startswith("selection.yaml"):
                path = walk.ws / brain / "selection.yaml"
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                data["items"] = [i for i in data["items"] if i.get("item") != address]
                path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
                walk.say(f"        {brain}/selection.yaml: removed {address}")
        return True
    return False


def do_step(walk, step):
    """Do one checklist step; True when it was done (an unknown kind of decision is reported, not guessed)."""
    kind = step["kind"]
    if kind == "decide":
        return do_decide(walk, step)
    if kind == "move":
        source = re.match(r"Move (\S+) out of library/", step["do"]).group(1)
        walk.outside.mkdir(parents=True, exist_ok=True)
        shutil.move(str(walk.ws / source), str(walk.outside / Path(source).name))
        walk.say(f"      moved {source} out of the workspace")
        return True
    if kind == "edit":
        brain = step["brains"][0]
        for change in step["changes"]:
            old, new = change["from"], change["to"]
            edit_page(walk, brain, change["page"],
                      lambda t: t.replace(f"[[{old[:-3]}]]", f"[[{new[:-3]}]]").replace(f"- {old}\n", f"- {new}\n"),
                      step=step)
            walk.say(f"      {brain} {change['page']}: citations of {Path(old).name} -> {Path(new).name}")
        return True
    for cmd in step["commands"]:
        leftover = re.findall(r"<[\w.-]+>", cmd)
        if not walk.check(f"{step['id']} command has no placeholder to guess", not leftover, cmd):
            return False
        result = walk.shell(cmd)
        lines = result.stdout.strip().splitlines()
        walk.say(f"      $ {cmd.replace(str(walk.ws), '<ws>')}")
        if kind == "requote":
            for line in lines:
                walk.say(f"        {line.replace(str(walk.ws), '<ws>')[:150]}")
            walk.say(f"        exit {result.returncode}" + ("" if lines else ": nothing to re-anchor, the quotes match"))
        else:
            walk.say(f"        exit {result.returncode}: {(lines or [''])[-1][:110]}")
        if kind == "capture":
            source = cmd.split(" fetch ", 1)[1].split(" --items ")
            key = (source[0].split()[0], source[1].split()[0])
            walk.captures[key] = walk.captures.get(key, 0) + 1
        ok = result.returncode == 0 or (kind in ("checkpoint", "audit", "quiet") and result.returncode in (1, 2))
        walk.check(f"{step['id']} {kind} command ran as printed", ok, (result.stderr or result.stdout)[-400:])
    return True


# --- the walk --------------------------------------------------------------------------------------

def key_of(entry):
    return (entry.get("code") or f"could-not-check:{entry.get('reason')}", entry.get("path") or entry.get("item"))


def describe(entry):
    code, subject = key_of(entry)
    return f"{code} {subject}"


def show_state(walk, before, after, code):
    cleared = [e for e in before["findings"] + before["unchecked"]
               if key_of(e) not in {key_of(x) for x in after["findings"] + after["unchecked"]}]
    new = [e for e in after["findings"] + after["unchecked"]
           if key_of(e) not in {key_of(x) for x in before["findings"] + before["unchecked"]}]
    for e in cleared:
        walk.say(f"      cleared: {describe(e)}")
    for e in new:
        walk.say(f"      now shown: {describe(e)} ({e.get('severity') or e.get('reason')})")
    s = after["summary"]
    left = [f"{s['confirmed_problems']} confirmed", f"{s['open_questions']} open", f"{s['warning']} warnings",
            f"{s['pending']} pending"]
    walk.say(f"      audit: exit {code}, {after['summary']['status']}; still needs attention: {', '.join(left)}")
    return cleared


def print_checklist(walk, report, title):
    walk.say(f"\n{title}: {len(report['checklist'])} repair steps, {len(report['next_work'])} next work")
    for step in report["checklist"] + report["next_work"]:
        waits = f" (after {', '.join(step['after'])})" if step["after"] else ""
        walk.say(f"  [ ] {step['id']} {step['kind'].upper()}: {step['do'][:120]}{waits}")


def walk_through(walk):
    code, report = walk.audit()
    walk.say(f"\nBefore any damage: exit {code}, {report['summary']['status']} "
             f"({'; '.join(describe(f) for f in report['findings']) or 'no findings'})")
    break_workspace(walk)
    code, report = walk.audit()
    walk.say(f"After the damage: exit {code}, {report['summary']['status']}, "
             f"{report['summary']['confirmed_problems']} confirmed problems, "
             f"{report['summary']['open_questions']} open questions, {report['summary']['pending']} pending")
    for e in report["findings"] + report["unchecked"]:
        walk.say(f"  {e['id']} {describe(e)} ({e.get('severity') or e.get('reason')})")
    walk.check("the damaged workspace has confirmed problems to repair", report["summary"]["confirmed_problems"] >= 4)
    text = walk.tool(REPO / "tools" / "library_audit.py", "--workspace", walk.ws).stdout
    walk.check("the text report shows the same checklist", all(f"[ ] {s['id']} {s['kind'].upper()}: {s['do']}" in text
                                                            for s in report["checklist"]))
    walk.check("before the ownership decision, the disputed appendix is not captured (that would be a guess)",
               not [s for s in report["checklist"] if s["kind"] == "capture" and "web-appendix" in s["do"]])
    guide = [s for s in report["checklist"] if s["kind"] == "capture" and "web-guide" in s["do"]]
    walk.check("the guide's two deleted captures (one per brain) are captured by one step",
               len(guide) == 1 and len(guide[0]["fixes"]) == 2 and guide[0]["brains"] == [BRAIN1, BRAIN2],
               json.dumps(guide)[:300])
    rounds = 0
    while report["checklist"] and rounds < 6:
        rounds += 1
        print_checklist(walk, report, f"Checklist, round {rounds}")
        switch = False
        for step in report["checklist"]:
            walk.say(f"\n  {step['id']} {step['kind'].upper()}: {step['do'][:150]}")
            try:
                done = do_step(walk, step)
            except Exception as exc:  # a step that fails as printed is a failed check, not a crash
                walk.check(f"{step['id']} {step['kind']} works as printed", False, f"{type(exc).__name__}: {exc}"[:400])
                return walk.audit()
            if not done:
                walk.check(f"{step['id']} is an action the walkthrough knows how to take", False, step["do"])
                return walk.audit()
            code, after = walk.audit()
            show_state(walk, report, after, code)
            report_before, report = report, after
            if step["kind"] in ("checkpoint", "quiet", "audit"):
                switch = True
                break
            report = {**report, "checklist": report_before["checklist"]}  # keep following this checklist
        if not switch:
            break
        code, report = walk.audit()
    walk.check("the repair checklist was finished in a few rounds", not report["checklist"], f"{rounds} rounds")
    print_checklist(walk, report, "Next work")
    for step in report["next_work"]:
        walk.say(f"\n  {step['id']} {step['kind'].upper()}: {step['do'][:150]}")
        do_step(walk, step)
        code, after = walk.audit()
        show_state(walk, report, after, code)
        report = after
    return code, report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--keep", action="store_true", help="keep the temporary workspace")
    parser.add_argument("--quiet", action="store_true", help="print only checks and the summary")
    args = parser.parse_args()
    root = Path(tempfile.mkdtemp(prefix="library-audit-walkthrough-")).resolve()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    walk = Walk(root, quiet=args.quiet)
    if args.quiet:
        walk.say = lambda text="": None
    print(f"Library audit walkthrough: workspace {walk.ws}{' (kept)' if args.keep else ' (removed at the end)'}")
    try:
        walk.setup(server.server_address[1])
        code, report = walk_through(walk)
        print("\nThe end")
        checks = {b: walk.tool(REPO / "tools" / "check_wiki.py", "--brain", walk.ws / b) for b in (BRAIN1, BRAIN2)}
        for brain, result in checks.items():
            walk.check(f"{brain}: check_wiki.py passes", result.returncode == 0, result.stdout[-400:])
        walk.check("the final audit is clean (exit 0, no findings, nothing open)",
                   code == 0 and not report["findings"] and not report["unchecked"], json.dumps(report["summary"]))
        page = (walk.ws / BRAIN2 / "wiki" / "topics" / "plain-practice.md").read_text(encoding="utf-8")
        walk.check("requote.py re-anchored the quote the revised page words differently, onto the new capture",
                   '"Revise for your reader, not for the writer." — Pat Plain ([[library/plain-press/raw/web/'
                   '00000000-notes-recapture-' in page, page[-400:])
        walk.check("each source was captured once, however many brains needed it",
                   walk.captures and all(n == 1 for n in walk.captures.values()), str(walk.captures))
    finally:
        server.shutdown()
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    print(f"\nSummary: {walk.passed + walk.failed} checks, {walk.passed} passed, {walk.failed} failed")
    for label in walk.failures:
        print(f"  failed: {label}")
    print("RESULT: PASS" if not walk.failed else "RESULT: FAIL")
    return 0 if not walk.failed else 1


if __name__ == "__main__":
    sys.exit(main())
