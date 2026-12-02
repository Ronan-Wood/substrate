"""The conversion cache: a worker's markdown for bytes it has converted before, kept so the next
ingest of the same bytes by the same converter starts no worker.

An ENTRY is `blobs.convert_cache_dir(store, checksum) / "<format>.entry"`: one header line, at most
`convert_frames.MAX_LINE` bytes, then exactly its `bytes` of UTF-8 markdown, the shape of the
worker's `converted` frame. Outside `sha256/`, so `blobs gc` and its model never see it; `blobs
forget` removes a checksum's entries with its blob. Written under the store's shared lock after a
tombstone check, as `blobs.put` writes, so a `forget` holding the lock alone cannot be undone.

The KEY (`parts`) is everything that decides the markdown a worker returns for those bytes: the
checksum, the format, the version of every distribution on the worker's own import path
(`worker_path`), the interpreter, a digest of the source of every engine module the worker loads
(`WORKER_MODULES`), whether docling's models folder was named, and `CACHE_VERSION`. An entry
under other parts is a miss, and the next conversion replaces it. The checksum is the ingest's
private copy's (`snapshot`), which the worker converts and the gates read, so an entry is of those
bytes, and a hit and a miss alike read only the copy.

A hit is never trusted: the read refuses anything but a private regular file of this user's in the
exact shape, reached through no link, and the engine runs every gate on it again. Nothing proves an
entry's text came from its bytes, so a planted one is served for its checksum to every vault that
shares the store (SECURITY.md). Derived data: deleting one costs one conversion.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import platform
import stat
import sys
import threading
from datetime import UTC, datetime
from pathlib import Path

from substrate.extract import convert_frames as frames

CACHE_VERSION = 1
# Every engine module a worker loads while it converts (measured: `worker.preload`, `hello` and
# `convert_document` on each format), so the digest of their source changes whenever the engine's
# side of a conversion can. `tests/test_convert_cache.py` fails when a worker loads one more.
WORKER_MODULES = (
    "substrate", "substrate.extract", "substrate.extract.base", "substrate.extract.convert",
    "substrate.extract.convert_frames", "substrate.extract.worker", "substrate.markdown",
    "substrate.markdown.reader", "substrate.markdown.yaml_scalar", "substrate.models",
    "substrate.quarantine",
)
# Formats whose markdown depends on more than the file's own bytes, so no key can name it.
UNCACHED = {"latex": "docling inlines the files its \\input and \\include name"}
ENTRY_KEYS = frozenset({"v", "parts", "bytes", "pages", "status", "seconds", "at"})
_FRAME = ("bytes", "pages", "status", "seconds")
_MAX_ENTRY = frames.MAX_LINE + frames.MAX_MARKDOWN


class Unkeyable(Exception):
    """The key cannot be made here, so there is no cache for this ingest: never a key that matches
    what it should not."""


class _Stale(ValueError):
    """Another converter's entry: a miss the next conversion replaces, never a warning."""


def cacheable(spec) -> bool:
    """Whether a conversion of `spec`'s format is kept: one docling's worker converts, not one read
    with docling's models, whose weights no key names, and not one whose markdown depends on more
    than the file's bytes."""
    return spec.arm == "docling" and not spec.uses_models and spec.token not in UNCACHED


def interpreter() -> str:
    """The implementation and its full version, patch included: CPython's html.parser read the
    same page differently before 3.14.7."""
    return f"{sys.implementation.name} {platform.python_version()}"


_WORKER_PATH: list = []     # the answer `worker_path` gives, once there is one to keep
_WORKER_PATH_LOCK = threading.Lock()


class _Transient(Exception):
    """A probe that failed for a reason of the moment: asked again next time, never kept."""


def worker_path() -> tuple[str, ...]:
    """The import path a conversion worker has, asked of a process started with the worker's own
    command (`worker_client.command`) and environment, in a temporary folder of its own with
    nothing on its stdin. Asked once: the path, or a probe that ran and gave none, is kept as the
    answer; a probe that could not run (a timeout, no process, a signal) is asked again next time.
    Only `substrate ingest` converts, one file per process, so this is asked about once an ingest.
    Raises Unkeyable."""
    with _WORKER_PATH_LOCK:
        if not _WORKER_PATH:
            try:
                _WORKER_PATH.append(_asked_path())
            except _Transient as e:
                raise Unkeyable(str(e)) from None
            except Unkeyable as e:
                _WORKER_PATH.append(str(e))
        answer = _WORKER_PATH[0]
    if isinstance(answer, str):
        raise Unkeyable(answer)
    return answer


