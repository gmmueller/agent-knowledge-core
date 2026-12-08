"""Pool ingest staging files by concept, apply a slug map, and write per-concept bundles for page writers.

Usage:
  python -I tools/merge_staging.py --brain <brain-folder> survey          # concept table to stdout
  python -I tools/merge_staging.py --brain <brain-folder> bundles         # write <brain>/ingest/bundles/<slug>.yaml
  python -I tools/merge_staging.py --brain <brain-folder> preview [--diff]  # show added/changed/removed bundles, save a plan
  python -I tools/merge_staging.py --brain <brain-folder> apply --plan ID   # write exactly the previewed plan

Reads <brain>/ingest/staging/*.yaml and the optional <brain>/ingest/slug-map.yaml ({old-slug: canonical-slug}).
A bundle holds every point, quote and voice line about one canonical concept, each tagged with the lesson id and
presenter, plus the count of distinct lessons (rules: 1 lesson = bench, 2+ = active). Entries also carry `date` (the raw
file's published/created date, when it has one) and the worker's `freshness` tag (evergreen | tool-version), if given.
Concept slugs must be plain file names (brainlib.slug_problem) that stay distinct on case-insensitive Windows and
macOS (brainlib.name_key); `bundles` refuses to run while any is not.
`bundles` replaces the previous set all-or-nothing: a failed or interrupted run leaves the last complete set in place,
and overlapping runs take turns (brainlib.rebuild_dir).
"""
import argparse
import collections
import os
import pathlib
import re
import sys

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # python -I drops the script dir
import brainlib
import bundle_plan


_dates: dict = {}


def raw_date(brain: pathlib.Path, raw: str) -> str | None:
    """Content date of a raw file: `published`, else a thread's `created`, else `lesson_updated` (YYYY-MM-DD)."""
    key = (brain, raw)
    if key not in _dates:
        p = brain / (raw + ".md")
        fm = {}
        if p.exists():
            m = re.match(r"^---\n(.*?)\n---", p.read_text(encoding="utf-8"), re.S)
            fm = (yaml.safe_load(m.group(1)) or {}) if m else {}
        d = fm.get("published") or fm.get("created") or fm.get("lesson_updated")
        _dates[key] = str(d)[:10] if d and str(d) != "unknown" else None
    return _dates[key]


def lesson_of(raw: str, raw_to_lesson: dict) -> str:
    return raw_to_lesson.get(re.sub(r"\.md$", "", raw), raw)


def staging_files(brain: pathlib.Path) -> list[pathlib.Path]:
    return sorted((brain / "ingest" / "staging").glob("*.yaml"))


def load(brain: pathlib.Path):
    slug_map = {}
    sm = brain / "ingest" / "slug-map.yaml"
    if sm.exists():
        slug_map = yaml.safe_load(sm.read_text(encoding="utf-8")) or {}
    raw_to_lesson = {}  # batches.yaml plus incremental batches-<date>.yaml files
    for bp in sorted((brain / "ingest").glob("batches*.yaml")):
        for b in (yaml.safe_load(bp.read_text(encoding="utf-8")) or {}).values():
            raw_to_lesson.update({re.sub(r"\.md$", "", it["raw"]): it["id"] for it in b["items"]})
    presenters, concepts, voice, conflicts = {}, collections.defaultdict(lambda: {
        "types": collections.Counter(), "names": collections.Counter(), "aliases": set(), "summaries": [],
        "points": [], "quotes": [], "batches": set(), "orig_slugs": set()}), [], []
    for f in staging_files(brain):
        data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        for l in data.get("lessons") or []:
            presenters[l["id"]] = l.get("presenter") or l.get("speakers") or "unknown"
        for c in data.get("concepts") or []:
            original = brainlib.slug_key(c.get("slug"))
            slug = slug_map.get(original, original)
            k = concepts[slug]
            k["types"][c.get("type")] += 1
            k["names"][c.get("name")] += 1
            k["aliases"].update(a for a in c.get("aliases") or [] if a)
            k["batches"].add(f.stem)
            k["orig_slugs"].add(original)
            if c.get("summary"):
                k["summaries"].append({"batch": f.stem, "text": c["summary"]})
            for kind in ("points", "quotes"):
                for it in c.get(kind) or []:
                    cite = it.get("cite") or {}
                    raw = re.sub(r"\.md$", "", str(cite.get("raw", "")))
                    entry = {"text": it.get("text"), "raw": raw, "at": str(cite.get("at")),
                             "lesson": lesson_of(raw, raw_to_lesson), "batch": f.stem}
                    if it.get("speaker"):
                        entry["speaker"] = it["speaker"]
                    if it.get("freshness"):
                        entry["freshness"] = it["freshness"]
                    if raw_date(brain, raw):
                        entry["date"] = raw_date(brain, raw)
                    k[kind].append(entry)
        for v in data.get("voice") or []:
            cite = v.get("cite") or {}
            raw = re.sub(r"\.md$", "", str(cite.get("raw", "")))
            voice.append({"text": v.get("text"), "raw": raw, "at": str(cite.get("at")), "note": v.get("note"),
                          "lesson": lesson_of(raw, raw_to_lesson), "batch": f.stem})
        for c in data.get("conflicts") or []:
            conflicts.append({**c, "batch": f.stem})
    return concepts, voice, conflicts, presenters


