"""Read-only audit of the shared library and the brains that reference it.

Usage: python -X utf8 -I tools/library_audit.py --workspace <ws> [--publisher P ...] [--brain B ...]
                                               [--json] [--strict] [--verbose] [--limit N]

Checks, per publisher: catalogue.tsv against raw/ captures, sources.yaml, the capture-hash manifest,
staging hand-offs and example files. Then library/people.yaml. Then, per brain: selection.yaml, wiki
citations (`[[library/...]]`), wiki frontmatter (`sources:`, `item:`, `items:`) and ingest/item-pages.tsv.

Every finding has a severity, and a certainty that keeps facts apart from open questions:
  integrity  confirmed problem: something is missing, contradictory, damaged or changed after capture
  warning    confirmed drift worth reviewing (metadata mismatch, unrecorded capture hashes, stale citations)
  pending    confirmed expected work: an item a brain selected that has not been captured yet
  uncertain  open question the audit cannot decide: a missing capture that fits several items
             (`capture-owner-unclear`) or whose evidence conflicts (`capture-owner-conflict`), and the
             items that may have lost it (`item-capture-unclear`)
Files the audit could not read are open questions too ("could not check"). Nothing uncertain is ever
counted as a confirmed problem: a deleted file is confirmed, whose it was may not be.

Overlapping problems are also reported per item ("affected items"): the catalogue data, every capture
known to be the item's (valid, edited after capture, or missing), files that only may be its, the
evidence for each (what proves a file existed; what the file name and each wiki page say it belonged
to), the confirmed problems, the open questions, and the brains that use it. An item whose only
captures were edited is `damaged`; one that keeps a valid capture while another is missing stays
`captured`, with the missing one listed beside it.

An uncaptured item is only `pending` when nothing shows it was ever captured. If the capture-hash
manifest recorded a file of that item, a brain cites one, or a wiki page was written from the item, the
missing capture is an integrity issue (`item-capture-lost`), not pending work.

A missing capture is tied to an item only when its evidence agrees on exactly one catalogue item: one item
fits the capture tools' file naming, or wiki pages list the file with one item that the name does not
contradict. Several fitting items with nothing to decide (`ambiguous`), or sources that point at different
items (`conflicting`), leave the owner uncertain: the candidates are named and none is reported lost for
it. An item that still has a valid capture is never reported lost because another of its captures is missing.

Damaged input never stops the audit. A file or folder that cannot be read, is not UTF-8, holds broken
YAML or a broken hash record, or disappears during the scan is listed under "could not check" with what
was skipped, and the rest is still checked. Content damage (broken YAML, invalid hash records, non-UTF-8
text) is also an integrity issue; a permission problem or a vanished file is not.

The workspace may change while the audit runs (a crawl, a rename, a brain being edited). The audit records
what it saw of every file and folder it reads (size, modification time and file id; content too for files up
to 1 MB, as timestamps can be coarse) and checks them all again once everything is read, and once more at
the end. Whatever changed in between is listed under "changed during the audit", and no confirmed conclusion
rests on it: a capture that changed leaves its item `changed` (not captured, lost or damaged); a missing
capture whose evidence changed (the file's own entry, the catalogue, the hash record, or any page citing it
or naming its owner) gets owner `changed`, neither attributed nor "conflicting", and no item is reported lost
from it; findings that depend on a changed input become uncertain, keeping what they would have said as
`severity_as_read`. A change the audit completed reading before it happened cannot be seen, and needs none:
every read then saw one real version. Run the audit again for a settled answer.

"What needs attention" is a repair checklist. It lists the problems (confirmed first, then what changed
during the audit, other open questions, warnings) with the brains they reach and the steps that fix them;
then the steps in order, each once: one capture per source however many brains or problems need it, one
wiki edit pass per brain (begin, writes, close), one re-anchoring per brain and file, one check per brain,
one re-recording of capture hashes, one final audit. Each step names the steps it waits for, and the order
follows those waits. Pending work is listed apart, as next work.
The checklist only lists repairs whose outcome is known. Where a step's result decides what comes next (a
recapture whose file name comes from the source; a decision only the owner can make, such as whose a missing
capture was, or whether a file captured again under a recorded name was edited since), a checkpoint
follows: run the audit again and follow the new checklist. Commands are for the framework's own tools, are
checked against their command lines by the tests, and quote paths for the shell. <placeholders> mark values
only the user knows. None edits a raw capture: raw is immutable, so a damaged or deleted capture is captured
again. tests/walkthrough_library_audit.py follows a checklist to a clean workspace, auditing after every step.

The audit never writes: no lock files, no hash manifests, no repairs, and it runs none of its advice.

Several brains can share the library. Each problem is reported once, however many brains meet it (a deleted
capture, an unknown item, pending work); `affects` marks every item, brain, citation and reference it concerns
(people.yaml included), and each brain row counts the problems that reach it. Where brains disagree (their
pages name different owners for a missing capture), every brain's claim stays in the one open question.

--publisher and --brain select from the full report without changing it: the whole workspace is always read,
and every entry of a filtered report (problem, open question, dossier, brain or publisher row, with its id)
is identical to the same entry of the full report. A problem is shown when it affects a chosen brain
(library problems no brain is affected by are shown for brains that use their publisher) and a chosen publisher.
--json prints the report as JSON: summary, publishers, brains, affected_items, missing_captures, findings
and unchecked (see report()). Exit code: 1 confirmed integrity problems (or warnings with --strict);
otherwise 2 if any question is open (uncertain, or could not be checked) or on usage errors; 0 when
everything was checked and nothing is wrong or undecided. tests/verify_library_audit.py checks it end to end.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import shlex
import stat
import sys

sys.dont_write_bytecode = True  # read-only: leave no __pycache__ behind
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # python -I drops the script dir
import yaml

import brainlib
import content_hashes as hashes
import library_raw as lr
import wiki_edits

VERSION = 3
CONTENT_CHECK_LIMIT = 1_000_000  # bytes: files up to this size are re-hashed when the audit checks for changes
SEVERITIES = ("integrity", "uncertain", "warning", "pending")
CERTAINTY = {"integrity": "confirmed", "warning": "confirmed", "pending": "confirmed", "uncertain": "uncertain"}
ITEM_PREFIXES = {"yt", "pod", "web", "book", "paper", "doc"}
KINDS = {"video", "short", "stream", "podcast", "post", "book", "paper", "doc"}
CAPTURE_TIERS = {"A", "B", "X"}  # tiers that need a raw capture; C is skipped on purpose
TIERS = CAPTURE_TIERS | {"C"}
STAGING_SUFFIXES = (".lines.json", ".diar.json", ".names.yaml")
FRONTMATTER = re.compile(r"^---\n(.*?)\n---(?:\n|$)", re.S)
LIBRARY_LINK = re.compile(r"\[\[(library/[^\[\]|#]+?)(?:#[^\[\]|]*)?(?:\|[^\[\]]*)?\]\]")
INLINE_CODE = re.compile(r"`[^`\n]+`")
FENCE = re.compile(r"^\s*(```|~~~)")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
DIGEST = re.compile(r"[0-9a-f]{64}")
HEX12 = r"[0-9a-f]{12}"
# Suffixes the capture tools add to a slug-named file: URL hash, dated recapture/revision, version counter.
CAPTURE_SUFFIX = rf"(?:-{HEX12})?(?:-(?:recapture|revision)-\d{{8}})?(?:-\d+)?"
DOC_SUFFIX = rf"(?:-{HEX12})?(?:-[a-z0-9]+)?-{HEX12}(?:-partial-{HEX12})?"  # doc_to_raw.py capture names
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# Logs written on Windows before the capture tools logged forward slashes use backslashes.
CRAWL_LOG_CAPTURE = re.compile(r"(?:fetched: |-> )(library[/\\][^;\s]+?\.md)")


PRIVATE = {"key", "files", "item_set"}  # bookkeeping, not part of the report
# Problems that exist because brains say something: unconfirmed when every brain claim behind them changed.
BRAIN_EVIDENCE = {"reference-missing-file", "item-not-in-catalogue", "item-unknown-publisher", "item-invalid",
                  "item-not-captured", "item-awaiting-speakers", "item-capture-lost", "reference-superseded",
                  "reference-invalid", "used-not-selected", "item-pages-unknown-page"}
# Problems that state whether an item has (or had) a capture: unconfirmed when that item's state is unsettled.
CAPTURE_STATE = {"capture-deleted", "reference-missing-file", "item-capture-lost", "capture-changed",
                 "item-not-captured", "item-awaiting-speakers"}


@dataclasses.dataclass
class Finding:
    """One problem, reported once however many brains share it. `brain` is set only for problems that
    belong to one brain (its selection.yaml, its pages); everything else lists the brains, items,
    citations and references it affects in `affects` (filled in by Audit.finish())."""
    severity: str
    code: str
    message: str
    certainty: str = "confirmed"  # confirmed: observed directly; uncertain: the audit cannot decide
    publisher: str | None = None
    brain: str | None = None
    item: str | None = None       # always `publisher/id`
    path: str | None = None
    refs: list[str] = dataclasses.field(default_factory=list)
    candidates: list[str] = dataclasses.field(default_factory=list)
    affects: dict = dataclasses.field(default_factory=dict)
    changed_during_audit: list[str] = dataclasses.field(default_factory=list)  # inputs that changed under it
    severity_as_read: str | None = None  # what it would have been, had nothing changed
    key: tuple | None = None
    files: set = dataclasses.field(default_factory=set)       # library paths whose citations it affects
    item_set: set = dataclasses.field(default_factory=set)    # `publisher/id` items it affects

    def as_json(self):
        return {k: v for k, v in dataclasses.asdict(self).items()
                if k not in PRIVATE and v not in (None, [], {})}


@dataclasses.dataclass
class Unchecked:
    """Something the audit could not read or interpret, the checks it had to skip because of it, and
    (in `affects`) every item, brain and citation whose check depended on it."""
    path: str
    reason: str               # unreadable | vanished | not-utf8 | invalid | unknown | error
    detail: str
    skipped: str
    publisher: str | None = None
    brain: str | None = None
    affects: dict = dataclasses.field(default_factory=dict)
    files: set = dataclasses.field(default_factory=set)
    item_set: set = dataclasses.field(default_factory=set)

    def as_json(self):
        return {k: v for k, v in dataclasses.asdict(self).items()
                if k not in PRIVATE and v not in (None, [], {})}


@dataclasses.dataclass
class Capture:
    rel: str                  # relative to the publisher's raw/ folder, e.g. web/00000000-x.md
    front: dict
    item: str | None          # source_id
    superseded: bool = False


@dataclasses.dataclass
class Missing:
    """A capture known to have existed (hash record or a brain citation) that is not in raw/ now.

    `evidence` proves the file existed; `pointers` say whose it was: ("file name", {items}) and one
    ("<brain> <page>", {item}) per wiki page listing the file with a single item. `owner` is one of
    attributed | ambiguous (several items fit, nothing decides) | conflicting (sources disagree) |
    none (no catalogue item fits) | unknown (the catalogue could not be read).
    """
    evidence: list = dataclasses.field(default_factory=list)
    pages: list = dataclasses.field(default_factory=list)    # (source, item) from wiki pages
    pointers: list = dataclasses.field(default_factory=list)
    candidates: list = dataclasses.field(default_factory=list)
    item: str | None = None
    owner: str = "none"       # ... or changed (its evidence changed during the audit)
    recorded: bool = False                                    # the hash record lists it
    cited_by: list = dataclasses.field(default_factory=list)
    cited_pages: set = dataclasses.field(default_factory=set)  # workspace paths of the pages citing it
    changed_sources: list = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Publisher:
    name: str
    folder: pathlib.Path
    failed: bool = False                  # an unexpected error interrupted loading
    sources: dict = dataclasses.field(default_factory=dict)
    sources_state: str = "missing"        # ok | missing | unreadable | invalid
    catalogue_state: str = "missing"      # ok | missing | unreadable
    rows: dict = dataclasses.field(default_factory=dict)
    lines: dict = dataclasses.field(default_factory=dict)       # item -> catalogue line numbers
    captures: dict = dataclasses.field(default_factory=dict)     # rel -> Capture (readable, has frontmatter)
    hashes: dict = dataclasses.field(default_factory=dict)       # rel -> FileHashes of every readable file
    unreadable: dict = dataclasses.field(default_factory=dict)   # rel -> reason (could not be read)
    unidentified: set = dataclasses.field(default_factory=set)   # read, but no usable source_id
    blocked: list = dataclasses.field(default_factory=list)      # raw sub-folders that could not be listed
    by_item: dict = dataclasses.field(default_factory=dict)      # source_id -> [Capture]
    staging: set = dataclasses.field(default_factory=set)
    fetched: dict = dataclasses.field(default_factory=dict)     # raw path -> crawl-log lines that wrote it
    examples: set = dataclasses.field(default_factory=set)
    manifest_state: str = "missing"       # ok | missing | unreadable | invalid
    recorded: dict = dataclasses.field(default_factory=dict)
    bad_entries: list = dataclasses.field(default_factory=list)
    deleted: list = dataclasses.field(default_factory=list)      # recorded captures that are gone
    changed: set = dataclasses.field(default_factory=set)        # captures edited after capture
    missing: dict = dataclasses.field(default_factory=dict)      # rel -> Missing
    lost: dict = dataclasses.field(default_factory=dict)         # item -> evidence of an earlier capture
    partial: dict = dataclasses.field(default_factory=dict)      # item with valid captures -> missing rels
    unclear: dict = dataclasses.field(default_factory=dict)      # item -> missing rels that may be its
    unknown: dict = dataclasses.field(default_factory=dict)      # item -> unreadable files/folders that may hold it
    changed_rels: set = dataclasses.field(default_factory=set)   # raw files that changed during the audit
    unstable_own: dict = dataclasses.field(default_factory=dict)  # item -> its own captures changed during the audit
    unstable: dict = dataclasses.field(default_factory=dict)     # item -> evidence about it changed during the audit

    def valid(self, item):
        """Captures of the item that are present, readable, identified and not edited after capture."""
        return [c for c in self.by_item.get(item, []) if c.rel not in self.changed]

    def hash_status(self, rel):
        if self.manifest_state != "ok":
            return "no-record" if self.manifest_state == "missing" else "unknown"
        if rel in self.changed:
            return "changed"
        return "verified" if rel in self.recorded else "unrecorded"

    def state(self, item):
        if item in self.unstable_own:
            return "changed"  # its captures (or the catalogue) changed during the audit: nothing is settled
        if self.valid(item):
            return "captured"
        if self.by_item.get(item):
            return "damaged"  # its only captures were edited after capture: a confirmed problem
        if item in self.unstable:
            return "changed"  # what shows whether it was captured changed during the audit
        # A present file that cannot be read (or an unlisted folder) may hold the capture: never claim "lost".
        for state, found in (("unknown", self.unknown), ("lost", self.lost), ("unclear", self.unclear)):
            if item in found:
                return state
        return "awaiting-speakers" if item in self.staging else "uncaptured"

    def in_blocked(self, rel):
        return any(b == "." or rel == b or rel.startswith(b + "/") for b in self.blocked)

    def present(self, rel):
        """True: in raw/; False: known missing; None: cannot tell (unlisted folder)."""
        if rel in self.hashes or rel in self.unreadable:
            return True
        return None if self.in_blocked(rel) else False


def location_file(brain, where):
    """`wiki/x.md:12`, `selection.yaml (tier A)` or `library/people.yaml (...)` -> the workspace path."""
    path = re.sub(r":\d+$", "", where.split(" (", 1)[0])
    return path if brain is None else f"{brain}/{path}"


def file_signature(info):
    """What identifies one version of a file: size, modification time and file id (a replacement changes it)."""
    return (info.st_size, info.st_mtime_ns, info.st_ino)


def visible(name):
    """Names the audit reads in a listing (hidden files and lock files are not captures or pages)."""
    return not name.startswith(".") and not name.endswith(".lock")


def describe_change(kind, before, after, during_read=False):
    if kind == "list":
        if after == "missing":
            return "folder disappeared while the audit was running"
        if before == "missing":
            return "folder appeared while the audit was running"
        gone, new = set(before[0]) - set(after[0]), set(after[0]) - set(before[0])
        parts = [f"appeared: {', '.join(sorted(new))}"] * bool(new) + [f"disappeared: {', '.join(sorted(gone))}"] * bool(gone)
        return "entries changed while the audit was running (" + ("; ".join(parts) or "folder modified") + ")"
    if after == "missing":
        return "disappeared while the audit was running (renamed or deleted)"
    if before == "missing":
        return "appeared while the audit was running"
    if kind == "exists":
        return f"changed from {before} to {after} while the audit was running"
    if during_read:
        return "changed while the audit was reading it"
    return "was modified or replaced after the audit read it"


def one_line(exc):
    """An error as one line; OS errors by their reason only (the path is reported separately)."""
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return " ".join(str(exc).split())


def yaml_problem(exc):
    """`problem (line N, column M)` for a YAML error instead of PyYAML's multi-line excerpt."""
    mark = getattr(exc, "problem_mark", None)
    problem = getattr(exc, "problem", None)
    if problem and mark is not None:
        return f"{problem} (line {mark.line + 1}, column {mark.column + 1})"
    return one_line(exc)


def surrogate_free(value):
    """Undecodable filename bytes (surrogate escapes) as visible \\xNN text, so JSON and text can be printed."""
    if isinstance(value, str):
        if any(0xDC80 <= ord(c) <= 0xDCFF for c in value):
            return value.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
        return value
    if isinstance(value, dict):
        return {surrogate_free(k): surrogate_free(v) for k, v in value.items()}
    if isinstance(value, list):
        return [surrogate_free(v) for v in value]
    return value


def printable(text):
    """Text report lines: control characters (a newline in a file name) shown as escapes."""
    return CONTROL.sub(lambda m: f"\\x{ord(m[0]):02x}", text)


