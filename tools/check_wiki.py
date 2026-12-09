"""Check brain cards, wiki pages and ingest staging against captured sources.

Usage: python -I tools/check_wiki.py --brain <brain-folder> [--incremental [--explain] [--verbose] [--cache <file>]]
       [files ...]
  With no files: brain.md, every wiki content page and ingest/staging/*.yaml.
  --incremental reuses a file's earlier findings only when everything its check read is unchanged: the file,
  the raw/library files it cites (including ones that were missing), brain.md settings, people.yaml, example
  files, the list of wiki pages and sibling brains, and link targets outside the brain. It also requires the
  same checker code. The output and exit code are the same as a full check's. The cache defaults to
  <workspace>/.secrets/check-wiki/<brain>.json. If an input changes while the check runs, for example a
  re-captured lesson or a page saved again, the affected results are not cached and stderr names them for a
  re-run. Overlapping runs save only results that still match the files, so a slow run never replaces a newer one.
  Files are tracked where they are and where links lead, so moving a page or capture or re-pointing a symlink is
  noticed even when the bytes are unchanged. --verbose names the files that were re-checked. --explain says why.
  It numbers each changed input once: a source's content, existence or link target, brain.md settings, people.yaml
  aliases, or the list of pages or brains. It then lists each re-checked file once with all its reasons, such as
  "own edit and [1]". Pages at new paths get a guess from their content: moved, split or merged, or "unclear"
  with the possible origins when more than one fits. The guess is never used to reuse results. It also says why
  a whole cache was set aside. Long lists show the first 10 files unless --verbose.
  The cache is checksummed and replaced atomically after being flushed to disk, under an OS lock that is released
  if its holder dies. An interrupted save leaves the previous cache. A truncated, altered, outdated or other
  brain's cache is set aside with a note and rebuilt.

Citation forms (paths relative to the brain folder, `.md` optional):
  ([[raw/main/m02-x/l01-y]] @ 1:07)       transcript block timestamp
  ([[raw/_attachments/z]] @ p. 3)         PDF page
  ([[raw/main/m01-x/l04-y]] @ page text)   lesson page text (or a text-only lesson)
  ([[raw/community/2026-10/x]] @ post)   a Skool thread's opening post
  ([[raw/community/2026-10/x]] @ c:9d9bf4b9)  one comment in a Skool thread (its `c:<id8>` anchor)
Library paths resolve from the workspace root. Documents use @ p. N, @ slide N,
@ Sheet!A1 (or @ sheet N row M), or @ ¶N.
For `post` / `c:` cites the quote's speaker (or the persona's default_speaker when unnamed) must be the
author of that post or comment, so a member's words can't pass as the expert's.
Persona quotes may omit the brain's default_speaker. Reference topic quotes may name the document alone.
A quote must appear verbatim (whitespace and curly quotes normalised, case-sensitive) in the cited block.
Timestamp and PDF citations can include the previous and next blocks. Exit code 1 if anything fails.
"""
import pathlib
import datetime as dt
import argparse
import contextlib
import functools
import hashlib
import itertools
import json
import os
import re
import sys
import time
from urllib.parse import unquote

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # python -I drops the script dir
import brainlib
import document_locators
from reference_sources import enabled as reference_mode

TIMESTAMP = re.compile(r"\d+:(?:[0-5]\d:)?[0-5]\d")
QUOTE_LOCATOR = (rf"(?:{TIMESTAMP.pattern}|{document_locators.DOCUMENT}|{document_locators.PARAGRAPH}|"
                 rf"page text|post|c:[0-9a-f]{{8}})")
CITE = re.compile(r"\[\[((?:raw/|library/)[^\[\]|#]+?)(?:\|[^\]]*)?\]\]\s*@\s*"
                  rf"({QUOTE_LOCATOR}|\d+(?:\.\d+)?s)"
                  r"(?![\w:]|\.\d)")
RAW_LINK = re.compile(r"\[\[(?:raw/|library/)")
WIKI_LINK = re.compile(r"\[\[([^\[\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]")
MARKDOWN_LINK = re.compile(
    r"""\[[^\[\]\n]+\]\(\s*(?:<([^>\n]*)>|((?:\\[()]|\([^()\n]*\)|[^\s()])+))"""
    r"""\s*(?:(?:"[^"\n]*"|'[^'\n]*')\s*)?\)"""
)
INLINE_CODE = re.compile(r"`[^`\n]+`")
URL = re.compile(r"https?://\S+")
CORRUPTION = re.compile(r"[A-Za-z]\?(?:s|t|re|ve|ll|m|d)\b|\d\?\d|\w \? \w|[\"”\]] \? [\(\[\w]")
EXAMPLE = re.compile(r"^library/[^/]+/examples/[^/]+$")  # measured example facts (docs/library.md); cited @ <seconds>s
QUOTE_MARKER = re.compile(r'^\s*(?:>\s*|[-*+]\s+)["“]')
DASH = r"(?:[—–]|-{1,2})"
# Requiring the dash lets the quote contain inner quotation marks.
QUOTE_LINE = re.compile(rf'''^\s*(?:>\s*|[-*+]\s+)["“](.+?)["”]\s*{DASH}\s*([^"“”\[]*)$''')
QUOTE_BULLET = re.compile(r'''^\s*[-*+]\s+["“].+?["”]\s*$''')
INLINE_QUOTE = re.compile(rf'''["“](.+?)["”](?:\s*{DASH}\s*([^"“”\[]*))?\s*$''')
TS_BLOCK = re.compile(rf"^\*\*\[({TIMESTAMP.pattern}|{document_locators.PARAGRAPH})\]\*\*\s?(.*)$")
THREAD_HEAD = re.compile(r"^((?:> )*)\*\*(.+?)\*\* \(@[^)]*\)(?: · \*\*\w+\*\*)? · [\d-]+ [\d:]+ · c:([0-9a-f]{8})\s*$")
POST_HEAD = re.compile(r"^\*\*(.+?)\*\* \(@[^)]*\) · [\d-]+ [\d:]+\s*$")
SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
TYPES = {"source", "topic", "principle", "method", "framework", "rule", "glossary", "example", "rubric", "tool", "debate"}
STANCES = {"supports", "nuances", "opposes"}
CLAIM_SECTIONS = {"key claims", "key points", "why", "when it applies"}
RULE_TABLE_HEADER = re.compile(r"^\|\s*(?:#\s*\|\s*)?Rule\s*\|", re.I)
TABLE_DIVIDER = re.compile(r"\|(?:\s*:?-+:?\s*\|)+")
WARNING = "warning: "  # prefix for findings that print but don't fail the check

# Incremental mode (--incremental). Each filesystem input of a check is read through the helpers below, which
# record (kind, key) -> the value the check actually used: the hash of the bytes it parsed, the result of the
# is_file/exists/resolve call it branched on. A file's findings are therefore a function of its recorded values,
# even if files change while the check runs. A later run reuses the findings only when every value is still the
# same. Before saving, each new result's inputs are read again and results whose inputs changed since are not
# saved (see _save_entries). Any new filesystem read in the check code must use these helpers;
# tests/test_incremental_wiki.py audits this.
_recorders: list[dict] = []  # inputs being collected: the checked file's, plus any cached computation inside it


# Recorded when one check saw an input with two different values (it changed between two reads). No current
# value equals it, so a result built on both versions is never saved or reused.
CONFLICTING = "<changed between two reads in one check>"


def record(kind: str, key, value) -> None:
    for inputs in _recorders:
        seen = inputs.setdefault(kind, {})
        key_text = str(key)
        seen[key_text] = CONFLICTING if key_text in seen and seen[key_text] != value else value


_details: dict[str, object] = {}  # digest -> the value it summarises (page list, settings, ...) for --explain


def remember(value: str, detail) -> str:
    if _recorders:
        _details.setdefault(value, detail)
    return value


def replay(inputs: dict) -> None:
    """Record the inputs of a result computed earlier in this run (a cache hit)."""
    for kind, items in inputs.items():
        for key, value in items.items():
            record(kind, key, value)


@contextlib.contextmanager
def capture():
    inputs: dict = {}
    _recorders.append(inputs)
    try:
        yield inputs
    finally:
        _recorders.pop()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def decode(data: bytes) -> str:
    """Same text as Path.read_text(encoding="utf-8"): strict UTF-8 with universal newlines."""
    return data.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


_contents: dict[str, bytes] | None = None  # during run_checks: each file's bytes, read once per run


def read_bytes(path: pathlib.Path, *, once: bool = True) -> bytes:
    """A file's bytes. During a run every reader of a file gets the same version of it."""
    if not once or _contents is None:
        return path.read_bytes()
    if str(path) not in _contents:
        _contents[str(path)] = path.read_bytes()
    return _contents[str(path)]


def read_text(path: pathlib.Path, *, once: bool = True) -> str:
    data = read_bytes(path, once=once)
    if _recorders:
        record("file", path, digest(data))
    return decode(data)


def is_file(path: pathlib.Path) -> bool:
    result = path.is_file()
    record("isfile", path, result)
    return result


def exists(path: pathlib.Path) -> bool:
    result = path.exists()
    record("exists", path, result)
    return result


def resolve(path: pathlib.Path) -> pathlib.Path:
    try:
        result = path.resolve()
    except (OSError, RuntimeError, ValueError) as e:
        record("resolve", path, f"unresolvable: {type(e).__name__}")
        raise
    record("resolve", path, str(result))
    return result


