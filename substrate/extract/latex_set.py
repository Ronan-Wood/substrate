"""The files of one LaTeX document: read into the ingest's private copy, one round at a time.

Docling reads a source's `\\input` and `\\include` files from beside the file it converts, which is
the ingest's private copy (`snapshot`). So the engine converts the copy, learns from the worker
which includes docling tried and did not read (`worker._latex_notes`), copies the ones it may from
the source's own folder into the copy, each read once by the snapshot's own path, and converts
again in the same worker. A round that copies nothing is the last (issue #125, decision 1).

What may be copied (#125, section 2), each refusal waiting for the last round, since a name can
depend on a file not yet copied:

- a regular file under the source's folder, reached through no link that leaves it;
- no hidden path component, as written or as a link resolves it (#125, decision 4), no `..`, no
  absolute path;
- a name docling reads as written (`\\input body` reads `b`, `ch~one` reads `chone`);
- not `chap.v2` when `chap.v2.tex` is there too, where TeX would read the other;
- at most `MAX_FILES` files, the source one of them, and `convert.LATEX_MAX_BYTES` in all, the size
  each file has as it is opened.

A file system that folds case or Unicode can make two names one file in the copy: they are one
member when they are one source file, and refused otherwise.

The SET's identity, which a quarantine record is keyed on, is its checksum (decision 5): the
source's own when it includes nothing, otherwise the sha256 of its bundle, a ZIP of stored members,
the source under `.root` first, the rest under their names sorted by their UTF-8 bytes, each dated
1980-01-01 with fixed attributes. `tests/test_latex_set.py` pins those bytes with a golden checksum.
"""

from __future__ import annotations

import errno
import hashlib
import io
import os
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from substrate.extract import snapshot as snapshots

MAX_FILES = 200
# Docling follows ten levels; each round reads one more, so past this something else is wrong.
MAX_ROUNDS = 12
ROOT = ".root"
_BUNDLE_DATE = (1980, 1, 1, 0, 0, 0)
# Docling's reasons for not reading an include (`worker._SKIPPED`), as a refusal says them.
_DOCLING_SAYS = {
    "outside": "docling reads nothing outside the source's folder",
    "cycle": "it includes a file that is already including it",
    "depth": "it nests includes more than ten deep, past which docling reads none",
    "failed": "docling read it and could not convert it",
}


