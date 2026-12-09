"""The conversion worker: the one process docling runs in.

`substrate ingest` starts one for each document it converts (`worker_client`), speaks `convert/2`
to it over stdio (`convert_frames`), and kills its process group when it hangs, crashes or answers
something the engine cannot trust. The engine's own process never imports docling or torch.

WHAT THE BOUNDARY IS. It keeps docling out of the engine's process, and it keeps a converter that
hangs, crashes, floods its output or answers garbage from taking the ingest with it: the engine
kills it, retries once and then quarantines the file. WHAT IT IS NOT: a sandbox. The worker runs as
the user, with the user's files in reach, so a document that gets code to run inside docling runs
it with the user's privileges, as it would have in the engine's own process.

Started as `python -B -E -s -P -c <bootstrap> ROOT CPU_SECONDS LIFELINE`, in a private temporary
working directory, with an environment the engine builds (`worker_client.environment`).
"""

from __future__ import annotations

import contextlib
import importlib
import os
import signal
import sys
import time
from pathlib import Path

from substrate.extract import convert_frames as frames

# docling's own batch, which the engine's PDF path asks for: the converter is built once a worker.
_pdf_converter = None
# What `preload` could not import, answered as `needs_extra` rather than imported again: a module
# that failed once may fail differently the second time (torch raises a RuntimeError).
_preload_error: ImportError | None = None


def _limits(cpu_seconds: int) -> None:
    """A CPU backstop and no core files. The engine's wall clock is the real limit."""
    import resource

    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    _, hard = resource.getrlimit(resource.RLIMIT_CPU)
    soft = cpu_seconds if hard == resource.RLIM_INFINITY else min(cpu_seconds, hard)
    resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))


def _watch_parent(lifeline: int) -> None:
    """A watchdog PROCESS in this worker's group that kills the group once the engine is gone.

    `lifeline` is the read end of a pipe whose write end only the engine holds, so its end of file
    means the engine exited or closed it, whatever then reuses the engine's pid. A process,
    not a thread: a converter stuck in C code that holds the GIL would stop a thread from ever
    running. It holds none of the worker's other descriptors, so the engine still sees the
    worker's stdout close when the worker dies, and it ignores SIGTERM, so the engine's gentle
    stop of the group leaves it watching until the SIGKILL that follows. Linux also asks the kernel
    to kill the worker itself when the engine dies (PR_SET_PDEATHSIG).
    """
    if sys.platform.startswith("linux"):
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        libc.prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG
    if os.fork():
        os.close(lifeline)
        return
    try:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.closerange(0, lifeline)
        os.closerange(lifeline + 1, 4096)
        with contextlib.suppress(OSError):
            while os.read(lifeline, 1):
                pass
        os.killpg(os.getpgrp(), signal.SIGKILL)
    finally:
        os._exit(0)


# Imported before `hello`, under its deadline: the time they take is the worker's, not the first
# document's. `document_converter` brings torch with it where `convert-ml` is installed.
PRELOAD = ("docling.datamodel.base_models", "docling.datamodel.pipeline_options",
           "docling.document_converter")


def preload() -> None:
    """Import docling's converter. A piece that will not import is kept for the request that
    needs it, which answers `needs_extra` with it."""
    global _preload_error

    for name in PRELOAD:
        try:
            importlib.import_module(name)
        except ImportError as e:
            _preload_error = e
            return


def _missing(reply: dict) -> dict | None:
    """`needs_extra`, when `preload` could not import docling's converter."""
    if _preload_error is None:
        return None
    return {**reply, "type": "needs_extra", "error": str(_preload_error)[:frames.MAX_SENTENCE]}


def hello() -> dict:
    """The docling this worker will convert with, which the engine requires to be its own."""
    from importlib.metadata import PackageNotFoundError

    from substrate.extract import convert

    try:
        docling = convert.docling_version()
    except PackageNotFoundError:
        docling = None
    return {"v": frames.PROTOCOL, "type": "hello", "docling": docling}


def cpu_accelerator():
    """CPU, NOT THE GPU DOCLING PICKS BY ITSELF — for every pipeline that loads the layout model.

    Measured 2026-09-16 on docling 2.126.0: its automatic device is Metal, and the layout model there
    dies with "Cannot convert a MPS Tensor to float64 dtype as the MPS framework doesn't support
    float64" — every PDF, before a single block is read. The same document converts on CPU in 12.1 s.
    An accelerator that refuses the whole document is not an accelerator. The image pipeline runs the
    same layout model and died the same way until it took this too.
    """
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions

    return AcceleratorOptions(device=AcceleratorDevice.CPU)