def parse_frontmatter(text: str) -> dict:
    m = re.match(r"^---\n(.*?)\n---(?:\n|$)", text, re.S)
    return yaml.safe_load(m.group(1)) or {} if m else {}


def value_digest(fm) -> str:
    return digest(repr(fm).encode("utf-8"))


@functools.lru_cache(maxsize=None)
def _read_frontmatter(path):
    """(frontmatter, hash of the bytes it came from, digest of the frontmatter values)."""
    data = read_bytes(path)
    fm = parse_frontmatter(decode(data))
    return fm, digest(data), value_digest(fm)


def frontmatter(path):
    return _read_frontmatter(path)[0]


frontmatter.cache_clear = _read_frontmatter.cache_clear


def settings(brain):
    """brain.md frontmatter. Tracked by value, so edits to the card's body only invalidate the card."""
    fm, _, values = _read_frontmatter(brain / "brain.md")
    if _recorders:
        record("frontmatter", brain / "brain.md", remember(values, fm))
    return fm


def topic(brain):
    return settings(brain).get("kind") == "topic"


def display_path(brain, path):
    root = brainlib.workspace(brain)
    return path.relative_to(root).as_posix() if path.is_relative_to(root) else str(path)


def check_schema(brain, fm, body, where, errors):
    # brain.md may set its own `evidence_types:` (e.g. rulebook, expert, vendor); "inference" is always allowed
    evidence = set(settings(brain).get("evidence_types") or
                   {"research", "synthesis", "official", "practitioner", "example"}) | {"inference"}
    for key, values in (("evidence", evidence),
                        ("freshness", {"evergreen", "platform", "tool-version", "dated"})):
        if key in fm and fm[key] not in values:
            errors.append(f"{where}: {key} must be one of {sorted(values)}")
    if fm.get("type") == "tool":
        for key in ("reviewed", "recheck_by"):
            value = fm.get(key)
            try:
                if isinstance(value, dt.datetime):
                    raise ValueError
                dt.date.fromisoformat(str(value))
            except ValueError:
                errors.append(f"{where}: tool requires '{key}' date (YYYY-MM-DD)")
    if fm.get("type") == "rule":
        statuses = {"active", "bench", "consensus", "contested"} if topic(brain) else {"active", "bench"}
        if fm.get("status") not in statuses:
            errors.append(f"{where}: rule needs status {'|'.join(sorted(statuses))}")
        if fm.get("status") == "contested":
            targets = re.findall(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|[^\]]*)?\]\]", body)
            debates = [p for p in listed_wiki_pages(brain) if page_frontmatter(p).get("type") == "debate"]
            if not any(t.removesuffix('.md') in (p.stem, p.relative_to(brain).with_suffix('').as_posix(), p.relative_to(brain / 'wiki').with_suffix('').as_posix()) for t in targets for p in debates):
                errors.append(f"{where}: contested rule requires a link to a debate page")


def norm(s: str) -> str:
    s = s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').replace("…", "...")
    s = re.sub(r"\*\*|__", "", s)
    s = re.sub(r"\\([()\[\]*_#.!+-])", r"\1", s)  # markdown escapes (Skool exports write \( \) \*)
    return re.sub(r"\s+", " ", s).strip()


_raw_cache: dict[str, tuple[dict | None, dict]] = {}  # key -> (index, the inputs it was built from)


def raw_index(brain: pathlib.Path, rel: str) -> dict | None:
    """Index raw text; block_speakers parallels blocks, keeping requote's pair format."""
    parts = pathlib.PurePosixPath(rel).parts
    if parts[:1] == ("raw",):
        root, relative = brain / "raw", parts[1:]
    elif len(parts) >= 4 and parts[0] == "library" and parts[2] == "raw":
        root, relative = brainlib.workspace(brain).joinpath(*parts[:3]), parts[3:]
    else:
        return None
    if not relative or ".." in parts or "\\" in rel or ":" in rel:
        return None
    path = root.joinpath(*relative)
    path = path if path.suffix == ".md" else path.with_name(path.name + ".md")
    key = f"{brain}/{rel}" if rel.endswith(".md") else f"{brain}/{rel}.md"
    if key in _raw_cache:
        idx, inputs = _raw_cache[key]
        replay(inputs)
        return idx
    with capture() as inputs:  # a missing file is recorded too, so capturing it later rechecks the citing pages
        idx = _index_raw(root, path)
    _raw_cache[key] = idx, inputs
    return idx


def _index_raw(root: pathlib.Path, path: pathlib.Path) -> dict | None:
    if not is_file(path) or not resolve(path).is_relative_to(resolve(root)):
        return None
    return index_raw_file(path)


def index_raw_file(path: pathlib.Path) -> dict:
    """Blocks of one raw file as citations see them: normalised text, model readings left out."""
    text = read_text(path, once=False)  # _raw_cache already keeps one index per file and run
    fm = parse_frontmatter(text)  # from the same read, so the index never mixes two versions of the file
    speakers = fm.get("speakers") or []
    if isinstance(speakers, str):
        speakers = [speakers]
    body = re.sub(r"^---.*?\n---\n", "", text, count=1, flags=re.S)
    body = document_locators.without_model_readings(body, fm)
    blocks, page_text, cur = [], [], None
    in_page_text = False
    for line in body.splitlines():
        if line.startswith("## Lesson page text"):
            in_page_text, cur = True, None
            continue
        m = TS_BLOCK.match(line)
        p = document_locators.BLOCK.match(line)
        if not in_page_text and m:
            content, speaker = m.group(2), None
            for name in speakers:
                if content.startswith(name + ":"):
                    speaker, content = name, content[len(name) + 1:].lstrip()
                    break
            cur = [document_locators.normalize(m[1]), content, speaker]
            blocks.append(cur)
        elif not in_page_text and p:
            cur = [document_locators.normalize(p[1]), p[2] or "", None]
            blocks.append(cur)
        elif in_page_text or not blocks:
            page_text.append(line)
        elif cur is not None:
            cur[1] += " " + line
    duration = fm.get("duration")
    if duration is None or duration == "":
        duration = fm.get("duration_s")
    duration = str(duration)
    if TIMESTAMP.fullmatch(duration):
        end = ts_seconds(duration)
    else:
        end = float(duration) if re.fullmatch(r"\d+(?:\.\d+)?", duration) else None
    idx = {"blocks": [(b[0], norm(b[1])) for b in blocks], "block_speakers": [b[2] for b in blocks],
           "speakers": speakers, "page_text": norm(" ".join(page_text)), "all": norm(body),
           "end": end, "document": fm.get("method") == "document",
           "anchors": thread_anchors(body) if fm.get("method") == "skool-api" else {}}
    return idx


def thread_anchors(body: str) -> dict:
    """Skool thread (tools/skool_thread.py format): {'post' | 'c:<id8>': (author, normalised text)}."""
    anchors, key, author, buf, prefix = {}, None, None, [], ""
    def close():
        if key:
            anchors[key] = (author, norm(" ".join(buf)))
    for line in body.splitlines():
        h, ph = THREAD_HEAD.match(line), POST_HEAD.match(line)
        if key is None and ph:
            key, author, buf, prefix = "post", ph.group(1), [], ""
        elif h:
            close()
            prefix, author, key, buf = h.group(1), h.group(2), "c:" + h.group(3), []
        elif line.startswith("## Comments"):
            close()
            key = "comments"
        elif key and key != "comments":
            buf.append(line[len(prefix):] if line.startswith(prefix) else line.lstrip("> "))
    close()
    anchors.pop("comments", None)
    return anchors


def ts_seconds(label: str) -> int:
    parts = [int(x) for x in label.split(":")]
    return sum(v * 60 ** i for i, v in enumerate(reversed(parts)))