class Audit:
    def __init__(self, workspace: pathlib.Path):
        self.ws = workspace
        self.library = brainlib.library_dir(workspace)
        self.findings: list[Finding] = []
        self.unchecked: list[Unchecked] = []
        self.publishers: dict[str, Publisher] = {}
        self.brains: list[dict] = []
        self.brain_refs: list[dict] = []
        self.by_key: dict = {}
        self.citations_of: dict = {}     # library path -> [(brain, where)]
        self.references_of: dict = {}    # `publisher/id` -> [(brain or None, where)]
        self.tiers: dict = {}            # `publisher/id` -> {brain: tier}
        self.observed: dict = {}         # (workspace path, kind) -> (path, what the first read saw)
        self.moved: dict = {}            # workspace path -> how it changed between two reads of this run
        self.changed: dict = {}          # workspace path -> how it changed while the audit ran

    # --- recording --------------------------------------------------------------------------------

    def add(self, severity, code, message, key=None, files=(), items=(), **where):
        """Record a problem. Findings with the same `key` are one problem: a repeat (another brain, or
        people.yaml, meeting the same missing file or unknown item) only widens what it affects."""
        where.setdefault("certainty", CERTAINTY[severity])
        item, publisher = where.get("item"), where.get("publisher")
        if item and "/" not in item and publisher:
            where["item"] = item = f"{publisher}/{item}"
        files = set(files) | ({where["path"]} if str(where.get("path") or "").startswith("library/") else set())
        items = set(items) | ({item} if item else set())
        if key is not None and key in self.by_key:
            found = self.by_key[key]
            found.files |= files
            found.item_set |= items
            found.refs = list(dict.fromkeys(found.refs + list(where.get("refs") or [])))
            found.candidates = list(dict.fromkeys(found.candidates + list(where.get("candidates") or [])))
            return found
        if where.get("refs"):
            where["refs"] = list(dict.fromkeys(where["refs"]))
        finding = Finding(severity, code, message, key=key, files=files, item_set=items, **where)
        self.findings.append(finding)
        if key is not None:
            self.by_key[key] = finding
        return finding

    def skip(self, path, reason, detail, skipped, **where):
        path = self.rel(path) if isinstance(path, pathlib.Path) else path
        entry = Unchecked(path, reason, detail, skipped, **where)
        if path.startswith("library/"):
            entry.files.add(path)
        self.unchecked.append(entry)
        return entry

    def mark(self, cause, items=(), files=(), fallback=None):
        """Attach items and cited files whose check depended on an unreadable `cause` (a workspace path).
        One entry per cause, however many brains were affected by it."""
        entry = next((u for u in self.unchecked if u.path == cause), None)
        if entry is None:
            reason, detail, skipped, publisher = fallback or ("unknown", "could not be checked", "", None)
            entry = self.skip(cause, reason, detail, skipped, publisher=publisher)
        entry.item_set |= set(items)
        entry.files |= set(files)

    def rel(self, path: pathlib.Path) -> str:
        return path.relative_to(self.ws).as_posix() if path.is_relative_to(self.ws) else str(path)

    def guarded(self, what, skipped, step, *args, **where):
        """Run one unit of checks; an unexpected error is reported and the audit carries on."""
        try:
            step(*args)
            return True
        except Exception as exc:  # noqa: BLE001 - damaged input must never stop the whole audit
            self.skip(what, "error", f"{type(exc).__name__}: {one_line(exc)}", skipped, **where)
            return False

    # --- reading helpers (never write) ------------------------------------------------------------

    # --- what the audit saw, so changes during the audit can be found -----------------------------

    def observe(self, path, kind, value):
        """Remember what one read saw. A different answer later in the same run means the path changed."""
        key = (self.rel(path), kind)
        first = self.observed.setdefault(key, (path, value))
        if first[1] != value:
            self.moved.setdefault(key[0], describe_change(kind, first[1], value, during_read=True))

    @staticmethod
    def current(path, kind):
        """The same observation made now, without recording it."""
        try:
            if kind == "exists":
                return "dir" if stat.S_ISDIR(path.stat().st_mode) else "file"
            if kind == "stat":
                return file_signature(path.stat())
            if kind == "content":
                with open(path, "rb") as handle:
                    return hashlib.sha256(handle.read()).hexdigest()
            return (tuple(sorted(n for n in os.listdir(path) if visible(n))), path.stat().st_mtime_ns)
        except (FileNotFoundError, NotADirectoryError):
            return "missing"
        except OSError:
            return "error"

    def recheck(self):
        """Paths that changed since the audit read them: {workspace path: what changed}. Folder listings also
        name each entry that appeared or disappeared."""
        changed = dict(self.moved)
        for (rel, kind), (path, value) in self.observed.items():
            now = self.current(path, kind)
            if now == value or now == "error":
                continue
            changed.setdefault(rel, describe_change(kind, value, now))
            if kind == "list" and isinstance(value, tuple) and isinstance(now, tuple):
                before, after = set(value[0]), set(now[0])
                for name in sorted(before ^ after):
                    how = "appeared" if name in after else "disappeared"
                    changed.setdefault(f"{rel}/{name}", f"{how} while the audit was running (in {rel}/)")
        return changed

    def probe(self, path):
        """'file' | 'dir' | 'missing' | 'error' (plus the error)."""
        try:
            mode = path.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            self.observe(path, "exists", "missing")
            return "missing", None
        except OSError as exc:
            return "error", exc
        kind = "dir" if stat.S_ISDIR(mode) else "file"
        self.observe(path, "exists", kind)
        return kind, None

    def read_bytes(self, path, skipped, **where):
        try:
            before = file_signature(path.stat())
        except OSError:
            before = None
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            if before is not None:  # it was there a moment ago
                self.observe(path, "stat", before)
            self.observe(path, "stat", "missing")
            self.skip(path, "vanished", "disappeared during the scan; run the audit again", skipped, **where)
            return None
        except OSError as exc:
            self.skip(path, "unreadable", one_line(exc), skipped, **where)
            return None
        try:
            after = file_signature(path.stat())
        except OSError:
            after = "missing"
        if before is not None:
            self.observe(path, "stat", before)
        self.observe(path, "stat", after)  # differs from `before` if it changed while being read
        if len(data) <= CONTENT_CHECK_LIMIT:  # small files: compare content too (timestamps can be coarse)
            self.observe(path, "content", hashlib.sha256(data).hexdigest())
        return data

    def decode(self, data, path, skipped, **where):
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            self.add("integrity", "file-not-utf8", f"not UTF-8 text (invalid byte at offset {exc.start})",
                     path=self.rel(path), **where)
            self.skip(path, "not-utf8", f"invalid byte at offset {exc.start}", skipped, **where)
            return None
        return text.removeprefix("\ufeff").replace("\r\n", "\n")

    def read_text(self, path, skipped, **where):
        data = self.read_bytes(path, skipped, **where)
        return None if data is None else self.decode(data, path, skipped, **where)

    def parse_yaml(self, text, path, code, skipped, label="YAML", **where):
        try:
            return yaml.safe_load(text), True
        except Exception as exc:  # noqa: BLE001 - YAMLError, and ValueError for impossible dates
            message = f"invalid {label}: {yaml_problem(exc)}"
            self.add("integrity", code, message, path=self.rel(path), **where)
            self.skip(path, "invalid", message, skipped, **where)
            return None, False

    def load_yaml(self, path, code, skipped, **where):
        """(data, state) with state ok | missing | unreadable | invalid."""
        kind, exc = self.probe(path)
        if kind == "missing":
            return None, "missing"
        if kind == "error":
            self.skip(path, "unreadable", one_line(exc), skipped, **where)
            return None, "unreadable"
        text = self.read_text(path, skipped, **where)
        if text is None:
            return None, "unreadable"
        data, ok = self.parse_yaml(text, path, code, skipped, **where)
        return data, "ok" if ok else "invalid"

    def split_front(self, text, path, code, skipped, **where):
        """(frontmatter dict | None, had frontmatter)."""
        match = FRONTMATTER.match(text)
        if not match:
            if text.partition("\n")[0].rstrip() != "---":
                return None, False
            # It opens a frontmatter block that never closes: its fields are unread, not absent.
            self.add("integrity", code, "frontmatter is not closed (no second `---` line)", path=self.rel(path),
                     **where)
            self.skip(path, "invalid", "frontmatter is not closed", skipped, **where)
            return None, True
        front, ok = self.parse_yaml(match.group(1), path, code, skipped, label="frontmatter YAML", **where)
        if not ok:
            return None, True
        if front is not None and not isinstance(front, dict):
            self.add("integrity", code, "frontmatter is not a mapping", path=self.rel(path), **where)
            self.skip(path, "invalid", "frontmatter is not a mapping", skipped, **where)
            return None, True
        return front or {}, True

    def walk(self, root, skipped, exclude=(), **where):
        """Files under root (no hidden files, links or lock files) and the folders that could not be listed."""
        files, blocked = [], []

        def failed(path, exc):
            reason = "vanished" if isinstance(exc, FileNotFoundError) else "unreadable"
            detail = "disappeared during the scan; run the audit again" if reason == "vanished" else one_line(exc)
            self.skip(path, reason, detail, skipped, **where)
            blocked.append(path)

        for directory, folders, names in os.walk(root, onerror=lambda e: failed(pathlib.Path(e.filename or root), e)):
            base = pathlib.Path(directory)
            self.observe_listing(base, folders + names)
            keep = []
            for name in sorted(folders):
                if name.startswith(".") or (base == root and name in exclude):
                    continue
                try:
                    if not brainlib.is_directory_link(base / name):
                        keep.append(name)
                except OSError as exc:
                    failed(base / name, exc)
            folders[:] = keep
            for name in sorted(names):
                path = base / name
                if name.startswith(".") or name.endswith(".lock"):
                    continue
                try:
                    if path.is_symlink():
                        continue
                except OSError as exc:
                    failed(path, exc)
                    continue
                files.append(path)
        return files, blocked

    def observe_listing(self, folder, names):
        try:
            mtime = folder.stat().st_mtime_ns
        except OSError:
            return
        self.observe(folder, "list", (tuple(sorted(n for n in names if visible(n))), mtime))

    def listdir(self, folder, skipped, **where):
        try:
            entries = sorted(folder.iterdir())
            self.observe_listing(folder, [e.name for e in entries])
            return entries
        except FileNotFoundError:
            self.skip(folder, "vanished", "disappeared during the scan; run the audit again", skipped, **where)
        except OSError as exc:
            self.skip(folder, "unreadable", one_line(exc), skipped, **where)
        return []

    # --- run --------------------------------------------------------------------------------------

    def run(self):
        kind, exc = self.probe(self.library)
        if kind == "error":
            self.skip(self.library, "unreadable", one_line(exc), "the whole library")
        elif kind == "dir":
            for folder in self.listdir(self.library, "publishers in the library"):
                self.discover_publisher(folder)
            self.guarded(self.library, "sources.yaml `supersedes` checks", self.check_supersedes)
            self.guarded(self.library / "people.yaml", "people.yaml checks", self.check_people)
        refs = []
        for brain in self.discover_brains():
            loaded = {}
            if self.guarded(brain, "this brain's references", lambda b=brain: loaded.update(self.load_brain(b)),
                            brain=brain.name):
                refs.append(loaded)
        self.brain_refs = refs
        for loaded in refs:  # one index of every citation and reference, shared by all reports and filters
            for target, locations in loaded["files"].items():
                self.citations_of.setdefault(target, []).extend((loaded["name"], where) for where in locations)
            for address, locations in loaded["items"].items():
                self.references_of.setdefault(address, []).extend((loaded["name"], where) for where in locations)
        # Everything is read. Whatever changed since it was read cannot back a confirmed conclusion.
        self.mark_unstable(self.recheck())
        for pub in self.publishers.values():
            self.guarded(pub.folder, "matching missing captures to items", self.find_missing, pub, refs,
                         publisher=pub.name)
        for pub in self.publishers.values():
            if not pub.failed:
                self.guarded(pub.folder, "raw captures against the catalogue", self.check_publisher_items, pub,
                             publisher=pub.name)
        for brain_refs in refs:
            self.guarded(self.ws / brain_refs["name"], "this brain's references", self.check_brain, brain_refs,
                         brain=brain_refs["name"])
        late = {path: how for path, how in self.recheck().items() if path not in self.changed}
        if late:  # changed while the findings were being worked out: mark what depends on it afterwards
            self.mark_unstable(late)
            for pub in self.publishers.values():
                for rel, missing in sorted(pub.missing.items()):
                    if missing.owner == "changed":
                        self.owner_question(pub, rel, missing)
        self.settle()
        self.finish()
        self.demote()
        return self

    def settle(self):
        """One open question per path that changed during the audit, marking what depended on it."""
        for path, how in sorted(self.changed.items()):
            parts = path.split("/")
            publisher = parts[1] if parts[0] == "library" and len(parts) > 2 else None
            brain = next((b["name"] for b in self.brain_refs if path.startswith(b["name"] + "/")), None)
            items, files = self.depending_on(path), {path} if path.startswith("library/") else set()
            entry = next((u for u in self.unchecked if u.path == path), None)
            if entry is None:
                entry = self.skip(path, "changed", how, "conclusions that depend on it (reported as uncertain; "
                                  "run the audit again for a settled answer)", publisher=publisher, brain=brain)
            entry.item_set |= items
            entry.files |= files

    def depending_on(self, path):
        """Items whose status the audit read from `path`: a capture's own item and the items its name fits,
        or the items a brain page names."""
        items = set()
        parts = path.split("/")
        if parts[0] == "library" and len(parts) > 3 and parts[2] == "raw" and parts[1] in self.publishers:
            pub, rel = self.publishers[parts[1]], "/".join(parts[3:])
            capture = pub.captures.get(rel)
            items |= {f"{pub.name}/{capture.item}"} if capture and capture.item else set()
            items |= {f"{pub.name}/{i}" for i in self.name_candidates(pub, rel)}
        for refs in self.brain_refs:
            for address, locations in refs["items"].items():
                if any(location_file(refs["name"], w) == path for w in locations):
                    items.add(address)
        return items

    def demote(self):
        """No confirmed conclusion may rest on an input that changed while the audit ran: such findings become
        uncertain, naming the changed inputs and keeping what they would have said as `severity_as_read`."""
        if not self.changed:
            return
        changed = set(self.changed)
        for f in self.findings:
            reasons = ({f.path} | f.files) & changed
            for address in (f.item_set if f.code in CAPTURE_STATE else ()):
                pub = self.publishers.get(address_publisher(address) or "")
                item = address.partition("/")[2]
                if pub and item in pub.rows and pub.state(item) == "changed":
                    reasons |= set(pub.unstable_own.get(item, []) + pub.unstable.get(item, []))
            if f.brain:  # a problem of one brain rests on that brain's own files
                evidence = [location_file(f.brain, where) for where in f.refs] or [f.path or ""]
            else:
                evidence = [location_file(c["brain"], c["where"])
                            for c in f.affects.get("citations", []) + f.affects.get("references", [])]
            if f.code in BRAIN_EVIDENCE and evidence and all(e in changed for e in evidence):
                reasons |= set(evidence)  # every brain claim behind it changed
            if not reasons:
                continue
            f.changed_during_audit = sorted(reasons)
            if f.severity != "uncertain":
                f.severity_as_read, f.severity, f.certainty = f.severity, "uncertain", "uncertain"
                f.message = "not confirmed, its inputs changed during the audit (run it again); as read: " + f.message

    def finish(self):
        """Fill in what each problem and unchecked entry affects, from the shared index."""
        for entry in [*self.findings, *self.unchecked]:
            entry.affects = self.affects(entry.files, entry.item_set, entry.brain)

    def affects(self, files, items, brain=None):
        citations = list(dict.fromkeys((b, w, f) for f in sorted(files) for b, w in self.citations_of.get(f, [])))
        references = list(dict.fromkeys((b, w, i) for i in sorted(items) for b, w in self.references_of.get(i, [])))
        brains = {b for b, _, _ in citations} | {b for b, _, _ in references if b} | ({brain} if brain else set())
        publishers = {file_publisher(f) for f in files} | {i.partition("/")[0] for i in items if "/" in i}
        return {"items": sorted(items), "brains": sorted(brains), "publishers": sorted(p for p in publishers if p),
                "citations": [{"brain": b, "where": w, "file": f} for b, w, f in citations],
                "references": [{"brain": b, "where": w, "item": i} for b, w, i in references]}

    def discover_publisher(self, folder):
        if folder.name.startswith("."):
            return
        kind, exc = self.probe(folder)
        if kind == "error":
            self.skip(folder, "unreadable", one_line(exc), "this publisher", publisher=folder.name)
        elif kind == "missing":
            self.skip(folder, "vanished", "disappeared during the scan; run the audit again", "this publisher",
                      publisher=folder.name)
        elif kind == "dir":
            try:
                link = brainlib.is_directory_link(folder)
            except OSError:
                link = False
            if link:
                return
            pub = Publisher(folder.name, folder)
            self.publishers[pub.name] = pub
            if not self.guarded(folder, "the rest of this publisher", self.load_publisher, pub, publisher=pub.name):
                pub.failed = True

    def discover_brains(self):
        brains = []
        for entry in self.listdir(self.ws, "brains in the workspace"):
            if entry.name.startswith(".") or entry.name == "library":
                continue
            kind, _ = self.probe(entry)
            if kind != "dir":
                continue
            card, exc = self.probe(entry / "brain.md")
            if card == "file":
                brains.append(entry)
            elif card == "error":
                self.skip(entry, "unreadable", one_line(exc), "whether this folder is a brain, and its references",
                          brain=entry.name)
        return brains

    # --- publishers -------------------------------------------------------------------------------

    def load_publisher(self, pub: Publisher):
        folder = pub.folder
        states = {name: self.probe(folder / name)[0] for name in ("sources.yaml", "catalogue.tsv", "raw")}
        if all(state == "missing" for state in states.values()):
            self.add("warning", "publisher-empty",
                     "library folder has no sources.yaml, catalogue.tsv or raw/; not a publisher?",
                     publisher=pub.name, path=self.rel(folder))
            return
        self.load_sources(pub, folder / "sources.yaml")
        self.load_catalogue(pub, folder / "catalogue.tsv")
        self.load_raw(pub, folder / "raw")
        self.load_manifest(pub, folder / ".capture-hashes.json")
        self.load_crawl_log(pub, folder / "crawl-log.md")
        for sub, target in (("staging", pub.staging), ("examples", pub.examples)):
            path = folder / sub
            kind, exc = self.probe(path)
            if kind == "error":
                self.skip(path, "unreadable", one_line(exc), f"{sub} files", publisher=pub.name)
            elif kind == "dir":
                for entry in self.listdir(path, f"{sub} files", publisher=pub.name):
                    name = entry.name
                    if sub == "examples" and name.endswith(".yaml"):
                        target.add(name.removesuffix(".yaml"))
                    elif sub == "staging":
                        target.update(name.removesuffix(s) for s in STAGING_SUFFIXES if name.endswith(s))
        if pub.catalogue_state == "missing" and not (pub.hashes or pub.unreadable):
            self.add("pending", "not-catalogued", "publisher has no catalogue.tsv yet (run the catalogue step)",
                     publisher=pub.name)

    def load_crawl_log(self, pub, path):
        """Which raw files the capture tools logged writing (`fetched: <path>`, or `-> <path>` for videos).
        Capture tools never overwrite a file, so a path logged twice was captured again after it was gone."""
        if self.probe(path)[0] != "file":
            return
        text = self.read_text(path, "the crawl log (whether a capture was written more than once)", publisher=pub.name)
        for line in (text or "").splitlines():
            for match in CRAWL_LOG_CAPTURE.finditer(line):
                pub.fetched.setdefault(match.group(1).replace("\\", "/"), []).append(line.strip())

    def load_sources(self, pub, path):
        where = dict(publisher=pub.name)
        skipped = "catalogue `source` column and `supersedes` checks for this publisher"
        data, pub.sources_state = self.load_yaml(path, "sources-yaml-invalid", skipped, **where)
        if pub.sources_state == "missing":
            self.add("warning", "sources-yaml-missing", "publisher has no sources.yaml", path=self.rel(path), **where)
            return
        if pub.sources_state != "ok":
            return
        data = data or {}
        entries = data.get("sources") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(entries if entries is not None else [], list):
            self.add("integrity", "sources-yaml-invalid", "expected a mapping with a `sources:` list",
                     path=self.rel(path), **where)
            self.skip(path, "invalid", "expected a mapping with a `sources:` list", skipped, **where)
            pub.sources_state = "invalid"
            return
        declared = data.get("publisher")
        if declared is not None and str(declared) != pub.name:
            self.add("warning", "sources-publisher-mismatch",
                     f"sources.yaml declares publisher `{declared}` but lives in library/{pub.name}/",
                     path=self.rel(path), **where)
        for number, entry in enumerate(entries or [], 1):
            if not isinstance(entry, dict) or not entry.get("id") or isinstance(entry["id"], (dict, list)):
                self.add("integrity", "sources-yaml-invalid", f"source entry {number} has no usable `id`",
                         path=self.rel(path), **where)
                continue
            source_id = str(entry["id"])
            if source_id in pub.sources:
                self.add("warning", "sources-duplicate-id", f"source id `{source_id}` is declared twice",
                         path=self.rel(path), **where)
            pub.sources[source_id] = entry

    def load_catalogue(self, pub, path):
        where = dict(publisher=pub.name)
        skipped = ("catalogue rows; matching raw captures to catalogue items; people.yaml and brain references "
                   f"to {pub.name} items")
        kind, exc = self.probe(path)
        if kind == "missing":
            return
        pub.catalogue_state = "unreadable"
        if kind == "error":
            self.skip(path, "unreadable", one_line(exc), skipped, **where)
            return
        text = self.read_text(path, skipped, **where)
        if text is None:
            return
        pub.catalogue_state = "ok"
        where["path"] = self.rel(path)
        lines = text.split("\n")
        if not lines[0].strip():
            if any(line.strip() for line in lines[1:]):
                self.add("integrity", "catalogue-header", "catalogue has rows but no header line", **where)
            return
        header = lines[0].split("\t")
        if "id" not in header:
            self.add("integrity", "catalogue-header", "catalogue header has no `id` column; rows cannot be read",
                     **where)
            self.skip(path, "invalid", "no `id` column", skipped, publisher=pub.name)
            pub.catalogue_state = "unreadable"
            return
        missing = [c for c in lr.CATALOGUE_COLUMNS if c not in header]
        if missing:
            self.add("warning", "catalogue-header", f"catalogue header lacks columns: {', '.join(missing)}", **where)
        first_line = {}
        for number, line in enumerate(lines[1:], 2):
            if not line.strip():
                continue
            fields = line.split("\t")
            if len(fields) > len(header):
                self.add("integrity", "catalogue-row-shape",
                         f"line {number} has {len(fields)} fields for {len(header)} columns "
                         "(a tab inside a field shifts every later column)", **where)
            elif len(fields) < len(header):
                self.add("warning", "catalogue-row-shape",
                         f"line {number} has {len(fields)} fields for {len(header)} columns", **where)
            row = dict(zip(header, fields))
            item = row.get("id", "").strip()
            if not item:
                self.add("integrity", "catalogue-empty-id", f"line {number} has an empty id", **where)
                continue
            if item in first_line:
                self.add("integrity", "catalogue-duplicate-id",
                         f"id appears on lines {first_line[item]} and {number}; tools keep only the last row",
                         item=item, **where)
            first_line.setdefault(item, number)
            pub.lines.setdefault(item, []).append(number)
            pub.rows[item] = row
            self.check_row(pub, item, row, number, where)

    def check_row(self, pub, item, row, number, where):
        if item.split("-", 1)[0] not in ITEM_PREFIXES or "-" not in item:
            self.add("warning", "catalogue-id-format",
                     f"line {number}: id does not start with one of {', '.join(sorted(p + '-' for p in ITEM_PREFIXES))}",
                     item=item, **where)
        kind = row.get("kind", "").strip()
        if kind and kind not in KINDS:
            self.add("warning", "catalogue-kind", f"line {number}: unknown kind `{kind}`", item=item, **where)
        published = row.get("published", "").strip()
        if published:
            try:
                lr.publication_date(published)
            except ValueError:
                self.add("warning", "catalogue-date", f"line {number}: published `{published}` is not "
                         "YYYY, YYYY-MM or YYYY-MM-DD", item=item, **where)
        source = row.get("source", "").strip()
        if source and pub.sources_state == "ok" and source not in pub.sources:
            self.add("integrity", "catalogue-unknown-source",
                     f"line {number}: source `{source}` is not declared in sources.yaml", item=item, **where)

    def load_raw(self, pub, raw):
        kind, exc = self.probe(raw)
        skipped = "hash checks and catalogue matching for the captures in this folder"
        if kind == "missing":
            return
        if kind != "dir":
            detail = one_line(exc) if exc else "raw is not a folder"
            self.skip(raw, "unreadable", detail, skipped, publisher=pub.name)
            pub.blocked.append(".")
            return
        files, blocked = self.walk(raw, skipped, publisher=pub.name)
        pub.blocked += ["." if b == raw else b.relative_to(raw).as_posix() for b in blocked]
        for path in files:
            rel = path.relative_to(raw).as_posix()
            where = dict(publisher=pub.name, path=self.rel(path))
            skipped = "hash check and which catalogue item this capture belongs to"
            data = self.read_bytes(path, skipped, publisher=pub.name)
            if data is None:
                pub.unreadable[rel] = self.unchecked[-1].reason
                continue
            pub.hashes[rel] = hashes.data_hashes(data)
            if path.suffix != ".md":
                self.add("warning", "raw-unexpected-file", "non-markdown file in raw/", **where)
                continue
            text = self.decode(data, path, "which catalogue item this capture belongs to", publisher=pub.name)
            if text is None:
                pub.unidentified.add(rel)
                continue
            front, had = self.split_front(text, path, "raw-frontmatter", "which catalogue item this capture "
                                          "belongs to", publisher=pub.name)
            if front is None:
                if not had:
                    self.add("integrity", "raw-frontmatter", "raw file has no frontmatter", **where)
                pub.unidentified.add(rel)
                continue
            item = front.get("source_id")
            item = str(item).strip() if item not in (None, "") and not isinstance(item, (dict, list)) else None
            if not item:
                self.add("integrity", "raw-missing-source-id", "raw frontmatter has no usable source_id", **where)
                pub.unidentified.add(rel)
            declared = front.get("publisher")
            if declared is None:
                self.add("warning", "raw-publisher-missing", "raw frontmatter has no publisher", item=item, **where)
            elif str(declared) != pub.name:
                self.add("integrity", "raw-publisher-mismatch",
                         f"raw frontmatter says publisher `{declared}` but the file is in library/{pub.name}/",
                         item=item, **where)
            capture = Capture(rel, front, item)
            pub.captures[rel] = capture
            if item:
                pub.by_item.setdefault(item, []).append(capture)
        for capture in pub.captures.values():
            target = capture.front.get("supersedes")
            if target in (None, ""):
                continue
            where = dict(publisher=pub.name, item=capture.item, path=self.rel(raw / capture.rel))
            folder = capture.rel.rsplit("/", 1)[0] if "/" in capture.rel else ""
            if not isinstance(target, str) or "/" in target or "\\" in target:
                self.add("integrity", "raw-supersedes-missing", "`supersedes` must be the file name of an earlier "
                         "capture in the same folder", **where)
                continue
            previous = f"{folder}/{target}" if folder else target
            present = pub.present(previous)
            if present is None:
                continue  # its folder could not be listed; already reported as unchecked
            if present:
                if previous in pub.captures:
                    pub.captures[previous].superseded = True
            else:
                self.add("integrity", "raw-supersedes-missing",
                         f"supersedes `{target}`, which is not in raw/{folder or '.'}/", **where)

    def load_manifest(self, pub, path):
        where = dict(publisher=pub.name)
        raw = pub.folder / "raw"
        skipped = f"capture-hash comparison for library/{pub.name}/raw/ (edited or deleted captures)"
        kind, exc = self.probe(path)
        if kind == "missing":
            count = len(pub.hashes) + len(pub.unreadable)
            if count:
                self.add("warning", "capture-hashes-missing",
                         f"{plural(count, 'raw file')}, but no capture hashes were ever recorded "
                         "(raw_guard.py record --init once)", path=self.rel(path), **where)
            return
        pub.manifest_state = "unreadable"
        if kind == "error":
            self.skip(path, "unreadable", one_line(exc), skipped, **where)
            return
        text = self.read_text(path, skipped, **where)
        if text is None:
            return
        pub.manifest_state = "invalid"
        try:
            data = json.loads(text)
        except ValueError as exc:
            problem = f"not valid JSON: {one_line(exc)}"
        else:
            files = data.get("files") if isinstance(data, dict) else None
            problem = (None if isinstance(data, dict) and data.get("version") == 1 and isinstance(files, dict)
                       else "expected {\"version\": 1, \"files\": {...}}")
        if problem:
            self.add("integrity", "capture-manifest-invalid", f"capture-hash record unusable: {problem}",
                     path=self.rel(path), **where)
            self.skip(path, "invalid", problem, skipped, **where)
            return
        pub.manifest_state = "ok"
        for name, digest in files.items():
            parts = pathlib.PurePosixPath(name).parts
            if (isinstance(digest, str) and DIGEST.fullmatch(digest) and name and not name.startswith("/")
                    and "\\" not in name and ".." not in parts and "." not in parts):
                pub.recorded[name] = digest
            else:
                pub.bad_entries.append(name)
        if pub.bad_entries:
            message = f"{plural(len(pub.bad_entries), 'entry')} malformed (bad path or digest); skipped"
            self.add("integrity", "capture-manifest-invalid", message, path=self.rel(path),
                     refs=[printable(n) for n in pub.bad_entries], **where)
            self.skip(path, "invalid", message, "hash checks for those entries; every other entry was checked",
                      **where)
        for name, digest in pub.recorded.items():
            if name in pub.hashes:
                if not hashes.matches(pub.hashes[name], digest):
                    pub.changed.add(name)  # reported by check_publisher_items, once every edit is known
            elif name in pub.unreadable or pub.in_blocked(name):
                continue  # reported as unchecked
            else:
                kind, exc = self.probe(raw / name)
                if kind == "missing":
                    pub.deleted.append(name)
                elif kind == "error":
                    self.skip(raw / name, "unreadable", one_line(exc), "hash check for this capture", **where)
                else:
                    self.skip(raw / name, "unknown", "recorded, but not a regular capture file (hidden, link "
                              "or folder)", "hash check for this capture", **where)
        unrecorded = sorted(set(pub.hashes) - set(pub.recorded) - set(pub.bad_entries))
        if unrecorded:
            self.add("warning", "capture-unrecorded",
                     f"{plural(len(unrecorded), 'raw file')} {'has' if len(unrecorded) == 1 else 'have'} no capture "
                     "hash yet (review, then raw_guard.py record)",
                     path=self.rel(path), refs=[f"raw/{name}" for name in unrecorded], **where)

    def check_supersedes(self):
        """sources.yaml `supersedes` (reference brains): a source id, `publisher/source-id` or a unique date."""
        for pub in self.publishers.values():
            for source_id, entry in pub.sources.items():
                target = entry.get("supersedes")
                if target is None:
                    continue
                where = dict(publisher=pub.name, path=self.rel(pub.folder / "sources.yaml"))
                if isinstance(target, (dict, list)):
                    self.add("integrity", "sources-supersedes-unknown",
                             f"source `{source_id}`: `supersedes` must be one id, publisher/id or date", **where)
                    continue
                target = str(target)
                scope, slash, identity = target.partition("/")
                if slash:
                    other = self.publishers.get(scope)
                    if other is not None and other.sources_state != "ok":
                        continue  # that sources.yaml could not be read; already reported
                    ok = other is not None and identity in other.sources
                elif DATE.fullmatch(target) and target not in pub.sources:
                    ok = len([s for s, e in pub.sources.items() if str(e.get("published")) == target]) == 1
                else:
                    ok = target in pub.sources and target != source_id
                if not ok:
                    self.add("integrity", "sources-supersedes-unknown",
                             f"source `{source_id}` supersedes `{target}`, which matches no single source", **where)

    def check_people(self):
        path = self.library / "people.yaml"
        skipped = "people.yaml appearance checks"
        data, state = self.load_yaml(path, "people-yaml-invalid", skipped)
        if state != "ok":
            return
        if data is not None and not isinstance(data, dict):
            self.add("integrity", "people-yaml-invalid", "people.yaml is not a mapping", path=self.rel(path))
            self.skip(path, "invalid", "not a mapping", skipped)
            return
        for key, person in (data or {}).items():
            if not isinstance(person, dict):
                continue
            name = str(person.get("name") or key)
            appearances = person.get("appearances")
            if appearances is not None and not isinstance(appearances, list):
                self.add("integrity", "people-yaml-invalid", f"`appearances` of {name} is not a list",
                         path=self.rel(path))
                continue
            for appearance in appearances or []:
                address = str(appearance.get("item", "")) if isinstance(appearance, dict) else ""
                self.references_of.setdefault(address, []).append(
                    (None, f"library/people.yaml (appearance of {name})"))
                self.check_item_reference(address)

    def check_item_reference(self, address):
        """One problem per unknown item, however many brains (and people.yaml) name it. Returns
        (publisher, id) when the item resolves, else None."""
        pub, item, problem, cause = self.resolve_item(address)
        publisher = address_publisher(address)
        if problem:
            code = ("item-invalid" if pub is None and item is None else
                    "item-unknown-publisher" if pub is None else "item-not-in-catalogue")
            # The catalogue is an input: if it changes during the audit, demote() makes this uncertain.
            catalogue = {f"library/{publisher}/catalogue.tsv"} if pub is not None else set()
            self.add("integrity", code, problem, key=("item-ref", address), files=catalogue, publisher=publisher,
                     item=address)
            return None
        if cause:
            self.mark(cause, items={address}, fallback=("unknown", f"{cause} could not be read",
                                                        "whether items of this publisher are catalogued", publisher))
            return None
        return pub, item
    def resolve_item(self, address):
        """`publisher/id` -> (publisher, id, problem, cause): problem is an integrity issue; cause is the
        workspace path (already reported as unchecked) that kept the item from being looked up."""
        publisher, slash, item = address.partition("/")
        if not slash or not publisher or not item or "/" in item:
            return None, None, f"`{address}` is not a <publisher>/<id> address", None
        pub = self.publishers.get(publisher)
        if pub is None:
            if (self.library / publisher).name != publisher or publisher.startswith("."):
                return None, item, f"`{address}` is not a <publisher>/<id> address", None
            kind, _ = self.probe(self.library / publisher)
            if kind in ("error", "dir"):  # a folder we could not load
                return None, item, None, f"library/{publisher}"
            return None, item, f"publisher `{publisher}` does not exist in library/", None
        if pub.failed:
            return pub, item, None, f"library/{publisher}"
        if pub.catalogue_state == "unreadable":
            return pub, item, None, f"library/{publisher}/catalogue.tsv"
        if pub.catalogue_state == "missing":
            return pub, item, f"library/{publisher}/ has no catalogue.tsv", None
        if item not in pub.rows:
            return pub, item, f"`{item}` is not in library/{publisher}/catalogue.tsv", None
        return pub, item, None, None

    # --- missing captures -------------------------------------------------------------------------

    def find_missing(self, pub, all_refs):
        """Decide, without guessing, whose each missing or unreadable capture was.

        A missing capture is attributed only when its evidence agrees on exactly one catalogue item:
        one item fits the capture tools' naming, or wiki pages name one item that the file name does not
        contradict. Several fitting items with nothing to decide is `ambiguous`; sources that point at
        different items is `conflicting`. Both stay uncertain: no item is reported lost because of them.
        """
        if pub.failed:
            return  # its raw/ was not (fully) listed: nothing can be called missing
        for name in pub.deleted:
            missing = pub.missing.setdefault(name, Missing())
            missing.recorded = True
            missing.evidence.append(f"capture-hash manifest recorded raw/{name}")
        for refs in all_refs:
            for target in refs["files"]:
                resolved = self.resolve_file(target)
                if not resolved or resolved[0] != pub.name or resolved[1] != "raw":
                    continue
                rel = resolved[2]
                if pub.present(rel) is not False:
                    continue
                missing = pub.missing.setdefault(rel, Missing())
                missing.cited_by.append(refs["name"])
                missing.cited_pages |= {location_file(refs["name"], where) for where in refs["files"][target]}
                missing.evidence.append(f"{refs['name']} cites raw/{rel}")
                for source, address, page in refs["declared"].get(target, ()):
                    publisher, _, item = address.partition("/")
                    missing.pages.append((source, item if publisher == pub.name else address, page))
        for rel, missing in pub.missing.items():
            self.decide_owner(pub, rel, missing)
            item = missing.item
            if missing.owner == "attributed":
                if pub.by_item.get(item):  # it has other captures: keep them apart from this missing one
                    pub.partial.setdefault(item, []).append(rel)
                else:
                    pub.lost.setdefault(item, []).extend(missing.evidence)
            elif missing.owner in ("ambiguous", "conflicting"):
                for candidate in missing.candidates:
                    if not pub.by_item.get(candidate):
                        pub.unclear.setdefault(candidate, []).append(rel)
            elif missing.owner == "changed":  # no owner, no loss: every item it may concern is unsettled
                for candidate in missing.candidates:
                    pub.unstable.setdefault(candidate, []).append(f"library/{pub.name}/raw/{rel}")
        for rel in sorted(set(pub.unreadable) | pub.unidentified):
            for item in self.name_candidates(pub, rel):
                if not pub.by_item.get(item):
                    pub.unknown.setdefault(item, []).append(f"raw/{rel}")
        for folder in pub.blocked:  # any item without a visible capture may have one in there
            label = "raw/" if folder == "." else f"raw/{folder}/"
            for item in pub.rows:
                if not pub.by_item.get(item):
                    pub.unknown.setdefault(item, []).append(f"{label} (folder could not be listed)")
        # Pages whose claims are unsettled: changed during the audit, or part of a missing capture's changed
        # evidence. Their "written from this item" claims cannot make an item lost.
        unsettled = set(self.changed) | {page for m in pub.missing.values() if m.owner == "changed"
                                         for _, _, page in m.pages}
        for refs in all_refs:  # the brain names the item itself: a page was written from it
            for address, locations in refs["items"].items():
                publisher, _, item = address.partition("/")
                written = [loc for loc in locations if not loc.startswith("selection.yaml")]
                if publisher != pub.name or item not in pub.rows or not written or pub.by_item.get(item):
                    continue
                settled = [loc for loc in written if location_file(refs["name"], loc) not in unsettled]
                if settled:
                    pub.lost.setdefault(item, []).append(f"{refs['name']} wrote {settled[0]} from it")
                else:
                    pub.unstable.setdefault(item, []).append(location_file(refs["name"], written[0]))

    def decide_owner(self, pub, rel, missing):
        if pub.catalogue_state != "ok":
            missing.owner = "unknown"
            return
        names = self.name_candidates(pub, rel)
        pages = {item for _, item, _ in missing.pages}
        missing.pointers = ([("file name", sorted(names))] if names else []) + \
            [(source, [item]) for source, item, _ in missing.pages]
        missing.candidates = sorted(names | (pages & set(pub.rows)))
        unsettled = self.owner_evidence(pub, rel, missing) & set(self.changed)
        if unsettled:  # its evidence changed while the audit ran: neither an owner nor a conflict is known
            missing.owner, missing.item, missing.changed_sources = "changed", None, sorted(unsettled)
        elif len(pages) > 1 or (pages and names and not pages <= names):
            missing.owner = "conflicting"
        elif pages:
            item = next(iter(pages))
            missing.owner, missing.item = ("attributed", item) if item in pub.rows else ("none", None)
        elif len(names) == 1:
            missing.owner, missing.item = "attributed", next(iter(names))
        else:
            missing.owner = "ambiguous" if names else "none"

    @staticmethod
    def owner_evidence(pub, rel, missing):
        """Workspace paths whose content decides a missing capture's story: the file's own entry (a folder
        listing change names each entry that came or went), the catalogue, the hash record, and every page
        that cites it or names its owner."""
        base = f"library/{pub.name}"
        return ({f"{base}/raw/{rel}", f"{base}/catalogue.tsv", f"{base}/.capture-hashes.json"}
                | missing.cited_pages | {page for _, _, page in missing.pages})

    def mark_unstable(self, changed):
        """Record paths that changed during the audit and unsettle what depends on them."""
        self.changed.update(changed)
        for pub in self.publishers.values():
            base = f"library/{pub.name}/"
            rels = {path[len(base) + 4:] for path in changed if path.startswith(base + "raw/")}
            pub.changed_rels |= rels
            for listing in (base + "catalogue.tsv", base + ".capture-hashes.json"):
                if listing in changed:
                    for item in pub.rows:
                        pub.unstable_own.setdefault(item, []).append(listing)
            for rel in rels:
                capture = pub.captures.get(rel)
                if capture and capture.item:
                    pub.unstable_own.setdefault(capture.item, []).append(f"{base}raw/{rel}")
                for item in self.name_candidates(pub, rel):
                    pub.unstable.setdefault(item, []).append(f"{base}raw/{rel}")
            for rel, missing in pub.missing.items():  # a late change: unsettle owners already decided
                if missing.owner != "changed" and self.owner_evidence(pub, rel, missing) & set(changed):
                    for item in set(missing.candidates) | ({missing.item} if missing.item else set()):
                        pub.unstable.setdefault(item, []).append(f"{base}raw/{rel}")
                    missing.owner, missing.item = "changed", None
                    missing.changed_sources = sorted(self.owner_evidence(pub, rel, missing) & set(self.changed))
        for refs in self.brain_refs:  # items named on a changed page: whether they were ingested is unsettled
            for address, locations in refs["items"].items():
                publisher, _, item = address.partition("/")
                pub = self.publishers.get(publisher)
                if pub and item in pub.rows and any(location_file(refs["name"], w) in changed for w in locations):
                    pub.unstable.setdefault(item, []).append(location_file(refs["name"], locations[0]))

    @staticmethod
    def name_candidates(pub, rel):
        """Every catalogue item (captured or not) whose capture the tools could have written at rel."""
        sub, _, filename = rel.partition("/")
        if "/" in filename or not filename.endswith(".md"):
            return set()
        stem = filename.removesuffix(".md")
        dated = re.match(r"\d{8}-", stem)
        body = stem[9:] if dated else stem
        found = set()
        for item, row in pub.rows.items():
            prefix, _, rest = item.partition("-")
            if not rest:
                continue
            if prefix == "yt":
                hit = sub == "yt" and dated and (body == rest or body.startswith(rest + "-"))
            elif prefix == "book":
                hit = sub == "book" and stem == rest
            elif prefix == "doc":
                hit = sub == "doc" and re.fullmatch(re.escape(item) + DOC_SUFFIX, stem)
            else:
                slugs = {rest, lr.slugify(row.get("title", "")) if row.get("title", "").strip() else ""} - {""}
                hit = sub not in ("yt", "book", "doc") and any(
                    re.fullmatch(re.escape(slug) + CAPTURE_SUFFIX, body) for slug in slugs)
            if hit:
                found.add(item)
        return found

    def owner_question(self, pub, rel, missing):
        """The open question of whose a missing capture was: one entry per file, rewritten if a late change
        unsettles an owner question already asked."""
        raw = pub.folder / "raw"
        key = ("owner", pub.name, rel)
        where = dict(publisher=pub.name, path=self.rel(raw / rel), candidates=qualify(pub.name, missing.candidates),
                     items={f"{pub.name}/{c}" for c in missing.candidates},
                     changed_during_audit=list(missing.changed_sources) if missing.owner == "changed" else [])
        if missing.owner == "changed":
            code, message = "capture-owner-changed", (
                "missing capture; the evidence about whose it was changed during the audit ("
                + ", ".join(missing.changed_sources) + "). As read: " + (pointer_text(pub, missing) or "no claims")
                + ". It is not counted against any item; run the audit again")
        elif missing.owner == "conflicting":
            code, message = "capture-owner-conflict", ("missing capture; evidence disagrees on whose it was: "
                                                       + pointer_text(pub, missing) + ". It is not counted against any item")
        elif missing.owner == "ambiguous":
            code, message = "capture-owner-unclear", (
                f"missing capture; it fits {', '.join(qualify(pub.name, missing.candidates))} and nothing decides "
                "which. It is not counted against any item")
        else:
            return
        found = self.by_key.get(key)
        if found is not None:
            found.code, found.message = code, message
            found.item_set |= where["items"]
            found.candidates = where["candidates"]
            found.changed_during_audit = where["changed_during_audit"]
            return
        self.add("uncertain", code, message, key=key, **where)

    def check_publisher_items(self, pub):
        """Raw captures, staging and examples against the catalogue; recorded captures that are gone."""
        raw = pub.folder / "raw"
        for name in sorted(pub.changed):
            capture = pub.captures.get(name)
            item = capture.item if capture else None
            message = "raw file changed after capture (re-crawl instead of editing)"
            if item and not pub.valid(item):
                message += f"; {pub.name}/{item} has no unedited capture left, so it is damaged"
            self.add("integrity", "capture-changed", message, key=("changed", pub.name, name), publisher=pub.name,
                     item=item, path=self.rel(raw / name))
        for rel, missing in sorted(pub.missing.items()):  # one problem per missing file, however many cite it
            if missing.recorded:
                code, message = "capture-deleted", "recorded capture is missing from raw/ (deleted after capture)"
            else:
                code, message = "reference-missing-file", "cited raw file does not exist"
            self.add("integrity", code, message + describe_missing(pub, missing), key=("capture", pub.name, rel),
                     publisher=pub.name, item=missing.item, path=self.rel(raw / rel),
                     candidates=qualify(pub.name, missing.candidates) if not missing.item else [])
        attributed = {m.item for m in pub.missing.values() if m.item}
        for item in sorted(pub.lost):  # lost on other evidence (a page was written from it): its own problem
            if item not in attributed and pub.state(item) == "lost":
                self.add("integrity", "item-capture-lost", lost_message(pub, item),
                         key=("lost", f"{pub.name}/{item}"), publisher=pub.name, item=item)
        for rel, missing in sorted(pub.missing.items()):  # the file is confirmed gone; whose it was is not
            self.owner_question(pub, rel, missing)
        if pub.catalogue_state != "ok":
            if pub.catalogue_state == "missing" and (pub.hashes or pub.unreadable):
                self.add("integrity", "catalogue-missing",
                         f"{plural(len(pub.hashes) + len(pub.unreadable), 'raw file')} but no catalogue.tsv "
                         "indexes them", publisher=pub.name, path=self.rel(pub.folder / "catalogue.tsv"))
            return
        for item in sorted(pub.staging - set(pub.rows)):
            self.add("warning", "staging-not-in-catalogue", "staging files for an item that is not catalogued",
                     publisher=pub.name, item=item, path=self.rel(pub.folder / "staging"))
        for item in sorted(pub.examples - set(pub.rows)):
            self.add("integrity", "example-not-in-catalogue", "example measurements for an item that is not catalogued",
                     publisher=pub.name, item=item, path=self.rel(pub.folder / "examples" / f"{item}.yaml"))
        urls = {}
        for item, row in pub.rows.items():
            if row.get("url", "").strip():
                urls.setdefault(row["url"].strip(), []).append(item)
        for capture in pub.captures.values():
            if not capture.item:
                continue
            # Both checks compare the capture with the catalogue as read: a mid-run catalogue change demotes them.
            where = dict(publisher=pub.name, item=capture.item, path=self.rel(raw / capture.rel),
                         files={self.rel(pub.folder / "catalogue.tsv")})
            row = pub.rows.get(capture.item)
            url = str(capture.front.get("url") or "").strip()
            if row is None:
                hint = urls.get(url, [])
                hint = f"; the catalogue lists its URL as `{hint[0]}`" if len(hint) == 1 else ""
                self.add("integrity", "raw-not-in-catalogue", f"source_id `{capture.item}` has no catalogue row{hint}",
                         **where)
                continue
            drift = [f"{key} `{capture.front.get(key)}` vs catalogue `{row.get(key)}`" for key in ("url", "kind")
                     if str(capture.front.get(key) or "").strip() and row.get(key, "").strip()
                     and str(capture.front[key]).strip() != row[key].strip()]
            if drift:
                self.add("warning", "raw-metadata-drift", "; ".join(drift), **where)
        for item, captures in sorted(pub.by_item.items()):
            current = [c for c in captures if not c.superseded and not c.rel.startswith("doc/")]
            if len(current) > 1:
                self.add("warning", "raw-multiple-captures",
                         f"{len(current)} captures with no `supersedes` link between them",
                         publisher=pub.name, item=item, refs=[f"raw/{c.rel}" for c in current])

    # --- brains -----------------------------------------------------------------------------------

    def load_brain(self, brain: pathlib.Path) -> dict:
        name = brain.name
        # items: `publisher/id` -> where the brain names it; files: library path -> where the brain cites it;
        # declared: library raw path -> [(page, the single item the page lists it with)].
        refs = {"name": name, "kind": None, "selection": None, "selection_state": "missing", "card": "ok",
                "items": {}, "files": {}, "declared": {}, "pages": set()}
        card_path = brain / "brain.md"
        card = self.read_text(card_path, "brain kind and the brain card's citations", brain=name)
        if card is None:
            refs["card"] = "unreadable"
        else:
            front, _ = self.split_front(card, card_path, "brain-frontmatter", "brain kind (topic or persona)",
                                        brain=name)
            refs["kind"] = (front or {}).get("kind")
        self.load_selection(brain, refs)
        wiki = brain / "wiki"
        pages = []
        if self.probe(wiki)[0] == "dir":
            files, _ = self.walk(wiki, "wiki pages in this folder", exclude=("notes", "library"), brain=name)
            pages = [p for p in files if p.suffix == ".md"]
        refs["pages"] = {p.stem for p in pages}
        for page in [card_path, *pages]:
            is_card = page == card_path
            text = card if is_card else self.read_text(page, "citations and references on this page", brain=name)
            if text is None:
                continue
            where = page.relative_to(brain).as_posix()
            if not is_card:
                front, _ = self.split_front(text, page, "page-frontmatter", "this page's frontmatter `sources` and "
                                            "`item` references (body citations were still checked)", brain=name)
                self.page_front(refs, front or {}, where)
            for number, line in scannable_lines(text):
                for target in LIBRARY_LINK.findall(line):
                    self.add_file_ref(refs, target, f"{where}:{number}")
        self.load_item_pages(brain, refs)
        return refs

    def page_front(self, refs, front, where):
        sources = front.get("sources") or []
        sources = [sources] if isinstance(sources, str) else sources if isinstance(sources, list) else []
        items = front.get("items") or []
        items = [items] if isinstance(items, str) else items if isinstance(items, list) else []
        items = [str(i) for i in [front.get("item"), *items] if i not in (None, "") and not isinstance(i, (dict, list))]
        for item in items:
            refs["items"].setdefault(item, []).append(f"{where} (frontmatter item)")
        for source in sources:
            if isinstance(source, str) and source.startswith("library/"):
                target = self.add_file_ref(refs, source, f"{where} (frontmatter sources)")
                if len(set(items)) == 1:
                    refs["declared"].setdefault(target, []).append(
                        (f"{refs['name']} {where}", items[0], f"{refs['name']}/{where}"))

    def load_item_pages(self, brain, refs):
        path = brain / "ingest" / "item-pages.tsv"
        kind, exc = self.probe(path)
        if kind == "missing":
            return
        skipped = "item-to-page mappings in ingest/item-pages.tsv"
        if kind == "error":
            self.skip(path, "unreadable", one_line(exc), skipped, brain=refs["name"])
            return
        text = self.read_text(path, skipped, brain=refs["name"])
        for number, line in enumerate((text or "").split("\n")[1:], 2):
            if not line.strip():
                continue
            item, _, page = line.partition("\t")
            item, page = item.strip(), page.strip()
            refs["items"].setdefault(item, []).append(f"ingest/item-pages.tsv:{number}")
            if page and page not in refs["pages"]:
                self.add("warning", "item-pages-unknown-page", f"line {number} maps to page `{page}`, "
                         "which is not in wiki/", brain=refs["name"], item=item, path=self.rel(path),
                         publisher=address_publisher(item))

    def load_selection(self, brain, refs):
        path = brain / "selection.yaml"
        name = brain.name
        skipped = "selection checks: which items this brain expects to be captured"
        data, refs["selection_state"] = self.load_yaml(path, "selection-invalid", skipped, brain=name)
        if refs["selection_state"] != "ok":
            return
        data = data or {}
        entries = data.get("items") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not isinstance(entries if entries is not None else [], list):
            self.add("integrity", "selection-invalid", "selection.yaml needs an `items:` list",
                     brain=name, path=self.rel(path))
            self.skip(path, "invalid", "needs an `items:` list", skipped, brain=name)
            refs["selection_state"] = "invalid"
            return
        selection = {}
        for number, entry in enumerate(entries or [], 1):
            if not isinstance(entry, dict) or not entry.get("item") or isinstance(entry["item"], (dict, list)):
                self.add("integrity", "selection-invalid", f"entry {number} has no usable `item`",
                         brain=name, path=self.rel(path))
                continue
            item = str(entry["item"]).strip()
            tier = str(entry.get("override") or entry.get("tier") or "").strip()
            publisher = address_publisher(item)
            if tier not in TIERS:
                self.add("warning", "selection-unknown-tier", f"tier `{tier or '(none)'}` is not A, B, C or X",
                         brain=name, item=item, path=self.rel(path), publisher=publisher)
            if item in selection:
                self.add("warning", "selection-duplicate", "item is listed more than once; the last entry wins",
                         brain=name, item=item, path=self.rel(path), publisher=publisher)
            selection[item] = tier
            self.tiers.setdefault(item, {})[name] = tier
        refs["selection"] = selection
        for item, tier in selection.items():
            refs["items"].setdefault(item, []).insert(0, f"selection.yaml (tier {tier or '?'})")

    def add_file_ref(self, refs, target, location):
        """Group references by file: `[[library/p/raw/x]]` and `library/p/raw/x.md` are the same capture."""
        target = target.strip()
        resolved = self.resolve_file(target)
        if resolved:
            target = f"library/{resolved[0]}/{resolved[1]}/{resolved[2]}"
        refs["files"].setdefault(target, []).append(location)
        return target

    def resolve_file(self, target):
        """library/<publisher>/<area>/<rest> -> (publisher, area, rel-in-area, path) or None when malformed."""
        parts = pathlib.PurePosixPath(target).parts
        if len(parts) < 4 or parts[0] != "library" or ".." in parts or "\\" in target or ":" in target:
            return None
        publisher, area, rest = parts[1], parts[2], "/".join(parts[3:])
        if area == "raw":
            rest = rest if rest.endswith(".md") else rest + ".md"
        elif area == "examples":
            rest = rest.removesuffix(".yaml") + ".yaml"
        return publisher, area, rest, self.library / publisher / area / rest

    def check_brain(self, refs):
        """This brain's references. Shared problems (a missing file, an unknown item, pending work) are keyed,
        so a second brain meeting the same problem adds to it instead of repeating it."""
        name = refs["name"]
        selection = refs["selection"]
        summary = {"name": name, "kind": refs["kind"], "card": refs["card"], "selection_state": refs["selection_state"],
                   "items": [], "files": {target: len(locations) for target, locations in sorted(refs["files"].items())},
                   "named_publishers": sorted({a.partition("/")[0] for a in refs["items"] if "/" in a})}
        used = {}
        for target, locations in sorted(refs["files"].items()):
            self.check_file_ref(target, locations, used)
        for address, locations in sorted(refs["items"].items()):
            tier = (selection or {}).get(address)
            written = [loc for loc in locations if loc.endswith("(frontmatter item)")]
            pub, item, problem, cause = self.resolve_item(address)
            resolved = self.check_item_reference(address)
            if problem:
                state = ("invalid" if pub is None and item is None else
                         "unknown-publisher" if pub is None else "not-in-catalogue")
            elif resolved is None:
                state = "unchecked"
            else:
                state = pub.state(item)
                if written:
                    used.setdefault(address, written)
                wanted = tier in CAPTURE_TIERS or written
                if state == "unknown":
                    state = "unchecked"
                    if wanted:
                        for place in pub.unknown[item]:
                            self.mark(unknown_cause(pub, place), items={address},
                                      fallback=("unknown", "present, but it has no usable frontmatter or source_id",
                                                "which item this capture belongs to", pub.name))
                elif tier in CAPTURE_TIERS and state in ("awaiting-speakers", "uncaptured"):
                    chosen = "; ".join(f"tier {t} by {b}" for b, t in sorted(self.tiers.get(address, {}).items())
                                       if t in CAPTURE_TIERS)
                    if state == "awaiting-speakers":
                        self.add("pending", "item-awaiting-speakers", "fetched to staging, waiting for the speaker "
                                 f"pass (diarize/finalize_raw); selected {chosen}", key=("pending", address),
                                 publisher=pub.name, item=address)
                    else:
                        self.add("pending", "item-not-captured", f"catalogued, not captured yet; selected {chosen}",
                                 key=("pending", address), publisher=pub.name, item=address)
                # lost, damaged and unclear items are reported once, by the file problem that explains them
            if tier is not None:
                summary["items"].append({"item": address, "tier": tier, "state": state})
        if selection is not None and refs["kind"] == "topic":
            for address, locations in sorted(used.items()):
                tier = selection.get(address)
                if tier in CAPTURE_TIERS:
                    continue
                state = "is tier C (skip)" if tier == "C" else "is not in selection.yaml"
                self.add("warning", "used-not-selected", f"the wiki uses this item but it {state}",
                         brain=name, item=address, publisher=address_publisher(address), refs=locations[:5])
        self.brains.append(summary)

    def check_file_ref(self, target, locations, used):
        resolved = self.resolve_file(target)
        if resolved is None:
            self.add("integrity", "reference-invalid", "not a library/<publisher>/<area>/<file> path",
                     key=("invalid-ref", target), path=target)
            return
        publisher, area, rel, path = resolved
        where = dict(publisher=publisher, path=target)
        pub = self.publishers.get(publisher)
        if pub is None or pub.failed:
            kind, _ = self.probe(self.library / publisher)
            if pub is not None or kind in ("dir", "error"):
                self.mark(f"library/{publisher}", files={target},
                          fallback=("unknown", f"library/{publisher}/ could not be read", "references into it", publisher))
            else:
                self.add("integrity", "reference-missing-file", f"publisher `{publisher}` does not exist in library/",
                         key=("missing-file", target), **where)
            return
        if area != "raw":
            kind, exc = self.probe(path)
            if kind == "missing":
                what = "example measurements file" if area == "examples" else "referenced library file"
                self.add("integrity", "reference-missing-file", f"{what} does not exist", key=("missing-file", target),
                         **where)
            elif kind == "error":
                self.mark(target, files={target}, fallback=("unreadable", one_line(exc),
                                                            "whether this referenced file exists", publisher))
            return
        capture = pub.captures.get(rel)
        if capture is not None:
            if capture.item:
                used.setdefault(f"{publisher}/{capture.item}", locations)
            if capture.superseded:
                # `supersedes` names a file in the capture's own folder (as load_raw reads it): match both
                folder, _, name = rel.rpartition("/")
                newer = [c.rel for c in pub.captures.values() if c.front.get("supersedes") == name
                         and c.rel.rpartition("/")[0] == folder]
                self.add("warning", "reference-superseded",
                         f"cited capture is superseded by raw/{newer[0] if newer else '?'} (re-anchor with requote.py)",
                         key=("superseded", target), item=capture.item, **where)
        elif rel in pub.unreadable:
            self.mark(f"library/{publisher}/raw/{rel}", files={target})
        elif rel not in pub.missing and pub.present(rel) is None:
            folder = next(b for b in pub.blocked if b == "." or rel == b or rel.startswith(b + "/"))
            self.mark(f"library/{publisher}/raw" + ("" if folder == "." else f"/{folder}"), files={target})
        # a missing capture is one problem for every brain that cites it: see check_publisher_items


