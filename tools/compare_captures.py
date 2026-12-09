"""Compare an older document capture with a newer one before moving citations to it.

Usage: python -X utf8 -I tools/compare_captures.py --workspace <ws> <older-capture> <newer-capture>
       [--brain <brain> ...] [--json]

Captures are paths such as library/<publisher>/raw/doc/<capture>, with or without .md. The command shows what
changed between the captures, then checks every citation of the older capture in brain.md and the wiki pages of
each brain (all brains in the workspace unless --brain is given).

A citation is safe to move only when its quoted text appears in exactly one paragraph of each capture (for an
unquoted citation, the whole cited paragraph), and that paragraph and the paragraphs on each side of it read exactly
the same in both captures. The suggestion must also pass check_wiki. Everything else needs review, with both
passages shown: repeated text, removed text, changed wording, a quote kept in a reworded paragraph, text found only
in another paragraph, a moved paragraph, changed text next to the paragraph, and citations that already fail.

The command changes no files. Exit code 0 when every citation is safe to move, 1 when any needs review, 2 on errors.
"""
import argparse
import dataclasses
import difflib
import json
import pathlib
import re
import sys

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # python -I drops the script dir
import brainlib
import check_wiki
import document_locators
import raw_guard

SIMILAR = 0.6  # paragraphs at least this similar are the same paragraph reworded
SHOWN = 90  # characters of a neighbouring paragraph in the text report; cited paragraphs are shown in full
CANDIDATES = 5  # newer passages shown for repeated text


@dataclasses.dataclass
class Capture:
    path: pathlib.Path
    rel: str  # workspace-relative, without .md, as citations write it
    front: dict
    blocks: list  # (locator, normalised text) as check_wiki sees them


@dataclasses.dataclass
class Finding:
    page: str
    line: int
    at: str
    quote: str | None
    safe: bool
    reason: str
    detail: str = ""
    new_at: str | None = None
    citation: str | None = None
    changes: str = ""  # word changes between the cited paragraph and its reworded counterpart
    older_passage: list = dataclasses.field(default_factory=list)  # [{at, text, cited}] around the cited block
    # Newer passages to compare: role "newer" is what became of the cited paragraph, "match" a paragraph that holds
    # the cited text.
    newer_passages: list = dataclasses.field(default_factory=list)  # [{role, lines: [{at, text, cited}]}]


def load_capture(workspace, value):
    library = brainlib.library_dir(workspace).resolve()
    given = pathlib.Path(value)
    for path in (workspace / given, given):
        path = path if path.suffix == ".md" else path.with_name(path.name + ".md")
        if path.is_file():
            break
    else:
        raise ValueError(f"capture not found: {value}")
    path = path.resolve()
    parts = path.relative_to(library).parts if path.is_relative_to(library) else ()
    if len(parts) < 3 or parts[1] != "raw":
        raise ValueError(f"not a capture under library/<publisher>/raw/: {value}")
    rel = path.relative_to(workspace.resolve()).as_posix()
    front = brainlib.read_frontmatter(path)
    if front.get("method") != "document":
        raise ValueError(f"not a document capture: {rel}")
    raw = library / parts[0] / "raw"
    recorded = (raw_guard.hashes.load(raw_guard.manifest(raw)) or {}).get(path.relative_to(raw).as_posix())
    if not raw_guard.hashes.matches(raw_guard.hashes.file_hashes(path), recorded):
        raise ValueError(f"capture has no matching recorded hash: {rel}. Compare only unedited captures.")
    return Capture(path, rel.removesuffix(".md"), front, check_wiki.index_raw_file(path)["blocks"])


def align(older, newer):
    """Pair older paragraphs with newer ones.

    Returns {older index: (kind, newer index)}, the unpaired older indices (removed) and the unpaired newer
    indices (added). Kinds: same (same text and locator), renumbered (same text, order kept), moved (same text,
    order changed) and reworded (similar text). Only text found once in each capture counts as moved: which of
    several equal table cells went where is a guess.
    """
    old = [text for _, text in older.blocks]
    new = [text for _, text in newer.blocks]
    pairs, removed, added = {}, [], []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            for i, j in zip(range(i1, i2), range(j1, j2)):
                pairs[i] = ("same" if older.blocks[i][0] == newer.blocks[j][0] else "renumbered", j)
        else:
            removed += range(i1, i2)
            added += range(j1, j2)
    for i in list(removed):
        j = next((j for j in added if new[j] == old[i]), None)
        if j is not None and old.count(old[i]) == 1 and new.count(new[j]) == 1:
            pairs[i] = ("moved", j)
            removed.remove(i)
            added.remove(j)
    scored = []
    for i in removed:
        for j in added:
            if old[i] == new[j]:
                continue  # equal text is a repeat, not a rewording
            matcher = difflib.SequenceMatcher(None, old[i], new[j], autojunk=False)
            if matcher.real_quick_ratio() >= SIMILAR and matcher.quick_ratio() >= SIMILAR:
                scored.append((matcher.ratio(), -i, -j))
    for ratio, i, j in sorted(scored, reverse=True):
        i, j = -i, -j
        if ratio >= SIMILAR and i in removed and j in added:
            pairs[i] = ("reworded", j)
            removed.remove(i)
            added.remove(j)
    return pairs, removed, added