def check_cite(brain, rel, at, quote, where, errors, speaker=None) -> None:
    if quote and speaker and not any(ch.isalpha() for ch in speaker):
        errors.append(f"{where}: invalid quote speaker '{speaker}'")
    if quote and not speaker and topic(brain) and not reference_mode(settings(brain)):
        errors.append(f"{where}: topic quote missing speaker")
    example = rel.removesuffix(".yaml").removesuffix(".md")
    if EXAMPLE.match(example):
        # examples/<id>.yaml holds measurements and frames, not text: the time must lie inside the video, no quotes
        path = brainlib.workspace(brain) / (example + ".yaml")
        library = brainlib.library_dir(brainlib.workspace(brain))
        if not is_file(path) or not resolve(path).is_relative_to(resolve(library)):
            errors.append(f"{where}: example file not found: {example}.yaml")
            return
        if not at.endswith("s") or ":" in at:
            errors.append(f"{where}: cite an example as '@ <seconds>s', got '{at}'")
            return
        duration = float((yaml.safe_load(read_text(path)) or {}).get("duration_s") or 0)
        if float(at[:-1]) > duration + 0.5:
            errors.append(f"{where}: {at} is past the end of {rel} ({duration:.1f}s)")
        if quote:
            errors.append(f"{where}: quotes must cite a raw transcript, not {rel}")
        return
    if re.fullmatch(r"\d+(?:\.\d+)?s", at):
        errors.append(f"{where}: '@ {at}' (seconds) is only for examples/ files")
        return
    idx = raw_index(brain, rel)
    if idx is None:
        errors.append(f"{where}: raw file not found: {rel}")
        return
    at = document_locators.normalize(at)
    if at == "post" or at.startswith("c:"):
        anchor = idx["anchors"].get(at)
        if anchor is None:
            errors.append(f"{where}: no '{at}' in {rel}" + ("" if idx["anchors"] else " (not a Skool thread file)"))
            return
        author, text = anchor
        if quote:
            if norm(quote) not in text:
                other = [k for k, (_, t) in idx["anchors"].items() if norm(quote) in t]
                errors.append(f"{where}: quote not in {at} of {rel}{f' (found at {other[0]}: fix the anchor)' if other else ''}: \"{quote[:70]}\"")
            who = speaker or settings(brain).get("default_speaker")
            if who and not (author.startswith(who) or who.startswith(author)):
                errors.append(f"{where}: quote attributed to '{who}' but {at} was written by '{author}': name the speaker")
        return
    if at == "page text":
        if quote and idx["page_text"] and norm(quote) in idx["page_text"]:
            # Written page text (a mixed capture's "## Lesson page text" section) is checked as written text.
            if topic(brain) and speaker:
                check_speaker(brain, idx, None, speaker, where, errors)
        elif quote and (any(idx["block_speakers"]) or idx["anchors"]):
            turns = [(name, " ".join(block[1] for _, block in turn))
                     for name, turn in itertools.groupby(zip(idx["block_speakers"], idx["blocks"]), key=lambda pair: pair[0])
                     if name]
            turns.extend(idx["anchors"].values())
            who = speaker or settings(brain).get("default_speaker")
            if not any(who in speaker_names(brain, [name]) and norm(quote) in text for name, text in turns):
                errors.append(f"{where}: quote not spoken by '{who or '(unnamed)'}' in {rel}: cite its speaker turn")
        elif quote:
            if topic(brain) and speaker:
                check_speaker(brain, idx, None, speaker, where, errors)
            if norm(quote) not in (idx["page_text"] or idx["all"]):
                errors.append(f"{where}: quote not in page text of {rel}: \"{quote[:70]}\"")
        return
    secs = ts_seconds(at) if TIMESTAMP.fullmatch(at) else None
    if secs is not None and idx["end"] is not None and secs > idx["end"]:
        errors.append(f"{where}: timestamp {at} is past the end of {rel} ({idx['end']:g}s)")
        return
    labels = [b[0] for b in idx["blocks"]]
    if at not in labels:
        # Tolerate a timestamp inside a block, up to the known end.
        if secs is not None and any(TIMESTAMP.fullmatch(lab) for lab in labels):
            i = max((k for k, lab in enumerate(labels) if TIMESTAMP.fullmatch(lab) and ts_seconds(lab) <= secs),
                    default=None)
            if i is None:
                errors.append(f"{where}: timestamp {at} before first block in {rel}")
                return
        else:
            errors.append(f"{where}: no block '{at}' in {rel}")
            return
    else:
        i = labels.index(at)
    if quote:
        if topic(brain) and speaker:
            check_speaker(brain, idx, idx["block_speakers"][i], speaker, where, errors)
        q = norm(quote)
        blocks = idx["blocks"]
        adjacent = secs is not None or at.startswith("p.")
        radius = 1 if adjacent and not idx["document"] else 0
        start, stop = max(0, i - radius), min(len(blocks), i + radius + 1)
        neighbors = blocks[start:stop]
        if topic(brain) and idx["block_speakers"][i]:
            neighbors = [blocks[k] for k in range(start, stop)
                         if idx["block_speakers"][k] == idx["block_speakers"][i]]
        window = " ".join(b[1] for b in neighbors)
        if q not in window:
            locator = "timestamp" if secs is not None else "locator"
            if at.startswith("¶"):
                locator = "paragraph"
            hint = f" (found elsewhere: fix the {locator})" if q in idx["all"] else ""
            errors.append(f"{where}: quote not at {at} in {rel}{hint}: \"{quote[:70]}\"")


@functools.lru_cache(maxsize=None)
def _read_people(workspace):
    path = brainlib.library_dir(workspace) / "people.yaml"
    data = brainlib.load_yaml(path, {}) or {}
    return data, path, value_digest(data)


def people(workspace):
    """library/people.yaml speaker aliases, tracked by value (comments and layout don't matter)."""
    data, path, value = _read_people(workspace)
    record("yaml", path, remember(value, data))
    return data


people.cache_clear = _read_people.cache_clear


def speaker_names(brain, names):
    allowed = list(names)
    if len(names) > 1:
        allowed.append(" and ".join(names))
    for person in people(brainlib.workspace(brain)).values():
        if person.get("name") in names:
            allowed.extend(person.get("aliases") or [])
    return allowed


def check_speaker(brain, idx, block_speaker, speaker, where, errors):
    allowed = speaker_names(brain, [block_speaker] if block_speaker else idx["speakers"])
    if allowed and speaker not in allowed:
        errors.append(f"{where}: quote speaker '{speaker}' does not match block speaker '{block_speaker or ', '.join(idx['speakers'])}'")


def scan_corruption(text, where, errors):
    for ln, line in enumerate(text.splitlines(), 1):
        if CORRUPTION.search(URL.sub("", line)):
            errors.append(f"{where}:{ln}: possible corruption")


def _sibling_names(brain):
    return {p.parent.name for p in brainlib.workspace(brain).glob("*/brain.md") if p.parent != brain}


def _listing_value(names):
    return digest("\n".join(sorted(names)).encode("utf-8"))


@functools.lru_cache(maxsize=None)
def _read_siblings(brain):
    names = _sibling_names(brain)
    return names, _listing_value(names)


def sibling_brains(brain):
    """Names of the other brains in the workspace (links into them are cross-brain)."""
    names, value = _read_siblings(brain)
    record("siblings", brain, remember(value, sorted(names)))
    return names


sibling_brains.cache_clear = _read_siblings.cache_clear


def _wiki_listing(brain, pages):
    return _listing_value(p.relative_to(brain).as_posix() for p in pages)


def listed_wiki_pages(brain):
    pages = list(brainlib.wiki_pages(brain))
    if _recorders:
        listing = sorted(p.relative_to(brain).as_posix() for p in pages)
        record("wiki", brain, remember(_listing_value(listing), listing))
    return pages


def page_frontmatter(path):
    fm, data, _ = _read_frontmatter(path)
    record("file", path, data)
    return fm


def link_targets(brain):
    targets = {"brain"}
    for path in listed_wiki_pages(brain):
        targets.update((path.stem, path.relative_to(brain).with_suffix("").as_posix(),
                        path.relative_to(brain / "wiki").with_suffix("").as_posix()))
    return targets


def check_links(brain, page, line, where, errors, targets):
    for target in WIKI_LINK.findall(line):
        if target.startswith(("raw/", "library/", "notes/")):
            continue
        target = target.strip().replace("\\", "/").removesuffix(".md")
        parts = pathlib.PurePosixPath(target).parts
        if not parts:
            continue
        relative = resolve(page.parent / target) if ".." in parts else None
        if ((len(parts) > 1 and parts[0] in sibling_brains(brain)) or ":" in parts[0] or parts[0] == "/"
                or (relative and not relative.is_relative_to(brain))):
            errors.append(f"{where}: cross-brain wikilink: [[{target}]]")
        elif targets is not None:
            local = relative.relative_to(brain).as_posix() if relative else target.removeprefix(brain.name + "/")
            if local not in targets:
                errors.append(f"{where}: unresolved wikilink: [[{target}]]")
    for link in MARKDOWN_LINK.finditer(line):
        destination = link.group(1) if link.group(1) is not None else link.group(2)
        if destination.startswith("//") or re.match(r"[a-zA-Z][a-zA-Z0-9+.-]+:", destination):
            continue
        target = unquote(re.split(r"[#?]", destination, maxsplit=1)[0])
        target = re.sub(r"\\([()])", r"\1", target).replace("\\", "/")
        if not target:
            continue
        try:
            if "\0" in target:  # Windows resolves such a path without complaint; no file system accepts it
                raise ValueError("NUL in path")
            resolved = resolve(page.parent / target)
        except (OSError, RuntimeError, ValueError):
            errors.append(f"{where}: invalid Markdown link path: {destination}")
            continue
        if not resolved.is_relative_to(brain):
            if exists(resolved):
                errors.append(f"{WARNING}{where}: Markdown link leaves the brain folder: {destination}")
            else:
                errors.append(f"{where}: unresolved Markdown link outside the brain folder: {destination}")


def check_claims(body, page_type, where, errors):
    sections = {}
    for m in re.finditer(r"^## ([^\n]+)\n?(.*?)(?=^#{1,2} |\Z)", body, re.S | re.M):
        section = m.group(1).strip().lower()
        sections.setdefault(section, []).append(m.group(2))
    if page_type == "source" and not sections.keys() & {"key claims", "key points"}:
        errors.append(f"{where}: no '## Key claims' or '## Key points' section")
    elif page_type not in ("source", "rule") and "key points" not in sections:
        errors.append(f"{where}: no '## Key points' section")
    for section, blocks in sections.items():
        if section not in CLAIM_SECTIONS and not (page_type == "source" and section == "evidence"):
            continue
        for block in blocks:
            # One citation can support a wrapped bullet or paragraph.
            block = re.sub(r"^[ \t]*(?:#|>).*", "\n", INLINE_CODE.sub("", block), flags=re.M)
            claims = [claim.strip() for claim in re.split(r"\n\s*\n|\n(?=[ \t]*(?:[-*+] |\d+[.)] ))", block)
                      if claim.strip()]
            if not claims and page_type == "source" and section in {"key claims", "key points"}:
                errors.append(f"{where}: empty '{section.title()}' section")
            for i, claim in enumerate(claims):
                if CITE.search(claim) or "**Inference:**" in claim:
                    continue
                prose = re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", claim)
                label = re.match(r"\*\*([^*\n]+)\*\*:?", prose)
                if label and re.search(r"\bInference\b", label[1]):
                    continue
                if navigation_only(prose) or re.fullmatch(r"\*\*[^*\n]+\*\*:?", claim) or claim.startswith("|"):
                    continue
                next_claim = claims[i + 1] if i + 1 < len(claims) else ""
                if not ((claim.endswith(":") or (label and label[0] == prose)) and CITE.search(next_claim)):
                    # Bullets in the core claim sections must cite; prose and Evidence notes often state an
                    # absence or give context, so they only warn.
                    bullet = section in CLAIM_SECTIONS and re.match(r"(?:[-*+]|\d+[.)])\s", claim)
                    errors.append(f"{'' if bullet else WARNING}{where}: {section} claim without citation: "
                                  f"{claim[:70].splitlines()[0]}")