def unknown_cause(pub, place):
    """The workspace path behind an entry of Publisher.unknown (an unreadable file or an unlisted folder)."""
    suffix = " (folder could not be listed)"
    if place.endswith(suffix):
        return f"library/{pub.name}/" + place.removesuffix(suffix).rstrip("/")
    return f"library/{pub.name}/{place}"


def describe_missing(pub, missing):
    """The confirmed part of a missing capture's story; ownership doubt is its own uncertain finding."""
    item = missing.item
    name = f"{pub.name}/{item}"
    if item and pub.valid(item):
        valid = ", ".join(f"raw/{c.rel}" for c in pub.valid(item))
        return (f"; it was a capture of {name}, which still has a valid capture: {valid} "
                "(re-anchor citations with requote.py, or re-crawl)")
    if item and pub.by_item.get(item):
        changed = ", ".join(f"raw/{c.rel}" for c in pub.by_item[item])
        return f"; it was a capture of {name}, whose other captures were edited after capture: {changed}"
    if item:
        return f"; it was the capture of {name}, which has no other capture, so {name} is lost"
    if missing.owner == "changed":
        return "; whose capture it was is uncertain: its evidence changed during the audit (see capture-owner-changed)"
    if missing.owner == "conflicting":
        return "; whose capture it was is uncertain: the evidence conflicts (see capture-owner-conflict)"
    if missing.owner == "ambiguous":
        return ("; whose capture it was is uncertain: " + ", ".join(f"{pub.name}/{c}" for c in missing.candidates)
                + " all fit (see capture-owner-unclear)")
    if missing.owner == "unknown":
        return "; whose capture it was is unknown: the catalogue could not be read"
    return "; no catalogue item matches its name"