def changes(older, newer, pairs, removed, added):
    rows = []
    for i, (kind, j) in sorted(pairs.items()):
        rows.append(dict(kind=kind, old_at=older.blocks[i][0], new_at=newer.blocks[j][0],
                         old_text=older.blocks[i][1], new_text=newer.blocks[j][1]))
    rows += [dict(kind="removed", old_at=older.blocks[i][0], new_at=None, old_text=older.blocks[i][1], new_text=None)
             for i in removed]
    rows += [dict(kind="added", old_at=None, new_at=newer.blocks[j][0], old_text=None, new_text=newer.blocks[j][1])
             for j in added]
    return rows


LINK_TARGET = re.compile(r"\[\[((?:raw/|library/)[^\[\]|#]+?)(?:\|[^\]]*)?\]\]")


def page_citations(brain, rel):
    """Yield (page, line number, citation match, quote, speaker, problem) for citations of rel, and pages listing rel.

    problem is the format error check_wiki reports for that citation (a quote line it can't parse, or a link to rel
    without a valid locator, which has no citation match), or None.
    """
    card = brain / "brain.md"
    for page in [card, *sorted(brainlib.wiki_pages(brain))]:
        if not page.is_file():
            continue
        text = page.read_text(encoding="utf-8")
        head = re.match(r"^---\n(.*?)\n---\n", text, flags=re.S)
        offset = head.end() if head else 0
        try:
            front = (yaml.safe_load(head[1]) or {}) if head else {}
        except yaml.YAMLError:
            front = {}
        sources = front.get("sources") if isinstance(front, dict) else None
        if isinstance(sources, list) and any(str(source).removesuffix(".md") == rel for source in sources):
            yield page, None, None, None, None, None
        for number, line in enumerate(text[offset:].splitlines(), text.count("\n", 0, offset) + 1):
            scan, found = check_wiki.line_citations(line, page == card)
            # A quote line check_wiki can't parse fails as a whole; keep that error with its citations.
            line_problem = next((item for item in found if isinstance(item, str) and item.startswith("quote line")),
                                None)
            for item in found:
                if not isinstance(item, str) and item[0][1].removesuffix(".md") == rel:
                    yield page, number, *item, line_problem
            for link in check_wiki.RAW_LINK.finditer(scan):
                target = LINK_TARGET.match(scan, link.start())
                if (target and target[1].removesuffix(".md") == rel
                        and not check_wiki.CITE.match(scan, link.start())):
                    yield page, number, None, None, None, "raw link without a valid '@ <locator>'"


def cite_errors(brain, capture, at, quote, speaker):
    errors = []
    check_wiki.check_cite(brain, capture.rel, at, quote, "", errors, speaker)
    return [error.removeprefix(": ") for error in errors]


def moved_citation(cite, rel, at):
    # Keep the link's alias and spacing; swap only the capture path and the locator.
    text = cite.string
    rel += ".md" if cite[1].endswith(".md") else ""
    return text[cite.start():cite.start(1)] + rel + text[cite.end(1):cite.start(2)] + at + text[cite.end(2):cite.end()]


def locators(capture, indices):
    return ", ".join(capture.blocks[index][0] for index in indices)


def passage(capture, index):
    """The block at index with the blocks on each side of it."""
    return [dict(at=capture.blocks[k][0], text=capture.blocks[k][1], cited=k == index)
            for k in range(max(0, index - 1), min(len(capture.blocks), index + 2))]


def newer_view(capture, index, role="newer"):
    return dict(role=role, lines=passage(capture, index))


def neighbours(capture, index):
    return tuple(capture.blocks[k][1] if 0 <= k < len(capture.blocks) else None for k in (index - 1, index + 1))


def word_changes(old, new):
    a, b = old.split(), new.split()
    changed = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        before, after = " ".join(a[i1:i2]), " ".join(b[j1:j2])
        if tag == "replace":
            changed.append(f'"{before}" → "{after}"')
        elif tag == "delete":
            changed.append(f'removed "{before}"')
        elif tag == "insert":
            changed.append(f'added "{after}"')
    return "; ".join(changed)


