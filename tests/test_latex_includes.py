"""What a LaTeX source reads beside itself: reported by docling's own parser in the worker
(`worker._latex_walk` and the include branch it watches) and decided by the engine
(`convert.latex_verdict`). A source whose body includes another file, or uses a command that reads
one and that docling does not follow, is refused; a bibliography, a listing or an include in the
preamble is named and the source converted.

The frame, verdict and CLI tests use scripted workers and need no docling. The rest run docling's
reader, where docling is installed and opted in (SUBSTRATE_DOCLING_TESTS=1).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_convert_worker as _worker_tests  # noqa: E402
from test_convert_worker import ROOT, _fake, _no_spawn, _worker  # noqa: E402

from substrate import cli  # noqa: E402
from substrate.extract import convert, convert_frames as frames, latex_set, snapshot  # noqa: E402
from substrate.extract import worker, worker_client  # noqa: E402
from substrate.extract.base import sha256_file  # noqa: E402

fast = _worker_tests.fast
DOCLING = os.environ.get("SUBSTRATE_DOCLING_TESTS") == "1"
NEEDS_DOCLING = pytest.mark.skipif(not DOCLING,
                                   reason="runs docling's reader: needs SUBSTRATE_DOCLING_TESTS=1")


def _note(**over) -> dict:
    return {"kind": "include", "macro": "input", "command": "\\input{chapter}", "line": 3,
            "name": "chapter", "read": False, "file": None, "target": "chapter.tex", "why": None,
            **over}


@pytest.fixture
def alone(tmp_path):
    """The set of a source that has read nothing beside itself."""
    src = tmp_path / "alone" / "paper.tex"
    src.parent.mkdir()
    src.write_text("Words.")
    with snapshot.snapshot(src) as snap:
        yield latex_set.LatexSet(snap)


def _latex(folder: Path, body: str, files: dict[str, str] | None = None, preamble: str = "") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, text in (files or {}).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    src = folder / "paper.tex"
    src.write_text(f"\\documentclass{{article}}\n{preamble}\n\\begin{{document}}\nHarbour words.\n"
                   f"{body}\n\\end{{document}}\n")
    return src


def _ingest(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(argv)
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------- the frames

def test_notes_travel_after_the_markdown_of_a_converted_reply() -> None:
    notes = [_note(), _note(kind="command", macro="subfile", command="\\subfile{a}", line=None,
                            name=None, read=False)]
    data = frames.encode_converted(4, "harbour é", pages=None, status="SUCCESS", seconds=0.5,
                                   notes=notes)
    header, rest = data.split(b"\n", 1)
    head = frames.decode(header)
    assert frames.text(rest[:head["bytes"]]) == "harbour é"
    assert head["notes"] == 2 and head["notes_bytes"] == len(rest) - head["bytes"]
    assert frames.decode_notes(2, rest[head["bytes"]:]) == notes


@pytest.mark.parametrize(("note", "why"), [
    (_note(kind="figure"), "out of bounds"),
    (_note(read=1), "out of bounds"),
    (_note(line=0), "out of bounds"),
    (_note(name="x" * (frames.MAX_SHORT + 1)), "out of bounds"),
    (_note(command="x" * (frames.MAX_SHORT + 1)), "out of bounds"),
    ({k: v for k, v in _note().items() if k != "read"}, "missing \\['read'\\]"),
    ({**_note(), "path": "/x"}, "1 unknown key"),
])
def test_a_note_that_cannot_be_trusted_is_refused_both_ways(note, why) -> None:
    with pytest.raises(frames.FrameError, match=why):
        frames.encode_converted(1, "x", pages=None, status="S", seconds=0, notes=[note])
    line = (json.dumps(note) + "\n").encode()
    with pytest.raises(frames.FrameError, match=why):
        frames.decode_notes(1, line)


def test_a_note_far_down_a_source_still_travels() -> None:
    """A 64 MiB source can hold an include past line ten million."""
    note = _note(line=frames.MAX_MARKDOWN)
    data = frames.encode_converted(1, "x", pages=None, status="S", seconds=0, notes=[note])
    assert frames.decode_notes(1, data.split(b"\n", 1)[1][1:]) == [note]


def test_notes_the_header_does_not_account_for_are_refused() -> None:
    line = (json.dumps(_note()) + "\n").encode()
    with pytest.raises(frames.FrameError, match="does not end"):
        frames.decode_notes(2, line)
    with pytest.raises(frames.FrameError, match="bytes after the 1 notes"):
        frames.decode_notes(1, line + line)
    with pytest.raises(frames.FrameError, match="notes, over the"):
        frames.encode_converted(1, "x", pages=None, status="S", seconds=0,
                                notes=[_note()] * (frames.MAX_NOTES + 1))


def test_a_worker_whose_notes_disagree_with_its_header_is_a_protocol_fault(monkeypatch,
                                                                         fast) -> None:
    _fake(monkeypatch, "hello(); r = request(); data = b'ab'; "
                       "send({'v': 2, 'type': 'converted', 'id': r['id'], 'bytes': 2, 'pages': 1, "
                       "'status': 'S', 'seconds': 0, 'notes': 2, 'notes_bytes': 2}); "
                       "raw(data + b'{}'); bye()")
    with pytest.raises(worker_client.WorkerFault, match="could not trust") as e, _worker() as w:
        w.start()
        w.request({"type": "convert", "format": "latex", "path": "/x"}, 2, ("converted",))
    assert e.value.kind == "protocol"


# ---------------------------------------------------------------- the engine's verdict

def test_an_include_in_the_body_is_refused_naming_its_line_command_and_why(alone) -> None:
    with pytest.raises(convert.ConversionRefused) as e:
        convert.latex_verdict([_note(read=False)], "paper.tex", alone)
    assert str(e.value) == (
        "latex: paper.tex reads another file: line 3, \\input{chapter} (chapter.tex is not "
        "there). A LaTeX source of several files is not supported yet. Flatten it into one "
        "file (latexpand does this) and ingest that.")


def test_an_include_docling_reads_as_another_name_is_refused_as_such(alone) -> None:
    """`\\input body` reads `b`: refused for that, even though docling read a file."""
    note = _note(command="\\input body", name="b", read=True, target="b.tex",
                 why="written-differently")
    with pytest.raises(convert.ConversionRefused,
                       match=r"line 3, \\input body \(docling reads it as b, not as it is "
                             r"written\)"):
        convert.latex_verdict([note], "paper.tex", alone)


@pytest.mark.parametrize("name", [None, ""])
def test_an_include_docling_does_not_handle_is_refused_as_one_it_does_not_read(name,
                                                                               alone) -> None:
    """Not handled at all, or handled with no name to read (`\\input` with nothing after it)."""
    with pytest.raises(convert.ConversionRefused,
                       match=r"line 7, \\textbf\{\\input\{t\}\} \(docling does not read an include "
                             r"there\)"):
        convert.latex_verdict([_note(command="\\textbf{\\input{t}}", line=7, name=name)], "p.tex",
                              alone)


def test_an_include_in_an_included_file_is_placed_in_that_file(alone) -> None:
    with pytest.raises(convert.ConversionRefused, match=r"t2\.tex line 4, \\input\{sub/t3\}"):
        convert.latex_verdict([_note(command="\\input{sub/t3}", line=4, name="sub/t3",
                                     file="t2.tex")], "p.tex", alone)
    with pytest.raises(convert.ConversionRefused, match=r"a line docling made, \\input\{t\}"):
        convert.latex_verdict([_note(command="\\input{t}", line=None)], "p.tex", alone)


@pytest.mark.parametrize("macro", sorted(convert.LATEX_REFUSED_COMMANDS) + ["includeall"])
def test_a_command_whose_text_docling_drops_is_refused(macro, alone) -> None:
    """The refuse list, and a command the engine does not know, which it refuses: the worker and
    the engine come from one tree."""
    note = _note(kind="command", macro=macro, command=f"\\{macro}{{a}}", name=None)
    with pytest.raises(convert.ConversionRefused,
                       match=rf"docling does not read \\{macro}, so that text would be missing"):
        convert.latex_verdict([note], "paper.tex", alone)


@pytest.mark.parametrize("macro", sorted(convert.LATEX_WARNED_COMMANDS))
def test_a_command_on_the_warn_list_is_named_and_the_source_converted(macro,
                                                                       alone) -> None:
    note = _note(kind="command", macro=macro, command=f"\\{macro}{{refs}}", name=None, line=9)
    assert convert.latex_verdict([note], "paper.tex", alone) == [
        f"WARNING (latex): paper.tex line 9, \\{macro}{{refs}}: not read; docling does not read "
        f"\\{macro}."]


def test_an_include_in_the_preamble_is_named_and_the_source_converted(alone) -> None:
    note = _note(kind="preamble", line=2, name=None)
    assert convert.latex_verdict([note], "paper.tex", alone) == [
        "WARNING (latex): paper.tex line 2, \\input{chapter}: an include at the top of the "
        "preamble is not read; docling reads only the body."]


def test_a_refusal_names_five_and_counts_the_rest(alone) -> None:
    notes = [_note(line=n, command=f"\\input{{c{n}}}") for n in range(1, 9)]
    with pytest.raises(convert.ConversionRefused) as e:
        convert.latex_verdict(notes, "paper.tex", alone)
    assert "line 5, \\input{c5}" in str(e.value) and "line 6" not in str(e.value)
    assert "; and 3 more. A LaTeX source" in str(e.value)


def test_the_verdict_shows_a_source_s_words_only_as_printable_text(alone) -> None:
    note = _note(command="\\input{a\x1b[2Jb}", name="a\x1b[2Jb\u202e")
    with pytest.raises(convert.ConversionRefused) as e:
        convert.latex_verdict([note], "pa\x07per.tex", alone)
    assert "\x1b" not in str(e.value) and "\x07" not in str(e.value)
    assert "\u202e" not in str(e.value)


def test_a_source_with_nothing_to_report_has_no_verdict(alone) -> None:
    assert convert.latex_verdict([], "paper.tex", alone) == []


# ---------------------------------------------------------------- through the CLI

def test_an_ingest_of_a_source_that_includes_is_refused_and_writes_nothing(monkeypatch, fast,
                                                                          tmp_path) -> None:
    src = _latex(tmp_path / "p", "\\input{chapter}")
    note = _note(line=5)
    _fake(monkeypatch, f"hello(); r = request(); converted(r, 'Harbour words.', [{note!r}]); bye()")
    out = tmp_path / "out"
    rc, _, err = _ingest(["ingest", str(src), "--out", str(out)])
    assert rc == 3, err
    assert "FATAL (conversion): latex: paper.tex reads another file: line 5, \\input{chapter}" in err
    assert not out.exists()


def test_an_ingest_of_a_source_with_a_warned_command_converts_and_says_so(monkeypatch, fast,
                                                                         tmp_path) -> None:
    src = _latex(tmp_path / "p", "\\bibliography{refs}")
    note = _note(kind="command", macro="bibliography", command="\\bibliography{refs}", line=5,
                 name=None)
    _fake(monkeypatch, f"hello(); r = request(); converted(r, 'Harbour words.', [{note!r}]); bye()")
    out = tmp_path / "out"
    rc, said, err = _ingest(["ingest", str(src), "--out", str(out)])
    assert rc == 0, err
    assert ("WARNING (latex): paper.tex line 5, \\bibliography{refs}: not read; docling does not "
            "read \\bibliography.") in said
    assert json.loads((out / "run.json").read_text())["source_sha256"] == sha256_file(src)


def test_a_root_that_only_includes_is_refused_naming_its_includes(monkeypatch, fast,
                                                                  tmp_path) -> None:
    """The common multi-file source: in the private copy it converts to no words, and the refusal
    it is owed names its includes and says to flatten it, not that the output was empty."""
    src = _latex(tmp_path / "p", "\\input{intro}\n\\input{method}")
    notes = [_note(command="\\input{intro}", line=5, name="intro", target="intro.tex"),
             _note(command="\\input{method}", line=6, name="method", target="method.tex")]
    _fake(monkeypatch, f"hello(); r = request(); converted(r, '', {notes!r}); bye()")
    rc, _, err = _ingest(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3, err
    assert ("latex: paper.tex reads another file: line 5, \\input{intro} (intro.tex is not "
            "there); line 6, \\input{method} (method.tex is not there)") in err, err
    assert "Flatten it into one file" in err and "no word in them" not in err, err


def test_what_a_conversion_leaves_out_is_recorded_in_run_json(monkeypatch, fast,
                                                             tmp_path) -> None:
    """The warning is said once; the record keeps it, as `raw_coverage_missing` keeps lost words."""
    src = _latex(tmp_path / "p", "\\bibliography{refs}", preamble="\\input{macros}")
    notes = [_note(kind="preamble", command="\\input{macros}", line=2, name=None),
             _note(kind="command", macro="bibliography", command="\\bibliography{refs}", line=5,
                   name=None)]
    _fake(monkeypatch, f"hello(); r = request(); converted(r, 'Harbour words.', {notes!r}); bye()")
    out = tmp_path / "out"
    rc, _, err = _ingest(["ingest", str(src), "--out", str(out)])
    assert rc == 0, err
    assert json.loads((out / "run.json").read_text())["extract"]["latex_not_read"] == [
        {"line": 2, "command": "\\input{macros}", "macro": "input"},
        {"line": 5, "command": "\\bibliography{refs}", "macro": "bibliography"}]
    plain = _latex(tmp_path / "q", "Words.")
    _fake(monkeypatch, "hello(); r = request(); converted(r, 'Harbour words.', []); bye()")
    rc, _, err = _ingest(["ingest", str(plain), "--out", str(tmp_path / "out2")])
    assert rc == 0, err
    assert json.loads((tmp_path / "out2" / "run.json").read_text())["extract"][
        "latex_not_read"] == []


def test_a_warning_is_said_only_for_a_conversion_the_gates_pass(monkeypatch, fast,
                                                               tmp_path) -> None:
    src = _latex(tmp_path / "p", "\\bibliography{refs}")
    note = _note(kind="command", macro="bibliography", command="\\bibliography{refs}", line=5,
                 name=None)
    _fake(monkeypatch, f"hello(); r = request(); converted(r, '', [{note!r}]); bye()")
    rc, said, err = _ingest(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and "no word in them" in err, err
    assert "WARNING (latex)" not in said, said


def test_a_worker_that_cannot_report_includes_is_a_refusal(monkeypatch, fast, tmp_path) -> None:
    src = _latex(tmp_path / "p", "\\input{chapter}")
    _fake(monkeypatch, "hello(); r = request(); send({'v': 2, 'type': 'refused', 'id': r['id'], "
                       "'reason': 'this docling cannot report includes (x)'}); bye()")
    rc, _, err = _ingest(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and "this docling cannot report includes (x)" in err, err


def test_a_latex_source_over_the_bound_is_refused_before_any_worker(monkeypatch, fast,
                                                                   tmp_path) -> None:
    src = _latex(tmp_path / "p", "Words.")
    size = src.stat().st_size
    monkeypatch.setattr(convert, "LATEX_MAX_BYTES", size - 1)
    _no_spawn(monkeypatch)
    rc, _, err = _ingest(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and f"is {size:,} bytes, over the {size - 1:,} bytes" in err, err


def test_more_notes_than_a_reply_holds_once_merged_are_a_refusal(monkeypatch) -> None:
    """The walk and the watcher are each bounded; what docling handled that the walk did not see
    is added to the walk's notes, and that sum is bounded too, with the refusal that says so."""
    monkeypatch.setattr(frames, "MAX_NOTES", 2)
    watch = worker._Watch(Path("."))
    watch.seen = [{"macro": "input", "command": "\\input{other}", "name": "other", "read": True,
                   "file": None, "plain": True, "why": None}]
    reply = {"v": 2, "id": 1}
    answer, notes = worker._latex_finish(reply, [_note(), _note(command="\\input{b}")], watch)
    assert answer == {**reply, "type": "refused", "reason": (
        "it holds more includes and commands that read a file than the 2 this engine reports")}
    assert notes == []