def _asked_path() -> tuple[str, ...]:
    import json
    import subprocess
    import tempfile

    from substrate.extract import worker_client

    try:
        command = worker_client.command(
            worker_client.SET_PATH + " import json; print(json.dumps(sys.path))")
        with tempfile.TemporaryDirectory() as tmp:
            run = subprocess.run(command, capture_output=True, text=True, timeout=60, cwd=tmp,
                                 stdin=subprocess.DEVNULL,
                                 env=worker_client.environment(Path(tmp), {}))
    except (OSError, subprocess.SubprocessError) as e:
        raise _Transient(f"the worker's import path cannot be read now ({type(e).__name__})") \
            from None
    except worker_client.WorkerUnavailable as e:
        raise Unkeyable(f"the worker's import path cannot be read: {e}") from None
    if run.returncode < 0:
        raise _Transient(f"the worker's import path cannot be read now (the probe was stopped by "
                         f"signal {-run.returncode})")
    try:
        path = json.loads(run.stdout)
    except ValueError:
        path = None
    if run.returncode != 0 or not isinstance(path, list) or not all(
            isinstance(p, str) for p in path):
        raise Unkeyable("the worker's import path cannot be read")
    return tuple(path)


def converter_versions() -> dict[str, str]:
    """Every distribution's version the worker can import, by normalised name, the first on its
    path winning as an import does. Docling's markdown is shaped by libraries below the `convert`
    extra too (`tabulate` lays out every table), so the extra alone would miss an upgrade; the
    extra must be whole, as `need_extra` already requires."""
    import re
    from importlib.metadata import distributions

    from substrate.extract.convert import EXTRA_DISTRIBUTIONS

    out: dict[str, str] = {}
    for dist in distributions(path=list(worker_path())):
        name = dist.metadata["Name"]
        if name:
            out.setdefault(re.sub(r"[-_.]+", "-", name).lower(), dist.version)
    missing = [n for n in EXTRA_DISTRIBUTIONS["convert"] if n not in out]
    if missing:
        raise Unkeyable(f"the convert extra's {missing[0]} is not installed")
    return dict(sorted(out.items()))


def code_digest() -> str:
    """The sha256 of the source of every module in `WORKER_MODULES`. A module with no source to
    read (an install that ships only bytecode) makes the key unmakeable rather than partial."""
    import importlib.util

    digest = hashlib.sha256()
    for name in WORKER_MODULES:
        try:
            spec = importlib.util.find_spec(name)
            if spec is None:
                raise Unkeyable(f"{name} cannot be found")
            if spec.origin is None and spec.submodule_search_locations is not None:
                source = ""     # a namespace package: no source of its own
            elif spec.loader is None:
                raise Unkeyable(f"{name} has no loader to read its source from")
            else:
                source = spec.loader.get_source(name)
        except (ImportError, OSError, ValueError) as e:
            raise Unkeyable(f"the source of {name} cannot be read ({type(e).__name__})") from None
        if source is None:
            raise Unkeyable(f"{name} has no source to digest, only bytecode")
        digest.update(f"{name}\0{len(source)}\0".encode() + source.encode("utf-8", "surrogatepass"))
    return digest.hexdigest()


def converter_parts() -> dict:
    """The parts of the key that are the same for every file. Raises Unkeyable."""
    return {"v": CACHE_VERSION, "converter": converter_versions(), "interpreter": interpreter(),
            "engine": code_digest()}


def key_parts(checksum: str, fmt: str, common: dict | None = None, *,
              models: bool = False) -> dict:
    """`models` is whether docling's models folder was named, which the worker is told of and the
    quarantine record keys on, so a conversion with them is not served without. Raises
    Unkeyable."""
    return {**(common or converter_parts()), "source_sha256": checksum, "format": fmt,
            "models": models}


def _forgotten(store: Path, checksum: str) -> bool | None:
    """Whether the bytes were forgotten: True, False, or None where the tombstone folder cannot be
    read. None blocks a read and a write as True does, but removes nothing, since no tombstone is
    known to exist."""
    from substrate import blobs

    try:
        os.lstat(blobs.tombstone_path(store, checksum))
    except FileNotFoundError:
        return False
    except OSError:
        return None
    return True


def _path(store: Path, checksum: str, fmt: str) -> Path:
    from substrate import blobs

    if not (fmt.isascii() and fmt.isalpha() and fmt.islower()):
        raise ValueError(f"no cache entry is named for the format {fmt!r}")
    return blobs.convert_cache_dir(store, checksum) / f"{fmt}.entry"