def pointer_text(pub, missing):
    return "; ".join(f"{source} says {', '.join(qualify(pub.name, items))}" for source, items in missing.pointers)


def qualify(publisher, ids):
    """Item ids of one publisher as `publisher/id` addresses (ids that already are addresses stay)."""
    return [i if "/" in i else f"{publisher}/{i}" for i in ids]


def address_publisher(address):
    """The publisher of a `publisher/id` address; None when the address is malformed (no publisher part)."""
    publisher, slash, item = str(address).partition("/")
    return publisher if slash and publisher and item else None


def file_publisher(target):
    """`library/<publisher>/...` -> publisher (None for anything else)."""
    parts = target.split("/")
    return parts[1] if len(parts) > 2 and parts[0] == "library" else None


def plural(count, noun):
    if count == 1:
        return f"1 {noun}"
    return f"{count} {noun[:-1] + 'ies' if noun.endswith('y') else noun + 's'}"


def lost_message(pub, item):
    return "captured before but no raw file exists now (" + "; ".join(dict.fromkeys(pub.lost[item])) + ")"


def scannable_lines(text):
    """Numbered lines with fenced code blocks and inline code blanked (documentation examples, not citations)."""
    fenced = False
    for number, line in enumerate(text.split("\n"), 1):
        if FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            yield number, INLINE_CODE.sub(lambda m: " " * len(m[0]), line)