def navigation_only(prose):
    without_links = MARKDOWN_LINK.sub("", WIKI_LINK.sub("", prose))
    return without_links != prose and re.fullmatch(
        r"(?:(?:for [\w -]+ )?see )?(?:[\s,.;]|\band\b|\bor\b)*", without_links, re.I)


def line_citations(line: str, card: bool = False) -> tuple[str, list]:
    """Parse one page line as check_page reads it.

    Returns the line with code spans blanked (same positions) and, in line order, a format problem (str) or a
    raw citation (match, quote or None, speaker or None). The match spans the citation within the line, and its
    groups are the raw path and locator.
    """
    # Blank out code spans (citation examples) for link scanning but keep positions, so quotes stay verbatim.
    scan = INLINE_CODE.sub(lambda m: " " * len(m[0]), line)
    links = list(RAW_LINK.finditer(scan))
    prefix = line[:links[0].start()].rstrip().removesuffix("(").rstrip() if links else line
    q = QUOTE_LINE.fullmatch(prefix) if links else None
    found = []
    if not q and ((line.lstrip().startswith(">") and QUOTE_MARKER.match(line))
                  or (links and QUOTE_BULLET.fullmatch(prefix))):
        found.append("quote line needs a separator dash and a parsable citation")
    end = 0
    for i, link in enumerate(links):
        cite = CITE.match(scan, link.start())
        if not cite:
            found.append(f"raw link without a valid '@ <locator>': {scan[link.start():link.start() + 70]}")
            continue
        quote = q if i == 0 else None
        if not quote and card and not QUOTE_MARKER.match(line):
            inline = line[end:link.start()].rsplit("|", 1)[-1].rstrip().removesuffix("(").rstrip()
            quote = INLINE_QUOTE.search(inline)
        found.append((cite, quote.group(1) if quote else None, (quote.group(2) or "").strip() if quote else None))
        end = cite.end()
    return scan, found


def check_page(brain: pathlib.Path, path: pathlib.Path, errors: list) -> None:
    if resolve(path).is_relative_to(resolve(brain / "notes")):
        return
    text = read_text(path)
    where = display_path(brain, path)
    scan_corruption(text, where, errors)
    card = path == brain / "brain.md"
    m = re.match(r"^---\n(.*?)\n---\n", text, flags=re.S)
    if not m and not card:
        errors.append(f"{where}: missing frontmatter")
        return
    try:
        fm = (yaml.safe_load(m.group(1)) or {}) if m else {}
    except yaml.YAMLError as e:
        errors.append(f"{where}: bad frontmatter YAML: {e}")
        return
    offset = m.end() if m else 0
    body = text[offset:]
    if not card:
        if fm.get("type") not in TYPES:
            errors.append(f"{where}: type must be one of {sorted(TYPES)}")
        if not SLUG.match(path.stem):
            errors.append(f"{where}: filename not kebab-case")
        for k in ("sources", "updated"):
            if k not in fm:
                errors.append(f"{where}: frontmatter missing '{k}'")
        if fm.get("type") == "source":
            for k in (("publisher", "item", "url") if topic(brain) else ("module", "lesson", "url")):
                if k not in fm and (topic(brain) or "_attachments" not in str(fm.get("sources"))):
                    errors.append(f"{where}: source page missing '{k}'")
        check_schema(brain, fm, body, where, errors)
    for s in fm.get("sources") or []:
        if EXAMPLE.match(re.sub(r"\.yaml$", "", str(s))):
            if not exists((brainlib.workspace(brain) / str(s)).with_suffix(".yaml")):
                errors.append(f"{where}: frontmatter source not found: {s}")
        elif raw_index(brain, str(s)) is None:
            errors.append(f"{where}: frontmatter source not found: {s}")
    if re.search(r"\[\[notes/[^\]]+\]\]\s*@", body) or any(
            str(s).replace("\\", "/").lstrip("./").startswith("notes/") for s in fm.get("sources") or []):
        errors.append(f"{where}: wiki pages must not cite human-owned notes as sources")
    n_quotes = 0
    in_rules = in_rule_table = False
    targets = link_targets(brain) if card else None
    for ln, line in enumerate(body.splitlines(), text.count("\n", 0, offset) + 1):
        rule_row = False
        if card:
            stripped = line.strip()
            if stripped.startswith(("# ", "## ")):
                in_rules = stripped.lower() == "## rules"
            if not in_rules or not stripped.startswith("|"):
                in_rule_table = False
            elif not in_rule_table:
                in_rule_table = bool(RULE_TABLE_HEADER.match(stripped))
            elif not TABLE_DIVIDER.fullmatch(stripped):
                rule_row = True
        quotes_before_line = n_quotes
        location = f"{where}:{ln}"
        scan, found = line_citations(line, card)
        check_links(brain, path, scan, location, errors, targets)
        for item in found:
            if isinstance(item, str):
                errors.append(f"{location}: {item}")
                continue
            cite, quote, speaker = item
            if quote is not None:
                n_quotes += 1
            check_cite(brain, *cite.groups(), quote, location, errors, speaker)
        if rule_row and n_quotes == quotes_before_line:
            errors.append(f"{location}: rule without an exact quote")
    if card or fm.get("type") in TYPES:
        check_claims(body, "rule" if card else fm["type"], where, errors)
    if fm.get("type") == "rule" and n_quotes == 0:
        errors.append(f"{where}: rule without an exact quote")


def check_staging(brain: pathlib.Path, path: pathlib.Path, errors: list) -> None:
    where = display_path(brain, path)
    text = read_text(path)
    scan_corruption(text, where, errors)
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        errors.append(f"{where}: bad YAML: {e}")
        return
    for i, c in enumerate(data.get("concepts") or []):
        cw = f"{where}: concepts[{i}] {c.get('slug')}"
        if not SLUG.match(str(c.get("slug", ""))):
            errors.append(f"{cw}: slug not kebab-case")
        if c.get("type") not in TYPES - {"source"}:
            errors.append(f"{cw}: bad type {c.get('type')}")
        # Legacy persona staging infers rule status during ingest.
        schema = dict(c)
        if not topic(brain) and c.get("type") == "rule":
            schema.setdefault("status", "bench")
        check_schema(brain, schema, yaml.safe_dump(c, allow_unicode=True), cw, errors)
        if c.get("type") == "rule" and not c.get("quotes"):
            errors.append(f"{cw}: rule without a quote")
        for kind in ("points", "quotes"):
            for j, item in enumerate(c.get(kind) or []):
                stance = item.get("stance")
                if stance is not None and stance not in STANCES:
                    errors.append(f"{cw}: {kind}[{j}] stance must be one of {sorted(STANCES)}")
                cite = item.get("cite") or {}
                if not cite.get("raw") or not cite.get("at"):
                    errors.append(f"{cw}: {kind}[{j}] missing cite.raw/cite.at")
                    continue
                check_cite(brain, re.sub(r"\.md$", "", cite["raw"]), str(cite["at"]),
                           item.get("text") if kind == "quotes" else None, f"{cw} {kind}[{j}]", errors, item.get("speaker"))
    for key in ("findings", "tropes", "equipment", "examples"):  # cites must resolve to a real block
        for j, e in enumerate(data.get(key) or []):
            cite = e.get("cite") if isinstance(e, dict) else None
            if cite and cite.get("raw") and cite.get("at"):
                check_cite(brain, re.sub(r"\.md$", "", cite["raw"]), str(cite["at"]), None, f"{where}: {key}[{j}]", errors, None)
    for j, v in enumerate(data.get("voice") or []):
        cite = v.get("cite") or {}
        if cite.get("raw") and cite.get("at"):
            check_cite(brain, re.sub(r"\.md$", "", cite["raw"]), str(cite["at"]), v.get("text"), f"{where}: voice[{j}]", errors, v.get("speaker"))
        else:
            errors.append(f"{where}: voice[{j}] missing cite")


CACHE_VERSION = 3  # 3: checksummed file (a line with the format and a SHA-256 of the rest, then the JSON)


def _current_file(key):
    try:
        return digest(pathlib.Path(key).read_bytes())
    except OSError as e:
        return f"unreadable: {type(e).__name__}"


def _current_resolve(key):
    try:
        return str(pathlib.Path(key).resolve())
    except (OSError, RuntimeError, ValueError) as e:
        return f"unresolvable: {type(e).__name__}"


