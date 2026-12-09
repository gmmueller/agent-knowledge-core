"""End-to-end check of tools/library_audit.py on temporary copies of the bundled example workspace.

Run from the repository root with the project's Python (dependencies from requirements-core.txt):

    python -X utf8 -I tests/verify_library_audit.py [--show] [--keep]

Six cases, each in its own temporary copy of examples/workspace (capture hashes recorded first):
  1. good       the example as shipped: clean report, exit 0
  2. damaged    overlapping problems: a valid older capture with a deleted recapture, a missing capture
                that fits two items, conflicting evidence, an edited capture, a catalogue that is not
                UTF-8, broken YAML, pending work and an unrecorded capture: exit 1
  3. unreadable only an unreadable catalogue: open questions but no confirmed problem, exit 2
  4. shared     a second brain shares the library's captures: a capture both brains cite is deleted, and
                the two brains' pages disagree about whose another deleted capture was. Each problem must
                appear once, marking both brains and all their citations; the disagreement must stay
                visible; and every filtered report (per brain, per publisher, combined) must be an exact
                subset of the full report that still contains everything concerning its brains.
  5. changes    two brains share a capture and agree whose a deleted capture was; then, at exact moments of
                a real run, a brain's claim changes (after / before it was read, or during the analysis),
                the shared capture is renamed (one brain follows it) or replaced. Nothing may be confirmed
                that neither the settled state before nor the one after confirms; no owner or loss rests on
                a claim in flux; the text and JSON reports must agree; and the audit itself writes nothing.
                (These runs call main() in-process, so the change lands at an exact moment.)
  6. live       the command line in a subprocess while another thread keeps flipping the claim, then moving
                the capture back and forth, at random moments: every run must hold the same rules.

Every case runs the real command line (text, --json and --strict) and fingerprints every file and folder
(hidden ones included) before and after each run, to prove the audit changed nothing.
--show prints each text report; --keep leaves the temporary workspaces in place for inspection.
Exit code 0 when every check passes, 1 otherwise.
"""
import argparse
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from unittest.mock import patch

sys.dont_write_bytecode = True
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import library_raw as lr  # noqa: E402  (the real capture writer: records capture hashes like a crawl)
import library_audit as audit_mod  # noqa: E402  (in-process runs, to change the workspace at an exact moment)

AUDIT = REPO / "tools" / "library_audit.py"
RAW_GUARD = REPO / "tools" / "raw_guard.py"
EXAMPLE = REPO / "examples" / "workspace"
BRAIN = "plain-writing"
INTRO = "web-the-elements-of-style-introduction-wikisource-the-free-onlin"
FORM = "web-the-elements-of-style-form-wikisource-the-free-online-librar"
FOWLER = "web-the-king-s-english-part-1-chapter-1-wikisource-the-free-onli"
QUILLER = "book-on-the-art-of-writing-selected"
RECAPTURE = f"00000000-{INTRO[4:]}-recapture-20270101.md"
BRAIN2 = "plain-writing-2"
RULES = "web-the-elements-of-style-rules-wikisource-the-free-online-libra"


class Checks:
    def __init__(self):
        self.passed = self.failed = 0
        self.failures = []

    def __call__(self, label, ok, detail=""):
        ok = bool(ok)
        self.passed += ok
        self.failed += not ok
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        if not ok:
            self.failures.append(label)
            if detail:
                print(f"        {detail}")
        return ok


def fingerprint(root):
    """Path -> (sha256, size, mtime_ns) for every file, and a marker for every folder."""
    state = {}
    for directory, folders, files in os.walk(root):
        for name in folders + files:
            path = Path(directory) / name
            info = path.lstat()
            if path.is_file() and not path.is_symlink():
                state[path.relative_to(root).as_posix()] = (hashlib.sha256(path.read_bytes()).hexdigest(),
                                                            info.st_size, info.st_mtime_ns)
            else:
                state[path.relative_to(root).as_posix() + "/"] = ("folder", 0, 0)
    return state


def differences(before, after):
    changed = [p for p in before.keys() & after.keys() if before[p] != after[p]]
    return {"added": sorted(after.keys() - before.keys()), "removed": sorted(before.keys() - after.keys()),
            "changed": sorted(changed)}


def run_audit(workspace, *args):
    command = [sys.executable, "-X", "utf8", "-I", str(AUDIT), "--workspace", str(workspace), *args]
    result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", cwd=REPO)
    return result.returncode, result.stdout, result.stderr


def run_checked(check, workspace, label, *args):
    """One audit run that must leave every file and folder unchanged."""
    before = fingerprint(workspace)
    result = run_audit(workspace, *args)
    diff = differences(before, fingerprint(workspace))
    check(f"{label} run left every file and folder unchanged ({len(before)} entries compared)",
          not any(diff.values()), json.dumps(diff)[:400])
    check(f"{label} run wrote nothing to stderr", not result[2].strip(), result[2][:400])
    return result


def audit_all(check, workspace, show, name):
    """Text, JSON and --strict runs; each must leave the workspace byte-for-byte unchanged."""
    outputs = {}
    for label, args in (("text", ()), ("json", ("--json",)), ("strict", ("--strict", "--json"))):
        before = fingerprint(workspace)
        outputs[label] = run_audit(workspace, *args)
        diff = differences(before, fingerprint(workspace))
        check(f"{label} run left every file and folder unchanged ({len(before)} entries compared)",
              not any(diff.values()), json.dumps(diff)[:400])
        check(f"{label} run wrote nothing to stderr", not outputs[label][2].strip(), outputs[label][2][:400])
    if show:
        print(f"\n----- text report: {name} -----\n{outputs['text'][1]}----- end of report -----\n")
    try:
        report = json.loads(outputs["json"][1])
        check("JSON report parses", True)
    except ValueError as exc:
        check("JSON report parses", False, str(exc))
        report = None
    return outputs, report


def without_ws(report, workspace):
    """A report with its workspace path replaced by <ws>, in every form it can take: as given, JSON-escaped, and
    with forward slashes (as the checklist's commands print it)."""
    for form in (json.dumps(str(workspace))[1:-1], str(workspace), workspace.as_posix()):
        report = report.replace(form, "<ws>")
    return report


def copy_example(root, name):
    workspace = root / name
    shutil.copytree(EXAMPLE, workspace)
    subprocess.run([sys.executable, "-X", "utf8", "-I", str(RAW_GUARD), "--workspace", str(workspace),
                    "record", "--init"], check=True, capture_output=True, cwd=REPO)
    return workspace


# --- report helpers (missing entries make a check fail instead of crashing the script) ---------------

def findings(report, code, **match):
    return [f for f in report["findings"] if f["code"] == code and all(f.get(k) == v for k, v in match.items())]


def one(report, code, **match):
    hits = findings(report, code, **match)
    return hits[0] if len(hits) == 1 else {}


def dossier(report, item):
    return next((d for d in report["affected_items"] if d["item"] == item), {})


def missing(report, file):
    return next((m for m in report["missing_captures"] if m["file"] == file), {})


def sections(text):
    """Text report section title -> its lines."""
    parts, current = {}, None
    for line in text.split("\n"):
        if line and not line.startswith(" "):
            current = line.split(" (")[0].split(":")[0]
            parts[current] = []
        elif current:
            parts[current].append(line)
    return parts


HELP_CACHE = {}


def help_text(*argv):
    if argv not in HELP_CACHE:
        HELP_CACHE[argv] = subprocess.run([sys.executable, "-X", "utf8", "-I", *argv, "--help"], capture_output=True,
                                          text=True, encoding="utf-8", cwd=REPO)
    return HELP_CACHE[argv]


