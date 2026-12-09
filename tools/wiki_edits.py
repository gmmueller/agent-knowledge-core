"""Detect human wiki edits and record verified agent writes.

Use `begin` before dispatching workers and `write` to publish and register their drafts.
`record` (also called by build_wiki_index.py) closes the pass and leaves undeclared changes protected.
Drafting a page: run `version <page>` before reading it, keep the printed version with the draft, and pass
it as `--base` to `write` or, for a protected page, to `propose`. A proposal records that version
(`Drafted-from`) and the page version when it was filed (`Filed-against`).
The owner inspects proposals with `review`, then runs `reject` or the `approve` command it prints. That command
names the page version and proposal version that were reviewed; approval is refused if either changed, if the
page changed since the draft started, or while an agent pass is open.
To decide several proposals together, `plan` saves a review plan (every diff, target page and blocker) and
`approve-plan` publishes exactly that plan after checking every page and proposal again.
Approval saves a journal (ingest/approval-in-progress.json) before publishing. If it is interrupted by a crash or
disk error, `review` and `status` show what was published and `recover` finishes it without writing any page.
"""
import argparse
import contextlib
import dataclasses
import datetime as dt
import difflib
import json
import os
import pathlib
import re
import shlex
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import brainlib
import content_hashes as hashes

NAVIGATION_PAGES = {"index.md", "sources-index.md", "hot.md", "log.md"}
NO_EXPECTATION = object()


def manifest(brain):
    return brain / "wiki" / ".agent-baseline.json"


def snapshot(brain):
    return {p.relative_to(brain / "wiki").as_posix(): hashes.file_hashes(p) for p in brainlib.wiki_pages(brain)}


def status(brain, *, current=None):
    if current is None:
        current = snapshot(brain)
    return hashes.differences(hashes.load(manifest(brain)) or {}, current)


def pass_file(brain):
    return brain / "wiki" / ".agent-pass.json"


def begin(brain):
    """Start an agent pass and remember the current contents of already protected pages."""
    path = manifest(brain)
    with hashes.locked(path):
        baseline = hashes.load(path)
        if baseline is None:
            raise ValueError("baseline missing: use record --init first")
        if pass_file(brain).exists():
            raise ValueError("an agent pass is already open. Finish it before starting another.")
        current = snapshot(brain)
        protected = sorted(hashes.differences(baseline, current))
        hashes.save(pass_file(brain), {"started": dt.datetime.now().isoformat(timespec="seconds"), "protected": protected,
                                       "at_begin": {page: current[page].digest if page in current else None
                                                    for page in protected}})
    return protected


def changed_during_pass(brain, *, current=None):
    """Protected pages with a changed or missing snapshot."""
    open_pass = hashes.load(pass_file(brain))
    if not open_pass:
        return []
    at_begin = open_pass.get("at_begin", {})
    if current is None:
        current = snapshot(brain)
    return sorted(page for page in open_pass.get("protected", [])
                  if page not in at_begin or not hashes.matches(current.get(page), at_begin[page]))


def unrecordable(before, current, open_pass, written=None):
    """Differences without matching agent output, or protected at the start of the pass."""
    protected = set(open_pass.get("protected") or [])
    expected = {**open_pass.get("written", {}), **(written or {})}
    changed = hashes.differences(before, current).keys()
    return ((changed - expected.keys()) | (changed & protected)
            | {name for name, digest in expected.items() if not hashes.matches(current.get(name), digest)})


def protected_pages(brain, *, current=None):
    """Pages agents must not write, including differences without matching agent output."""
    before = hashes.load(manifest(brain))
    if before is None:
        return set()
    if current is None:
        current = snapshot(brain)
    open_pass = hashes.load(pass_file(brain)) or {}
    return set(open_pass.get("protected") or []) | unrecordable(before, current, open_pass)


def register_writes(brain, written, *, require_pass=False):
    """Register intended content only if the live page still matches it."""
    if not written:
        return
    with hashes.locked(manifest(brain)):
        path = pass_file(brain)
        open_pass = hashes.load(path)
        if open_pass is None:
            if require_pass:
                raise ValueError("no agent pass is open")
            return
        protected = sorted(written.keys() & set(open_pass.get("protected") or []))
        if protected:
            raise ValueError(f"cannot mark a page protected at the start of the pass: wiki/{protected[0]}")
        for name, expected in written.items():
            if not hashes.matches(page_hash(brain / "wiki" / name), expected):
                raise ValueError(f"wiki/{name} differs from the intended output")
        open_pass.setdefault("written", {}).update(written)
        hashes.save(path, open_pass)


def page_hash(path):
    try:
        return hashes.file_hashes(path)
    except FileNotFoundError:
        return None


def retry_sharing_violation(operation):
    for attempt in range(5):
        try:
            return operation()
        except OSError as exc:
            # Windows can report a busy replacement target as access denied (5) or sharing violation (32).
            if getattr(exc, "winerror", None) not in {5, 32} or attempt == 4:
                raise
            time.sleep(0.05 * (attempt + 1))


def write_page(brain, page, text, *, expected=NO_EXPECTATION, require_pass=True):
    """Replace a wiki page and register its digest while holding the pass lock."""
    name = page_name(brain, page)
    path = brain / "wiki" / name
    digest = hashes.digest_bytes(text.encode("utf-8"))
    state = pass_file(brain)
    with hashes.locked(manifest(brain)):
        before = hashes.load(manifest(brain))
        open_pass = hashes.load(state)
        if require_pass and open_pass is None:
            raise ValueError("no agent pass is open")
        if open_pass is not None and before is None:
            raise ValueError("baseline missing for the open agent pass")
        active = open_pass or {}
        written = active.get("written", {})
        at_begin = active.get("at_begin", {})
        last = written.get(name, at_begin.get(name, (before or {}).get(name)))

        def publish():
            current = page_hash(path)
            if (name in active.get("protected", []) or
                    (before is not None and not hashes.matches(current, last))):
                raise ValueError(f"Refused write to wiki/{name}: protected by an owner edit. "
                                 "Keep the draft and use `wiki_edits.py propose <page> --from <draft> "
                                 "--base <version the draft started from>`.")
            if expected is not NO_EXPECTATION and not hashes.matches(current, expected):
                raise ValueError(f"Refused write to wiki/{name}: the page changed since the version this write "
                                 "started from. Capture `wiki_edits.py version <page>`, re-read the page and redraft.")
            temporary.replace(path)

        with brainlib.staged_text(path, text) as temporary:
            retry_sharing_violation(publish)
        if open_pass is not None:
            open_pass.setdefault("written", {})[name] = digest
            retry_sharing_violation(lambda: hashes.save(state, open_pass))
    return digest


def ensure_protected_unchanged(brain, *, current=None):
    touched = changed_during_pass(brain, current=current)
    if touched:
        pages = "\n".join(f"  wiki/{page}" for page in touched)
        raise ValueError(f"Agent pass remains open. Protected pages changed or lack a pass snapshot:\n{pages}\n"
                         "For agent changes, save the new version with `wiki_edits.py propose <page> --from <file> "
                         "--base <version the draft started from>` and restore the pre-pass page.\n"
                         "For owner changes, run `wiki_edits.py accept <page>` with each affected page named.\n"
                         "Then retry the index rebuild or `wiki_edits.py record`.")


def check_written_pages(brain, names):
    import check_wiki

    findings = []
    for name in sorted(names - NAVIGATION_PAGES):
        check_wiki.check_page(brain, brain / "wiki" / name, findings)
    errors = []
    for finding in findings:
        if finding.startswith(check_wiki.WARNING):
            print(finding)
        else:
            errors.append(finding)
    if errors:
        raise ValueError("Agent pass remains open. Wiki checks failed:\n" + "\n".join(errors))