# --- report ----------------------------------------------------------------------------------------


def capture_rows(pub, item):
    """(captures, possible_captures): files known to be the item's (present, or missing and attributed to it),
    kept apart from files that only may be its (an undecided owner, or unreadable)."""
    rows, possible = [], []
    for capture in sorted(pub.by_item.get(item, []), key=lambda c: c.rel):
        row = {"file": f"raw/{capture.rel}", "status": "changed" if capture.rel in pub.changed else "valid",
               "hash": pub.hash_status(capture.rel)}
        if capture.superseded:
            row["superseded"] = True
        if capture.rel in pub.changed_rels:
            row["changed_during_audit"] = True  # as read; it changed before the audit finished
        if capture.front.get("supersedes"):
            row["supersedes"] = str(capture.front["supersedes"])
        rows.append(row)
    for rel, missing in sorted(pub.missing.items()):
        if missing.item == item:
            rows.append({"file": f"raw/{rel}", "status": "missing", "owner": "attributed",
                         "evidence": list(dict.fromkeys(missing.evidence))})
        elif item in missing.candidates and missing.owner in ("ambiguous", "conflicting", "changed"):
            possible.append({"file": f"raw/{rel}", "status": "missing", "owner": missing.owner,
                         "pointers": [{"source": s, "says": qualify(pub.name, i)} for s, i in missing.pointers],
                         "evidence": list(dict.fromkeys(missing.evidence))})
    for place in pub.unknown.get(item, []):
        rel = place.removeprefix("raw/")
        status = ("unlisted-folder" if place.endswith("(folder could not be listed)") else
                  "unreadable" if rel in pub.unreadable else "unidentified")
        possible.append({"file": place.removesuffix(" (folder could not be listed)"), "status": status,
                         "owner": "unknown"})
    return rows, possible


def build_dossiers(audit, findings, unchecked):
    """One record per item with problems: its data, every capture, the problems and open questions that
    concern it (by id, each listed once in `findings`/`unchecked`), and every brain that uses it."""
    related = {}
    for row in [*findings, *unchecked]:
        if row.get("severity") == "pending":
            continue
        for address in row.get("affects", {}).get("items", []):
            related.setdefault(address, []).append(row)
    addresses = set(related)
    for pub in audit.publishers.values():
        for item in pub.rows:
            if pub.state(item) in ("lost", "damaged", "unclear", "changed") or item in pub.partial:
                addresses.add(f"{pub.name}/{item}")
    used = {}
    for refs in audit.brain_refs:
        for address, locations in refs["items"].items():
            used.setdefault(address, {})[refs["name"]] = list(dict.fromkeys(locations))
    out = []
    for address in sorted(addresses):
        publisher, _, item = address.partition("/")
        pub = audit.publishers.get(publisher)
        captures = possible = []
        if pub is None:
            state, catalogue = "unknown-publisher", {"status": "no-publisher"}
        elif pub.failed:
            state, catalogue = "unchecked", {"status": "unreadable"}
        elif pub.catalogue_state != "ok":  # captures are known from their own frontmatter even so
            state, catalogue = "unchecked", {"status": pub.catalogue_state}
            captures, possible = capture_rows(pub, item)
        elif item not in pub.rows:
            state, catalogue = "not-in-catalogue", {"status": "not-listed"}
            captures, possible = capture_rows(pub, item)
        else:
            row = pub.rows[item]
            lines = pub.lines.get(item, [])
            catalogue = {"status": "duplicate" if len(lines) > 1 else "listed", "lines": lines,
                         "title": row.get("title", ""), "url": row.get("url", "")}
            state = pub.state(item)
            state = "unchecked" if state == "unknown" else state
            captures, possible = capture_rows(pub, item)
        rows = related.get(address, [])
        brains = set(used.get(address, {}))
        for row in rows:
            brains |= set(row["affects"]["brains"])
        out.append({
            "item": address, "state": state, "catalogue": catalogue, "captures": captures,
            "possible_captures": possible,
            "confirmed": [{"id": r["id"], "code": r["code"], "severity": r["severity"]}
                          for r in rows if r.get("certainty") == "confirmed"],
            "uncertain": ([{"id": r["id"], "code": r["code"]} for r in rows if r.get("certainty") == "uncertain"]
                          + [{"id": r["id"], "detail": r["detail"],
                              "code": "changed-during-audit" if r["reason"] in ("changed", "vanished")
                              else "could-not-check"} for r in rows if "reason" in r]),
            "used_by": used.get(address, {}), "brains": sorted(brains),
        })
    return out


def missing_capture_rows(audit):
    rows = []
    for pub in audit.publishers.values():
        for rel, missing in sorted(pub.missing.items()):
            owners = {f"{pub.name}/{i}" for i in ([missing.item] if missing.item else missing.candidates)}
            reach = audit.affects({f"library/{pub.name}/raw/{rel}"}, owners)
            rows.append({"publisher": pub.name, "file": f"raw/{rel}", "recorded": missing.recorded,
                         "cited_by": sorted(set(missing.cited_by)), "owner": missing.owner, "item": missing.item and f"{pub.name}/{missing.item}",
                         "candidates": qualify(pub.name, missing.candidates),
                         "pointers": [{"source": s, "says": qualify(pub.name, i)} for s, i in missing.pointers],
                         "evidence": list(dict.fromkeys(missing.evidence)), "brains": reach["brains"]})
    return rows


# --- what needs attention: recommended next steps, using the framework's own tools ---------------------


WHOLE_CHECKS = ("record", "close", "check")


def waited_for(steps, kept):
    """Ids of the steps that fix a kept entry, plus every step a kept `record`, `close` or `check` step waits for
    (and what those wait for). Re-recording capture hashes covers the whole workspace: run before a repair
    another publisher or brain still needs, it would accept that unrepaired file. Closing and checking a brain
    covers every page it holds: run before a capture another publisher's citation in it needs, check_wiki.py
    fails. Other waits only order the view (the final re-audit waits for everything)."""
    by_id = {step["id"]: step for step in steps}
    found = {step["id"] for step in steps if set(step["fixes"]) & kept}
    todo = [a for i in found if by_id[i]["kind"] in WHOLE_CHECKS for a in by_id[i]["after"]]
    while todo:
        step = todo.pop()
        if step in found or step not in by_id:
            continue
        found.add(step)
        todo += by_id[step]["after"]
    return found


class Placeholder(str):
    """A `<value>` only the user knows, shown as is. Every other argument is quoted, whatever it looks like:
    publisher names, titles and paths come from the workspace."""


DRAFT, WHY = Placeholder("<draft.md>"), Placeholder("<why>")


def command(tool, *args):
    """A command line to run from the repository root. Placeholder arguments (one word each) mark values only
    the user knows; replace them before running."""
    # Paths use forward slashes, which work in PowerShell on Windows and in bash on macOS/Linux.
    shown = [arg if isinstance(arg, Placeholder) else
             shell_quote(arg.as_posix() if isinstance(arg, pathlib.PurePath) else str(arg)) for arg in args]
    return " ".join(["python -X utf8 -I", f"tools/{tool}.py", *shown])


def shell_quote(value):
    """One argument, quoted alike for bash and PowerShell. Single quotes, except around a value with an
    apostrophe (bash's '"'"' escape splits it into pieces in PowerShell): double quotes, which both shells
    leave alone unless the value holds $, a backtick, a backslash, a double quote or `!`. A value with both
    keeps bash's form: right in bash; in PowerShell its pieces are split apart but each stays quoted."""
    if "'" in value and not set(value) & set('$`"!\\'):
        return f'"{value}"'
    return shlex.quote(value)


ATTENTION_GROUPS = (("integrity", "confirmed problem"), ("changed", "changed during the audit"),
                    ("uncertain", "open question"), ("unchecked", "could not check"), ("warning", "warning"),
                    ("pending", "pending work"))
TITLES = {
    "capture-deleted": "a recorded capture was deleted",
    "reference-missing-file": "cited file does not exist",
    "item-capture-lost": "item was captured before, no capture now",
    "capture-changed": "capture was edited after capture",
    "raw-supersedes-missing": "the capture this one replaced is gone",
    "raw-not-in-catalogue": "capture has no catalogue row",
    "raw-publisher-mismatch": "capture names another publisher",
    "raw-missing-source-id": "capture has no source_id",
    "raw-frontmatter": "capture's frontmatter is missing or broken",
    "file-not-utf8": "file is not UTF-8 text",
    "catalogue-missing": "captures but no catalogue",
    "catalogue-header": "catalogue header is broken",
    "catalogue-row-shape": "catalogue row has the wrong number of fields",
    "catalogue-duplicate-id": "catalogue lists the same id twice",
    "catalogue-empty-id": "catalogue row without an id",
    "catalogue-unknown-source": "catalogue row names an undeclared source",
    "capture-manifest-invalid": "capture-hash record is unusable",
    "sources-yaml-invalid": "sources.yaml is broken",
    "sources-supersedes-unknown": "sources.yaml supersedes an unknown source",
    "people-yaml-invalid": "people.yaml is broken",
    "selection-invalid": "selection.yaml is broken",
    "brain-frontmatter": "brain.md frontmatter is broken",
    "page-frontmatter": "wiki page frontmatter is broken",
    "example-not-in-catalogue": "example measurements for an uncatalogued item",
    "item-not-in-catalogue": "brains name an item the catalogue does not list",
    "item-unknown-publisher": "brains name a publisher the library does not have",
    "item-invalid": "brains name an item that is not a publisher/id address",
    "reference-invalid": "citation is not a library path",
    "capture-owner-conflict": "evidence disagrees on whose missing capture this was",
    "capture-owner-unclear": "several items fit a missing capture",
    "capture-owner-changed": "evidence about a missing capture changed during the audit",
    "capture-unrecorded": "captures without a recorded hash",
    "capture-hashes-missing": "no capture hashes recorded yet",
    "reference-superseded": "citations point at a superseded capture",
    "used-not-selected": "the wiki uses an item the brain did not select",
    "raw-metadata-drift": "capture and catalogue disagree on metadata",
    "raw-multiple-captures": "several current captures of one item",
    "item-not-captured": "selected, not captured yet",
    "item-awaiting-speakers": "waiting for the speaker pass",
}


STEP_ORDER = ("quiet", "begin", "decide", "fix", "move", "capture", "edit", "requote", "close", "check",
              "record", "checkpoint", "audit")  # ties only: each step still comes after what it waits for
CAPTURE_TOOLS = {"yt": "library_yt.py", "web": "web_to_raw.py", "pod": "web_to_raw.py", "book": "book_to_raw.py",
                 "doc": "doc_to_raw.py"}