def command_problems(cmd):
    """Why a recommended command would not run as written (apart from its <placeholders>), or []."""
    import shlex
    parts = shlex.split(cmd)
    if parts[:4] != ["python", "-X", "utf8", "-I"] or not parts[4].startswith("tools/"):
        return [f"not a tool command line: {cmd}"]
    tool = REPO / parts[4]
    if not tool.is_file():
        return [f"no such tool: {parts[4]}"]
    args = ["x" if a.startswith("<") and a.endswith(">") else a for a in parts[5:]]
    top = help_text(str(tool)).stdout
    positional = top.split("positional arguments:", 1)[1].split("\n\n")[0] if "positional arguments:" in top else ""
    choices = next((line.strip()[1:-1].split(",") for line in positional.splitlines()
                    if line.strip().startswith("{") and line.strip().endswith("}")), None)
    split, sub_help = 0, top
    if choices:
        sub = next((n for n, a in enumerate(args) if a in choices), None)
        if sub is None:
            return [f"{cmd}: no subcommand of {choices}"]
        result = help_text(str(tool), *args[:sub + 1])
        if result.returncode:
            return [f"{cmd}: {result.stderr.strip()[-200:]}"]
        split, sub_help = sub, result.stdout
    names = lambda text: set(re.findall(r"(?<![\w-])(--[A-Za-z][\w-]*)", text))  # exact option names
    return [f"{cmd}: {option} is not an option" for n, option in enumerate(args)
            if option.startswith("--") and option not in names(top if n < split else sub_help)]


def steps_of(report, entry):
    """The checklist and next-work steps an attention entry names."""
    by_id = {s["id"]: s for s in report.get("checklist", []) + report.get("next_work", [])}
    return [by_id[i] for i in entry.get("steps", []) if i in by_id]


def check_attention(check, report, text, expect_confirmed=True):
    """What needs attention: every problem once, confirmed first, and a repair checklist whose steps are
    shared (one capture per source, one pass per brain), ordered (a step only waits for earlier steps),
    real (every command a real tool line), and the same in the text report as in the JSON."""
    attention, steps, work = report.get("attention", []), report.get("checklist", []), report.get("next_work", [])
    entries = [e for a in attention for e in a["entries"]]
    every = [f["id"] for f in report["findings"]] + [u["id"] for u in report["unchecked"]]
    check("attention: every problem and open question appears in exactly one entry",
          sorted(entries) == sorted(every), f"{len(entries)} entries for {len(every)} problems")
    groups = [a["group"] for a in attention]
    order = ["confirmed problem", "changed during the audit", "open question", "could not check", "warning",
             "pending work"]
    check("attention: confirmed problems first, then open questions, warnings and pending work",
          groups == sorted(groups, key=order.index) and (not expect_confirmed or groups[:1] == ["confirmed problem"]),
          str(groups))
    by_id = {s["id"]: s for s in steps + work}
    check("checklist: every problem names the steps that fix it, and each of those steps names it back",
          all(a["steps"] and all(set(a["entries"]) & set(by_id[i]["fixes"]) for i in a["steps"]) for a in attention))
    position = {s["id"]: n for n, s in enumerate(steps)}
    check("checklist: in order, a step only waits for steps listed before it",
          all(position[w] < position[s["id"]] for s in steps for w in s["after"]))
    captures = [c for s in steps + work if s["kind"] == "capture" for c in s["commands"]]
    check("checklist: each source is captured by one step, whichever brains need it",
          len(captures) == len(set(captures)), str(captures))
    begins = [s["brains"][0] for s in steps if s["kind"] == "begin"]
    closes = [s["brains"][0] for s in steps if s["kind"] == "close"]
    check("checklist: at most one edit pass begun and one closed per brain",
          len(begins) == len(set(begins)) and len(closes) == len(set(closes)) and set(begins) <= set(closes))
    check("checklist: decisions and checkpoints carry no repair commands (no guesses)",
          all(not s["commands"] for s in steps if s["kind"] == "decide"))
    commands = [c for s in steps + work for c in s["commands"]]
    problems = [p for c in commands for p in command_problems(c)]
    check(f"checklist: all {len(commands)} commands are real tool lines with real options",
          not problems and (commands or not attention), "; ".join(problems)[:400])
    missing = [f"{s['id']}" for s in steps + work if f"[ ] {s['id']} {s['kind'].upper()}: {s['do']}" not in text]
    missing += [c for c in commands if f"$ {c}" not in text]
    check("text: the checklist shows the same steps, in the same order, with the same commands as the JSON",
          not missing and [line.split()[2] for line in text.splitlines() if line.strip().startswith("[ ] ")]
          == [s["id"] for s in steps + work], str(missing)[:300])


def check_separation(check, report, text):
    check("every finding's certainty matches its severity (only `uncertain` findings are undecided)",
          all(f["certainty"] == ("uncertain" if f["severity"] == "uncertain" else "confirmed")
              for f in report["findings"]))
    undecided = {m["file"] for m in report["missing_captures"] if m["owner"] in ("ambiguous", "conflicting")}
    lost_evidence = [e for p in report["publishers"] for ev in p["lost_items"].values() for e in ev]
    check("no item is reported lost because of a file whose owner is undecided",
          not any(f in e for f in undecided for e in lost_evidence), str(lost_evidence))
    check("no dossier lists an uncertain finding among its confirmed problems",
          all(e["code"] not in ("capture-owner-conflict", "capture-owner-unclear", "item-capture-unclear")
              for d in report["affected_items"] for e in d["confirmed"]))
    parts = sections(text)
    confirmed = "\n".join(parts.get("Confirmed problems", []))
    uncertain = "\n".join(parts.get("Uncertain", []))
    subject = lambda f: f"{f['code']}: {f.get('item') or f.get('path')}"
    check("text: every integrity finding is listed under 'Confirmed problems' and not under 'Uncertain'",
          all(subject(f) in confirmed and subject(f) not in uncertain
              for f in report["findings"] if f["severity"] == "integrity"))
    check("text: every uncertain finding is listed under 'Uncertain' and not under 'Confirmed problems'",
          all(subject(f) in uncertain and subject(f) not in confirmed
              for f in report["findings"] if f["severity"] == "uncertain"))
    check("text: every could-not-check entry is listed under 'Uncertain'",
          all(f"{u['path']}: {u['reason']}" in uncertain for u in report["unchecked"]))
    check("no internal errors: all damage was handled where it happened",
          not [u for u in report["unchecked"] if u["reason"] == "error"])


# --- cases -----------------------------------------------------------------------------------------

def good_case(check, root, show):
    workspace = copy_example(root, "good")
    outputs, report = audit_all(check, workspace, show, "good")
    code, text, _ = outputs["text"]
    check("text report exits 0", code == 0, f"exit {code}")
    check("JSON report exits 0", outputs["json"][0] == 0, f"exit {outputs['json'][0]}")
    check("--strict exits 0 (not even a warning)", outputs["strict"][0] == 0, f"exit {outputs['strict'][0]}")
    if report is None:
        return
    summary = report["summary"]
    check("status is clean with no findings, open questions or affected items",
          (summary["status"], report["findings"], report["unchecked"], report["affected_items"])
          == ("clean", [], [], []), json.dumps(summary))
    check("every catalogued item of all 3 publishers is captured",
          len(report["publishers"]) == 3 and all(p["captured"] == p["catalogued"] > 0 for p in report["publishers"]))
    brain = next((b for b in report["brains"] if b["name"] == BRAIN), {})
    check("the brain has 8 selected items, all captured, and cites 8 files",
          (brain.get("captured"), brain.get("pending"), brain.get("cited_files")) == (8, 0, 8), json.dumps(brain)[:300])
    check("text ends with a clean result line",
          "Result: clean: 0 confirmed problems, 0 open questions" in text)
    check("text shows no problem sections",
          not any(s in text for s in ("Affected items", "Confirmed problems", "Uncertain", "Warnings")))