def record(brain, *, init=False, written=None):
    """Close the pass and update the baseline for exact, declared agent writes."""
    path = manifest(brain)
    with hashes.locked(path):
        before = hashes.load(path)
        current = snapshot(brain)
        open_pass = hashes.load(pass_file(brain))
        if open_pass is not None:
            if before is None:
                raise ValueError("baseline missing for the open agent pass")
            ensure_protected_unchanged(brain, current=current)
            if init:
                raise ValueError("finish the open agent pass before running record --init")
        if before is None and not init:
            print("wiki baseline missing: run wiki_edits.py --brain <brain> record --init")
            return 0
        # The pass state can include more recent writes or owner acknowledgements.
        active = open_pass or {}
        registered = active.get("written", {}) if open_pass is not None else (written or {})
        protected = set(active.get("protected", []))
        blocked = set() if init else unrecordable(before, current, active, registered)
        if open_pass is not None:
            check_written_pages(brain, (registered.keys() & current.keys()) - blocked)
        result = dict(before or {})
        for name in (result.keys() | current.keys()) - blocked:
            if name in current:
                result[name] = current[name].digest
            else:
                result.pop(name, None)
        for name in (blocked & registered.keys()) - protected:
            # An owner can restore the old baseline after a valid agent write.
            if hashes.matches(current.get(name), before.get(name)):
                if registered[name] is None:
                    result.pop(name, None)
                else:
                    result[name] = registered[name]
        hashes.save(path, result)
        if open_pass is not None:
            pass_file(brain).unlink(missing_ok=True)
    print(f"wiki baseline recorded; left {len(blocked)} human-edited pages alone")
    for name in sorted(blocked):
        print(f"left unrecorded: wiki/{name}")
    if blocked:
        print("Review unrecorded changes with `wiki_edits.py status` and use `wiki_edits.py accept <page>` to acknowledge them.")
    return len(blocked)


def shell_word(value):
    value = str(value)
    return subprocess.list2cmdline([value]) if os.name == "nt" else shlex.quote(value)


def command(brain, *args):
    """A command line the owner can paste from any directory: this interpreter, this tool and this brain.

    Paths after the subcommand stay relative to the brain; the tool resolves them there.
    """
    words = [sys.executable, "-X", "utf8", "-I", pathlib.Path(__file__).resolve(), "--brain", brain.resolve(), *args]
    line = " ".join(shell_word(word) for word in words)
    if os.name == "nt" and line.startswith('"'):
        line = "& " + line  # PowerShell runs a quoted program path only with the call operator
    return line


def page_name(brain, value):
    path = pathlib.Path(value)
    if not path.is_absolute():
        path = brain / path if path.parts and path.parts[0] == "wiki" else brain / "wiki" / path
    if not path.suffix:
        path = path.with_suffix(".md")
    root = (brain / "wiki").resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(root) or resolved.suffix != ".md" or any(
            part.startswith(".") or part in ("notes", "library") for part in resolved.relative_to(root).parts):
        raise ValueError("page must be a Markdown file inside wiki/")
    return resolved.relative_to(root).as_posix()


def accept(brain, names=None):
    path = manifest(brain)
    with hashes.locked(path):
        before = hashes.load(path)
        if before is None:
            raise ValueError("baseline missing: use record --init first")
        open_pass = hashes.load(pass_file(brain))
        if open_pass is not None and names is None:
            raise ValueError("name each page to accept while an agent pass is open")
        current = snapshot(brain)
        selected = set(hashes.differences(before, current)) if names is None else {page_name(brain, n) for n in names}
        for name in selected:
            if name in current:
                before[name] = current[name].digest
            else:
                before.pop(name, None)
        hashes.save(path, before)
        if open_pass is not None:
            at_begin = open_pass.setdefault("at_begin", {})
            for name in selected & set(open_pass.get("protected", [])):
                at_begin[name] = current[name].digest if name in current else None
            for name in selected:
                open_pass.get("written", {}).pop(name, None)
            hashes.save(pass_file(brain), open_pass)
    return len(selected)


PROPOSAL_TITLE = "# Proposed wiki change"
UNKNOWN_BASE = object()  # the proposal does not say which page version its draft started from
HEADER_FIELD = re.compile(r"^(Date|Page|Drafted-from|Filed-against|Base|Why): ?(.*)$")
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


def proposals_root(brain):
    return brain / "ingest" / "proposals"


def closed_root(brain):
    return brain / "ingest" / "proposals-closed"


def proposals(brain):
    return sorted(proposals_root(brain).rglob("*.md"))


def current_version(brain, page):
    """Full version of a wiki page for `--base`: its digest, or None when the page does not exist."""
    current = page_hash(brain / "wiki" / page_name(brain, page))
    return None if current is None else current.digest


def parse_version(value):
    """Read a `--base` value: the full digest printed by `version`, or `none` for a page that did not exist."""
    value = value.strip().lower()
    if value == "none":
        return None
    if not HEX_DIGEST.fullmatch(value):
        raise ValueError("--base must be the full version printed by `wiki_edits.py version <page>`, or none")
    return value


def format_version(version):
    return "unknown" if version is UNKNOWN_BASE else "none" if version is None else version


def proposal_text(name, content, *, base, why, filed=UNKNOWN_BASE, title=PROPOSAL_TITLE, date=None):
    """Header plus content.

    `base` is the page version the draft started from: a digest, None for a new page, or UNKNOWN_BASE.
    `filed` is the page version when the proposal was written.
    """
    why = " ".join(str(why).split())  # the header is one field per line
    return (f"{title}\n\nDate: {date or dt.date.today().isoformat()}\nPage: wiki/{name}\n"
            f"Drafted-from: {format_version(base)}\nFiled-against: {format_version(filed)}\n"
            f"Why: {why}\n\n---\n\n" + content)


def propose(brain, page, source, why="Agent proposes an update; human review required.", *, base=UNKNOWN_BASE):
    """File a proposal. Pass `base` (from `version`, captured before reading the page) to make it approvable
    without a reviewed page version; a proposal whose page changed since `base` is filed as stale."""
    name = page_name(brain, page)
    root = proposals_root(brain)
    out = root / "wiki" / name
    slug = re.sub(r"[^a-z0-9-]+", "-", pathlib.Path(name).stem.lower()).strip("-") or "page"
    legacy = root / f"{slug}.md"
    if legacy.is_file() and f"Page: wiki/{name}" in legacy.read_text(encoding="utf-8").splitlines()[:5]:
        raise FileExistsError(f"proposal already exists; review it first: {legacy}")
    content = source.read_text(encoding="utf-8")
    current = page_hash(brain / "wiki" / name)
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("x", encoding="utf-8", newline="\n") as proposal:
        proposal.write(proposal_text(name, content, base=base, why=why,
                                     filed=current.digest if current else None))
    return out


@dataclasses.dataclass
class Proposal:
    path: pathlib.Path
    page: str
    content: str
    base: object  # version the draft started from: digest, None (no page) or UNKNOWN_BASE
    filed: object = UNKNOWN_BASE  # version when the proposal was filed
    date: str = ""
    why: str = ""
    version: str = ""  # digest of the proposal file as parsed (header and content)
    text: str = ""  # the proposal file as parsed, with LF line endings


def header_version(label, field, value):
    if value is None or value == "unknown":
        return UNKNOWN_BASE
    try:
        return parse_version(value)
    except ValueError:
        raise ValueError(f"{label}: unreadable '{field}:' line") from None