def _models() -> Path | None:
    """The models folder the engine checked and named in this worker's environment, or None."""
    value = os.environ.get("DOCLING_ARTIFACTS_PATH")
    return Path(value) if value else None


def convert_document(request: dict) -> dict:
    """One `convert` request, answered: `converted`, `refused`, `needs_extra` or `unsupported`."""
    from substrate.extract import convert

    reply = {"v": frames.PROTOCOL, "id": request["id"]}
    spec = next((s for s in convert.ACCEPTED if s.token == request["format"] and s.arm == "docling"),
                None)
    if spec is None:
        return {**reply, "type": "unsupported", "error": f"{request['format']!r} is not a format "
                "this worker converts"}
    models = _models() if spec.uses_models else None
    if spec.uses_models and models is None:
        return {**reply, "type": "unsupported", "error": f"{spec.token} needs a models folder"}
    if (missing := _missing(reply)) is not None:
        return missing
    try:
        from docling.datamodel.base_models import ConversionStatus, InputFormat
        from docling.document_converter import DocumentConverter
    except ImportError as e:
        return {**reply, "type": "needs_extra", "error": str(e)[:frames.MAX_SENTENCE]}
    try:
        fmt = InputFormat(spec.docling_format)
    except ValueError as e:
        return {**reply, "type": "unsupported", "error": str(e)[:frames.MAX_SENTENCE]}

    walked: list[dict] = []
    watch = None
    if spec.token == "latex":
        answer, walked, watch = _latex_start(reply, request["path"])
        if answer is not None:
            return answer

    options: dict = {}
    try:
        if spec.uses_models:
            from docling.datamodel.pipeline_options import OcrMacOptions, PdfPipelineOptions
            from docling.document_converter import ImageFormatOption

            opts = PdfPipelineOptions(artifacts_path=str(models))
            opts.do_ocr = True  # an image has no text layer to prefer; OCR is the only reading
            # APPLE VISION, NAMED rather than left to docling's automatic choice. Its fallback,
            # RapidOCR, needs OpenCV, whose macOS wheel carries a GPL FFmpeg; `pyproject.toml`
            # excludes it, and naming the engine here means a stray reinstall cannot switch engines
            # without a code change.
            opts.ocr_options = OcrMacOptions()
            opts.do_table_structure = True
            opts.accelerator_options = cpu_accelerator()
            options = {InputFormat.IMAGE: ImageFormatOption(pipeline_options=opts)}
        t0 = time.monotonic()
        with _watching(watch) if watch is not None else contextlib.nullcontext():
            result = DocumentConverter(allowed_formats=[fmt], format_options=options).convert(
                request["path"])
    except ImportError as e:
        # The converter, not the file: docling raises a bare ImportError for a piece of its own it
        # imports only when a pipeline first runs (`ocrmac`, `docling-parse`).
        return {**reply, "type": "needs_extra", "error": str(e)[:frames.MAX_SENTENCE]}
    except Exception as e:  # noqa: BLE001 — every other docling failure is one refusal
        return {**reply, "type": "refused",
                "reason": f"docling could not convert it — {e}"[:frames.MAX_SENTENCE]}

    # PARTIAL_SUCCESS is refused with the failures. It is precisely "some of the document is
    # missing and the rest looks fine", which is the state this engine exists to not produce.
    if result.status is not ConversionStatus.SUCCESS:
        return {**reply, "type": "refused", "reason": (
            f"docling returned {result.status} — refusing a conversion that is not whole. Errors: "
            f"{getattr(result, 'errors', None)}")[:frames.MAX_SENTENCE]}
    try:
        markdown = result.document.export_to_markdown()
    except Exception as e:  # noqa: BLE001 — docling's answer about this file, every time
        return {**reply, "type": "refused",
                "reason": f"docling could not render it — {e}"[:frames.MAX_SENTENCE]}
    notes: list[dict] = []
    if spec.token == "latex":
        answer, notes = _latex_finish(reply, walked, watch)
        if answer is not None:
            return answer
    pages = None
    try:
        n = result.document.num_pages()
        pages = n if n and n > 0 else None
    except Exception:  # noqa: BLE001 — a page count is provenance, never a gate
        pages = None
    return {**reply, "type": "converted", "markdown": markdown, "pages": pages,
            "status": str(result.status), "seconds": round(time.monotonic() - t0, 3),
            "notes": notes}