def append(path, text):
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def damage(workspace):
    """Apply overlapping problems the way they happen: capture, cite, then lose or edit."""
    lr.init(workspace)
    library, brain = workspace / "library", workspace / BRAIN
    strunk_raw = library / "strunk" / "raw" / "web"
    row = lambda item, title: f"{item}\tdoc\t{title}\t\t\t\thttps://example.org/{item[4:]}\tstrunk-book\t\n"
    append(library / "strunk" / "catalogue.tsv", row("web-guide", "Guide") + row("web-guide-2", "Guide 2")
           + row("web-appendix", "Appendix") + row("web-new-chapter", "New Chapter") + row("web-extra", "Extra"))
    append(brain / "selection.yaml", "".join(f"- item: strunk/{item}\n  tier: {tier}\n  why: verification\n"
                                             for item, tier in (("web-guide", "A"), ("web-guide-2", "A"),
                                                                ("web-appendix", "A"), ("web-new-chapter", "B"))))

    def capture(name, item, title, **front):
        return lr.write_raw(strunk_raw / name, {"source_id": item, "publisher": "strunk", "title": title,
                                                "url": f"https://example.org/{item[4:]}", "kind": "doc",
                                                "published": "", "method": "page-text",
                                                "speakers": ["William Strunk Jr."], "speaker_method": "single",
                                                **front}, "**[¶1]** Text.\n")

    # 1. A valid older capture and a newer recapture that the wiki cites, then deleted.
    capture(RECAPTURE, INTRO, "Introduction", supersedes=f"00000000-{INTRO[4:]}.md",
            url="https://en.wikisource.org/wiki/The_Elements_of_Style/Introduction")
    (brain / "wiki" / "topics" / "recapture-notes.md").write_text(
        "---\ntype: topic\nsources: []\nupdated: '2027-01-01'\n---\n# Notes\n\n"
        f"- Newer capture. ([[library/strunk/raw/web/{RECAPTURE[:-3]}]] @ ¶1)\n", encoding="utf-8")
    (strunk_raw / RECAPTURE).unlink()
    # 2. A capture that fits two catalogue items (web-guide + version counter, or web-guide-2), then deleted.
    capture("00000000-guide-2.md", "web-guide-2", "Guide 2").unlink()
    # 3. Conflicting evidence: the file name says web-appendix, a wiki page says the Form chapter.
    capture("00000000-appendix.md", "web-appendix", "Appendix").unlink()
    (brain / "wiki" / "sources" / "strunk-appendix-notes.md").write_text(
        "---\ntype: source\nsources:\n- library/strunk/raw/web/00000000-appendix.md\nupdated: '2027-01-01'\n"
        f"publisher: strunk\nitem: strunk/{FORM}\nurl: https://example.org/appendix\n---\n# Appendix notes\n",
        encoding="utf-8")
    # 4. The Fowlers' only capture edited after capture.
    append(next((library / "fowler" / "raw" / "web").glob("*.md")), "\n**[¶999]** Added by hand.\n")
    # 5. A catalogue that is not UTF-8, and 6. broken YAML.
    (library / "quiller-couch" / "catalogue.tsv").write_bytes(b"id\tkind\n\xff\xfe" + QUILLER.encode() + b"\tbook\n")
    (library / "people.yaml").write_text("strunk: {name: [unclosed\n", encoding="utf-8")
    # 7. Pending work is web-new-chapter (tier B, never captured). 8. An unrecorded capture:
    (strunk_raw / "00000000-extra.md").write_text(
        "---\nsource_id: web-extra\npublisher: strunk\nurl: https://example.org/extra\nkind: doc\n---\n\n"
        "**[¶1]** Extra.\n", encoding="utf-8")


def damaged_case(check, root, show):
    workspace = copy_example(root, "damaged")
    damage(workspace)
    outputs, report = audit_all(check, workspace, show, "damaged")
    code, text, _ = outputs["text"]
    check("text report exits 1 (confirmed problems)", code == 1, f"exit {code}")
    check("JSON report exits 1", outputs["json"][0] == 1, f"exit {outputs['json'][0]}")
    if report is None:
        return
    summary = report["summary"]
    check("status is integrity-issues, with both confirmed problems and open questions",
          summary["status"] == "integrity-issues" and summary["confirmed_problems"] > 0
          and summary["open_questions"] > 0, json.dumps(summary))
    check_separation(check, report, text)

    print("  -- what needs attention")
    check_attention(check, report, text)
    edited = next((a for a in report["attention"] if a["code"] == "capture-changed"), {})
    fixes = steps_of(report, edited)
    # The example's real crawl log lists this file as fetched twice under the same name (its build re-fetched it),
    # so an edit cannot be told apart from that second capture: the owner is asked; nothing is recaptured blindly.
    decide = [s for s in fixes if s["kind"] == "decide"]
    check("the edited Fowler capture: the crawl log shows it captured twice, so the owner decides (no blind recapture)",
          len(decide) == 1 and "captured 2 times under this name" in decide[0]["do"]
          and len(decide[0]["details"]) == 2 and not [s for s in fixes if s["kind"] == "capture"]
          and decide[0]["id"] in next(s for s in fixes if s["kind"] == "record")["after"], json.dumps(fixes)[:400])

    print("  -- valid older capture with a missing recapture")
    deleted = one(report, "capture-deleted", item=f"strunk/{INTRO}")
    check("capture-deleted is confirmed and attributed to the Introduction",
          deleted.get("certainty") == "confirmed", json.dumps(deleted)[:300])
    check("it names the valid older capture that remains",
          f"still has a valid capture: raw/web/00000000-{INTRO[4:]}.md" in deleted.get("message", ""))
    check("the brain's citation of the recapture is part of that one problem, not a second one",
          [(c["brain"], c["where"]) for c in deleted.get("affects", {}).get("citations", [])]
          == [(BRAIN, "wiki/topics/recapture-notes.md:8")]
          and not findings(report, "reference-missing-file"), json.dumps(deleted.get("affects"))[:300])
    intro = dossier(report, f"strunk/{INTRO}")
    check("the Introduction's dossier: still captured, valid older capture and missing recapture kept apart",
          intro.get("state") == "captured" and [(c["status"], c.get("owner")) for c in intro.get("captures", [])]
          == [("valid", None), ("missing", "attributed")], json.dumps(intro)[:400])
    check("text shows the item as captured with another capture missing",
          f"strunk/{INTRO}: captured (a valid capture remains; another capture is missing)" in text)

    print("  -- a missing capture that fits two items")
    owner = one(report, "capture-owner-unclear")
    check("capture-owner-unclear is uncertain and names both candidates",
          owner.get("certainty") == "uncertain" and owner.get("candidates") == ["strunk/web-guide", "strunk/web-guide-2"],
          json.dumps(owner)[:300])
    check("neither candidate is reported lost or as plain pending work",
          not findings(report, "item-capture-lost", item="strunk/web-guide")
          and not findings(report, "item-capture-lost", item="strunk/web-guide-2")
          and not findings(report, "item-not-captured", item="strunk/web-guide"))
    check("that one question marks both candidate items and the brain that selected them",
          owner.get("affects", {}).get("items") == ["strunk/web-guide", "strunk/web-guide-2"]
          and owner.get("affects", {}).get("brains") == [BRAIN]
          and all(dossier(report, f"strunk/{i}").get("state") == "unclear" for i in ("web-guide", "web-guide-2")))
    check("the missing capture's owner is recorded as ambiguous",
          missing(report, "raw/web/00000000-guide-2.md").get("owner") == "ambiguous")

    print("  -- conflicting evidence")
    conflict = missing(report, "raw/web/00000000-appendix.md")
    check("owner is 'conflicting' and the evidence says who points where",
          conflict.get("owner") == "conflicting" and conflict.get("pointers") == [
              {"source": "file name", "says": ["strunk/web-appendix"]},
              {"source": f"{BRAIN} wiki/sources/strunk-appendix-notes.md", "says": [f"strunk/{FORM}"]}],
          json.dumps(conflict)[:400])
    check("capture-owner-conflict is uncertain",
          one(report, "capture-owner-conflict").get("certainty") == "uncertain")
    form = dossier(report, f"strunk/{FORM}")
    check("the Form chapter keeps its valid capture: no confirmed integrity problem from the conflict",
          form.get("state") == "captured" and not [e for e in form.get("confirmed", []) if e["severity"] == "integrity"],
          json.dumps(form)[:400])
    check("the undecided file is only a possible capture of each candidate, never one of its captures",
          [c["status"] for c in form.get("captures", [])] == ["valid"]
          and [(c["file"], c["owner"]) for c in form.get("possible_captures", [])]
          == [("raw/web/00000000-appendix.md", "conflicting")]
          and not dossier(report, "strunk/web-appendix").get("captures"), json.dumps(form)[:400])
    check("text spells out the conflicting evidence",
          f"file name says strunk/web-appendix; {BRAIN} wiki/sources/strunk-appendix-notes.md says strunk/{FORM}" in text)

    print("  -- edited capture, damaged files, broken YAML")
    check("the edited Fowler capture is a confirmed capture-changed",
          one(report, "capture-changed", item=f"fowler/{FOWLER}").get("certainty") == "confirmed")
    fowler = dossier(report, f"fowler/{FOWLER}")
    check("its only capture was edited, so the item is DAMAGED (not 'captured'), said once",
          fowler.get("state") == "damaged" and "so it is damaged" in one(report, "capture-changed").get("message", "")
          and one(report, "capture-changed").get("affects", {}).get("brains") == [BRAIN])
    check("the non-UTF-8 catalogue is a confirmed file-not-utf8 and a could-not-check entry",
          one(report, "file-not-utf8", path="library/quiller-couch/catalogue.tsv")
          and any(u["path"] == "library/quiller-couch/catalogue.tsv" for u in report["unchecked"]))
    quiller = dossier(report, f"quiller-couch/{QUILLER}")
    check("Quiller-Couch's item is unchecked, not 'missing from the catalogue', and its capture is still listed",
          quiller.get("state") == "unchecked" and not findings(report, "item-not-in-catalogue")
          and [c["status"] for c in quiller.get("captures", [])] == ["valid"], json.dumps(quiller)[:400])
    check("broken people.yaml is a confirmed people-yaml-invalid and a could-not-check entry",
          one(report, "people-yaml-invalid") and any(u["path"] == "library/people.yaml" for u in report["unchecked"]))

    print("  -- pending work and warnings")
    check("the selected, never-captured chapter is pending (not an error)",
          one(report, "item-not-captured", item="strunk/web-new-chapter").get("severity") == "pending")
    check("the hand-written capture is an unrecorded-hash warning",
          one(report, "capture-unrecorded", publisher="strunk").get("severity") == "warning")
    check("--strict still exits 1", outputs["strict"][0] == 1)
    titles = ["Affected items", "Confirmed problems", "Uncertain", "Warnings", "Not captured yet", "Result"]
    positions = [text.find("\n" + t) for t in titles]
    check("text sections appear in order: affected items, confirmed, uncertain, warnings, pending, result",
          all(p >= 0 for p in positions) and positions == sorted(positions), str(dict(zip(titles, positions))))
    check("the result line matches the JSON summary",
          f"{summary['confirmed_problems']} confirmed problems, {summary['open_questions']} open questions "
          f"({summary['uncertain']} undecidable, {summary['unchecked']} could not be checked)" in text)