def test_docling_s_reading_is_matched_to_the_body_before_the_preamble() -> None:
    """One include written the same in the preamble and the body: docling handles the body's, so
    the refusal places that one on its line, and the preamble's is still only named."""
    walked = [_note(kind="preamble", command="\\input{t1}", line=2, name=None, target=None),
              _note(command="\\input{t1}", line=9, name=None, target=None)]
    seen = [{"macro": "input", "command": "\\input{t1}", "name": "t1", "read": True, "file": None,
             "plain": True, "why": None}]
    assert worker._latex_notes(walked, seen) == [
        _note(kind="preamble", command="\\input{t1}", line=2, name=None, target=None),
        _note(command="\\input{t1}", line=9, name="t1", read=True, target="t1.tex")]


def test_a_latex_conversion_s_deadline_holds_the_walk_too(monkeypatch, tmp_path) -> None:
    """The walk and docling's parse each have their own time, so the worker is given both, in
    each of a LaTeX source's rounds. And a LaTeX source is converted only from its snapshot."""
    monkeypatch.setattr(convert, "installed_extras", lambda: frozenset({"convert"}))
    monkeypatch.setattr(worker_client, "convert_deadline", lambda size: 7)
    given = {}
    monkeypatch.setattr(convert, "through_worker",
                        lambda *a, **kw: given.setdefault("budget", kw["budget"]))
    rounds = (7 + 2 * convert.LATEX_WALK_SECONDS) * latex_set.MAX_ROUNDS
    for name, budget in (("paper.tex", rounds), ("notes.adoc", 7)):
        given.clear()
        src = tmp_path / name
        src.write_text("Words.")
        with snapshot.snapshot(src) as snap:
            convert.to_markdown(snap.path, convert.spec_for(src), log=lambda *_: None,
                                checksum=snap.checksum, snap=snap)
        assert given["budget"] == budget, name
    with pytest.raises(ValueError, match="from its snapshot"):
        convert.to_markdown(tmp_path / "paper.tex", convert.spec_for(tmp_path / "paper.tex"),
                            log=lambda *_: None, checksum="0" * 64)