def _header(data: bytes, parts: dict) -> dict:
    """The entry's header, checked against the parts it must have. Raises ValueError."""
    line, sep, payload = data.partition(b"\n")
    if not sep:
        raise ValueError("it has no header line")
    try:
        h = frames._object(line)
    except frames.FrameError as e:
        raise ValueError(str(e)) from None
    if h.get("v") != CACHE_VERSION or type(h.get("v")) is not int:
        raise _Stale("it is written in another version of the entry's layout")
    if set(h) != ENTRY_KEYS:
        raise ValueError("its header is not one this engine writes")
    if h["parts"] != parts:
        raise _Stale("it is another converter's")
    try:
        frames._check({k: h[k] for k in _FRAME},
                      {k: frames.SCHEMAS["converted"][k] for k in _FRAME}, "cache entry")
        if type(h["at"]) is not str or len(h["at"]) > 64:
            raise ValueError
        datetime.fromisoformat(h["at"])
    except (frames.FrameError, ValueError):
        raise ValueError("its header is not one this engine writes") from None
    if len(payload) != h["bytes"]:
        raise ValueError(f"it holds {len(payload)} bytes of text, not the {h['bytes']} it states")
    return h


def _identity(st: os.stat_result) -> tuple[int, int, int, int]:
    """What `discard` matches before it removes: a reused inode number alone could be another
    file's."""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


class _Untrusted(ValueError):
    """An entry no store write makes. `judged` is the file it is about, for a discard."""

    def __init__(self, why: str, judged: tuple[int, int, int, int] | None):
        super().__init__(why)
        self.judged = judged


def _private_file(path: Path) -> tuple[bytes, os.stat_result]:
    """The bytes of the entry at `path`, read once: a private regular file of this user's, reached
    through no link, within `_MAX_ENTRY`, read one byte past its size so a file that grew is seen.
    Raises _Untrusted, or OSError for a failure of the moment."""
    from substrate import blobs

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        if e.errno == errno.ELOOP:
            st = os.lstat(path)
            if not stat.S_ISLNK(st.st_mode):
                raise   # what replaced the link since is no link: a miss now, never discarded
            raise _Untrusted("it is a link", _identity(st)) from None
        raise
    try:
        st = os.fstat(fd)
        judged = _identity(st)
        if not stat.S_ISREG(st.st_mode):
            raise _Untrusted("it is not a regular file", judged)
        try:
            blobs._private_entry(path, fd, st)
        except blobs.BlobError as e:
            raise _Untrusted(str(e), judged) from None
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise _Untrusted("another user could read or write it", judged)
        if st.st_size > _MAX_ENTRY:
            raise _Untrusted(f"it is {st.st_size} bytes, over the {_MAX_ENTRY}-byte bound", judged)
        want = st.st_size + 1
        data = b""
        while len(data) < want and (more := os.read(fd, want - len(data))):
            data += more
        return data, st
    finally:
        os.close(fd)