def _current_yaml(key):
    try:
        return value_digest(brainlib.load_yaml(pathlib.Path(key), {}) or {})
    except Exception as e:  # a recheck reproduces the failure exactly as a full check would
        return f"unreadable: {type(e).__name__}"


def _current_frontmatter(key):
    try:
        return value_digest(parse_frontmatter(decode(pathlib.Path(key).read_bytes())))
    except Exception as e:  # a recheck reproduces the failure exactly as a full check would
        return f"unreadable: {type(e).__name__}"


# How to read the current value of each kind of input, bypassing every cache, in the same form record() stores.
CURRENT = {
    "file": _current_file,                                    # hash of the bytes
    "isfile": lambda key: pathlib.Path(key).is_file(),
    "exists": lambda key: pathlib.Path(key).exists(),
    "resolve": _current_resolve,                              # symlinks/junctions, for containment checks
    "frontmatter": _current_frontmatter,                      # brain.md settings, ignoring the card body
    "yaml": _current_yaml,                                    # parsed people.yaml
    "wiki": lambda key: _wiki_listing(pathlib.Path(key), brainlib.wiki_pages(pathlib.Path(key))),
    "siblings": lambda key: _listing_value(_sibling_names(pathlib.Path(key))),
}


class _Snapshot:
    """Current input values, each read from disk at most once per snapshot."""

    def __init__(self):
        self.values = {}

    def value(self, kind, key):
        if (kind, key) not in self.values:
            self.values[kind, key] = CURRENT[kind](key)
        return self.values[kind, key]

    def unchanged(self, deps):
        try:
            return isinstance(deps, dict) and all(
                self.value(kind, key) == value for kind, items in deps.items() for key, value in items.items())
        except (KeyError, AttributeError, TypeError, ValueError):  # an entry from another format
            return False


def tracked_check(brain, path):
    """Check one file and return (findings, the inputs it used with their values)."""
    found = []
    with capture() as inputs:
        (check_staging if path.suffix == ".yaml" else check_page)(brain, path, found)
    return found, inputs


ATTEMPTS = 3


def _check_current(brain, path):
    """tracked_check, started again if a file it reads disappears or is replaced during the check (a brain being
    reorganised while it is checked). Returns None if the checked file itself is gone."""
    global _contents
    for attempt in range(ATTEMPTS):
        try:
            return tracked_check(brain, path)
        except (OSError, ValueError, yaml.YAMLError):  # not found, half-written, mid-replacement (Windows) ...
            if not path.is_file():
                return None
            if attempt == ATTEMPTS - 1:
                raise  # a lasting failure stops the run, as in a full check
        reset_caches()  # read everything again, as it is now
        _contents = {}
        time.sleep(0.05 * (attempt + 1))


def reset_caches():
    """Forget what earlier runs in this process read, so a run sees the files as they are now."""
    global _contents
    _contents = None
    _details.clear()
    frontmatter.cache_clear()
    people.cache_clear()
    sibling_brains.cache_clear()
    _raw_cache.clear()


def checker_fingerprint():
    """Any change to the checker's code or parser versions discards the whole cache."""
    value = hashlib.sha256(f"{CACHE_VERSION} {sys.version_info[:2]} {yaml.__version__}".encode())
    for module in (sys.modules[__name__], brainlib, document_locators, sys.modules[reference_mode.__module__]):
        value.update(pathlib.Path(module.__file__).read_bytes())
    return value.hexdigest()


def default_cache(brain):
    return brainlib.secrets_dir(brain, "check-wiki") / f"{brain.name}.json"


DETAILED = ("wiki", "siblings", "frontmatter", "yaml")  # inputs recorded as digests whose values are kept


def encode_cache(header, entries, details=None, unsaved=()) -> bytes:
    referenced = set()
    for entry in entries.values():
        deps = entry.get("deps") if isinstance(entry, dict) else None
        for kind in DETAILED if isinstance(deps, dict) else ():
            if isinstance(deps.get(kind), dict):
                referenced.update(v for v in deps[kind].values() if isinstance(v, str))
    details = {key: value for key, value in (details or {}).items() if key in referenced}
    payload = json.dumps({"header": header, "files": entries, "details": details, "unsaved": sorted(unsaved)},
                         ensure_ascii=False, separators=(",", ":"), default=str)
    payload = payload.encode("utf-8")
    return json.dumps({"format": CACHE_VERSION, "sha256": digest(payload)}).encode("ascii") + b"\n" + payload


def decode_cache(raw: bytes) -> dict:
    """The cache's {"header", "files"}. Raises ValueError if it is damaged or in another format."""
    first, newline, payload = raw.partition(b"\n")
    meta = json.loads(first)
    if not isinstance(meta, dict) or meta.get("format") != CACHE_VERSION:
        raise ValueError("written in an older format")
    if not newline or digest(payload) != meta.get("sha256"):
        raise ValueError("damaged: checksum mismatch (truncated or altered)")
    data = json.loads(payload)
    if not (isinstance(data, dict) and isinstance(data.get("header"), dict) and isinstance(data.get("files"), dict)):
        raise ValueError("damaged: unexpected structure")
    return data


class _Loaded:
    """A cache as read for this run: its entries, or why it was set aside."""

    def __init__(self, files=None, details=None, unsaved=(), note=None):
        self.files, self.details, self.unsaved, self.note = files or {}, details or {}, set(unsaved), note


def _load_cache(cache, header, *, quiet=False):
    """The cache if written for this brain by this checker; anything else is set aside (with a note)."""
    def aside(message):
        if not quiet:
            print(f"incremental: {message}; checking afresh ({cache})", file=sys.stderr)
        return _Loaded(note=message)
    try:
        data = decode_cache(cache.read_bytes())
    except FileNotFoundError:
        return _Loaded(note="there was no cache yet")
    except (OSError, ValueError) as e:  # includes UnicodeDecodeError and JSONDecodeError
        return aside(f"ignoring cache {'written in an older format' if 'older format' in str(e) else f'that is unreadable ({e})'}")
    other = data["header"]
    if other.get("brain") != header["brain"]:
        return aside(f"ignoring cache written for another brain ({other.get('brain')})")
    if other != header:
        return aside("ignoring cache written by a different version of the checker")
    details, unsaved = data.get("details"), data.get("unsaved")
    return _Loaded(data["files"], details if isinstance(details, dict) else {},
                   unsaved if isinstance(unsaved, list) else ())


def _write_cache(cache, data: bytes) -> None:
    """Replace the cache in one step with a file already on disk, so a crash leaves the old or the new cache."""
    temporary = cache.with_name(f".{cache.name}.{os.getpid()}.tmp")
    cache.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, cache)
    finally:
        temporary.unlink(missing_ok=True)


def _remove_leftovers(cache) -> None:
    """Temporary files of writers that died mid-save. Only the lock holder writes, so none belongs to a live run."""
    for path in (cache.parent.iterdir() if cache.parent.is_dir() else ()):
        if path.name.startswith(f".{cache.name}.") and path.name.endswith(".tmp"):
            path.unlink(missing_ok=True)


def _save_entries(cache, header, fresh):
    """Save the results whose inputs are still what their check read. Return the files whose inputs changed.

    Runs that overlap (parallel workers, a slow full pass next to quick edits) serialise here. Each one merges
    into the entries on disk and re-reads its inputs under the lock. It therefore never stores a result that is
    older than the files: a slow run cannot replace a newer run's entry with a superseded one. A run whose own
    code changed while it ran saves nothing, so it cannot overwrite a cache written by the new code.
    The lock is an OS lock, released if its holder is killed, and the file is replaced atomically after being
    flushed to disk, so an interrupted save leaves the previous cache and no lock behind."""
    try:
        with brainlib.file_lock(cache):
            _remove_leftovers(cache)
            if checker_fingerprint() != header["checker"]:
                print(f"incremental: the checker changed during this run; results not cached", file=sys.stderr)
                return []
            now = _Snapshot()
            current = {key: entry for key, entry in fresh.items() if now.unchanged(entry["deps"])}
            dropped = fresh.keys() - current.keys()
            loaded = _load_cache(cache, header, quiet=True)
            entries = {**loaded.files, **current}
            entries = {key: entry for key, entry in entries.items() if pathlib.Path(key).is_file()}
            unsaved = {key for key in (loaded.unsaved - current.keys()) | dropped if pathlib.Path(key).is_file()}
            _write_cache(cache, encode_cache(header, entries, {**loaded.details, **_details}, unsaved))
            return sorted(dropped)
    except OSError as e:  # includes a lock timeout; the findings of this run are still complete
        print(f"incremental: could not save cache {cache}: {e}", file=sys.stderr)
        return []


def _reusable(entry, path, snapshot):
    if not (isinstance(entry, dict) and isinstance(entry.get("errors"), list)
            and all(isinstance(e, str) for e in entry["errors"]) and isinstance(entry.get("deps"), dict)):
        return False
    own = entry["deps"].get("file")
    return isinstance(own, dict) and str(path) in own and snapshot.unchanged(entry["deps"])


SKETCH = 32  # line hashes kept per checked file, to recognise pages that were moved, split or merged


def _body_lines(data: bytes) -> set:
    """A file's distinct body lines, for comparing page contents. Frontmatter and short lines (fences, bare
    headings) are left out: every page has them. Link targets are blanked, so a page whose links were updated
    during a reorganisation still matches its old version."""
    text = decode(data)
    body = text[m.end():] if (m := re.match(r"^---\n.*?\n---(?:\n|$)", text, re.S)) else text
    body = re.sub(r"\]\([^)\n]*\)", "]()", re.sub(r"\[\[[^\]\n]*\]\]", "[[]]", body))
    return {line.strip() for line in body.splitlines() if len(line.strip()) >= 16}


