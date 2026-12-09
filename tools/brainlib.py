"""Shared helpers for Agent Knowledge Core tools: locating a brain, reading its files and its config.

A **brain** is a folder holding `brain.md`, `sources.yaml`, `raw/`, `wiki/` and optionally `crawl.yaml`.
A **workspace** is the (private) folder that holds one or more brains; it also holds `.secrets/`
(browser profiles, caches) and is never published. Tools take `--brain <path-to-brain-folder>`.

Import from a tool with:
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))  # python -I drops the script dir
    import brainlib
"""
from __future__ import annotations

import argparse
import collections
from contextlib import contextmanager
import io
import os
import pathlib
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid

import yaml

FRONTMATTER = re.compile(r"^---\n(.*?)\n---\n", re.S)


def brain_dir(path: str | pathlib.Path) -> pathlib.Path:
    """Resolve and validate a brain folder (must contain brain.md)."""
    p = pathlib.Path(path).expanduser().resolve()
    if not (p / "brain.md").exists():
        raise SystemExit(f"not a brain folder (no brain.md): {p}")
    return p


def add_brain_arg(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--brain", required=True, help="path to the brain folder (contains brain.md)")


def workspace(brain: pathlib.Path) -> pathlib.Path:
    """The folder that holds the brain (and .secrets/)."""
    return brain.parent


def workspace_dir(path: str | pathlib.Path) -> pathlib.Path:
    """Resolve and validate a workspace folder (holds brains and/or the shared library/)."""
    p = pathlib.Path(path).expanduser().resolve()
    if not p.is_dir() or not ((p / "library").is_dir() or any(p.glob("*/brain.md"))):
        raise SystemExit(f"not a workspace (no library/ and no brain folders): {p}")
    return p


def add_workspace_arg(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("--workspace", required=True, help="path to the private workspace (holds library/ and the brains)")


def library_dir(ws: pathlib.Path) -> pathlib.Path:
    """<workspace>/library: shared expert sources for topic brains (docs/library.md)."""
    return ws / "library"


def secrets_dir(brain: pathlib.Path, *parts: str) -> pathlib.Path:
    """<workspace>/.secrets/<parts...>, created on demand. Never inside the brain, never committed."""
    return workspace_secrets(workspace(brain), *parts)


def workspace_secrets(ws: pathlib.Path, *parts: str) -> pathlib.Path:
    """<workspace>/.secrets/<parts...>, created on demand (for workspace-level tools such as the library ones)."""
    d = ws.joinpath(".secrets", *parts)
    d.mkdir(parents=True, exist_ok=True)
    return d


def split_frontmatter(text: str) -> tuple[dict, str]:
    m = FRONTMATTER.match(text)
    return ((yaml.safe_load(m.group(1)) or {}), text[m.end():]) if m else ({}, text)


def read_frontmatter(path: pathlib.Path) -> dict:
    return split_frontmatter(path.read_text(encoding="utf-8"))[0]


def load_yaml(path: pathlib.Path, default=None):
    if not path.exists():
        return default
    return yaml.safe_load(path.read_text(encoding="utf-8")) if path.stat().st_size else default


def crawl_config(brain: pathlib.Path) -> dict:
    """Optional <brain>/crawl.yaml: platform specifics (site, CDP port, products, whisper prompt, multi-speaker lists)."""
    return load_yaml(brain / "crawl.yaml", {}) or {}


def write_text(path: pathlib.Path, text: str) -> None:
    """UTF-8, LF line endings, parent folders created."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def file_lock(path: pathlib.Path):
    """Serialize read-modify-write operations on a shared file.

    An OS lock (not a marker file), so a crawler killed mid-write can't leave the file locked for later runs.
    """
    from filelock import FileLock

    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(path) + ".lock", timeout=60)


_NEW_FILE_MODE = None


def new_file_mode(directory: pathlib.Path) -> int:
    """Permissions a newly created file gets under the process umask (read once from a probe file).

    Probing avoids os.umask(), which briefly changes a process-wide setting that other threads rely on.
    """
    global _NEW_FILE_MODE
    if _NEW_FILE_MODE is None:
        probe = directory / f".mode-probe.{os.getpid()}.{uuid.uuid4().hex}.tmp"  # O_EXCL: never an existing file
        descriptor = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        try:
            _NEW_FILE_MODE = stat.S_IMODE(os.fstat(descriptor).st_mode)
        finally:
            os.close(descriptor)
            probe.unlink(missing_ok=True)
    return _NEW_FILE_MODE


def match_permissions(temporary: pathlib.Path, target: pathlib.Path) -> None:
    """Give a staged file the permissions of the file it replaces, or those of a new file.

    Temporary files are created private (0600); without this, publishing one would change the page's mode.
    """
    if os.name == "nt":
        return  # Windows only tracks a read-only flag, which a new temporary file does not have
    try:
        mode = stat.S_IMODE(target.stat().st_mode)
    except FileNotFoundError:
        mode = new_file_mode(target.parent)
    os.chmod(temporary, mode)


@contextmanager
def staged_text(path: pathlib.Path, text: str):
    """Prepare a sibling file for atomic publication, then clean up on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            temporary = pathlib.Path(stream.name)
            stream.write(text)
        match_permissions(temporary, path)
        yield temporary
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_write(path: pathlib.Path, text: str) -> None:
    with staged_text(path, text) as temporary:
        temporary.replace(path)


def edit_yaml(path: pathlib.Path, edit) -> None:
    """Update YAML with its existing comments, ordering and quotes."""
    from ruamel.yaml import YAML
    from ruamel.yaml.representer import SafeRepresenter

    with file_lock(path):
        parser = YAML()
        parser.preserve_quotes = True
        parser.representer.yaml_representers = {
            **parser.representer.yaml_representers, type(None): SafeRepresenter.represent_none,
        }
        data = parser.load(path.read_text(encoding="utf-8")) if path.exists() else None
        data = {} if data is None else data
        if edit(data):
            buffer = io.StringIO()
            parser.dump(data, buffer)
            atomic_write(path, buffer.getvalue())


# A concept slug becomes a file name (<slug>.yaml). Letters, digits, '-', '_' and '.', starting with a letter or
# digit: one portable name, so a slug can never reach outside its folder (no separators, drives, '..', hidden or
# leading-'_' names that could collide with pooled files such as _conflicts.yaml).
SAFE_SLUG = re.compile(r"[^\W_][\w.-]*")
WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", *(f"{d}{n}" for d in ("COM", "LPT") for n in range(10))}


def slug_problem(slug) -> str | None:
    """Why slug can't be a file name inside a folder, or None if it can."""
    if isinstance(slug, bool) or not isinstance(slug, (str, int)):
        return "is missing or not text"
    text = str(slug)
    if not text:
        return "is empty"
    if text.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", text):
        return "is an absolute or drive path"
    if ".." in re.split(r"[\\/]", text) or text == ".":
        return "refers to a parent or current folder"
    if "/" in text or "\\" in text:
        return "contains a path separator"
    if ":" in text:
        return "contains ':' (a drive or Windows stream name)"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return "contains control characters"
    if not SAFE_SLUG.fullmatch(text):
        return "must start with a letter or digit and use only letters, digits, '-', '_' and '.'"
    if text.split(".")[0].upper() in WINDOWS_DEVICES:
        return "is a reserved Windows device name"
    if len(f"{text}.yaml".encode("utf-8")) > 255:
        return "is too long for a file name"
    return None


def slug_key(slug):
    """slug as a dict key: a YAML list or mapping in the slug field becomes its text, so it's reported, not a crash."""
    return slug if isinstance(slug, (str, int, float, type(None))) else repr(slug)


def slug_file(folder: pathlib.Path, slug, suffix: str = ".yaml") -> pathlib.Path:
    """folder/<slug><suffix>, refusing any slug that would land anywhere but directly inside folder."""
    problem = slug_problem(slug)
    path = folder / f"{slug}{suffix}"
    if problem is None and (path.parent != folder or path.resolve().parent != folder.resolve()):
        problem = "resolves outside its folder"
    if problem:
        raise ValueError(f"slug {slug!r} {problem}")
    return path


def name_key(name: str) -> str:
    """Equal for file names Windows or macOS may treat as one file: Unicode caseless matching (NTFS and APFS
    ignore case; APFS also ignores composed vs decomposed accents). Deliberately broad: a rare pair one OS keeps
    apart (straße/strasse) is refused, never silently overwritten."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def slug_report(tool: str, origins: dict, outcome: str, existing=()) -> str | None:
    """Why these final slugs can't all be written as bundles, or None if they can.

    origins is {final slug: where it came from}; existing names files already in the folder that a rebuild keeps.
    Reports invalid slugs, and slugs whose files would be the same file on Windows or macOS (each other's, or a
    kept file's). Identical final slugs are one concept (that's how slug-map.yaml merges), never a collision.
    """
    invalid = [(slug, where) for slug, where in origins.items() if slug_problem(slug)]
    files = collections.defaultdict(list)
    for slug, where in origins.items():
        if not slug_problem(slug):
            files[name_key(f"{slug}.yaml")].append((f"{slug}.yaml", repr(slug), where))
    for name in existing:
        if name_key(name) in files:
            files[name_key(name)].append((name, "existing file", "in ingest/bundles/, kept across rebuilds"))
    collisions = [group for group in files.values() if len(group) > 1]
    if not invalid and not collisions:
        return None
    counts = [f"{len(invalid)} invalid concept slug{'s' if len(invalid) != 1 else ''}"] if invalid else []
    counts += [f"{len(collisions)} slug collision{'s' if len(collisions) != 1 else ''}"] if collisions else []
    lines = [f"{tool}: {' and '.join(counts)} (fix in ingest/staging or ingest/slug-map.yaml). {outcome}"]
    lines += [f"  {slug!r} {slug_problem(slug)} ({where})" for slug, where in invalid]
    for group in collisions:
        lines.append(f"  {' and '.join(repr(name) for name, _, _ in group)} would be the same file on Windows or "
                     "macOS (names differ only in letter case or accent encoding):")
        lines += [f"    {label} ({where})" for _, label, where in group]
    if collisions:
        lines.append("  To pool concepts into one bundle, map them to the same slug in ingest/slug-map.yaml; "
                     "otherwise rename one.")
    return "\n".join(lines)


SLUGS_REFUSED = "Nothing was written; ingest/bundles/ is unchanged."
SLUGS_WILL_REFUSE = "`bundles` will refuse to run until they are fixed."


def slug_origin(slug, batches, originals) -> str:
    """Where a (possibly slug-mapped) concept slug came from, for error messages."""
    mapped = sorted(repr(o) for o in originals if o != slug)
    where = f"staging {', '.join(sorted(map(str, batches)))}"
    return where + (f"; slug-map.yaml maps {', '.join(mapped)} to it" if mapped else "")


def carried_over(target: pathlib.Path, replace: str = "*.yaml") -> list[pathlib.Path]:
    """What a rebuild of target keeps: everything but its top-level `replace` files."""
    if not target.is_dir():
        return []
    return [entry for entry in sorted(target.iterdir())
            if not (entry.match(replace) and (entry.is_file() or entry.is_symlink()))]


def executable(name: str) -> str:
    """Find an external program without depending on a shell or OS-specific suffix."""
    path = shutil.which(name)
    if not path:
        raise FileNotFoundError(f"{name} was not found; install it and add it to PATH")
    return path


def is_directory_link(path: pathlib.Path) -> bool:
    """Include Windows junctions on Python 3.11, where is_junction is unavailable."""
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) &
                                     getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def iter_files(root: pathlib.Path, *, exclude=()):
    """Walk real files only; never enter directory links or excluded top-level folders."""
    if not root.is_dir() or is_directory_link(root):
        return
    for directory, folders, files in os.walk(root, followlinks=False):
        base = pathlib.Path(directory)
        folders[:] = sorted(d for d in folders if not d.startswith(".")
                            and not (base == root and d in exclude)
                            and not is_directory_link(base / d))
        for name in sorted(files):
            path = base / name
            if not name.startswith(".") and not path.is_symlink():
                yield path


def wiki_pages(brain: pathlib.Path):
    return (p for p in iter_files(brain / "wiki", exclude=("notes", "library")) if p.suffix == ".md")