def test_a_preamble_include_docling_reads_is_the_body_s() -> None:
    """Docling reads some of the preamble (`\\title`'s argument): an include it handled there
    reaches the note, so it is refused, not named. And one docling handled that the walk did not
    see keeps its own command."""
    walked = [_note(kind="preamble", command="\\input{t1}", line=2, name=None, target=None)]
    seen = [{"macro": "input", "command": "\\input{t1}", "name": "t1", "read": True, "file": None,
             "plain": True, "why": None},
            {"macro": "include", "command": "\\include{t2}", "name": "t2", "read": False,
             "file": None, "plain": True, "why": None}]
    assert worker._latex_notes(walked, seen) == [
        _note(command="\\input{t1}", line=2, name="t1", read=True, target="t1.tex"),
        _note(macro="include", command="\\include{t2}", line=None, name="t2", read=False,
              target="t2.tex")]


@pytest.mark.parametrize(("data", "line"), [
    ("a\n\\input", 2), ("a\r\n\\input", 2), ("a\r\\input", 2), ("a\r\n\r\nb\r\\input", 4),
])
def test_a_line_is_counted_as_docling_reads_lines(data, line) -> None:
    assert worker.latex_line(worker._line_ends(data), data.index("\\input")) == line


# ---------------------------------------------------------------- against docling's own reader