def sketch(data: bytes) -> list:
    """The smallest hashes of a file's body lines: a bottom-k sample for estimating shared lines."""
    return sorted({int(digest(line.encode("utf-8"))[:8], 16) for line in _body_lines(data)})[:SKETCH]


def similarity(a, b) -> float:
    """Estimated share of distinct lines two files have in common (Jaccard, from bottom-k sketches)."""
    union = sorted(set(a) | set(b))[:SKETCH]
    common = set(a) & set(b)
    return sum(value in common for value in union) / len(union) if union else 0.0


def page_print(data: bytes) -> dict:
    """What the explanation keeps of a page's content: its hash, line sketch and number of body lines."""
    return {"hash": digest(data), "sketch": sketch(data), "lines": len(_body_lines(data))}


def shared_lines(a: dict, b: dict) -> float:
    """Estimated number of body lines two page prints have in common."""
    if a.get("hash") and a.get("hash") == b.get("hash"):
        return float(max(a["lines"], 1))
    sa, sb = a["sketch"], b["sketch"]
    if len(sa) < SKETCH and len(sb) < SKETCH:  # both sketches hold every line
        return float(len(set(sa) & set(sb)))
    j = similarity(sa, sb)
    return j / (1 + j) * (a["lines"] + b["lines"])


MATCH = 0.5    # share of lines that makes one page a likely origin or destination of another
MARGIN = 0.25  # how far the best candidate must lead the next one to be named with confidence
NOTABLE = 0.25  # smaller shares are not worth mentioning as candidates
DUPLICATE = 0.8  # pages sharing this much are near-duplicates: telling them apart would be a guess


def match_pages(new: dict, old: dict) -> dict:
    """Guess where pages at new paths came from. new and old map paths to page prints; old prints may carry
    "present": True (the old page is still there, edited). Returns {new path: relation}, where a relation is
    {"kind": "moved", "from": g, "same": bool, "kept": share}
    {"kind": "split", "from": g, "parts": [(n, share of g), ...], "present": bool}
    {"kind": "merged", "from": [(g, share of the new page), ...], "overlap": how much the old pages shared}
    {"kind": "unclear", "candidates": [(g, share of the new page), ...], "same_name": bool, "twins": [n, ...]}
    {"kind": "new"}
    Only an unambiguous match is named; when several pages could match, all of them are listed instead.
    This is a guess for people: nothing about reusing cached results depends on it."""
    share = {}  # (new, old) -> (share of the new page from old, share of the old page in new)
    for n, a in new.items():
        for g, b in old.items():
            if not (a["lines"] and b["lines"]) and a.get("hash") != b.get("hash"):
                continue
            common = shared_lines(a, b)
            pair = (min(1.0, common / max(a["lines"], 1)), min(1.0, common / max(b["lines"], 1)))
            if max(pair) >= NOTABLE:
                share[n, g] = pair
    ranked = lambda pairs: sorted(pairs, key=lambda pair: (-pair[0], pair[1]))  # noqa: E731 - best first, then by path
    sources = {n: ranked((s[0], g) for (m, g), s in share.items() if m == n) for n in new}
    targets = {g: ranked((s[1], n) for (n, m), s in share.items() if m == g) for g in old}

    def clear(ranked):
        if ranked and ranked[0][0] >= MATCH and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= MARGIN):
            return ranked[0][1]
        return None

    def overlap(x, y, prints):
        return shared_lines(prints[x], prints[y]) / max(min(prints[x]["lines"], prints[y]["lines"]), 1)

    def unlike(paths, prints):  # no two are near-duplicates, which would make "split" or "merged" a guess
        return all(overlap(x, y, prints) < DUPLICATE for i, x in enumerate(paths) for y in paths[i + 1:])

    # An old page that clearly went to another new page is no origin for this one (decided from the shares
    # alone). New pages are not filtered the same way: a merged page has a top origin and takes from others too.
    sources = {n: [(s, h) for s, h in ranked if clear(targets[h]) in (None, n)] for n, ranked in sources.items()}
    relations = {}
    for n in new:
        g = clear(sources[n])  # n clearly came from g
        went_in = [h for _, h in targets_in(n, share, old) if any(h == x for _, x in sources[n])]
        merged = [(share[n, h][0], h) for h in went_in if clear(targets[h]) == n]
        notable = [h for s, h in sources[n] if s >= NOTABLE]
        if (len(merged) >= 2 and set(notable) <= {h for _, h in merged} and unlike([h for _, h in merged], old)
                and sum(s for s, _ in merged) >= 0.6):
            hs = [h for _, h in merged]
            relations[n] = {"kind": "merged", "from": [(h, s) for s, h in merged],
                            "overlap": max((overlap(x, y, old) for i, x in enumerate(hs) for y in hs[i + 1:]), default=0)}
            continue
        if g is not None and old[g].get("present"):  # part of a page that is still there, moved to new pages
            parts = [(s, m) for s, m in targets[g] if clear(sources[m]) == g]
            if unlike([m for _, m in parts], new) and set(went_in) <= {g}:
                relations[n] = {"kind": "split", "from": g, "parts": [(m, s) for s, m in parts], "present": True}
                continue
        elif g is not None and clear(targets[g]) == n and set(went_in) <= {g}:
            relations[n] = {"kind": "moved", "from": g, "same": new[n].get("hash") == old[g].get("hash"),
                            "kept": share[n, g][1]}
            continue
        elif g is not None and set(went_in) <= {g}:
            parts = [(s, m) for s, m in targets[g] if clear(sources[m]) == g]
            rivals = [m for _, m in targets[g] if clear(sources[m]) in (None, g)]  # not clearly from another page
            if (len(parts) >= 2 and len(parts) == len(rivals) and unlike([m for _, m in parts], new)
                    and sum(s for s, _ in parts) >= 0.6):
                relations[n] = {"kind": "split", "from": g, "parts": [(m, s) for s, m in parts], "present": False}
                continue
        credible = [(s, h) for s, h in sources[n] if s >= NOTABLE or share[n, h][1] >= MATCH]
        if credible:
            twins = [m for m in new if m != n and overlap(n, m, new) >= DUPLICATE]  # e.g. a copy left behind
            relations[n] = {"kind": "unclear", "candidates": [(h, s) for s, h in credible[:3]], "same_name": False,
                            "twins": twins}
            continue
        named = [g for g in old if not old[g].get("present") and pathlib.Path(g).name == pathlib.Path(n).name]
        relations[n] = ({"kind": "unclear", "candidates": [(g, None) for g in named], "same_name": True}
                        if named else {"kind": "new"})
    # An old page already explained with confidence (moved, split or merged) is no candidate elsewhere.
    explained = {g for rel in relations.values() if rel["kind"] in ("moved", "split")
                 for g in [rel["from"]]} | {g for rel in relations.values() if rel["kind"] == "merged" for g, _ in rel["from"]}
    for n, rel in relations.items():
        if rel["kind"] == "unclear" and not rel["same_name"]:
            rel["candidates"] = [(g, s) for g, s in rel["candidates"] if g not in explained]
            if not rel["candidates"]:
                relations[n] = {"kind": "new"}
    return relations


def targets_in(n, share, old):
    """Old pages most of whose lines are in new page n, best first."""
    return sorted(((share[n, h][1], h) for h in old if (n, h) in share and share[n, h][1] >= MATCH),
                  key=lambda pair: (-pair[0], pair[1]))


def _why(path, entry, loaded, snapshot):
    """Why a file is re-checked, as facts about its cached result (no guessing):
    {"cause": "discarded" | "new path" | "unusable"} or {"cause": "inputs", "own": bool, "inputs": {input: {kind: (old, new)}}}.
    "new path": no result is cached at this path. Where the page came from is guessed only by the explainer."""
    key = str(path)
    if loaded.note:
        return {"cause": "discarded"}
    if entry is None:
        return {"cause": "new path"}
    changes = _changed_inputs(entry, snapshot)
    if changes is None:
        return {"cause": "unusable"}
    own = changes.get(key, {}).pop("file", None) is not None
    changes = {input_key: kinds for input_key, kinds in changes.items() if kinds}
    if not own and not changes:
        return {"cause": "unusable"}
    return {"cause": "inputs", "own": own, "inputs": changes}


def _changed_inputs(entry, snapshot):
    """{input: {kind: (recorded, current)}} for an entry's inputs that changed; None if it cannot be read."""
    changes = {}
    try:
        for kind, items in entry["deps"].items():
            for input_key, old in items.items():
                new = snapshot.value(kind, input_key)
                if new != old:
                    changes.setdefault(input_key, {})[kind] = (old, new)
    except (KeyError, AttributeError, TypeError, ValueError):
        return None
    return changes