def unreadable_case(check, root, show):
    workspace = copy_example(root, "unreadable-only")
    catalogue = workspace / "library" / "quiller-couch" / "catalogue.tsv"
    catalogue.unlink()
    catalogue.mkdir()  # unreadable as a file on every OS, no permissions needed
    outputs, report = audit_all(check, workspace, show, "unreadable only")
    code, text, _ = outputs["text"]
    check("text report exits 2 (audit incomplete, nothing confirmed wrong)", code == 2, f"exit {code}")
    if report is None:
        return
    summary = report["summary"]
    check("status is incomplete with 0 confirmed problems and open questions",
          (summary["status"], summary["confirmed_problems"]) == ("incomplete", 0) and summary["open_questions"] > 0,
          json.dumps(summary))
    check_separation(check, report, text)
    check_attention(check, report, text, expect_confirmed=False)
    check("text has an 'Uncertain: needs review' section and no 'Confirmed problems' section",
          "\nUncertain: needs review" in text and "\nConfirmed problems" not in text)


def each_problem_once(report):
    keys = [(f["code"], f.get("path"), f.get("item"), f.get("brain")) for f in report["findings"]]
    paths = [u["path"] for u in report["unchecked"]]
    return len(keys) == len(set(keys)) and len(paths) == len(set(paths))


def share_library(workspace):
    """A second brain that selects and cites the same captures, then a deleted shared capture and a
    deleted capture whose owner the two brains' pages disagree about."""
    lr.init(workspace)
    library, brain1, brain2 = workspace / "library", workspace / BRAIN, workspace / BRAIN2
    strunk_raw = library / "strunk" / "raw" / "web"
    (brain2 / "wiki" / "sources").mkdir(parents=True)
    (brain2 / "wiki" / "topics").mkdir(parents=True)
    (brain2 / "brain.md").write_text(f"---\nname: {BRAIN2}\nkind: topic\nstatus: ready\n---\n# Plain writing, "
                                     "second brain\n", encoding="utf-8")
    (brain2 / "selection.yaml").write_text(
        f"brain: {BRAIN2}\ntriage_version: 1\nitems:\n- item: strunk/{FORM}\n  tier: A\n"
        f"- item: strunk/{RULES}\n  tier: A\n- item: fowler/{FOWLER}\n  tier: B\n", encoding="utf-8")
    fowler_file = next((library / "fowler" / "raw" / "web").glob("*.md")).stem
    (brain2 / "wiki" / "topics" / "shared-notes.md").write_text(
        "---\ntype: topic\nsources: []\nupdated: '2027-01-01'\n---\n# Shared notes\n\n"
        f"- Form. ([[library/strunk/raw/web/00000000-{FORM[4:]}]] @ ¶2)\n"
        f"- Rules. ([[library/strunk/raw/web/00000000-{RULES[4:]}]] @ ¶2)\n"
        f"- Fowler. ([[library/fowler/raw/web/{fowler_file}]] @ ¶2)\n", encoding="utf-8")
    # 1. A capture both brains cite is deleted.
    (strunk_raw / f"00000000-{FORM[4:]}.md").unlink()
    # 3. Both brains select the same uncaptured chapter and the same item the catalogue does not list.
    append(library / "strunk" / "catalogue.tsv",
           "web-new-chapter\tdoc\tNew Chapter\t\t\t\thttps://example.org/new-chapter\tstrunk-book\t\n")
    for brain, tier in ((brain1, "A"), (brain2, "B")):
        append(brain / "selection.yaml", f"- item: strunk/web-new-chapter\n  tier: {tier}\n"
                                         "- item: strunk/web-ghost\n  tier: A\n")
    # 5. The second brain's page names the Introduction, which the first brain selects and it does not.
    (brain2 / "wiki" / "sources" / "intro-notes.md").write_text(
        f"---\ntype: source\nsources: []\nupdated: '2027-01-01'\npublisher: strunk\nitem: strunk/{INTRO}\n---\n"
        "# Introduction notes\n", encoding="utf-8")
    # 6. A video the second brain selected, not fetched yet (its advice is a library_yt.py command).
    append(library / "strunk" / "catalogue.tsv", "yt-abcdefghijk\tvideo\tA talk\t2024-05-12\t600\t\t"
                                                 "https://www.youtube.com/watch?v=abcdefghijk\tstrunk-book\t\n")
    append(brain2 / "selection.yaml", "- item: strunk/yt-abcdefghijk\n  tier: A\n")
    # 4. A library problem no brain cites: a capture written by hand, without a recorded hash.
    (strunk_raw / "00000000-extra.md").write_text(
        "---\nsource_id: web-extra\npublisher: strunk\nurl: https://example.org/extra\nkind: doc\n---\n\n"
        "**[¶1]** Extra.\n", encoding="utf-8")
    append(library / "strunk" / "catalogue.tsv",
           "web-extra\tdoc\tExtra\t\t\t\thttps://example.org/extra\tstrunk-book\t\n")
    # 2. A capture both brains cite is deleted, and their pages name different owners for it.
    append(library / "strunk" / "catalogue.tsv",
           "web-appendix\tdoc\tAppendix\t\t\t\thttps://example.org/appendix\tstrunk-book\t\n")
    append(brain1 / "selection.yaml", "- item: strunk/web-appendix\n  tier: A\n  why: verification\n")
    lr.write_raw(strunk_raw / "00000000-appendix.md",
                 {"source_id": "web-appendix", "publisher": "strunk", "title": "Appendix",
                  "url": "https://example.org/appendix", "kind": "doc", "published": "", "method": "page-text",
                  "speakers": ["William Strunk Jr."], "speaker_method": "single"}, "**[¶1]** Text.\n").unlink()
    for brain, item in ((brain1, "web-appendix"), (brain2, RULES)):
        (brain / "wiki" / "sources" / "appendix-notes.md").write_text(
            "---\ntype: source\nsources:\n- library/strunk/raw/web/00000000-appendix.md\nupdated: '2027-01-01'\n"
            f"publisher: strunk\nitem: strunk/{item}\nurl: https://example.org/appendix\n---\n# Appendix notes\n\n"
            "- Notes. ([[library/strunk/raw/web/00000000-appendix]] @ ¶1)\n", encoding="utf-8")


