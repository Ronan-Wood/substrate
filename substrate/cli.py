"""substrate — ingest reference documents into markdown + chunks.

    ingest  PATH --out DIR                                   (format detected from the path)
    ingest  --pdf X --doc-class reference-frozen --out DIR    (the PDF arm, unchanged)
    formats                                                   (what is accepted, and what is not)
    verify  DIR

Ingestion is deterministic for a pinned extractor: no model generates text anywhere in this
path. Outputs are files; the blast radius is a directory.

Exit codes, and the split is the point: **2 is an INPUT problem** (no such file, a format this
engine will not attempt, bytes it cannot decode) and **3 is a GATE** (the class policy, the spine
contract, A18 coverage, or a conversion whose faithfulness could not be established). A 2 says
"give me a different file"; a 3 says "this file is not safe to index and here is what is wrong
with it". A quarantined file is a 3, and so is a LaTeX source that includes another file. An
ingest stopped by Ctrl-C, SIGTERM or SIGHUP while it converts exits 128 plus the signal.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

from substrate import blobs, classes, identity, private, prune, refresh, render, scopes, writelog
from substrate import freshness
from substrate import quarantine as _quarantine
from substrate.checks import document_checks, partition_check_failures
from substrate.paths import ModelsFolderError, internal_cache_footprint, models_folder


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False, sort_keys=True) for r in rows) + "\n",
        encoding="utf-8",
    )


def _store_original(doc, copy: Path | None = None) -> None:
    """Keep the original `doc` was read from in the blob store. Raises blobs.BlobError.

    `copy` is the ingest's private copy of it (`extract.snapshot`): the bytes that were read,
    whatever the file at `source_path` holds by now.

    Stored only when the file at `source_path` IS the original the note declares — its own checksum
    equals `source_sha256`. A markdown file that declares a different source (the engine's own
    output, re-ingested) is not that original, and filing it under its own checksum would store
    something no note names.
    """
    if not doc.note_sha256 or doc.note_sha256 != doc.source_sha256:
        print(f"original  : not stored — {Path(doc.source_path).name} declares its original "
              f"({doc.source_sha256[:12]}…) rather than being it")
        return
    try:
        r = blobs.put(copy or Path(doc.source_path), expected=doc.source_sha256)
    except OSError as e:
        named = doc.source_path if e.filename in (None, str(copy)) else e.filename
        raise blobs.BlobError(f"{named}: {e.strerror or e}.") from e
    if r.outcome == "discarded":
        print(f"original  : not stored — {r.checksum[:12]}… was forgotten "
              "(`substrate blobs forget`), and stays forgotten")
    else:
        print(f"original  : {r.outcome} in the blob store as {r.checksum[:12]}…")


def _store_failed(e: Exception) -> int:
    print(f"\nFATAL (blob store): {e} Nothing was written; the original could not be kept.",
          file=sys.stderr)
    return 2


def cmd_ingest(args: argparse.Namespace) -> int:
    """Ingest ONE source document, whatever it is. The format is detected, not declared.

    Three arms behind one command, chosen by `extract.convert.spec_for`:

      * **pdf** — the PDF's own text layer, with Apple's recognizer for scanned pages, or docling's
        batched extractor when `--docling-models` names its models. Still the only arm that
        REQUIRES `--doc-class`. Reached by a `.pdf` path or by `--pdf`.
      * **markdown / text** — the markdown reader, no Docling or torch. Reached by `.md`/`.txt` or
        by `--md` (which forces this arm regardless of extension, as `ingest-md` always has).
      * **converted** — DOCX/PPTX/XLSX/HTML/CSV/VTT/AsciiDoc/LaTeX/email/EPUB/image, converted to
        markdown by Docling and then handed to the SAME `ingest_markdown` body a vault note goes
        through. So every one of them clears the class policy, the spine contract and A18.

    `--pdf` and `--md` are retained because compose and tooling name them; the positional path is
    the addition.
    """
    from substrate.extract import convert

    given = [v for v in (getattr(args, "path", None), args.pdf, args.md) if v]
    if len(given) != 1:
        print("FATAL: name exactly one input — a path, or --pdf PATH, or --md PATH",
              file=sys.stderr)
        return 2
    src = Path(given[0]).expanduser()
    if not src.exists():
        print(f"FATAL: no such file: {src}", file=sys.stderr)
        return 2

    if args.pdf:
        spec = convert.PDF
    elif args.md:
        spec = convert.MARKDOWN  # an explicit declaration: read it as markdown whatever it is named
    else:
        try:
            spec = convert.spec_for(src)
        except convert.UnsupportedFormat as e:
            print(f"FATAL (format): {e}", file=sys.stderr)
            return 2

    if getattr(args, "reconvert", False):
        from substrate.extract import convert_cache

        if not convert_cache.cacheable(spec):
            kept = ", ".join(s.token for s in convert.ACCEPTED if convert_cache.cacheable(s))
            print(f"FATAL: --reconvert applies only to the formats the conversion cache keeps "
                  f"({kept}). {src.name} is read as {spec.token}, which it does not keep, so the "
                  "flag would change nothing.", file=sys.stderr)
            return 2

    # The models folder is checked only for a format that uses it: a .docx needs no weights, so an
    # unplugged models drive must not stop one from importing.
    models = None
    if spec.uses_models and args.docling_models:
        try:
            models = models_folder(args.docling_models)
        except ModelsFolderError as e:
            # A PREFERENCE, NOT AN ASSERTION. Model weights usually live on an external drive, and
            # refusing every import while it is unplugged is worse than reading the document without
            # them — which is what happens when no folder is named at all. Loud on stderr, and
            # run.json records which reader actually ran.
            print(f"WARNING (models): {e}", file=sys.stderr)
            print(f"WARNING (models): reading {src.name} without them.", file=sys.stderr)

    if spec.arm == "pdf":
        if not args.doc_class:
            print("FATAL: --doc-class is required for PDF and only for PDF. The other formats "
                  f"default to ABSENCE (stored as {classes.UNCLASSIFIED_CLASS}, retrieved by "
                  "default, drawn as undeclared); the PDF arm has always demanded a declaration "
                  f"and relaxing that is a separate decision. Choose one of "
                  f"{sorted(classes.DECLARABLE_CLASSES)}.", file=sys.stderr)
            return 2
        return _converting(lambda: _from_snapshot(
            src, lambda snap: _ingest_pdf(args, src, models, snap)))
    if spec.arm in ("markdown", "text"):
        return _ingest_markdown_file(args, src, spec)
    return _converting(lambda: _from_snapshot(
        src, lambda snap: _ingest_converted(args, src, spec, models, snap)))


def _converting(run) -> int:
    """Run an ingest that starts a conversion worker. Ctrl-C, SIGTERM and SIGHUP while it converts
    kill the worker's process group (`convert.through_worker`) and exit 128 + the signal, as a
    shell reports it; nothing has been written by then. Once the conversion is done they act as
    they always have."""
    import signal

    from substrate.extract import worker_client

    try:
        return run()
    except worker_client.Interrupted as e:
        print(f"\nFATAL (interrupted): {signal.Signals(e.signum).name}; the conversion was stopped "
              "and nothing was written.", file=sys.stderr)
        return 128 + e.signum
    except worker_client.WorkerUnavailable as e:
        print(f"\nFATAL (converter): {e}", file=sys.stderr)
        return 2


def _from_snapshot(src: Path, run) -> int:
    """`run(snapshot)` on the ingest's one read of `src` (`extract.snapshot`), which every reader,
    the probes and the blob store take."""
    from substrate.extract import snapshot
    from substrate.extract.convert import printable

    try:
        with snapshot.snapshot(src) as snap:
            return run(snap)
    except snapshot.SourceUnreadable as e:
        print(f"\nFATAL (read): {printable(str(e))}", file=sys.stderr)
        return 2
    except snapshot.CopyFailed as e:
        print(f"\nFATAL (engine): {printable(str(e))}", file=sys.stderr)
        return 2


def _moved_on(snap) -> None:
    from substrate.extract.convert import printable

    if snap.moved_on():
        print(f"WARNING (source): {printable(snap.source.name)} changed while it was read; this "
              "note is of the bytes read when the ingest began. Ingest it again once nothing is "
              "writing to it.",
              file=sys.stderr)


def _ingest_pdf(args: argparse.Namespace, pdf: Path, models: Path | None, snap) -> int:
    from substrate.chunk.chunker import chunk
    from substrate.extract import convert
    from substrate.extract.pdftext_arm import PdfReadError, TextLayerExtractor
    from substrate.markdown.emit import emit, frontmatter

    pages = None
    if args.pages:
        a, b = args.pages.split("-")
        pages = (int(a), int(b))
        # A range that starts past the last page is a usage error, not a document
        # the class policy refuses for having no title. Check it before making
        # --out or starting either reader.
        import pypdfium2 as pdfium

        try:
            with pdfium.PdfDocument(str(snap.path)) as d:
                count = len(d)
        except pdfium.PdfiumError as e:
            print(f"\nFATAL (read): {pdf.name} could not be opened as a PDF ({e}). A password-protected "
                  "PDF has to be saved without its password first.", file=sys.stderr)
            return 2
        if pages[0] > count:
            print(
                f"FATAL: --pages starts at page {pages[0]} but the PDF has {count} "
                f"page{'s' if count != 1 else ''}",
                file=sys.stderr,
            )
            return 2

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    if models is not None:
        from substrate.extract.docling_arm import DoclingExtractor

        extractor = DoclingExtractor(models, batch_pages=args.batch, quarantine=blobs.root,
                                     retry_quarantined=getattr(args, "retry_quarantined", False))
        print(f"reader    : docling, with the models in {models}")
    else:
        extractor = TextLayerExtractor()
        print("reader    : the PDF's own text layer; Apple's recognizer for pages without one")
    print(f"ingesting : {pdf.name}  class={args.doc_class}")

    try:
        doc = extractor.extract(snap.path, args.doc_class, pages=pages, checksum=snap.checksum)
        doc.source_path = str(pdf)
    except PdfReadError as e:
        print(f"\nFATAL (read): {e}", file=sys.stderr)
        return 2
    except convert.ConversionRefused as e:
        print(f"\nFATAL (conversion): {e}", file=sys.stderr)
        return 3
    except convert.Quarantined as e:
        print(f"\nFATAL (quarantined): {e}", file=sys.stderr)
        return 3
    except convert.ConverterUnsupported as e:
        print(f"\nFATAL (converter): {e}", file=sys.stderr)
        return 2
    except ImportError as e:
        # docling's reader, which is an extra. Exit 2, as for any other converter that cannot run:
        # nothing was read. `ConverterMissing`: the extra is not installed (`need_extra`), or the
        # worker could not load a piece of it, such as `docling-parse` in a `convert`-only install.
        # The text layer is the core's, so a module missing there is a fault, as is the engine's own.
        if models is None or convert.engine_import_fault(e):
            raise
        print(f"\nFATAL (converter): {convert.needs_extra(convert.PDF, e)} The PDF's own text layer "
              f"needs nothing installed: run without --docling-models.", file=sys.stderr)
        return 2

    try:
        meta = classes.apply(doc)
    except classes.ClassPolicyError as e:
        print(f"\nFATAL (class policy): {e}", file=sys.stderr)
        return 3

    body, estats = emit(doc)
    chunks, cstats = chunk(doc)

    try:
        _store_original(doc, copy=snap.path)
    except blobs.BlobError as e:
        return _store_failed(e)

    (out / "document.md").write_text(frontmatter(doc, {"version_source": None}) + body, "utf-8")
    # EVERY block, including furniture we dropped and contents we excluded (char_start=-1).
    # Retaining them is what makes the drop auditable — a silently discarded block cannot be
    # distinguished from one that was never extracted.
    _write_jsonl(out / "blocks.jsonl", [b.to_json() for b in doc.blocks])
    _write_jsonl(out / "chunks.jsonl", [c.to_json() for c in chunks])

    run = {
        "doc_id": doc.doc_id,
        "source": str(pdf),
        "source_sha256": doc.source_sha256,
        "note_sha256": doc.note_sha256,
        "pages": doc.source_pages,
        "elapsed_s": round(time.monotonic() - t0, 1),
        "class": meta,
        # The reader beside its statistics, so reconcile records which one built this index rather than
        # defaulting to docling, which stopped being the only PDF reader.
        "extract": {**doc.extract_confidence, "extractor": doc.extractor,
                    "extractor_arm": doc.extractor_arm, "layout_model": doc.layout_model},
        "emit": estats,
        "chunk": cstats,
        "coverage": round(cstats["sum_chunk_chars"] / max(len(body), 1), 4),
        "internal_cache": internal_cache_footprint(),
    }
    (out / "run.json").write_text(json.dumps(run, indent=2, ensure_ascii=False), "utf-8")

    print(f"\n  title      : {meta['title']}")
    if meta.get("version"):
        print(f"  version    : {meta['version']}  ({meta.get('version_date')})")
    print(f"  body       : {len(body):,} chars")
    print(f"  passages   : {cstats['passages']}  outlines: {cstats['outlines']}")
    print(f"  sizes      : p5={cstats['chars_p5']} p50={cstats['chars_p50']} p95={cstats['chars_p95']}")
    print(f"  well-formed: {cstats['well_formed_pct']}%  (fragments: {cstats['short_fragments']})")
    print(f"  coverage   : {run['coverage']}")
    print(f"  elapsed    : {run['elapsed_s']}s")
    print(f"  internal   : {run['internal_cache']}")
    print(f"\nwrote -> {out}")
    _moved_on(snap)
    return 0


def cmd_ingest_md(args: argparse.Namespace) -> int:
    """`ingest-md --md X` — retained verbatim; compose and tooling name it.

    Equivalent to `ingest --md X`, and delegates to the same body so the two cannot drift.
    """
    from substrate.extract import convert

    src = Path(args.md).expanduser()
    if not src.exists():
        print(f"FATAL: no such file: {src}", file=sys.stderr)
        return 2
    return _ingest_markdown_file(args, src, convert.MARKDOWN)


def _ingest_markdown_file(args: argparse.Namespace, src: Path, spec) -> int:
    """Markdown (or plain text) → canonical Document → chunks. The single-file vault path.

    A thin wrapper over ``markdown.ingest.ingest_markdown`` (the one shared body, used by the
    manifest-composition path too). Standalone ingest DECLARES NO SPINE AT ALL: the origin below
    drops whatever the file said about status/doc_type/confidence/domains/doc_id before validation
    runs, so every one of them resolves to its absence default (`active` / `reference` / `unjudged`
    / none). The spine gates therefore have nothing to refuse here — they are not lenient, they are
    inapplicable, and the file that reaches them is not the one that made the claim. `compose` is
    where a declaration is believed, because there the operator wrote it into their own vault, and
    that is the path the gates run on. The three axes an ingested source needs
    are supplied afterwards by the `_meta.md` beside it — the channel the Library already uses.

    Plain text rides the SAME reader. A file with no declared title and no heading takes its file
    name as its title, as a vault note and a converted file do.
    """
    from substrate.markdown.ingest import (CoverageError, OutputDirError, UnretrievableError,
                                           ingest_markdown)
    from substrate.models import SourceOrigin
    from substrate.spine import SpineError

    out = Path(args.out).expanduser()
    print(f"ingesting : {src.name}  ({spec.token})")

    # ALWAYS an origin, because this function IS the foreign-document path: `ingest <file>` (line 89)
    # and `ingest-md --md` (line 170) both land here, while `compose` — the one path where a note's
    # frontmatter IS authoritative, because the operator wrote it into their own vault — calls
    # `ingest_markdown` directly with none. So `origin is not None` reads as "this file was handed to
    # us", which is precisely the condition under which its spine must not be believed; see the block
    # in `markdown/ingest.py`.
    #
    # It was previously set only for the `text` arm, which left `--md` trusted: the exact arm the
    # Library's "read it as markdown anyway" control uses. That also left `--md` outside the
    # zero-chunk `UnretrievableError` gate, which is armed by the same flag.
    #
    # No `title`: `src` is the real file, so with no title and no heading `ingest_markdown` takes its
    # file name, for a `.md` as for a `.txt`, as the same file composed in a vault does.
    origin = SourceOrigin(source_format=spec.token)

    try:
        # Standalone ingest carries no composition provenance — vault/tier are set only by the
        # `compose` path (from the resolved manifest), which calls ingest_markdown() directly.
        r = ingest_markdown(src, out, doc_class=args.doc_class, require_status=False, origin=origin,
                            before_write=_store_original)
    except blobs.BlobError as e:
        return _store_failed(e)
    except OutputDirError as e:
        print(f"\nFATAL (--out): {e}", file=sys.stderr)
        return 2
    except ValueError as e:  # over-size file or non-UTF-8 bytes — refuse cleanly, no traceback
        print(f"\nFATAL: cannot read {src.name}: {e}", file=sys.stderr)
        return 2
    except classes.ClassPolicyError as e:
        print(f"\nFATAL (class policy): {e}", file=sys.stderr)
        return 3
    except SpineError as e:
        print(f"\nFATAL (spine): {e}", file=sys.stderr)
        return 3
    except CoverageError as e:
        print(f"\nFATAL (A18): {e}", file=sys.stderr)
        return 3
    except UnretrievableError as e:
        print(f"\nFATAL (unretrievable): {e}", file=sys.stderr)
        return 3

    _print_ingest_result(r, out)
    return 0


def _ingest_converted(args: argparse.Namespace, src: Path, spec, models: Path | None, snap) -> int:
    """A non-PDF, non-markdown document → Docling markdown → the SAME gate-enforcing ingest body.

    The markdown is a temporary derivative and is thrown away: `document.md` in the output dir is
    the artifact of record, and a second copy of the same body would be a second thing to keep in
    agreement. Identity does NOT travel with the temp file — see `models.SourceOrigin`.
    """
    from substrate.extract import convert
    from substrate.extract.apple_arm import AppleReaderUnavailable
    from substrate.extract.base import doc_id_from
    from substrate.markdown.ingest import (CoverageError, OutputDirError, UnretrievableError,
                                           ingest_markdown)
    from substrate.models import SourceOrigin
    from substrate.spine import SpineError

    out = Path(args.out).expanduser()
    try:
        conv = convert.to_markdown(snap.path, spec, models=models, quarantine=blobs.root,
                                   retry_quarantined=getattr(args, "retry_quarantined", False),
                                   checksum=snap.checksum,
                                   reconvert=getattr(args, "reconvert", False))
    except convert.ConversionRefused as e:
        print(f"\nFATAL (conversion): {e}", file=sys.stderr)
        return 3
    except convert.Quarantined as e:
        print(f"\nFATAL (quarantined): {e}", file=sys.stderr)
        return 3
    except AppleReaderUnavailable as e:
        # Said as `formats` says it, naming another reader only where one would work.
        print(f"\nFATAL (converter): {str(e).rstrip('.')}. "
              f"{convert.image_remedy(convert.installed_extras())}", file=sys.stderr)
        return 2
    # The two ways the CONVERTER, rather than the document, is what is wrong. Both exit 2 and both
    # follow the precedent already in `convert.REFUSED`: ".odt … needs the `odfdo` package, which is
    # not installed in this venv" is an exit-2 refusal today, so "docling itself is not installed"
    # cannot be a 3 — a 3 says "this file is not safe to index", and nothing was read.
    #
    # `ConverterMissing` is an ImportError: the extra is not installed, or the worker could not load
    # a piece of docling (`ocrmac` in a `convert`-only install). Uncaught, it printed a traceback out
    # of a command whose whole contract is a legible 2-vs-3 split. One of the engine's own imports
    # failing is a bug, and keeps its traceback.
    except ImportError as e:
        if convert.engine_import_fault(e):
            raise
        print(f"\nFATAL (converter): {convert.needs_extra(spec, e)} The markdown and text arms need "
              f"nothing installed; `--md` reads the file as markdown.", file=sys.stderr)
        return 2
    except convert.ConverterUnsupported as e:
        # The worker's docling does not name this format — the format table and the installed
        # docling disagreeing, which an upgrade can cause and which is neither a bad file nor a
        # failed gate.
        print(f"\nFATAL (converter): this docling build cannot be asked for {spec.token} — {e}. "
              f"The format table and the installed docling disagree; `substrate formats` lists "
              f"what this build was verified against.", file=sys.stderr)
        return 2

    origin = SourceOrigin(
        source_format=spec.token,
        path=str(src),
        sha256=conv.source_sha256,
        doc_id=doc_id_from(src.stem, conv.source_sha256),
        extractor=conv.extractor,
        extractor_arm=conv.arm,
        pages=conv.pages,
        title=classes.title_from_filename(src.name),
        stats=conv.stats,
    )

    with tempfile.TemporaryDirectory(prefix="substrate-convert-") as td:
        tmp = Path(td) / f"{src.stem}.md"
        tmp.write_text(conv.markdown, "utf-8")
        try:
            r = ingest_markdown(
                tmp, out, doc_class=args.doc_class, require_status=False, origin=origin,
                before_write=lambda doc: _store_original(doc, copy=snap.path),
            )
        except blobs.BlobError as e:
            return _store_failed(e)
        except OutputDirError as e:
            print(f"\nFATAL (--out): {e}", file=sys.stderr)
            return 2
        except ValueError as e:
            print(f"\nFATAL: cannot read the converted markdown for {src.name}: {e}",
                  file=sys.stderr)
            return 2
        except classes.ClassPolicyError as e:
            print(f"\nFATAL (class policy): {e}", file=sys.stderr)
            return 3
        except SpineError as e:
            print(f"\nFATAL (spine): {e}", file=sys.stderr)
            return 3
        except CoverageError as e:
            print(f"\nFATAL (A18): {e}", file=sys.stderr)
            return 3
        except UnretrievableError as e:
            print(f"\nFATAL (unretrievable): {e}", file=sys.stderr)
            return 3

    _print_ingest_result(r, out)
    _moved_on(snap)
    return 0


def cmd_formats(args: argparse.Namespace) -> int:
    """What this engine will ingest, what it will not, and why not."""
    from substrate.extract import convert

    rows = convert.table()
    w0 = max(len(r[0]) for r in rows)
    w1 = max(len(r[1]) for r in rows)
    w2 = max(len(r[2]) for r in rows)
    print(f"  {'format':<{w0}}  {'extensions':<{w1}}  {'doc class':<{w2}}  note")
    for token, exts, cls, note in rows:
        print(f"  {token:<{w0}}  {exts:<{w1}}  {cls:<{w2}}  {note}")
    print(f"\n  doc class: a file EXTENSION is evidence about the container, not the document, so "
          f"every\n  detected format defaults to ABSENCE — stored as "
          f"{classes.UNCLASSIFIED_CLASS}, retrieved by default,\n  drawn as undeclared. Declare "
          f"one with --doc-class {sorted(classes.DECLARABLE_CLASSES)}.\n  PDF is the exception "
          f"and requires it, as it always has.")
    return 0


def _print_ingest_result(r, out: Path) -> None:
    run, rstats, cstats = r.run, r.run["extract"], r.run["chunk"]
    print(f"\n  title      : {r.title}")
    if run["class"].get("version"):
        print(f"  version    : {run['class']['version']}  ({run['class'].get('version_date')})")
    print(f"  status     : {r.status}  ·  doc_type {r.doc_type}"
          + f"  ·  confidence {r.confidence}"
          + (f"  ·  domains {r.domains}" if r.domains else "")
          + (f"  ·  supersedes {','.join(run['spine']['supersedes'])}"
             if run["spine"]["supersedes"] else "")
          + (f"  ·  superseded_by {run['spine']['superseded_by']}"
             if run["spine"]["superseded_by"] else ""))
    print(f"  blocks     : {rstats['blocks']}  "
          f"(headings {rstats['headings']} · code {rstats['code']} · "
          f"tables {rstats['tables']} · list {rstats['list_items']})")
    print(f"  body       : {r.body_chars:,} chars")
    print(f"  passages   : {cstats['passages']}  outlines: {cstats['outlines']}")
    print(f"  sizes      : p5={cstats['chars_p5']} p50={cstats['chars_p50']} p95={cstats['chars_p95']}")
    print(f"  well-formed: {cstats['well_formed_pct']}%  (fragments: {cstats['short_fragments']})")
    print(f"  A14 re-emit coverage    : {run['coverage']}")
    print(f"  A18 source→chunk coverage: {r.source_coverage}")
    # The raw→markdown gate, printed with its probe. `null` reads as "nobody measured this", which
    # is a different claim from 1.0 and must stay one on screen as well as in run.json.
    if "raw_coverage" in rstats:
        print(f"  raw→markdown coverage    : {rstats['raw_coverage']}  "
              f"(probe: {rstats['raw_coverage_probe']})")
    print(f"  format     : {run['source_format']}  ·  title from {rstats.get('title_source')}")
    print(f"  elapsed    : {run['elapsed_s']}s")
    print(f"\nwrote -> {out}")

    # A bare `None` on the coverage line is honest and easy to miss, and this is the ONE hole the
    # widened surface still has: with no independent reading, content Docling lost on the way into
    # the markdown is undetectable — A18 measures markdown→chunks, so it reports 1.0 over whatever
    # survived. Measured 2026-08-04 on a four-line JPEG: RapidOCR dropped the third line entirely,
    # and every gate stayed green. So the absence of evidence is said out loud, on stderr, rather
    # than left as a null for someone to interpret.
    #
    # THE CONDITION IS THE NULL, not the probe's name. Keying on `unavailable` meant a DOCX/PPTX/
    # XLSX/HTML whose probe CRASHED — recorded under the probe's own name — printed a bare `None`,
    # skipped the 0.95 gate and exited 0 silently, which is the one shape this warning exists for.
    # Still exit 0 and still a warning: `convert.raw_text` is explicit that a broken instrument does
    # not get to refuse a file the conversion itself reported as whole.
    if "raw_coverage" in rstats and rstats.get("raw_coverage") is None:
        from substrate.extract import convert

        probe = rstats.get("raw_coverage_probe", convert.UNAVAILABLE)
        err = rstats.get("raw_coverage_probe_error")
        why = (f"{run['source_format']} has no independent raw-text probe"
               if probe == convert.UNAVAILABLE
               else f"the {probe} probe measured nothing"
                    + (f" ({err})" if err else ""))
        print(
            f"\nWARNING: {why}, so raw→markdown\n"
            "  coverage is UNMEASURED, not verified. A18 above only proves the converted markdown\n"
            "  reached the chunks — it cannot see content lost before that. Spot-check the body.",
            file=sys.stderr,
        )


_DB_FAMILY = re.compile(r".+\.db(-wal|-shm|-journal)?")


def _a_new_tree_in_the_engines_folder(root: Path) -> bool:
    """Whether `root` is not there yet, sits directly in the engine's index folder, and that
    folder holds only what the engine writes there: index databases (and their SQLite side files),
    ingest trees, and hidden files. A folder that is not there yet holds nothing either."""
    home = scopes.real_path(scopes.index_home())
    if root.parent != home or os.path.lexists(root):
        return False
    try:
        children = list(os.scandir(home))
    except FileNotFoundError:
        return True
    except OSError:
        return False
    for c in children:
        if c.is_symlink():
            return False
        if c.is_file() and (c.name.startswith(".") or _DB_FAMILY.fullmatch(c.name)):
            continue
        if c.is_dir() and _not_an_ingest_tree(Path(c.path)) is None:
            continue
        return False
    return True


def _not_an_ingest_tree(root: Path) -> str | None:
    """WHY `root` is not a tree of ingest directories this engine wrote, or None when it is one:
    every child a directory with a `document.md` and a `run.json`, and at least one of them.

    AN EMPTY DIRECTORY DOES NOT QUALIFY, though it did while this answered "is there anything in
    here to lose". That is the wrong question for the one caller: an empty `attachments/` inside a
    vault is as much a vault as a full one, and the compose is about to fill whichever it is
    handed. Emptiness says nothing about WHERE the directory is, and where is the whole question.

    IT NAMES THE CHILD THAT DISQUALIFIED IT rather than answering yes/no. This is the only thing
    standing between a scope and a refusal it cannot act on: one directory left half-written by an
    interrupted compose (a `document.md`, no `run.json`) makes the whole root "not a tree", and a
    bare refusal sends the operator looking through hundreds of ingest directories for it.

    JUDGED BY SHAPE, NOT BY THE REGISTRY. A registry row can name a directory that has since become
    something else, and the rows written before `_refuse_index_root` ran on every compose name
    whatever `--index-root` was handed to one; trusting the row let a `--clean` remove a vault's
    attachments. The app also derives its index root two ways (with and without the scope roster
    loaded), so its own trees are not always the registered spelling.
    """
    try:
        children = list(root.iterdir())
    except OSError as e:
        # A DIRECTORY THAT IS NOT THERE IS NOT A TREE. It used to be waved through as one — "a
        # compose creating it can be losing nothing" — and a path inside a vault nobody could name
        # is created by the compose that fills it, so "not there yet" proved nothing at all.
        return "it does not exist yet" if not root.exists() else f"it cannot be read ({e})"
    if not children:
        return "it is empty, which says nothing about where it is"
    for child in children:
        # EVERY stat is inside the try: `is_dir()`/`is_file()` raise on an unreadable entry before
        # Python 3.13 and answer False after, and a guard that raises is a traceback rather than a
        # refusal. Unreadable therefore reads as "not an ingest tree", which refuses.
        try:
            # A hidden FILE is not content: `.DS_Store` appears in any directory Finder has opened,
            # and refusing over one would stop every recording's recompose. A hidden directory still
            # has to be an ingest directory — `.obsidian/` is what a vault keeps in one.
            if child.name.startswith(".") and child.is_file():
                continue
            if not child.is_dir():
                return f"{child.name} is a file, not an ingest directory"
            # `lstat`, as the note check uses: a dangling `document.md` still marks an ingested
            # note, and the two must not disagree about what a note is.
            os.lstat(child / "document.md")
            os.lstat(child / "run.json")
            # An ingest directory holds FILES. A directory inside one is something that was put
            # there, and a vault parked two levels down is invisible to a one-level check.
            for grandchild in child.iterdir():
                if grandchild.is_dir():
                    return f"{child.name}/{grandchild.name} is a directory inside an ingest one"
        except (OSError, ValueError) as e:
            missing = [n for n in ("document.md", "run.json")
                       if not (child / n).is_symlink() and not (child / n).exists()]
            why = f"has no {' or '.join(missing)}" if missing else f"cannot be read ({e})"
            return f"{child.name} {why}"
    return None


def _refuse_index_root(index_root: Path, scope, *, db: Path,
                       registry: str | Path | None, removing: bool) -> str:
    """Why this `--index-root` must NOT be composed into, or "" if it is safe.

    RUN ON EVERY COMPOSE. `removing` says only whether this one will `rmtree` the directory first,
    and it gates the four refusals that are about DELETION. The rest are about what the directory
    IS, and they used to run only under `--clean` — so a plain compose wrote an ingest tree into
    whatever it was handed and REGISTERED it as one. That is how a registry comes to name a tree
    inside a vault, which is the state the shape check (`_not_an_ingest_tree`) then has to be safe
    over; and how a scope comes to be registered at a directory holding its siblings' indexes,
    which leaves its own `--clean` refused until someone edits the registry by hand. Both are
    refused where they are still cheap to fix, instead of only once they are load-bearing.

    `--clean` exists to drop a stale index dir, and an index dir is disposable by design. A VAULT
    is not: it is the source of truth, it is markdown a human wrote, and the vaults live one
    directory away from the index roots in `~/.substrate/scopes.toml`, so the two get typed into
    the same command. Nothing stopped `--index-root ~/vaults/atlas-vault --clean` from
    recursively deleting 272 hand-written notes.

    Nor is ANOTHER SCOPE'S INDEX. Every scope keeps its db and ingest tree side by side under one
    directory, and neither looks authored — a db is not markdown, a tree holds only `document.md`
    — so `--index-root out-vault --clean`, one segment off the default, deleted all of them (#23).
    Nor is this compose's own `--db`, which a directory holding it would take along, nor a
    directory INSIDE another scope's ingest tree, which would take part of it.

    Nor is ANY registered scope's vault, or a vault it inherits: a directory with nothing authored
    in it — attachments, `.obsidian/`, an empty folder — passes the markdown check, and only this
    scope's own vaults used to be looked at.

    Seven refusals, cheapest first: a symlinked index root (`--clean` only); a manifest here or
    above; a vault this scope composes; this compose's own `--db` (`--clean` only); a vault a
    REGISTERED scope composes, or a scope whose inherited vaults cannot be known at all; a
    registered index inside `root`, or a registered tree around it; markdown this tool did not
    write (`--clean` only).

    THE THREE THAT STAY DESTRUCTIVE-ONLY are the ones whose whole subject is what `rmtree` would
    take. A link is refused because `rmtree` will not remove one; a `--db` inside the root because
    the removal would take the database being written; markdown because a directory that looks
    authored must not be DELETED — writing a generated tree beside it is recoverable, and the
    manifest check below catches the case that is not.

    THE MARKDOWN ONE IS THE KNOWN ASYMMETRY, decided rather than overlooked: a plain compose into a
    folder of hand-written markdown that is not a vault still succeeds and registers, and every
    later `--clean` of that scope is then refused — the wedge the `held` branch above is widened to
    prevent. It is accepted here because this is the only refusal that SCANS the directory rather
    than comparing paths: `rglob` over the ingest tree on every compose would put a full recursive
    walk on each refresh tick of each scope, and the app's recurring path composes without
    `--clean`. The class it uniquely catches is a loose notes folder, which costs a wedged
    `--clean` — not a vault, which the manifest check refuses on its own.

    THE UNKNOWABLE-CHAIN BRANCH IS NEITHER — it runs on every compose, gated on shape alone. It is
    the only check that sees an inherited vault whose owning scope no longer resolves: such a vault
    carries no manifest, so the manifest check cannot see it, and `registered_vaults` names it
    nowhere. Gating it on `removing` let a plain compose write an ingest tree INTO one and register
    it; gating it additionally on `root.exists()` still let one through, because a compose CREATES
    the path it is handed. What remains is an existing ingest tree, the only shape no vault can be
    hiding in — and the cost, that no new index root can be created while a registered manifest is
    unreadable, is spelled out at the branch itself.

    THE ONE EXEMPTION: a scope whose chain cannot be known does not refuse a directory that is
    already an ingest tree (`_not_an_ingest_tree` returns None), because the app recomposes after
    every recording and would otherwise stop indexing everywhere. It must stay the narrowest branch
    here: every refusal above it is about something the tree could BE, and is checked first.

    The manifest check is the load-bearing one — a directory that holds, or sits inside one that
    holds, a `.substrate.toml` IS a vault whether or not any scope inherits it. Every path is
    compared as a file, not a spelling: the default APFS volume ignores case, so a string
    comparison let a case-variant path inside a vault through.
    """
    from substrate import vault as _v

    # THE VERB THE CALLER WILL ACT ON. Every refusal below is one fact — this directory is not a
    # disposable index root — and only the consequence differs. A message that says "refusing to
    # delete" over a compose that deletes nothing is a message its reader stops believing.
    what = "delete" if removing else "compose into"

    # A LINK IS REFUSED, NOT FOLLOWED: `rmtree` will not remove one, and raised a traceback after
    # every check below had passed on the directory the link points at. A compose that is not
    # removing anything writes through the link happily, so this is `--clean`'s alone.
    if removing and index_root.is_symlink():
        # `readlink`, not `resolve`: a looping link made resolve() raise before Python 3.13, so
        # the refusal itself crashed.
        return (f"{index_root} is a symlink to {index_root.readlink()}. Refusing: --clean removes "
                f"a directory, never what a link points at. Pass the directory itself.")
    # `real_path`, not `resolve()`: a symlink loop made resolve() raise before Python 3.13.
    root = scopes.real_path(index_root)
    for d in (root, *root.parents):
        if (d / _v.MANIFEST).exists():
            where = "contains" if d == root else f"is inside {d}, which holds"
            return (f"{root} {where} a {_v.MANIFEST} — that makes it part of a vault, not an index "
                    f"root. Refusing to {what} it. Point --index-root at a disposable directory, "
                    f"or pass neither it nor --db for the engine's own, ~/.substrate/index.")
    for v in scope.vaults:
        if scopes.nested(root, v.path):
            return (f"{root} is the same as, inside, or a parent of the vault {v.path.resolve()}. "
                    f"Refusing to {what} it — an index root must be disposable, and a vault never "
                    f"is.")
    if removing and scopes.is_within(db, root):
        return (f"{root} holds this compose's own --db {db}. Refusing to delete the database "
                f"being written; keep --db outside --index-root.")
    try:
        vaults, unknown = scopes.registered_vaults(registry)
        # THIS SCOPE'S OWN ROW COUNTS ONLY WHEN IT WOULD BE DELETED. A compose that is merely
        # building here is about to replace it, and counting it refused a scope in its OWN name —
        # a second plain compose into a root holding its own `--db`, or a compose at the parent of
        # the tree it is already registered at, both wedged with no way out: the refusal reads the
        # registry row, and only a compose that can still run rewrites it.
        held = scopes.indexes_within(
            root, registry,
            except_row=None if removing else (scope.name, scope.project.path))
        around = scopes.trees_around(root, scope.project.path, registry)
        where = scopes.registry_path(registry)
    except scopes.ScopeError as e:
        return f"cannot read the scope registry to see what {root} holds: {e}"
    for name, vault_path in vaults:
        if scopes.nested(root, vault_path):
            return (f"{root} is the same as, inside, or a parent of {vault_path}, a vault scope "
                    f"{name!r} composes. Refusing to {what} it — a vault is never disposable.")
    # UNKNOWN VAULTS REFUSE EVERY TARGET BUT AN EXISTING INGEST TREE, on every compose. A directory
    # whose every child is an ingest directory holds no vault to lose — a property of the directory,
    # not a promise from the registry: the rows written before these checks ran on every compose
    # name whatever `--index-root` was handed to one, and the app's own two spellings of its index
    # root mean the registered one is not always the tree it is about to clean.
    #
    # THIS IS THE ONLY CHECK THAT SEES A VAULT A BROKEN CHAIN HAS ORPHANED. An inherited vault
    # carries no manifest, so the manifest check is blind to it, and when the scope inheriting it
    # cannot be resolved `registered_vaults` names it nowhere either. Nothing else here can.
    #
    # It briefly exempted a root that did not exist yet, on the reasoning that creating a directory
    # loses nothing. That is false in exactly the case this branch is for: a compose CREATES the
    # path it was handed, so `--index-root <orphaned vault>/anything` wrote nine ingest directories
    # into the operator's vault and registered the vault as its index root. An empty directory
    # there did the same. "Not there yet" proves nothing; only the shape of an existing tree does.
    #
    # THE COST, STATED: while a registered manifest cannot be read at all, no NEW index root can be
    # created anywhere — a new workspace's first compose refuses until that scope is fixed. Every
    # scope that has already composed keeps indexing, because its root is an ingest tree, and the
    # refusal names the broken scope and the reason. That is the direction this engine fails in.
    #
    # ONE EXCEPTION, BY SHAPE AGAIN: a new tree in the engine's own folder (`scopes.index_home`),
    # whose every entry is already an index the engine wrote. Nothing an orphaned vault could be
    # is there to be filled, and without it every new scope, and the app's first-run rebuild,
    # would wait on one unreadable manifest.
    if (unknown and (why_not := _not_an_ingest_tree(root)) is not None
            and not _a_new_tree_in_the_engines_folder(root)):
        broken = "; ".join(f"{name!r} ({why})" for name, why in unknown)
        return (f"the vaults inherited by {broken} cannot be known, so nothing says {root} is not "
                f"one of them, and it is not an ingest tree either — {why_not}. Refusing to {what} "
                f"it until {'those manifests are' if len(unknown) > 1 else 'that manifest is'} "
                f"fixed; an existing ingest tree is still composable.")
    if held:
        name, path = held[0]
        more = f", and {len(held) - 1} more registered index path(s)" if len(held) > 1 else ""
        why = ("--clean removes the whole directory, and an index root holds one scope's ingest "
               "tree" if removing else
               "an index root holds one scope's ingest tree, and building this scope's over those "
               "would leave its own --clean refused by what it holds ever after")
        return (f"{root} holds the index of scope {name!r} ({path}){more}. Refusing to {what} "
                f"it — {why}. Give this scope a directory of its own, or fix the entry for "
                f"{name!r} in {where}.")
    if around:
        name, tree = around[0]
        part = "part of it" if removing else "it"
        # THE ENTRY TO FIX IS NAMED. One `index_root` registered a directory too high claims every
        # directory under it, and a scope that has not composed there yet has no claim of its own
        # to be exempted by — so without the registry path this reads as "no way forward".
        return (f"{root} is inside the ingest tree of scope {name!r} ({tree}). Refusing to {what} "
                f"{part} — an index root holds one scope's ingest tree, and that one is taken. "
                f"If the tree registered to {name!r} is a directory too high, narrow it in "
                f"{where}.")
    if removing:
        stray = [p for p in root.rglob("*.md") if p.name != "document.md"][:3]
        if stray:
            return (f"{root} holds markdown this tool did not write "
                    f"({', '.join(str(p.relative_to(root)) for p in stray)}). An index root "
                    f"contains only generated artifacts; refusing to delete a directory that "
                    f"looks authored.")
    return ""


# Every table `schema.DDL` creates, plus the shadow tables FTS5 makes for `chunks_fts`. A file
# holding ONLY these, all empty, is an index this engine built and never filled. A file holding
# anything else is somebody else's, and bootstrapping into it would write our schema over their
# data — so the set is an allow-list, not a deny-list: an unrecognised table refuses.
_SUBSTRATE_TABLES = frozenset({
    "documents", "chunks", "chunk_vectors", "stage_ledger", "vector_generation",
    "chunks_fts", "chunks_fts_data", "chunks_fts_idx",
    "chunks_fts_docsize", "chunks_fts_config", "chunks_fts_content",
})
# The tables `schema.DROP` actually removes. Emptiness has to be judged across ALL of them: an
# earlier version of this check looked only at `chunks`, so a real index carrying documents with
# no chunks yet reported "nothing to destroy" and lost them.
_DROPPED_TABLES = ("documents", "chunks", "chunk_vectors", "stage_ledger")


def _nothing_to_destroy(path: str) -> bool:
    """True when a drop-and-rebuild of this database would lose nothing.

    Answered with a RAW connection. The whole question is whether it is safe to open the file
    migrating, so asking it through `IndexStore` would perform the destruction it is meant to
    authorise.

    Three ways to be safe, and everything else refuses: the file does not exist; it has no tables
    at all (the stub a refused open leaves behind); or every table in it is one of ours and every
    table `DROP` touches is empty. Anything unreadable, and any file carrying a table this engine
    did not create, is reported as NOT empty — the refusing direction.
    """
    import sqlite3

    # Expanded exactly as IndexStore expands it: judging `./~/x.db` safe to drop while the store
    # migrates `$HOME/x.db` would destroy the index this exists to protect.
    path = os.path.expanduser(path)
    if not Path(path).exists():
        return True
    try:
        con = sqlite3.connect(path)
    except sqlite3.Error:
        return False
    try:
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
        if not tables:
            return True
        if tables - _SUBSTRATE_TABLES:
            return False        # somebody else's database; never bootstrap into it
        return all(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] == 0
                   for t in _DROPPED_TABLES if t in tables)
    except sqlite3.Error:
        return False
    finally:
        con.close()


def announce_if_rebuilt(store, *, created: bool = False) -> None:
    """Say so when the open dropped and rebuilt an EXISTING index. Write paths only.

    This used to be `refuse_if_rebuilt(store, *, repopulates)`, and its read-path half REFUSED
    after discovering `store.rebuilt` — which is after `schema.migrate` has already dropped
    everything. It could report the destruction; it could never prevent it. Read paths now pass
    `migrate=False` and refuse at the open itself, so `store.rebuilt` is False by construction
    everywhere that half used to matter, and it is gone rather than left as a branch that cannot
    fire. `cmd_embed` was the only caller of the refusing half; the same change deleted that call.

    `created` exists because `schema.migrate` reports `rebuilt=True` for `user_version 0` too, so
    creating an index announced "dropped and rebuilt from markdown" over a file that never held
    anything. A notice that describes destruction where none happened trains its reader to skip it,
    which is worse than not printing — this is the one line that has to be believed on the run where
    something really was dropped.
    """
    if created:
        return
    if store.rebuilt:
        print("schema version changed -> index dropped and rebuilt from markdown")


def cmd_verify(args: argparse.Namespace) -> int:
    """Assertions over an ingested directory. Non-zero exit on failure, for CI."""
    checks = document_checks(Path(args.dir).expanduser())

    width = max(len(n) for _, n, _, _ in checks)
    failed = 0
    for _cid, name, ok, detail in checks:
        if not ok:
            failed += 1
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<{width}}  {detail}")

    print(f"\n{'ALL PASS' if not failed else f'{failed} FAILED'}")
    return 1 if failed else 0




def cmd_review(args: argparse.Namespace) -> int:
    from substrate.report.review import build

    rev = build(Path(args.dir).expanduser(), samples=args.sample, seed=args.seed)
    for f in sorted(rev.iterdir()):
        print(f"  {f.name:<24} {f.stat().st_size:>8,} bytes")
    print(f"\nreview packet -> {rev}")
    print("Start with 00-summary.md; reds are listed first.")
    return 0


def cmd_rechunk(args: argparse.Namespace) -> int:
    """Re-cut chunks from blocks.jsonl WITHOUT re-parsing the PDF.

    This is the property the offset-mapped blocks were built for and it had never been
    exercised: re-extraction costs ~3 minutes and a pinned model, re-chunking should cost
    milliseconds. It is also what makes chunk geometry testable as an eval axis at all —
    a granularity sweep that re-parsed every PDF would cost 20 minutes instead of 2.
    """
    from substrate.chunk.chunker import chunk as _chunk
    from substrate.models import Block, Document, Kind

    out = Path(args.dir).expanduser()
    run = json.loads((out / "run.json").read_text("utf-8"))
    cls = run.get("class", {})

    blocks = []
    for line in (out / "blocks.jsonl").read_text("utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        b = Block(id=r["id"], kind=Kind(r["kind"]), text=r["text"], page=r["page"],
                  label=r["label"], level=r["level"], lang=r["lang"],
                  height=r["height"], left=r["left"])
        b.char_start, b.char_end = r["char_start"], r["char_end"]
        b.furniture_claimed, b.furniture_honored = r["furniture_claimed"], r["furniture_honored"]
        blocks.append(b)

    doc = Document(
        doc_id=run["doc_id"], source_path=run["source"], source_sha256=run["source_sha256"],
        # Absence resolves to the marker, never to a real class — see reconcile.py, same rule.
        source_pages=run["pages"],
        document_class=cls.get("document_class") or classes.UNCLASSIFIED_CLASS,
        blocks=blocks, title=cls.get("title"), version=cls.get("version"),
        version_date=cls.get("version_date"),
        extractor=run.get("extract", {}).get("extractor", ""),
        # Defaults as reconcile reads them: a run.json from before the reader was recorded is docling's.
        extractor_arm=run.get("extract", {}).get("extractor_arm", "docling"),
        layout_model=run.get("extract", {}).get("layout_model", "docling-layout-heron"),
    )

    override = None
    if args.target:
        override = (args.target, args.max_chars or args.target * 2, args.min_chars or args.target // 3)

    chunks, cstats = _chunk(doc, override=override)
    _write_jsonl(out / "chunks.jsonl", [c.to_json() for c in chunks])

    body_chars = run["emit"]["body_chars"]
    run["chunk"] = cstats
    run["coverage"] = round(cstats["sum_chunk_chars"] / max(body_chars, 1), 4)
    run["chunk_override"] = override
    (out / "run.json").write_text(json.dumps(run, indent=2, ensure_ascii=False), "utf-8")

    print(f"  {out.name}: {cstats['passages']} passages · p50 {cstats['chars_p50']} · "
          f"coverage {run['coverage']} · fragments {cstats['short_fragments']}")
    return 0


def _path_arg(value: str, what: str) -> Path | None:
    """`value` with `~` expanded, or None after a FATAL line when it names no path: empty, or an
    unknown `~user`. zsh passes `--db=~typo/x.db` through literally, and keeping such a value as
    written made `compose` remove its index root and ingest every note before failing to open it.
    """
    expanded = os.path.expanduser(value)
    if not value.strip():
        print(f"FATAL: {what} is empty, which names no path.", file=sys.stderr)
        return None
    if expanded.startswith("~"):
        print(f"FATAL: {what} {value!r} names a home directory that does not exist.",
              file=sys.stderr)
        return None
    return Path(expanded)


def cmd_index(args: argparse.Namespace) -> int:
    from substrate.store.index_store import (
        ConfidenceError,
        DocTypeError,
        IndexStore,
        SchemaMismatch,
    )
    from substrate.store.reconcile import reconcile

    root = _path_arg(args.out_root, "--out-root")
    db = _path_arg(args.db, "--db")
    if root is None or db is None:
        return 2
    # Migration is drop-and-rebuild, so a bare `index` against an older DB silently destroyed it —
    # including `out/substrate.db`, the eval fixture, which sat six versions behind and would have
    # gone on the first invocation of `./run.sh`. Recoverable (markdown is the source of truth) but
    # not undoable: the "untouched since" property is what the fixture IS.
    #
    # `compose` also crosses versions and has no flag, which is correct and not an oversight: it
    # re-ingests every note BEFORE it opens the store, so its migration is repopulated in the same
    # run, and its database is disposable by construction. `index` reconciles into a database that
    # is a fixture. That difference, not a general rule about writes, is why only this one is gated.
    #
    # `--migrate` is NOT `--rebuild`, deliberately. `--rebuild` discards content the caller has
    # already judged stale; `--migrate` discards it because the SCHEMA moved underneath. Folding
    # the second into the first would mean a `--rebuild` habitually parked in a script quietly
    # acquires migration authority at the next bump, which is the class of thing this guard exists
    # to stop.
    created = False
    try:
        store_cm = IndexStore(db, migrate=args.migrate)
    except SchemaMismatch as e:
        # BOOTSTRAP IS NOT MIGRATION. `user_version` 0 means no substrate schema was ever stamped,
        # so this is a database `index` is being asked to CREATE. Refusing it left `index` unable
        # to make an index — `out/` is gitignored, so `./run.sh` could not bootstrap on any fresh
        # checkout — and it refused with a message claiming a drop would "DESTROY" a file holding
        # nothing.
        #
        # Keyed on `found == 0`, NOT on the file's absence: `schema.connect` creates the file
        # before the version is read, so a refused attempt leaves a schema-less stub behind and an
        # `exists()` test would then refuse every retry, forever.
        #
        # Two distinct bootstrap facts, and they need different evidence. `found == -1` is "no file
        # there at all", which cannot be hiding content. `found == 0` is "a file with a version
        # stamp of zero", which is usually the stub a refused open leaves behind but COULD be a
        # database carrying rows whose stamp never landed — so that one is CHECKED. The check is an
        # allow-list over table names as well as a row count: `DROP` removes four tables, not just
        # `chunks`, and a file holding tables this engine never created belongs to someone else.
        if e.found == -1 or (e.found == 0 and _nothing_to_destroy(str(db))):
            # The parent may not exist on a fresh checkout — `out/` is gitignored, which is the
            # exact case this branch was written for, and `sqlite3.connect` raises rather than
            # creating it. Failing here with `unable to open database file` would have made
            # bootstrap work only where it was already going to.
            try:
                db.parent.mkdir(parents=True, exist_ok=True)
                store_cm = IndexStore(db, migrate=True)
            except (OSError, sqlite3.Error) as create_err:
                # Raised INSIDE an exception handler, so without this it escapes as a chained
                # "During handling of the above exception" traceback — out of the one code path
                # whose entire job is to fail cleanly. A read-only directory or a full disk is an
                # ordinary operator condition, not a bug worth a stack trace.
                print(f"FATAL: cannot create an index at {args.db}: {create_err}",
                      file=sys.stderr)
                return 2
            created = True
        else:
            print(f"FATAL (schema): {e}\n"
                  "  `index` CAN rebuild this, but migration is drop-and-rebuild and must be\n"
                  "  asked for: re-run with `--migrate`, then `substrate embed --db "
                  f"{args.db}`\n"
                  "  to restore the vectors the drop takes with it. `--rebuild` does NOT imply it.",
                  file=sys.stderr)
            return 2
    with store_cm as store:
        announce_if_rebuilt(store, created=created)
        if args.rebuild:
            store.clear()
            print("cleared index (markdown is the source of truth)")
        rep = reconcile(store, root)
        s = store.stats()
        # `index` rebuilds from `out/` artifacts rather than from vault notes, so nothing on this
        # path runs the spine gates that `compose` runs at ingest — a hand-edited or stale run.json
        # spine reaches both tables unvalidated. That was tolerable while the axes were only
        # FILTERED on (an unknown status is excluded from retrieval, so it hides itself), but
        # confidence is DISPLAYED: an out-of-vocabulary value prints on every hit as though the
        # note claimed it, which is the laundering the axis exists to prevent. The store-side
        # audits are cheap scans over a small table, so run them here too and make A21/A23's
        # "every indexed value is valid" true of every path, not just of compose.
        try:
            store.assert_doc_type_valid()
            store.assert_confidence_valid()
        except (DocTypeError, ConfidenceError) as e:
            print(f"\nFATAL (doc_type/confidence assertion): {e}", file=sys.stderr)
            return 3

    print(
        f"  added {len(rep.added)} · updated {len(rep.updated)} · "
        f"unchanged {len(rep.unchanged)} · removed {len(rep.removed)}"
    )
    print(f"  {s['documents']} documents · {s['passages']} passages · {s['outlines']} outlines")
    print("  A21/A23 spine axes valid")
    print(f"  db: {args.db} (schema v{s['schema_version']})")
    return 0


def _resolve_identity(store, vault_dir: Path) -> dict | None:
    """Rebuild the entity cache from the vault's declared identity file. None when none is declared.

    EVERY DOCUMENT IS RE-SCANNED, not just the ones this compose touched. The roster is a moving
    target the engine does not own — an alias added to it changes who OLD documents mention, and a
    cache that only updated freshly-ingested notes would answer "which notes mention Jordan"
    correctly for this week's and wrongly for everything before it.
    """
    declared = identity.declared_identity(vault_dir)
    if declared is None:
        return None
    entities = identity.load(declared)
    store.replace_identity([(e.entity_id, e.name, e.kind, e.gloss) for e in entities])

    mentioned = 0
    for row in store.documents():
        doc_id = row["doc_id"]
        text = store.document_text(doc_id)
        pairs = [(eid, surface)
                 for eid, surfaces in identity.mentions(text, entities).items()
                 for surface in sorted(surfaces)]
        store.set_document_entities(doc_id, pairs)
        if pairs:
            mentioned += 1
    store.db.commit()
    return {"entities": len(entities), "documents": mentioned, "source": declared}


def _report_frontmatter(notes) -> None:
    """A count over the notes compose reads, never a refusal: a note in the engine's old dialect
    still composes. Printed because YAML readers (Obsidian, `blobs gc`) cannot read such a note, and
    `substrate frontmatter fix` rewrites it. `check` reads every note gc reads, so it can name more."""
    found: dict[str, int] = {}
    try:
        from substrate import frontmatter as fm
        from substrate.freshness import read_bounded
        from substrate.markdown.reader import normalized_text
        from substrate.notes import MAX_NOTE_BYTES

        for note in notes:
            try:
                data = read_bounded(note.path, MAX_NOTE_BYTES)
            except OSError:
                continue
            try:
                text = normalized_text(data)
            except UnicodeDecodeError:
                text = None
            got = fm.assess(text, data)
            if got is not None:
                found[got[0]] = found.get(got[0], 0) + 1
    except Exception as e:  # noqa: BLE001 — a count must never fail the compose it reports on
        print(f"  frontmatter  not counted ({type(e).__name__}: {e})")
        return
    if found:
        print(f"  frontmatter  {found.get(fm.NOT_YAML, 0)} note(s) not YAML · "
              f"{found.get(fm.READS_DIFFERENTLY, 0)} read differently by YAML and the engine — "
              f"`substrate frontmatter check` names them, `fix` rewrites them")


def _index_location(args: argparse.Namespace, scope, project: Path) -> tuple[Path, Path] | None:
    """Where this compose or register puts the scope's index: `(db, index_root)`, or None after a
    FATAL line, before anything is written.

    `--db` and `--index-root` as given, both or neither. Neither: where the registry already has
    this VAULT (by its scope's name, else by the vault alone, so a manifest renamed since keeps its
    index), since a compose never moves an index nobody asked to move; else the engine's own place
    (`scopes.default_index`), the same whoever composes it. Read when the compose runs, under the
    vaults lock, so a refresh pass and the first-run rebuild below agree on the row.
    `--default-location` asks for the engine's place even for a vault registered elsewhere: rebuilt
    there, nothing moved, and the old index left where it was.

    A name another vault holds is refused here rather than by `record` at the end: by then the
    compose has built that other vault's notes into the place the owner's own index belongs."""
    relocate = getattr(args, "default_location", False)
    if (args.db is None) != (args.index_root is None):
        print("FATAL: pass --db and --index-root together, or neither: the index then stays where "
              "the registry has it, else goes in the engine's own folder.", file=sys.stderr)
        return None
    if args.db is not None:
        if relocate:
            print("FATAL: --default-location and --db/--index-root name two places for one index.",
                  file=sys.stderr)
            return None
        db = _path_arg(args.db, "--db")
        index_root = _path_arg(args.index_root, "--index-root")
        return None if db is None or index_root is None else (db, index_root)
    try:
        scopes.check_name(scope.name)
        entries = scopes.load(args.registry)
        vault = scopes.real_path(project)
        named = entries.get(scope.name)
        if named is not None and named.vault != vault:
            print(f"FATAL (scope registry): scope {scope.name!r} is already registered to "
                  f"{named.vault}, not {vault}. Nothing was written. If this is a different vault, "
                  f"rename its manifest `name`; if that vault moved, remove the stale entry from "
                  f"{scopes.registry_path(args.registry)}.", file=sys.stderr)
            return None
        prior = named or next((e for _, e in sorted(entries.items()) if e.vault == vault), None)
        if relocate and named is None and prior is not None:
            # Rebuilt under the manifest's new name, the old row would stay where it was, and a
            # caller rebuilding stranded rows would rebuild this one on every run.
            print(f"FATAL (scope registry): this vault is registered as {prior.name!r}, and its "
                  f"manifest now names {scope.name!r}. Nothing was written. Put the old name back, "
                  f"or compose it with --db and --index-root.", file=sys.stderr)
            return None
        if prior is not None and not relocate:
            if prior.index_root is None:
                print(f"FATAL (scope registry): scope {prior.name!r} is registered with no ingest "
                      f"tree (the row predates the field), so there is nowhere to compose it "
                      f"without moving it. Compose it once with --default-location, or with "
                      f"--db and --index-root.", file=sys.stderr)
                return None
            return prior.db, prior.index_root
        return scopes.default_index(scope.name, taken=[n for n in entries if n != scope.name])
    except scopes.ScopeError as e:
        print(f"FATAL (scope registry): {e}", file=sys.stderr)
        return None


def _init_hint(project: Path, registry: str | None) -> None:
    """After a manifest refusal: the `init` command that would write the vault its manifest, when
    one would (`manifest_init.plan` accepts the folder). A vault the registry holds is given the
    name it is registered under, so its manifest keeps its scope."""
    from substrate import manifest_init

    try:
        plan = manifest_init.plan(project, None, scopes.load(registry))
    except (manifest_init.InitError, scopes.ScopeError, OSError):
        return  # no hint; the refusal above stands
    named = f" --name {_shell(plan.name)}" if plan.source != "from the folder name" else ""
    print(f"  `substrate init {_shell(str(project))}{named}` writes one.", file=sys.stderr)


def _shell(text: str) -> str:
    """`text` as one shell word, to paste. A text with a character that does not print is shown
    escaped instead, so it cannot act on the terminal; that one cannot be pasted as it is."""
    import shlex

    return shlex.quote(text) if text.isprintable() else repr(text)


def cmd_register(args: argparse.Namespace) -> int:
    """Record a project vault's scope in the registry WITHOUT composing it: it is pending, and the
    engine's next refresh pass composes it (`scopes.register`). For a client that writes notes for
    an engine it did not start (plan §9.4), which leaves the indexing to that engine. A scope already
    registered to this vault is left as it is, wherever its index is.

    No vaults lock: it writes only the registry, under the registry's own lock, so it never waits
    behind the pass it is handing the scope to."""
    from substrate import vault as _vault

    project = _path_arg(args.project_vault, "the project vault")
    if project is None:
        return 2
    try:
        scope = _vault.resolve_scope(project)
    except _vault.VaultError as e:
        print(f"FATAL (manifest): {e}", file=sys.stderr)
        _init_hint(project, args.registry)
        return 2
    try:
        prior = scopes.load(args.registry).get(scope.name)
    except scopes.ScopeError as e:
        print(f"FATAL (scope registry): {e}", file=sys.stderr)
        return 1
    if prior is not None and prior.vault == scopes.real_path(project):
        # Left as it is, wherever its index is, so no location is worked out for it at all.
        print(f"  scope: {scope.name!r} registered in {scopes.registry_path(args.registry)}")
        print("  already registered: nothing changed")
        return 0
    location = _index_location(args, scope, project)
    if location is None:
        return 2
    db, index_root = location
    # A NEW ROW IS HELD TO WHAT COMPOSE HOLDS ITS INDEX TO, before anything is written: the
    # engine's pass composes into these paths, and a row naming a tree inside a vault, or over
    # other scopes' indexes, refuses that compose and every other scope's beside it.
    try:
        refuse = _refuse_index_root(index_root, scope, db=db, registry=args.registry,
                                    removing=False)
        if refuse:
            print(f"FATAL (--index-root): {refuse}", file=sys.stderr)
            return 2
        reg, changed = scopes.register(scope.name, vault=project, db=db, index_root=index_root,
                                       registry=args.registry)
    except (scopes.ScopeError, OSError) as e:
        print(f"FATAL (scope registry): {e}", file=sys.stderr)
        return 1
    # The same line `compose` prints, so a caller reads the registered name the same way.
    print(f"  scope: {scope.name!r} registered in {reg}")
    print("  already registered: nothing changed" if not changed else
          "  pending its first pass: the engine's next refresh composes it")
    return 0


def _fingerprint(n, scope) -> str | None:
    """`freshness.quarantine_fingerprint` of a note compose has just failed, over the note and its
    source's `_meta.md`. Taken when the note fails, so a fix saved later in the compose is not
    fingerprinted as the broken version."""
    from substrate import vault as _vault

    return freshness.quarantine_fingerprint(
        n.path, _vault.source_meta_path(n.path, scope.root(n)), n.keys.signature)


def _say_engine_keys(quarantined, scope) -> None:
    """Under an over-ceiling refusal, when notes failed for a value outside the vocabulary under a
    spine key a rename would free (`engine_keys.fixable`, the rule `substrate init` counts by):
    how many, per key, and the `[engine_keys]` lines that would have the engine read the field from
    another property. Engine key names, counts and manifest paths only."""
    from substrate import engine_keys
    from substrate import vault as _vault
    from substrate.markdown.reader import _parse_frontmatter

    hits = []
    for n, kind, key, _ in quarantined:
        if kind != "outside_vocabulary" or key not in engine_keys.FIELD_OF:
            continue
        try:
            front, _ = _parse_frontmatter(_vault._read_capped(n.path))
        except _vault.VaultError:
            continue
        if engine_keys.FIELD_OF[key] in engine_keys.fixable(front, n.keys, n.doc_class):
            hits.append((n, engine_keys.FIELD_OF[key]))
    if not hits:
        return
    counts = Counter(f for _, f in hits)
    fields = [f for f in engine_keys.FIELDS if counts[f]]
    manifests = sorted({str(scope.root(n) / _vault.MANIFEST) for n, _ in hits})
    print(f"\n  {len(hits)} of them hold a value of the vault's own under "
          + ", ".join(f"`{f}` ({counts[f]})" for f in fields)
          + ". If the vault uses that property for its own values, have the engine read the "
            "field from another property: in "
          + " or ".join(manifests)
          + f", under [{engine_keys.TABLE}], for example "
          + ", ".join(engine_keys.example_lines(fields)[1:])
          + f". The vault's own property is then left alone ({engine_keys.DOCS}).",
          file=sys.stderr)


def cmd_compose(args: argparse.Namespace) -> int:
    """`_compose`, with its report to a refresh pass (`substrate.compose_report`) closed by an `end`
    record naming the exit code. A compose that raises writes no `end`, and the pass says its
    report was cut short."""
    from substrate import compose_report

    report = compose_report.open_report(getattr(args, "report", None))
    said = io.StringIO()
    try:
        with contextlib.redirect_stderr(_Tee(sys.stderr, said)):
            rc = _compose(args, report)
        if rc != 0:
            # What the operator's terminal read, as one record: from the first FATAL line on, or
            # the last thing said when there was none.
            text = said.getvalue()
            at = text.find("FATAL")
            lines = [ln for ln in text.splitlines() if ln.strip()]
            report.write(compose_report.REFUSED,
                         message=(text[at:] if at >= 0 else (lines[-1] if lines else "")).strip())
        report.write(compose_report.END, exit=rc)
        return rc
    finally:
        report.close()


class _Tee(io.TextIOBase):
    """Writes go to `out` and are kept in `copy`."""

    def __init__(self, out, copy) -> None:
        self._out, self._copy = out, copy

    def write(self, text: str) -> int:
        self._copy.write(text)
        return self._out.write(text)

    def flush(self) -> None:
        self._out.flush()


def _report_pruned(report, s) -> None:
    from substrate import compose_report

    report.write(compose_report.PRUNED, vault=s.vault, note=s.note.as_posix(),
                 folder=s.folder.name, why=prune.why(s))


def _compose(args: argparse.Namespace, report) -> int:
    """Resolve a project vault's manifest, ingest the composed note set, index it, and PROVE the
    composition — the inheritance mechanism end to end (Doc 2 §1–2, §6).

    A note that fails on its own is QUARANTINED: left out of the index, and named with its reason
    in this read-out, in `status` and in the refresh record (`substrate/quarantine.py`). The whole
    scope is refused for a fault that is not one note's own, when more notes fail than the
    project manifest's `quarantine_ceiling` allows, and when every note failed, so a broken index
    never reads as complete. A note that declares no status composes as `active`, and one that
    declares no doc_type as `reference`, so a vault of plain notes composes; each is recorded as
    defaulted (`spine.DEFAULTED_FIELDS`) and `substrate status` counts them, which is what keeps an
    undeclared note from joining the live retrieval set unnoticed. A DECLARED value outside the
    vocabulary still quarantines the note, and so does one a default must not stand in for
    (`markdown.ingest._judge_opening`). Confidence is optional on this path too (absent → `unjudged`),
    because a forced settledness marker is a guessed one and this path must keep accepting a
    migrated corpus that is 530/657 unjudged. The vault WRITE path (`notes.py`) is stricter and
    requires all three: a note being written now has someone present to declare them.

    Five assertions run, so a green run is a proof rather than a hope:

      * **A22**, BEFORE indexing — the per-note sweep over every ingested note. A loss or
        corruption failure quarantines its note; quality failures are reported against the note
        that produced them. Before this existed, `compose` ran none of the per-document A-series at all.
      * after indexing — **A-compose** (inheritance actually composed, no tier silently dropped),
        **A20** (the status filter partitions exactly), **A21** (every doc_type valid, chunk↔doc
        denormalization intact) and **A23** (the same two properties for confidence).
    """
    from substrate import compose_report, introspect
    from substrate import vault as _vault
    from substrate.markdown.ingest import CoverageError, OutputDirError, ingest_markdown
    from substrate.spine import SpineError
    from substrate.store.index_store import (
        ConfidenceError,
        DocTypeError,
        IndexStore,
        StatusPartitionError,
    )
    from substrate.store.reconcile import reconcile

    project = _path_arg(args.project_vault, "the project vault")
    if project is None:
        return 2

    try:
        scope = _vault.resolve_scope(project)
    except _vault.VaultError as e:
        print(f"FATAL (manifest): {e}", file=sys.stderr)
        _init_hint(project, args.registry)
        return 2
    # ONE SPELLING OF THE DATABASE for every use below. zsh passes `--db=~/x.db` through literally;
    # the guards and the registry expanded it and SQLite did not, so the compose ended in a
    # traceback — or, with a directory named `~` in the working directory, checked and registered
    # one file and wrote another. `_index_location` expands it once, for every use below.
    location = _index_location(args, scope, project)
    if location is None:
        return 2
    db, index_root = location

    print(f"scope: {scope.project.name}  <-  {[v.name for v in scope.vaults]}")
    print(f"  {len(scope.notes)} notes across {len(scope.vaults)} vault(s)"
          + (f", and {len(scope.duplicates)} left out as copies of one indexed"
             if scope.duplicates else ""))

    # BEFORE THE FIRST WRITE. Registration refuses a second vault under one name, but it runs last,
    # after this compose has already rebuilt whatever index --db and --index-root name. An
    # unreadable registry refuses too: a guard that passes when it cannot look is no guard.
    try:
        owner = scopes.foreign_owner(vault=project, db=db, index_root=index_root,
                                     registry=args.registry)
    except scopes.ScopeError as e:
        print(f"FATAL (scope registry): {e} — cannot tell whether --db or --index-root belongs "
              f"to another scope, so nothing was written. Repair the registry rather than "
              f"delete it: it is what says where every scope's index lives.", file=sys.stderr)
        return 2
    if owner is not None:
        # THE REMEDY DEPENDS ON THE NAME. The app picks --db by scope name, so "use another --db"
        # is advice its operator cannot follow for a vault declaring a registered name.
        if owner.name == scope.name:
            remedy = (f"If this is a different vault, rename its manifest `name`; if it is "
                      f"{owner.name!r}'s vault moved, remove the stale entry from "
                      f"{scopes.registry_path(args.registry)}.")
        else:
            remedy = "Compose this vault into a --db and --index-root of its own."
        tree = f", ingest tree {owner.index_root}" if owner.index_root is not None else ""
        print(f"FATAL (scope registry): --db or --index-root is the index of scope "
              f"{owner.name!r} (db {owner.db}{tree}), which composes {owner.vault} — not "
              f"{project.resolve()}. Composing here would replace that scope's index with this "
              f"vault's notes. Nothing was written. {remedy}", file=sys.stderr)
        return 2

    # WHERE THE INDEX MAY BE BUILT — asked on EVERY compose, not only a destructive one. This ran
    # under `--clean` alone, so a plain compose wrote its ingest tree into whatever `--index-root`
    # named and then REGISTERED it: a registry naming a tree inside a vault, or a scope registered
    # over its siblings' indexes with its own `--clean` refused thereafter. Both are refused here,
    # before the directory is created and long before `record` writes the row.
    #
    # `is_symlink()` too: `exists()` follows a link, so a dangling one skipped every refusal and
    # crashed at the mkdir below.
    removing = args.clean and (index_root.exists() or index_root.is_symlink())
    refuse = _refuse_index_root(index_root, scope, db=db, registry=args.registry,
                                removing=removing)
    if refuse:
        # NAMED FOR THE FLAG THE OPERATOR TYPED, not for whether this run would have deleted. It
        # read `removing`, so `--clean` against an index root that does not exist yet reported
        # `FATAL (--index-root)` — telling them the wrong flag was at fault while --clean sat on
        # the command line. The message body already says whether anything was going to be removed.
        print(f"FATAL ({'--clean' if args.clean else '--index-root'}): {refuse}", file=sys.stderr)
        return 2
    if removing:
        import shutil
        try:
            shutil.rmtree(index_root)
        except OSError as e:
            # `rmtree` removes what it can before raising, so this reports a PARTIAL removal rather
            # than preventing one — a refusal naming the path, instead of a traceback over it.
            print(f"FATAL (--clean): could not remove all of {index_root}: {e}", file=sys.stderr)
            return 2
    try:
        index_root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        # A path through a looping link, a file where a directory should be: a refusal, not a
        # traceback, and nothing has been written yet.
        print(f"FATAL (--index-root): cannot create {index_root}: {e}", file=sys.stderr)
        return 2

    # SEALED BY THE WRITER, BEFORE THE FIRST BYTE OF CONTENT. The umask covers what this run creates;
    # it never reaches a database or ingest file that already exists, and those are rewritten in
    # place — so an index first built at 0644 would stay readable by every other local user. Here
    # rather than after the gates: every refusal below has already rewritten the ingest tree, and a
    # scope that keeps failing compose would leak each new edit for as long as it stayed frozen.
    # A warning, not a refusal: the content is already exposed, and refusing does not undo that.
    # Only what the engine owns is changed; `seal_index` says where that line is and why.
    unsealed = private.seal_index(db, index_root, home=scopes.engine_home())
    if unsealed:
        print(f"WARNING (permissions): {len(unsealed)} path(s) of this index are still readable "
              f"by other users:", file=sys.stderr)
        for line in unsealed[:10]:
            print(f"    {line}", file=sys.stderr)
        if len(unsealed) > 10:
            print(f"    … and {len(unsealed) - 10} more", file=sys.stderr)

    # Ingest every note, and judge each on its own. A note that fails here is QUARANTINED rather
    # than refusing the scope (`substrate/quarantine.py`): left out of the index entirely, its
    # ingest folder removed below so no earlier version of it stays indexed, and named with its
    # reason. The scope is still refused for a fault that is not one note's own, when more notes
    # fail than the ceiling allows, and when none is left, so a broken index never looks complete. The out-dir
    # name flattens the note's vault-relative path so two notes (even same filename in different
    # sources) never share an ingest dir.
    # Keyed by the note's path: a NoteRef holds a list, so it cannot be a key, and a path names one
    # note in a scope.
    notes = {n.path: n for n in scope.notes}
    # A failed note's outcome is (kind, key, text): its `quarantine.KINDS` kind and engine key,
    # which a client may see, and the text with the note's own value in it, which only this
    # terminal and `substrate status` show.
    outcomes: dict[Path, tuple[str, str | None, str] | None] = {}
    scope_faults: list[str] = []
    results: dict[Path, tuple[str, Path]] = {}   # note path -> (doc_id, its ingest dir)
    fingerprints: dict[Path, str | None] = {}     # each failed note's, taken as it fails
    for n in scope.notes:
        # A per-note out dir: vault + filename stem + a short path hash, so two same-named files
        # (e.g. each source's passages/00-*.md) never collide on one ingest directory.
        out_dir = index_root / private.ingest_dir_name(n.vault, n.path)
        if n.path in scope.unreadable:
            kind, text = scope.unreadable[n.path]
            outcomes[n.path] = (kind, None, f"unreadable: {text}")
            fingerprints[n.path] = _fingerprint(n, scope)
            continue
        try:
            r = ingest_markdown(
                n.path, out_dir, doc_class=n.doc_class,
                override_status=n.override_status, override_doc_type=n.override_doc_type,
                override_confidence=n.override_confidence,
                raw=n.raw, raw_sha256=n.raw_sha256, raw_location=n.raw_location,
                override_version=n.override_version,
                extra_domains=n.extra_domains, vault=n.vault,
                vault_root=scope.root(n),
                tier=n.tier, keys=n.keys,
            )
        except OutputDirError as e:
            # The index root's fault, not the note's: a link or another user's folder where this
            # note's ingest folder goes. Quarantining would hide a planted folder behind one note.
            scope_faults.append(f"{n.path}: {e}")
            continue
        except (ValueError, classes.ClassPolicyError, SpineError, CoverageError) as e:
            outcomes[n.path] = (*_quarantine.kind_of(e), f"{type(e).__name__}: {e}")
            fingerprints[n.path] = _fingerprint(n, scope)
            continue
        except OSError as e:
            # The note could not be read after discovery read it: deleted, or its mode changed,
            # mid-compose. Not quarantined: a read that fails may be a volume mid-sync, and
            # quarantine would remove the note's last good version (`Scope.unreadable` says why).
            # A scope fault, said rather than a traceback. Any other OSError (the ingest folder,
            # the disk) ends the compose as it did.
            if e.filename is None or os.fspath(e.filename) != os.fspath(n.path):
                raise
            scope_faults.append(f"{n.path}: cannot be read: {e}")
            continue
        outcomes[n.path] = None
        results[n.path] = (r.doc_id, out_dir)
        print(f"  [{n.tier}] {_quarantine.shown(f'{n.vault}/{n.path.name}')}  ->  {r.doc_id}  "
              f"({r.status}/{r.doc_type}/{r.confidence}{', ' + ','.join(r.domains) if r.domains else ''})")

    # A22 — the per-NOTE assertion sweep. compose proves cross-document properties (A-compose, A20,
    # A21) and nothing else; until this ran, the per-document A-series lived only in `verify`, which
    # the vault path never calls. So a note that `verify` fails could enter a composed index under a
    # wholly green compose — a well-formed artefact whose defect is in what it omits about itself,
    # which is this project's signature failure. Runs before indexing, so a loss-class failure
    # quarantines its note rather than being discovered after the write.
    #
    # Two tiers, and the DEFAULT IS QUARANTINE: only the ids in `checks._QUALITY_CHECKS` report,
    # anything else quarantines the note. Quality failures are named per note rather than swallowed
    # — Doc 2 §8 makes migration a supervised job over content the engine does not own, and real
    # notes legitimately chunk imperfectly; refusing those would make faithful migration
    # impossible, while hiding them would rebuild the gap this check exists to close.
    fatal, warned = partition_check_failures([(p, d) for p, (_, d) in results.items()])
    wrote: set[Path] = set()   # notes whose ingest folder holds this run's artifacts, not older ones
    for path, name, detail in fatal:
        if results.pop(path, None) is not None:
            wrote.add(path)
            outcomes[path] = ("per_note_assertion", None, f"A22 per-note assertion: {name} — {detail}")
        else:
            outcomes[path] = (*outcomes[path][:2],
                              f"{outcomes[path][2]}; A22 per-note assertion: {name} — {detail}")
        fingerprints[path] = _fingerprint(notes[path], scope)
    warned = [w for w in warned if w[0] in results]

    ceiling = _quarantine.ceiling_for(scope.quarantine_ceiling, len(scope.notes))
    decision = _quarantine.decide(outcomes, scope_faults, ceiling)
    quarantined = [(notes[p], kind, key, _quarantine.reason(text))
                   for p, (kind, key, text) in decision.quarantined]
    # EVERY REFUSAL BEFORE ANYTHING IS REMOVED: the decision's, then `refuse_missing`'s. A compose
    # that refuses here has removed no ingest folder and written no record to a pass's report.
    if decision.refusal is not None:
        if decision.refusal == _quarantine.FAULT:
            print(f"\nFATAL: {len(scope_faults)} fault(s) that are not one note's own — refusing "
                  "to index the scope:", file=sys.stderr)
            for fault in scope_faults:
                print(f"    {_quarantine.shown(fault)}", file=sys.stderr)
        elif decision.refusal == _quarantine.NOTHING_LEFT:
            print(f"\nFATAL: all {len(quarantined)} note(s) failed to ingest, and none was left to "
                  f"index — refusing to replace the index with an empty one, whatever "
                  f"`quarantine_ceiling` says:", file=sys.stderr)
        else:
            declared = ("declared in" if scope.quarantine_ceiling is not None
                        else "the larger of 10 notes and 1% of the scope's, rounded down; set it "
                             "with `quarantine_ceiling` in")
            print(f"\nFATAL: {len(quarantined)} of {len(scope.notes)} note(s) failed to ingest, "
                  f"more than the quarantine ceiling of {ceiling} ({declared} "
                  f"{project / _vault.MANIFEST}) — refusing to index a mostly broken scope:",
                  file=sys.stderr)
        for n, _, _, why in quarantined:
            print(f"    {_quarantine.shown(str(n.path))}: {why}", file=sys.stderr)
        if decision.refusal == _quarantine.CEILING:
            _say_engine_keys(quarantined, scope)
        return 3
    # Which note each doc_id is read from: several notes can derive one (`Scope.duplicates`).
    sources = {results[p][0]: p for p in decision.indexed}
    ingest_dirs = [(p, results[p][1]) for p in decision.indexed]

    # DELETED NOTES, AND NOTES A VAULT NOW SKIPS. Their ingest folders are the only stale content
    # a plain compose leaves, and `assert_composed` below refuses a scope that still holds one;
    # `prune` says what it may remove. Asked before anything is removed, quarantined folders
    # included: a vault that looks unmounted refuses the scope with the tree untouched.
    stale = prune.stale(index_root, scope.vaults, {d.name for _, d in ingest_dirs})
    try:
        # A copy left out for another note was discovered, so it counts: its vault is there.
        emptied = prune.refuse_missing(stale, scope.vaults, Counter(
            n.vault for n in (*scope.notes, *(d for d, _ in scope.duplicates))))
    except prune.PruneError as e:
        print(f"\nFATAL (prune): {e}", file=sys.stderr)
        return 3

    # A QUARANTINED NOTE IS LEFT OUT ENTIRELY. Its ingest folder may hold an earlier, good version
    # (or this run's artifacts, when A22 failed it), and reconcile indexes every folder it finds,
    # so the folder goes before reconcile runs. A folder that holds anything ingest did not write
    # is left, and `assert_composed` below refuses the scope for it.
    #
    # SO IS A COPY LEFT OUT FOR ANOTHER NOTE (`Scope.duplicates`). Its folder is there when it was
    # the copy indexed before: a note first by path appeared since, or it was moved. It holds the
    # doc_id the indexed copy holds now, and reconcile keeps whichever folder comes last, so it
    # goes too. One that cannot be removed is refused below (`assert_composed`, `sources`).
    folders = {index_root / private.ingest_dir_name(n.vault, n.path): (n, prune.QUARANTINED)
               for n, _, _, _ in quarantined}
    folders.update({index_root / private.ingest_dir_name(n.vault, n.path): (n, prune.DUPLICATE)
                    for n, _ in scope.duplicates})
    removed: list[prune.Stale] = []
    try:
        for folder in prune.remove_unindexed(folders):
            n, why = folders[folder]
            if n.path not in wrote:
                removed.append(prune.Stale(n.vault, Path(scope.relative(n)),
                                           folder, why=why))
        prune.remove(stale, removed.append)
    except OSError as e:
        print(f"\nFATAL (prune): could not remove an ingest folder: {e}", file=sys.stderr)
        return 3
    for s_ in removed:
        print(f"  {prune.line(s_)}", flush=True)
    for name in emptied:
        print(f"  {prune.emptied_line(name, stale)}", flush=True)
    for n, _, _, why in quarantined:
        print(f"  {_quarantine.MARK} "
              f"{_quarantine.shown(f'{n.vault}/{scope.relative(n)}')}  ({why})",
              flush=True)
    # Each copy left out, as a quarantined note is, up to the count `status` lists: a vault copied
    # into a folder of itself is a copy per note, on every pass, for as long as it stays.
    failed = {n.path for n, _, _, _ in quarantined}
    listed = scope.duplicates[:introspect.MAX_DUPLICATES_LISTED]
    for n, kept in listed:
        left, held = (_quarantine.shown(f"{m.vault}/{scope.relative(m)}") for m in (n, kept))
        then = ("is quarantined, so neither is indexed" if kept.path in failed
                else "is indexed in its place")
        print(f"  {_vault.DUPLICATE_MARK} {left}  (the same doc_id and bytes as {held}, which "
              f"{then})", flush=True)
    if len(scope.duplicates) > len(listed):
        print(f"  {_vault.DUPLICATE_MARK} … and {len(scope.duplicates) - len(listed)} more "
              f"(`substrate status` counts them)", flush=True)

    with IndexStore(db) as store:
        announce_if_rebuilt(store)
        rep = reconcile(store, index_root)
        # What this index leaves out, kept beside it: `status` names each note, `drift` does not
        # count it as missing, and the refresh record copies it. Written right after reconcile, so
        # it describes the documents just written even when an assertion below refuses.
        # A note whose folder `remove_unindexed` had to leave is indexed by now, in its earlier
        # version, and `assert_composed` refuses below; it is not recorded as left out.
        held_now = {str(Path(r[0]).resolve())
                    for r in store.db.execute("SELECT source_path FROM documents")}
        store.set_quarantined([
            (str(n.path), n.vault, scope.relative(n), fingerprints.get(n.path),
             kind, key, why)
            for n, kind, key, why in quarantined if str(n.path.resolve()) not in held_now])
        # The renames each vault's notes were just read with, for `drift`.
        store.set_engine_keys([(str(v.path), v.keys.signature)
                               for v in scope.vaults if v.keys.renamed])
        # The pass's report, only now the record is committed: what was removed, and what is left
        # out, each a record (`compose_report`) with the kind and key and no text from a note.
        for s_ in removed:
            _report_pruned(report, s_)
        for name in emptied:
            report.write(compose_report.PRUNED_VAULT, vault=name,
                         removed=sum(1 for s_ in stale if s_.vault == name))
        for n, kind, key, _ in quarantined:
            if str(n.path.resolve()) not in held_now:
                report.write(compose_report.QUARANTINED,
                             path=f"{n.vault}/{scope.relative(n)}", fault=kind,
                             key=key)
        for n, kept in listed:
            report.write(compose_report.DUPLICATE, path=f"{n.vault}/{scope.relative(n)}",
                         copy_of=f"{kept.vault}/{scope.relative(kept)}",
                         quarantined=kept.path in failed)
        if len(scope.duplicates) > len(listed):
            report.write(compose_report.DUPLICATES_MORE, count=len(scope.duplicates) - len(listed))
        s = store.stats()
        try:
            comp = _vault.assert_composed(store, sources=sources)
            part = store.assert_status_partition()
            dtp = store.assert_doc_type_valid()
            cfp = store.assert_confidence_valid()
        except (_vault.VaultError, StatusPartitionError, DocTypeError,
                ConfidenceError) as e:
            print(f"\nFATAL (composition/status/doc_type/confidence assertion): {e}",
                  file=sys.stderr)
            return 3
        # IDENTITY, RE-DERIVED. The rules live in a file the vault declares and this only ever reads
        # them, so the cache is rebuilt here on every compose rather than carried — which is what
        # makes a `--clean` rebuild safe for a layer nobody would want to re-author.
        try:
            identity_report = _resolve_identity(store, project)
        except identity.IdentityError as e:
            print(f"\nFATAL (identity): {e}", file=sys.stderr)
            return 3
        index_version = store.index_version

    print(f"\n  indexed: added {len(rep.added)} · updated {len(rep.updated)} · "
          f"unchanged {len(rep.unchanged)} · removed {len(rep.removed)}")
    print(f"  {s['documents']} documents · {s['passages']} passages · {s['outlines']} outlines")
    print(f"  A-compose PASS  by vault {comp['by_vault']} · by tier {comp['by_tier']}")
    print(f"  A20 status PASS  included {part['included_chunks']} · "
          f"excluded {part['excluded_chunks']} · by status {part['by_status']}")
    print(f"  A21 doc_type PASS  by doc_type {dtp['by_doc_type']}")
    print(f"  A23 confidence PASS  by confidence {cfp['by_confidence']}")
    if identity_report is not None:
        print(f"  identity  {identity_report['entities']} entities · "
              f"{identity_report['documents']} documents mention one · "
              f"from {identity_report['source']}")
    # Never print a bare PASS beside an unreported failure: the label states which gates it covers,
    # and any quality warning is listed with the note that produced it, on its own line.
    if warned:
        print(f"  A22 per-note PASS (loss/corruption gates) · {len(warned)} QUALITY WARNING(S) "
              f"across {len({p for p, _, _ in warned})} of {len(ingest_dirs)} note(s):")
        for path, name, detail in warned:
            print(f"      {path}: {name} — {detail}")
    else:
        print(f"  A22 per-note PASS  {len(ingest_dirs)} note(s) · 0 quality warnings")
    _report_frontmatter(scope.notes)
    same = introspect.identical_report(scope, ((n.vault, scope.relative(n))
                                               for n, _, _, _ in quarantined))
    if same["groups"]:
        # Not a warning: each note is indexed under its own name. A conflict copy answers twice,
        # so the groups are named where `status` lists them, and counted here.
        print(f"  identical: {same['groups']} group(s) of notes with the same text, "
              f"{same['notes']} notes, each indexed as its own (`substrate status` lists them)")
    print(f"  db: {db} (schema v{s['schema_version']}) · index {index_version}")

    # Register the scope only now — after every gate passed. The registry's contract is that a
    # named scope has a composed index behind it, so recording a refused compose would hand a
    # caller a scope that answers nothing (Doc 3a §3: scope resolution hard-fails rather than
    # returning a plausible narrower result). A registry failure is reported, not fatal: the
    # index IS built, and losing the convenience mapping must not read as losing the compose.
    try:
        reg = scopes.record(scope.name, vault=project, db=db, index_root=index_root,
                            registry=args.registry)
        print(f"  scope: {scope.name!r} registered in {reg}")
    except (scopes.ScopeError, OSError) as e:
        # OSError too: `record` writes a file, so an unwritable home or a full disk raised right
        # through the handler whose comment promised a registry failure is "reported, not fatal" —
        # a traceback AFTER every gate had passed and the compose had printed PASS.
        print(f"\nWARNING (scope registry): {e}", file=sys.stderr)
        print(f"  scope: {scope.name!r} NOT registered — query with --db {db}",
              file=sys.stderr)
    if quarantined:
        # LOUD, and last: the one part of a successful compose that says the index is not the
        # whole vault. On stderr, where a terminal shows warnings; the `quarantined:` lines above
        # are stdout's, for a refresh pass's report.
        print(f"\nWARNING (quarantine): {len(quarantined)} of {len(scope.notes)} note(s) are "
              f"QUARANTINED, left out of the index because each failed to compose; the rest is "
              f"indexed (ceiling {'none' if ceiling is None else ceiling}). Fix each and "
              f"recompose:", file=sys.stderr)
        for n, _, _, why in quarantined:
            print(f"    {_quarantine.shown(f'{n.vault}/{scope.relative(n)}')}: {why}",
                  file=sys.stderr)
    return 0


def _resolve_statuses(args: argparse.Namespace) -> frozenset[str] | None:
    """The status filter for a query, from the flags. Refuses an unknown status rather than
    silently filtering to nothing. None means unfiltered (an explicit administrative scan)."""
    from substrate.retrieve import retriever
    from substrate.spine import STATUSES

    if getattr(args, "all_status", False):
        return None
    if getattr(args, "status", None):
        chosen = frozenset(s.strip() for s in args.status.split(",") if s.strip())
        if not chosen:
            # e.g. `--status ,,` or `--status " "`: parses to nothing. An empty set means "match
            # nothing" downstream, so accepting it would silently return zero results — refuse it.
            print(f"FATAL: --status {args.status!r} names no statuses; known {sorted(STATUSES)}",
                  file=sys.stderr)
            raise SystemExit(2)
        unknown = chosen - STATUSES
        if unknown:
            print(f"FATAL: unknown status {sorted(unknown)}; known {sorted(STATUSES)}",
                  file=sys.stderr)
            raise SystemExit(2)
        return chosen
    # Through the shared helper, not a local copy of the same rule — `retriever.statuses` claims
    # to be the one definition both adapters call, and until this line it was not.
    return retriever.statuses(include_archived=getattr(args, "include_archived", False))


def _resolve_db(args: argparse.Namespace) -> str:
    """The index to query: `--scope` through the registry, else `--db`, else the legacy default.

    Passing both is refused rather than resolved by precedence. A caller who names a scope AND a
    db has two different indexes in mind; silently honouring one would answer from a source set
    they did not choose, and the answer would look exactly like the one they wanted.
    """
    name = getattr(args, "scope", None)
    if args.db is not None and not args.db.strip():
        print("FATAL: --db '' names no index.", file=sys.stderr)
        raise SystemExit(2)
    if name is None:
        return args.db or "out/substrate.db"
    # An EMPTY --scope is a supplied argument, not an absent one. Treating it as absent skipped the
    # conflict refusal below and quietly answered from the legacy default — a scope name the
    # registry would never register, silently resolving to a different index.
    if not name.strip():
        print(f"FATAL: --scope {name!r} names no scope.", file=sys.stderr)
        raise SystemExit(2)
    if args.db is not None:  # including "" — a supplied argument, not an absent one
        print(f"FATAL: --scope {name!r} and --db {args.db!r} name two different indexes. "
              "Pass one.", file=sys.stderr)
        raise SystemExit(2)
    try:
        entry = scopes.resolve(name, args.registry)
    except scopes.ScopeError as e:
        print(f"FATAL (scope): {e}", file=sys.stderr)
        raise SystemExit(2) from e
    return str(entry.db)


def cmd_query(args: argparse.Namespace) -> int:
    from substrate.store.index_store import IndexStore, SchemaMismatch

    from substrate.retrieve.retriever import retrieve

    from substrate import refresh_state, render, stack as _stack

    # EVERY argument is resolved and refused before the stack is built, because building it probes
    # the local daemon over the network — paying live probes to produce an error decidable from
    # the arguments alone is the defect already corrected on the MCP side.
    if args.json and args.kind == "outline":
        # The JSON envelope carries outline records as a FIELD beside the passages (Doc 2 §7's
        # two-speed shape). An outline-only result would be the same key holding a different
        # thing, which a consumer cannot tell apart from a passage search that matched nothing.
        print("FATAL: --json returns outline records alongside passages; use --outlines N "
              "rather than --kind outline.", file=sys.stderr)
        return 2
    if args.json and args.expand:
        # `--expand` prints a per-hit orientation line the envelope has no field for, and adding
        # one would make the CLI's shape differ from the server's. Accepted-and-discarded is the
        # same defect as a filter accepted and not applied.
        print("FATAL: --expand has no place in the JSON envelope; use --outlines N, which "
              "returns orientation records as a field.", file=sys.stderr)
        return 2
    statuses = _resolve_statuses(args)
    db_path = _resolve_db(args)
    # Human output is unchanged unless asked; --json defaults to the shared count so a bare
    # `query --json` and a bare MCP `search` produce the SAME envelope (Doc 3a §6).
    n_outlines = (args.outlines if args.outlines is not None
                  else (render.OUTLINE_RECORDS if args.json else 0))

    # BOTH wirings go through stack.build. The lean default (embedder only, no generator) is
    # expressed as arguments to the shared builder rather than as a hand-wired branch: the
    # hand-wired version could never populate `unavailable`, so with Ollama down the CLI reported
    # `{"embedder": null, "unavailable": []}` — the encoding for "no vector arm was asked for" —
    # while the MCP server named the unreachable daemon. That is precisely the Doc 3a §6
    # divergence the shared builder exists to prevent, hiding on the CLI's most-used JSON path.
    #
    # `--no-vector` drops only the VECTOR arm. It used to imply lexical_only under --full-stack,
    # silently disabling the reranker too, which does not need vectors to reorder a fused list.
    # Refused rather than ignored: --cross-encoder selects a rerank ARM, and THREE other flags
    # each drop that arm on the floor while the flag still labels the run.
    #   --full-stack absent : no reranker is wired at all.
    #   --no-vector         : with no embedder and no routing, `lists` is length 1, so _retrieve
    #                         never reaches the rerank stage (retriever.py `if embedder is not
    #                         None or len(lists) > 1`). The note below about the reranker not
    #                         needing vectors is true of the ARM and false of this call path.
    #   --kind outline      : the outline branch calls store.search directly and returns before
    #                         any capability exists, so nothing even reports the arm was dropped.
    # Each was verified to silently ignore the flag before this guard existed.
    if args.cross_encoder and (not args.full_stack or args.no_vector or args.kind == "outline"):
        why = ("--full-stack is what wires a reranker at all" if not args.full_stack
               else "--no-vector leaves the pipeline unable to reach the rerank stage"
               if args.no_vector else "--kind outline returns before any reranker runs")
        print(f"FATAL: --cross-encoder selects the rerank arm, but {why}. Refusing a config "
              "where it would be silently ignored.", file=sys.stderr)
        return 2

    st = _stack.build(
        embed_model=None if args.no_vector else _stack.DEFAULT_EMBED,
        hyde_model=_stack.DEFAULT_HYDE if args.full_stack else None,
        rerank_model=(("cross" if args.cross_encoder else _stack.DEFAULT_RERANK)
                      if args.full_stack else None),
    )
    embedder, expander, reranker = st.embedder, st.expander, st.reranker
    unavailable = st.unavailable

    # Read-only open: a write-open drops and rebuilds an old-schema index, so merely querying a
    # stale one destroyed it and then answered from the empty result.
    try:
        store_cm = IndexStore(db_path, migrate=False)
    except SchemaMismatch as e:
        print(f"FATAL (schema): {e}\n"
              "  Rebuild it deliberately: `substrate compose <vault>` for a scope, or\n"
              "  `substrate index --migrate` for an `out/` index.", file=sys.stderr)
        return 2
    with store_cm as store:
        cap = None
        result = None
        if args.kind == "outline":
            hits = store.search(args.text, k=args.k, kind="outline",
                                document_class=args.doc_class, statuses=statuses,
                                include_sources=args.include_sources)
            index_version = store.index_version
        else:
            result = retrieve(
                store, args.text, k=args.k, document_class=args.doc_class,
                statuses=statuses, embedder=embedder, expander=expander, reranker=reranker,
                include_sources=args.include_sources, with_outlines=n_outlines,
            )
            hits, cap, index_version = result.passages, result.capability, result.index_version
            if args.json:
                # Rendered by the ENGINE, not here. The MCP server calls the same function on the
                # same result, which is what makes Doc 3a §6's equivalence a single equality
                # rather than two hand-written serializers that agree until they do not.
                #
                # `scope` holds a scope NAME or nothing. Substituting the db path put a filesystem
                # path into every expand_ref: an absolute one made the ref unparseable, and a
                # relative one (`out/substrate.db`) parsed SUCCESSFULLY into scope `out` — a
                # well-formed handle naming a scope that does not exist. `db` is its own field.
                #
                # `--doc-class` is the document_class axis (reference-frozen, conversation), NOT
                # the doc_type spine axis (spine.DOC_TYPES). Reporting it as
                # doc_type put an illegal value on that axis and left the filter actually applied
                # unreported — and the store stands its source exclusion down when a class is
                # given, so `sources_excluded` was claiming an exclusion that had not happened.
                print(json.dumps(render.search_payload(
                    result, scope=args.scope, query=args.text,
                    statuses=statuses, include_sources=args.include_sources,
                    document_class=args.doc_class, chars=args.chars,
                    unavailable=unavailable, wiring=st.wiring, db=db_path,
                    registry=args.registry,
                    provenance=writelog.lookup(store.db, [h.doc_id for h in
                                                          (*result.passages, *result.outlines)]),
                ), indent=2, ensure_ascii=False))
                return 0
        # Derived from the SAME function the --json envelope uses, not from a second reading of
        # the flags. The human path judged `sources excluded` off `--include-sources` alone, so
        # `query --doc-class conversation` and the same command with `--json` made OPPOSITE claims
        # about whether sources were withheld — two renderings of one result disagreeing about
        # what it contains.
        _f = render.applied_filters(statuses, include_sources=args.include_sources,
                                    document_class=args.doc_class)
        sset = "all" if statuses is None else ",".join(_f["statuses_included"])
        print(f"  status filter: {sset}"
              + ("  ·  sources excluded (--include-sources)" if _f["sources_excluded"] else ""))
        # The same record the --json envelope carries, said out loud. A reader of the human
        # rendering is the one LEAST likely to go and check `status`, so the condition has to
        # travel with the results rather than be available beside them. Only the states worth
        # acting on are printed — a healthy scope stays quiet, or the line becomes furniture.
        # Unlike the line above this is a SECOND, independent read of the state file rather than a
        # projection of the envelope, because the human path never builds one; the two agree
        # because `report` is the only reader, not because anything checks that they do.
        _r = refresh_state.report(args.scope, args.registry)
        if _r["frozen"]:
            print(f"  REFRESH FROZEN since {_r['frozen_since']}  ·  last success "
                  f"{_r['succeeded'] or 'never'}  ·  {_r['note']}")
        elif _r["note"] and args.scope:
            print(f"  refresh: {_r['note']}")
        if not hits:
            print("  (no results)")
        for h in hits:
            print(f"\n  [{h.kind}] {h.citation}")
            body = " ".join(h.text.split())
            print(f"    {body[:args.chars]}{'…' if len(body) > args.chars else ''}")
            # Spine ON the hit (the Boundary Principle): its currency, its settledness, domain
            # tags, and — when this is a live note that replaced a dead one — the supersession link
            # that surfaces the superseded fact's identity without ever retrieving the superseded
            # note directly. `confidence` is printed ALWAYS, including `unstated`/`unjudged`: the whole point
            # of the axis is that a proposal must not read like a settled decision, and a value
            # that disappears when it is inconvenient is prose, not a field.
            meta = [f"status={h.status}", f"doc_type={h.doc_type}",
                    f"confidence={h.confidence}"]
            if h.domains:
                meta.append(f"domains={h.domains}")
            if h.supersedes:
                meta.append(f"supersedes={','.join(h.supersedes)}")
            print(f"    ↳ {' · '.join(meta)}")
            if args.expand and h.kind == "passage":
                out = store.outline_for(h.chunk_id)
                if out:
                    print(f"    ↳ orientation: {out.path_str}")
        # `--outlines N` was retrieved and then thrown away on this path: a flag accepted and not
        # honoured, which is the same defect as a filter accepted and not applied.
        if result is not None and result.outlines:
            print(f"\n  orientation ({len(result.outlines)} record(s)):")
            for o in result.outlines:
                print(f"    · {o.path_str or o.citation}")
        # Surface the capability envelope — which arms actually produced this, the measured tier
        # they imply, and any mid-run fallback — instead of discarding it (the Boundary Principle).
        if cap is not None:
            print(f"\n  capability: embedder={cap.embedder or 'lexical-only'} · "
                  f"hyde={cap.hyde} · rerank={cap.reranker}")
            # An arm ASKED FOR that could not start is not an arm nobody wanted, and only the
            # first is fixable by pulling a model. `unavailable` carries that distinction and the
            # JSON envelope has always had it; the human read-out dropped it on the floor, so a
            # requested arm that never started printed the lower tier as a confident measured
            # number with nothing saying the config had silently changed underneath. The
            # cross-encoder makes this the likely FIRST run — it is a community GGUF the user must
            # pull, where `--full-stack`'s model is already required.
            if unavailable:
                print(f"  UNAVAILABLE (requested, could not start): {'; '.join(unavailable)}")
            if unavailable:
                # Checked FIRST, because every branch below describes the stack that ran and this
                # is the case where that is NOT the stack the caller asked for. Both orderings
                # were wrong before: with the reranker dead, `_measured_tier` returns the genuine
                # no-rerank tier and branch 2 printed it as a confident "measured tier"; with BOTH
                # generator arms dead it returns None and the final branch called that
                # "embedder-only by design" — a fault reported as a deliberate config.
                got = (f"~{cap.expected_mrr} ({cap.cohort}) for what ACTUALLY ran"
                       if cap.expected_mrr is not None else "unmeasured")
                q = f"expected mrr: {got} — a requested arm did not start (see UNAVAILABLE above)"
            elif cap.expected_mrr is not None:
                q = f"expected mrr: ~{cap.expected_mrr} (measured tier, {cap.cohort})"
            elif cap.fallbacks:
                q = "expected mrr: unmeasured (a wired arm fell back — see below)"
            elif not cap.embedder:
                # No embedder was available (or --no-vector): a lexical-only run, distinct from the
                # embedder-only default below. Say so rather than claim a config it isn't.
                q = "expected mrr: n/a — lexical-only (no vector arm)"
            elif cap.reranker in ("ran", "skipped"):
                # A full stack DID run, so "embedder-only by design" below would be a false reason
                # for the same absent number. This is the unmeasured-CONFIG case — swapping in an
                # arm the tier was not measured with (--cross-encoder) correctly yields None, and
                # saying which arm is what lets the reader tell it from a fault.
                q = (f"expected mrr: unmeasured — rerank={cap.reranker} via an arm never measured "
                     f"at {cap.cohort}; per-corpus runs are in EXPERIMENTS.md")
            else:
                # No number because `query` runs embedder-only BY DESIGN (no HyDE/rerank); this is
                # a lean lookup config, not a fault. The measured tiers live on the full stack (eval).
                q = "expected mrr: n/a — query runs embedder-only by design (full stack: eval)"
            print(f"  {q} · index {index_version}")
            if cap.fallbacks:
                print(f"  DEGRADED (arms fell back): {'; '.join(cap.fallbacks)}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    """What a composed scope holds and whether it can be trusted — the CLI face of the MCP
    `status` tool, over the same engine functions so the two cannot answer differently."""
    from substrate import introspect, stack as _stack
    from substrate.store.index_store import IndexStore, SchemaMismatch

    if args.scope is not None and not args.scope.strip():
        print(f"FATAL: --scope {args.scope!r} names no scope.", file=sys.stderr)
        return 2
    if args.scope is None:
        try:
            payload = introspect.scopes_payload(args.registry)
        except scopes.ScopeError as e:
            # Every other registry entry point reports this as a FATAL line; this one raised a
            # traceback, from the single command whose job is diagnosing registry state.
            print(f"FATAL (scope): {e}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(payload, indent=2, ensure_ascii=False))
            return 0
        if not payload["scopes"]:
            print(f"  no scopes registered in {payload['registry']} — run `substrate compose`")
            return 0
        print(f"  registry: {payload['registry']}")
        for row in payload["scopes"]:
            src = ", ".join(row["sources"]) if row["sources"] else f"UNRESOLVED ({row['error']})"
            missing = "" if row["index_present"] else "  ·  INDEX MISSING"
            # Beside INDEX MISSING, because they are the same kind of news: this scope cannot
            # answer correctly right now. A frozen scope has an index and resolves fine, so
            # without this marker it is the one broken state that reads as healthy here.
            frozen = "  ·  FROZEN" if row["refresh"]["frozen"] else ""
            print(f"  {row['scope']:<12} <- {src}{missing}{frozen}")
            print(f"  {'':<12}    {row['db']}  ·  composed {row['composed']}")
        return 0

    try:
        entry = scopes.resolve(args.scope, args.registry)
    except scopes.ScopeError as e:
        print(f"FATAL (scope): {e}", file=sys.stderr)
        return 2

    # The SAME default as the MCP server: the embedder wired, so "can I trust this index" is
    # answered with real vector coverage. Defaulting to lexical-only here meant the CLI reported
    # `vectors: null` on a box where the server reported three unreachable arms — the same
    # question, two answers, under a docstring claiming they could not differ.
    st = _stack.build(hyde_model=None, rerank_model=None, lexical_only=args.lexical_only)
    # Deliberately NOT announce_if_rebuilt: this command exists to say whether an index can be
    # trusted, so refusing in the one state where it demonstrably cannot is the question, answered
    # with an error. It is reported as a field instead. `query` still refuses.
    try:
        store_cm = IndexStore(str(entry.db), migrate=False)
    except SchemaMismatch as e:
        print(f"FATAL (schema): {e}\n"
              f"  Rebuild the scope: `substrate compose` against its vault.",
              file=sys.stderr)
        return 2
    with store_cm as store:
        payload = introspect.status_payload(store, entry, stack=st, registry=args.registry)
        # The reasons, with the note's own value in them: this terminal's, never the payload's.
        reasons = {(q["vault"], q["path"]): q["reason"] for q in store.quarantined() or []}

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"  scope {payload['scope']!r}  ·  {payload['vault']}")
    print(f"  {payload['documents']} documents · {payload['passages']} passages · "
          f"{payload['outlines']} outlines  ·  index {payload['index_version']} "
          f"(schema v{payload['schema_version']})")
    print(f"  by vault {payload['by_vault']} · by tier {payload['by_tier']}")
    print(f"  by status {payload['by_status']} · by doc_type {payload['by_doc_type']}")
    print(f"  by confidence {payload['by_confidence']}")
    # Its own line, and said when it is zero: these notes are in `by status` and `by doc_type`
    # above as `active` and `reference`, where nothing tells them from notes that declared it.
    dflt = payload["defaulted"]
    if dflt is None:
        print("  defaulted: NOT COUNTED — this index was composed before the engine kept the "
              "count; the next `substrate compose` keeps it")
    else:
        print(f"  defaulted: {dflt['status']} note(s) declare no status (indexed as active) · "
              f"{dflt['doc_type']} declare no doc_type (indexed as reference)")
    # Every quarantined note on its own line, never a count alone: each is missing from every
    # answer this scope gives, and the reason is what the operator must fix.
    held = payload["quarantined"]
    if held is None:
        print("  quarantined: NOT RECORDED — this index was composed before the engine kept the "
              "record; the next `substrate compose` keeps it")
    elif not held:
        print("  quarantined: none")
    else:
        print(f"  QUARANTINED: {len(held)} note(s) are LEFT OUT of this index, because each "
              f"failed to compose. Fix each and recompose:")
        for q in held:
            why = reasons.get((q["vault"], q["path"])) or (
                q["kind"] + (f": {q['key']}" if q["key"] else ""))
            print(f"      {_quarantine.shown(q['vault'] + '/' + q['path'])}: "
                  f"{_quarantine.shown(why)}")
    # The copies left out are named one per line, as quarantined notes are: each is missing from
    # the index under its own path. Groups are counted and their first notes named.
    ident = payload["identical"]
    if ident is not None:
        if ident["duplicates"]:
            held_out = {(q["vault"], q["path"]) for q in held or []}
            print(f"  duplicates: {ident['duplicates']} note(s) are not indexed, each a copy of a "
                  f"note with the same doc_id and bytes, which answers in its place unless it is "
                  f"marked QUARANTINED:")
            for d in ident["duplicate_notes"]:
                of = d["copy_of"]
                print(f"      {_quarantine.shown(d['vault'] + '/' + d['path'])}: a copy of "
                      f"{_quarantine.shown(of['vault'] + '/' + of['path'])}"
                      + (", which is QUARANTINED, so neither is indexed"
                         if (of["vault"], of["path"]) in held_out else ""))
            if ident["duplicates"] > len(ident["duplicate_notes"]):
                print(f"      … and {ident['duplicates'] - len(ident['duplicate_notes'])} more")
        if ident["groups"]:
            print(f"  identical: {ident['groups']} group(s) of notes with the same text, "
                  f"{ident['notes']} notes, each indexed as its own. A sync conflict copy is one; "
                  f"delete or merge it:")
            for g in ident["listed"]:
                names = ", ".join(_quarantine.shown(n["vault"] + "/" + n["path"])
                                  for n in g["first"])
                more = g["notes"] - len(g["first"])
                print(f"      {names}" + (f", … and {more} more" if more else ""))
            if ident["groups"] > len(ident["listed"]):
                print(f"      … and {ident['groups'] - len(ident['listed'])} more group(s)")
        if ident["empty"]:
            print(f"  identical: {ident['empty']} note(s) with no body share their bytes with "
                  f"another (each indexed, holding nothing)")
    # Which spine keys a vault's manifest renames, and how many notes the guard holds: a rename
    # changes what a note's frontmatter means, so it is said here rather than left to the manifest.
    ek = payload["engine_keys"]
    if ek is not None and ek["renamed"] is None:
        print("  engine keys: UNKNOWN — the scope's vaults could not be resolved (see drift)")
    elif ek is not None and ek["renamed"]:
        print("  engine keys renamed: " + " · ".join(
            f"{_quarantine.shown(r['vault'])}: {r['field']} from "
            f"`{_quarantine.shown(r['key'])}`" for r in ek["renamed"])
              + ("" if ek["guarded"] is None else
                 f"  ·  {ek['guarded']} note(s) held by the guard"))
    v = payload["vectors"]
    if v is None:
        # "Not asked for" and "asked for, could not start" are the SAME None here, and stating the
        # wrong one is the distinction `unavailable` exists to preserve, misreported at the last
        # step. The payload already carries which it was — read it rather than assume.
        why = payload["retrieval_arms"]["unavailable"]
        print(f"  vectors: NOT CHECKED — {'; '.join(why)}" if why
              else "  vectors: not checked (--lexical-only)")
    elif v["complete"]:
        print(f"  vectors: {v['stored']}/{v['chunks']} under {v['model']}  ·  complete")
    else:
        print(f"  vectors: {v['stored']}/{v['chunks']} under {v['model']}  ·  INCOMPLETE — "
              f"{v['note']}")
    # Printed BEFORE drift, because it changes how the drift line reads: a stale scope whose last
    # recompose refused is a frozen index, while a stale scope with a clean refresh record is just
    # an edit made since the last tick. Same two numbers, opposite conclusions.
    r = payload["refresh"]
    if not r["known"]:
        print(f"  refresh: NO RECORD — {r['note']}")
    elif r["frozen"]:
        print(f"  refresh: FROZEN  ·  last attempt {r['attempted']} ({r['outcome']})  ·  "
              f"last success {r['succeeded'] or 'never'}")
        print(f"      {r['note']}")
    elif r["note"]:
        print(f"  refresh: {r['outcome']}  ·  last attempt {r['attempted']}  ·  "
              f"last success {r['succeeded'] or 'never'}")
        print(f"      {r['note']}")
    else:
        print(f"  refresh: {r['outcome']}  ·  {r['attempted']}")
    d = payload["drift"]
    if "error" in d:
        print(f"  freshness: UNCHECKABLE — {d['error']}")
    elif not d["stale"]:
        # `unreadable` notes were neither verified nor found missing — nothing is known about
        # them. Printing a bare "current" over them is an affirmative all-clear for files that
        # were never checked, which is the overstated completeness this whole module exists to
        # refuse. It is computed; until now it was never said.
        caveats = []
        if d["unverifiable"]:
            caveats.append(f"{d['unverifiable']} unverifiable (indexed without note_sha256; "
                           "recompose to check them)")
        if d["unreadable"]:
            caveats.append(f"{len(d['unreadable'])} UNREADABLE")
        if d["quarantined"]:
            caveats.append(f"{d['quarantined']} quarantined and unchanged since")
        head = "no changes detected" if d["unreadable"] else "current"
        print(f"  freshness: {head}  ·  {d['checked']} note(s) verified"
              + (f", {', '.join(caveats)}" if caveats else ""))
        for p in d["unreadable"][:5]:
            print(f"      unreadable: {p}")
    else:
        print(f"  freshness: STALE  ·  {len(d['changed'])} changed · {len(d['added'])} "
              f"not indexed · {len(d['removed'])} removed — re-run `substrate compose`")
        for label, paths in (("changed", d["changed"]), ("not indexed", d["added"]),
                             ("removed", d["removed"])):
            for p in paths[:5]:
                print(f"      {label}: {p}")
    return 0


def cmd_digests(args: argparse.Namespace) -> int:
    """Which digests are behind the area they summarise — a VAULT check, not an index one.

    Deliberately a separate command from `status` rather than a field on it. `status` answers
    "can this index be trusted", every field of which is read from a store that opened; this needs
    no index at all, so it still runs on a vault that was never composed or whose index refuses on
    a schema mismatch. And the two remedies differ in kind: a stale index is fixed by
    `substrate compose`, which the refresh agent already runs unattended, while a digest behind its
    area is fixed by a human rewriting a note. `substrate.digests` carries the full argument.
    """
    from substrate import digests
    from substrate import vault as _vault

    if args.scope is not None and args.project_vault is not None:
        # Same refusal as `_resolve_db`: a caller naming both has two vaults in mind, and honouring
        # one by precedence would audit a vault they did not choose while looking like the one they
        # did.
        print(f"FATAL: --scope {args.scope!r} and vault {args.project_vault!r} name two different "
              "vaults. Pass one.", file=sys.stderr)
        return 2
    if args.scope is not None:
        if not args.scope.strip():
            print(f"FATAL: --scope {args.scope!r} names no scope.", file=sys.stderr)
            return 2
        try:
            vault_path = scopes.resolve(args.scope, args.registry).vault
        except scopes.ScopeError as e:
            print(f"FATAL (scope): {e}", file=sys.stderr)
            return 2
    elif args.project_vault is not None:
        vault_path = Path(args.project_vault).expanduser()
    else:
        print("FATAL: pass a project vault path or --scope NAME.", file=sys.stderr)
        return 2

    try:
        payload = digests.audit(_vault.resolve_scope(vault_path))
    except _vault.VaultError as e:
        print(f"FATAL (vault): {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    if not payload["digests"]:
        print(f"  {vault_path}: no digests in the composed scope — nothing to check.")
        return 0
    print(f"  {vault_path}  ·  {len(payload['digests'])} digest(s): {payload['measured']} measured "
          f"({payload['behind']} behind), {payload['unmeasurable']} UNMEASURABLE")
    print(f"      {payload['note']}")
    for r in payload["digests"]:
        head = f"{r['vault']}/{r['area']}"
        if not r["measurable"]:
            print(f"  UNMEASURABLE  {head}  ·  {Path(r['path']).name}")
            print(f"      {r['reason']}")
        elif r["stale"]:
            print(f"  BEHIND  {head}  ·  {Path(r['path']).name}  ·  {len(r['newer'])} of "
                  f"{r['members']} member(s) newer than the digest")
            for p in r["newer"][:5]:
                print(f"      newer: {p}")
        else:
            print(f"  current  {head}  ·  {Path(r['path']).name}  ·  {r['members']} member(s)")
    if payload["unreadable"]:
        # `stale: false` over notes that were never examined is the overstated completeness this
        # whole engine keeps retracting — say the sweep was incomplete, as `status` does for drift.
        print(f"  INCOMPLETE — {len(payload['unreadable'])} note(s) unreadable, so a digest may be "
              "behind its area without this saying so")
        for p in payload["unreadable"][:5]:
            print(f"      unreadable: {p}")
    return 0


def _refresh_outcomes() -> list[str]:
    """The outcome vocabulary, read from the module that INTERPRETS it rather than restated here.
    A hand-copied `choices` list is how an outcome becomes recordable but unreadable."""
    from substrate import refresh_state

    return sorted(refresh_state.OUTCOMES)


def _mb(n: int) -> str:
    return f"{n / 1e6:,.1f} MB"


def cmd_frontmatter(args: argparse.Namespace) -> int:
    """`check`: every note in the registered vaults (or one scope's) whose frontmatter is not YAML,
    or that YAML reads differently from the engine. `fix`: the same, with the rewrite of each note
    that is not YAML; it writes only with `--write`, and only into project vaults unless
    `--include-inherited`. Exit 1 while a note that is not YAML is left, 2 when a vault could not be
    read whole, else 0: a note that is YAML but read differently is reported, not counted."""
    from substrate import frontmatter as fm
    from substrate import vault as _vault

    try:
        vaults, projects = fm.vaults_of(args.scope, args.registry)
    except (scopes.ScopeError, _vault.VaultError, OSError, RuntimeError, ValueError) as e:
        print(f"FATAL: {e}", file=sys.stderr)
        return 2
    fixing = args.frontmatter_cmd == "fix"
    writing = fixing and args.write
    rep = fm.check(vaults, fix=fixing, write=writing,
                   writable=None if getattr(args, "include_inherited", False) else projects)
    for f in rep.findings:
        print(f"{f.path}: {f.kind}")
        for r in f.reasons:
            print(f"    {r}")
        if not fixing:
            continue
        if f.path in rep.written:
            print("    fixed")
        elif f.fixed is not None:
            print("    can be fixed (dry run; --write --include-inherited applies)" if f.inherited
                  else "    can be fixed (dry run; --write applies)")
        else:
            print(f"    not fixed: {f.refused}")
    for e in rep.errors:
        print(f"ERROR: {e}", file=sys.stderr)
    for p in rep.not_utf8:
        print(f"{p}: not UTF-8, so not read (compose refuses it too)")
    not_yaml = [f for f in rep.findings if f.kind == fm.NOT_YAML]
    left = [f for f in not_yaml if f.path not in rep.written]
    print(f"\n{rep.notes} note(s) in {len(rep.vaults)} vault(s): {len(not_yaml)} not YAML, "
          f"{len(rep.findings) - len(not_yaml)} read differently by YAML and the engine"
          + (f"; {len(rep.written)} written, {len(left)} not YAML left" if writing else ""))
    if rep.errors:
        return 2
    return 1 if left else 0


def cmd_blobs(args: argparse.Namespace) -> int:
    """The blob store: `status`, `forget`, and the two plan-then-confirm sweeps, `gc` and `adopt`.

    Exit 2 is a store or registry that cannot be used, or a plan refused (incomplete knowledge, or
    a `--confirm` token that no longer matches what would run). Nothing is done on a refusal.
    """
    import shlex

    from substrate import blob_lifecycle as life

    def again(*extra: str) -> str:
        argv = ["substrate", "blobs", args.blobs_cmd]
        if args.registry:
            argv += ["--registry", args.registry]
        return shlex.join([*argv, *extra])

    try:
        store = blobs.root()
        if args.blobs_cmd == "status":
            from substrate.extract import conversion_quarantine, convert_cache

            st = life.status(args.registry, store)
            st["quarantine"] = conversion_quarantine.listing(store)
            st["convert_cache"] = convert_cache.summary(store)
            if args.json:
                print(json.dumps(st, indent=2))
                return 0
            o, a = st["originals"], st["audio"]
            print(f"store       : {st['store']}  (location from {st['config']}, else the default)")
            print(f"held        : {st['blobs']} blob(s), {_mb(st['bytes'])}  ·  "
                  f"{st['discarded']} forgotten")
            print(f"originals   : {o['named']} named by notes — {o['stored']} stored, "
                  f"{o['missing']} missing, {o['discarded']} forgotten")
            print(f"audio       : {a['named']} named, {a['stored']} held on this Mac")
            print(f"unreferenced: {st['unreferenced']}  (`substrate blobs gc --unreferenced`)")
            print(f"only copy   : {st['only_copy']} stored original(s) no longer where a note last "
                  "saw them — this store is their only local copy")
            print(f"read        : {len(st['vaults'])} vault(s) registered in {st['registry']}")
            print(f"conversion quarantine: {len(st['quarantine'])} file(s)"
                  + ("  (`substrate ingest --retry-quarantined` tries one again)"
                     if st["quarantine"] else ""))
            for row in st["quarantine"]:
                print(f"  {row['checksum'][:12]}…  {row['format']}  {row['fault']}  {row['at']}")
            cc = st["convert_cache"]
            print(f"conversion cache: {cc['entries']} entr{'y' if cc['entries'] == 1 else 'ies'}, "
                  f"{_mb(cc['bytes'])}  ·  "
                  + (f"{cc['stale']} stale" if cc["stale"] is not None else "stale unknown here")
                  + f"  ·  {len(cc['orphaned'])} whose original is not stored")
            for where in cc["unread"]:
                print(f"WARNING (blobs): {where} could not be read, so the conversion cache's "
                      "counts leave it out", file=sys.stderr)
            for checksum in cc["orphaned"]:
                print(f"  {checksum}  cached, original not stored; only `substrate blobs forget` "
                      "removes it, and that also keeps ingest from storing these bytes again")
            for c in st["still_held"]:
                print(f"STILL HELD  : {c} was forgotten but is still stored; `substrate blobs "
                      "forget` it again", file=sys.stderr)
            for line in st["exposed"]:
                print(f"EXPOSED     : {line}", file=sys.stderr)
            for line in st["leftovers"]:
                print(f"leftover    : {line} (an interrupted write; never served)")
            if not st["complete"]:
                print("\nINCOMPLETE: counts above omit what could not be read:", file=sys.stderr)
                for line in st["problems"][:20]:
                    print(f"  {line}", file=sys.stderr)
            return 0
        if args.blobs_cmd == "forget":
            had = blobs.forget(args.checksum, store=store)
            print(f"forgot {args.checksum}: " + ("deleted, with what was derived from it, and "
                  "tombstoned so ingest will not re-add it" if had else "not held; anything "
                  "derived from it deleted, and tombstoned so ingest will not add it"))
            return 0
        if args.blobs_cmd == "gc":
            if not args.unreferenced:
                print("FATAL: name what to collect: `--unreferenced` is the only sweep.",
                      file=sys.stderr)
                return 2
            retire = [Path(v).expanduser() for v in args.retire_vault]
            plan = (life.gc_apply(args.confirm, args.registry, store, retire=retire)
                    if args.confirm else life.gc_plan(args.registry, store, retire=retire))
            verb = "removed" if args.confirm else "would remove"
            print(f"read {len(plan.vaults)} vault(s) registered in {plan.registry}:")
            for v in plan.vaults:
                print(f"  {v}")
            for c, n in sorted(plan.remove.items()):
                print(f"  {verb} {c}  ({_mb(n)})")
            print(f"{verb} {len(plan.remove)} blob(s) none of those vaults' notes name, "
                  f"{_mb(sum(plan.remove.values()))}.")
            if plan.recent:
                print(f"kept {len(plan.recent)} unreferenced blob(s) stored or seen in the last "
                      f"{life.MIN_AGE_DAYS} days: an ingest may not have promoted its note yet.")
            if not args.confirm and (plan.remove or plan.retired):
                flags = [x for v in args.retire_vault for x in ("--retire-vault", v)]
                print(f"\nTo remove them: "
                      f"{again('--unreferenced', *flags, '--confirm', plan.token)}")
            return 0
        if args.blobs_cmd == "adopt":
            search = [Path(d).expanduser() for d in args.search]
            plan = (life.adopt_apply(args.confirm, search, args.registry, store) if args.confirm
                    else life.adopt_plan(search, args.registry, store))
            verb = "adopted" if args.confirm else "would adopt"
            for c, src in sorted(plan.found.items()):
                print(f"  {verb} {c}  from {src}")
            print(f"{verb} {len(plan.found)} original(s); {len(plan.missing)} still missing "
                  "(re-extraction cannot run for those).")
            for line in plan.scan_errors[:20]:
                print(f"  not read: {line}", file=sys.stderr)
            if not args.confirm and plan.found:
                flags = [x for d in args.search for x in ("--search", d)]
                print(f"\nTo adopt them: {again(*flags, '--confirm', plan.token)}")
            return 0
    except life.Refused as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2
    except blobs.BlobError as e:
        print(f"FATAL (blob store): {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"FATAL (blob store): {e.filename or ''}: {e.strerror or e}", file=sys.stderr)
        return 2
    raise AssertionError(args.blobs_cmd)


def cmd_refresh_record(args: argparse.Namespace) -> int:
    """Record what an unattended refresh pass did to one or more scopes.

    The engine owns this write rather than the shell script that calls it, and that is the point
    of having a subcommand at all. A bash heredoc could emit the same JSON — and then the format
    would have two authors, with the reader in Python and the writer in shell drifting exactly as
    docs/principles.md's third law describes: a key one side stops writing is invisible to the other,
    which reads the default and reports a healthy scope.

    Deliberately says nothing about WHETHER the scope is registered. The freeze signal must be
    recordable for a scope whose compose just refused, which is the state most likely to leave the
    registry disagreeing with reality.
    """
    from substrate import refresh_state

    failed = 0
    # Once for the call, not per scope: what no entry asks for any more, whichever scope it was.
    refresh.withdraw_snapshots(args.registry, say=_say_refresh_line(args.quiet))
    for name in args.scope:
        # Held until the record line is printed, so the snapshot's line still comes after it.
        said: list[str] = []
        try:
            path = refresh.record_and_publish(name, args.outcome, args.registry, say=said.append)
        except refresh_state.RefreshStateError as e:
            # Per scope, and the loop continues: one unusable name must not silently cost the
            # other six their record, which would leave them looking un-refreshed forever.
            print(f"FATAL (refresh-record {name}): {e}", file=sys.stderr)
            failed += 1
            continue
        if not args.quiet:
            print(f"  {name}: {args.outcome}  ->  {path}")
        for line in said:
            _say_refresh_line(args.quiet)(line)
    return 2 if failed else 0


def _say_refresh_line(quiet: bool):
    """`refresh-record`'s printer: warnings to stderr always, the rest to stdout unless quiet."""
    def say(line: str) -> None:
        if line.startswith("WARNING"):
            print(line, file=sys.stderr)
        elif not quiet:
            print(line)
    return say


def cmd_publish_snapshot(args: argparse.Namespace) -> int:
    """Publish one scope's agent snapshot now — the first publish, or one outside a refresh."""
    from substrate import agent

    try:
        config = agent.load_config(args.registry)
        if (broken := config.broken.get(args.scope)) is not None:
            print(f"FATAL (publish-snapshot): {broken.error} Not published.", file=sys.stderr)
            return 2
        entry = config.targets.get(args.scope)
        target = Path(args.dir).expanduser() if args.dir else entry.dir if entry else None
        if target is None:
            print(f"FATAL: no --dir, and {args.scope!r} is not under [publish] in "
                  f"{agent.CONFIG_FILENAME} beside the registry.", file=sys.stderr)
            return 2
        # The opt-in was written for the entry's folder, so another folder gets no calls, and
        # only the entry's folder is recorded for withdrawal when the entry goes.
        own = entry is not None and target.resolve() == entry.dir.resolve()
        p = agent.publish(args.scope, target, registry=args.registry,
                          include_sources=own and entry.include_sources, record=own)
    except agent.AgentError as e:
        print(f"FATAL (publish-snapshot): {e}", file=sys.stderr)
        return 2
    print(f"  {p.scope}: snapshot {'published' if p.rewrote else 'verified, unchanged'} -> "
          f"{p.db}"
          + (f" · {p.excluded} document(s) outside the vaults excluded" if p.excluded else ""))
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    from substrate.eval.runner import GoldError, report, run
    from substrate.store.index_store import SchemaMismatch

    gold_path = Path(args.gold).expanduser()
    baseline_path = Path(args.baseline).expanduser()
    baseline = json.loads(baseline_path.read_text("utf-8")) if baseline_path.exists() else None

    # Hybrid when the embedder is reachable, pure lexical when it is not. Auto-detected
    # rather than flagged, mirroring Scripta's Embedder.isConfigured: the engine should not
    # need a different command line depending on whether a local daemon happens to be up.
    embedder = None
    if not args.no_vector:
        from substrate.embed.engine import DEFAULT_MODEL as EMBED_DEFAULT
        from substrate.embed.engine import OllamaEmbedder
        from substrate.retrieve.local_models import EMBED_SENDS, cloud_refusal

        from substrate.embed.engine import AppleEmbedder

        # By name, before the arm is built, as the reranker's check below does. A cloud model only
        # the listing marks is refused after `available()`: either way the run is refused, not
        # measured lexical-only under a hybrid label.
        refusal = cloud_refusal("--embed-model", args.embed_model, sends=EMBED_SENDS)
        if refusal:
            print(f"FATAL: {refusal}", file=sys.stderr)
            return 2
        cand = (AppleEmbedder() if args.embed_model.startswith("apple")
                else OllamaEmbedder(model=args.embed_model, prefix_style=args.embed_style))
        embedder = cand if cand.available() else None
        if embedder is None and _refused_as_cloud(
                cand, "embedder", "--embed-model" if args.embed_model != EMBED_DEFAULT else None,
                args.embed_model, EMBED_SENDS):
            return 2
        # GUARD: a vector config with no stored vectors degrades silently to lexical-only and
        # still prints a plausible MRR. That has invalidated three measurements, every time
        # because a key change orphaned the vectors. Refuse to report rather than mislead.
        if embedder is not None:
            from substrate.store.index_store import IndexStore as _IS

            # migrate=False: this guard COUNTS vectors, and a migrating open would have dropped
            # them a line before counting — then truthfully reported 0/0 and told the operator to
            # re-embed an index it had just deleted.
            try:
                _cm = _IS(args.db, migrate=False)
            except SchemaMismatch as e:
                print(f"FATAL (schema): {e}\n"
                      f"  Rebuild it: `substrate index --migrate --db {args.db}`, then\n"
                      f"  `substrate embed --db {args.db}` — the drop takes the vectors too, and\n"
                      f"  this command refuses an incomplete vector space.", file=sys.stderr)
                return 2
            with _cm as _s:
                _n = _s.db.execute(
                    "SELECT COUNT(*) FROM chunk_vectors WHERE embed_model=?", (embedder.key,)
                ).fetchone()[0]
                _total = _s.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            # COMPLETENESS, not presence. An earlier version checked >0 and would have
            # passed a partially-embedded corpus (256 of 1811 after a timeout), reporting a
            # confident MRR computed on 14% of the data. Presence was attached to the
            # result; completeness was not. Same failure family as docs/principles.md.
            if _n < _total:
                print(f"FATAL: {embedder.key!r} has {_n}/{_total} vectors — "
                      f"{'none' if _n == 0 else 'INCOMPLETE (partial embed?)'}. Run: "
                      f"substrate embed --model {args.embed_model}", file=sys.stderr)
                return 2
            print(f"  vectors : {_n}/{_total} under {embedder.key}")
        # GUARD: a vector config with no vectors silently degrades to lexical-only and
        # reports a plausible number. That has now invalidated three measurements — every
        # time, because a key change orphaned the stored vectors. Refuse to report instead.
        if embedder is not None:
            from substrate.store.index_store import IndexStore as _IS

            try:
                _cm = _IS(args.db, migrate=False)
            except SchemaMismatch as e:
                print(f"FATAL (schema): {e}\n"
                      f"  Rebuild it: `substrate index --migrate --db {args.db}`, then\n"
                      f"  `substrate embed --db {args.db}` — the drop takes the vectors too, and\n"
                      f"  this command refuses an incomplete vector space.", file=sys.stderr)
                return 2
            with _cm as _s:
                _n = _s.db.execute(
                    "SELECT COUNT(*) FROM chunk_vectors WHERE embed_model=?", (embedder.key,)
                ).fetchone()[0]
            if _n == 0:
                print(f"FATAL: no vectors stored for {embedder.key!r}. "
                      f"Run: substrate embed --model {args.embed_model} "
                      f"--embed-style {args.embed_style}", file=sys.stderr)
                return 2
            print(f"  vectors: {_n} under {embedder.key}")
        print(f"  retrieval: {'hybrid (lexical + vector)' if embedder else 'lexical only'}")
    expander = None
    if not args.no_hyde or args.multi_query:
        from substrate.retrieve.expand import DEFAULT_MODEL as HYDE_DEFAULT
        from substrate.retrieve.local_models import HYDE_SENDS, cloud_refusal

        # By name, before either generator is built, as the embedder's and reranker's are: left to
        # `available()`, a cloud model reads as "expansion: unavailable" and the run is measured
        # without it.
        refusal = cloud_refusal("--hyde-model", args.hyde_model, sends=HYDE_SENDS)
        if refusal:
            print(f"FATAL: {refusal}", file=sys.stderr)
            return 2
    if not args.no_hyde:
        from substrate.retrieve.expand import AUTO, OFF, AppleFMExpander, HyDE, LlamaServerHyDE

        if args.hyde_model in (AUTO, OFF):
            print(f"FATAL: eval measures a NAMED HyDE model; got {args.hyde_model!r}. Name one "
                  f"(`--hyde-model qwen3.5:4b-mlx`), or pass --no-hyde.", file=sys.stderr)
            return 2

        from substrate.embed.cache import VectorCache

        vc = VectorCache(args.cache)
        if args.hyde_model in ("apple", "apple-fm"):
            cand = AppleFMExpander(cache=vc)
        elif args.hyde_model in ("bonsai", "bonsai-27b", "llama-server"):
            cand = LlamaServerHyDE(cache=vc, prompt_id=args.hyde_prompt)
        else:
            cand = HyDE(model=args.hyde_model, cache=vc, prompt_id=args.hyde_prompt)
        expander = cand if cand.available() else None
        if expander is None and _refused_as_cloud(
                cand, "HyDE", "--hyde-model" if args.hyde_model != HYDE_DEFAULT else None,
                args.hyde_model, HYDE_SENDS):
            return 2
        print(f"  expansion: {'HyDE via ' + args.hyde_model if expander else 'unavailable'}")

    mq = None
    if args.multi_query:
        from substrate.embed.cache import VectorCache as _VC
        from substrate.retrieve.expand import MultiQuery

        cand = MultiQuery(model=args.hyde_model, n=args.multi_query, cache=_VC(args.cache))
        mq = cand if cand.available() else None
        if mq is None and _refused_as_cloud(
                cand, "multi-query", "--hyde-model" if args.hyde_model != HYDE_DEFAULT else None,
                args.hyde_model, HYDE_SENDS):
            return 2
        print(f"  multi-query: {args.multi_query} variants" if mq else "  multi-query: unavailable")

    # --no-gate is meaningful ONLY on a --cross-encoder rerank run. Two misuse cases, both caught
    # HERE (before the rerank block, so --no-rerank cannot skip the check): with a listwise rerank
    # the arm gates unconditionally, so "(gate off)" would mislabel a fully gated run in
    # EXPERIMENTS.md; with --no-rerank there is no gate at all, so the flag is a silent no-op.
    # Fail rather than accept a config where --no-gate does not mean what it says.
    if args.no_gate and (args.no_rerank or not args.cross_encoder):
        print("FATAL: --no-gate applies only to a --cross-encoder rerank run (the listwise arm "
              "gates unconditionally; --no-rerank has no gate). Refusing a config whose --no-gate "
              "would be silently ignored.", file=sys.stderr)
        return 2

    rr = None
    if not args.no_rerank:
        from substrate.embed.cache import VectorCache as _VC2

        if args.rerank_pool < 1:
            print("FATAL: --rerank-pool must be >= 1.", file=sys.stderr)
            return 2
        from substrate.retrieve.local_models import RERANK_SENDS, cloud_refusal

        # Before the reranker is built, so the refusal says "cloud" rather than "not available".
        refusal = args.rerank_model and cloud_refusal(
            "--rerank-model", args.rerank_model, sends=RERANK_SENDS)
        if refusal:
            print(f"FATAL: {refusal}", file=sys.stderr)
            return 2

        if args.rerank_model in ("apple", "apple-fm"):
            from substrate.retrieve.rerank import AppleFMReranker

            model = args.rerank_model
            # Apple FM overflows above ~10 candidates (measured), so it keeps its own default
            # unless the pool was set explicitly. Silently handing it 20 returns empty replies
            # and every query falls back to fused order.
            pool = args.rerank_pool if args.rerank_pool != 20 else 10
            cand = AppleFMReranker(pool=pool, cache=_VC2(args.cache))
        elif args.cross_encoder:
            from substrate.retrieve.rerank_cross import DEFAULT_MODEL as _CE
            from substrate.retrieve.rerank_cross import CrossEncoderReranker

            model = args.rerank_model or _CE
            cand = CrossEncoderReranker(model=model, pool=args.rerank_pool,
                                        cache=_VC2(args.cache), gate=not args.no_gate)
        else:
            from substrate.retrieve.rerank import DEFAULT_MODEL as _LW
            from substrate.retrieve.rerank import LLMReranker

            model = args.rerank_model or _LW
            cand = LLMReranker(model=model, pool=args.rerank_pool, cache=_VC2(args.cache))

        # Same discipline as the vector guard above: an arm that cannot run must refuse to
        # report, not silently report the control. A missing reranker still passes every
        # gate — those are computed on the LEXICAL cohort, which the gate mostly skips — so
        # it would exit 0 while semantic MRR quietly drops by the ~0.095 the reranker is worth.
        if not cand.available():
            if _refused_as_cloud(cand, "reranker",
                                 "--rerank-model" if args.rerank_model else None, model,
                                 RERANK_SENDS):
                return 2
            print(f"FATAL: reranker {model!r} is not available at {cand.host}. "
                  f"Refusing to report an unreranked run under a reranked label.",
                  file=sys.stderr)
            return 2
        rr = cand
        kind = "cross" if args.cross_encoder else "listwise"
        gate_note = " (gate off)" if args.no_gate else ""
        # Print the RESOLVED pool, not the flag. Apple FM silently uses 10 (it overflows at
        # 20), so echoing args.rerank_pool logged "pool=20" over a run that used 10 -- a wrong
        # row in EXPERIMENTS.md, which is the failure mode this project keeps retracting for.
        print(f"  rerank: {kind} {model} pool={cand.pool}{gate_note}")

    try:
        summary, gold = run(args.db, gold_path, k=args.k, route=not args.no_route,
                            embedder=embedder, expander=expander, multiquery=mq, reranker=rr)
    except SchemaMismatch as e:
        # The runner opens read-only, so a version-mismatched index refuses instead of being
        # dropped and measured empty. Reported here rather than as a traceback, and NOT folded
        # into the GoldError arm below: this is the index's version, not the gold file's shape.
        print(f"FATAL (schema): {e}\n"
              f"  Rebuild it: `substrate index --migrate --db {args.db}`, then\n"
              f"  `substrate embed --db {args.db}` to restore the vectors the drop removes.",
              file=sys.stderr)
        return 2
    except GoldError as e:
        # A bad gold file — malformed/vacuous cases, bad JSON, or no 'cases' — fails clean here,
        # like every other validation in this CLI, not with a raw traceback. Caught by TYPE, not by
        # bare ValueError: a genuine ValueError from the eval pipeline must not read as a gold bug.
        print(f"FATAL: {e}", file=sys.stderr)
        return 2

    # Refuse a number measured under a degradation its label does not state. retrieve() records
    # every mid-run arm failure — embedder, HyDE, multi-query, or a reranker that fell back to
    # fused order — ON the Trace, which run_case threads onto CaseResult.degraded. The condition
    # travels WITH the case (docs/principles.md), so the eval can refuse AND name which query rather
    # than read a per-arm scalar from the side. These arms share one Ollama daemon, so one
    # hiccup can hit several at once; a single degraded query taints the aggregate.
    degraded = [c for c in summary.cases if c.degraded]
    if degraded:
        for c in degraded[:5]:
            print(f"    {c.id}: {c.degraded}", file=sys.stderr)
        print(f"\nFATAL: {len(degraded)} of {len(summary.cases)} queries degraded mid-run "
              f"(shown above) — measured under a different configuration than the label claims. "
              f"Re-run once the local daemon is stable.", file=sys.stderr)
        return 2

    if getattr(rr, "abstentions", 0):
        print(f"  note: {rr.abstentions} unparseable verdicts abstained "
              "(kept below every yes, same tier as no)")

    ok = report(summary, gold, baseline)

    if ok and args.update_baseline:
        baseline_path.write_text(
            json.dumps(
                {
                    "metrics": summary.metrics,
                    "semantic_mrr": round(
                        sum(
                            1.0 / c.both_rank
                            for c in summary.cases
                            if c.cohort == "semantic" and c.both_rank
                        )
                        / max(sum(1 for c in summary.cases if c.cohort == "semantic"), 1),
                        4,
                    ),
                    "cases": {
                        c.id: {"passed": c.passed, "rank": c.both_rank, "cohort": c.cohort}
                        for c in summary.cases
                    },
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        print(f"  baseline updated -> {baseline_path}")
    return 0 if ok else 1


def _refused_as_cloud(arm: object, label: str, flag: str | None, model: str, sends: str) -> bool:
    """True, having printed the refusal, when `arm.available()` refused `model` as a cloud model:
    one the listing alone gives away (`remote_host`), after the name passed `cloud_refusal`. `flag`
    is None for the arm's own default, which no flag can be left out to avoid."""
    from substrate.retrieve.local_models import cloud_message

    if not getattr(arm, "refused_cloud", False):
        return False
    why = cloud_message(flag, model, sends=sends)
    print(f"FATAL: {why}" if flag else f"FATAL: {label} {why}", file=sys.stderr)
    return True


def cmd_embed(args: argparse.Namespace) -> int:
    from substrate.embed.engine import DEFAULT_MODEL, EmbeddingError, OllamaEmbedder
    from substrate.retrieve.local_models import EMBED_SENDS, cloud_message, cloud_refusal
    from substrate.store.index_store import IndexStore, SchemaMismatch

    # FIRST: decidable from the name alone, and the request it refuses would carry every note in
    # the index off this Mac. The refresh pass runs this command with no --model, so only a flag
    # can name a cloud model here; one the listing alone marks is refused after the probe.
    refusal = cloud_refusal("--model", args.model, sends=EMBED_SENDS)
    if refusal:
        print(f"FATAL: {refusal}", file=sys.stderr)
        return 2

    # `--scope` for a caller that leaves the index's location to the engine (`_index_location`).
    args.db = _resolve_db(args)

    from substrate.embed.engine import AppleEmbedder

    eng = (AppleEmbedder() if args.model.startswith("apple")
           else OllamaEmbedder(model=args.model, host=args.host, prefix_style=args.embed_style))

    from substrate.embed.cache import VectorCache, content_sha
    from substrate.stack import DEFAULT_CACHE

    # THE DEFAULT CACHE IS NEVER RELATIVE TO CWD. The bundled shims `cd` to the engine root inside
    # the signed app, and Scripta runs `embed --scope <name>` with no `--cache` after every
    # compose, so the old `out/vector-cache.db` default wrote into the bundle: it broke the code
    # seal, failed outright where /Applications is not user-writable, and changed the tree a
    # Sparkle delta hashes.
    # `stack.DEFAULT_CACHE` is the per-user path the engine already defines (the query stack keeps
    # its HyDE and rerank entries there; its embedder reads vectors from the index, not from here),
    # and one cache across scopes embeds core-vault's passages once rather than once per scope that
    # inherits it. The `out/` eval fixture's callers pass `--cache out/vector-cache.db` explicitly.
    cache_path = args.cache or str(DEFAULT_CACHE)

    t0 = time.monotonic()
    # `embed` WRITES vectors but cannot write chunks, so against a version-mismatched index it is
    # a read path: the migrating open dropped every chunk, and what followed was not an error but
    # a success — "index already fully embedded", because zero chunks are missing zero vectors.
    #
    # This supersedes the `refuse_if_rebuilt(repopulates=False)` that used to sit here (the
    # function is now `announce_if_rebuilt`, write-paths only). That check
    # fired AFTER the open, which is after the drop: it could report the destruction, never
    # prevent it. With `migrate=False` the refusal happens before anything is written, so
    # `store.rebuilt` is now False by construction on this path and the old call could not fire.
    #
    # BEFORE the availability probe, deliberately. The schema verdict is decidable from the
    # arguments alone, and paying a live daemon probe to reach an answer that does not depend on it
    # is the defect already corrected for `cmd_query`. It also decided which failure a caller sees:
    # with the probe first, a version-mismatched index on a machine with no Ollama reported "model
    # not available" — sending the operator to fix a daemon when the actual fault was the index.
    try:
        store_cm = IndexStore(args.db, migrate=False)
    except SchemaMismatch as e:
        print(f"FATAL (schema): {e}\n"
              "  Rebuild it deliberately: `substrate compose <vault>` for a scope, or\n"
              f"  `substrate index --migrate --db {args.db}` for an `out/` index — then re-run\n"
              "  this command, since the drop takes the vectors with it.", file=sys.stderr)
        return 2

    # try/finally, not a bare close on the False branch: the store is open by now, and an
    # `available()` that RAISES rather than returning False would leak the sqlite connection.
    try:
        reachable = eng.available()
    except Exception:
        store_cm.close()
        raise
    if not reachable and getattr(eng, "refused_cloud", False):
        # The default when no flag named it (the refresh pass): there is no flag to leave out.
        flag = "--model" if args.model != DEFAULT_MODEL else None
        why = cloud_message(flag, args.model, sends=EMBED_SENDS)
        print(f"FATAL: {why}" if flag else f"FATAL: embedder {why}", file=sys.stderr)
        store_cm.close()
        return 2
    if not reachable:
        print(f"FATAL: {args.model!r} not available at {args.host}. "
              "Start `ollama serve` (OLLAMA_MODELS must point at the drive).", file=sys.stderr)
        store_cm.close()
        return 2

    with store_cm as store, VectorCache(cache_path) as cache:
        dropped = store.drop_vectors(keeping_model=eng.key)
        if dropped:
            print(f"  dropped {dropped} vectors from other model spaces")

        pending = store.chunks_missing_vectors(eng.key)
        if not pending:
            print("  index already fully embedded")
            return 0

        # Content-addressed lookup FIRST. A chunker change renumbers every chunk_id, so
        # without this the whole corpus re-embeds even when the text is largely unchanged.
        shas = {cid: content_sha(text) for cid, text in pending}
        cached = cache.get_many(sorted(set(shas.values())), eng.key)

        hits = [(cid, cached[shas[cid]]) for cid, _ in pending if shas[cid] in cached]
        misses = [(cid, text) for cid, text in pending if shas[cid] not in cached]
        print(f"  {len(pending)} chunks missing vectors · "
              f"{len(hits)} from cache · {len(misses)} to embed")

        if hits:
            store.store_vectors(hits, eng.key)

        done = 0
        for i in range(0, len(misses), 256):
            batch = misses[i : i + 256]
            try:
                vecs = eng.embed_documents([t for _, t in batch])
            except EmbeddingError as e:
                print(f"FATAL: {e}", file=sys.stderr)
                return 3
            pairs = list(zip(batch, vecs, strict=True))
            store.store_vectors([(cid, v) for (cid, _), v in pairs], eng.key)
            cache.put_many([(shas[cid], v) for (cid, _), v in pairs], eng.key)
            done += len(pairs)
            print(f"    embedded {done}/{len(misses)}", end="\r", flush=True)

        store.checkpoint()
        el = time.monotonic() - t0
        cs = cache.stats()
        print(f"\n  {len(hits)} reused · {done} embedded in {el:.1f}s")
        print(f"  cache: {cs['vectors']} vectors, {cs['bytes'] / 1e6:.1f} MB -> {cache_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="substrate", description=_DESCRIPTION,
        epilog="`substrate help <command>` shows one command's options.",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action=_Version, help="print the engine's version and exit")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="<command>", title="commands")

    ini = sub.add_parser("init", help="write a minimal .substrate.toml into a folder of notes, so "
                                      "compose can index it")
    ini.add_argument("vault", help="an existing folder of notes; init creates no folder")
    ini.add_argument("--name", default=None,
                     help="the scope name (default: the folder name, lowercased, with its accents "
                          "dropped and each run of other characters made one `-`)")
    ini.add_argument("--registry", default=None,
                     help=f"the scope registry a name is checked against, not written (default "
                          f"${scopes.ENV_VAR}, else {scopes.DEFAULT_REGISTRY})")
    ini.set_defaults(func=cmd_init)

    ing = sub.add_parser("ingest", help="ingest one source document; run `substrate formats` for "
                                        "what is accepted")
    ing.add_argument("path", nargs="?", default=None,
                     help="the document. Format detected from the extension; --pdf / --md declare "
                          "it instead")
    # `required=True` is gone from BOTH of these and neither is a loosened gate:
    #   * --pdf: the positional path is the general entry point, so the flag became one of three
    #     ways to name an input. Passing it still routes to the PDF arm unconditionally.
    #   * --doc-class: still required FOR PDF, enforced in cmd_ingest where the arm is known,
    #     because argparse cannot express "required only when the input is a PDF". Every other
    #     format defaults to absence — see extract/convert.py's module docstring for why an
    #     extension is not evidence about a document's class.
    ing.add_argument("--pdf", default=None, help="read PATH as PDF (the original arm)")
    ing.add_argument("--md", default=None, help="read PATH as markdown whatever it is named")
    # DECLARABLE_CLASSES, not POLICIES: `unclassified` is a policy key so the chunker and the class
    # gate can look it up, but offering it here would let the CLI declare the absence marker —
    # which `classes.apply` refuses anyway, so the choice would be a dead option that reads live.
    ing.add_argument("--doc-class", default=None, choices=sorted(classes.DECLARABLE_CLASSES))
    ing.add_argument("--out", required=True)
    ing.add_argument("--pages", default=None, help="e.g. 1-40 (PDF only)")
    ing.add_argument("--batch", type=int, default=100, help="(PDF only, with --docling-models)")
    ing.add_argument("--retry-quarantined", action="store_true",
                     help="convert a file again that an earlier ingest quarantined, after the "
                          "converter hung, crashed or answered garbage on it twice")
    ing.add_argument("--reconvert", action="store_true",
                     help="for a format the conversion cache keeps, convert in a worker even where "
                          "the cache holds this file's markdown. A conversion that passes its gates "
                          "replaces the cached one, even if the ingest is then refused for another "
                          "reason, such as its class. One the converter refuses keeps nothing. One "
                          "that faults twice quarantines the file as any ingest does; "
                          "--retry-quarantined then reads the cached conversion again, where it is "
                          "still there and passes its gates, and starts a worker where it is not")
    ing.add_argument("--docling-models", default=None, metavar="DIR",
                     help="a folder holding docling's layout and table models. Optional: without it, "
                          "or when the folder is not there, a PDF is read from its own text layer and "
                          "an image or a scanned page by Apple's on-device recognizer")
    ing.set_defaults(func=cmd_ingest)

    fmts = sub.add_parser("formats",
                          help="every accepted input format, the doc-class default for each, and "
                               "the formats this engine REFUSES with the specific reason")
    fmts.set_defaults(func=cmd_formats)

    ingmd = sub.add_parser("ingest-md")
    ingmd.add_argument("--md", required=True)
    ingmd.add_argument("--doc-class", default=None, choices=sorted(classes.DECLARABLE_CLASSES),
                       help="overrides frontmatter; defaults to it, else `unclassified` — the "
                            "absence value, which is retrieved by default and marked as undeclared")
    ingmd.add_argument("--out", required=True)
    ingmd.set_defaults(func=cmd_ingest_md)

    ver = sub.add_parser("verify")
    ver.add_argument("dir")
    ver.set_defaults(func=cmd_verify)

    rc = sub.add_parser("rechunk")
    rc.add_argument("dir")
    rc.add_argument("--target", type=int, default=0)
    rc.add_argument("--max-chars", type=int, default=0)
    rc.add_argument("--min-chars", type=int, default=0)
    rc.set_defaults(func=cmd_rechunk)

    idx = sub.add_parser("index")
    idx.add_argument("--out-root", default="out")
    idx.add_argument("--db", default="out/substrate.db")
    idx.add_argument("--rebuild", action="store_true", help="drop the cache and rebuild")
    idx.add_argument("--migrate", action="store_true",
                     help="allow a schema-version migration, which DROPS the index and rebuilds "
                          "it from markdown. Separate from --rebuild on purpose.")
    idx.set_defaults(func=cmd_index)

    comp = sub.add_parser("compose",
                          help="resolve a project vault's manifest, ingest + index the composed "
                               "scope (project + inherited), and assert the composition")
    comp.add_argument("project_vault", help="path to the project vault (holds .substrate.toml)")
    comp.add_argument("--index-root", default=None,
                      help="where per-note ingest dirs are written (disposable, kept off "
                           "cloud-sync). With --db, or neither: where the registry has the scope, "
                           f"else ~/.substrate/{scopes.INDEX_DIR}/<scope>")
    comp.add_argument("--db", default=None,
                      help=f"the index database (default: where the registry has the scope, else "
                           f"~/.substrate/{scopes.INDEX_DIR}/<scope>.db)")
    comp.add_argument("--default-location", action="store_true",
                      help="compose into the engine's own place even for a scope registered "
                           "elsewhere: rebuilt there, and the old index left where it was")
    # The name invites "start from scratch" and the flag does not do that — it removes the
    # INDEX-ROOT, never the database. That reading cost an hour on 2026-08-03: a moved note kept a
    # dangling `source_path`, `--clean` was run twice, it reported `unchanged 144` both times, and
    # the conclusion drawn was that the flag was broken. The flag was fine; reconcile's diff key did
    # not include `source_path`, so nothing asked the store to update the row. Convergence is
    # reconcile's job and always was — this only guarantees a full re-ingest to converge FROM.
    comp.add_argument("--clean", action="store_true",
                      help="remove the index-root (the ingest tree) first, so a deleted note leaves "
                           "no stale dir. Does NOT drop the database: rows are converged by "
                           "reconcile, which re-indexes on any change to chunks, class, spine, "
                           "provenance or source path. To truly start over, delete the --db file.")
    _add_lock_wait(comp)
    comp.add_argument("--registry", default=None,
                      help=f"scope registry to record into (default ${scopes.ENV_VAR}, else "
                           f"{scopes.DEFAULT_REGISTRY})")
    # The refresh pass's channel (`substrate.compose_report`): the engine's own, so not listed.
    comp.add_argument("--report", default=None, help=argparse.SUPPRESS)
    comp.set_defaults(func=cmd_compose)

    rgs = sub.add_parser("register",
                         help="record a project vault's scope without composing it; the engine's "
                              "next refresh pass composes it (for a client that only writes notes)")
    rgs.add_argument("project_vault", help="path to the project vault (holds .substrate.toml)")
    rgs.add_argument("--index-root", default=None,
                     help="where the engine's pass writes the per-note ingest dirs (with --db, or "
                          "neither: the engine's own place)")
    rgs.add_argument("--db", default=None,
                     help=f"the index the engine's pass composes into (default "
                          f"~/.substrate/{scopes.INDEX_DIR}/<scope>.db)")
    rgs.add_argument("--registry", default=None,
                     help=f"scope registry to record into (default ${scopes.ENV_VAR}, else "
                          f"{scopes.DEFAULT_REGISTRY})")
    rgs.set_defaults(func=cmd_register)

    qry = sub.add_parser("search", aliases=["query"],
                         help="search a composed scope, as the MCP `search` tool does; `query` is "
                              "the same command")
    qry.add_argument("--scope", default=None,
                     help="query a composed scope by its manifest name, resolved through the "
                          "registry `compose` writes (alternative to --db)")
    qry.add_argument("--registry", default=None,
                     help=f"scope registry to resolve --scope against (default ${scopes.ENV_VAR}, "
                          f"else {scopes.DEFAULT_REGISTRY})")
    qry.add_argument("--include-sources", action="store_true",
                     help="also retrieve source-class documents (conversations), which are "
                          "excluded by default because a passage from mid-transcript "
                          "misrepresents a document whose confidence varies within it")
    qry.add_argument("text")
    # No default: an explicit --db must be distinguishable from an absent one, or --scope could
    # not refuse the ambiguous "both given" case (_resolve_db applies the legacy default).
    qry.add_argument("--db", default=None)
    qry.add_argument("--k", type=int, default=5)
    qry.add_argument("--kind", choices=["passage", "outline"], default=None)
    qry.add_argument("--doc-class", default=None)
    qry.add_argument("--chars", type=int, default=200)
    qry.add_argument("--expand", action="store_true")
    qry.add_argument("--no-vector", action="store_true")
    qry.add_argument("--full-stack", action="store_true",
                     help="wire HyDE + reranker as well as the embedder — the measured stack the "
                          "MCP server runs. Default is the lean embedder-only lookup config")
    qry.add_argument("--cross-encoder", action="store_true",
                     help="rerank with the pointwise cross-encoder instead of the listwise chat "
                          "model (requires --full-stack). Much slower per query, and whether it "
                          "pays depends on the corpus — both runs are in EXPERIMENTS.md. When it "
                          "runs, expected_mrr is null: this arm was never measured at the 44 cases "
                          "that number comes from")
    qry.add_argument("--json", action="store_true",
                     help="emit the structured result envelope (the same one the MCP server "
                          "returns) instead of the human read-out")
    qry.add_argument("--outlines", type=int, default=None, metavar="N",
                     help=f"orientation records alongside the passages (Doc 2 §7); default 0 "
                          f"for the human read-out, {render.OUTLINE_RECORDS} under --json")
    # Default retrieval set is active+complete (Doc 2 §6). These broaden it explicitly.
    qry.add_argument("--include-archived", action="store_true",
                     help="add archived to the default active+complete set")
    qry.add_argument("--status", default=None,
                     help="explicit comma-separated status set, e.g. active,archived")
    qry.add_argument("--all-status", action="store_true",
                     help="no status filter — includes superseded (administrative scan)")
    qry.set_defaults(func=cmd_query)

    stt = sub.add_parser("status",
                         help="what a composed scope holds, whether its vectors are complete, "
                              "and whether the vault has changed since it was indexed")
    stt.add_argument("--scope", default=None,
                     help="the scope to inspect; omit to list every registered scope")
    stt.add_argument("--registry", default=None)
    stt.add_argument("--lexical-only", action="store_true",
                     help="do not wire an embedder (skips the vector-coverage check), mirroring "
                          "`substrate-mcp --lexical-only`")
    stt.add_argument("--json", action="store_true")
    stt.set_defaults(func=cmd_status)

    dg = sub.add_parser("digests",
                        help="which digests are behind the area they summarise. A VAULT check — "
                             "it needs no index, so it runs on a vault that was never composed")
    dg.add_argument("project_vault", nargs="?", default=None,
                    help="path to the project vault (holds .substrate.toml)")
    dg.add_argument("--scope", default=None,
                    help="name the vault through the registry instead of by path")
    dg.add_argument("--registry", default=None,
                    help=f"scope registry to resolve --scope against (default ${scopes.ENV_VAR}, "
                         f"else {scopes.DEFAULT_REGISTRY})")
    dg.add_argument("--json", action="store_true")
    dg.set_defaults(func=cmd_digests)

    bl = sub.add_parser("blobs", help="the store of originals behind derived notes")
    blsub = bl.add_subparsers(dest="blobs_cmd", required=True)
    bst = blsub.add_parser("status", help="what the store holds and what notes name")
    bst.add_argument("--registry", default=None)
    bst.add_argument("--json", action="store_true")
    bfg = blsub.add_parser("forget", help="delete one blob, its cached conversions and its "
                                          "conversion quarantine record, and tombstone it so "
                                          "ingest will not re-add it")
    bfg.add_argument("checksum")
    bfg.set_defaults(registry=None)
    bgc = blsub.add_parser("gc", help="plan-then-confirm removal of blobs no note names")
    bgc.add_argument("--unreferenced", action="store_true")
    bgc.add_argument("--confirm", default=None, metavar="TOKEN")
    bgc.add_argument("--registry", default=None)
    bgc.add_argument("--retire-vault", action="append", default=[], metavar="VAULT",
                     help="a vault an earlier sweep read that is gone for good")
    bad = blsub.add_parser("adopt", help="plan-then-confirm: store missing originals found at "
                                         "their source_path or under --search")
    bad.add_argument("--search", action="append", default=[], metavar="DIR")
    bad.add_argument("--confirm", default=None, metavar="TOKEN")
    bad.add_argument("--registry", default=None)
    bl.set_defaults(func=cmd_blobs)

    fmp = sub.add_parser("frontmatter", help="notes whose frontmatter is not YAML, or that YAML "
                                             "reads differently from the engine")
    fmsub = fmp.add_subparsers(dest="frontmatter_cmd", required=True)
    for name, text in (("check", "report them"),
                       ("fix", "rewrite them into YAML that reads as the engine reads them "
                               "(a dry run unless --write)")):
        p = fmsub.add_parser(name, help=text)
        p.add_argument("--scope", default=None, help="one registered scope (default: every one)")
        p.add_argument("--registry", default=None)
        if name == "fix":
            p.add_argument("--write", action="store_true", help="apply the rewrites")
            p.add_argument("--include-inherited", action="store_true",
                           help="also rewrite inherited vaults such as the core vault, which are "
                                "otherwise only checked")
    fmp.set_defaults(func=cmd_frontmatter)

    rr = sub.add_parser("refresh-record",
                        help="record what an unattended refresh pass did to a scope, so a search "
                             "response can say whether its index is still being maintained")
    rr.add_argument("--scope", action="append", required=True, default=[],
                    help="repeatable — one call can record the same outcome for every scope, "
                         "which is what a pass that skipped everything needs")
    # `choices` from the same table the reader interprets, so an outcome nothing can read cannot
    # be recorded in the first place.
    rr.add_argument("--outcome", required=True, choices=sorted(_refresh_outcomes()),
                    help="unchanged/refreshed leave the scope verified; compose_failed is the "
                         "freeze; embed_failed leaves it current but vectorless; skipped means "
                         "nothing was attempted")
    rr.add_argument("--registry", default=None,
                    help=f"the refresh record is written beside this registry (default "
                         f"${scopes.ENV_VAR}, else {scopes.DEFAULT_REGISTRY})")
    rr.add_argument("--quiet", action="store_true", help="print nothing on success")
    rr.set_defaults(func=cmd_refresh_record)

    ps = sub.add_parser("publish-snapshot",
                        help="write a scope's read-only agent snapshot (substrate.agent); "
                             "every refresh pass does this for the scopes in "
                             "agent-publish.toml")
    ps.add_argument("--scope", required=True)
    ps.add_argument("--dir", default=None,
                    help="the shared folder to publish into (default: the scope's `dir` in "
                         "agent-publish.toml beside the registry). Must already exist. Calls "
                         "are left out unless that entry sets include_sources = true and names "
                         "this folder.")
    ps.add_argument("--registry", default=None,
                    help=f"scope registry (default ${scopes.ENV_VAR}, else "
                         f"{scopes.DEFAULT_REGISTRY})")
    ps.set_defaults(func=cmd_publish_snapshot)

    ev = sub.add_parser("eval")
    ev.add_argument("--db", default="out/substrate.db")
    ev.add_argument("--gold", default="eval/gold.json")
    ev.add_argument("--baseline", default="eval/.baseline.json")
    ev.add_argument("--k", type=int, default=5)
    ev.add_argument("--update-baseline", action="store_true")
    ev.add_argument("--no-route", action="store_true", help="disable outline routing (A/B)")
    ev.add_argument("--no-vector", action="store_true", help="force lexical-only (A/B)")
    ev.add_argument("--embed-model", default="qwen3-embedding:0.6b")
    ev.add_argument("--embed-style", default="auto", choices=["auto","nomic","none","qwen3"])
    ev.add_argument("--no-hyde", action="store_true", help="disable query expansion (A/B)")
    # A NAMED model, never the stack's `auto`: a number measured against whatever auto picked on
    # this machine today cannot be reproduced. Imported rather than retyped — the literal this
    # replaced kept naming qwen2.5:7b after the model was gone.
    from substrate.retrieve.expand import DEFAULT_MODEL as HYDE_MODEL

    ev.add_argument("--hyde-model", default=HYDE_MODEL,
                    help="a model name; `auto` is refused, since its pick is not reproducible")
    ev.add_argument("--hyde-prompt", default="canonical", choices=["canonical", "distinctive"])
    ev.add_argument("--multi-query", type=int, default=0, metavar="N")
    ev.add_argument("--no-rerank", action="store_true")
    ev.add_argument("--rerank-model", default=None,
                    help="default depends on the arm: the listwise model, or the "
                         "cross-encoder under --cross-encoder")
    ev.add_argument("--rerank-pool", type=int, default=20)
    ev.add_argument("--cross-encoder", action="store_true",
                    help="pointwise Qwen3-Reranker instead of the listwise chat model")
    ev.add_argument("--no-gate", action="store_true",
                    help="rerank every query, including lexically-precise ones")
    ev.add_argument("--cache", default="out/vector-cache.db")
    ev.set_defaults(func=cmd_eval)

    emb = sub.add_parser("embed", help="compute the vectors vector search needs, for one index, "
                                       "with a local Ollama model")
    _add_lock_wait(emb)
    emb.add_argument("--registry", default=None,
                     help=f"the registry whose vaults lock to take (default ${scopes.ENV_VAR}, "
                          f"else {scopes.DEFAULT_REGISTRY}), and where --scope is resolved")
    emb.add_argument("--db", default=None, help="the index to vector (default out/substrate.db)")
    emb.add_argument("--scope", default=None,
                     help="a registered scope's index, wherever the registry has it; not with --db")
    emb.add_argument("--model", default="qwen3-embedding:0.6b")
    emb.add_argument("--embed-style", default="auto", choices=["auto","nomic","none","qwen3"])
    emb.add_argument("--host", default="http://127.0.0.1:11434")
    emb.add_argument("--cache", default=None,
                     help="durable content-addressed cache; survives index rebuilds "
                          "(default: stack.DEFAULT_CACHE, per-user)")
    emb.set_defaults(func=cmd_embed)


    rev = sub.add_parser("review")
    rev.add_argument("dir")
    rev.add_argument("--sample", type=int, default=15)
    rev.add_argument("--seed", type=int, default=7)
    rev.set_defaults(func=cmd_review)

    gr = sub.add_parser("grant", help="let an MCP client write notes through the shared engine "
                                      "(`serve --writes=granted`); again to rotate its token")
    gr.add_argument("client", help="the client's name, as it introduces itself (e.g. claude-code)")
    gr.add_argument("--scopes", default=None, metavar="NAME[,NAME…]",
                    help="only these scopes, or `*` for every one (default: the scopes the "
                         "client's grant has, or every scope for a new grant)")
    gr.add_argument("--json", action="store_true")
    gr.set_defaults(func=cmd_grant)
    rv = sub.add_parser("revoke", help="stop an MCP client writing, and forget that it asked")
    rv.add_argument("client")
    rv.set_defaults(func=cmd_revoke)
    gs = sub.add_parser("grants", help="the clients that may write, and the ones that asked")
    gs.add_argument("--json", action="store_true",
                    help="{granted: [...], requested: [...]}, for a host app")
    gs.set_defaults(func=cmd_grants)

    wr = sub.add_parser("writes", help="the engine's record of the notes it wrote for granted "
                                       "clients (`~/.substrate/writes.jsonl`)")
    wrsub = wr.add_subparsers(dest="writes_cmd", required=True)
    wch = wrsub.add_parser("check", help="damaged lines, writes a crash left unsettled, and notes "
                                         "whose written_by / amended_by the log contradicts")
    wch.add_argument("--scope", default=None, help="only this scope (default: every one)")
    wch.add_argument("--registry", default=None)
    wch.add_argument("--json", action="store_true")
    wch.set_defaults(func=cmd_writes_check)

    ver = sub.add_parser("version",
                         help="the index schema and wire this engine build speaks, as JSON")
    ver.set_defaults(func=cmd_version)

    rf = sub.add_parser("refresh",
                        help="compose and embed every registered scope now, recording each outcome; "
                             "the pass `substrate serve` runs on its timer")
    rf.add_argument("--scope", action="append", default=[], help="only this scope (repeatable)")
    rf.add_argument("--registry", default=None,
                    help=f"scope registry (default ${scopes.ENV_VAR}, else {scopes.DEFAULT_REGISTRY})")
    rf.set_defaults(func=cmd_refresh)

    sv = sub.add_parser("serve",
                        help="the shared engine on its Unix socket, refreshing every registered "
                             "scope on a timer; any other flag goes to substrate-mcp")
    sv.add_argument("--socket", default=None, metavar="PATH",
                    help="the socket to serve (default ~/.substrate/run/substrate.sock)")
    sv.add_argument("--every", type=float, default=None, metavar="SECONDS",
                    help=f"seconds between refresh passes (default: `every` in "
                         f"~/.substrate/serve.toml, else {refresh.DEFAULT_EVERY:.0f})")
    sv.add_argument("--no-refresh", action="store_true", help="serve without refreshing")
    sv.add_argument("--registry", default=None,
                    help=f"scope registry (default ${scopes.ENV_VAR}, else {scopes.DEFAULT_REGISTRY})")
    sv.set_defaults(func=cmd_serve)

    hp = sub.add_parser("help", help="what --help prints, for substrate or for one command")
    hp.add_argument("words", nargs="*", metavar="command",
                    help="a command, and a subcommand of it (`substrate help blobs gc`)")
    hp.set_defaults(func=lambda a: _help(ap, sub.choices, a.words))

    sub._choices_actions[:] = [c for c in sub._choices_actions if c.dest not in INTERNAL]

    # An unknown command is answered as an unknown manifest key is, with the near miss; argparse's
    # own message lists every command, the internal ones too.
    words = sys.argv[1:] if argv is None else list(argv)
    if words and not words[0].startswith("-") and words[0] not in sub.choices:
        return _not_a_command(words[0], sub.choices)

    # ONE PARSE. `serve` hands every flag it does not own to the server, so the rest is kept for
    # it; for any other command an unknown flag is the error it always was.
    args, rest = ap.parse_known_args(argv)
    if rest and args.cmd != "serve":
        ap.error(f"unrecognized arguments: {' '.join(rest)}")
    args.server_argv = rest
    with private.restricted():
        if not getattr(args, "vaults_lock", False):
            return args.func(args)
        # COMPOSE AND EMBED HOLD THE VAULTS LOCK, whoever runs them (`substrate.refresh`). Taken
        # here, around the command, so the commands themselves are untouched. Only TAKING it is
        # guarded below: an error the command raises is the command's, not the lock's.
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(refresh.vaults_lock(getattr(args, "registry", None),
                                                       wait=args.wait))
            except refresh.Declined as e:
                print(f"DECLINED ({args.cmd}): {e}. Nothing was written; run it again, or pass "
                      f"--wait SECONDS to wait longer.", file=sys.stderr)
                return refresh.EX_DECLINED
            except scopes.ScopeError as e:
                # The registry path names nothing: the refusal the command would make, made
                # before it runs, so nothing is written.
                print(f"FATAL (scope registry): {e}", file=sys.stderr)
                return 2
            except OSError as e:
                print(f"FATAL (vaults lock): {e}", file=sys.stderr)
                return 2
            return args.func(args)


def _seconds(text: str) -> float:
    """A wait of zero or more finite seconds, for argparse."""
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not zero or more seconds")
    return value


def _add_lock_wait(parser: argparse.ArgumentParser) -> None:
    parser.set_defaults(vaults_lock=True)
    parser.add_argument("--wait", type=_seconds, default=refresh.DEFAULT_WAIT, metavar="SECONDS",
                        help=f"how long to wait for another compose, embed or refresh to finish "
                             f"(default {refresh.DEFAULT_WAIT:.0f}); then exit "
                             f"{refresh.EX_DECLINED} having written nothing")
    parser.add_argument("--no-wait", dest="wait", action="store_const", const=0.0,
                        help="decline at once if another holds the lock")


def cmd_grant(args: argparse.Namespace) -> int:
    """Let an MCP client write notes through the shared engine, or rotate its token. The engine
    reads the store on every write, so this needs no restart (`substrate.grants`)."""
    from substrate import grants

    names = [s.strip() for s in args.scopes.split(",")] if args.scopes is not None else None
    try:
        grant, path = grants.issue(args.client, names)
    except (grants.GrantError, OSError) as e:
        print(f"substrate grant: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({"client": grant.client, "generation": grant.generation,
                          "scopes": list(grant.scopes), "token_path": str(path)}))
        return 0
    what = ("every scope" if grant.scopes == (grants.ALL_SCOPES,)
            else "scopes " + ", ".join(grant.scopes))
    print(f"  {grant.client}: may write to {what} (generation {grant.generation})")
    print(f"  token: {path}")
    if grant.generation > 1:
        print("  rotated: the old token, and every plan made with it, no longer writes")
    return 0


def cmd_revoke(args: argparse.Namespace) -> int:
    """Stop an MCP client writing. A running session is refused at its next write."""
    from substrate import grants

    try:
        had = grants.revoke(args.client)
    except (grants.GrantError, OSError) as e:
        print(f"substrate revoke: {e}", file=sys.stderr)
        return 2
    print(f"  {args.client}: " + ("revoked" if had else "had no grant; its request, if any, is "
                                                       "cleared"))
    return 0


def cmd_grants(args: argparse.Namespace) -> int:
    """Which MCP clients may write, and which asked and may not."""
    from substrate import grants

    try:
        listing = grants.listing()
    except (grants.GrantError, OSError) as e:
        print(f"substrate grants: {e}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(listing, indent=2))
        return 0
    print("can write:" if listing["granted"] else "can write: none")
    for g in listing["granted"]:
        print(f"  {g['client']}  {', '.join(g['scopes'])}  since {g['issued_at']}")
    if listing["requested"]:
        print("asked to write (allow with `substrate grant <client>`):")
        for r in listing["requested"]:
            print(f"  {r['client']}  {r['at']}")
    return 0


def cmd_writes_check(args: argparse.Namespace) -> int:
    """The write log against the vaults (`writelog.decide_unfinished`, whose `Check` holds the
    exit rule): every damaged line; each write a crash left without `done` or `void`, decided
    under the log's lock; the stamps the log contradicts, as the engine's reader reads the key,
    each note once however many scopes inherit it; and counts of the rest.

    Exit 1 only for `Check.needs_attention`: an unsettled write whose note the log cannot decide.
    Everything else is reported and exits 0. 2 when the log or the registry cannot be read."""
    from substrate.notes import MAX_NOTE_BYTES
    from substrate.store.index_store import IndexStore, SchemaMismatch

    try:
        entries = scopes.load(args.registry)
    except scopes.ScopeError as e:
        print(f"substrate writes check: {e}", file=sys.stderr)
        return 2
    if args.scope is not None and args.scope not in entries:
        print(f"substrate writes check: no scope {args.scope!r} is registered", file=sys.stderr)
        return 2
    try:
        check = writelog.decide_unfinished(args.scope)
    except writelog.WriteLogError as e:
        print(f"substrate writes check: {e}", file=sys.stderr)
        return 2

    notes_: dict[str, tuple[str, list[str]]] = {}
    for name in sorted(entries) if args.scope is None else [args.scope]:
        db = entries[name].db
        if not db.exists():
            check.skipped_scopes.append(name)
            continue
        try:
            with IndexStore(str(db), migrate=False) as store:
                rows = store.db.execute("SELECT source_path FROM documents").fetchall()
        except (SchemaMismatch, OSError, sqlite3.Error) as e:
            check.unreadable_scopes.append(f"{name}: {e}")
            continue
        for (source,) in rows:
            notes_.setdefault(writelog.note_key(source), (source, []))[1].append(name)
    for source, names in (notes_[k] for k in sorted(notes_)):
        now = writelog.note_sha256(source, MAX_NOTE_BYTES)
        stamp = writelog.stamp_of(source, now)
        if stamp is None or stamp is writelog.UNREAD:
            continue
        prov = writelog.provenance(check.log, source, now, stamp)
        if prov["stamp"] == "contradicted":
            check.contradicted.append({"scopes": names, "path": source, "stamped_by": stamp,
                                       "last_write_client": prov["client"]})
        elif prov["stamp"] == "unchecked":
            check.unchecked_stamps += 1

    log = check.log
    if args.json:
        # ASCII only: a note's name or stamp may hold a bidi or C1 control a terminal would act on.
        print(json.dumps({
            "log": str(writelog.path()),
            "writes": len(log.writes),
            "needs_attention": [{"seq": w.seq, "path": w.key} for w in check.needs_attention],
            "damage": log.damage + (["the last line is unterminated"] if log.torn else []),
            "settled": [{"seq": w.seq, "path": w.key} for w in check.settled],
            "did_not_land": [{"seq": w.seq, "path": w.key} for w in check.did_not_land],
            "refused": check.refused,
            "contradicted": check.contradicted,
            "stamps_without_an_engine_write": check.unchecked_stamps,
            "skipped_scopes": check.skipped_scopes,
            "unreadable_scopes": check.unreadable_scopes,
        }, indent=2, ensure_ascii=True))
    else:
        from substrate.markdown.reader import _shown

        def shown(text: object) -> str:
            return _shown(str(text), 300)

        print(f"  log: {shown(writelog.path())}  ·  {len(log.writes)} writes")
        for w in check.needs_attention:
            print(f"  NEEDS ATTENTION  seq {w.seq}: {shown(w.key)} holds neither the bytes it had "
                  f"before this write nor the bytes the write named; look at the note")
        for d in log.damage:
            print(f"  damaged  {shown(d)}")
        if log.torn:
            print("  damaged  the last line is unterminated (a crash mid-append), and is not read")
        for w in check.settled:
            print(f"  settled  seq {w.seq}: {shown(w.key)} landed; its `done` was appended")
        for w in check.did_not_land:
            print(f"  did not land  seq {w.seq}: {shown(w.key)}; its `void` was appended")
        for c in check.contradicted:
            print(f"  contradicted  {shown(c['path'])} ({', '.join(c['scopes'])}): says "
                  f"{shown(c['stamped_by'])}, and its last engine write was for "
                  f"{shown(c['last_write_client'])}")
        counts = [(check.refused, "writes refused before anything was written"),
                  (check.unchecked_stamps, "stamped notes with no engine write to compare "
                                           "(written before the log, or by hand)")]
        for n, what in counts:
            if n:
                print(f"  {n} {what}")
        for name in check.skipped_scopes:
            print(f"  skipped  scope {name}: not composed yet, so there is nothing to check")
        for line in check.unreadable_scopes:
            print(f"  skipped  scope {shown(line)}: its index cannot be read")
    return 1 if check.needs_attention else 0


def cmd_version(args: argparse.Namespace) -> int:
    """What this build reads and writes: the index schema (`schema.SCHEMA_VERSION`), the socket
    wire (`wire.VERSION`), and the registry it resolves, absolute (null when it cannot resolve
    one). A host deciding whether to use an engine it did not start compares the registry with
    that engine's, because its own CLI records the scopes that engine indexes."""
    from substrate import wire
    from substrate.store import schema

    try:
        registry: str | None = str(scopes.registry_path().resolve())
    except scopes.ScopeError:
        registry = None
    print(json.dumps({"schema": schema.SCHEMA_VERSION, "wire": wire.VERSION,
                      "registry": registry}))
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    """Write a minimal `.substrate.toml` into an existing folder of notes (`substrate.manifest_init`
    decides and writes). Every refusal is exit 2 on stderr, having written nothing; the next command
    to run goes to stdout."""
    from substrate import manifest_init as mi

    def refuse(why: str) -> int:
        # Escaped whole: a path in it may be a folder name the vault's contents chose.
        print(f"FATAL (init): {_printable(why)}", file=sys.stderr)
        return 2

    if not args.vault.strip():
        return refuse("the vault is empty, which names no folder.")
    given = Path(os.path.expanduser(args.vault))
    if str(given).startswith("~"):
        return refuse(f"{args.vault!r} names a home directory that does not exist.")
    try:
        entries = scopes.load(args.registry)
    except scopes.ScopeError as e:
        return refuse(f"{e}. compose would refuse it too, so nothing was written.")
    try:
        plan = mi.plan(given, args.name, entries)
        path = mi.create(plan)
    except mi.InitError as e:
        return refuse(str(e))

    folder = _shell(str(plan.vault))
    print(f"wrote {_shell(str(path))}: scope {plan.name!r}, {plan.source}")
    _say_foreign_values(plan.vault, path)
    if plan.notes == 0:
        print(f"nothing to index yet: {folder} holds no .md note, and compose refuses a vault "
              f"with none. Add a note, then run:")
        print(f"  substrate compose {folder}")
    else:
        print(f"found {plan.notes} note{'s' if plan.notes != 1 else ''}. Next, index them; compose "
              f"also registers the scope, which search needs:")
        print(f"  substrate compose {folder}")
        print(f"  substrate search --scope {_shell(plan.name)} \"your question\"")
    return 0


def _say_foreign_values(vault: Path, manifest: Path) -> None:
    """After `init` writes the manifest: which spine fields the vault's notes give values of their
    own (`vault.foreign_values`), which compose would quarantine, and the `[engine_keys]` lines
    that would have the engine read those fields from other properties. Said, never written:
    `init` writes `name` alone, and whether `status: done` is the vault's own value or a slip is
    the owner's to say. Field names, counts and the manifest's path only, never a value from a
    note. A vault the check cannot read is said so; compose says why."""
    from substrate import engine_keys
    from substrate import vault as _vault

    try:
        found = _vault.foreign_values(vault)
    except _vault.VaultError as e:
        print(f"could not check the notes' spine values: {_printable(str(e))}")
        return
    if not found:
        return
    print("values of the vault's own under the engine's spine keys, which compose quarantines "
          "(and past the quarantine ceiling, refuses the scope for): "
          + ", ".join(f"`{f}` in {n} note{'s' if n != 1 else ''}" for f, n in found.items()))
    print(f"if the vault uses those properties for its own values, have the engine read the "
          f"fields from other properties: add to {_shell(str(manifest))}")
    for line in engine_keys.example_lines(found):
        print(f"  {line}")
    print(f"  ({engine_keys.DOCS})")


def _printable(text: str) -> str:
    """`text` with every character that does not print written as its escape, so nothing in it
    acts on the terminal."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


class _Version(argparse.Action):
    """`--version`: the engine's version, one line. Read when asked, so no other command pays."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS,
                 help=None):
        super().__init__(option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        try:
            version = package_version()
        except (OSError, KeyError, TypeError, ValueError) as e:
            parser.exit(2, f"substrate: the version is unknown: {e}\n")
        print(f"substrate {version}")
        parser.exit(0)


def package_version() -> str:
    """`[project] version` from the `pyproject.toml` beside the package: the file a release sets
    (RELEASING.md), and present in a clone, a deployed pin and the bundle alike."""
    import tomllib

    path = Path(__file__).resolve().parent.parent / "pyproject.toml"
    with path.open("rb") as fh:
        version = tomllib.load(fh)["project"]["version"]
    if not isinstance(version, str) or not version.isprintable():
        raise ValueError(f"{path} has no plain [project] version")
    return version


# Commands left out of `substrate --help`: the fixture and eval tooling behind `./run.sh` and the
# ingest tests, and the refresh pass's own channel. Each still runs, and `substrate help <command>`
# shows it. A test holds every other command to being listed with a description.
INTERNAL = ("eval", "index", "ingest-md", "rechunk", "refresh-record", "review", "verify")

_DESCRIPTION = """\
substrate indexes folders of Markdown notes (vaults) on this machine and answers searches over
them, here or through its MCP server.

A new vault needs three commands, in order:
  substrate init <vault>                      write its .substrate.toml
  substrate compose <vault>                   index it, and register its scope
  substrate search --scope <name> "question"  search it"""


def _not_a_command(word: str, names) -> int:
    from substrate import vault as _vault

    near = _vault._nearest_key(word, names)
    guess = f" (did you mean {near!r}?)" if near else ""
    print(f"substrate: {_vault._shown(word)} is not a command{guess}. `substrate help` lists "
          f"them.", file=sys.stderr)
    return 2


def _help(ap: argparse.ArgumentParser, commands: dict, words: list[str]) -> int:
    """`substrate help [command …]`: what `--help` prints, for the whole CLI or one command."""
    if not words:
        ap.print_help()
        return 0
    if words[0] not in commands:
        return _not_a_command(words[0], commands)
    try:
        ap.parse_args([*words, "--help"])
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 0 if e.code is None else 2
    return 0


def cmd_refresh(args: argparse.Namespace) -> int:
    """One refresh pass, now: compose and embed each registered scope and record what happened.
    The same pass `substrate serve` runs on its timer."""
    try:
        results = refresh.run_pass(args.registry, args.scope or None)
    except scopes.ScopeError as e:
        # Before anything ran: an unreadable registry, or a --scope it does not hold.
        print(f"FATAL (scope registry): {e}", file=sys.stderr)
        return 2
    if not results:
        print("nothing to refresh: no scope is registered", file=sys.stderr)
        return 0
    # Every outcome is a recorded verdict, compose_failed included, so this exits 0 for them. It
    # exits 2 only when a verdict could NOT be recorded, which is the one thing the reader of the
    # state cannot otherwise see.
    unrecorded = [r for r in results if r.outcome is not None and not r.recorded]
    return 2 if unrecorded else 0


def cmd_serve(args: argparse.Namespace) -> int:
    """The shared engine on its Unix socket, refreshing every registered scope on a timer: the
    engine running on its own, with no host app. Every other flag goes to the server unchanged.

    The models and the period come from `~/.substrate/serve.toml` where a flag does not set them
    (`serve_config`): read once, here, and refused before anything binds when it cannot be used."""
    from substrate import local_socket, serve_config
    from substrate.mcp import server

    try:
        config = serve_config.load()
    except serve_config.ServeConfigError as e:
        print(f"substrate serve: {e}. Nothing was started.", file=sys.stderr)
        return 2
    if config:
        # Said at start, so the operator can see which models a running engine took from the file.
        print(f"substrate serve: {serve_config.path()} sets "
              + ", ".join(f"{k}={v!r}" for k, v in config.items())
              + "; a flag given to serve overrides it", file=sys.stderr)
    # The file's flags first: the server keeps the last of a repeated flag, so the command line wins.
    argv = ["--socket", args.socket or local_socket.DEFAULT_SOCKET,
            *serve_config.server_flags(config), *args.server_argv]
    if args.registry:
        argv = ["--registry", args.registry, *argv]
    every = (None if args.no_refresh
             else args.every if args.every is not None
             else config.get("every", refresh.DEFAULT_EVERY))
    if every is not None and not (math.isfinite(every) and every > 0):
        print("substrate serve: --every must be a positive number of seconds", file=sys.stderr)
        return 2
    return server.main(argv, refresh_every=every)


if __name__ == "__main__":
    raise SystemExit(main())
