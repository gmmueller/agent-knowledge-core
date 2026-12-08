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
import functools
import io
import os
import pathlib
import re
import shutil
import stat
import sys
import tempfile
import time
import unicodedata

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


def file_lock(path: pathlib.Path, timeout: float = 60):
    """Serialize read-modify-write operations on a shared file.

    An OS lock (not a marker file), so a crawler killed mid-write can't leave the file locked for later runs.
    """
    from filelock import FileLock

    path.parent.mkdir(parents=True, exist_ok=True)
    return FileLock(str(path) + ".lock", timeout=timeout)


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
        yield temporary
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def atomic_write(path: pathlib.Path, text: str) -> None:
    with staged_text(path, text) as temporary:
        temporary.replace(path)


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


# Rebuilding a generated folder (ingest/bundles/) all-or-nothing. <dir> stays a real folder; hidden siblings:
#   .<dir>.lock          held for a whole rebuild, so overlapping writers take turns
#   .<dir>.publish.lock  held for the instant of a swap, and by readers for the length of one read (reading_dir)
#   .<dir>.new-<id>      the set being written; swapped in only once every file is on disk
#   .<dir>.old-<id>      the previous set, only where the swap takes two renames (see _publish)
# Where the OS can exchange two folders in one step (Linux renameat2, macOS renamex_np), <dir> always holds one
# complete set, even if the writer is killed at any point. Elsewhere (Windows, filesystems without exchange) a
# writer killed between its two renames leaves <dir> missing: reading_dir() then serves the previous set from
# .<dir>.old-<id>, and the next rebuild moves it back. Unfinished leftovers are removed by the next rebuild.
REBUILD_WAIT = 300  # seconds an overlapping rebuild waits for the running one
READ_WAIT = 60      # seconds a reader waits for a swap (or another reader) to finish
PUBLISH_STEPS = ("written", "flushed", "publishing", "moved-aside", "swapped", "synced", "cleaned")


def _step(name: str) -> None:
    """Called as a rebuild passes each of PUBLISH_STEPS (moved-aside only without exchange); a test seam."""


def _rebuild_sibling(target: pathlib.Path, tag: str) -> pathlib.Path:
    """Time-ordered, same-filesystem sibling name, so renames stay atomic and the newest sorts last."""
    return target.with_name(f".{target.name}.{tag}-{time.time_ns():020d}-{os.getpid()}")


def _rebuild_leftovers(target: pathlib.Path, tag: str) -> list[pathlib.Path]:
    prefix = f".{target.name}.{tag}-"
    if not target.parent.is_dir():
        return []
    return sorted(p for p in target.parent.iterdir() if p.name.startswith(prefix))