def read_proposal(brain, path):
    """Parse a proposal file; raise ValueError if it has no valid page or no content separator.

    Older proposals have no version fields, or a `Base:` line recorded when the proposal was filed. Neither says
    which version the draft started from, so both have an unknown base.
    """
    label = display(brain, path)
    data = path.read_bytes()  # parse and version the same bytes
    text = data.decode("utf-8").replace("\r\n", "\n")
    lines = text.split("\n")
    fields = {}
    for index, line in enumerate(lines):
        if line == "---":
            break
        match = HEADER_FIELD.match(line)
        if match:
            fields.setdefault(match[1], match[2].strip())
    else:
        raise ValueError(f"{label}: no '---' line separating the header from the proposed page")
    body = lines[index + 1:]
    if body and body[0] == "":
        body = body[1:]
    page = fields.get("Page", "")
    if not page.startswith("wiki/"):
        raise ValueError(f"{label}: header has no 'Page: wiki/<page>' line")
    try:
        name = page_name(brain, page)
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}") from None
    base = header_version(label, "Drafted-from", fields.get("Drafted-from"))
    filed_field = "Filed-against" if "Filed-against" in fields else "Base"
    filed = header_version(label, filed_field, fields.get(filed_field))
    return Proposal(path, name, "\n".join(body), base, filed, fields.get("Date", ""), fields.get("Why", ""),
                    hashes.digest_bytes(data), text)


def display(brain, path):
    try:
        return path.relative_to(brain).as_posix()
    except ValueError:
        return str(path)


def find_proposal(brain, value):
    """Resolve an open proposal from its path (as listed by `proposals`) or from its wiki page."""
    root = proposals_root(brain).resolve()
    given = pathlib.Path(value)
    for candidate in ([given] if given.is_absolute() else [pathlib.Path.cwd() / given, brain / given]):
        candidate = candidate.resolve()
        if candidate.is_file() and candidate.is_relative_to(root):
            if candidate.suffix != ".md":
                raise ValueError(f"not a proposal: {value}")
            return candidate
    if given.parts[:2] == ("ingest", "proposals"):
        raise ValueError(f"no open proposal at {value}")
    name = page_name(brain, value)
    if (root / "wiki" / name).is_file():
        return root / "wiki" / name
    matches = []
    for path in proposals(brain):
        try:
            if read_proposal(brain, path).page == name:
                matches.append(path)
        except ValueError:
            continue
    if len(matches) > 1:
        raise ValueError(f"several open proposals for wiki/{name}; name one:\n" +
                         "\n".join(f"  {display(brain, p)}" for p in matches))
    if not matches:
        raise ValueError(f"no open proposal for wiki/{name}")
    return matches[0]


def page_version(current):
    """Short page version shown by `review` and accepted by `approve --page-version`."""
    return "none" if current is None else current.digest[:12]


def proposal_version(path):
    """Short version of a proposal file (header and content), accepted by `approve --proposal-version`."""
    return page_version(page_hash(path))


def short_version(version):
    return version[:12] if isinstance(version, str) else format_version(version)


def digest_matches(digest, given):
    given = given.strip().lower()
    return len(given) >= 12 and digest.startswith(given)


def version_matches(current, given):
    if current is None:
        return given.strip().lower() == "none"
    return digest_matches(current.digest, given)


def proposal_state(brain, proposal, current=NO_EXPECTATION):
    """Return (state, detail).

    identical: the page already has the proposed content.
    ready: the page still matches the version the draft started from.
    stale: the page changed since the draft started, or since filing when the draft's base is unknown.
    unverified: the draft's base is unknown and the page has not changed since filing (if that is known).
    """
    if current is NO_EXPECTATION:
        current = page_hash(brain / "wiki" / proposal.page)
    if hashes.matches(current, hashes.digest_bytes(proposal.content.encode("utf-8"))):
        return "identical", "the page already has the proposed content"
    if proposal.base is not UNKNOWN_BASE:
        if hashes.matches(current, proposal.base):
            return "ready", "the page is unchanged since the draft was started"
        if proposal.filed is not UNKNOWN_BASE and proposal.filed != proposal.base:
            return "stale", "the page changed while the proposal was being drafted"
        return "stale", "the page changed after the draft was started"
    if proposal.filed is not UNKNOWN_BASE and not hashes.matches(current, proposal.filed):
        return "stale", "the page changed after the proposal was filed"
    return "unverified", "the proposal does not record which page version its draft started from"


STATE_NOTES = {
    "ready": "`approve` will apply it",
    "stale": "`approve` is refused because it would overwrite newer changes. "
             "Reject it and re-draft against the current page",
    "unverified": "approve only after reviewing this diff against the current page",
    "identical": "`approve` closes it without writing",
}


def unified_diff(before, after, before_label, after_label):
    lines = []
    for line in difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                     before_label, after_label):
        lines.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(lines)


def review(brain, proposal_path):
    """Return (state, report): the proposal header, its state and a diff of the current page against it."""
    try:
        proposal = read_proposal(brain, proposal_path)
    except ValueError as exc:
        return "invalid", f"Proposal: {display(brain, proposal_path)}\nState: invalid ({exc})\n"
    path = brain / "wiki" / proposal.page
    current = page_hash(path)
    state, detail = proposal_state(brain, proposal, current)
    version = page_version(current)
    reviewed = proposal.version[:12]
    before = path.read_text(encoding="utf-8").replace("\r\n", "\n") if current is not None else ""
    report = [f"Proposal: {display(brain, proposal_path)}", f"Page: wiki/{proposal.page}"
              + ("" if current is not None else " (does not exist yet)"),
              f"Date: {proposal.date or 'unknown'}", f"Why: {proposal.why or 'not given'}",
              f"Drafted from: {short_version(proposal.base)}; filed against: {short_version(proposal.filed)}; "
              f"page now: {version}; proposal version: {reviewed}",
              f"State: {state}: {detail}; {STATE_NOTES[state]}"]
    if state != "stale":
        report.append("Approve what you reviewed: " + command(brain, "approve", display(brain, proposal_path),
                                                               "--page-version", version,
                                                               "--proposal-version", reviewed))
    diff = unified_diff(before, proposal.content,
                        f"wiki/{proposal.page} ({'current' if current is not None else 'new page'})",
                        f"{display(brain, proposal_path)} (proposed)")
    return state, "\n".join(report) + "\n\n" + (diff or "No differences.\n")


# --- Durable writes --------------------------------------------------------------------------------------------

def checkpoint(step, index=0):
    """No-op hook between the durable steps of an approval; tests use it to simulate a killed process.

    Steps: journal and staged (once per approval); published, marked, recorded and archived (per proposal,
    numbered from 0 in approval order).
    """