# Every file a case may name, each holding its own marker word. `t2.tex` includes `sub/t3.tex`.
_TARGETS = {"t1.tex": 1, "t2.tex": 2, "t1.txt": 3, "t1.v2": 4, "t1.v2.tex": 5, "sub/t1.tex": 6,
            "sub/t3.tex": 7, "caf\u00e9.tex": 8, "ch~one.tex": 9, "ch--one.tex": 10,
            "chone.tex": 11, "b.tex": 12, "body.tex": 13, "t1.py": 14, "refs.bib": 15,
            "t1.pdf": 16}

# Each row of the design note's table, and the forms the regular expression this replaces was
# tested on: (preamble, body, the engine's verdict). The body is on line 5. A case whose include
# docling reads must be refused, since the private copy will not hold the file; one docling does
# not read but TeX would is refused too, since its text would be missing.
_CASES = {
    "input": ("", "\\input{t1}", "refused"),
    "include": ("", "\\include{t1}", "refused"),
    "suffix": ("", "\\input{t1.tex}", "refused"),
    "txt": ("", "\\input{t1.txt}", "refused"),
    "other-suffix": ("", "\\input{t1.v2}", "refused"),
    "subfolder": ("", "\\input{sub/t1}", "refused"),
    "nested": ("", "\\input{t2}", "refused"),
    "bare": ("", "\\input body", "refused"),
    "spaced": ("", "\\input {t1}", "refused"),
    "padded": ("", "\\input{ t1 }", "refused"),
    "newline": ("", "\\input\n{t1}", "refused"),
    "percent-newline": ("", "\\input%\n{t1}", "refused"),
    "comment-in-group": ("", "\\input{%\nt1}", "refused"),
    "crlf": ("", "\\input{t1}\r\n", "refused"),
    "cr-only": ("", "a % b\r\\input{t1}", "refused"),
    "macro-name": ("\\newcommand{\\chap}{t1}", "\\input{\\chap}", "refused"),
    "macro-in-included-file": ("\\input{defs}", "\\input{\\chapdir/t3}", "refused"),
    "tilde": ("", "\\input{ch~one}", "refused"),
    "dashes": ("", "\\input{ch--one}", "refused"),
    "case": ("", "\\input{T1}", "refused"),
    "accented-name": ("", "\\input{caf\u00e9}", "refused"),
    "several": ("", "\\input{t1}\\input{t2}\\include{sub/t1}", "refused"),
    "twice": ("", "\\input{t1}\\input{t1}", "refused"),
    "includeonly": ("", "\\includeonly{t1}\\include{t1}\\include{t2}", "refused"),
    "escaped-percent": ("", "\\% \\input{t1}", "refused"),
    "comment-env": ("", "\\begin{comment}\n\\input{t1}\n\\end{comment}", "refused"),
    "iffalse": ("", "\\iffalse \\input{t1} \\fi", "refused"),
    "table": ("", "\\begin{table}\\input{t1}\\end{table}", "refused"),
    "tabular-cell": ("", "\\begin{tabular}{l}\\input{t1}\\\\\\end{tabular}", "refused"),
    "caption": ("", "\\begin{figure}\\caption{\\input{t1}}\\end{figure}", "refused"),
    "section": ("", "\\section{\\input{t1}}", "refused"),
    "footnote": ("", "Text\\footnote{\\input{t1}}", "refused"),
    "itemize": ("", "\\begin{itemize}\\item \\input{t1}\\end{itemize}", "refused"),
    "center": ("", "\\begin{center}\\input{t1}\\end{center}", "refused"),
    "textbf": ("", "\\textbf{\\input{t1}}", "refused"),
    "emph": ("", "\\emph{\\input{t1}}", "refused"),
    "math": ("", "$\\input{t1}$", "refused"),
    "href": ("", "\\href{http://example.org}{\\input{t1}}", "refused"),
    "title": ("\\title{\\input{t1}}", "\\maketitle", "refused"),
    # Hooks TeX expands into the body: not the preamble's own, so refused, not named.
    "at-begin-document": ("\\AtBeginDocument{\\input{t1}}", "", "refused"),
    "at-end-document": ("\\AtEndDocument{\\input{t1}}", "", "refused"),
    "command-defined-to-include": ("\\newcommand{\\chapter}{\\input{t1}}", "\\chapter", "refused"),
    "missing": ("", "\\input{nothere}", "refused"),
    "dotdot": ("", "\\input{../t1}", "refused"),
    "absolute": ("", "\\input{ABSOLUTE}", "refused"),
    "link-out": ("", "\\input{linkout}", "refused"),
    "link-in": ("", "\\input{linkin}", "refused"),
    "dotdot-inside": ("", "\\input{sub/../t1}", "refused"),
    "cycle": ("", "\\input{ca}", "refused"),
    "depth12": ("", "\\input{d1}", "refused"),
    "dir-target": ("", "\\input{adir}", "refused"),
    "line-break-then-command": ("", "a\\\\\\input{t1}", "refused"),
    "superscript-after-input": ("", "\\input\u00b2{t1}", "refused"),
    "let": ("", "\\let\\inc\\input \\inc{t1}", "refused"),
    "subfile": ("", "\\subfile{t1}", "refused"),
    "import": ("", "\\import{sub/}{t1}", "refused"),
    "subimport": ("", "\\subimport{sub/}{t1}", "refused"),
    "inputfrom": ("", "\\inputfrom{sub/}{t1}", "refused"),
    "includefrom": ("", "\\includefrom{sub/}{t1}", "refused"),
    "subinputfrom": ("", "\\subinputfrom{sub/}{t1}", "refused"),
    "subincludefrom": ("", "\\subincludefrom{sub/}{t1}", "refused"),
    "input-if-file-exists": ("", "\\InputIfFileExists{t1}{}{}", "refused"),
    "at-input": ("", "\\makeatletter\\@input{t1}\\makeatother", "refused"),
    "at-at-input": ("", "\\makeatletter\\@@input t1 \\makeatother", "refused"),
    "preamble": ("\\input{t1}", "", "warned"),
    "import-in-preamble": ("\\import{sub/}{t1}", "", "warned"),
    "input-at-path": ("\\makeatletter\\def\\input@path{{sub/}}\\makeatother", "", "warned"),
    "verbatiminput": ("", "\\verbatiminput{t1.txt}", "warned"),
    "fancyvrb-verbatim-input": ("", "\\VerbatimInput{t1.txt}", "warned"),
    "lstinputlisting": ("", "\\lstinputlisting{t1.py}", "warned"),
    "inputminted": ("", "\\inputminted{python}{t1.py}", "warned"),
    "bibliography": ("", "See \\cite{k}. \\bibliography{refs}", "warned"),
    "addbibresource": ("\\addbibresource{refs.bib}", "\\printbibliography", "warned"),
    "includepdf": ("", "\\includepdf{t1.pdf}", "warned"),
    "commented": ("", "% \\input{t1}", "converted"),
    "verbatim": ("", "\\begin{verbatim}\\input{t1}\\end{verbatim}", "converted"),
    # Docling reads these as LaTeX, not code, and follows the include, so the text would vanish.
    "fancyvrb-verbatim": ("", "\\begin{Verbatim}\n\\input{t1}\n\\end{Verbatim}", "refused"),
    "verbatim-star": ("", "\\begin{verbatim*}\\input{t1}\\end{verbatim*}", "refused"),
    "verb": ("", "\\verb|\\input{t1}|", "converted"),
    "lstlisting": ("", "\\begin{lstlisting}\n\\input{t1}\n\\end{lstlisting}", "converted"),
    "minted": ("", "\\begin{minted}{tex}\n\\input{t1}\n\\end{minted}", "converted"),
    "letter-after-input": ("", "\\input\u00e9{t1}", "converted"),
    "figure": ("", "\\includegraphics{fig.png}", "converted"),
    "inputencoding": ("", "\\inputencoding{utf8}", "converted"),
    # A known gap, as the design note says: a command on no list is not seen, and docling does
    # not read this one, so its text is missing from a note converted without a word.
    "csname": ("", "\\csname input\\endcsname{t1}", "converted"),
    "plain": ("", "Only words.", "converted"),
}

