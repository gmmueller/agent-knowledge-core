"""Write, preview and apply a merge tool's bundle set (shared by merge_topic.py and merge_staging.py).

  bundles          rebuild ingest/bundles/ now (all-or-nothing; brainlib.rebuild_dir)
  preview [--diff] show which bundle files would be added, changed or removed; write nothing to bundles/, save the
                   plan to ingest/bundles-plan.yaml and print its id
  apply --plan ID  write exactly the previewed set, then keep the plan marked `applied`. Refused, leaving bundles/
                   untouched, when ID isn't the saved plan, when staging, ingest/slug-map.yaml or bundles/ changed
                   since the preview, or when the rebuild would no longer produce byte-for-byte what the preview
                   promised (another input such as brain.md, raw files or wiki/rules pages changed). Preview again in
                   each case. Success is reported only once bundles/ holds exactly the reviewed files. Running it
                   again (e.g. after an interruption) finishes the job, or reports that bundles/ already matches.

A plan holds SHA-256 fingerprints of the inputs (each staging file, the slug map, every file in bundles/) and of
each file the rebuild will write; the plan id is a hash of those, so the same inputs always give the same id.
"""
from __future__ import annotations

import collections
import datetime
import difflib
import hashlib
import json
import pathlib
import sys
from typing import Callable, NamedTuple

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import brainlib

PLAN_FILE = "bundles-plan.yaml"
MODES = ("bundles", "preview", "apply")
OTHER_INPUTS = "brain.md, raw or library files, wiki/rules pages, ingest/batches*.yaml"


class Rendered(NamedTuple):
    files: dict      # file name in bundles/ -> exact bytes to write (bundles and pooled _*.yaml files)
    origins: dict    # final concept slug -> where it came from (for slug checks)
    message: str     # the tool's usual "wrote ..." line


class Tool(NamedTuple):
    name: str                                            # e.g. "merge_topic.py"
    render: Callable[[pathlib.Path], Rendered]           # build the full set from the brain's current inputs
    staging: Callable[[pathlib.Path], list]              # the staging files render reads


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def folder_digests(folder: pathlib.Path) -> dict:
    """Every file under folder (hidden ones included) -> digest."""
    if not folder.is_dir():
        return {}
    return {p.relative_to(folder).as_posix(): digest(p.read_bytes()) for p in sorted(folder.rglob("*")) if p.is_file()}


def fingerprint(brain: pathlib.Path, tool: Tool, bundles_folder: pathlib.Path) -> dict:
    slug_map = brain / "ingest" / "slug-map.yaml"
    return {"staging": {f.name: digest(f.read_bytes()) for f in tool.staging(brain)},
            "slug-map": digest(slug_map.read_bytes()) if slug_map.is_file() else None,
            "bundles": folder_digests(bundles_folder)}


def drift(before: dict, now: dict) -> list[str]:
    """What changed between two fingerprints, one line per file."""
    lines = []
    for group, label in (("staging", "ingest/staging/"), ("bundles", "ingest/bundles/")):
        old, new = before.get(group) or {}, now.get(group) or {}
        lines += [f"{label}{name} was added" for name in sorted(new.keys() - old.keys())]
        lines += [f"{label}{name} was removed" for name in sorted(old.keys() - new.keys())]
        lines += [f"{label}{name} was edited" for name in sorted(old.keys() & new.keys()) if old[name] != new[name]]
    old, new = before.get("slug-map"), now.get("slug-map")
    if old != new:
        lines.append("ingest/slug-map.yaml was " + ("added" if old is None else "removed" if new is None else "edited"))
    return lines


def plain_file(folder: pathlib.Path, name: str) -> pathlib.Path:
    """folder/name, refusing anything that isn't a single file name directly inside folder."""
    path = folder / name
    if (pathlib.PurePosixPath(name).name != name or "\\" in name or ":" in name or name in ("", ".", "..")
            or path.resolve().parent != folder.resolve()):
        raise ValueError(f"refusing to write {name!r}: not a plain file name inside {folder}")
    return path


def write(folder: pathlib.Path, files: dict) -> None:
    for name, data in files.items():
        plain_file(folder, name).write_bytes(data)


def check_slugs(tool: Tool, rendered: Rendered, kept, outcome: str) -> None:
    if report := brainlib.slug_report(tool.name, rendered.origins, outcome, kept):
        raise SystemExit(report)


def order(name: str):
    return name.startswith("_"), name.casefold(), name