def shared_case(check, root, show):
    workspace = copy_example(root, "shared")
    share_library(workspace)
    code, text, _ = run_checked(check, workspace, "full text", )
    if show:
        print(f"\n----- text report: shared -----\n{text}----- end of report -----\n")
    code_json, out, _ = run_checked(check, workspace, "full JSON", "--json")
    check("full report exits 1 (confirmed problems)", code == code_json == 1, f"exit {code}/{code_json}")
    try:
        full = json.loads(out)
    except ValueError as exc:
        check("JSON report parses", False, str(exc))
        return
    check("each problem and each unreadable cause is listed exactly once", each_problem_once(full))
    check("certainty separation still holds", all(f["certainty"] == ("uncertain" if f["severity"] == "uncertain"
                                                                      else "confirmed") for f in full["findings"]))

    check_attention(check, full, text)
    video = next((a for a in full["attention"] if a["subject"] == "strunk/yt-abcdefghijk"), {})
    check("attention: the selected video's next work is a library_yt.py fetch",
          [c for s in steps_of(full, video) for c in s["commands"]]
          == [f"python -X utf8 -I tools/library_yt.py --workspace {shlex.quote(workspace.as_posix())} fetch strunk --items yt-abcdefghijk"],
          json.dumps(video)[:300])
    own = next((a for a in full["attention"] if a["code"] == "used-not-selected"), {})
    check("attention: a problem of one brain names only that brain, though both brains use the item",
          own.get("brains") == [BRAIN2] and BRAIN in next((f["affects"]["brains"] for f in full["findings"]
                                                           if f["code"] == "used-not-selected"), []),
          json.dumps(own)[:300])
    form_entry = next((a for a in full["attention"] if a["subject"] == f"strunk/{FORM}"), {})
    form_steps = steps_of(full, form_entry)
    form_capture = [s for s in form_steps if s["kind"] == "capture"]
    check("checklist: the deleted Form capture is captured once for both brains, then the audit again",
          form_entry.get("brains") == [BRAIN, BRAIN2] and len(form_capture) == 1
          and form_capture[0]["brains"] == [BRAIN, BRAIN2]
          and form_capture[0]["commands"][0].endswith(f"fetch strunk --items {FORM}")
          and "checkpoint" in [s["kind"] for s in form_steps], json.dumps(form_steps)[:400])
    check("checklist: nothing is planned on the new capture's file name before the audit has seen it",
          not any(s["kind"] in ("edit", "requote") and f"00000000-{FORM[4:]}" in s["do"] for s in form_steps))

    print("  -- a capture both brains cite is deleted")
    form_file = f"library/strunk/raw/web/00000000-{FORM[4:]}.md"
    form = [f for f in full["findings"] if f.get("path") == form_file]
    check("one problem for the deleted Form chapter, not one per brain or per citation",
          [f["code"] for f in form] == ["capture-deleted"], json.dumps([f["code"] for f in form]))
    form = form[0] if form else {"affects": {"brains": [], "citations": []}}
    cited_by = {c["brain"] for c in form["affects"]["citations"]}
    check("it marks both brains as affected", form["affects"]["brains"] == [BRAIN, BRAIN2], str(form["affects"]["brains"]))
    check("it lists the citations of both brains",
          cited_by == {BRAIN, BRAIN2} and len(form["affects"]["citations"]) > 2,
          f"{len(form['affects']['citations'])} citations from {sorted(cited_by)}")
    check("it marks the lost item", form.get("item") == f"strunk/{FORM}" and "is lost" in form.get("message", ""))
    problem_list = "\n".join(sections(text).get("Confirmed problems", []))
    check("the text report lists it once as a problem, naming both brains",
          problem_list.count(f"capture-deleted: strunk/{FORM}:") == 1
          and any(line.strip().startswith("brains:") and BRAIN2 in line and f"{BRAIN} (" in line
                  for line in text.split("\n")))

    print("  -- two brains disagree about a missing file")
    appendix_file = "library/strunk/raw/web/00000000-appendix.md"
    deleted = [f for f in full["findings"] if f.get("path") == appendix_file and f["code"] == "capture-deleted"]
    conflict = [f for f in full["findings"] if f["code"] == "capture-owner-conflict"]
    check("the deletion is one confirmed problem with both brains' citations",
          len(deleted) == 1 and deleted[0]["affects"]["brains"] == [BRAIN, BRAIN2]
          and {c["brain"] for c in deleted[0]["affects"]["citations"]} == {BRAIN, BRAIN2})
    check("whose file it was is one uncertain question, not one per brain", len(conflict) == 1)
    conflict = conflict[0] if conflict else {"message": "", "affects": {"brains": [], "items": []}}
    check("both brains' claims stay visible in it",
          f"{BRAIN} wiki/sources/appendix-notes.md says strunk/web-appendix" in conflict["message"]
          and f"{BRAIN2} wiki/sources/appendix-notes.md says strunk/{RULES}" in conflict["message"],
          conflict["message"][:400])
    check("it marks both candidate items and both brains",
          conflict["affects"]["items"] == ["strunk/web-appendix", f"strunk/{RULES}"]
          and conflict["affects"]["brains"] == [BRAIN, BRAIN2], json.dumps(conflict["affects"])[:300])
    rules = dossier(full, f"strunk/{RULES}")
    check("the Rules chapter keeps its valid capture and is not blamed for the file",
          rules.get("state") == "captured" and not [e for e in rules.get("confirmed", []) if e["severity"] == "integrity"])
    lost = [f for f in full["findings"] if f["code"] == "item-capture-lost"]
    check("the Appendix is lost once, on the first brain's own claim, affecting only that brain",
          [(f["item"], f["affects"]["brains"]) for f in lost] == [("strunk/web-appendix", [BRAIN])],
          json.dumps([(f["item"], f["affects"]["brains"]) for f in lost]))

    print("  -- both brains select the same pending chapter and the same unknown item")
    pending = findings(full, "item-not-captured", item="strunk/web-new-chapter")
    check("the shared pending chapter is one entry naming both brains and their tiers",
          len(pending) == 1 and pending[0]["affects"]["brains"] == [BRAIN, BRAIN2]
          and f"tier A by {BRAIN}; tier B by {BRAIN2}" in pending[0]["message"], json.dumps(pending)[:300])
    ghost = findings(full, "item-not-in-catalogue")
    check("the shared unknown item is one problem with both brains' references",
          len(ghost) == 1 and [(r["brain"], r["where"]) for r in ghost[0]["affects"]["references"]]
          == [(BRAIN, "selection.yaml (tier A)"), (BRAIN2, "selection.yaml (tier A)")], json.dumps(ghost)[:300])

    print("  -- filtered reports select from the full report without changing it")
    filters = {f"--brain {BRAIN}": ("--brain", BRAIN), f"--brain {BRAIN2}": ("--brain", BRAIN2),
               "--publisher strunk": ("--publisher", "strunk"), "--publisher fowler": ("--publisher", "fowler"),
               f"--brain {BRAIN2} --publisher strunk": ("--brain", BRAIN2, "--publisher", "strunk")}
    views = {}
    for label, args in filters.items():
        code, out, _ = run_checked(check, workspace, label, "--json", *args)
        try:
            views[label] = (code, json.loads(out))
        except ValueError:
            check(f"{label}: JSON parses", False)
    for label, (code, view) in views.items():
        args = filters[label]
        brains = {args[n + 1] for n, a in enumerate(args) if a == "--brain"}
        publishers = {args[n + 1] for n, a in enumerate(args) if a == "--publisher"}
        subset = all(entry in full[key] for key in ("findings", "unchecked", "publishers", "brains",
                                                     "affected_items", "missing_captures") for entry in view[key])
        check(f"{label}: every entry is identical to the same entry of the full report", subset)
        wanted = [e for e in full["findings"] + full["unchecked"]
                  if e["affects"]["brains"] and (not brains or set(e["affects"]["brains"]) & brains)
                  and (not publishers or set(e["affects"]["publishers"]) & publishers)]
        check(f"{label}: nothing that concerns the chosen brains/publishers is missing",
              all(e in view["findings"] + view["unchecked"] for e in wanted), f"{len(wanted)} expected")
        check(f"{label}: exit code follows its own summary",
              code == (1 if view["summary"]["integrity"] else 2 if view["summary"]["open_questions"] else 0),
              f"exit {code}, summary {json.dumps(view['summary'])}")
    b1, b2 = views.get(f"--brain {BRAIN}", (0, {}))[1], views.get(f"--brain {BRAIN2}", (0, {}))[1]
    full_conflict = [f for f in full["findings"] if f["code"] == "capture-owner-conflict"]
    check("filtered to either brain, the conflict is the same entry with the other brain's claim",
          full_conflict and all([f for f in v.get("findings", []) if f["code"] == "capture-owner-conflict"]
                                == full_conflict for v in (b1, b2)))
    unrecorded = findings(full, "capture-unrecorded")
    check("a library problem no brain cites is kept for every brain that uses its publisher",
          len(unrecorded) == 1 and not unrecorded[0]["affects"]["brains"]
          and all(unrecorded[0] in v.get("findings", []) for v in (b1, b2)), json.dumps(unrecorded)[:300])
    check(f"--brain {BRAIN2} leaves out only what does not concern it (the Appendix loss)",
          [f["code"] for f in full["findings"] if f not in b2.get("findings", [])] == ["item-capture-lost"],
          str([f["code"] for f in full["findings"] if f not in b2.get("findings", [])]))
    fowler = views.get("--publisher fowler", (None, {}))
    check("--publisher fowler is clean (exit 0) yet shows both brains' rows exactly as the full report",
          fowler[0] == 0 and fowler[1].get("brains") == full["brains"])
    check("brain rows count what reaches each brain, the same in every view",
          all(row in full["brains"] for _, v in views.values() for row in v["brains"])
          and next(b for b in full["brains"] if b["name"] == BRAIN2)["affected_by"]["integrity"] == 3)
    text_b2 = run_checked(check, workspace, f"text --brain {BRAIN2}", "--brain", BRAIN2)[1]
    check(f"text --brain {BRAIN2} still spells out both brains' claims",
          f"{BRAIN} wiki/sources/appendix-notes.md says strunk/web-appendix" in text_b2
          and f"{BRAIN2} wiki/sources/appendix-notes.md says strunk/{RULES}" in text_b2)


