# Security

substrate indexes documents and notes and serves search over them. A vulnerability in it is
taken seriously and answered.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting: **[open a draft advisory](https://github.com/Ronan-Wood/substrate/security/advisories/new)**.
It is private to you and the maintainer until a fix ships. If you cannot use it, write to
scripta.app@outlook.com.

Please do not open a public issue for a vulnerability. Public issues are the right place for bugs,
crashes and everything else.

This is a one-person project. Expect a first reply within a week, and a fix timed to severity rather
than to a policy. You will be credited in the advisory unless you ask not to be.

## What is in scope

- Ingestion: the PDF, image, archive, HTML and Markdown readers, and the documents they are given.
- Composition and the index: the scope registry, vault manifests, and the files the engine writes.
- Retrieval, the CLI, and the MCP server over stdio, the Unix socket and loopback HTTP (`--http`),
  including what a client can read or change, and the HTTP transport's Host, Origin and
  content-type guards.
- The model transport: the loopback-only guard on every model request.
- The release tooling under `tools/`, including the bundle build and the interpreter pin.

Out of scope: vulnerabilities in third-party dependencies with no substrate-specific exposure, which
belong upstream; and findings that require an attacker who already has code execution as your user.

## The conversion worker

Docling converts documents in a separate worker process, never in the engine's own. The boundary
protects the engine from a converter that hangs, crashes, floods its output or answers garbage: the
engine kills the worker's process group, retries once, then quarantines the file. It is not a
sandbox. The worker runs as you, with your files in reach, so a document that gets code to run
inside docling runs it with your privileges. That belongs upstream with docling; what
substrate does with the worker's answers is in scope here.

An ingest reads a PDF or a converted document once, into a private copy (0400 in a 0700 folder),
and the readers, the worker, the coverage probes and the blob store all take that copy. So the
checksum a note records, its text and the original stored under that checksum are of the same
bytes, whatever happens to the file meanwhile. A FIFO or a device in the file's place is refused
without being read. The copy lives in a folder of the engine's own in the system temporary folder,
`substrate-<uid>`, which must be a folder of this user's, closed to others, not a link; the engine
refuses to use one that is not. The copy is removed when the ingest ends, by a SIGTERM or SIGHUP
too. One left by an ingest killed outright stays until the next ingest's sweep, which removes only
a folder that proves it is a copy an ingest left and touches nothing else. Once the path is
resolved, no link in it is followed on macOS, and on Linux the opened file must be the one at that
path where `/proc` says so. A file whose size or modification time moves while it is copied is
refused. The worker converts the copy, which holds the source alone, so nothing beside a source is
read, with one exception: for a LaTeX source, the files its body includes are read into the copy
too, each read once by the code that copies the source (non-blocking, regular only, hashed as
copied), and only a file under the source's own folder, with no hidden component as written or
as a link resolves it, no `..`, no link that leaves the folder, at most 200 files with the source
and 64 MiB in all, each file's size taken as it is opened.
Such a source is then refused, as storing it is not built yet, and the copy is removed with the
rest. Figures are not read.

A LaTeX source whose body includes another file is refused rather than converted with the include
missing, for every include docling's parser finds, in the worker, as `\input`, `\include` or a
command on the engine's refused list (`LATEX_REFUSED_COMMANDS` in
[`substrate/extract/convert.py`](substrate/extract/convert.py): `\subfile`, `\import` and the like).
A command it warns on instead (`\bibliography`, `\lstinputlisting`, `\verbatiminput`, `\includepdf`
and the rest of `LATEX_WARNED_COMMANDS`) is converted without what it would read, named in a warning
and recorded under `latex_not_read` in `run.json`. That parser does not run TeX: an include it
cannot see, such as one built with `\csname`, is converted with its text missing, as the `csname`
case in [`tests/test_latex_includes.py`](tests/test_latex_includes.py) pins. These are limits on
what the refusal covers, not on what is read, which is the copy alone either way.

A converted file's markdown is kept in the blob store's conversion cache, under the store's private
modes and its refusal of a synced folder, and `blobs forget` removes it with the original. An entry
is read only as a private regular file of yours in the exact shape, reached through no link, and
every gate runs on it again. It is keyed by the checksum of the ingest's private copy, which is
what the worker converts. LaTeX is not cached.

Unlike a blob, an entry is not checked against its content: its key can be computed by anyone, and
nothing proves its text came from its file. The coverage gate catches text an entry lost against
the source, not text added to it, and wherever no probe measures the file only the non-empty gate
runs: always for AsciiDoc, email and EPUB, and for the other formats when their probe fails or
reads no words. So anything running as you can plant text in an entry, and it is then served for
that file's checksum to every vault that shares the store, until the file is forgotten or
reconverted (`ingest --reconvert`) with a conversion that passes its gates. An entry outlives its
original when the original is removed by `blobs gc` or was never stored; `blobs status` lists
those, and only `blobs forget` removes them.

## Supported versions

The latest release. Fixes go into the next release rather than to older versions.