def _remove_tree(path: pathlib.Path) -> None:
    if path.is_dir() and not is_directory_link(path):
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _fsync(path: pathlib.Path, directory: bool = False) -> None:
    """Flush to disk before a rename publishes it (folders only where the OS supports it)."""
    if directory and os.name == "nt":
        return
    fd = os.open(path, os.O_RDWR if os.name == "nt" else os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@functools.cache
def _exchange_call():
    """The OS call that swaps two paths in one step, or None."""
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux"):
            call = libc.renameat2  # glibc 2.28+
            call.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            return lambda a, b: call(-100, a, -100, b, 2)  # AT_FDCWD, RENAME_EXCHANGE
        if sys.platform == "darwin":
            call = libc.renamex_np
            call.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            return lambda a, b: call(a, b, 2)  # RENAME_SWAP
    except (OSError, AttributeError, TypeError):
        pass
    return None


def _exchange(a: pathlib.Path, b: pathlib.Path) -> bool:
    """Swap two folders atomically; False (nothing changed) where the OS or filesystem can't."""
    import ctypes
    import errno

    call = _exchange_call()
    if call is None:
        return False
    if call(os.fsencode(a), os.fsencode(b)) == 0:
        return True
    err = ctypes.get_errno()
    if err in (errno.ENOSYS, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
        return False
    raise OSError(err, os.strerror(err), str(a), None, str(b))


@contextmanager
def _locked(lock_name: pathlib.Path, timeout: float, busy: str):
    """Hold an OS lock, telling the user if it has to wait; SystemExit if it can't be had in time."""
    from filelock import Timeout

    lock = file_lock(lock_name, timeout=timeout)
    try:
        lock.acquire(timeout=0)
    except Timeout:
        print(f"waiting for {busy} ...", file=sys.stderr)
        try:
            lock.acquire(timeout=timeout)
        except Timeout:
            raise SystemExit(f"still waiting for {busy} after {timeout:g}s; try again when it ends") from None
    try:
        yield
    finally:
        lock.release()


def rebuild_lock(target: pathlib.Path, timeout: float = REBUILD_WAIT):
    """The lock rebuild_dir holds for a whole rebuild, for work that must not overlap one (e.g. a preview)."""
    target = pathlib.Path(target).resolve()
    return _locked(target.with_name(f".{target.name}"), timeout, f"another run to finish rebuilding {target.name}/")


def _publish_lock(target: pathlib.Path, timeout: float, busy: str = ""):
    return _locked(target.with_name(f".{target.name}.publish"), timeout, busy or f"readers of {target.name}/ to finish")


def _live(target: pathlib.Path) -> pathlib.Path:
    """The folder holding the current complete set: target, or the set a killed two-rename swap moved aside."""
    if os.path.lexists(target):
        return target
    previous = _rebuild_leftovers(target, "old")
    return previous[-1] if previous else target


@contextmanager
def reading_dir(target: pathlib.Path, timeout: float = READ_WAIT):
    """Yield the folder holding target's current complete set, and keep it from changing until the block ends.

    Read every file of one logical read inside one block: no rebuild can swap sets in between, so the files all
    come from the same rebuild. Works right after a killed rebuild, without waiting for the next one. The yielded
    folder may not exist (nothing built yet). Keep the block short: a rebuild waits for it before publishing.
    """
    target = pathlib.Path(target).resolve()
    if not target.parent.is_dir() or not os.access(target.parent, os.W_OK):
        yield _live(target)  # no set yet, or read-only: nothing can be published here either
        return
    try:
        guard = _publish_lock(target, timeout, f"a rebuild to finish publishing {target.name}/")
        guard.__enter__()
    except PermissionError:
        yield _live(target)
        return
    try:
        yield _live(target)
    finally:
        guard.__exit__(None, None, None)


def recover_dir(target: pathlib.Path, timeout: float = READ_WAIT) -> list[str]:
    """Undo what an interrupted rebuild_dir() left next to target; returns what it did.

    Call only while holding the rebuild lock (rebuild_dir does). Leftover new folders are removed (an unfinished
    set, or the previous set an exchange left behind). If target is missing (killed mid two-rename swap) the
    newest previous set goes back in place, since the run that moved it never finished.
    """
    notes = []
    for stale in _rebuild_leftovers(target, "new"):
        _remove_tree(stale)
        notes.append(f"removed leftover {stale.name} from an interrupted rebuild")
    previous = _rebuild_leftovers(target, "old")
    if previous and not os.path.lexists(target):
        restored = previous.pop()
        with _publish_lock(target, timeout):
            restored.rename(target)
        notes.append(f"restored {target.name}/ from interrupted rebuild {restored.name}")
    for stale in previous:
        _remove_tree(stale)
        notes.append(f"removed leftover {stale.name} from an interrupted rebuild")
    return notes


def _publish(target: pathlib.Path, fresh: pathlib.Path, timeout: float, live: list) -> pathlib.Path | None:
    """Make fresh the live set; returns where the previous set now is (to delete), or None.

    Appends True to `live` the moment the new set is in place, so a caller interrupted after that knows.
    """
    with _publish_lock(target, timeout):
        _step("publishing")
        if not os.path.lexists(target):
            fresh.rename(target)
            previous = None
        elif _exchange(fresh, target):
            previous = fresh  # one atomic step: target is the new set, fresh the previous one
        else:
            previous = _rebuild_sibling(target, "old")
            target.rename(previous)
            _step("moved-aside")
            try:
                fresh.rename(target)
            except BaseException:
                try:
                    previous.rename(target)
                except OSError:
                    pass  # reading_dir() serves it from there; recover_dir() puts it back on the next rebuild
                raise
        live.append(True)
        _step("swapped")
        try:
            _fsync(target.parent, directory=True)
        except OSError:
            pass  # the swap already happened; this only narrows a power-loss window
        _step("synced")
    return previous


def carried_over(target: pathlib.Path, replace: str = "*.yaml") -> list[pathlib.Path]:
    """What a rebuild of target keeps: everything but its top-level `replace` files."""
    if not target.is_dir():
        return []
    return [entry for entry in sorted(target.iterdir())
            if not (entry.match(replace) and (entry.is_file() or entry.is_symlink()))]


@contextmanager
def rebuild_dir(target: pathlib.Path, replace: str = "*.yaml", timeout: float = REBUILD_WAIT):
    """Regenerate the `replace` files in a folder all-or-nothing; yields an empty folder to write the new set into.

    Everything in target that isn't a top-level `replace` file (e.g. .gitkeep) is carried over. If the block
    raises, or the process dies, target keeps the last complete set; it never holds a mix of two runs. Overlapping
    rebuilds of the same folder run one at a time, so do all reading of inputs inside the block. The new set is
    live once the block has exited without an exception.
    """
    target = pathlib.Path(target).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    with rebuild_lock(target, timeout):
        for note in recover_dir(target, timeout):
            print(note, file=sys.stderr)
        with replace_dir(target, replace, timeout) as fresh:
            yield fresh


@contextmanager
def replace_dir(target: pathlib.Path, replace: str = "*.yaml", timeout: float = REBUILD_WAIT):
    """rebuild_dir without taking the lock or recovering: for callers that already hold rebuild_lock(target) and ran
    recover_dir(target), and need to do more under the same lock once the new set is live."""
    target = pathlib.Path(target).resolve()
    fresh = _rebuild_sibling(target, "new")
    fresh.mkdir()
    live = []
    try:
        if target.is_dir():
            shutil.copymode(target, fresh)
            for entry in carried_over(target, replace):
                if entry.is_dir() and not is_directory_link(entry):
                    shutil.copytree(entry, fresh / entry.name, symlinks=True)
                else:
                    shutil.copy2(entry, fresh / entry.name, follow_symlinks=False)
        yield fresh
        _step("written")
        for folder, _, files in os.walk(fresh):
            for name in files:
                if not os.path.islink(os.path.join(folder, name)):
                    _fsync(pathlib.Path(folder, name))
            _fsync(pathlib.Path(folder), directory=True)
        _step("flushed")
        previous = _publish(target, fresh, timeout, live)
    except BaseException:
        _remove_tree(fresh)  # an unfinished set, or (after an exchange) the previous one
        if live:
            print(f"{target.name}/ was rebuilt, but finishing up was interrupted; the next rebuild tidies up",
                  file=sys.stderr)
        else:
            print(f"{target.name}/ not rebuilt; kept the previous set", file=sys.stderr)
        raise
    if previous is not None:
        _remove_tree(previous)
        if os.path.lexists(previous):
            print(f"warning: could not remove {previous}; the next rebuild will", file=sys.stderr)
    _step("cleaned")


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