def fsync_directory(folder):
    """Persist a rename on POSIX; Windows and some file systems do not support syncing a directory."""
    if os.name == "nt":
        return
    try:
        descriptor = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def write_synced(path, text):
    """Write a new temporary file and flush it to disk."""
    with open(path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


@contextlib.contextmanager
def durable_stage(path, text):
    """Yield a synced sibling temporary file holding `text`; the caller replaces `path` with it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(descriptor)
    temporary = pathlib.Path(name)
    try:
        write_synced(temporary, text)
        brainlib.match_permissions(temporary, path)
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def durable_write(path, text):
    """Replace `path` atomically: readers see the old file or the complete new one, even after a crash."""
    with durable_stage(path, text) as temporary:
        retry_sharing_violation(lambda: temporary.replace(path))
    fsync_directory(path.parent)


def remove_stale_temporaries(path):
    """Delete temporaries a killed writer left beside `path`. Call only while holding the edit lock."""
    for leftover in path.parent.glob(f".{path.name}.*.tmp"):
        leftover.unlink(missing_ok=True)


# --- Closing proposals ---------------------------------------------------------------------------------------

def record_text(decision, decided, text, *, reason=None, notes=()):
    lines = [f"Decision: {decision}", f"Decided: {decided}"]
    if reason:
        lines.append(f"Reason: {' '.join(reason.split())}")
    return "\n".join([*lines, *notes]) + "\n\n" + text


def reserve_record(brain, proposal_path, decision, now):
    """Pick an unused record path. Callers hold the edit lock, and an approval keeps it in its journal."""
    relative = proposal_path.resolve().relative_to(proposals_root(brain).resolve())
    folder = closed_root(brain) / relative.parent
    stamp = now.strftime("%Y%m%d-%H%M%S")
    for attempt in range(1, 100):
        target = folder / f"{relative.stem}.{stamp}{'' if attempt == 1 else f'-{attempt}'}.{decision}.md"
        if not target.exists():
            return target
    raise FileExistsError(f"could not name the closed proposal record in {folder}")


def remove_proposal(brain, path, version):
    """Remove a decided proposal unless it changed since the decision. Returns whether it left the queue."""
    root = proposals_root(brain).resolve()
    path = path.resolve()
    if not path.exists():
        return True
    if not hashes.matches(page_hash(path), version):
        return False
    path.unlink()
    fsync_directory(path.parent)
    for parent in path.parents:  # drop folders the proposal layout left empty
        if parent == root or not parent.is_relative_to(root):
            break
        try:
            parent.rmdir()
        except OSError:
            break
    return True


def close_proposal(brain, path, decision, reason=None):
    """Record a decision on a proposal as it is now, then remove it from the open queue.

    The record is complete on disk before the proposal is removed. Returns (record path, closed).
    """
    data = path.read_bytes()
    now = dt.datetime.now()
    target = reserve_record(brain, path, decision, now)
    durable_write(target, record_text(decision, now.isoformat(timespec="seconds"),
                                      data.decode("utf-8").replace("\r\n", "\n"), reason=reason))
    return target, remove_proposal(brain, path, hashes.digest_bytes(data))


# --- Approval journal ----------------------------------------------------------------------------------------

ENTRY_FIELDS = {"proposal", "proposal_version", "page", "page_before", "page_after", "record", "published", "text"}


def journal_path(brain):
    """Write-ahead record of an approval in progress. It holds the approved text until the approval finishes."""
    return brain / "ingest" / "approval-in-progress.json"


def write_journal(brain, journal):
    durable_write(journal_path(brain), json.dumps(journal, indent=2, ensure_ascii=False) + "\n")


def remove_journal(brain):
    journal_path(brain).unlink(missing_ok=True)
    fsync_directory(journal_path(brain).parent)


def new_journal(now, *, plan=None, plan_version=None):
    return {"version": 2, "started": now.isoformat(timespec="seconds"), "plan": plan, "plan_version": plan_version,
            "entries": []}


def load_journal(brain):
    path = journal_path(brain)
    if not path.exists():
        return None
    problem = f"{display(brain, path)} is unreadable. It holds the approved text"
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(journal, dict) and journal.get("version") == 1:  # a single approval, before plans existed
            journal = {"version": 2, "started": journal["started"], "plan": None, "plan_version": None,
                       "entries": [{field: journal[field] for field in ENTRY_FIELDS}]}
        if (not isinstance(journal, dict) or journal.get("version") != 2 or not isinstance(journal.get("started"), str)
                or not isinstance(journal.get("entries"), list) or not journal["entries"]):
            raise ValueError("missing fields")
        pages = set()
        for entry in journal["entries"]:
            if not isinstance(entry, dict) or not ENTRY_FIELDS <= entry.keys():
                raise ValueError("missing entry fields")
            if page_name(brain, "wiki/" + entry["page"]) != entry["page"] or entry["page"] in pages:
                raise ValueError("bad page")
            pages.add(entry["page"])
            if not (brain / entry["proposal"]).resolve().is_relative_to(proposals_root(brain).resolve()):
                raise ValueError("bad proposal path")
            if not (brain / entry["record"]).resolve().is_relative_to(closed_root(brain).resolve()):
                raise ValueError("bad record path")
    except (ValueError, TypeError, AttributeError, KeyError):
        raise ValueError(f"{problem}; compare it with wiki/, save the decision by hand, then delete it.") from None
    return journal


def entry_outcome(brain, entry):
    """What an interrupted approval did to one page, without changing anything.

    published: the page has the approved text. published-changed: the approval published it and the page
    changed since. not-published: the page still has the version from before the approval. unconfirmed: the
    page changed before the approval recorded that it had published.
    """
    current = page_hash(brain / "wiki" / entry["page"])
    if hashes.matches(current, entry["page_after"]):
        return "published", current
    if entry["published"]:
        return "published-changed", current
    if hashes.matches(current, entry["page_before"]):
        return "not-published", current
    return "unconfirmed", current


def describe_entry(brain, entry):
    outcome, current = entry_outcome(brain, entry)
    page, after, now = f"wiki/{entry['page']}", entry["page_after"][:12], page_version(current)
    return outcome, {
        "published": f"Published: yes. {page} has the approved text (version {after}).",
        "published-changed": f"Published: yes, as version {after}. {page} changed since (now {now}); "
                             "the newer version is kept.",
        "not-published": f"Published: no. {page} still has the version from before the approval ({now}). "
                         "The proposal stays open.",
        "unconfirmed": f"Published: unconfirmed. {page} changed (now {now}) before the approval recorded its "
                       "publication. The newer version is kept and the proposal stays open.",
    }[outcome]


def describe_interrupted(brain, journal):
    """Return (outcomes, lines) describing an interrupted approval."""
    entries = journal["entries"]
    described = [describe_entry(brain, entry) for entry in entries]
    if journal["plan"] is None and len(entries) == 1:
        entry = entries[0]
        lines = [f"Interrupted approval (started {journal['started']}): {entry['proposal']} for wiki/{entry['page']}",
                 f"  {described[0][1]}"]
    else:
        source = f" from plan {journal['plan']}" if journal["plan"] else ""
        lines = [f"Interrupted approval of {len(entries)} proposals{source} (started {journal['started']}):"]
        lines += [f"  {n}. {entry['proposal']} for wiki/{entry['page']}: {text}"
                  for n, (entry, (_, text)) in enumerate(zip(entries, described), 1)]
    lines.append("  Finish it: " + command(brain, "recover"))
    return [outcome for outcome, _ in described], lines


def refuse_if_interrupted(brain):
    journal = load_journal(brain)
    if journal is not None:
        entries = journal["entries"]
        what = entries[0]["proposal"] if len(entries) == 1 else f"{len(entries)} proposals"
        raise ValueError(f"An approval of {what} was interrupted. See what was published with: "
                         f"{command(brain, 'review')}\nThen finish it before deciding other proposals: "
                         f"{command(brain, 'recover')}")


def finish_entries(brain, journal, indices, notes=None):
    """Record the approved text of published entries and close their proposals. Never writes the wiki.

    Each step can be repeated, so a crash at any point is finished by running it again.
    Returns {index: (record path, whether the proposal left the open queue)}.
    """
    results = {}
    for index in indices:
        entry = journal["entries"][index]
        if not entry["published"]:
            entry["published"] = True
            write_journal(brain, journal)
        record = brain / entry["record"]
        remove_stale_temporaries(record)
        plan = [f"Plan: {journal['plan']} (version {journal['plan_version'][:12]})"] if journal["plan"] else []
        durable_write(record, record_text("approved", journal["started"], entry["text"], notes=[
            f"Page: wiki/{entry['page']} version {entry['page_after'][:12]}", *plan, *(notes or {}).get(index, ())]))
        checkpoint("recorded", index)
        closed = remove_proposal(brain, brain / entry["proposal"], entry["proposal_version"])
        checkpoint("archived", index)
        results[index] = (record, closed)
    return results


@dataclasses.dataclass
class Recovery:
    outcome: str  # published, published-changed, not-published or unconfirmed
    page: str
    record: object = None  # decision record path, if one was written
    closed: bool = False  # whether the proposal left the open queue


def settle(brain, journal, note):
    """Finish the published entries of an interrupted or stopped approval and keep the others open.

    Never writes the wiki. Returns a Recovery for each entry. Caller holds the edit lock.
    """
    entries = journal["entries"]
    outcomes = [entry_outcome(brain, entry)[0] for entry in entries]
    remove_stale_temporaries(journal_path(brain))
    for entry in entries:
        remove_stale_temporaries(brain / "wiki" / entry["page"])
        remove_stale_temporaries(brain / entry["proposal"])
    published = [i for i, outcome in enumerate(outcomes) if outcome in ("published", "published-changed")]
    notes = {i: [note] + ([f"Note: wiki/{entries[i]['page']} changed after it was published; the newer version "
                           "was kept."] if outcomes[i] == "published-changed" else []) for i in published}
    finished = finish_entries(brain, journal, published, notes)
    results = []
    for index, (entry, outcome) in enumerate(zip(entries, outcomes)):
        if index in finished:
            results.append(Recovery(outcome, entry["page"], *finished[index]))
            continue
        proposal = brain / entry["proposal"]
        if not proposal.exists():  # never lose the proposal: the journal holds its text
            durable_write(proposal, entry["text"])
        record = None
        if outcome == "unconfirmed":
            record = (brain / entry["record"]).with_name(
                entry["record"].rsplit("/", 1)[-1].removesuffix(".approved.md") + ".interrupted.md")
            durable_write(record, record_text(
                "approval interrupted", journal["started"], entry["text"],
                notes=[note, f"Note: wiki/{entry['page']} changed before the approval recorded that it had "
                       "published. The page was left as it is and the proposal stays open."]))
        results.append(Recovery(outcome, entry["page"], record))
    remove_journal(brain)
    return results


def recover(brain):
    """Finish an interrupted approval without writing any wiki page.

    Returns None if no approval was interrupted, else (description lines, a Recovery for each proposal).
    """
    with hashes.locked(manifest(brain)):
        journal = load_journal(brain)
        if journal is None:
            return None
        lines = describe_interrupted(brain, journal)[1]
        return lines, settle(brain, journal, f"Recovered: {dt.datetime.now().isoformat(timespec='seconds')}")


# --- Publishing approved proposals ---------------------------------------------------------------------------

def prepare_entry(brain, proposal_path, proposal, current, state, now, reserved):
    record = reserve_record(brain, proposal_path, "approved", now)
    while record in reserved:  # two proposals in one batch never share a record name
        record = record.with_name(record.name.removesuffix(".approved.md") + "-b.approved.md")
    reserved.add(record)
    return {"proposal": proposal_path.resolve().relative_to(brain.resolve()).as_posix(),
            "proposal_version": proposal.version, "page": proposal.page,
            "page_before": current.digest if current is not None else None,
            "page_after": hashes.digest_bytes(proposal.content.encode("utf-8")),
            "record": record.relative_to(brain).as_posix(), "published": state == "identical", "text": proposal.text}


def changed_entries(brain, entries):
    """Pages and proposals that no longer match an approval's entries."""
    problems = []
    for entry in entries:
        if not hashes.matches(page_hash(brain / entry["proposal"]), entry["proposal_version"]):
            problems.append(f"{entry['proposal']} changed during approval")
        if not hashes.matches(page_hash(brain / "wiki" / entry["page"]), entry["page_before"]):
            problems.append(f"wiki/{entry['page']} changed during approval")
    return problems


def publish_entries(brain, journal, proposals):
    """Publish every entry of a prepared approval. The caller holds the edit lock and has checked each entry.

    Order: save the journal, stage every page, check every page and proposal again, then replace the pages.
    Anything that fails or changes before the first replacement leaves the wiki untouched. After that, the
    journal lets `recover` finish. Returns {index: (record path, closed)}.
    """
    entries, single = journal["entries"], journal["plan"] is None and len(journal["entries"]) == 1
    try:
        write_journal(brain, journal)
    except OSError as exc:
        raise ValueError(f"Could not start the approval ({exc}); nothing was published.") from exc
    checkpoint("journal", 0)
    pending = [i for i, entry in enumerate(entries) if not entry["published"]]
    published = []

    def completion_error(exc):
        decision = "approve" if single else "approve-plan"
        pages = (f"wiki/{entries[published[0]]['page']} was" if len(published) == 1
                 else f"{len(published)} pages were")
        return ValueError(f"{pages} published, but the approval could not be completed ({exc}). Fix the cause "
                          f"(for example, free disk space), then finish it with: {command(brain, 'recover')}\n"
                          f"Do not run the {decision} command again.")

    with contextlib.ExitStack() as stack:
        current = None
        try:
            staged = {}
            for current in pending:
                staged[current] = stack.enter_context(
                    durable_stage(brain / "wiki" / entries[current]["page"], proposals[current].content))
            current = None
            checkpoint("staged", 0)
            problems = changed_entries(brain, entries)
            if problems:
                raise ValueError(f"Refused: {problems[0]}; review it again." if single else
                                 "Stopped before publishing anything: " + "; ".join(problems)
                                 + ". Review the proposals and create a new plan.")
        except BaseException as exc:
            with contextlib.suppress(OSError):
                remove_journal(brain)  # nothing was published
            if isinstance(exc, OSError):
                page = f"wiki/{entries[current]['page']}" if current is not None else "the pages"
                raise ValueError(f"Could not publish {page} ({exc}); nothing was published. "
                                 + ("The proposal stays open." if single else "The proposals stay open.")) from exc
            raise
        for index in pending:
            entry, path = entries[index], brain / "wiki" / entries[index]["page"]

            def publish():
                if not hashes.matches(page_hash(brain / entry["proposal"]), entry["proposal_version"]):
                    raise ValueError(f"Refused: {entry['proposal']} changed during approval; review it again.")
                if not hashes.matches(page_hash(path), entry["page_before"]):
                    raise ValueError(f"Refused: wiki/{entry['page']} changed during approval; review it again.")
                staged[index].replace(path)

            try:
                retry_sharing_violation(publish)
            except BaseException as exc:
                if hashes.matches(page_hash(path), entry["page_after"]):
                    published.append(index)
                if not published:
                    with contextlib.suppress(OSError):
                        remove_journal(brain)  # nothing was published
                    raise
                try:
                    results = settle(brain, journal, f"Stopped: {exc}")
                except OSError as failure:
                    raise completion_error(failure) from exc
                done = [f"wiki/{r.page}" for r in results if r.outcome.startswith("published")]
                still = [entries[i]["proposal"] for i, r in enumerate(results) if not r.outcome.startswith("published")]
                raise ValueError(f"Stopped after publishing {len(done)} of {len(pending)} pages: {exc} "
                                 f"Published and recorded: {', '.join(done)}. Still open: {', '.join(still)}. "
                                 "Review the open proposals again.") from exc
            fsync_directory(path.parent)
            published.append(index)
            entry["published"] = True
            checkpoint("published", index)
            try:
                write_journal(brain, journal)
            except OSError as exc:
                raise completion_error(exc) from exc
            checkpoint("marked", index)
    try:
        results = finish_entries(brain, journal, range(len(entries)))
        remove_journal(brain)
    except OSError as exc:
        published = published or list(range(len(entries)))
        raise completion_error(exc) from exc
    return results


# --- Decisions -----------------------------------------------------------------------------------------------

def approve(brain, proposal_path, *, version=None, reviewed=None):
    """Owner decision: publish exactly the proposal the owner reviewed, without overwriting newer changes.

    `version` and `reviewed` are the page and proposal versions printed by `review`. Approval is refused while an
    agent pass is open or an earlier approval is unfinished, for stale proposals, and if the page or the proposal
    changed since the review; both are checked again just before publishing. A journal written before publishing
    lets `recover` finish an approval interrupted by a crash or disk error. The baseline is left alone, so the
    approved page keeps owner protection; `accept` releases it.
    Returns (proposal, record path, whether the page was written, whether the proposal left the open queue).
    """
    label = display(brain, proposal_path)
    if version is None or reviewed is None:
        raise ValueError("Refused: approve needs the versions you reviewed (--page-version and "
                         f"--proposal-version). Review the proposal with: {command(brain, 'review', label)}\n"
                         "Then run the approve command it prints.")
    with hashes.locked(manifest(brain)):
        refuse_if_interrupted(brain)
        if pass_file(brain).exists():
            raise ValueError("an agent pass is open; approve proposals after the pass closes "
                             "(build_wiki_index.py or `wiki_edits.py record`)")
        proposal = read_proposal(brain, proposal_path)
        if not digest_matches(proposal.version, reviewed):
            raise ValueError(f"Refused: {label} changed after your review (reviewed proposal version {reviewed}, "
                             f"now {proposal.version[:12]}). Review the proposal again.")
        current = page_hash(brain / "wiki" / proposal.page)
        if not version_matches(current, version):
            raise ValueError(f"Refused: wiki/{proposal.page} changed after your review (reviewed version "
                             f"{version}, now {page_version(current)}). Review the proposal again.")
        state, detail = proposal_state(brain, proposal, current)
        if state == "stale":
            raise ValueError(f"Refused: the proposal for wiki/{proposal.page} is stale: {detail}; "
                             "approving would overwrite the newer changes. Reject it and re-draft against the "
                             "current page, then propose again with `--base`.")
        now = dt.datetime.now()
        journal = new_journal(now)
        journal["entries"].append(prepare_entry(brain, proposal_path, proposal, current, state, now, set()))
        record, closed = publish_entries(brain, journal, [proposal])[0]
    return proposal, record, state != "identical", closed


def reject(brain, proposal_path, reason=None):
    """Close a proposal without touching the wiki. Returns (record path, closed)."""
    with hashes.locked(manifest(brain)):
        refuse_if_interrupted(brain)
        return close_proposal(brain, proposal_path, "rejected", reason)


# --- Review plans --------------------------------------------------------------------------------------------

PLAN_TITLE = "# Proposal review plan"
PLAN_DATA = "## Plan data"


def plans_root(brain):
    return brain / "ingest" / "review-plans"


def fenced(text, info=""):
    """A Markdown code block whose fence is longer than any backtick run inside it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    marks = "`" * max(3, longest + 1)
    return f"{marks}{info}\n{text}{'' if text.endswith(chr(10)) or not text else chr(10)}{marks}\n"


def plan_entries(brain, paths):
    """Inspect each selected proposal for a plan: its state, blockers, notes and diff."""
    entries = []
    for path in paths:
        relative = path.resolve().relative_to(brain.resolve()).as_posix()
        version = page_hash(path)
        if version is None:
            raise ValueError(f"{relative} is no longer open")
        entry = {"proposal": relative, "proposal_version": version.digest, "page": None,
                 "page_version": None, "state": "invalid", "blockers": [], "notes": [], "why": "", "diff": ""}
        try:
            proposal = read_proposal(brain, path)
        except ValueError as exc:
            entry["blockers"].append(f"cannot be read: {exc}")
            entries.append(entry)
            continue
        page = brain / "wiki" / proposal.page
        current = page_hash(page)
        state, detail = proposal_state(brain, proposal, current)
        before = page.read_text(encoding="utf-8").replace("\r\n", "\n") if current is not None else ""
        entry.update(page=proposal.page, page_version=current.digest if current is not None else None, state=state,
                     why=proposal.why, detail=detail, base=short_version(proposal.base),
                     filed=short_version(proposal.filed),
                     diff=unified_diff(before, proposal.content,
                                       f"wiki/{proposal.page} ({'current' if current is not None else 'new page'})",
                                       f"{relative} (proposed)"))
        if state == "stale":
            entry["blockers"].append(f"stale: {detail}; approving would overwrite the newer changes")
        elif state == "unverified":
            entry["notes"].append("the draft's starting version is unknown; check the diff for newer page "
                                  "changes it would undo")
        elif state == "identical":
            entry["notes"].append("the page already has this text; approval closes the proposal without writing")
        if current is None:
            entry["notes"].append("creates a new page")
        entries.append(entry)
    by_page = {}
    for entry in entries:
        if entry["page"] is not None:
            by_page.setdefault(entry["page"], []).append(entry)
    for page, group in by_page.items():
        for entry in group if len(group) > 1 else ():
            others = ", ".join(other["proposal"] for other in group if other is not entry)
            entry["blockers"].append(f"wiki/{page} is also the target of {others}")
    return entries


def render_plan(brain, created, entries):
    blocked = [entry for entry in entries if entry["blockers"]]
    writes = [e for e in entries if not e["blockers"] and e["state"] != "identical"]
    lines = [PLAN_TITLE, "", f"Created: {created}",
             f"Proposals: {len(entries)} selected; {len(writes)} would publish a page, "
             f"{sum(1 for e in entries if not e['blockers'] and e['state'] == 'identical')} would close without "
             f"writing, {len(blocked)} blocked",
             "Approval: " + ("blocked. Leave out or resolve the blocked proposals, then create a new plan."
                             if blocked else "ready. Approve it with the `approve-plan` command printed when this "
                             "plan was created. Any edit to this file changes its version and blocks approval."),
             ""]
    if pass_file(brain).exists():
        lines += ["Note: an agent pass is open. The plan can be approved after the pass closes.", ""]
    lines += ["| # | Page | State | Blocks approval | Proposal |", "|---|---|---|---|---|"]
    for n, entry in enumerate(entries, 1):
        page = f"`wiki/{entry['page']}`" if entry["page"] else "unreadable"
        lines.append(f"| {n} | {page} | {entry['state']} | {'yes' if entry['blockers'] else 'no'} "
                     f"| `{entry['proposal']}` |")
    lines.append("")
    for n, entry in enumerate(entries, 1):
        page = f"wiki/{entry['page']}" if entry["page"] else "unreadable proposal"
        lines += [f"## {n}. {page}", "",
                  f"- Proposal: `{entry['proposal']}` (version {entry['proposal_version'][:12]})"]
        if entry["page"]:
            exists = "does not exist yet" if entry["page_version"] is None else f"version {entry['page_version'][:12]}"
            lines += [f"- Target page: `{page}` ({exists})", f"- Why: {entry['why'] or 'not given'}",
                      f"- Drafted from: {entry['base']}; filed against: {entry['filed']}",
                      f"- State: {entry['state']}: {entry['detail']}"]
        lines.append("- Blocks approval: " + ("; ".join(entry["blockers"]) if entry["blockers"] else "nothing"))
        lines += [f"- Note: {note}" for note in entry["notes"]]
        lines.append("")
        if entry["diff"]:
            lines += [fenced(entry["diff"], "diff").rstrip("\n"), ""]
        elif entry["page"]:
            lines += ["No differences.", ""]
    data = {"version": 1, "created": created, "entries": [
        {key: entry[key] for key in ("proposal", "proposal_version", "page", "page_version", "state", "blockers")}
        for entry in entries]}
    lines += [PLAN_DATA, "", fenced(json.dumps(data, indent=2, ensure_ascii=False), "json").rstrip("\n"), ""]
    return "\n".join(lines)


def make_plan(brain, paths, out=None):
    """Save a review plan for the selected proposals. Returns (path, plan version, entries)."""
    with hashes.locked(manifest(brain)):
        refuse_if_interrupted(brain)
        unique = list(dict.fromkeys(path.resolve() for path in paths))
        if not unique:
            raise ValueError("no open proposals to plan")
        now = dt.datetime.now()
        entries = plan_entries(brain, unique)
        text = render_plan(brain, now.isoformat(timespec="seconds"), entries)
        if out is None:
            out = plans_root(brain) / f"{now.strftime('%Y%m%d-%H%M%S')}.md"
            for attempt in range(2, 100):
                if not out.exists():
                    break
                out = plans_root(brain) / f"{now.strftime('%Y%m%d-%H%M%S')}-{attempt}.md"
        # Absolute, so the printed approve-plan command names this file from any folder (or brain-relative).
        out = pathlib.Path(out).resolve()
        if any(out.resolve().is_relative_to(folder.resolve()) for folder in (brain / "wiki", proposals_root(brain))):
            raise ValueError("save the plan outside wiki/ and ingest/proposals/")
        durable_write(out, text)
    return out, hashes.digest_bytes(text.encode("utf-8")), entries


def plan_file(brain, value):
    """A plan path as given: relative to the brain (as `plan` prints it), else to the working directory.

    The brain comes first, so a same-named file in the owner's current folder is never approved by mistake.
    """
    given = pathlib.Path(value)
    for candidate in ([given] if given.is_absolute() else [brain / given, pathlib.Path.cwd() / given]):
        if candidate.is_file():
            return candidate.resolve()
    raise ValueError(f"no review plan at {value}")


def read_plan(brain, path):
    """Return (plan data, plan version) from a saved plan; ValueError if the data block is missing or invalid."""
    data = path.read_bytes()
    text = data.decode("utf-8").replace("\r\n", "\n")
    problem = f"{display(brain, path)} is not a readable review plan"
    start = text.rfind(f"\n{PLAN_DATA}\n\n")
    if not text.startswith(PLAN_TITLE) or start < 0:
        raise ValueError(problem)
    block = text[start + len(PLAN_DATA) + 3:].split("\n")
    fence = block[0].removesuffix("json")
    try:
        end = block.index(fence, 1)
        plan = json.loads("\n".join(block[1:end]))
        if plan.get("version") != 1 or not isinstance(plan.get("entries"), list) or not plan["entries"]:
            raise ValueError("missing fields")
        for entry in plan["entries"]:
            if not (brain / entry["proposal"]).resolve().is_relative_to(proposals_root(brain).resolve()):
                raise ValueError("bad proposal path")
            if entry["page"] is not None and page_name(brain, "wiki/" + entry["page"]) != entry["page"]:
                raise ValueError("bad page")
            if not isinstance(entry["blockers"], list):
                raise ValueError("bad blockers")
    except (ValueError, TypeError, AttributeError, KeyError):
        raise ValueError(problem) from None
    return plan, hashes.digest_bytes(data)


def approve_plan(brain, plan_path, plan_version):
    """Owner decision: publish every proposal in a saved plan, exactly as planned, or nothing.

    Refused if the plan file changed, lists blocked proposals, or has two proposals for one page; stopped before
    publishing anything if any page or proposal changed since the plan was made. Publishing then follows the
    journal, so `recover` finishes an interrupted plan.
    Returns a list of (plan entry, proposal, record path, closed, written) in plan order.
    """
    label = display(brain, plan_path)
    if not plan_version:
        raise ValueError("Refused: approve-plan needs --plan-version, printed when the plan was created.")
    with hashes.locked(manifest(brain)):
        refuse_if_interrupted(brain)
        if pass_file(brain).exists():
            raise ValueError("an agent pass is open; approve proposals after the pass closes "
                             "(build_wiki_index.py or `wiki_edits.py record`)")
        plan, digest = read_plan(brain, plan_path)
        if not digest_matches(digest, plan_version):
            raise ValueError(f"Refused: {label} changed after it was created (plan version {plan_version}, now "
                             f"{digest[:12]}). Create a new plan and review it.")
        entries = plan["entries"]
        blocked = [f"{entry['proposal']} ({'; '.join(entry['blockers'])})" for entry in entries if entry["blockers"]]
        if blocked:
            raise ValueError(f"Refused: {label} has blocked proposals: " + "; ".join(blocked)
                             + ". Create a new plan without them.")
        problems, checked, pages = [], [], {}
        for entry in entries:
            path = brain / entry["proposal"]
            pages.setdefault(entry["page"], []).append(entry["proposal"])
            if not path.exists():
                problems.append(f"{entry['proposal']} is no longer open")
                continue
            try:
                proposal = read_proposal(brain, path)
            except ValueError as exc:
                problems.append(str(exc))
                continue
            if proposal.version != entry["proposal_version"]:
                problems.append(f"{entry['proposal']} changed since the plan was made")
                continue
            current = page_hash(brain / "wiki" / proposal.page)
            if not hashes.matches(current, entry["page_version"]):
                problems.append(f"wiki/{proposal.page} changed since the plan was made")
                continue
            state, detail = proposal_state(brain, proposal, current)
            if state == "stale":
                problems.append(f"the proposal for wiki/{proposal.page} is stale: {detail}")
                continue
            checked.append((path, proposal, current, state))
        for page, group in pages.items():
            if len(group) > 1:
                problems.append(f"wiki/{page} is the target of more than one proposal ({', '.join(group)})")
        if problems:
            raise ValueError("Stopped before publishing anything: " + "; ".join(problems)
                             + ". Review the proposals and create a new plan.")
        now = dt.datetime.now()
        journal = new_journal(now, plan=label, plan_version=digest)
        reserved = set()
        for path, proposal, current, state in checked:
            journal["entries"].append(prepare_entry(brain, path, proposal, current, state, now, reserved))
        results = publish_entries(brain, journal, [proposal for _, proposal, _, _ in checked])
    return [(entry, proposal, *results[index], state != "identical")
            for index, (entry, (_, proposal, _, state)) in enumerate(zip(entries, checked))]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    brainlib.add_brain_arg(ap)
    commands = ap.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("begin", help="start an agent pass: protect the pages that are human-edited now")
    rec = commands.add_parser("record")
    rec.add_argument("--init", action="store_true")
    mark = commands.add_parser("mark-written", help="register an agent's intended output from a separate draft")
    mark.add_argument("page")
    output = mark.add_mutually_exclusive_group(required=True)
    output.add_argument("--from", dest="draft", type=pathlib.Path)
    output.add_argument("--deleted", action="store_true")
    write = commands.add_parser("write", help="guard, publish and register a wiki draft")
    write.add_argument("page")
    write.add_argument("--from", dest="draft", type=pathlib.Path, required=True)
    write.add_argument("--base", help="page version the draft started from (from `version`); refuse if it changed")
    ver = commands.add_parser("version", help="print a page's version (or none); run it before reading a page "
                                                "to draft, and pass it as --base")
    ver.add_argument("page")
    acc = commands.add_parser("accept")
    acc.add_argument("pages", nargs="*")
    acc.add_argument("--all", action="store_true")
    prop = commands.add_parser("propose")
    prop.add_argument("page")
    prop.add_argument("--from", dest="source", type=pathlib.Path, required=True)
    prop.add_argument("--why", default="Agent proposes an update; human review required.")
    prop.add_argument("--base", help="page version the draft started from (from `version`, captured before "
                                     "reading the page). Without it, edits made while drafting cannot be detected")
    commands.add_parser("proposals")
    rev = commands.add_parser("review", help="show each open proposal's state and its diff against the current page")
    rev.add_argument("proposals", nargs="*", help="proposal paths or wiki pages (default: every open proposal)")
    appr = commands.add_parser("approve", help="owner only: publish exactly the reviewed proposal; use the "
                                               "command `review` prints")
    appr.add_argument("proposal", help="proposal path or wiki page")
    appr.add_argument("--page-version", help="page version printed by `review`")
    appr.add_argument("--proposal-version", help="proposal version printed by `review`")
    rej = commands.add_parser("reject", help="owner only: close a proposal without changing the page")
    rej.add_argument("proposal", help="proposal path or wiki page")
    rej.add_argument("--why", help="reason recorded with the decision")
    plan = commands.add_parser("plan", help="save a review plan for several proposals: each diff, target page "
                                             "and anything that blocks approval")
    plan.add_argument("proposals", nargs="*", help="proposal paths or wiki pages (default: every open proposal)")
    plan.add_argument("--out", type=pathlib.Path, help="plan file (default: ingest/review-plans/<time>.md)")
    approve_all = commands.add_parser("approve-plan", help="owner only: publish every proposal in a saved plan "
                                                           "exactly as planned, after checking them all again")
    approve_all.add_argument("plan", type=pathlib.Path)
    approve_all.add_argument("--plan-version", help="plan version printed when the plan was created")
    commands.add_parser("recover", help="owner only: finish an approval interrupted by a crash or disk error, "
                                        "without writing any wiki page")
    a = ap.parse_args()
    brain = brainlib.brain_dir(a.brain)
    try:
        if a.command == "status":
            current = snapshot(brain)
            changes = status(brain, current=current)
            is_open = pass_file(brain).exists()
            touched = changed_during_pass(brain, current=current)
            protected = protected_pages(brain, current=current)
            for name, kind in changes.items():
                print(f"{kind}: wiki/{name}")
            print(f"{len(changes)} pages differ from the baseline")
            print(f"agent pass: {'open' if is_open else 'closed'} ({len(protected)} protected pages)")
            if is_open:
                for name in sorted(protected):
                    print(f"protected: wiki/{name}")
            for name in touched:
                print(f"protected page changed during pass: wiki/{name}")
            journal = load_journal(brain)
            if journal is not None:
                print("\n".join(describe_interrupted(brain, journal)[1]))
            return int(bool(changes or touched or protected or journal))
        if a.command == "begin":
            protected = begin(brain)
            for name in protected:
                print(f"protected: wiki/{name}")
            print(f"agent pass started; {len(protected)} human-edited pages are off limits (propose changes instead)")
        elif a.command == "record":
            record(brain, init=a.init)
        elif a.command == "write":
            name = page_name(brain, a.page)
            if a.draft.resolve().is_relative_to((brain / "wiki").resolve()):
                raise ValueError("save the draft outside wiki/ before writing")
            expected = NO_EXPECTATION if a.base is None else parse_version(a.base)
            write_page(brain, name, a.draft.read_text(encoding="utf-8"), expected=expected)
            print(f"wrote and registered wiki/{name}")
        elif a.command == "version":
            print(format_version(current_version(brain, a.page)))
        elif a.command == "mark-written":
            name = page_name(brain, a.page)
            path = brain / "wiki" / name
            if a.draft is not None and path.exists() and a.draft.samefile(path):
                raise ValueError("use a separate draft containing the intended output")
            expected = None if a.deleted else hashes.digest(a.draft)
            register_writes(brain, {name: expected}, require_pass=True)
            print(f"marked agent output: wiki/{name}")
        elif a.command == "accept":
            if bool(a.pages) == a.all:
                ap.error("accept requires pages or --all")
            print(f"accepted {accept(brain, None if a.all else a.pages)} pages")
        elif a.command == "propose":
            base = UNKNOWN_BASE if a.base is None else parse_version(a.base)
            path = propose(brain, a.page, a.source, a.why, base=base)
            print(path)
            state, detail = proposal_state(brain, read_proposal(brain, path))
            if state == "stale":
                print(f"warning: filed as stale: {detail}. Capture `version`, re-read the page and redraft.",
                      file=sys.stderr)
            elif base is UNKNOWN_BASE:
                print("note: filed without --base; edits made while drafting cannot be detected.",
                      file=sys.stderr)
        elif a.command == "review":
            journal = load_journal(brain)
            if journal is not None:
                print("\n".join(describe_interrupted(brain, journal)[1]) + "\n")
            paths = [find_proposal(brain, value) for value in a.proposals] or proposals(brain)
            if not paths:
                print("no open proposals")
            states = ["interrupted"] if journal is not None else []
            for index, path in enumerate(paths):
                state, report = review(brain, path)
                states.append(state)
                print(("\n" if index else "") + report, end="")
            return int(any(state in ("stale", "unverified", "invalid", "interrupted") for state in states))
        elif a.command == "approve":
            refuse_if_interrupted(brain)  # before resolving: an interrupted approval may have closed the proposal
            proposal, record_path, written, closed = approve(brain, find_proposal(brain, a.proposal),
                                                             version=a.page_version, reviewed=a.proposal_version)
            print(f"approved: {'wrote' if written else 'page already matched'} wiki/{proposal.page}; "
                  f"record: {display(brain, record_path)}")
            if not closed:
                print(f"{display(brain, proposal.path)} changed after approval and stays open for review.")
            if manifest(brain).exists() and status(brain).get(proposal.page):
                print(f"wiki/{proposal.page} stays protected as an owner edit.")
                print(f"To let agents edit it directly: {command(brain, 'accept', proposal.page)}")
        elif a.command == "reject":
            refuse_if_interrupted(brain)
            path = find_proposal(brain, a.proposal)
            record_path, closed = reject(brain, path, a.why)
            print(f"rejected; record: {display(brain, record_path)}")
            if not closed:
                print(f"{display(brain, path)} changed while it was being rejected and stays open for review.")
        elif a.command == "plan":
            paths = [find_proposal(brain, value) for value in a.proposals] or proposals(brain)
            out, version, entries = make_plan(brain, paths, a.out)
            label = display(brain, out)
            print(f"plan: {label}")
            for n, entry in enumerate(entries, 1):
                page = f"wiki/{entry['page']}" if entry["page"] else entry["proposal"]
                print(f"  {n}. {page}: {entry['state']}" + (f"; blocked: {'; '.join(entry['blockers'])}"
                                                             if entry["blockers"] else ""))
            blocked = [entry for entry in entries if entry["blockers"]]
            if not blocked:
                print("Approve this exact plan: " + command(brain, "approve-plan", label,
                                                            "--plan-version", version[:12]))
                return 0
            print(f"This plan cannot be approved: {len(blocked)} of {len(entries)} proposals are blocked.")
            ready = [entry["proposal"] for entry in entries if not entry["blockers"]]
            if ready:
                print("To plan only the others: " + command(brain, "plan", *ready))
            return 1
        elif a.command == "approve-plan":
            refuse_if_interrupted(brain)
            plan_path = plan_file(brain, a.plan)
            results = approve_plan(brain, plan_path, a.plan_version)
            changed = status(brain) if manifest(brain).exists() else {}
            for entry, proposal, record_path, closed, written in results:
                print(f"approved: {'wrote' if written else 'page already matched'} wiki/{proposal.page}; "
                      f"record: {display(brain, record_path)}")
                if not closed:
                    print(f"  {entry['proposal']} changed after approval and stays open for review.")
            print(f"approved {len(results)} proposal{'' if len(results) == 1 else 's'} from "
                  f"{display(brain, plan_path)}")
            protected = [proposal.page for _, proposal, *_ in results if changed.get(proposal.page)]
            if len(protected) == 1:
                print(f"wiki/{protected[0]} keeps owner protection.")
                print(f"To let agents edit it directly: {command(brain, 'accept', *protected)}")
            elif protected:
                print(f"{len(protected)} approved pages keep owner protection.")
                print(f"To let agents edit them directly: {command(brain, 'accept', *protected)}")
        elif a.command == "recover":
            result = recover(brain)
            if result is None:
                print("no interrupted approval")
                return 0
            lines, recoveries = result
            print("\n".join(lines[:-1]))
            changed = status(brain) if manifest(brain).exists() else {}
            for item in recoveries:
                if item.outcome in ("published", "published-changed"):
                    print(f"wiki/{item.page}: approval finished; the proposal " + (
                        "was closed." if item.closed else "changed after it was approved and stays open for review."))
                    if changed.get(item.page):
                        print(f"  wiki/{item.page} keeps owner protection.")
                        print(f"  To let agents edit it directly: {command(brain, 'accept', item.page)}")
                else:
                    print(f"wiki/{item.page}: nothing was approved; review the proposal again and approve or "
                          "reject it.")
                if item.record is not None:
                    print(f"  record: {display(brain, item.record)}")
        else:
            for path in proposals(brain):
                print(path.relative_to(brain).as_posix())
    except (ValueError, OSError) as exc:
        ap.exit(2, str(exc) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