_IN_WORKER = textwrap.dedent('''
    import json, sys
    sys.path[:0] = [sys.argv[1]]
    exec(sys.argv[3])
    from substrate.extract import worker
    worker.preload()
    out = {}
    for case, path in json.loads(sys.argv[2]).items():
        out[case] = worker.convert_document({"v": 2, "id": 1, "type": "convert",
                                             "format": "latex", "path": path})
    print(json.dumps(out))
''')


def _in_worker(paths: dict[str, Path], change: str = "") -> dict[str, dict]:
    """Each source converted by the worker's own `convert_document`, in a process of its own,
    after `change` (Python) has run there."""
    run = subprocess.run([sys.executable, "-B", "-E", "-s", "-P", "-c", _IN_WORKER, str(ROOT),
                          json.dumps({c: str(p) for c, p in paths.items()}), change],
                         capture_output=True, text=True, timeout=600,
                         env={"PATH": os.environ.get("PATH", ""), "HF_HUB_OFFLINE": "1"})
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def _case(root: Path, case: str, preamble: str, body: str) -> Path:
    folder = root / "cases" / case
    for name, n in _TARGETS.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(f"MK{n} words.\n" + ("\\input{sub/t3}\n" if n == 2 else ""))
    (folder / "defs.tex").write_text("\\newcommand{\\chapdir}{sub}\n")
    (folder / "ca.tex").write_text("MKca words. \\input{cb}\n")
    (folder / "cb.tex").write_text("MKcb words. \\input{ca}\n")
    for i in range(1, 13):
        (folder / f"d{i}.tex").write_text(f"MKd{i} words." + (f" \\input{{d{i + 1}}}" if i < 12
                                                               else "") + "\n")
    (folder / "adir.tex").mkdir()
    (folder / "real").mkdir()
    (folder / "real" / "x.tex").write_text("MKlinkin words.\n")
    (folder / "linkin.tex").symlink_to(folder / "real" / "x.tex")
    (folder / "linkout.tex").symlink_to(root / "outside.tex")
    body = body.replace("ABSOLUTE", str(root / "outside"))
    src = folder / "paper.tex"
    src.write_bytes(("\\documentclass{article}\n" + preamble + "\n\\begin{document}\n"
                     "Harbour words.\n" + body + "\n\\end{document}\n").encode())
    return src