class Planner:
    """A repair checklist for one audit. Steps are shared, not repeated: one capture per source however many
    brains need it, one edit pass per brain, one re-anchoring per brain and file, one check per brain, one
    re-recording of capture hashes, one final audit. A step lists the steps it waits for.

    Only repairs whose outcome is known are listed. Where a step's result decides what comes next (a
    recapture whose file name comes from the source, a decision only the owner can make), a checkpoint
    follows it: run the audit again and follow the next checklist. Nothing edits a raw capture: raw is
    immutable, so a damaged or lost capture is captured again."""

    def __init__(self, audit):
        self.audit = audit
        self.ws = audit.ws
        self.steps = {}   # key -> step
        self.work = {}    # pending work (not repairs): key -> step
        self.waits = []   # steps whose result decides the next steps
        self.owned = {}   # brain -> pages protected by an owner edit
        self.unknown_owned = {}  # brain -> why its protected pages could not be read
        self.after_checkpoint = []  # brains whose edit pass can only close after the checkpoint's follow-up

    # --- building ----------------------------------------------------------------------------------

    def add(self, key, kind, do, fixes, *, brains=(), after=(), commands=(), waits=False, work=False, **data):
        book = self.work if work else self.steps
        step = book.get(key)
        if step is None:
            step = book[key] = {"key": key, "kind": kind, "do": do, "commands": list(commands), "after": [],
                                "fixes": [], "brains": [], "data": {}}
        for field, values in (("after", after), ("fixes", fixes), ("brains", brains)):
            step[field] += [v for v in values if v not in step[field]]
        for name, value in data.items():
            if isinstance(value, list):
                step["data"].setdefault(name, [])
                step["data"][name] += [v for v in value if v not in step["data"][name]]
            else:
                step["data"].setdefault(name, value)
        if waits and key not in self.waits:
            self.waits.append(key)
        return key

    def brain_path(self, brain):
        return self.audit.ws / brain

    def protected(self, brain):
        """Does the brain use wiki edit protection (wiki_edits.py record --init was run)?"""
        return (self.audit.ws / brain / "wiki" / ".agent-baseline.json").is_file()

    def owner_edited(self, brain):
        """Pages (`wiki/...`) that wiki_edits.py protects in this brain: an agent proposes changes to them."""
        if brain not in self.owned:
            try:
                pages = wiki_edits.protected_pages(self.audit.ws / brain) if self.protected(brain) else set()
            except (OSError, ValueError) as exc:  # unreadable protection state: propose for every page
                pages, self.unknown_owned[brain] = set(), one_line(exc)
            self.owned[brain] = {f"wiki/{page}" for page in pages}
        return self.owned[brain]

    def open_pass(self, brain):
        """Is a wiki edit pass open in this brain (wiki_edits.py begin was run, the pass not yet closed)?"""
        return (self.audit.ws / brain / "wiki" / ".agent-pass.json").is_file()

    def begin(self, brain, fixes):
        """One wiki edit pass per protected brain per checklist (wiki_edits.py begin refuses a second)."""
        if not self.protected(brain) or self.open_pass(brain):
            return []
        return [self.add(("begin", brain), "begin", f"Begin a wiki edit pass in {brain} (its edit protection is on): "
                         "the edits below are written into it, and it is closed once its pages pass check_wiki.py",
                         fixes, brains=[brain], commands=[command("wiki_edits", "--brain", self.brain_path(brain), "begin")])]

    def editing(self, brain):
        """How the owner edits a brain's pages, given its real edit-protection state."""
        if not self.protected(brain):
            return f"edit {brain}'s pages directly (it has no edit protection)"
        return (f"write {brain}'s corrected pages into its wiki edit pass (wiki_edits.py write <page> --from <draft>); "
                "the checklist closes the pass")

    def pages(self, row, file):
        """{brain: [wiki page paths relative to the brain]} of the citations of one file."""
        out = {}
        for c in row.get("affects", {}).get("citations", []):
            if c["brain"] and c["file"] == file:
                page = location_file(None, c["where"])
                if page not in out.setdefault(c["brain"], []):
                    out[c["brain"]].append(page)
        return out

    def repoint(self, row, old, new):
        """Point every brain's citations of `old` at `new` (an existing capture), re-anchor, check."""
        keys = []
        for brain, pages in sorted(self.pages(row, old).items()):
            edit = self.add(("edit", brain), "edit", "", [row["id"]], brains=[brain], after=self.begin(brain, [row["id"]]),
                            changes=[(page, old, new) for page in pages])
            keys += [edit, self.requote(row, brain, new, pages, after=[edit])]
        return keys

    def requote(self, row, brain, file, pages, after=()):
        # requote.py registers its writes only in an open pass: a re-anchoring on its own needs one begun too
        after = [*after, *self.begin(brain, [row["id"]])]
        key = self.add(("requote", brain, file), "requote", "", [row["id"]], brains=[brain], after=after,
                       pages=list(pages))
        if self.protected(brain):  # close the edit pass after the quotes are re-anchored
            self.add(("close", brain), "close", f"Close {brain}'s wiki edit pass", [row["id"]], brains=[brain],
                     after=[key], commands=[command("build_wiki_index", "--brain", self.brain_path(brain))])
        self.add(("check", brain), "check", f"Check {brain}'s citations and quotes", [row["id"]], brains=[brain],
                 after=[key], commands=[command("check_wiki", "--brain", self.brain_path(brain))])
        return key

    def capture(self, row, publisher, item, *, replacing=None, first=False):
        """Capture an item (again): one step per source, whichever brains need it. Returns (keys, same_path):
        same_path when the new capture is known to land on the same file (book_to_raw.py: book/<slug>.md)."""
        pub = self.audit.publishers.get(publisher)
        catalogue = pub.rows.get(item, {}) if pub else {}
        prefix, _, rest = item.partition("-")
        brains = row.get("affects", {}).get("brains", [])
        keys, after = [], []
        if replacing and prefix in ("yt", "book", "doc"):
            why = {"yt": "library_yt.py skips items that already have a capture",
                   "book": "book_to_raw.py will not overwrite the same file name",
                   "doc": "doc_to_raw.py will not reuse a capture whose hash no longer matches"}[prefix]
            after = [self.add(("move", replacing), "move", f"Move {replacing} out of library/ (keep it for reference, "
                                                          f"outside the workspace): {why}. Raw files are never edited",
                              [row["id"]], brains=brains)]
            keys += after
        again = "" if first else " again"
        # The speaker pass keeps staging/<item>.*; library_yt.py fetch skips an item whose staging lines exist.
        staged = {suffix for suffix in ("lines.json", "diar.json", "names.yaml") if pub and prefix == "yt"
                  and self.audit.probe(pub.folder / "staging" / f"{item}.{suffix}")[0] == "file"}
        if "lines.json" in staged:  # rebuild from them: the fetch would only report "output exists"
            do = (f"Rebuild {publisher}/{item}{again} from its retained speaker-pass files in "
                  f"library/{publisher}/staging/ (library_yt.py fetch skips an item that has them)"
                  + ("" if "names.yaml" in staged else ": cluster the voices if needed, have a naming agent name "
                     "them (brief: tools/speaker_naming.md), then write the raw file"))
            cmds = ([] if "diar.json" in staged else [command("diarize", "--workspace", self.ws, publisher, item)]) \
                + [command("finalize_raw", "--workspace", self.ws, publisher, item)]
            keys.append(self.add(("capture", publisher, item), "capture", do, [row["id"]], brains=brains, after=after,
                                 commands=cmds, waits=not first, work=first))
            return keys, False
        if prefix == "yt":
            do, cmd = f"Fetch {publisher}/{item}{again}", command("library_yt", "--workspace", self.ws, "fetch",
                                                                 publisher, "--items", item)
        elif prefix in ("web", "pod"):
            do = f"Capture {publisher}/{item}{again}" + (" as a dated new capture (the edited file stays, superseded)"
                                                         if replacing else "")
            cmd = command("web_to_raw", "--workspace", self.ws, "fetch", publisher, "--items", item,
                          *(["--transcript"] if prefix == "pod" else []), *(["--recapture"] if replacing else []))
        elif prefix == "book":
            do = f"Capture {publisher}/{item}{again} from its PDF"
            cmd = command("book_to_raw", "--workspace", self.ws, publisher, Placeholder("<book.pdf>"),
                          "--slug", rest, "--title", catalogue.get("title") or Placeholder("<title>"),
                          "--author", Placeholder("<author>"),
                          "--published", catalogue.get("published") or Placeholder("<YYYY>"),
                          *(["--url", catalogue["url"]] if catalogue.get("url") else []))
        elif prefix == "doc":
            do = f"Capture {publisher}/{item}{again} from the original document (with its --slug, if it had one)"
            cmd = command("doc_to_raw", "--workspace", self.ws, publisher, Placeholder("<original-document>"))
        else:
            keys.append(self.decide(row, ("capture-tool", publisher, item),
                                    f"Capture {publisher}/{item}{again} with the tool that captured it before: "
                                    f"library/{publisher}/crawl-log.md names it", waits=True))
            return keys, False
        same_path = prefix == "book"
        keys.append(self.add(("capture", publisher, item), "capture", do, [row["id"]], brains=brains, after=after,
                             commands=[cmd], waits=not same_path and not first, work=first))
        return keys, same_path

    def decide(self, row, key, do, *, waits=False, facts=(), after=()):
        return self.add(("decide",) + tuple(key), "decide", do, [row["id"]], after=after,
                        # a brain's own problem (its selection, its pages) concerns that brain only
                        brains=[row["brain"]] if row.get("brain") else row.get("affects", {}).get("brains", []),
                        waits=waits, facts=list(facts))

    def fix(self, row, what):
        path = row.get("path") or ""
        brain = next((b["name"] for b in self.audit.brain_refs if path.startswith(b["name"] + "/")), None)
        page = path[len(brain) + 1:] if brain else ""
        if brain and page.startswith("wiki/") and self.protected(brain):  # through its edit pass, like other edits
            owned = page in self.owner_edited(brain) or brain in self.unknown_owned
            key = self.add(("fix", path), "fix", f"Fix {path}: {what}. In {brain}'s wiki edit pass: correct a draft "
                           "of the page, then " + ("propose it (its owner edited it; the owner reviews it with "
                                                   "wiki_edits.py review, then approves or rejects)" if owned
                                                   else "write it"),
                           [row["id"]], brains=[brain], after=self.begin(brain, [row["id"]]),
                           commands=[command("wiki_edits", "--brain", self.brain_path(brain), "propose", page,
                                             "--from", DRAFT, "--why", WHY) if owned else
                                     command("wiki_edits", "--brain", self.brain_path(brain), "write", page,
                                             "--from", DRAFT)])
            self.add(("close", brain), "close", f"Close {brain}'s wiki edit pass", [row["id"]], brains=[brain],
                     after=[key], commands=[command("build_wiki_index", "--brain", self.brain_path(brain))])
        else:
            key = self.add(("fix", path), "fix", f"Fix {path}: {what}", [row["id"]], brains=[brain] if brain else [])
        if brain:
            self.add(("check", brain), "check", f"Check {brain}'s citations and quotes", [row["id"]], brains=[brain],
                     after=[key], commands=[command("check_wiki", "--brain", self.brain_path(brain))])
        return [key]

    def record(self, row, init=True):
        return [self.add(("record",), "record", "", [row["id"]], init=[init])]

    # --- one problem ---------------------------------------------------------------------------------

    def plan(self, row):
        """The step keys that repair one problem (or open question)."""
        if "reason" in row:
            if row["reason"] in ("changed", "vanished"):
                return [self.quiet(row)]
            return [self.decide(row, ("read", row["path"]), f"Make {row['path']} readable ({row['detail']}): it "
                                "held back " + row["skipped"], waits=True)]
        if row.get("changed_during_audit"):
            return [self.quiet(row)]
        handler = getattr(self, "plan_" + row["code"].replace("-", "_"), None)
        if handler:
            return handler(row)
        return [self.decide(row, ("review", row["id"]), f"Review: {row['message']}",
                            facts=[f"{row.get('item') or row.get('path') or ''}"])]

    def quiet(self, row):
        return self.add(("quiet",), "quiet", "Something was writing to the workspace while the audit ran (a crawl, "
                        "a rename, an edit pass). Let it finish, then run the audit again before repairing anything",
                        [row["id"]], commands=[command("library_audit", "--workspace", self.ws)])

    def missing_parts(self, row):
        path = row.get("path") or ""
        pub = self.audit.publishers.get(file_publisher(path) or "")
        rel = path.split("/raw/", 1)[1] if "/raw/" in path else ""
        return pub, rel, (pub.missing.get(rel) if pub else None)

    def plan_capture_deleted(self, row):
        pub, rel, missing = self.missing_parts(row)
        if missing is None:
            return [self.decide(row, ("review", row["id"]), f"Review: {row['message']}")]
        path, keys = row["path"], []
        if missing.owner in ("ambiguous", "conflicting"):
            claimants = sorted({source.split(" ", 1)[0] for source, _ in missing.pointers if source != "file name"})
            how = "; ".join(self.editing(brain) for brain in claimants)
            opened = [k for brain in claimants for k in self.begin(brain, [row["id"]])]
            self.after_checkpoint += [b for b in claimants if self.protected(b) and b not in self.after_checkpoint]
            keys.append(self.decide(row, ("owner", path), f"Decide whose capture {path} was, and correct the claims "
                                    "that are wrong (the capture run that wrote it is in "
                                    f"library/{pub.name}/crawl-log.md). To correct a claim: {how}", waits=True,
                                    after=opened,
                                    facts=[f"{source} says {', '.join(qualify(pub.name, items))}"
                                           for source, items in missing.pointers]))
        elif missing.item and pub.valid(missing.item):
            keys += self.repoint(row, path, f"library/{pub.name}/raw/{pub.valid(missing.item)[0].rel}")
        elif missing.item and self.recaptured(pub, missing.item):
            # Its item's other capture was captured again under a recorded name: settle that hash question first;
            # then the audit shows the citations' new target. No second capture.
            keys.append(self.rehash(row, pub, self.recaptured(pub, missing.item), waits=True))
        elif missing.item:
            capture, same_path = self.capture(row, pub.name, missing.item)
            keys += capture
            if same_path:
                for brain, pages in sorted(self.pages(row, path).items()):
                    keys.append(self.requote(row, brain, path, pages, after=capture))
        else:
            keys.append(self.decide(row, ("origin", path), f"No catalogue item matches {path}: find where it came "
                                    f"from (library/{pub.name}/crawl-log.md), then capture it again or remove its "
                                    "citations", waits=True))
        if missing.recorded:
            keys += self.record(row)
        return keys

    plan_reference_missing_file = plan_capture_deleted

    def plan_capture_owner_conflict(self, row):
        """The question of whose a missing capture was: the same decision as the missing capture's own steps."""
        pub, rel, missing = self.missing_parts(row)
        if missing is None or missing.owner not in ("ambiguous", "conflicting"):
            return [self.decide(row, ("review", row["id"]), f"Review: {row['message']}")]
        return self.plan_capture_deleted(row)  # its steps are keyed: they merge with the missing capture's

    plan_capture_owner_unclear = plan_capture_owner_conflict

    def plan_item_capture_lost(self, row):
        publisher, _, item = (row.get("item") or "").partition("/")
        pub = self.audit.publishers.get(publisher)
        written = {location_file(r["brain"], r["where"]) for r in row.get("affects", {}).get("references", [])
                   if r["brain"] and r["where"].endswith("(frontmatter item)")}
        for rel, missing in sorted(pub.missing.items()) if pub else []:
            disputed = {page for _, _, page in missing.pages}
            if missing.owner in ("ambiguous", "conflicting") and written and written <= disputed:
                # Its loss rests only on claims in an unsettled ownership question: whether it needs capturing
                # is part of that decision, not a guess to act on now.
                path = f"library/{pub.name}/raw/{rel}"
                return self.plan_capture_deleted({**row, "path": path, "code": "capture-deleted",
                                                  "affects": {**row.get("affects", {})}})[:1]
        return self.capture(row, publisher, item)[0]

    def plan_capture_changed(self, row):
        publisher, _, item = (row.get("item") or "").partition("/")
        path = row.get("path") or ""
        if not item:
            return [self.decide(row, ("review", row["id"]), f"Review {path}: it changed after capture and names no "
                                "item; restore it from a backup or capture its source again", waits=True)] + self.record(row)
        pub = self.audit.publishers.get(publisher)
        if pub and len(pub.fetched.get(path, [])) > 1:
            return [self.rehash(row, pub, path)] + self.record(row)
        # Only a current capture replaces it: an older one it superseded would take citations backwards, and
        # accepting the edited newest capture would keep the damage as the item's capture.
        others = [c for c in (pub.valid(item) if pub else [])
                  if f"library/{publisher}/raw/{c.rel}" != path and not c.superseded]
        if others:  # already captured again (a dated recapture): move citations off the edited file, then accept it
            return self.repoint(row, path, f"library/{publisher}/raw/{others[0].rel}") + self.record(row)
        keys, same_path = self.capture(row, publisher, item, replacing=path)
        if same_path:
            for brain, pages in sorted(self.pages(row, path).items()):
                keys.append(self.requote(row, brain, path, pages, after=keys))
        return keys + self.record(row)

    @staticmethod
    def recaptured(pub, item):
        """The item's capture that the crawl log shows was captured again under the same name, if any."""
        return next((f"library/{pub.name}/raw/{c.rel}" for c in pub.by_item.get(item, [])
                     if c.rel in pub.changed and len(pub.fetched.get(f"library/{pub.name}/raw/{c.rel}", [])) > 1), None)

    def rehash(self, row, pub, path, waits=False):
        """A file captured again under a recorded name: its hash record is older than the file. Whether it was
        edited since is the owner's to say; the audit cannot tell an edit from the newer capture."""
        logged = pub.fetched.get(path, [])
        return self.decide(row, ("rehash", path), f"{path} differs from its recorded hash, but the crawl log shows it "
                           f"was captured {len(logged)} times under this name (the capture tools never overwrite, so the "
                           "file was captured again after it was gone): the hash record is older than this file. If "
                           "nothing edited it since its last capture, re-record the hashes (the record step); if it "
                           "was edited, move it out of library/ and capture it again", waits=waits,
                           facts=[f"crawl log: {line[:160]}" for line in logged])

    def plan_reference_superseded(self, row):
        path = row.get("path") or ""
        newer = row.get("message", "").split("superseded by ", 1)[-1].split(" ", 1)[0]
        if not newer.startswith("raw/"):
            return [self.decide(row, ("review", row["id"]), f"Review: {row['message']}")]
        pub = self.audit.publishers.get(file_publisher(path) or "")
        if pub and newer[len("raw/"):] in pub.changed:  # the newer capture was edited: repair it first, and the
            # audit after its new capture names the citations' target (the cited capture is intact meanwhile)
            return self.plan_capture_changed({**row, "path": f"library/{pub.name}/{newer}"})
        return self.repoint(row, path, f"library/{file_publisher(path)}/{newer}")

    def plan_capture_unrecorded(self, row):
        return self.record(row, init=False)

    def plan_capture_hashes_missing(self, row):
        return self.record(row)

    def plan_capture_manifest_invalid(self, row):
        return [self.decide(row, ("manifest", row.get("path")), f"Restore {row.get('path')} from a backup; if you "
                            "have none, review every capture (raw_guard.py check lists them) before re-recording "
                            "them all")] + self.record(row)

    def plan_raw_supersedes_missing(self, row):
        return [self.decide(row, ("supersedes", row.get("path")), f"{row.get('path')} names a capture that is gone: "
                            "restore that capture from a backup, or accept its loss")] + self.record(row)

    def damaged_capture(self, row):
        return [self.decide(row, ("damaged", row.get("path")), f"{row.get('path')} is damaged ({row['message']}). Raw "
                            "files are never edited: move it out of library/ and capture its source again",
                            waits=True)] + self.record(row)

    plan_raw_publisher_mismatch = plan_raw_missing_source_id = plan_raw_frontmatter = damaged_capture

    def plan_file_not_utf8(self, row):
        if "/raw/" in (row.get("path") or ""):
            return self.damaged_capture(row)
        return self.fix(row, "save it as UTF-8 text")

    def plan_raw_not_in_catalogue(self, row):
        return [self.decide(row, ("catalogue", row.get("path")), f"{row.get('path')} has no catalogue row "
                            f"({row['message']}): add the item to library/{row.get('publisher')}/catalogue.tsv with "
                            "the publisher's catalogue step, or, if the capture is the wrong one, capture the right "
                            "item", waits=True)]

    def plan_sources_yaml_invalid(self, row):
        return self.fix(row, row["message"])

    plan_sources_supersedes_unknown = plan_people_yaml_invalid = plan_selection_invalid = plan_sources_yaml_invalid
    plan_brain_frontmatter = plan_page_frontmatter = plan_sources_yaml_invalid

    def unknown_item(self, row):
        where = [f"{r['brain'] or 'library'}: {r['where']}" for r in row.get("affects", {}).get("references", [])]
        return [self.decide(row, ("item", row.get("item")), f"{row.get('item')}: {row['message']}. Correct or remove "
                            "it where it is named, or catalogue it if it is right", facts=where)]

    plan_item_not_in_catalogue = plan_item_unknown_publisher = plan_item_invalid = unknown_item

    def plan_used_not_selected(self, row):
        brain, item = row.get("brain"), row.get("item")
        if brain in self.audit.tiers.get(item, {}):
            how = (f"raise its tier: {command('selection_override', '--brain', self.brain_path(brain), 'A', item, '--why', '<why>')}")
        else:
            how = f"add `- item: {item}` with `override: A` and a `why` to {brain}/selection.yaml"
        return [self.decide(row, ("select", brain, item), f"{brain}'s wiki uses {item} without selecting it: either "
                            f"{how}, or remove it from the {brain} pages that name it")]

    def plan_item_not_captured(self, row):
        publisher, _, item = (row.get("item") or "").partition("/")
        return self.capture(row, publisher, item, first=True)[0]

    def plan_item_awaiting_speakers(self, row):
        publisher, _, item = (row.get("item") or "").partition("/")
        return [self.add(("speakers", publisher, item), "capture", f"Finish {publisher}/{item}: cluster the voices, "
                         "have a naming agent name them (brief: tools/speaker_naming.md), then write the raw file",
                         [row["id"]], work=True, brains=row.get("affects", {}).get("brains", []),
                         commands=[command("diarize", "--workspace", self.ws, publisher, item),
                                   command("finalize_raw", "--workspace", self.ws, publisher, item)])]

    # --- finishing -------------------------------------------------------------------------------------

    def finish(self, rows):
        """Ordered steps with ids, waits and commands; each problem's step ids."""
        plans = {}
        for row in rows:
            try:
                plans[row["id"]] = self.plan(row)
            except Exception as exc:  # noqa: BLE001 - advice must never stop the report
                plans[row["id"]] = [self.decide(row, ("error", row["id"]), f"(no advice: {type(exc).__name__}: "
                                                f"{one_line(exc)})")]
        fixes = lambda keys: list(dict.fromkeys(f for k in keys for f in self.steps.get(k, {}).get("fixes", [])))
        for key, step in self.steps.items():  # close a pass after everything written into it and captured for it
            if key[0] != "close":
                continue
            brain = key[1]
            step["after"] += [k for k, s in self.steps.items() if k not in step["after"] and k != key and (
                s["kind"] in ("move", "capture") or (s["kind"] in ("edit", "requote", "fix", "decide", "begin")
                                                                 and brain in s["brains"]))]
        if self.waits:
            self.add(("checkpoint",), "checkpoint", "Run the audit again: what the steps before this one produced "
                     "decides the next steps, so follow the new checklist from here", fixes(self.waits),
                     after=self.waits, commands=[command("library_audit", "--workspace", self.ws)])
        for key in [k for k in self.steps if k[0] == "begin"]:  # every pass begun here is closed here
            brain = key[1]
            self.add(("close", brain), "close", f"Close {brain}'s wiki edit pass", self.steps[key]["fixes"],
                     brains=[brain], commands=[command("build_wiki_index", "--brain", self.brain_path(brain))])
            self.add(("check", brain), "check", f"Check {brain}'s citations and quotes", self.steps[key]["fixes"],
                     brains=[brain], after=[("close", brain)],
                     commands=[command("check_wiki", "--brain", self.brain_path(brain))])
        for refs in self.audit.brain_refs:  # a pass left open (a correction waiting for a capture): close it last
            brain = refs["name"]
            if self.protected(brain) and self.open_pass(brain):
                mine = [r["id"] for r in rows if brain in (r.get("affects", {}).get("brains", []) or [r.get("brain")])]
                close = self.add(("close", brain), "close", f"Close {brain}'s open wiki edit pass: it closes once every "
                                 "page it holds passes check_wiki.py, so after the steps before it",
                                 mine, brains=[brain], commands=[command("build_wiki_index", "--brain",
                                                                         self.brain_path(brain))])
                self.steps[close]["after"] += [k for k, s in self.steps.items()
                                               if s["kind"] in ("move", "capture", "edit", "requote")
                                               and k not in self.steps[close]["after"]]
                self.add(("check", brain), "check", f"Check {brain}'s citations and quotes", mine, brains=[brain],
                         after=[close], commands=[command("check_wiki", "--brain", self.brain_path(brain))])
        # A brain whose pages still cite a capture that only the next checklist restores (a step before the
        # checkpoint decides it) cannot pass check_wiki.py before then: its pass closes, and it is checked, later.
        waiting = set(self.after_checkpoint) | {b for k in self.waits for b in self.steps.get(k, {}).get("brains", [])}
        for brain in sorted(waiting):
            if ("checkpoint",) not in self.steps:
                break
            for kind in ("close", "check"):
                step = self.steps.get((kind, brain))
                if step and ("checkpoint",) not in step["after"]:
                    step["after"].append(("checkpoint",))
                    step["do"] += (" (after the checkpoint: its pages cite a capture that the next checklist brings "
                                   "back; check_wiki.py fails until then)")
        if ("record",) in self.steps:
            step = self.steps[("record",)]
            init = any(step["data"]["init"])
            step["do"] = ("Re-record capture hashes once every flagged capture is repaired or knowingly accepted. "
                          "--init accepts every file now in raw/: review `raw_guard.py check` first" if init else
                          "Review the captures listed as unrecorded, then record their hashes")
            step["commands"] = [command("raw_guard", "--workspace", self.ws, "record", *(["--init"] if init else []))]
            hash_decisions = [k for k in self.steps if k[0] == "decide" and k[1] in ("rehash", "manifest", "supersedes",
                                                                                      "damaged", "owner", "origin")]
            step["after"] += [k for k, s in self.steps.items() if k not in step["after"] and (
                s["kind"] in ("move", "capture") or k in hash_decisions)]
            if any(k in self.waits and k[1] in ("owner", "origin", "damaged") for k in hash_decisions) \
                    and ("checkpoint",) in self.steps:
                step["after"].append(("checkpoint",))  # decide what a recorded file was before accepting its loss
        if self.steps:
            self.add(("audit",), "audit", "Run the audit again to confirm the repairs", fixes(list(self.steps)),
                     after=[k for k in self.steps if k != ("audit",)],
                     commands=[command("library_audit", "--workspace", self.ws)])
        if ("quiet",) in self.steps:  # nothing else until the workspace is quiet and audited again
            for key, step in self.steps.items():
                if key != ("quiet",) and ("quiet",) not in step["after"]:
                    step["after"].append(("quiet",))
        for step in self.steps.values():
            self.render(step)
        for step in self.work.values():
            self.render(step)
        def order(book):
            """Every step after the steps it waits for; the step kind, then insertion, breaks ties."""
            rank = {key: (STEP_ORDER.index(s["kind"]), n) for n, (key, s) in enumerate(book.items())}
            done, out = set(), []
            while len(out) < len(book):
                ready = [k for k in book if k not in done and all(a in done or a not in book for a in book[k]["after"])]
                if not ready:  # a cycle would be a planner bug: fall back to the kind order rather than loop
                    ready = [k for k in book if k not in done]
                key = min(ready, key=rank.get)
                done.add(key)
                out.append(book[key])
            return out
        ids = {}
        for n, step in enumerate(order(self.steps), 1):
            ids[step["key"]] = f"S{n}"
        for n, step in enumerate(order(self.work), 1):
            ids[step["key"]] = f"N{n}"
        public = lambda book: [{"id": ids[s["key"]], "kind": s["kind"], "do": s["do"], "commands": s["commands"],
                                "details": s["details"], "after": sorted((ids[a] for a in s["after"] if a in ids),
                                                                         key=lambda i: int(i[1:])),
                                "fixes": sorted(s["fixes"], key=lambda i: (i[0], int(i[1:]))),
                                "brains": sorted(b for b in s["brains"] if b),
                                **({"changes": [{"page": page, "from": old, "to": new}
                                                for page, old, new in s["data"]["changes"]]}
                                   if s["kind"] == "edit" else {})} for s in order(book)]
        steps_of = {row_id: sorted({ids[k] for k in keys if k in ids}, key=lambda i: (i[0], int(i[1:])))
                    for row_id, keys in plans.items()}
        checkpoint = ids.get(("checkpoint",))
        for row_id, keys in plans.items():  # the checkpoint, record and final audit serve every problem they wait on
            for key in (("record",), ("audit",)):
                if key in ids and row_id in self.steps[key]["fixes"] and ids[key] not in steps_of[row_id]:
                    steps_of[row_id].append(ids[key])
            if checkpoint and row_id in self.steps[("checkpoint",)]["fixes"] and checkpoint not in steps_of[row_id]:
                steps_of[row_id].append(checkpoint)
            steps_of[row_id].sort(key=lambda i: (i[0], int(i[1:])))
        return public(self.steps), public(self.work), steps_of

    def render(self, step):
        """Commands and instructions that depend on everything gathered for a step."""
        step["details"] = list(step["data"].get("facts", []))
        kind, key = step["kind"], step["key"]
        if kind == "edit":
            brain = key[1]
            changes = step["data"]["changes"]
            targets = sorted({(old, new) for _, old, new in changes})
            step["do"] = (f"In {brain}, point the citations of " + "; ".join(f"{old} at {new}" for old, new in targets)
                          + (" in its wiki edit pass: edit each page as a draft, then write it" if self.protected(brain)
                             else " by editing the pages directly (this brain has no edit protection)"))
            pages = sorted({page for page, _, _ in changes})
            step["details"] += [f"{page}: replace [[{old[:-3]}]] with [[{new[:-3]}]] (and `{old}` with `{new}` in "
                                f"`sources:`, if it is listed there)"
                                for page in pages for where, old, new in changes if where == page]
            cards = [page for page in pages if not page.startswith("wiki/")]
            step["details"] += [f"{page}: the brain card is not a wiki page; edit it directly (wiki_edits.py only "
                                "publishes pages inside wiki/)" for page in cards]
            pages = [page for page in pages if page not in cards]
            if self.protected(brain):  # the pass is begun by its own step (or is open already): write only
                owned = self.owner_edited(brain)
                proposed = [page for page in pages if page in owned or brain in self.unknown_owned]
                step["commands"] = [
                    command("wiki_edits", "--brain", self.brain_path(brain), "propose", page, "--from", DRAFT,
                            "--why", WHY) if page in proposed else
                    command("wiki_edits", "--brain", self.brain_path(brain), "write", page, "--from", DRAFT)
                    for page in pages]
                if proposed:
                    reason = (f"its protected pages could not be read ({self.unknown_owned[brain]})"
                              if brain in self.unknown_owned else "its owner edited it")
                    step["details"] += [f"{page}: {reason}, so the change is proposed, not written; the owner "
                                        "reviews it (wiki_edits.py review, then approve or reject)"
                                        for page in proposed]
        elif kind == "requote":
            brain, file = key[1], key[2]
            pages = [self.audit.ws / brain / page for page in step["data"]["pages"]]
            base = command("requote", "--brain", self.brain_path(brain), file, *pages)
            step["do"] = (f"Re-anchor {brain}'s quotes on {file}: the first command lists what it would change, "
                          "--apply changes what matches closely enough (lower matches are listed for you to fix)")
            step["commands"] = [base, base + " --apply"]
            if self.protected(brain):  # requote.py --apply skips owner-edited pages: propose their quotes instead
                owned = self.owner_edited(brain)
                proposed = [page for page in step["data"]["pages"] if page.startswith("wiki/")
                            and (page in owned or brain in self.unknown_owned)]
                step["commands"] += [command("wiki_edits", "--brain", self.brain_path(brain), "propose", page,
                                             "--from", DRAFT, "--why", WHY) for page in proposed]
                step["details"] += [f"{page}: requote.py --apply skips it (its owner edited it): draft its re-anchored "
                                    "quotes and propose them; the owner reviews them (wiki_edits.py review, then "
                                    "approve or reject)" for page in proposed]
        elif kind == "capture" and len(step["brains"]) > 1:
            step["do"] += f" (once, for {', '.join(sorted(step['brains']))})"