class Entry:
    """One file's entry in one format, under the key this engine would write it with."""

    def __init__(self, store: Path, checksum: str, fmt: str, common: dict | None = None, *,
                 models: bool = False):
        self.store, self.checksum, self.fmt = store, checksum, fmt
        self.parts = key_parts(checksum, fmt, common, models=models)
        self.path = _path(store, checksum, fmt)
        self._judged: tuple | None = None               # the file `read` found untrustworthy

    @property
    def docling(self) -> str | None:
        """The docling the key was made with: the worker's, which a hit must be served as."""
        return self.parts["converter"].get("docling-slim")

    def read(self) -> tuple[dict | None, str | None]:
        """(a reply shaped as a worker's `converted` frame, None), or (None, why it cannot be
        trusted), which the caller discards. (None, None) is a miss: none, or another key's."""
        from substrate import blobs

        self._judged = None
        try:
            if not blobs.private_dirs(self.store, self.path.parent):
                return None, None
        except blobs.BlobError as e:
            return None, str(e)
        except OSError:
            return None, None  # EACCES on a folder: a miss now, not a reason to delete anything
        try:
            # Under the shared lock, so a `forget` is wholly before this read or wholly after it.
            # Bytes that were forgotten, by an engine that kept no cache or by a `forget` that
            # failed part way, are never served, and their entry is removed. Where that cannot be
            # told, the entry is neither served nor removed.
            with blobs.locked(self.store, exclusive=False):
                forgotten = _forgotten(self.store, self.checksum)
                if forgotten is None:
                    return None, None
                data, st = _private_file(self.path)
        except FileNotFoundError:
            return None, None
        except _Untrusted as e:
            self._judged = e.judged
            return None, str(e)
        except blobs.BlobError:
            return None, None  # a store `locked` will not open: a miss, never a reason to delete
        except OSError:
            return None, None  # EMFILE, EACCES: a miss now, not a reason to delete the entry
        self._judged = _identity(st)
        if forgotten:
            return None, "its bytes were forgotten"
        try:
            h = _header(data, self.parts)
            markdown = frames.text(data.partition(b"\n")[2])
        except _Stale:
            return None, None
        except (ValueError, frames.FrameError) as e:
            return None, str(e)
        return {"type": "converted", "markdown": markdown, "pages": h["pages"],
                "status": h["status"], "seconds": h["seconds"], "at": h["at"]}, None

    def discard(self) -> bool:
        """Remove the entry `read` found untrustworthy, never through a link on its path, and
        only that one: under the store's lock alone, and only while the same file is at the path,
        so a good entry a racing ingest wrote meanwhile is kept. A folder there is removed too.
        Returns whether it was removed."""
        import shutil

        from substrate import blobs

        if self._judged is None:
            return False
        try:
            with blobs.locked(self.store, exclusive=True):
                if not blobs.private_dirs(self.store, self.path.parent):
                    return False
                st = os.lstat(self.path)
                if _identity(st) != self._judged:
                    return False
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(self.path)
                else:
                    os.unlink(self.path)
        except (OSError, blobs.BlobError):
            return False
        return True

    def write(self, reply: dict) -> bool:
        """Keep a worker's accepted conversion. False when the bytes were forgotten. Raises OSError
        or `blobs.BlobError` for a store that cannot take it."""
        from substrate import blobs

        payload = reply["markdown"].encode("utf-8")
        header = {"v": CACHE_VERSION, "parts": self.parts, "bytes": len(payload),
                  "pages": reply["pages"], "status": reply["status"], "seconds": reply["seconds"],
                  "at": datetime.now(UTC).isoformat(timespec="seconds")}
        line = json.dumps(header, sort_keys=True, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8") + b"\n"
        if len(line) >= frames.MAX_LINE or len(payload) > frames.MAX_MARKDOWN:
            return False
        with blobs.locked(self.store, exclusive=False):
            if _forgotten(self.store, self.checksum) is not False:
                return False    # forgotten, or no telling: nothing about the bytes is written
            blobs.write_private(self.store, self.path, line + payload)
        return True


def summary(store: Path) -> dict:
    """For `blobs status`: entries and their bytes; how many a read would not serve, under other
    parts than this engine would write or in no shape it trusts (`stale`, None when it cannot make
    the parts); the checksums whose bytes the store no longer holds (`orphaned`); and the folders
    that could not be read (`unread`), so a count over them is not taken for the whole. Each entry
    is judged by `Entry.read` itself. A write's temporary file left by a crash counts, as stale.
    The key's parts are made only once there is an entry to judge."""
    from substrate import blobs

    entries = size = stale = 0
    orphaned: list[str] = []
    unread: list[str] = []
    made: list = []      # the key's common parts, once an entry asks for them
    engine: list = []    # this engine's docling, likewise

    def common() -> dict | None:
        if not made:
            try:
                made.append(converter_parts())
            except Exception:  # noqa: BLE001 — broken install metadata: stale is unknown
                made.append(None)
        return made[0]

    def docling() -> str | None:
        if not engine:
            from substrate.extract.convert import docling_version

            try:
                engine.append(docling_version())
            except Exception:  # noqa: BLE001 — no docling here: no entry is servable by it
                engine.append(None)
        return engine[0]

    folder = blobs.convert_cache_root(store)
    try:
        checksums = sorted(os.listdir(folder)) if blobs.private_dirs(store, folder) else []
    except FileNotFoundError:
        checksums = []
    except (OSError, blobs.BlobError):
        checksums = []
        unread.append(str(folder))
    for checksum in checksums:
        if not blobs.is_checksum(checksum):
            continue
        try:
            if not blobs.private_dirs(store, folder / checksum):
                continue
            names = sorted(n for n in os.listdir(folder / checksum)
                           if n.endswith(".entry") or n.startswith(blobs._TEMP))
        except FileNotFoundError:
            continue        # removed since it was listed: a `forget` that ran meanwhile
        except (OSError, blobs.BlobError):
            unread.append(str(folder / checksum))
            continue
        try:
            held = blobs.state(checksum, store=store) == "stored"
        except (OSError, blobs.BlobError):
            held = True     # unknown is never reported as an original to remove
        counted = 0
        for name in names:
            try:
                st = os.lstat(folder / checksum / name)
            except FileNotFoundError:
                continue
            except OSError:
                unread.append(str(folder / checksum / name))
                continue
            entries += 1
            counted += 1
            size += st.st_size
            stale += not (name.endswith(".entry") and common() is not None
                          and _served(store, checksum, name.removesuffix(".entry"), common(),
                                      docling()))
        if counted and not held:
            orphaned.append(checksum)
    return {"entries": entries, "bytes": size, "stale": None if made == [None] else stale,
            "orphaned": orphaned, "unread": unread}


def _served(store: Path, checksum: str, fmt: str, common: dict, docling: str | None) -> bool:
    """Whether an ingest would serve this entry, by either kind of ingest: read, and of the
    docling this engine runs."""
    for models in (False, True):
        try:
            entry = Entry(store, checksum, fmt, common, models=models)
            if docling is None or entry.docling != docling:
                return False
            if entry.read()[0] is not None:
                return True
        except (ValueError, Unkeyable):
            return False
    return False