def summarize(data: bytes) -> str:
    """One line about a bundle file: its type and evidence counts, or its entry count."""
    try:
        value = yaml.safe_load(data)
    except yaml.YAMLError:
        return "unreadable YAML"
    if isinstance(value, list):
        return f"{len(value)} entr{'y' if len(value) == 1 else 'ies'}"
    if not isinstance(value, dict):
        return ""
    parts = [str(value["type"])] if value.get("type") else []
    parts += [f"{len(value.get(k) or [])} {k if len(value.get(k) or []) != 1 else k[:-1]}"
              for k in ("points", "quotes") if k in value]
    parts += [f"status {value['status']}"] if value.get("status") else []
    return ", ".join(parts)


def list_change(key: str, old: list, new: list) -> str:
    """e.g. "points 6 -> 8 (+2)", "aliases 2 -> 2 (+1 -1)", "points: 5 edited (evidence added)", "quotes reordered"."""
    def canon(entry):
        return json.dumps(entry, sort_keys=True, default=str)

    came = collections.Counter(map(canon, new)) - collections.Counter(map(canon, old))
    gone = collections.Counter(map(canon, old)) - collections.Counter(map(canon, new))
    if not came and not gone:
        return f"{key} reordered"
    pairs = list(zip(old, new))
    if len(old) == len(new) and all(isinstance(x, dict) and isinstance(y, dict) for x, y in pairs):
        edited = [(x, y) for x, y in pairs if x != y]  # same entries, fields edited in place
        fields = collections.Counter()
        for x, y in edited:
            fields.update(f"{f} added" if f not in x else f"{f} removed" if f not in y else f"{f} changed"
                          for f in {**x, **y} if f not in x or f not in y or x[f] != y[f])
        detail = ", ".join(name for name, _ in fields.most_common(3)) + (" ..." if len(fields) > 3 else "")
        return f"{key}: {len(edited)} edited ({detail})"
    moves = " ".join(f"{sign}{sum(c.values())}" for sign, c in (("+", came), ("-", gone)) if c)
    return f"{key} {len(old)} -> {len(new)} ({moves})"


def describe(old: bytes, new: bytes) -> str:
    """What differs between two versions of one bundle file, field by field."""
    try:
        a, b = yaml.safe_load(old), yaml.safe_load(new)
    except yaml.YAMLError:
        return "replaces unreadable YAML"
    if isinstance(a, list) and isinstance(b, list):
        return list_change("entries", a, b)
    if not (isinstance(a, dict) and isinstance(b, dict)):
        return "content changed"
    parts = []
    for key in [*b, *(k for k in a if k not in b)]:
        va, vb = a.get(key), b.get(key)
        if va == vb:
            continue
        if isinstance(va, list) or isinstance(vb, list):
            parts.append(list_change(key, va if isinstance(va, list) else [], vb if isinstance(vb, list) else []))
        elif isinstance(va, dict) or isinstance(vb, dict):
            parts.append(f"{key} changed")
        else:
            parts.append(f"{key} {va} -> {vb}")
    return ", ".join(parts) or "formatting only"


def plan_changes(current: dict, files: dict) -> dict:
    """current: the files a rebuild replaces -> bytes; files: the new set. Names sorted for review."""
    return {"added": sorted(files.keys() - current.keys(), key=order),
            "changed": sorted((n for n in files.keys() & current.keys() if files[n] != current[n]), key=order),
            "removed": sorted(current.keys() - files.keys(), key=order),
            "unchanged": sorted((n for n in files.keys() & current.keys() if files[n] == current[n]), key=order)}


def plan_id(tool: Tool, inputs: dict, outputs: dict) -> str:
    canonical = json.dumps({"tool": tool.name, "inputs": inputs, "outputs": outputs}, sort_keys=True)
    return digest(canonical.encode("utf-8"))[:12]


def show_preview(tool, brain_arg, plan, current, files, kept, show_diff) -> None:
    changes = plan["changes"]
    inputs = plan["inputs"]
    print(f"{tool.name} preview of ingest/bundles/ (plan {plan['plan']})")
    print(f"  from {len(inputs['staging'])} staging files, "
          f"{'ingest/slug-map.yaml' if inputs['slug-map'] else 'no slug map'}, "
          f"{len(inputs['bundles'])} files now in bundles/")
    width = max([len(n) for key in ("added", "changed", "removed") for n in changes[key]] + [20])
    for key, detail in (("added", lambda n: summarize(files[n])), ("changed", lambda n: describe(current[n], files[n])),
                        ("removed", lambda n: summarize(current[n]))):
        names = changes[key]
        print(f"\n  {key} ({len(names)})")
        for name in names:
            print(f"    {name:{width}}  {detail(name)}".rstrip())
    print(f"\n  unchanged ({len(changes['unchanged'])})")
    if kept:
        print(f"  kept as is, not bundles ({len(kept)}): {', '.join(kept)}")
    if show_diff:
        for name in [*changes["added"], *changes["changed"], *changes["removed"]]:
            old = current.get(name, b"").decode("utf-8", "replace").splitlines(keepends=True)
            new = files.get(name, b"").decode("utf-8", "replace").splitlines(keepends=True)
            sys.stdout.writelines(difflib.unified_diff(old, new, f"a/bundles/{name}" if name in current else "/dev/null",
                                                       f"b/bundles/{name}" if name in files else "/dev/null"))
    print(f"\nNothing was written to ingest/bundles/. Plan saved to ingest/{PLAN_FILE}. To write exactly this:")
    print(f"  python -X utf8 -I tools/{tool.name} --brain {brain_arg} apply --plan {plan['plan']}")