class _Explainer:
    """Turns the facts recorded by run_checks into a short report: each changed input is described once and
    numbered, each re-checked file is listed once with all of its reasons, and pages at new paths get a guess
    about where they came from (kept apart from the facts)."""

    INPUT_ORDER = ("isfile", "exists", "resolve", "file", "frontmatter", "yaml", "siblings", "wiki")

    def __init__(self, brain, loaded, snapshot, limit=10):
        self.brain, self.loaded, self.snapshot, self.limit = brain, loaded, snapshot, limit
        self.contents, self.inputs, self.went = {}, {}, {}  # went: old page -> where the guess says it went

    # ---- naming things
    def show(self, key):
        path = pathlib.Path(os.path.normpath(key))
        return path.relative_to(self.brain).as_posix() if path.is_relative_to(self.brain) else display_path(self.brain, path)

    def target(self, value):
        return value if str(value).startswith("unresolvable") else self.show(value)

    @staticmethod
    def percent(value):
        return f"{int(round(value * 20)) * 5}%"

    @staticmethod
    def plain(value):
        return json.loads(json.dumps(value, default=str))

    @staticmethod
    def few(items, limit=4):
        return ", ".join(items[:limit]) + (f" and {len(items) - limit} more" if len(items) > limit else "")

    def listed(self, files, indent):
        shown = files if self.limit is None else files[:self.limit]
        out = [f"{indent}{self.name(f)}" for f in shown]
        if len(files) > len(shown):
            out.append(f"{indent}... and {len(files) - len(shown)} more (--verbose lists them all)")
        return out

    def name(self, path):
        return self.show(path) + (" (its last check was not saved)" if str(path) in self.loaded.unsaved else "")

    # ---- changed inputs, each described once
    def ref(self, key, kinds):
        """The number of a changed input in the report, describing it the first time."""
        if key not in self.inputs:
            self.inputs[key] = [None, self.describe(key, kinds), min(self.INPUT_ORDER.index(k) for k in kinds)]
        return key

    def now_at(self, old_hash, key):
        """Where a vanished file's content is now, searching the raw/ tree it was in."""
        root = next((parent for parent in pathlib.Path(key).parents if parent.name == "raw"), pathlib.Path(key).parent)
        if root not in self.contents:
            index = {}
            for n, path in enumerate(brainlib.iter_files(root)):
                if n >= 5000:
                    break
                if path.stat().st_size <= 20_000_000:
                    index.setdefault(digest(path.read_bytes()), path)
            self.contents[root] = index
        found = self.contents[root].get(old_hash)
        return f" (its content is now at {self.show(found)})" if found else ""

    def current(self, kind, key):
        try:
            if kind == "frontmatter":
                return parse_frontmatter(decode(pathlib.Path(key).read_bytes()))
            if kind == "yaml":
                return brainlib.load_yaml(pathlib.Path(key), {}) or {}
            if kind == "wiki":
                return sorted(p.relative_to(key).as_posix() for p in brainlib.wiki_pages(pathlib.Path(key)))
            return sorted(_sibling_names(pathlib.Path(key)))
        except Exception:  # noqa: BLE001 - an explanation must not stop the run
            return None

    def describe(self, key, kinds):
        """One line naming an input and what changed about it."""
        for kind, label in (("frontmatter", f"{self.show(key)} settings"), ("yaml", f"speaker aliases in {self.show(key)}"),
                            ("wiki", "the list of wiki pages"), ("siblings", "the other brains in the workspace")):
            if kind not in kinds:
                continue
            old, new = self.loaded.details.get(kinds[kind][0]), self.current(kind, key)
            if old is None or new is None:
                return f"{label} changed"
            old, new = self.plain(old), self.plain(new)
            if kind == "frontmatter":
                keys = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
                return f"{label}: " + self.few([f"{k} {old.get(k, '(unset)')!r} -> {new.get(k, '(unset)')!r}" for k in keys], 3)
            if kind == "yaml":
                keys = sorted(str(k) for k in set(old) | set(new) if old.get(k) != new.get(k))
                return f"{label}: changed for {self.few(keys)}"
            added, removed = sorted(set(new) - set(old)), sorted(set(old) - set(new))
            if kind == "siblings":
                return f"{label}: " + "; ".join(([f"added {self.few(added)}"] if added else [])
                                                + ([f"removed {self.few(removed)}"] if removed else []))
            counts = ", ".join(f"{len(paths)} {word}" for paths, word in ((added, "added"), (removed, "removed")) if paths)
            return f"{label}: {counts}" + (" (see below)" if self.went or self.removed else "")
        parts = []
        presence = kinds.get("isfile") or kinds.get("exists")
        gone = presence and presence[0] and not presence[1]
        if gone:
            old_hash = kinds.get("file", (None,))[0] or self.recorded_content(key)
            parts.append("no longer exists" + (self.now_at(old_hash, key) if old_hash else ""))
        elif presence:
            parts.append("now exists" if presence[1] else "is no longer a file")
        if "resolve" in kinds:
            old, new = kinds["resolve"]
            here = pathlib.Path(os.path.normpath(key))
            short = lambda value: (pathlib.Path(value).name if not str(value).startswith("unresolvable")  # noqa: E731
                                   and pathlib.Path(value).parent == here.parent else self.target(value))
            if old == str(here):
                parts.append(f"is now a link to {short(new)} (was a regular file)")
            elif new == str(here):
                parts.append(f"is a regular file again (was a link to {short(old)})")
            else:
                verb = "link now points to" if here.is_symlink() else "now resolves to"
                parts.append(f"{verb} {short(new)} (was {short(old)})")
        if "file" in kinds and not gone:
            now = str(kinds["file"][1])
            if re.fullmatch(r"[0-9a-f]{64}", now):
                parts.append("content changed")
            elif "FileNotFoundError" in now:
                parts.append("no longer exists" + (f" ({self.went[key]})" if key in self.went else ""))
            else:
                parts.append("can no longer be read")
        return f"{self.show(key)}: " + "; ".join(parts)

    def recorded_content(self, key):
        for entry in self.loaded.files.values():
            value = entry.get("deps", {}).get("file", {}).get(key) if isinstance(entry, dict) else None
            if value:
                return value
        return None

    # ---- pages at new paths (guesses)
    def prints(self, new_paths, edited):
        """Page prints of the new pages (now) and of the candidate old pages (as cached)."""
        new = {}
        for path in new_paths:
            try:
                new[str(path)] = page_print(path.read_bytes())
            except (OSError, ValueError):
                continue
        listed = {str(f) for f in self.files}
        old = {}
        for key, entry in self.loaded.files.items():
            gone = key not in listed and not pathlib.Path(key).exists()
            if not (isinstance(entry, dict) and (gone or key in edited)):
                continue
            sample = entry.get("sketch") if isinstance(entry.get("sketch"), list) else []
            count = entry.get("lines") if isinstance(entry.get("lines"), int) else len(sample)
            old_print = {"hash": (entry.get("deps", {}).get("file") or {}).get(key), "sketch": sample, "lines": count,
                         "present": False}
            if not gone:  # still there, edited: only the lines that left it can have gone to a new page
                try:
                    now = page_print(pathlib.Path(key).read_bytes())
                except (OSError, ValueError):
                    continue
                left = [value for value in sample if value not in set(now["sketch"])]
                count = len(left) if len(sample) < SKETCH else round(count * len(left) / max(len(sample), 1))
                if count < 2:
                    continue
                old_print = {"hash": None, "sketch": left, "lines": count, "present": True}
            old[key] = old_print
        return new, old

    def also(self, origins):
        """References to changed inputs the old pages depended on (sources, settings), except the page list."""
        refs = []
        for origin in origins:
            entry = self.loaded.files.get(origin)
            changes = _changed_inputs(entry, self.snapshot) if isinstance(entry, dict) else None
            for key, kinds in (changes or {}).items():
                kinds = {k: v for k, v in kinds.items() if k != "wiki" and not (key == origin and k == "file")}
                if kinds:
                    refs.append(self.ref(key, kinds))
        return refs

    def relation_lines(self, new_paths, edited):
        new, old = self.prints(new_paths, edited)
        relations = match_pages(new, old)
        for n, rel in relations.items():  # so that a vanished page, as an input, can say where it went
            if rel["kind"] == "moved":
                self.went[rel["from"]] = f"moved to {self.show(n)}"
            elif rel["kind"] == "split":
                self.went[rel["from"]] = "split into " + " and ".join(self.show(m) for m, _ in rel["parts"])
            elif rel["kind"] == "merged":
                for g, _ in rel["from"]:
                    self.went[g] = f"merged into {self.show(n)}"
        mentioned, out, done = set(), [], set()
        for n in [str(p) for p in new_paths]:
            rel = relations.get(n, {"kind": "new"})
            if n in done:
                continue
            origins = []
            if rel["kind"] == "moved":
                origins = [rel["from"]]
                how = ("content unchanged" if rel["same"] else "edited; body lines unchanged"
                       if self.percent(rel["kept"]) == "100%" else f"edited, about {self.percent(rel['kept'])} of its lines kept")
                line = f"moved    {self.show(n)}  from {self.show(rel['from'])} ({how})"
            elif rel["kind"] == "split":
                origins, parts = [rel["from"]], rel["parts"]
                done.update(m for m, _ in parts)
                remains = ", which remains" if rel["present"] else ""
                line = (f"split    {self.show(rel['from'])}{remains}  into "
                        + " and ".join(f"{self.show(m)} (about {self.percent(s)} of it)" for m, s in parts))
            elif rel["kind"] == "merged":
                origins = [g for g, _ in rel["from"]]
                line = (f"merged   {self.show(n)}  from "
                        + " and ".join(f"{self.show(g)} (about {self.percent(s)} of the result)" for g, s in rel["from"]))
                if rel.get("overlap", 0) >= NOTABLE:
                    line += f"; the merged pages already shared about {self.percent(rel['overlap'])} of their lines"
            elif rel["kind"] == "unclear":
                mentioned.update(g for g, _ in rel["candidates"])
                if rel["same_name"]:
                    options = " or ".join(self.show(g) for g, _ in rel["candidates"])
                    line = f"unclear  {self.show(n)}  same file name as {options}, but the content is largely rewritten"
                else:
                    twins = [m for m in rel.get("twins", []) if relations.get(m, {}).get("kind") == "unclear"]
                    done.update(twins)  # near-duplicates share one line
                    its = "their" if twins else "its"
                    options = " or ".join(f"{self.show(g)} (about {self.percent(s)} of {its} lines)"
                                          for g, s in rel["candidates"])
                    if twins:
                        names = " and ".join(self.show(m) for m in [n] + twins)
                        line = (f"unclear  {names}  have nearly the same content and could come from {options}; "
                                "any of them could be the moved page, the others copies")
                    else:
                        line = f"unclear  {self.show(n)}  could come from {options}"
            else:
                line = f"new      {self.show(n)}"
            mentioned.update(origins)
            refs = self.also(origins)
            if refs:
                line += "; also " + ", ".join(f"{{{ref}}}" for ref in dict.fromkeys(refs))  # numbered later
            unsaved = [p for p in ([n] + [m for m, _ in rel.get("parts", [])]) if p in self.loaded.unsaved]
            if unsaved:
                line += " (last check not saved)"
            out.append(line)
        removed = sorted(g for g, o in old.items() if not o.get("present") and g not in mentioned)
        return out, removed

    # ---- the report
    def lines(self, stats):
        checked, total = stats["checked"], len(stats["checked"]) + len(stats["reused"])
        if not checked:
            return [f"incremental: nothing needed re-checking ({total} results reused)"]
        if self.loaded.note:
            reason = self.loaded.note.removeprefix("ignoring ")
            return [f"incremental: all {len(checked)} files were checked: {reason}"]
        why, self.files = stats["why"], stats["checked"] + stats["reused"]
        in_place = [f for f in checked if why[f]["cause"] == "inputs"]
        moved = [f for f in checked if why[f]["cause"] == "new path"]
        unusable = [f for f in checked if why[f]["cause"] == "unusable"]
        self.removed = []
        relations, removed = self.relation_lines(moved, {str(f) for f in in_place if why[f]["own"]}) if moved else ([], [])
        self.removed = removed
        groups = {}
        for f in in_place:
            refs = tuple(self.ref(key, kinds) for key, kinds in why[f]["inputs"].items())
            groups.setdefault((why[f]["own"], refs), []).append(f)
        for number, key in enumerate(sorted(self.inputs, key=lambda k: (self.inputs[k][2], self.inputs[k][1])), 1):
            self.inputs[key][0] = number
        label = lambda ref: f"[{self.inputs[ref][0]}]"  # noqa: E731
        out = [f"incremental: why {len(checked)} of {total} files were re-checked"]
        if self.inputs:
            out.append("  inputs that changed:")
            out += [f"    [{n}] {text}" for n, text, _ in sorted(self.inputs.values())]
        if groups:
            out.append("  re-checked in place (each file once, with all its reasons):")
            for own, refs in sorted(groups, key=lambda g: (not g[0], sorted(self.inputs[r][0] for r in g[1]))):
                numbers = ", ".join(label(r) for r in sorted(refs, key=lambda r: self.inputs[r][0]))
                out.append("    " + " and ".join(part for part in ("own edit" if own else "", numbers) if part) + ":")
                out += self.listed(groups[own, refs], "      ")
        if relations:
            out.append("  pages at new paths (origin guessed from content; results are never reused on a guess):")
            out += [f"    {line}" for line in relations]
        if removed:
            out.append(f"  removed (no new page matches): {self.few([self.show(g) for g in removed], 8)}")
        if unusable:
            out.append("  cached result unusable:")
            out += self.listed(unusable, "    ")
        return self.resolve_refs(out)

    def resolve_refs(self, out):
        """Replace the {input} placeholders of relation lines with their numbers."""
        resolved = []
        for line in out:
            for key, (number, _, _) in self.inputs.items():
                line = line.replace("{" + key + "}", f"[{number}]")
            resolved.append(line)
        return resolved