def origins(concepts: dict) -> dict:
    """{final slug: where it came from}, for checking bundle file names."""
    return {slug: brainlib.slug_origin(slug, k["batches"], k["orig_slugs"]) for slug, k in concepts.items()}


def dump(data) -> bytes:
    """Platform line endings, as this tool has always written bundles."""
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=200).replace("\n", os.linesep).encode("utf-8")


def render(brain: pathlib.Path) -> bundle_plan.Rendered:
    """The exact files a rebuild writes: one bundle per concept, then _voice.yaml and _conflicts.yaml."""
    concepts, voice, conflicts, presenters = load(brain)
    files = {}
    for slug, k in concepts.items():
        lessons = sorted({p["lesson"] for p in k["points"] + k["quotes"]})
        for it in k["points"] + k["quotes"]:
            it["presenter"] = presenters.get(it["lesson"], "unknown")
        files[f"{slug}.yaml"] = dump({
            "slug": slug,
            "type": k["types"].most_common(1)[0][0],
            "names": [n for n, _ in k["names"].most_common()],
            "aliases": sorted(k["aliases"]),
            "lessons": lessons,
            "status": ("active" if len(lessons) >= 2 else "bench") if k["types"].most_common(1)[0][0] == "rule" else None,
            "summaries": k["summaries"],
            "points": k["points"],
            "quotes": k["quotes"],
        })
    files["_voice.yaml"] = dump(voice)
    files["_conflicts.yaml"] = dump(conflicts)
    return bundle_plan.Rendered(files, origins(concepts), f"wrote {len(concepts)} bundles, _voice.yaml ({len(voice)}), "
                                                         f"_conflicts.yaml ({len(conflicts)})")


TOOL = bundle_plan.Tool("merge_staging.py", render, staging_files)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    brainlib.add_brain_arg(ap)
    ap.add_argument("mode", choices=("survey", *bundle_plan.MODES))
    bundle_plan.add_args(ap)
    args = ap.parse_args()
    brain = brainlib.brain_dir(args.brain)
    if args.mode == "survey":
        concepts, voice, conflicts, presenters = load(brain)
        kept = [p.name for p in brainlib.carried_over(brain / "ingest" / "bundles")]
        if report := brainlib.slug_report("merge_staging.py", origins(concepts), brainlib.SLUGS_WILL_REFUSE, kept):
            print(report, file=sys.stderr)
        rows = []
        for slug, k in concepts.items():
            if brainlib.slug_problem(slug):
                continue
            lessons = {p["lesson"] for p in k["points"] + k["quotes"]}
            rows.append((slug, k["types"].most_common(1)[0][0], len(lessons), len(k["points"]), len(k["quotes"]),
                         "".join(sorted(k["batches"])), ",".join(sorted(k["orig_slugs"] - {slug}))))
        for r in sorted(rows, key=lambda r: (r[1], -r[2])):
            print(f"{r[1]:9} {r[0]:55} lessons={r[2]:3} pts={r[3]:3} q={r[4]:3} batches={r[5]} {('merged:' + r[6]) if r[6] else ''}")
        print(f"\n{len(rows)} concepts, {len(voice)} voice lines, {len(conflicts)} conflicts")
        return
    bundle_plan.run(TOOL, ap, args, brain)


if __name__ == "__main__":
    main()