def preview(tool: Tool, brain: pathlib.Path, brain_arg: str, show_diff: bool = False) -> None:
    out = brain / "ingest" / "bundles"
    plan_path = brain / "ingest" / PLAN_FILE
    with brainlib.rebuild_lock(out):  # no rebuild can publish while we compare against bundles/
        with brainlib.reading_dir(out) as live:
            inputs = fingerprint(brain, tool, live)
            kept = [p.name for p in brainlib.carried_over(live)]
            current = {p.name: p.read_bytes() for p in (sorted(live.iterdir()) if live.is_dir() else [])
                       if p.name not in kept and p.is_file()}
        plan_path.unlink(missing_ok=True)  # a new preview always supersedes the saved plan
        rendered = tool.render(brain)
        check_slugs(tool, rendered, kept, "No plan was saved; ingest/bundles/ is unchanged.")
        with brainlib.reading_dir(out) as live:
            if changed := drift(inputs, fingerprint(brain, tool, live)):
                raise SystemExit(f"{tool.name}: inputs changed while previewing; no plan was saved. "
                                 "Preview again.\n" + "\n".join(f"  {line}" for line in changed))
        outputs = {name: digest(data) for name, data in rendered.files.items()}
        changes = plan_changes(current, rendered.files)
        # bundles/ once applied: the files a rebuild keeps, plus the new set.
        result = {**{rel: d for rel, d in inputs["bundles"].items() if rel not in current}, **outputs}
        plan = {"plan": plan_id(tool, inputs, outputs), "tool": tool.name, "previewed": now(),
                "changes": changes, "inputs": inputs, "outputs": outputs, "result": result}
        if not any(changes[k] for k in ("added", "changed", "removed")):
            print(f"{tool.name}: ingest/bundles/ is already up to date ({len(changes['unchanged'])} files); "
                  "nothing to apply, no plan saved.")
            return
        brainlib.atomic_write(plan_path, yaml.safe_dump(plan, sort_keys=False, allow_unicode=True, width=120))
    show_preview(tool, brain_arg, plan, current, rendered.files, kept, show_diff)


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def record_applied(plan_path: pathlib.Path, plan: dict) -> None:
    """Keep the plan as a receipt, so a retry after any interruption can tell what happened."""
    plan["applied"] = now()
    brainlib.atomic_write(plan_path, yaml.safe_dump(plan, sort_keys=False, allow_unicode=True, width=120))


def counts(plan: dict) -> str:
    return ", ".join(f"{len(plan['changes'][k])} {k}" for k in ("added", "changed", "removed", "unchanged"))


def already_live(tool: Tool, plan_path: pathlib.Path, plan: dict, current: dict, brain_arg: str) -> None:
    """bundles/ already holds exactly what plan promised: say so (recording it if needed) without writing bundles."""
    wanted = plan["plan"]
    if plan.get("applied"):
        print(f"plan {wanted} was already applied at {plan['applied']}; ingest/bundles/ still holds exactly the "
              "reviewed files. Nothing was written.")
    else:
        record_applied(plan_path, plan)
        print(f"plan {wanted} is already live: ingest/bundles/ holds exactly the reviewed files ({counts(plan)}). "
              "An earlier apply published it but stopped before recording that (or an identical rebuild ran); "
              "recorded it as applied now. Nothing was written.")
    newer = drift({"staging": plan["inputs"]["staging"], "slug-map": plan["inputs"]["slug-map"]},
                  {"staging": current["staging"], "slug-map": current["slug-map"]})
    if newer:
        print(f"note: since the preview {'; '.join(newer)}. Preview again to include that: "
              f"python -X utf8 -I tools/{tool.name} --brain {brain_arg} preview")