# ---------------------------------------------------------------- LaTeX: what docling reads
#
# Docling's LaTeX reader inlines `\input` and `\include` from beside the file it converts and drops
# what it cannot find without a word, and it ignores other commands that read a file. The engine
# decides what a source may include (`convert.latex_verdict`); this reports what is there, from
# docling's own parser, so the engine never reads LaTeX itself. Two sources:
#
# - THE WALK: every include and every command on `convert.LATEX_UNFOLLOWED` in the source, found by
#   pylatexenc with docling's `LATEX_CONTEXT_DB`, comments and docling's code environments
#   excluded. An include at the top of the preamble is marked as such; one anywhere else, a hook's
#   argument included, is the body's. The walk finds what docling's handler never sees (an include
#   in a `tabular` cell or a `\textbf` argument, measured on docling 2.148.0), whose text would
#   vanish. It is bounded as docling bounds its own parse: `convert.LATEX_WALK_SECONDS`, then a
#   refusal.
# - THE SEAMS: the include branch of docling's handler, watched while it converts. It names what
#   docling read each include as, and whether it read it. `MacroHandlerMixin._extract_macro_arg`
#   and `macros.decode_latex_content` are private names inside docling, so the first LaTeX
#   conversion checks them and runs a canary (`_latex_unusable`); without them a source with any
#   include is refused, never converted with it dropped.
# - READ means three things: the read seam returned text for the include, the path is a regular
#   file, and docling then logged its own success line for that exact path (`Loaded input file:
#   <path>`, at DEBUG, on the `docling.backend.latex.handlers.macros` logger), which it logs only
#   once it has processed the file. Docling catches a failure after the read and only logs it, so
#   a file that decoded and then failed would otherwise count as read with its text missing. The
#   line alone is not enough either: docling logs it for a directory it could not read. The canary
#   requires the line, so a docling that rewords or drops it fails closed. Docling's warnings for
#   an include it skips (outside its folder, a cycle, too deep) are kept as the include's reason.

# The environments docling reads as code (`handlers/environments.py`), whose body it never parses.
LATEX_CODE = frozenset({"verbatim", "lstlisting", "minted"})
_MAX_INCLUDE_READS = 1_000
_SHOWN = 120
# Characters of a command's text that are ever looked at: what `_shown` keeps, with room for the
# whitespace it folds. Never the whole of a command whose argument holds the rest of the source.
_SPAN = 4 * _SHOWN
# The answer of `_latex_unusable` once there is one: [None] when the seams report, [why] when not.
_latex_state: list = []


class _TooMany(Exception):
    """More notes than a reply holds: the walk stops rather than count on."""


class _Watch:
    """What `_watching` saw: each include docling handled, and how many files it read for them."""

    def __init__(self, root: Path) -> None:
        self.root = root        # the folder docling resolves includes against: the root's own
        self.seen: list[dict] = []
        # id of each text docling read for a member, to its path under `root` and the text, which
        # this holds so the id stays its own
        self.files: dict[int, tuple[str, str]] = {}
        self.reads = 0
        self.chars = 0          # read for includes, against `convert.LATEX_MAX_BYTES`
        self.over = False       # past either bound, or `frames.MAX_NOTES` includes


def _shown(text: str) -> str:
    text = " ".join(text[:_SPAN].split())
    return text if len(text) <= _SHOWN else text[:_SHOWN - 1] + "…"


def _refusal(reply: dict, reason: str) -> dict:
    return {**reply, "type": "refused", "reason": reason[:frames.MAX_SENTENCE]}


def _too_many(reply: dict) -> dict:
    return _refusal(reply, f"it holds more includes and commands that read a file than the "
                           f"{frames.MAX_NOTES:,} this engine reports")


def _latex_start(reply: dict, path: str) -> tuple[dict | None, list[dict], _Watch | None]:
    """Before docling converts: the walk, and whether the seams can watch. An answer to send
    instead of converting, or None; the walk's notes; what to watch with, or None."""
    try:
        walked = _latex_walk([(None, _latex_text(Path(path).read_bytes()))])
    except ImportError as e:
        return {**reply, "type": "needs_extra", "error": str(e)[:frames.MAX_SENTENCE]}, [], None
    except _TooMany:
        return _too_many(reply), [], None
    except Exception as e:  # noqa: BLE001 — a source that cannot be walked shows no include
        return _refusal(reply, f"this docling cannot report includes: the source could not be "
                               f"walked ({type(e).__name__}: {e})"), [], None
    unusable = _latex_unusable()
    if unusable is None:
        return None, walked, _Watch(Path(path).parent)
    if any(n["kind"] != "command" for n in walked):
        return _refusal(reply, f"this docling cannot report includes ({unusable}), so a LaTeX "
                               "source that includes another file is not converted"), [], None
    return None, walked, None