def explanation(brain, loaded, snapshot, stats, limit):
    try:
        return _Explainer(brain, loaded, snapshot, limit).lines(stats)
    except Exception as e:  # noqa: BLE001 - the findings matter more than the explanation
        return [f"incremental: could not explain this run ({type(e).__name__}: {e})"]


def default_files(brain):
    """brain.md, every wiki content page and ingest/staging/*.yaml."""
    files = [brain / "brain.md", *sorted(brainlib.wiki_pages(brain)),
             *sorted((brain / "ingest" / "staging").glob("*.yaml"))]
    return [f for f in files if f.name not in ("index.md", "sources-index.md", "hot.md", "log.md")]


def run_checks(brain, files, cache=None, explain=False, explain_all=False):
    """Check files; return (findings, {"checked": [...], "reused": [...], "changed": [...]}).

    With a cache path, reuse the findings of files whose recorded inputs are unchanged and save the rest.
    "changed" lists files that were moved or deleted during the check, or whose inputs changed before the save.
    Their results are not saved.
    With explain, stats also has "explanation": lines saying why each file was re-checked.
    Findings and their order are the same as a full check's."""
    global _contents
    reset_caches()
    _contents = {}
    snapshot = _Snapshot() if cache else None
    header = {"version": CACHE_VERSION, "checker": checker_fingerprint(), "brain": str(brain)} if cache else None
    loaded = _load_cache(cache, header, quiet=explain) if cache else _Loaded()  # --explain says why itself
    entries = loaded.files
    fresh, errors, stats = {}, [], {"checked": [], "reused": [], "changed": [], "why": {}}
    try:
        for f in files:
            if f.is_relative_to(brain / "notes") or f.is_relative_to(brain / "wiki" / "notes"):
                continue
            if not f.is_file():
                errors.append(f"{display_path(brain, f)}: file not found")
                continue
            if snapshot is None:
                (check_staging if f.suffix == ".yaml" else check_page)(brain, f, errors)
                stats["checked"].append(f)
                continue
            entry = entries.get(str(f))
            if _reusable(entry, f, snapshot):
                errors.extend(entry["errors"])
                stats["reused"].append(f)
                continue
            if explain:
                stats["why"][f] = _why(f, entry, loaded, snapshot)
            result = _check_current(brain, f)
            if result is None:  # moved or deleted while it was being checked
                errors.append(f"{display_path(brain, f)}: file not found")
                stats["changed"].append(f)
                continue
            found, deps = result
            fresh[str(f)] = {"errors": found, "deps": deps}
            if str(f) in _contents:  # kept to explain later moves, splits and merges
                content = page_print(_contents[str(f)])
                fresh[str(f)].update(sketch=content["sketch"], lines=content["lines"])
            errors.extend(found)
            stats["checked"].append(f)
    finally:
        _contents = None
        if cache and fresh:  # keep completed results even if a later file raised
            stats["changed"] += [pathlib.Path(key) for key in _save_entries(cache, header, fresh)]
    if explain:
        stats["explanation"] = explanation(brain, loaded, snapshot, stats, None if explain_all else 10)
    return errors, stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    brainlib.add_brain_arg(parser)
    parser.add_argument("files", nargs="*")
    parser.add_argument("--incremental", action="store_true",
                        help="reuse earlier findings for files whose inputs (the file, cited sources, brain.md "
                             "settings, link targets, ...) are unchanged; prints a summary to stderr")
    parser.add_argument("--verbose", action="store_true", help="with --incremental: name the files re-checked")
    parser.add_argument("--explain", action="store_true",
                        help="with --incremental: say why each file was re-checked (its own edit, a move, or which "
                             "input it depends on changed) on stderr")
    parser.add_argument("--cache", type=pathlib.Path,
                        help="incremental cache file (default: <workspace>/.secrets/check-wiki/<brain>.json)")
    args = parser.parse_args()
    if (args.cache or args.verbose or args.explain) and not args.incremental:
        parser.error("--cache, --verbose and --explain require --incremental")
    brain = brainlib.brain_dir(args.brain)
    files = [pathlib.Path(f).resolve() for f in args.files] or default_files(brain)
    cache = (args.cache.resolve() if args.cache else default_cache(brain)) if args.incremental else None
    errors, stats = run_checks(brain, files, cache, explain=args.explain, explain_all=args.verbose)
    hard = [e for e in errors if not e.startswith(WARNING)]
    if errors:
        print("\n".join(hard + [e for e in errors if e.startswith(WARNING)]))
    if not hard:
        print(f"ok: {len(files)} files" + (f" ({len(errors)} warnings)" if errors else ""))
    if cache:
        print(f"incremental: {len(stats['checked'])} checked, {len(stats['reused'])} reused ({cache})", file=sys.stderr)
        if args.verbose:
            print("".join(f"incremental: checked {display_path(brain, f)}\n" for f in stats["checked"]), end="",
                  file=sys.stderr)
        if args.explain:
            print("\n".join(stats["explanation"]), file=sys.stderr)
        if stats["changed"]:
            print(f"incremental: warning: {len(stats['changed'])} files or their sources changed while being checked; "
                  "their results were not cached. Re-run to check the current versions:\n  "
                  + "\n  ".join(display_path(brain, f) for f in stats["changed"]), file=sys.stderr)
    sys.exit(1 if hard else 0)


if __name__ == "__main__":
    main()