def apply(tool: Tool, brain: pathlib.Path, brain_arg: str, wanted: str) -> None:
    """Write plan `wanted`. Success is reported only once its files are live and match it; the plan is then kept,
    marked applied. A retry after any interruption either finishes the job or recognizes it was already done."""
    out = (brain / "ingest" / "bundles").resolve()
    plan_path = brain / "ingest" / PLAN_FILE
    again = f"Preview again: python -X utf8 -I tools/{tool.name} --brain {brain_arg} preview"
    # Held until the plan is recorded: no preview can replace the plan, and no rebuild can touch bundles/, meanwhile.
    with brainlib.rebuild_lock(out):
        for note in brainlib.recover_dir(out):
            print(note, file=sys.stderr)
        plan = brainlib.load_yaml(plan_path)
        if not isinstance(plan, dict) or not plan.get("plan"):
            raise SystemExit(f"{tool.name}: no saved plan in ingest/{PLAN_FILE}; ingest/bundles/ is unchanged. "
                             + again)
        if plan["plan"] != wanted or plan.get("tool") != tool.name:
            raise SystemExit(f"{tool.name}: the saved plan is {plan['plan']} from {plan.get('tool')} "
                             f"(previewed {plan.get('previewed')}), not {wanted}; ingest/bundles/ is unchanged. "
                             "A newer preview replaces the saved plan: review its output and apply its id. " + again)
        if not isinstance(plan.get("result"), dict):
            raise SystemExit(f"{tool.name}: plan {wanted} was saved by an older version; ingest/bundles/ is "
                             f"unchanged. {again}")
        current = fingerprint(brain, tool, out)
        if current["bundles"] == plan["result"]:
            already_live(tool, plan_path, plan, current, brain_arg)
            return
        if plan.get("applied"):
            changed = drift({"bundles": plan["result"]}, {"bundles": current["bundles"]})
            raise SystemExit(f"{tool.name}: plan {wanted} was applied at {plan['applied']}, but ingest/bundles/ "
                             "has changed since:\n" + "\n".join(f"  {line}" for line in changed) + f"\n{again}")
        if changed := drift(plan["inputs"], current):
            raise SystemExit(f"{tool.name}: plan {wanted} is out of date; ingest/bundles/ is unchanged. "
                             "Since the preview:\n" + "\n".join(f"  {line}" for line in changed) + f"\n{again}")
        with brainlib.replace_dir(out) as fresh:
            rendered = tool.render(brain)
            check_slugs(tool, rendered, [p.name for p in fresh.iterdir()],
                        "Nothing was written; ingest/bundles/ is unchanged.")
            outputs = {name: digest(data) for name, data in rendered.files.items()}
            if outputs != plan["outputs"]:
                differ = sorted(n for n in outputs.keys() | plan["outputs"].keys()
                                if outputs.get(n) != plan["outputs"].get(n))
                raise SystemExit(f"{tool.name}: plan {wanted} no longer matches what the rebuild would write "
                                 f"({', '.join(differ[:5])}{' ...' if len(differ) > 5 else ''}); something else the "
                                 f"merge reads changed ({OTHER_INPUTS}). ingest/bundles/ is unchanged. {again}")
            write(fresh, rendered.files)
        # Published (replace_dir exited cleanly). Check the live folder itself before recording or reporting success.
        if (live := folder_digests(out)) != plan["result"]:
            off = drift({"bundles": plan["result"]}, {"bundles": live})
            raise SystemExit(f"{tool.name}: published plan {wanted}, but ingest/bundles/ doesn't hold exactly the "
                             "reviewed files:\n" + "\n".join(f"  {line}" for line in off) +
                             f"\nThe plan is kept, not marked applied. {again}")
        record_applied(plan_path, plan)
    print(f"applied plan {wanted}: {counts(plan)}")
    print(rendered.message)


def rebuild(tool: Tool, brain: pathlib.Path) -> None:
    """`bundles`: rebuild now, no preview."""
    out = brain / "ingest" / "bundles"
    with brainlib.rebuild_dir(out) as fresh:
        rendered = tool.render(brain)
        # Checked before anything is written; the previous bundles stay as they are.
        check_slugs(tool, rendered, [p.name for p in fresh.iterdir()], brainlib.SLUGS_REFUSED)
        write(fresh, rendered.files)
    print(rendered.message)


def add_args(ap) -> None:
    ap.add_argument("--plan", metavar="ID", help="apply: the plan id printed by preview")
    ap.add_argument("--diff", action="store_true", help="preview: also print a unified diff of every change")


def run(tool: Tool, ap, args, brain: pathlib.Path) -> None:
    if args.mode == "apply" and not args.plan:
        ap.error("apply needs --plan ID (printed by preview)")
    if args.plan and args.mode != "apply":
        ap.error("--plan only goes with apply")
    if args.diff and args.mode != "preview":
        ap.error("--diff only goes with preview")
    if args.mode == "preview":
        preview(tool, brain, args.brain, args.diff)
    elif args.mode == "apply":
        apply(tool, brain, args.brain, args.plan)
    else:
        rebuild(tool, brain)