def classify(brain, older, newer, pairs, cite, quote, speaker):
    """Return a Finding's verdict fields for one citation of the older capture."""
    at = document_locators.normalize(cite[2])
    errors = cite_errors(brain, older, at, quote, speaker)
    if errors:
        return dict(safe=False, reason="already fails", detail=errors[0])
    labels = [label for label, _ in older.blocks]
    if at not in labels:  # e.g. "@ page text", which names the whole document rather than one block
        return dict(safe=False, reason="no block",
                    detail=f"'@ {at}' does not name one block of the older capture; compare the citation by hand")
    i = labels.index(at)
    view = dict(older_passage=passage(older, i))
    if quote is None:
        anchor, what = older.blocks[i][1], "the cited paragraph's text"

        def holds(text):
            return text == anchor
    else:
        anchor, what = check_wiki.norm(quote), "the quoted text"

        def holds(text):
            return anchor in text
    if not anchor:
        return dict(safe=False, reason="no text", **view,
                    detail="the cited block holds only a model reading; compare the rendered pages by hand")
    old_hits = [k for k, (_, text) in enumerate(older.blocks) if holds(text)]
    new_hits = [k for k, (_, text) in enumerate(newer.blocks) if holds(text)]
    kind, j = pairs.get(i, ("removed", None))
    reworded = dict(changes=word_changes(older.blocks[i][1], newer.blocks[j][1])) if kind == "reworded" else {}
    if len(old_hits) > 1 or len(new_hits) > 1:
        return dict(safe=False, reason="repeated text", **view,
                    newer_passages=[newer_view(newer, k, "match") for k in new_hits[:CANDIDATES]],
                    detail=(f"{what} appears in {len(old_hits)} paragraphs of the older capture "
                            f"({locators(older, old_hits)}) and {len(new_hits)} of the newer capture "
                            f"({locators(newer, new_hits) or 'none'}), so which one is meant is ambiguous. "
                            "Choose by hand"))
    if not new_hits:
        if kind == "reworded":
            return dict(safe=False, reason="wording changed", **view, **reworded, newer_passages=[newer_view(newer, j)],
                        detail=f"{what} is not in the newer capture; the paragraph was reworded and is now "
                               f"{newer.blocks[j][0]}")
        return dict(safe=False, reason="removed", **view, detail=f"{what} is not in the newer capture")
    hit = new_hits[0]
    if hit != j:
        counterpart = f"is now {newer.blocks[j][0]}, {kind}" if j is not None else "was removed"
        return dict(safe=False, reason="found elsewhere", **view,
                    newer_passages=[newer_view(newer, hit, "match")] + ([newer_view(newer, j)] if j is not None else []),
                    detail=(f"{what} now appears only at {newer.blocks[hit][0]}, a different paragraph; the cited "
                            f"paragraph {counterpart}"))
    new_at = newer.blocks[j][0]
    view["newer_passages"] = [newer_view(newer, j)]
    if kind == "reworded":
        return dict(safe=False, reason="reworded context", **view, **reworded,
                    detail=(f"{what} is still at {new_at}, but the paragraph around it was reworded, which can change "
                            "what the quote means"))
    if kind == "moved":
        return dict(safe=False, reason="moved", **view,
                    detail=f"the paragraph is unchanged but moved to {new_at}; read it in its new place")
    before, after = neighbours(older, i), neighbours(newer, j)
    if before != after:
        side = " and ".join(name for name, old, new in zip(("before", "after"), before, after) if old != new)
        return dict(safe=False, reason="nearby text changed", **view,
                    detail=f"the paragraph is unchanged, but the paragraph {side} it changed, which can change its meaning")
    errors = cite_errors(brain, newer, new_at, quote, speaker)
    if errors:
        return dict(safe=False, reason="check fails", **view, detail=errors[0])
    return dict(safe=True, reason="unchanged" if kind == "same" else "renumbered", new_at=new_at)


def compare(workspace, older, newer, brains):
    pairs, removed, added = align(older, newer)
    findings, listing = [], []
    for brain in brains:
        for page, line, cite, quote, speaker, problem in page_citations(brain, older.rel):
            name = page.relative_to(workspace).as_posix()
            if line is None:
                listing.append(name)
                continue
            at = cite[2] if cite else "?"
            if problem:
                findings.append(Finding(name, line, at, quote, safe=False, reason="already fails", detail=problem))
                continue
            verdict = classify(brain, older, newer, pairs, cite, quote, speaker)
            citation = moved_citation(cite, newer.rel, verdict["new_at"]) if verdict["safe"] else None
            findings.append(Finding(name, line, at, quote, citation=citation, **verdict))
    return changes(older, newer, pairs, removed, added), findings, listing


def short(text):
    return text if len(text) <= SHOWN else text[:SHOWN - 1].rstrip() + "…"


def describe(capture):
    front = capture.front
    return (f"{capture.rel}\n  source {front.get('source_id')}, parser {front.get('parser')}, captured "
            f"{front.get('captured')}, {len(capture.blocks)} blocks")