def _latex_finish(reply: dict, walked: list[dict], watch: _Watch | None
                  ) -> tuple[dict | None, list[dict]]:
    """After docling converted: an answer to send instead, or None, and the notes, the walk of
    every file docling read for an include among them."""
    from substrate.extract import convert

    if watch is not None and watch.over:
        if watch.reads >= _MAX_INCLUDE_READS:
            return _refusal(reply, f"it includes files more than {_MAX_INCLUDE_READS:,} times, "
                                   "which this engine does not convert"), []
        if watch.chars > convert.LATEX_MAX_BYTES:
            return _refusal(reply, f"its includes read more than {convert.LATEX_MAX_BYTES:,} "
                                   "characters, which this engine does not convert"), []
        return _too_many(reply), []
    if watch is not None and watch.files:
        members: dict[str, str] = {}
        for rel, text in watch.files.values():
            members.setdefault(rel, text)       # each file's first text, in the order read
        try:
            walked = walked + _latex_walk(list(members.items()))
        except _TooMany:
            return _too_many(reply), []
        except Exception as e:  # noqa: BLE001 — an included file that cannot be walked hides includes
            return _refusal(reply, f"this docling cannot report includes: an included file could "
                                   f"not be walked ({type(e).__name__}: {e})"), []
    notes = _latex_notes(walked, watch.seen if watch is not None else [])
    if len(notes) > frames.MAX_NOTES:
        return _too_many(reply), []
    return None, notes