# --- case 5: the workspace changes while the audit runs ------------------------------------------------

APPENDIX = "library/strunk/raw/web/00000000-appendix.md"
RULES_FILE = f"library/strunk/raw/web/00000000-{RULES[4:]}.md"
MOVED_FILE = f"library/strunk/raw/web/00000000-{RULES[4:]}-2.md"


def race_base(workspace):
    """Two brains sharing the Rules chapter's capture, and both citing a deleted capture they agree was the
    Appendix's (so, settled, the Appendix is confirmed lost)."""
    lr.init(workspace)
    library, brain1, brain2 = workspace / "library", workspace / BRAIN, workspace / BRAIN2
    (brain2 / "wiki" / "sources").mkdir(parents=True)
    (brain2 / "wiki" / "topics").mkdir(parents=True)
    (brain2 / "brain.md").write_text(f"---\nname: {BRAIN2}\nkind: topic\nstatus: ready\n---\n# Second brain\n",
                                     encoding="utf-8")
    (brain2 / "selection.yaml").write_text(
        f"brain: {BRAIN2}\ntriage_version: 1\nitems:\n- item: strunk/{RULES}\n  tier: A\n"
        "- item: strunk/web-appendix\n  tier: A\n", encoding="utf-8")
    (brain2 / "wiki" / "topics" / "shared-notes.md").write_text(
        "---\ntype: topic\nsources: []\nupdated: '2027-01-01'\n---\n# Shared notes\n\n"
        f"- Rules. ([[{RULES_FILE[:-3]}]] @ ¶2)\n", encoding="utf-8")
    append(library / "strunk" / "catalogue.tsv",
           "web-appendix\tdoc\tAppendix\t\t\t\thttps://example.org/appendix\tstrunk-book\t\n"
           "web-preface\tdoc\tPreface\t\t\t\thttps://example.org/preface\tstrunk-book\t\n"
           "web-prefaces\tdoc\tPrefaces\t\t\t\thttps://example.org/prefaces\tstrunk-book\t\n")
    append(brain1 / "selection.yaml", "- item: strunk/web-appendix\n  tier: A\n  why: verification\n")
    lr.write_raw(workspace / APPENDIX, {"source_id": "web-appendix", "publisher": "strunk", "title": "Appendix",
                                        "url": "https://example.org/appendix", "kind": "doc", "published": "",
                                        "method": "page-text", "speakers": ["William Strunk Jr."],
                                        "speaker_method": "single"}, "**[¶1]** Text.\n").unlink()
    for brain in (BRAIN, BRAIN2):
        set_claim(workspace, brain, "strunk/web-appendix")


def set_claim(workspace, brain, item):
    (workspace / brain / "wiki" / "sources" / "appendix-notes.md").write_text(
        f"---\ntype: source\nsources:\n- {APPENDIX}\nupdated: '2027-01-01'\npublisher: strunk\nitem: {item}\n"
        f"url: https://example.org/appendix\n---\n# Appendix notes\n\n- Notes. ([[{APPENDIX[:-3]}]] @ ¶1)\n",
        encoding="utf-8")


SAME_SIZE = []  # whether each same-size edit really kept size, modification time and file id


def same_size_claim(workspace):
    """Edit the second brain's claim in place to one of the same length, then put the timestamp back: size,
    modification time and file id all stay the same, so only the content tells."""
    page = workspace / BRAIN2 / "wiki" / "sources" / "appendix-notes.md"
    info = page.stat()
    with open(page, "r+b") as handle:
        data = handle.read()
        edited = data.replace(b"strunk/web-appendix", b"strunk/web-prefaces")
        handle.seek(0)
        handle.write(edited)
    os.utime(page, ns=(info.st_atime_ns, info.st_mtime_ns))
    now = page.stat()
    SAME_SIZE.append(len(edited) == len(data) != 0 and edited != data
                     and (now.st_size, now.st_mtime_ns, now.st_ino) == (info.st_size, info.st_mtime_ns, info.st_ino))