def report(older, newer, rows, findings, listing):
    out = [f"Older capture: {describe(older)}", f"Newer capture: {describe(newer)}", "", "What changed"]
    same = [row for row in rows if row["kind"] == "same"]
    renumbered = [row for row in rows if row["kind"] == "renumbered"]
    out.append(f"  unchanged   {len(same)} blocks at the same locator")
    if renumbered:
        shown = ", ".join(f"{row['old_at']}→{row['new_at']}" for row in renumbered[:8])
        more = f", and {len(renumbered) - 8} more" if len(renumbered) > 8 else ""
        out.append(f"  renumbered  {len(renumbered)} blocks with the same text: {shown}{more}")
    for kind in ("moved", "reworded", "removed", "added"):
        for row in (row for row in rows if row["kind"] == kind):
            if kind in ("moved", "reworded"):
                out.append(f"  {kind:<10}  {row['old_at']} → {row['new_at']}  {short(row['old_text'])}")
                if kind == "reworded":
                    out.append(f"              now: {short(row['new_text'])}")
            else:
                at, text = (row["old_at"], row["old_text"]) if kind == "removed" else (row["new_at"], row["new_text"])
                out.append(f"  {kind:<10}  {at}  {short(text)}")
    safe = sum(finding.safe for finding in findings)
    pages = sorted({finding.page for finding in findings} | set(listing))
    out += ["", f"Citations of the older capture: {len(findings)} in {len(pages)} pages. "
                f"{safe} safe to move, {len(findings) - safe} need review."]
    reasons = {}
    for finding in findings:
        if not finding.safe:
            reasons[finding.reason] = reasons.get(finding.reason, 0) + 1
    if reasons:
        out.append("Needs review: " + ", ".join(f"{count} {reason}" for reason, count in
                                                sorted(reasons.items(), key=lambda item: (-item[1], item[0]))) + ".")
    out.append("Safe means the cited text appears once in each capture, and the cited paragraph and the paragraphs on "
               "each side of it read the same in both.")
    for page in pages:
        out += ["", page + ("  (its sources list the older capture)" if page in listing else "")]
        for finding in sorted((f for f in findings if f.page == page), key=lambda f: f.line):
            cited = f'"{short(finding.quote)}"' if finding.quote is not None else "claim without a quote"
            if finding.safe:
                out.append(f"  line {finding.line:<4} safe to move   {finding.at} → {finding.new_at} ({finding.reason})  "
                           f"{cited}")
                out.append(f"            use: ({finding.citation})")
            else:
                out.append(f"  line {finding.line:<4} NEEDS REVIEW   {finding.at}  {finding.reason}  {cited}")
                out.append(f"            {finding.detail}")
                if finding.changes:
                    out.append(f"            changed: {finding.changes}")
                out += show_passage("older", finding.older_passage)
                for view in finding.newer_passages:
                    out += show_passage(view["role"], view["lines"])
                if finding.older_passage and not finding.newer_passages:
                    out.append("            newer   (no matching paragraph)")
    return "\n".join(out)


def show_passage(name, view):
    lines = []
    for row in view:
        text = row["text"] if row["cited"] else short(row["text"])
        lines.append(f"            {name if not lines else '':<6}{'>' if row['cited'] else ' '} {row['at']:<5} {text}")
    return lines


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    brainlib.add_workspace_arg(ap)
    ap.add_argument("older", help="older capture, such as library/<publisher>/raw/doc/<capture>")
    ap.add_argument("newer", help="newer capture to move citations to")
    ap.add_argument("--brain", action="append", default=[], help="check only this brain (repeatable)")
    ap.add_argument("--json", action="store_true", help="print the comparison as JSON")
    args = ap.parse_args()
    workspace = brainlib.workspace_dir(args.workspace)
    try:
        older, newer = load_capture(workspace, args.older), load_capture(workspace, args.newer)
        if older.path == newer.path:
            raise ValueError("the older and newer captures are the same file")
        brains = ([brainlib.brain_dir(brain) for brain in args.brain] if args.brain
                  else sorted(path.parent for path in workspace.glob("*/brain.md")))
        rows, findings, listing = compare(workspace, older, newer, brains)
    except (OSError, ValueError) as exc:
        ap.exit(2, f"{exc}\n")
    if args.json:
        print(json.dumps({
            "older": older.rel, "newer": newer.rel, "changes": rows,
            "citations": [dataclasses.asdict(finding) for finding in findings],
            "pages_listing_older": listing,
            "summary": {"safe": sum(f.safe for f in findings), "review": sum(not f.safe for f in findings)},
        }, ensure_ascii=False, indent=2))
    else:
        print(report(older, newer, rows, findings, listing))
    sys.exit(1 if any(not finding.safe for finding in findings) else 0)


if __name__ == "__main__":
    main()