def _latex_text(data: bytes) -> str:
    """A LaTeX source's bytes decoded as docling's reader decodes them: UTF-8, else cp1252, else
    latin-1 (`docling/backend/latex/utils/encoding.py`)."""
    for encoding in ("utf-8", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _line_ends(text: str) -> list[int]:
    """Where each line ends, as a text-mode read ends them: at `\n`, `\r\n` or `\r`."""
    import re

    return [m.end() for m in re.finditer(r"\r\n|\r|\n", text)]


def latex_line(ends: list[int], at: int) -> int:
    """The line `at` is on, given `_line_ends` of its text."""
    import bisect

    return bisect.bisect_right(ends, at) + 1


def _latex_walk(texts: list[tuple[str | None, str]]) -> list[dict]:
    """The includes and unfollowed commands of each text, `(name, text)`, in order: the root's,
    named None, or each member's as docling read it, named by its path under the root's folder. The
    whole walk, parse and all, is bounded by `convert.LATEX_WALK_SECONDS` as docling bounds its own
    parse: in a thread joined with a timeout. Raises ImportError where docling's LaTeX reader is
    not whole, _TooMany past `frames.MAX_NOTES`, TimeoutError, and anything else the walk raises,
    which the caller answers as a refusal."""
    import threading

    from docling.backend.latex.utils.latex_context import LATEX_CONTEXT_DB
    from pylatexenc import latexwalker

    from substrate.extract import convert

    out: list = []

    def walk() -> None:
        try:
            found: list[dict] = []
            for name, text in texts:
                found += _walked(text, LATEX_CONTEXT_DB, latexwalker, name, len(found))
            out.append(found)
        except BaseException as e:  # noqa: BLE001 — handed back to the caller's thread
            out.append(e)

    thread = threading.Thread(target=walk, daemon=True)
    thread.start()
    thread.join(convert.LATEX_WALK_SECONDS)
    if not out:
        raise TimeoutError(f"not within {convert.LATEX_WALK_SECONDS} s")
    if isinstance(out[0], BaseException):
        raise out[0]
    return out[0]


def _walked(text: str, context, lw, file: str | None = None, before: int = 0) -> list[dict]:
    """`_latex_walk`'s work for one file, on its thread, `before` notes already found. Each note
    costs a bounded slice of `text`, never the text of its whole subtree, so a deeply nested source
    costs no more than a flat one. A member is all body: docling reads only what the body
    includes."""
    from substrate.extract import convert

    nodes = lw.LatexWalker(text, tolerant_parsing=True, latex_context=context).get_latex_nodes()[0]
    ends = _line_ends(text)

    def written(node, *after) -> str:
        """The command as written, through the nodes after it that complete it, at most `_SPAN`
        characters of it."""
        end = max([node.pos + node.len] + [n.pos + n.len for n in after])
        return text[node.pos:min(end, node.pos + _SPAN)]

    def has_document(nodelist, depth=0) -> bool:
        # As docling's `_find_document_env` looks, ten levels down.
        return depth <= 10 and any(
            isinstance(n, lw.LatexEnvironmentNode) and n.envname == "document"
            or has_document(_children(n), depth + 1) for n in nodelist or [] if n is not None)

    found: list[dict] = []

    def note(kind, macro, shown, node):
        if before + len(found) >= frames.MAX_NOTES:
            raise _TooMany
        found.append({"kind": kind, "macro": macro[:frames.MAX_SHORT], "command": _shown(shown),
                      "line": latex_line(ends, node.pos), "name": None, "read": False,
                      "file": file, "target": None, "why": None})

    def visit(nodelist, body: bool) -> None:
        nodelist = [n for n in nodelist or [] if n is not None]
        for i, node in enumerate(nodelist):
            if isinstance(node, lw.LatexCommentNode):
                continue
            if isinstance(node, lw.LatexEnvironmentNode):
                if node.envname in LATEX_CODE:
                    continue
                visit(_arguments(node), True)
                visit(node.nodelist, True)
                continue
            if isinstance(node, lw.LatexMacroNode):
                # What follows a command pylatexenc gave no arguments, as it is written.
                after = [n for n in nodelist[i + 1:i + 3]
                         if isinstance(n, (lw.LatexGroupNode, lw.LatexCharsNode))]
                if node.macroname in ("input", "include"):
                    note("include" if body else "preamble", node.macroname,
                         written(node) if any(_arguments(node)) else written(node, *after), node)
                elif node.macroname in convert.LATEX_UNFOLLOWED:
                    # At the top of the preamble, a command docling drops costs settings, not text.
                    kind = ("command" if body or node.macroname in convert.LATEX_WARNED_COMMANDS
                            else "preamble")
                    note(kind, node.macroname, written(node, *after), node)
                elif node.macroname == "@" and i + 1 < len(nodelist) and isinstance(
                        nodelist[i + 1], lw.LatexCharsNode):
                    # `\@input` and `\@@input`, which pylatexenc reads as `\@` and text.
                    chars = nodelist[i + 1].chars
                    at = len(chars) - len(chars.lstrip("@"))
                    if at < 2 and chars[at:].startswith("input") and not chars[at + 5:at + 6].isalpha():
                        note("command" if body else "preamble", "@" * (at + 1) + "input",
                             written(node, *after), node)
                if node.macroname != "verb":
                    visit(_arguments(node), True)
                continue
            visit(_children(node), True)

    # Outside a `document` environment, docling reads the whole source as its body. Inside the
    # preamble, only what is at the top is the preamble's own: one in a command's argument or a
    # group may be expanded into the body (`\AtBeginDocument{\input{x}}`, `\title{\input{x}}`).
    visit(nodes, file is not None or not has_document(nodes))
    return found


def _arguments(node) -> list:
    args = getattr(node, "nodeargd", None)
    return list(args.argnlist or []) if args is not None and args.argnlist else []


def _written(node) -> str:
    """A node docling parsed, as written, at most `_SPAN` characters of it, from pylatexenc's
    record of where it sits in its text."""
    state = getattr(node, "parsing_state", None)
    source = getattr(state, "s", None)
    if isinstance(source, str) and isinstance(node.pos, int) and isinstance(node.len, int):
        return source[node.pos:node.pos + min(node.len, _SPAN)]
    return node.latex_verbatim()[:_SPAN]


def _children(node) -> list:
    return list(getattr(node, "nodelist", None) or []) + _arguments(node)


# Docling's own lines, on the logger of its include branch, that `_watching` reads.
_LOADED = "Loaded input file: "
_SKIPPED = (("Path traversal attempt blocked for input file: ", "outside"),
            ("Invalid path for input file (different drive or traversal): ", "outside"),
            ("Circular \\input detected: ", "cycle"),
            ("\\input depth limit (10) reached, skipping: ", "depth"))
_FAILED = "Failed to load input file "


@contextlib.contextmanager
def _watching(watch: _Watch):
    """Docling's include branch, watched: each include it handles, with the name it read the
    include as, the path it read for it, and its own lines about it. Past `_MAX_INCLUDE_READS`
    reads, past `convert.LATEX_MAX_BYTES` characters read, or past `frames.MAX_NOTES` includes,
    every further include fails at once, so a source cannot expand without bound. The logger's
    level and handlers are put back as they were, however the conversion ends."""
    import logging

    from docling.backend.latex.handlers import macros

    mixin = macros.MacroHandlerMixin
    extract, decode = mixin._extract_macro_arg, macros.decode_latex_content
    log = logging.getLogger(macros.__name__)

    def file_of(node) -> str | None:
        source = getattr(getattr(node, "parsing_state", None), "s", None)
        return watch.files[id(source)][0] if id(source) in watch.files else None

    def named(self, node):
        value = extract(self, node)
        if getattr(node, "macroname", None) in ("input", "include"):
            if len(watch.seen) >= frames.MAX_NOTES:
                watch.over = True
            else:
                watch.seen.append({"macro": node.macroname, "command": _written(node),
                                   "name": value, "read": False, "file": file_of(node),
                                   "plain": _plain(node, value), "path": None, "decoded": False,
                                   "confirmed": False, "why": None})
        return value

    def read(path):
        from substrate.extract import convert

        if (watch.over or watch.reads >= _MAX_INCLUDE_READS
                or watch.chars > convert.LATEX_MAX_BYTES):
            watch.over = True
            raise RuntimeError("too many includes")
        content = decode(path)
        if watch.seen:
            record = watch.seen[-1]
            record["path"] = str(path)
            if isinstance(content, str) and Path(path).is_file():
                record["decoded"] = True
                watch.reads += 1
                watch.chars += len(content)
                rel = _under(Path(path), watch.root)
                if rel is not None:
                    watch.files[id(content)] = (rel, content)
        return content

    class Lines(logging.Handler):
        def emit(self, entry) -> None:
            try:
                said = entry.getMessage()
            except Exception:  # noqa: BLE001 — a line it cannot render says nothing
                return
            _heard(watch, said)

    handler, level = Lines(logging.DEBUG), log.level
    mixin._extract_macro_arg, macros.decode_latex_content = named, read
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    try:
        yield
    finally:
        log.setLevel(level)
        log.removeHandler(handler)
        mixin._extract_macro_arg, macros.decode_latex_content = extract, decode
        for record in watch.seen:
            record["read"] = record["decoded"] and record["confirmed"]
            if record["decoded"] and not record["confirmed"] and record["why"] is None:
                record["why"] = "failed"


def _heard(watch: _Watch, said: str) -> None:
    """One of docling's lines, applied to the include it is about. The success line confirms the
    last read of exactly its path, never one whose path merely starts or ends with it; a skip
    gives the last include of that name docling did not read its reason; a failed load marks the
    last unconfirmed read of that name failed."""
    if said.startswith(_LOADED):
        at = said[len(_LOADED):]
        for record in reversed(watch.seen):
            if record["path"] == at and record["decoded"] and not record["confirmed"]:
                record["confirmed"] = True
                return
        return
    for prefix, why in _SKIPPED:
        if said.startswith(prefix):
            name = said[len(prefix):]
            for record in reversed(watch.seen):
                if record["name"] == name and record["why"] is None and record["path"] is None:
                    record["why"] = why
                    return
            return
    if said.startswith(_FAILED):
        for record in reversed(watch.seen):
            if record["decoded"] and not record["confirmed"] and said.startswith(
                    f"{_FAILED}{record['name']}: "):
                record["why"] = "failed"
                return


def _under(path: Path, root: Path) -> str | None:
    """`path` as docling built it, relative to the root's folder, or None outside it."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return None


def _plain(node, name) -> bool:
    """Whether docling read an include's name exactly as it is written: one braced group whose
    text is the name (`\\input body` reads `b`; `ch~one` reads `chone`; `chapter_1` is as written)."""
    args = getattr(getattr(node, "nodeargd", None), "argnlist", None) or []
    arg = args[-1] if args else None
    if not isinstance(name, str) or type(arg).__name__ != "LatexGroupNode":
        return False
    try:
        return arg.latex_verbatim() == "{" + name + "}"
    except Exception:  # noqa: BLE001 — a group that cannot be shown is not one read as written
        return False


def _target(name: str) -> str | None:
    """The path docling reads for an include's name, under the root's folder: the name, with
    `.tex` added when it has no suffix (`macros.py`, the include branch). None when there is none."""
    from pathlib import PurePosixPath

    try:
        path = PurePosixPath(name)
        return str(path if path.suffix else path.with_suffix(".tex")) if name else None
    except ValueError:
        return None


def _latex_notes(walked: list[dict], seen: list[dict]) -> list[dict]:
    """The walk's notes, each include given what docling did with it when docling handled it
    (matched by its file and text, in order), then every include docling handled that the walk did
    not see (one docling's own preprocessing made)."""
    import collections

    notes = [dict(n) for n in walked]
    pending: dict[str, collections.deque] = {}
    # The body's first, in order, then the preamble's: docling reads the body, so one of each with
    # the same text is the body's to match.
    for n in sorted(notes, key=lambda n: n["kind"] == "preamble"):
        if n["macro"] in ("input", "include"):
            pending.setdefault((n["file"], n["command"]), collections.deque()).append(n)
    for record in seen:
        shown, name = _shown(str(record["command"])), str(record["name"] or "")
        target = _target(name)
        did = {"name": _shown(name), "read": record["read"],
               "target": target if target is not None and len(target) <= frames.MAX_PATH else None,
               "why": record["why"] or (None if record["plain"] else "written-differently")}
        queue = pending.get((record["file"], shown))
        if queue:
            # Docling reads some of the preamble too (`\title`'s argument, measured): an include
            # it handled there is one whose text reaches the note, so it is the body's.
            queue.popleft().update(kind="include", **did)
        else:
            notes.append({"kind": "include", "macro": record["macro"], "command": shown,
                          "line": None, "file": record["file"], **did})
    return notes


def _latex_unusable() -> str | None:
    """None when docling's seams report includes in this worker, or why they do not. Checked once,
    at the first LaTeX conversion: each name with the shape `_watching` wraps, then a canary of two
    files whose one include must be reported as read and reach the markdown."""
    if not _latex_state:
        _latex_state.append(_latex_canary())
    return _latex_state[0]


def _latex_canary() -> str | None:
    import inspect
    import tempfile

    try:
        from docling.backend.latex.handlers import macros
        from docling.backend.latex.utils.latex_context import LATEX_CONTEXT_DB  # noqa: F401
        from docling.datamodel.base_models import InputFormat
        from docling.document_converter import DocumentConverter
    except Exception as e:  # noqa: BLE001 — a reader that will not import cannot report
        return f"its LaTeX reader does not import ({type(e).__name__}: {e})"
    extract = getattr(getattr(macros, "MacroHandlerMixin", None), "_extract_macro_arg", None)
    decode = getattr(macros, "decode_latex_content", None)
    try:
        if not callable(extract) or list(inspect.signature(extract).parameters) != ["self", "node"]:
            return "its include handler is not the one this engine watches"
        if not callable(decode) or len(inspect.signature(decode).parameters) != 1:
            return "its include reader is not the one this engine watches"
    except (TypeError, ValueError):
        return "its include handler cannot be inspected"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            watch = _Watch(Path(tmp))
            root = Path(tmp) / "canary.tex"
            root.write_text("\\documentclass{article}\\begin{document}Canary words.\n"
                            "\\input{canary-part}\n\\end{document}\n", encoding="utf-8")
            (Path(tmp) / "canary-part.tex").write_text("Canarymarker words.\n", encoding="utf-8")
            with _watching(watch):
                result = DocumentConverter(allowed_formats=[InputFormat.LATEX]).convert(root)
            markdown = result.document.export_to_markdown()
    except Exception as e:  # noqa: BLE001 — a canary that fails is a docling that cannot report
        return f"its canary failed ({type(e).__name__})"
    if [(r["name"], r["read"]) for r in watch.seen] != [("canary-part", True)] or \
            "Canarymarker" not in markdown:
        return "it did not report the canary's include"
    return None


def _content_layers():
    """Include FURNITURE: the engine adjudicates those labels itself rather than let them vanish."""
    try:
        from docling_core.types.doc.labels import ContentLayer
    except ImportError:
        try:
            from docling_core.types.doc import ContentLayer
        except ImportError:
            return None
    return set(ContentLayer)


def _iter(doc):
    layers = _content_layers()
    if layers is not None:
        try:
            yield from doc.iterate_items(included_content_layers=layers)
            return
        except TypeError:
            pass
    yield from doc.iterate_items()


def _text_of(item, doc) -> tuple[str, str | None]:
    """Return (text, code_language). Tables render as markdown; everything else is text."""
    label = str(getattr(item, "label", "")).lower()
    if "table" in label:
        for attempt in (lambda: item.export_to_markdown(doc), lambda: item.export_to_markdown()):
            try:
                return attempt(), None
            except Exception:
                continue
        return (getattr(item, "text", "") or ""), None
    text = (getattr(item, "text", "") or "").strip()
    lang = getattr(item, "code_language", None)
    return text, (str(lang) if lang else None)


def _converter(models: Path):
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions(artifacts_path=str(models))
    opts.do_ocr = False  # both reference inputs carry real text layers
    opts.do_table_structure = True
    opts.accelerator_options = cpu_accelerator()
    return DocumentConverter(
        format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)}
    )