def attention_group(row):
    if "reason" in row:
        return "changed" if row["reason"] in ("changed", "vanished") else "unchecked"
    if row.get("changed_during_audit"):
        return "changed"
    return row["severity"]


def build_attention(audit, findings, unchecked):
    """(attention, checklist, next_work): the problems most urgent first (confirmed problems, then what changed
    during the audit, other open questions, warnings, pending work), each with the checklist steps that fix it;
    the repair checklist in order; and pending work, which is not a repair."""
    rank = {group: n for n, (group, _) in enumerate(ATTENTION_GROUPS)}
    rows = sorted([*findings, *unchecked], key=lambda r: (rank[attention_group(r)],
                                                          -len(r.get("affects", {}).get("brains", [])), r["id"]))
    planner = Planner(audit)
    checklist, next_work, steps_of = planner.finish(rows)
    by_path = {r.get("path"): r for r in rows if "reason" not in r and r.get("path")}
    folded = {r["id"]: by_path[r["path"]]["id"] for r in rows
              if "reason" in r and attention_group(r) == "unchecked" and r["path"] in by_path}
    attention, moved = [], [r for r in rows if attention_group(r) == "changed"]
    for row in rows:
        group = attention_group(row)
        if row["id"] in folded or (group == "changed" and row is not moved[0]):
            continue
        together = ([row] + [r for r in rows if folded.get(r["id"]) == row["id"]]) if group != "changed" else moved
        affects = {key: sorted({v for r in together for v in r.get("affects", {}).get(key, [])})
                   for key in ("brains", "items", "publishers")}
        code = ("changed-during-audit" if group == "changed" else row.get("code") or
                f"could-not-check ({row.get('reason')})")
        entry = {
            "entries": [r["id"] for r in together], "group": dict(ATTENTION_GROUPS)[group],
            "certainty": "confirmed" if group in ("integrity", "warning", "pending") else "uncertain", "code": code,
            "subject": (plural(len({r['path'] for r in moved if 'reason' in r}), "changed path") if group == "changed"
                        else row.get("item") or row.get("path") or ""),
            "title": ("the workspace changed while the audit ran; nothing that rests on it is confirmed"
                      if group == "changed" else TITLES.get(code) or (row.get("detail") if "reason" in row
                                                                       else row.get("message", "").split(";")[0])),
            "brains": [row["brain"]] if row.get("brain") and group != "changed" else affects["brains"],
            "items": affects["items"], "publishers": affects["publishers"],
            "steps": sorted({s for r in together for s in steps_of.get(r["id"], [])}, key=lambda i: (i[0], int(i[1:]))),
        }
        if group == "changed":
            entry["changed_paths"] = sorted({r["path"] for r in moved if "reason" in r})
        attention.append(entry)
    return [{"id": f"A{n}", **entry} for n, entry in enumerate(attention, 1)], checklist, next_work


def build(audit):
    """The complete report. Filters only select from it (see select()), so they never change what is known."""
    order = {s: i for i, s in enumerate(SEVERITIES)}
    found = sorted(audit.findings, key=lambda f: (order[f.severity], f.publisher or "", f.brain or "", f.code,
                                                  f.item or "", f.path or ""))
    findings = [{"id": f"P{n}", **f.as_json()} for n, f in enumerate(found, 1)]
    pending = sorted(audit.unchecked, key=lambda u: (u.publisher or "", u.brain or "", u.path, u.reason))
    unchecked = [{"id": f"U{n}", **u.as_json()} for n, u in enumerate(pending, 1)]
    pubs = []
    for pub in audit.publishers.values():
        states = {}
        for item in pub.rows:
            states.setdefault(pub.state(item), []).append(item)
        pubs.append({
            "name": pub.name, "catalogued": len(pub.rows), "captured": len(states.get("captured", [])),
            "uncaptured": len(states.get("uncaptured", [])),
            "awaiting_speakers": len(states.get("awaiting-speakers", [])),
            "lost": len(states.get("lost", [])), "damaged": len(states.get("damaged", [])),
            "unclear": len(states.get("unclear", [])), "unchecked": len(states.get("unknown", [])),
            "changed": len(states.get("changed", [])),
            "raw_files": len(pub.hashes) + len(pub.unreadable), "hash_manifest": pub.manifest_state == "ok",
            "coverage": {"sources": pub.sources_state, "catalogue": "error" if pub.failed else pub.catalogue_state,
                         "capture_hashes": pub.manifest_state,
                         "unreadable_files": sorted(f"raw/{r}" for r in pub.unreadable),
                         "unlisted_folders": sorted(f"raw/{b}" if b != "." else "raw/" for b in pub.blocked),
                         "changed_during_audit": sorted(p for p in audit.changed
                                                        if p.startswith(f"library/{pub.name}/"))},
            "uncaptured_items": sorted(states.get("uncaptured", [])),
            "awaiting_speaker_items": sorted(states.get("awaiting-speakers", [])),
            "lost_items": {i: sorted(set(pub.lost[i])) for i in sorted(states.get("lost", []))},
            "unclear_items": {i: sorted(f"raw/{r}" for r in pub.unclear[i]) for i in sorted(states.get("unclear", []))},
            "unchecked_items": {i: sorted(pub.unknown[i]) for i in sorted(states.get("unknown", []))},
            "changed_items": {i: sorted(set(pub.unstable_own.get(i, []) + pub.unstable.get(i, [])))
                              for i in sorted(states.get("changed", []))},
            "items_with_missing_captures": {
                i: {"valid": sorted(f"raw/{c.rel}" for c in pub.valid(i)),
                    "changed": sorted(f"raw/{c.rel}" for c in pub.by_item.get(i, []) if c.rel in pub.changed),
                    "missing": sorted(f"raw/{r}" for r in pub.partial[i])}
                for i in sorted(pub.partial)},
            "unattributed_missing_captures": {f"raw/{r}": {"owner": m.owner, "candidates": m.candidates}
                                              for r, m in sorted(pub.missing.items()) if not m.item},
            "brains": sorted({b["name"] for b in audit.brains if pub.name in brain_publishers(b)}),
        })
    brain_rows = []
    for b in audit.brains:
        items, files = b["items"], b["files"]
        selected = {}
        for i in items:
            selected[i["tier"] or "?"] = selected.get(i["tier"] or "?", 0) + 1
        wanted = [i for i in items if i["tier"] in CAPTURE_TIERS]
        count = lambda *states: sum(i["state"] in states for i in wanted)
        hits = [r for r in [*findings, *unchecked] if b["name"] in r["affects"]["brains"]]
        brain_rows.append({
            "name": b["name"], "kind": b["kind"],
            "coverage": {"brain_md": b["card"], "selection": b["selection_state"]},
            "selected": selected, "captured": count("captured"), "pending": count("uncaptured", "awaiting-speakers"),
            "lost": count("lost"), "damaged": count("damaged"), "unclear": count("unclear"),
            "unchecked": count("unchecked"), "changed": count("changed"),
            "problems": sum(i["state"] in ("invalid", "unknown-publisher", "not-in-catalogue") for i in items),
            "citations": sum(files.values()), "cited_files": len(files),
            "publishers": sorted(brain_publishers(b)),
            "affected_by": {**{s: sum(r.get("severity") == s for r in hits) for s in SEVERITIES},
                            "unchecked": sum("reason" in r for r in hits)},
            "items": items,
        })
    dossiers = build_dossiers(audit, findings, unchecked)
    return {"tool": "library_audit", "version": VERSION, "workspace": str(audit.ws), "read_only": True,
            **dict(zip(("attention", "checklist", "next_work"), build_attention(audit, findings, unchecked))),
            "publishers": pubs, "brains": brain_rows, "affected_items": dossiers,
            "missing_captures": missing_capture_rows(audit), "findings": findings, "unchecked": unchecked}


def brain_publishers(summary):
    """Publishers a brain selects from, names items of, or cites."""
    return ({i["item"].partition("/")[0] for i in summary["items"] if "/" in i["item"]}
            | {file_publisher(t) for t in summary["files"] if file_publisher(t)}
            | set(summary.get("named_publishers", ())))


def select(full, publishers=(), brains=()):
    """The report limited to some publishers and/or brains: a subset of `full`, every entry unchanged.

    A problem is kept when it affects a chosen publisher and a chosen brain. Problems of one brain only
    (its selection.yaml, its pages) follow that brain. A library problem no brain is affected by is kept
    for a brain filter when it is in a publisher that brain uses."""
    P, B = set(publishers or ()), set(brains or ())
    reach = set().union(*(set(b["publishers"]) for b in full["brains"] if b["name"] in B)) if B else set()

    def keep(entry):
        affects = entry.get("affects", {})
        pubs = set(affects.get("publishers", [])) | ({entry["publisher"]} if entry.get("publisher") else set())
        brs = set(affects.get("brains", [])) | ({entry["brain"]} if entry.get("brain") else set())
        if P and pubs and not pubs & P:
            return False
        if B and brs:
            return bool(brs & B)
        return not B or not pubs or bool(pubs & reach)

    findings = [f for f in full["findings"] if keep(f)]
    unchecked = [u for u in full["unchecked"] if keep(u)]
    counts = {s: sum(f["severity"] == s for f in findings) for s in SEVERITIES}
    dossiers = [d for d in full["affected_items"] if (not P or d["item"].partition("/")[0] in P)
                and (not B or set(d["brains"]) & B)]
    status = ("integrity-issues" if counts["integrity"] else "incomplete" if unchecked
              else "uncertain" if counts["uncertain"] else "warnings" if counts["warning"]
              else "pending" if counts["pending"] else "clean")
    pubs = [p for p in full["publishers"] if (not P or p["name"] in P) and (not B or p["name"] in reach)]
    brain_rows = [b for b in full["brains"] if (not B or b["name"] in B) and (not P or set(b["publishers"]) & P)]
    kept = {entry["id"] for entry in findings + unchecked}
    steps = waited_for(full["checklist"] + full["next_work"], kept)
    return {
        "tool": full["tool"], "version": full["version"], "workspace": full["workspace"], "read_only": True,
        "filters": {"publishers": sorted(P), "brains": sorted(B)},
        "summary": {"status": status, "confirmed_problems": counts["integrity"],
                    "open_questions": counts["uncertain"] + len(unchecked), **counts, "unchecked": len(unchecked),
                    "changed_during_audit": sum(u["reason"] in ("changed", "vanished") for u in unchecked),
                    "publishers": len(pubs), "brains": len(brain_rows), "affected_items": len(dossiers),
                    "needs_attention": sum(bool(set(a["entries"]) & kept) for a in full["attention"])},
        "attention": [a for a in full["attention"] if set(a["entries"]) & kept],
        "checklist": [s for s in full["checklist"] if s["id"] in steps],
        "next_work": [s for s in full["next_work"] if s["id"] in steps],
        "publishers": pubs, "brains": brain_rows, "affected_items": dossiers,
        "missing_captures": [m for m in full["missing_captures"] if (not P or m["publisher"] in P)
                             and (not B or set(m["brains"]) & B)],
        "findings": findings, "unchecked": unchecked,
    }