def _verdict(reply: dict, latex) -> str:
    """The engine's verdict on a reply from a source docling read in its own folder: nothing it
    read there is the set's, so every include it read is refused."""
    if reply["type"] != "converted":
        return f"{reply['type']}: {reply.get('reason') or reply.get('error')}"
    try:
        warned = convert.latex_verdict(reply["notes"], "paper.tex", latex)
        return "warned" if warned else "converted"
    except convert.ConversionRefused:
        return "refused"


@NEEDS_DOCLING
def test_every_include_form_is_decided_as_docling_reads_it(tmp_path, alone) -> None:
    """Runs docling's reader over every form, in a folder holding the files the forms name, so
    docling reads what it would read beside a real source. Whatever it reads beside the source is
    refused, and every form's verdict is pinned, so a docling upgrade that reads a form another
    way fails here before it is released."""
    (tmp_path / "outside.tex").write_text("MKoutside words.\n")
    sources = {case: _case(tmp_path, case, pre, body) for case, (pre, body, _) in _CASES.items()}
    replies = _in_worker(sources)
    for case, (_, _, expected) in _CASES.items():
        reply = replies[case]
        md = reply.get("markdown") or ""
        assert "Harbour words" in md, (case, reply)
        read = sorted(w for w in md.replace(".", " ").split() if w.startswith("MK"))
        verdict = _verdict(reply, alone)
        assert verdict == expected, (case, verdict, reply.get("notes"))
        assert not read or verdict == "refused", (case, read, verdict)
    # What the design note measured, so the test is of a reader that reads includes.
    for case, marker in [("input", "MK1"), ("nested", "MK7"), ("title", "MK1"), ("bare", "MK12"),
                         ("tilde", "MK11"), ("link-in", "MKlinkin")]:
        assert marker in replies[case]["markdown"], case
    for case in ("tabular-cell", "textbf", "subfile", "missing", "dotdot", "link-out", "absolute",
                 "at-at-input"):
        assert "MK" not in replies[case]["markdown"], case
    notes = {case: replies[case]["notes"]
             for case in ("tabular-cell", "title", "nested", "bare", "fancyvrb-verbatim")}
    # Found by the walk, so placed on its line, not only by docling's reading of it.
    assert [(n["kind"], n["line"], n["name"]) for n in notes["fancyvrb-verbatim"]] == [
        ("include", 6, "t1")]
    assert [(n["kind"], n["line"], n["name"]) for n in notes["tabular-cell"]] == [
        ("include", 5, None)]
    assert [(n["kind"], n["line"], n["name"]) for n in notes["title"]] == [("include", 2, "t1")]
    assert [(n["file"], n["line"], n["name"]) for n in notes["nested"]] == [
        (None, 5, "t2"), ("t2.tex", 2, "sub/t3")]
    assert [(n["command"], n["name"]) for n in notes["bare"]] == [("\\input b", "b")]


# What a docling without the seams looks like: each change is run in the worker's process before
# it converts anything. The last breaks the walk itself, so no source can be shown to be free of
# includes.
_SEAMS_GONE = {
    "no-handler-name": "from docling.backend.latex.handlers import macros\n"
                       "del macros.MacroHandlerMixin._extract_macro_arg",
    "handler-reshaped": "from docling.backend.latex.handlers import macros\n"
                        "f = macros.MacroHandlerMixin._extract_macro_arg\n"
                        "macros.MacroHandlerMixin._extract_macro_arg = lambda self, node, x=0: "
                        "f(self, node)",
    "no-reader-name": "from docling.backend.latex.handlers import macros\n"
                      "del macros.decode_latex_content",
    "reader-reshaped": "from docling.backend.latex.handlers import macros\n"
                       "f = macros.decode_latex_content\n"
                       "macros.decode_latex_content = lambda p, enc=None: f(p)",
    "canary-unreported": "from docling.backend.latex.handlers import macros\n"
                         "macros.decode_latex_content = lambda p: ''",
}
_WALK_GONE = ("from pylatexenc import latexwalker\n"
              "def broken(self, *a, **k):\n"
              "    raise RuntimeError('the parser broke')\n"
              "latexwalker.LatexWalker.get_latex_nodes = broken")