def extract_pdf(request: dict) -> dict:
    """One page batch of a PDF read with docling's models: its items, for the engine to assemble."""
    global _pdf_converter

    reply = {"v": frames.PROTOCOL, "id": request["id"]}
    models = _models()
    if models is None:
        return {**reply, "type": "unsupported", "error": "the PDF reader needs a models folder"}
    if (missing := _missing(reply)) is not None:
        return missing
    try:
        if _pdf_converter is None:
            _pdf_converter = _converter(models)
        result = _pdf_converter.convert(request["path"], page_range=(request["first"], request["last"]))
    except ImportError as e:
        return {**reply, "type": "needs_extra", "error": str(e)[:frames.MAX_SENTENCE]}
    except Exception as e:  # noqa: BLE001
        return {**reply, "type": "refused",
                "reason": f"docling could not read pages {request['first']}-{request['last']} — "
                          f"{e}"[:frames.MAX_SENTENCE]}
    try:
        items = [_item(item, result.document) for item, _level in _iter(result.document)]
    except Exception as e:  # noqa: BLE001 — docling's answer about these pages, every time
        return {**reply, "type": "refused",
                "reason": f"docling could not walk pages {request['first']}-{request['last']} — "
                          f"{e}"[:frames.MAX_SENTENCE]}
    return {**reply, "type": "items", "items": [item for item in items if item is not None]}