def report(audit, publishers=None, brains=None):
    """The JSON document. Top-level keys:

    tool, version, workspace, read_only, filters {publishers, brains},
    summary {status: clean|pending|warnings|uncertain|incomplete|integrity-issues, confirmed_problems,
             open_questions, integrity, uncertain, warning, pending, unchecked, changed_during_audit,
             publishers, brains, affected_items, needs_attention},
    attention [{id, entries [problem and unchecked ids], group: confirmed problem | changed during the audit |
                open question | could not check | warning | pending work, certainty, code, subject, title,
                brains, items, publishers, changed_paths?, steps [{step, do, command (or null)}]}],
    publishers [{name, catalogued, captured, uncaptured, awaiting_speakers, lost, damaged, unclear, unchecked,
                 raw_files, hash_manifest, coverage {...}, ..._items, items_with_missing_captures,
                 unattributed_missing_captures, brains}],
    brains [{name, kind, coverage, selected, captured, pending, lost, damaged, unclear, unchecked, problems,
             citations, cited_files, publishers, affected_by {integrity, uncertain, warning, pending,
             unchecked}, items [{item, tier, state}]}],
    affected_items [{item, state, catalogue {status, lines?, title?, url?},
                     captures [{file, status: valid|changed|missing, hash?, owner?, evidence?, superseded?,
                                supersedes?}]   (known to be this item's),
                     possible_captures [{file, status: missing|unreadable|unidentified|unlisted-folder, owner:
                                ambiguous|conflicting|unknown, pointers?, evidence?}]   (may be this item's),
                     confirmed [{id, code, severity}], uncertain [{id, code, detail?}],
                     used_by {brain: [where]}, brains}],
    missing_captures [{publisher, file, recorded, cited_by, owner, item, candidates, pointers, evidence,
                       brains}],
    findings [{id, severity, certainty, code, message, publisher?, brain?, item?, path?, refs?, candidates?,
               affects {items, brains, publishers, citations [{brain, where, file}],
                        references [{brain, where, item}]}}],
    unchecked [{id, path, reason, detail, skipped, publisher?, brain?, affects {...}}]

    Each problem is listed once however many brains share it: `affects` names every item, brain, citation
    and reference it concerns, and dossiers point at problems by id. `confirmed` findings state what the
    audit observed (severity integrity, warning or pending); `uncertain` findings and `unchecked` entries
    are open questions it cannot decide. Filtering only selects entries: each one is identical to the
    same entry of the unfiltered report.
    """
    return surrogate_free(select(build(audit), publishers, brains))


def render_dossier(d):
    verdicts = {
        "captured": "captured", "damaged": "DAMAGED: every capture was edited after capture",
        "lost": "LOST: captured before, no capture now", "unclear": "UNCERTAIN: may have lost a capture",
        "unchecked": "UNCHECKED: could not be checked", "uncaptured": "not captured yet",
        "changed": "CHANGED DURING THE AUDIT: not settled, run the audit again",
        "awaiting-speakers": "awaiting the speaker pass", "not-in-catalogue": "NOT IN CATALOGUE",
        "unknown-publisher": "UNKNOWN PUBLISHER"}
    verdict = verdicts.get(d["state"], d["state"])
    if d["state"] == "captured" and any(c["status"] == "missing" and c.get("owner") == "attributed"
                                        for c in d["captures"]):
        verdict = "captured (a valid capture remains; another capture is missing)"
    lines = [f"  {d['item']}: {verdict}"]
    cat = d["catalogue"]
    if cat["status"] in ("listed", "duplicate"):
        where = ", ".join(str(n) for n in cat["lines"])
        dup = " (DUPLICATE id)" if cat["status"] == "duplicate" else ""
        lines.append(f"      catalogue:  line{'s' if len(cat['lines']) > 1 else ''} {where}{dup}: {cat['title']}")
    else:
        lines.append(f"      catalogue:  {cat['status']}")
    labels = {"valid": "valid", "changed": "CHANGED after capture", "missing": "MISSING",
              "unreadable": "could not be read", "unidentified": "unreadable frontmatter",
              "unlisted-folder": "folder could not be listed"}
    for key, title in (("captures", "captures:"), ("possible_captures", "maybe its:")):
        if not d[key] and key == "captures":
            lines.append("      captures:   none")
        for n, c in enumerate(d[key]):
            label = labels.get(c["status"], c["status"])
            notes = []
            if c.get("hash") in ("verified", "unrecorded", "no-record"):
                notes.append({"verified": "hash verified", "unrecorded": "hash not recorded",
                              "no-record": "no hash record"}[c["hash"]])
            if c.get("superseded"):
                notes.append("superseded")
            if c.get("changed_during_audit"):
                notes.append("as read: it CHANGED during the audit")
            if c.get("owner") == "attributed":
                notes.append("confirmed as this item's")
            elif c.get("owner") in ("ambiguous", "conflicting", "changed"):
                notes.append("OWNER UNCERTAIN: " + {"ambiguous": "several items fit", "conflicting": "evidence conflicts",
                                                    "changed": "evidence changed during the audit"}[c["owner"]])
            lines.append(f"      {title if n == 0 else '':<11} {c['file']}: {label}"
                         f"{' (' + '; '.join(notes) + ')' if notes else ''}")
            if c["status"] == "missing":
                for evidence in c.get("evidence", []):
                    lines.append(f"                    existed: {evidence}")
                for pointer in c.get("pointers", []):
                    lines.append(f"                    {pointer['source']} says {', '.join(pointer['says'])}")
    for key, title in (("confirmed", "confirmed:"), ("uncertain", "uncertain:")):
        entries = d[key]
        if not entries:
            lines.append(f"      {title:<11} none")
        for n, e in enumerate(entries):
            head = title if n == 0 else ""
            detail = f": {e['detail']}" if e.get("detail") else ""
            lines.append(f"      {head:<11} {e['id']} {e['code']}{detail}")
    users = "; ".join(f"{b} ({', '.join(locs[:2])}{', ...' if len(locs) > 2 else ''})"
                      for b, locs in sorted(d["used_by"].items()))
    lines.append(f"      used by:    {users or 'no brain'}")
    return lines


def affects_lines(entry, verbose, indent="      "):
    """Which items, brains and citations one problem reaches (listed once, however many brains)."""
    affects = entry.get("affects") or {}
    lines = []
    if len(affects.get("items", [])) > 1 or (affects.get("items") and affects["items"] != [entry.get("item")]):
        lines.append(f"{indent}items:     {', '.join(affects['items'])}")
    per_brain = []
    for brain in affects.get("brains", []):
        cites = sum(c["brain"] == brain for c in affects["citations"])
        names = sum(r["brain"] == brain for r in affects["references"])
        parts = [plural(cites, "citation")] * bool(cites) + [plural(names, "reference")] * bool(names)
        per_brain.append(f"{brain} ({', '.join(parts)})" if parts else brain)
    library = [r["where"] for r in affects.get("references", []) if not r["brain"]]
    if per_brain or library:
        lines.append(f"{indent}brains:    {', '.join(per_brain) or 'none'}"
                     + (f"; also {', '.join(library)}" if library else ""))
    citations = [f"{c['brain']} {c['where']}" for c in affects.get("citations", [])]
    if citations:
        shown = citations if verbose else citations[:4]
        more = f" (+{len(citations) - len(shown)} more)" if len(citations) > len(shown) else ""
        lines.append(f"{indent}citations: {', '.join(shown)}{more}")
    return lines


def render_attention(data, limit):
    """What needs attention, as a repair checklist: the problems (each with the steps that fix it), then the
    steps in order, each once, with what it waits for; then pending work."""
    entries, steps, work = data["attention"], data["checklist"], data["next_work"]
    if not entries:
        return []
    counts = {}
    for entry in entries:
        counts[entry["group"]] = counts.get(entry["group"], 0) + 1
    nouns = {"confirmed problem": "confirmed problem", "changed during the audit": "change during the audit",
             "open question": "open question", "could not check": "unreadable input", "warning": "warning",
             "pending work": "pending item"}
    out = ["", "What needs attention: " + ", ".join(plural(n, nouns[group]) for group, n in counts.items())]
    out.append("  Problems (each fixed by the checklist steps named)")
    shown = [e for e in entries if e["group"] == "confirmed problem"]
    rest = [e for e in entries if e["group"] != "confirmed problem"]
    shown += rest[:max(limit - len(shown), 0)] if limit else rest
    for entry in shown:
        subject = f"{entry['subject']}: " if entry["subject"] else ""
        out.append(f"    {entry['id']} {entry['group'].upper()}: {', '.join(entry['entries'])} {entry['code']}: "
                   f"{subject}{entry['title']}")
        if entry.get("changed_paths"):
            out.append(f"        changed: {', '.join(entry['changed_paths'])}")
        out.append(f"        brains: {', '.join(entry['brains']) or 'none (library only)'}; "
                   f"steps: {', '.join(entry['steps']) or 'none'}")
    if len(shown) < len(entries):
        out.append(f"    ... {len(entries) - len(shown)} more (see --json, or --limit 0)")

    every = []

    def step_lines(step):
        waits = f"  (after {', '.join(step['after'])})" if step["after"] else ""
        if step["after"] and step["after"] == every and len(every) > 1:
            waits = "  (after every step above)"
        every.append(step["id"])
        lines = [f"    [ ] {step['id']} {step['kind'].upper()}: {step['do']}{waits}"]
        fixes = f"for {', '.join(step['fixes'])}" + (f"; brains: {', '.join(step['brains'])}" if step["brains"] else "")
        lines.append(f"          {fixes}")
        lines += [f"          - {detail}" for detail in step["details"]]
        lines += [f"          $ {cmd}" for cmd in step["commands"]]
        return lines

    if steps:
        out.append("  Repair checklist: in order; a step waits for the steps named after it. Recommendations only: "
                   "the audit runs none of them; commands run from the repository root, <placeholders> are yours "
                   "to fill in")
        for step in steps:
            out += step_lines(step)
    if work:
        out.append("  Next work (not repairs)")
        for step in work:
            out += step_lines(step)
    return out


def render_text(data, limit=20, verbose=False):
    out = [f"Library audit of {data['workspace']} (read-only: nothing was changed)"]
    filters = [f"{k}: {', '.join(v)}" for k, v in data["filters"].items() if v]
    if filters:
        out.append("Limited to " + "; ".join(filters) + " (entries and ids are those of the full report)")
    capped = lambda rows, unit=1: rows if not limit or len(rows) <= limit * unit else \
        rows[:limit * unit] + [f"  ... {len(rows) - limit * unit} more lines (see --json)"]
    out += ["", "Publishers"]
    for p in data["publishers"]:
        coverage = p["coverage"]
        if coverage["catalogue"] in ("unreadable", "error"):
            parts = ["catalogue could not be read"]
        elif coverage["catalogue"] == "missing":
            parts = ["no catalogue"]
        else:
            parts = [f"{p['catalogued']} catalogued", f"{p['captured']} captured", f"{p['uncaptured']} not captured"]
        for key, label in (("awaiting_speakers", "awaiting speaker pass"), ("lost", "LOST"), ("damaged", "DAMAGED"),
                           ("unclear", "uncertain"), ("unchecked", "unchecked"), ("changed", "CHANGED during the audit")):
            if p[key]:
                parts.append(f"{p[key]} {label}")
        parts.append(plural(p["raw_files"], "raw file"))
        if coverage["unreadable_files"]:
            parts.append(f"{len(coverage['unreadable_files'])} unreadable")
        parts.append({"ok": "hashes recorded", "missing": "no capture hashes"}.get(
            coverage["capture_hashes"], f"capture hashes {coverage['capture_hashes']}"))
        out.append(f"  {p['name']}: " + ", ".join(parts))
        if verbose:
            out += capped([f"    not captured: {i}" for i in p["uncaptured_items"]])
            out += capped([f"    awaiting speakers: {i}" for i in p["awaiting_speaker_items"]])
    if not data["publishers"]:
        out.append("  (none)")
    out += ["", "Brains"]
    for b in data["brains"]:
        tiers = ", ".join(f"{t} {n}" for t, n in sorted(b["selected"].items()))
        state = b["coverage"]["selection"]
        selected = (f"{sum(b['selected'].values())} selected ({tiers})" if b["selected"] else
                    "no selection.yaml" if state == "missing" else
                    f"selection.yaml {state}" if state != "ok" else "0 selected")
        parts = [selected, f"{b['captured']} captured", f"{b['pending']} pending"]
        for key, label in (("lost", "LOST"), ("damaged", "DAMAGED"), ("unclear", "uncertain"),
                           ("unchecked", "unchecked"), ("changed", "CHANGED during the audit"), ("problems", "unresolved")):
            if b[key]:
                parts.append(f"{b[key]} {label}")
        parts.append(f"{plural(b['citations'], 'library reference')} to {plural(b['cited_files'], 'file')}")
        hit = b["affected_by"]
        if hit["integrity"] or hit["uncertain"] or hit["unchecked"]:
            parts.append(f"affected by {plural(hit['integrity'], 'confirmed problem')} and "
                         f"{plural(hit['uncertain'] + hit['unchecked'], 'open question')}")
        out.append(f"  {b['name']} ({b['kind'] or 'no kind'}): " + ", ".join(parts))
    if not data["brains"]:
        out.append("  (none)")
    out += render_attention(data, limit)
    if data["affected_items"]:
        out += ["", f"Affected items ({len(data['affected_items'])}): each item's data, confirmed problems "
                    "and open questions"]
        lines = []
        for dossier in data["affected_items"][:limit or None]:
            lines += render_dossier(dossier)
        out += lines
        if limit and len(data["affected_items"]) > limit:
            out.append(f"  ... {len(data['affected_items']) - limit} more items (see --json)")

    def finding_lines(rows, show_refs=True):
        lines = []
        for f in rows:
            scope = f"[{f['brain']}] " if f.get("brain") else f"[{f['publisher']}] " if f.get("publisher") else ""
            subject = f.get("item") or f.get("path") or ""
            lines.append(f"  {f['id']} {scope}{f['code']}: {subject + ': ' if subject else ''}{f['message']}")
            if f.get("path") and f.get("item"):
                lines.append(f"      file:      {f['path']}")
            if f.get("changed_during_audit"):
                would = f" (as read it would be {f['severity_as_read']})" if f.get("severity_as_read") else ""
                lines.append(f"      changed:   {', '.join(f['changed_during_audit'])}{would}")
            if not (verbose or show_refs):
                continue
            refs = f.get("refs") or []
            if refs:
                shown = refs if verbose else refs[:3]
                lines.append(f"      from:      {', '.join(shown)}{f' (+{len(refs) - len(shown)} more)' if len(refs) > len(shown) else ''}")
            if not f.get("brain"):
                lines += affects_lines(f, verbose)
        return lines

    by = lambda severity: [f for f in data["findings"] if f["severity"] == severity]
    if by("integrity"):
        out += ["", f"Confirmed problems ({len(by('integrity'))})"] + finding_lines(by("integrity"))
    questions = len(by("uncertain")) + len(data["unchecked"])
    if questions:
        out += ["", f"Uncertain: needs review ({questions}); the audit cannot decide these, so nothing here is "
                    "counted as a confirmed problem"]
        def unchecked_lines(rows):
            lines = []
            for u in rows:
                scope = f"[{u['brain']}] " if u.get("brain") else f"[{u['publisher']}] " if u.get("publisher") else ""
                lines.append(f"    {u['id']} {scope}{u['path']}: {u['reason']}: {u['detail']}")
                lines.append(f"        skipped:   {u['skipped']}")
                items = u.get("affects", {}).get("items", [])
                if items:
                    lines.append(f"        items:     {', '.join(items[:5])}"
                                 f"{f' (+{len(items) - 5} more)' if len(items) > 5 else ''}")
                lines += affects_lines({**u, "affects": {**u.get("affects", {}), "items": []}}, verbose, "        ")
            return lines

        moved = [f for f in by("uncertain") if f.get("changed_during_audit")]
        moved_paths = [u for u in data["unchecked"] if u["reason"] in ("changed", "vanished")]
        if moved or moved_paths:
            out += [f"  Changed during the audit ({len(moved_paths) + len(moved)}): what changed, and the conclusions "
                    "that rest on it; run the audit again for a settled answer"]
            out += unchecked_lines(moved_paths)
            out += ["  " + line for line in finding_lines(moved)]
        undecidable = [f for f in by("uncertain") if not f.get("changed_during_audit")]
        if undecidable:
            out += [f"  Undecidable evidence ({len(undecidable)})"]
            out += ["  " + line for line in finding_lines(undecidable)]
        others = [u for u in data["unchecked"] if u["reason"] not in ("changed", "vanished")]
        if others:
            out += [f"  Could not check ({len(others)})"] + unchecked_lines(others)
    if by("warning"):
        out += ["", f"Warnings ({len(by('warning'))})"] + finding_lines(by("warning"))
    if by("pending"):
        out += ["", f"Not captured yet (pending work) ({len(by('pending'))})"]
        out += capped(finding_lines(by("pending"), show_refs=False))
    s = data["summary"]
    moved = s["changed_during_audit"] + sum(bool(f.get("changed_during_audit")) for f in by("uncertain"))
    undecidable = sum(not f.get("changed_during_audit") for f in by("uncertain"))
    breakdown = ([f"{moved} changed during the audit"] * bool(moved)
                 + [f"{undecidable} undecidable", f"{s['unchecked'] - s['changed_during_audit']} could not be checked"])
    out += ["", f"Result: {s['status']}: {plural(s['confirmed_problems'], 'confirmed problem')}, "
                f"{plural(s['open_questions'], 'open question')} ({', '.join(breakdown)}), "
                f"{plural(s['warning'], 'warning')}, {plural(s['pending'], 'pending item')}"
                + ("; run the audit again for a settled answer" if moved else "")]
    return "\n".join(printable(line) for line in out) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    brainlib.add_workspace_arg(ap)
    ap.add_argument("--publisher", action="append", default=[], help="only report this publisher (repeatable)")
    ap.add_argument("--brain", action="append", default=[], help="only report this brain folder name (repeatable)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    ap.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    ap.add_argument("--verbose", action="store_true", help="list uncaptured catalogue items and every reference")
    ap.add_argument("--limit", type=int, default=20, help="max pending lines in the text report (0 = all)")
    args = ap.parse_args(argv)
    try:
        workspace = brainlib.workspace_dir(args.workspace)
    except SystemExit as exc:
        print(exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"cannot read workspace: {one_line(exc)}", file=sys.stderr)
        return 2
    audit = Audit(workspace)
    unknown_pub = [p for p in args.publisher if audit.probe(audit.library / p)[0] != "dir"]
    unknown_brain = [b for b in args.brain if audit.probe(workspace / b / "brain.md")[0] != "file"]
    if unknown_pub or unknown_brain:
        print("unknown " + "; ".join(filter(None, [unknown_pub and f"publisher(s): {', '.join(unknown_pub)}",
                                                  unknown_brain and f"brain(s): {', '.join(unknown_brain)}"])),
              file=sys.stderr)
        return 2
    audit.run()
    data = report(audit, set(args.publisher), set(args.brain))
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    else:
        print(render_text(data, args.limit, args.verbose), end="")
    summary = data["summary"]
    if summary["integrity"] or (args.strict and summary["warning"]):
        return 1
    return 2 if summary["open_questions"] else 0


if __name__ == "__main__":
    sys.exit(main())