_EXTRA_GONE = "from docling.backend.latex.utils import latex_context\ndel latex_context.LATEX_CONTEXT_DB"


@NEEDS_DOCLING
def test_a_docling_without_the_include_seams_refuses_any_include(tmp_path) -> None:
    """Fails closed: a source with an include, in the body or the preamble, is refused by name,
    never converted with the include dropped."""
    sources = {"body": _latex(tmp_path / "b", "\\input{t1}", {"t1.tex": "MK1 words."}),
               "preamble": _latex(tmp_path / "p", "Words.", {"t1.tex": "MK1 words."},
                                  preamble="\\input{t1}"),
               # Docling reads this one as LaTeX, so the walk must see it, unwatched.
               "fancyvrb": _latex(tmp_path / "v", "\\begin{Verbatim}\n\\input{t1}\n\\end{Verbatim}",
                                  {"t1.tex": "MK1 words."})}
    for change, code in {**_SEAMS_GONE, "walk-gone": _WALK_GONE}.items():
        replies = _in_worker(sources, code)
        for case, reply in replies.items():
            assert reply["type"] == "refused", (change, case, reply)
            assert reply["reason"].startswith("this docling cannot report includes"), (change, reply)


@NEEDS_DOCLING
def test_a_source_with_no_include_converts_when_the_seams_are_missing(tmp_path, alone) -> None:
    """A source with no include is unaffected, and its bibliography is still named. Only a walk
    that cannot run refuses it, since then nothing shows it has no include."""
    sources = {"plain": _latex(tmp_path / "p", "Only words."),
               "warned": _latex(tmp_path / "w", "\\bibliography{refs}")}
    for change, code in _SEAMS_GONE.items():
        replies = _in_worker(sources, code)
        assert _verdict(replies["plain"], alone) == "converted", (change, replies["plain"])
        assert _verdict(replies["warned"], alone) == "warned", (change, replies["warned"])
    replies = _in_worker(sources, _WALK_GONE)
    assert all(r["type"] == "refused" and "could not be walked" in r["reason"]
               for r in replies.values()), replies
    # A LaTeX reader that is not whole is the install's, not the document's: `needs_extra`.
    replies = _in_worker(sources, _EXTRA_GONE)
    assert all(r["type"] == "needs_extra" and "LATEX_CONTEXT_DB" in r["error"]
               for r in replies.values()), replies


@NEEDS_DOCLING
def test_a_source_the_walk_cannot_finish_in_time_is_refused(tmp_path) -> None:
    """The walk is bounded as docling bounds its own parse, so a source pylatexenc is slow on is
    refused by name rather than run to the worker's deadline and quarantined."""
    src = _latex(tmp_path / "p", "Harbour meadow culvert words. " * 20_000)
    reply = _in_worker({"src": src}, "from substrate.extract import convert\n"
                                     "convert.LATEX_WALK_SECONDS = 0.001")["src"]
    assert reply["type"] == "refused" and "not within 0.001 s" in reply["reason"], reply


@NEEDS_DOCLING
def test_the_seams_are_checked_once_a_worker_and_then_watch_every_conversion(tmp_path) -> None:
    """The canary runs at the first LaTeX conversion and not again; the seams are put back after
    each conversion, so a conversion of another format is never watched."""
    sources = {"first": _latex(tmp_path / "a", "\\input{t1}", {"t1.tex": "MK1 words."}),
               "second": _latex(tmp_path / "b", "\\include{t1}", {"t1.tex": "MK1 words."})}
    change = ("from substrate.extract import worker\n"
              "real = worker._latex_canary\n"
              "calls = []\n"
              "worker._latex_canary = lambda: calls.append(1) or real()\n"
              "import atexit\n"
              "from docling.backend.latex.handlers import macros\n"
              "before = (macros.MacroHandlerMixin._extract_macro_arg, macros.decode_latex_content)\n"
              "atexit.register(lambda: print(json.dumps({'calls': len(calls), 'restored': before == "
              "(macros.MacroHandlerMixin._extract_macro_arg, macros.decode_latex_content)}), "
              "file=sys.stderr))")
    run = subprocess.run([sys.executable, "-B", "-E", "-s", "-P", "-c", _IN_WORKER, str(ROOT),
                          json.dumps({c: str(p) for c, p in sources.items()}), change],
                         capture_output=True, text=True, timeout=600,
                         env={"PATH": os.environ.get("PATH", ""), "HF_HUB_OFFLINE": "1"})
    assert run.returncode == 0, run.stderr[-3000:]
    replies = json.loads(run.stdout.strip().splitlines()[-1])
    assert [n["name"] for n in replies["first"]["notes"]] == ["t1"]
    assert [n["name"] for n in replies["second"]["notes"]] == ["t1"]
    assert json.loads(run.stderr.strip().splitlines()[-1]) == {"calls": 1, "restored": True}