def _item(item, doc) -> dict | None:
    text, lang = _text_of(item, doc)
    if not text:
        return None
    prov = getattr(item, "prov", None)
    page = getattr(prov[0], "page_no", None) if prov else None
    height = left = None
    if prov and getattr(prov[0], "bbox", None):
        bb = prov[0].bbox
        height, left = round(abs(bb.t - bb.b), 1), round(bb.l, 1)
    return {
        "label": str(getattr(item, "label", "")).lower().split(".")[-1][:frames.MAX_SHORT],
        "text": text, "page": page if isinstance(page, int) and page >= 0 else None,
        "lang": lang[:frames.MAX_SHORT] if lang else None, "height": height, "left": left,
        "layer": str(getattr(item, "content_layer", "")).upper()[:frames.MAX_SHORT],
    }


HANDLERS = {"convert": convert_document, "extract_pdf": extract_pdf}


def wire(frame: dict) -> bytes:
    """A reply as the engine will read it, or a refusal when the engine would not accept it: too
    large, a number out of bounds, text that is not UTF-8. That is the document's answer, every
    time, so it must not reach the engine as a fault to retry and quarantine."""
    try:
        if frame["type"] == "converted":
            return frames.encode_converted(frame["id"], frame["markdown"], pages=frame["pages"],
                                           status=frame["status"], seconds=frame["seconds"],
                                           notes=frame["notes"])
        if frame["type"] == "items":
            return frames.encode_items(frame["id"], frame["items"])
        data = frames.encode(frame)
        frames.decode(data[:-1])
        return data
    except (frames.FrameError, ValueError, UnicodeError) as e:
        return frames.encode({"v": frames.PROTOCOL, "type": "refused", "id": frame["id"],
                              "reason": f"its conversion cannot be returned to the engine: "
                                        f"{e}"[:frames.MAX_SENTENCE]})


def main(argv: list[str] | None = None) -> int:
    """Serve requests until `bye` or end of input. argv: ROOT CPU_SECONDS LIFELINE."""
    argv = sys.argv[1:] if argv is None else argv
    # An engine started ignoring a stop keeps it ignored, and the spawn passes that on: the worker
    # must still die of the engine's SIGTERM, as it would have under the default.
    for s in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, signal.SIG_DFL)
    _limits(int(argv[1]))
    _watch_parent(int(argv[2]))
    # Frames go to a private copy of stdout; fd 1 becomes stderr, so a library that prints cannot
    # put a line into the frame stream.
    out = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def send(data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[out.write(view):]

    preload()
    send(frames.encode(hello()))
    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline(frames.MAX_LINE + 1)
        if not line:
            break
        request = frames.decode(line.rstrip(b"\n"))
        if request["type"] == "bye":
            break
        handler = HANDLERS.get(request["type"])
        if handler is None:
            raise frames.FrameError(f"{request['type']} is not a request")
        send(wire(handler(request)))
    # Exit now: the answer is sent, and an interpreter's teardown after torch can outlast the
    # engine's grace period, which would throw a good conversion away.
    sys.stderr.flush()
    os._exit(0)