@dataclass
class LatexSet:
    """The files of the document being ingested, in its private copy."""

    snap: snapshots.Snapshot
    members: dict[str, snapshots.Snapshot] = field(default_factory=dict)
    aliases: dict[str, str] = field(default_factory=dict)   # a name the copy folds onto a member
    refused: dict[str, str] = field(default_factory=dict)   # a target, and why it is not copied

    @property
    def folder(self) -> Path:
        """The source's own folder, its links resolved: where its includes are read from."""
        return self.snap.real.parent

    @property
    def size(self) -> int:
        return self.snap.size + sum(m.size for m in self.members.values())

    def held(self) -> set[str]:
        """Every name docling can read in the copy: the source's, its members' and their aliases."""
        return {self.snap.path.name, *self.members, *self.aliases}

    def read(self, note: dict) -> bool:
        """Whether docling read this include as it is written, and read it from the set."""
        return bool(note["read"]) and note["why"] is None and note["target"] in self.held()

    def identity(self) -> str:
        """The set's checksum: the source's own while it has no member, its bundle's after."""
        if not self.members:
            return self.snap.checksum
        return hashlib.sha256(self.bundle()).hexdigest()

    def bundle(self) -> bytes:
        """The set as one deterministic ZIP (module docstring). Its bytes are its identity."""
        import zipfile

        files = [(ROOT, self.snap.path)] + sorted(
            ((name, m.path) for name, m in self.members.items()), key=lambda x: x[0].encode())
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as z:
            for name, path in files:
                info = zipfile.ZipInfo(name, date_time=_BUNDLE_DATE)
                info.compress_type = zipfile.ZIP_STORED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                z.writestr(info, path.read_bytes())
        return out.getvalue()

    def grow(self, notes: list[dict]) -> int:
        """Copy every include the last round tried and did not read, that the rules allow, into
        the copy. Returns how many names were added; none means the last round was the last."""
        from substrate.extract import convert

        added = 0
        for note in notes:
            target = note["target"]
            if note["kind"] != "include" or not note["name"] or target is None or self.read(note):
                continue
            if note["why"] is not None or target in self.refused or target in self.held():
                continue
            reason, real = self._refusal(target)
            if reason is None and len(self.members) + 1 >= MAX_FILES:
                reason = f"it would make the document more than {MAX_FILES} files"
            if reason is not None:
                self.refused[target] = reason
                continue
            try:
                self.members[target] = snapshots.member(
                    self.snap, target, real, convert.LATEX_MAX_BYTES - self.size)
            except snapshots.SourceUnreadable as e:
                self.refused[target] = str(e).rstrip(".")
                continue
            except snapshots.TooLarge:
                self.refused[target] = (f"it would make the document more than "
                                        f"{convert.LATEX_MAX_BYTES / 2**20:g} MiB")
                continue
            except FileExistsError:
                same = self._folded_onto(real)
                if same is None:
                    self.refused[target] = ("the private copy's file system takes its name for "
                                            "another file of the document's")
                    continue
                self.aliases[target] = same
            added += 1
        return added

    def _refusal(self, target: str) -> tuple[str | None, Path | None]:
        """Why `target` may not be copied and None, or None and the one resolved path the rules
        checked, which is the path to open."""
        path = PurePosixPath(target)
        if any(ord(c) < 32 or c == "\x7f" for c in target):
            return "its name holds a control character", None
        if path.is_absolute():
            return "docling reads nothing outside the source's folder", None
        if ".." in path.parts:
            return "its name climbs with `..`, which this engine does not follow", None
        if _hidden(path.parts):
            return "a hidden file or folder is not read into a document", None
        try:
            os.fsencode(target)
        except UnicodeError:
            return "its name cannot be written to the file system", None
        if path.suffix != ".tex" and (self.folder / f"{target}.tex").exists():
            return f"TeX would read {target}.tex, and docling reads {target}", None
        try:
            real = (self.folder / target).resolve()
        except (OSError, RuntimeError):
            return "its path cannot be resolved", None
        if not real.is_relative_to(self.folder):
            return "it leads outside the source's folder", None
        if _hidden(real.relative_to(self.folder).parts):
            return "it leads to a hidden file or folder, which is not read into a document", None
        try:
            real.lstat()
        except FileNotFoundError:
            return f"{target} is not there", None
        except OSError as e:
            if e.errno == errno.ENAMETOOLONG:
                return "its name is too long", None
            return f"{target} cannot be read: {e.strerror or e}", None
        return None, real

    def _folded_onto(self, real: Path) -> str | None:
        """The member the copy already holds for `target`'s name, when it is the same source file."""
        try:
            st = real.stat()
        except OSError:
            return None
        for name, m in self.members.items():
            if (m.dev, m.ino) == (st.st_dev, st.st_ino):
                return name
        if (self.snap.dev, self.snap.ino) == (st.st_dev, st.st_ino):
            return self.snap.path.name
        return None

    def why_not(self, note: dict) -> str:
        """Why an include the last round did not read from the set is refused."""
        if not note["name"]:
            return "docling does not read an include there"
        if note["why"] == "written-differently":
            return f"docling reads it as {note['name']}, not as it is written"
        if note["why"] in _DOCLING_SAYS:
            return _DOCLING_SAYS[note["why"]]
        if note["target"] in self.refused:
            return self.refused[note["target"]]
        if note["target"] is None:
            return "docling finds no file to read for it"
        if note["target"] in self.held():
            return "docling did not read it"
        return f"{note['target']} is not there"


def _hidden(parts) -> bool:
    return any(part.startswith(".") for part in parts)