@NEEDS_DOCLING
def test_the_whole_walk_is_timed_not_only_its_parse(tmp_path) -> None:
    """The work after the parse (finding the document, the visit, each note) is inside the same
    bound, so a source that is slow to walk for any reason is refused by name."""
    src = _latex(tmp_path / "p", "Only words.")
    change = ("import time\n"
              "from substrate.extract import convert, worker\n"
              "convert.LATEX_WALK_SECONDS = 0.5\n"
              "real = worker._walked\n"
              "def slow(*a):\n"
              "    found = real(*a)\n"
              "    time.sleep(3)\n"
              "    return found\n"
              "worker._walked = slow")
    reply = _in_worker({"src": src}, change)["src"]
    assert reply["type"] == "refused" and "not within 0.5 s" in reply["reason"], reply


def test_a_note_holds_a_bounded_slice_of_what_is_written() -> None:
    """Never the whole of a command whose argument holds the rest of the source."""
    shown = worker._shown("\\input{" + " " * 5_000 + "x" * 1_000_000 + "}")
    assert shown == "\\input{"


@NEEDS_DOCLING
def test_a_source_that_includes_without_end_is_refused(tmp_path) -> None:
    """Past the cap every further include fails at once and the source is refused, so a file that
    includes another many times over cannot expand without bound."""
    src = _latex(tmp_path / "p", "\\input{t1}" * 6, {"t1.tex": "MK1 words."})
    seen = tmp_path / "reads.txt"
    change = ("from substrate.extract import worker\n"
              "worker._MAX_INCLUDE_READS = 2\n"
              "from docling.backend.latex.handlers import macros\n"
              "real = macros.decode_latex_content\n"
              "def counted(path):\n"
              f"    open({str(seen)!r}, 'a').write('x')\n"
              "    return real(path)\n"
              "macros.decode_latex_content = counted")
    reply = _in_worker({"src": src}, change)["src"]
    assert reply["type"] == "refused" and "more than 2 times" in reply["reason"], reply
    # Two of the source's six, and the canary's one: the reads past the cap never happened.
    assert seen.read_text() == "xxx"


@NEEDS_DOCLING
def test_a_source_whose_includes_read_too_much_is_refused(tmp_path) -> None:
    """Reads are bounded by what they hold as well as by their count: past the bound every
    further include fails at once."""
    src = _latex(tmp_path / "p", "\\input{t1}" * 4, {"t1.tex": "MK1 words. " * 10})
    seen = tmp_path / "reads.txt"
    change = ("from substrate.extract import convert\n"
              "convert.LATEX_MAX_BYTES = 150\n"
              "from docling.backend.latex.handlers import macros\n"
              "real = macros.decode_latex_content\n"
              "def counted(path):\n"
              f"    open({str(seen)!r}, 'a').write('x')\n"
              "    return real(path)\n"
              "macros.decode_latex_content = counted")
    reply = _in_worker({"src": src}, change)["src"]
    assert reply["type"] == "refused" and "read more than 150 characters" in reply["reason"], reply
    # The canary's one, then two of 110 characters: the third read would pass the bound.
    assert seen.read_text() == "xxx"


@NEEDS_DOCLING
def test_more_notes_than_a_reply_holds_are_a_refusal(tmp_path) -> None:
    src = _latex(tmp_path / "p", "\\bibliography{a}\\bibliography{b}\\bibliography{c}")
    reply = _in_worker({"src": src}, "from substrate.extract import convert_frames\n"
                                     "convert_frames.MAX_NOTES = 2")["src"]
    assert reply["type"] == "refused" and "than the 2 this engine reports" in reply["reason"], reply


@NEEDS_DOCLING
def test_includes_docling_reports_beyond_what_a_reply_holds_are_a_refusal(tmp_path) -> None:
    """Includes the walk cannot see (in an included file) are bounded too: past the cap the
    watcher stops recording and every further include fails at once."""
    src = _latex(tmp_path / "p", "\\input{t2}",
                 {"t2.tex": "\\input{t1}\\input{t1}\\input{t1}", "t1.tex": "MK1 words."})
    reply = _in_worker({"src": src}, "from substrate.extract import convert_frames\n"
                                     "convert_frames.MAX_NOTES = 2")["src"]
    assert reply["type"] == "refused" and "than the 2 this engine reports" in reply["reason"], reply


@NEEDS_DOCLING
def test_a_root_of_only_includes_is_refused_by_name_through_a_real_worker(tmp_path) -> None:
    """In the private copy docling finds none of the chapters, so the markdown has no words; the
    refusal still names the includes."""
    src = tmp_path / "p" / "paper.tex"
    src.parent.mkdir()
    src.write_text("\\documentclass{article}\n\\begin{document}\n\\input{intro}\n"
                   "\\input{method}\n\\end{document}\n")
    with pytest.raises(convert.ConversionRefused) as e, snapshot.snapshot(src) as snap:
        convert.to_markdown(snap.path, convert.spec_for(src), log=lambda *_: None,
                            checksum=snap.checksum, snap=snap)
    assert ("reads another file: line 3, \\input{intro} (intro.tex is not there); line 4, "
            "\\input{method} (method.tex is not there)") in str(e.value), str(e.value)


@NEEDS_DOCLING
def test_converting_a_latex_source_that_includes_is_refused_whoever_calls(tmp_path) -> None:
    """`to_markdown` itself, through a real worker: the refusal is the engine's, not the CLI's."""
    src = _latex(tmp_path / "p", "\\input{chapter}")
    with pytest.raises(convert.ConversionRefused,
                       match=r"line 5, \\input\{chapter\} \(chapter\.tex is not there\)"), \
            snapshot.snapshot(src) as snap:
        convert.to_markdown(snap.path, convert.spec_for(src), log=lambda *_: None,
                            checksum=snap.checksum, snap=snap)