def rename_rules(workspace):
    """The capture both brains cite moves; the second brain's citation follows it, the first brain's does not."""
    (workspace / RULES_FILE).rename(workspace / MOVED_FILE)
    page = workspace / BRAIN2 / "wiki" / "topics" / "shared-notes.md"
    page.write_text(page.read_text(encoding="utf-8").replace(RULES_FILE[:-3], MOVED_FILE[:-3]), encoding="utf-8")


def replace_rules(workspace):
    """The capture both brains cite is replaced (atomically) by a different version."""
    incoming = workspace / "library" / "strunk" / "raw" / "web" / ".incoming"
    incoming.write_text((workspace / RULES_FILE).read_text(encoding="utf-8") + "\n**[¶999]** New text.\n",
                        encoding="utf-8")
    incoming.replace(workspace / RULES_FILE)


def content(root):
    """Path -> sha256 (files) or a folder marker: what is there, ignoring modification times."""
    state = {}
    for directory, folders, files in os.walk(root):
        for name in folders:
            state[(Path(directory) / name).relative_to(root).as_posix() + "/"] = "folder"
        for name in files:
            path = Path(directory) / name
            state[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return state


def audit_during(workspace, moment, change, *args):
    """Run the real audit (main(), in-process) and make `change` once at an exact moment of it:
    `after <brain>` (that brain was just read), `before brains` (raw files read, brains not yet) or
    `analysis` (everything read, findings being worked out). In-process so the moment is exact."""
    made = []

    def once():
        if not made:
            change(workspace)
            made.append(True)

    real_load, real_discover, real_missing = (audit_mod.Audit.load_brain, audit_mod.Audit.discover_brains,
                                              audit_mod.Audit.find_missing)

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

    output = io.StringIO()
    with patch.object(audit_mod.Audit, "load_brain", load_brain), \
            patch.object(audit_mod.Audit, "discover_brains", discover_brains), \
            patch.object(audit_mod.Audit, "find_missing", find_missing), \
            contextlib.redirect_stdout(output):
        code = audit_mod.main(["--workspace", str(workspace), *args])
    return code, output.getvalue(), bool(made)


def confirmed_keys(report):
    return {(f["code"], f.get("path") or f.get("item")) for f in report["findings"] if f["certainty"] == "confirmed"}


def text_matches_json(text, report):
    """The text report of a run says what its JSON says: each entry in the right section, the same totals."""
    parts = sections(text)
    problems = []
    section = {"integrity": "Confirmed problems", "uncertain": "Uncertain", "warning": "Warnings",
               "pending": "Not captured yet"}
    for f in report["findings"]:
        body = "\n".join(parts.get(section[f["severity"]], []))
        if f"{f['id']} " not in body or f"{f['code']}: " not in body:
            problems.append(f"{f['id']} {f['code']} not under {section[f['severity']]}")
        if f["certainty"] == "uncertain" and f"{f['id']} " in "\n".join(parts.get("Confirmed problems", [])):
            problems.append(f"{f['id']} is uncertain but listed as confirmed")
    uncertain = "\n".join(parts.get("Uncertain", []))
    problems += [f"{u['id']} not under Uncertain" for u in report["unchecked"] if f"{u['id']} {u.get('publisher') and '[' or ''}" not in uncertain and f"{u['id']} " not in uncertain]
    s = report["summary"]
    if f"{s['confirmed_problems']} confirmed problem" not in text or f"{s['open_questions']} open question" not in text:
        problems.append("result line totals differ from the JSON summary")
    for d in report["affected_items"]:
        if f"  {d['item']}: " not in text:
            problems.append(f"dossier {d['item']} missing from text")
    return problems


def race_case(check, root, show):
    base = copy_example(root, "race-base")
    race_base(base)
    scenarios = [
        ("claim changed after it was read", f"after {BRAIN2}", lambda ws: set_claim(ws, BRAIN2, "strunk/web-preface")),
        ("claim changed before it was read", f"after {BRAIN}", lambda ws: set_claim(ws, BRAIN2, "strunk/web-preface")),
        ("shared capture renamed (one brain follows it)", "before brains", rename_rules),
        ("shared capture replaced after it was read", "before brains", replace_rules),
        ("claim changed while findings were worked out", "analysis", lambda ws: set_claim(ws, BRAIN2, "strunk/web-preface")),
        ("claim edited in place: same length, timestamp put back", f"after {BRAIN2}", same_size_claim),
    ]
    _, before_out, _ = run_audit(base, "--json")
    before = json.loads(before_out)
    check("settled before: both brains agree, so the Appendix is confirmed lost through its deleted capture",
          one(before, "capture-deleted", path=APPENDIX).get("item") == "strunk/web-appendix")
    for number, (label, moment, change) in enumerate(scenarios, 1):
        print(f"  -- {label} (injected: {moment})")
        copies = {}
        for kind in ("json", "text", "after"):
            copies[kind] = root / f"race-{number}-{kind}"
            shutil.copytree(base, copies[kind])
        change(copies["after"])  # the settled state after the change
        after_code, after_out, _ = run_audit(copies["after"], "--json")
        after = json.loads(after_out)
        code, out, made_json = audit_during(copies["json"], moment, change, "--json")
        text_code, text, made_text = audit_during(copies["text"], moment, change)
        check("the change was made while the audit was running", made_json and made_text)
        try:
            during = json.loads(out)
        except ValueError as exc:
            check("JSON report parses", False, str(exc))
            continue
        if show:
            print(f"\n----- text report: {label} -----\n{text}----- end of report -----\n")
        stray = confirmed_keys(during) - (confirmed_keys(before) | confirmed_keys(after))
        check("nothing is confirmed that neither settled state (before or after) confirms", not stray, str(stray))
        check("text and JSON reports of the run agree (same entries, same sections, same totals)",
              not text_matches_json(text, during) and text_code == code,
              "; ".join(text_matches_json(text, during))[:400] + f" (exits {text_code}/{code})")
        same = content(copies["json"]) == content(copies["after"]) == content(copies["text"])
        check("the audit changed nothing itself: the workspace equals the change applied alone", same)
        check("exit code follows the run's summary",
              code == (1 if during["summary"]["integrity"] else 2 if during["summary"]["open_questions"] else 0))
        owners = {m["file"]: m for m in during["missing_captures"]}
        appendix = owners.get("raw/web/00000000-appendix.md", {})
        lost = {f["item"] for f in during["findings"] if f["code"] == "item-capture-lost" and f["certainty"] == "confirmed"}
        if moment == f"after {BRAIN}":
            check("read after the change, the run equals the settled answer exactly (JSON)",
                  without_ws(json.dumps(during), copies["json"]) == without_ws(json.dumps(after), copies["after"]))
            _, after_text, _ = audit_during(copies["after"], "never", lambda ws: None)
            check("... and the text report is identical too",
                  without_ws(text, copies["text"]) == without_ws(after_text, copies["after"]))
            continue
        if "same length" in label:
            check("the edit kept size, modification time and file id (only the content differs)",
                  SAME_SIZE and all(SAME_SIZE), str(SAME_SIZE))
        if "claim" in label:
            check("no confirmed owner for the deleted Appendix capture: its evidence changed",
                  appendix.get("owner") == "changed" and appendix.get("item") is None, json.dumps(appendix)[:300])
            deleted = one(during, "capture-deleted", path=APPENDIX)
            check("no confirmed loss from the changing claim (neither the Appendix nor the Preface)",
                  not lost & {"strunk/web-appendix", "strunk/web-preface", "strunk/web-prefaces"}
                  and not (deleted.get("certainty") == "confirmed" and deleted.get("item")), str(lost))
            question = one(during, "capture-owner-changed")
            check("one open question says which page changed and keeps both claims as read",
                  question.get("certainty") == "uncertain"
                  and f"{BRAIN2}/wiki/sources/appendix-notes.md" in question.get("message", "")
                  and f"{BRAIN} wiki/sources/appendix-notes.md says strunk/web-appendix" in question.get("message", ""),
                  question.get("message", "")[:300])
            # The run read the claim before it changed, so it only knows the Appendix was named: that item is
            # unsettled. The Preface (named only by the new version) gets no conclusion at all from this run.
            check("the item the claim named when it was read is marked as changed during the audit",
                  dossier(during, "strunk/web-appendix").get("state") == "changed"
                  and not [f for f in during["findings"] if f.get("item") == "strunk/web-preface"
                           and f["certainty"] == "confirmed"])
            uncertain_text = "\n".join(sections(text).get("Uncertain", []))
            moved_part = uncertain_text.split("  Undecidable evidence")[0].split("  Could not check")[0]
            check("text: the question is listed under 'Changed during the audit', not under confirmed problems",
                  question.get("id") and f"{question['id']} [strunk] capture-owner-changed" in moved_part
                  and "  Changed during the audit (" in uncertain_text
                  and f"  {question['id']} " not in "\n".join(sections(text).get("Confirmed problems", [])))
        if "renamed" in label:
            rules = dossier(during, f"strunk/{RULES}")
            check("the Rules chapter is marked changed, not captured and not lost", rules.get("state") == "changed")
            missing = one(during, "reference-missing-file", path=MOVED_FILE)
            check("the moved file's 'does not exist' is not confirmed (it would be, as read)",
                  missing.get("certainty") == "uncertain" and missing.get("severity_as_read") == "integrity")
            check("nothing confirmed names either the old or the new file",
                  not {k for k in confirmed_keys(during) if k[1] in (RULES_FILE, MOVED_FILE)})
            folder = next((u for u in during["unchecked"] if u["path"] == "library/strunk/raw/web"), {})
            check("the folder entry names what appeared and what disappeared",
                  f"appeared: {Path(MOVED_FILE).name}; disappeared: {Path(RULES_FILE).name}" in folder.get("detail", ""))
            check("settled after: the rename is a confirmed deleted capture",
                  one(after, "capture-deleted", path=RULES_FILE).get("certainty") == "confirmed")
        if "replaced" in label:
            check("no 'capture changed' verdict from the version read before the replacement",
                  not findings(during, "capture-changed") and dossier(during, f"strunk/{RULES}").get("state") == "changed")
            check("nothing confirmed names the replaced capture; its change is an open question",
                  not {k for k in confirmed_keys(during) if k[1] == RULES_FILE}
                  and any(u["path"] == RULES_FILE and u["reason"] == "changed" for u in during["unchecked"]))
            check("settled after: the replacement is a confirmed capture-changed",
                  one(after, "capture-changed", path=RULES_FILE).get("certainty") == "confirmed")
        if moment == "analysis":
            check("a change made after everything was read is still caught by the final check",
                  any(u["reason"] == "changed" for u in during["unchecked"]))


def live_case(check, root, show):
    """The real command line, in a subprocess, while another thread keeps changing the workspace at random
    moments. The timing is not controlled, so each run is held to what must hold whatever the timing."""
    base = copy_example(root, "live-base")
    race_base(base)
    for label, flip in (("a brain's claim keeps flipping", lambda ws, on: set_claim(ws, BRAIN2, "strunk/web-preface" if on
                                                                                    else "strunk/web-appendix")),
                        ("the shared capture keeps moving", lambda ws, on: rename_rules(ws) if on else unrename(ws))):
        print(f"  -- {label}")
        settled = []
        for on in (False, True):
            copy = root / f"live-settled-{len(list(root.iterdir()))}"
            shutil.copytree(base, copy)
            if on:
                flip(copy, True)
            settled.append(json.loads(run_audit(copy, "--json")[1]))
        allowed = confirmed_keys(settled[0]) | confirmed_keys(settled[1])
        workspace = root / f"live-{len(list(root.iterdir()))}"
        shutil.copytree(base, workspace)
        stop, state = threading.Event(), [False]

        def mutate():
            rng = random.Random(7)
            while not stop.is_set():
                try:
                    flip(workspace, not state[0])
                    state[0] = not state[0]
                except PermissionError:  # Windows refuses to rename a file the audit has open; try again
                    pass
                time.sleep(rng.uniform(0.001, 0.02))

        worker = threading.Thread(target=mutate)
        worker.start()
        runs = []
        try:
            for _ in range(8):
                runs.append(run_audit(workspace, "--json"))
        finally:
            stop.set()
            worker.join()
        if state[0]:
            flip(workspace, False)
        reports = []
        for code, out, err in runs:
            try:
                reports.append((code, json.loads(out), err))
            except ValueError:
                reports.append((code, None, err))
        check("every run finished with a parseable JSON report and nothing on stderr",
              all(r is not None and not err.strip() for _, r, err in reports))
        good = [(c, r) for c, r, _ in reports if r is not None]
        check("no run confirms anything that neither settled state confirms",
              all(confirmed_keys(r) <= allowed for _, r in good),
              str([sorted(confirmed_keys(r) - allowed) for _, r in good if confirmed_keys(r) - allowed])[:300])
        owners = {m.get("owner") for _, r in good for m in r["missing_captures"] if m["file"] == "raw/web/00000000-appendix.md"}
        settled_owners = {m.get("owner") for r in settled for m in r["missing_captures"]
                          if m["file"] == "raw/web/00000000-appendix.md"}
        check("the Appendix capture's owner is only ever a settled answer or 'changed'",
              owners <= settled_owners | {"changed"}, f"seen {sorted(owners)}, settled {sorted(settled_owners)}")
        check("exit codes follow each run's summary", all(
            c == (1 if r["summary"]["integrity"] else 2 if r["summary"]["open_questions"] else 0) for c, r in good))
        unsettled = sum(1 for _, r in good if r["summary"]["changed_during_audit"])
        print(f"        ({len(good)} runs, {unsettled} overlapped a change and said so)")
        check("the audits wrote nothing: back in the first state, the workspace equals the untouched copy",
              content(workspace) == content(base))


def unrename(workspace):
    (workspace / MOVED_FILE).rename(workspace / RULES_FILE)
    page = workspace / BRAIN2 / "wiki" / "topics" / "shared-notes.md"
    page.write_text(page.read_text(encoding="utf-8").replace(MOVED_FILE[:-3], RULES_FILE[:-3]), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--show", action="store_true", help="print each text report")
    parser.add_argument("--keep", action="store_true", help="keep the temporary workspaces")
    args = parser.parse_args()
    print(f"Library audit verification (Python {sys.version.split()[0]}, {AUDIT.relative_to(REPO)})")
    root = Path(tempfile.mkdtemp(prefix="library-audit-verify-")).resolve()
    print(f"Temporary workspaces in {root}{' (kept)' if args.keep else ' (removed at the end; --keep to inspect)'}")
    check = Checks()
    cases = (("good case: the example workspace as shipped, capture hashes recorded", good_case),
             ("damaged case: overlapping problems of every kind", damaged_case),
             ("unreadable-only case: open questions without a confirmed problem", unreadable_case),
             ("shared case: two brains on one library, with a disagreement; full and filtered reports", shared_case),
             ("changes during the audit: rename, replace and a changed claim, injected at exact moments", race_case),
             ("changes during the audit, live: the command line while another thread keeps changing files", live_case))
    try:
        for number, (title, case) in enumerate(cases, 1):
            print(f"\n[{number}/{len(cases)}] {title}")
            try:
                case(check, root, args.show)
            except Exception:  # a broken case is a failure, not a crash: report it and carry on
                check("case ran to completion", False, traceback.format_exc().strip().replace("\n", "\n        "))
    finally:
        if not args.keep:
            shutil.rmtree(root, ignore_errors=True)
    total = check.passed + check.failed
    print(f"\nSummary: {total} checks, {check.passed} passed, {check.failed} failed")
    for label in check.failures:
        print(f"  failed: {label}")
    print("RESULT: PASS" if not check.failed else "RESULT: FAIL")
    return 0 if not check.failed else 1


if __name__ == "__main__":
    sys.exit(main())
