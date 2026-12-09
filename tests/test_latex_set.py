"""The files of one LaTeX document, read into the ingest's private copy in rounds (`latex_set`), and
the quarantine record each round's set keys (#125, decisions 1, 2, 4 and 5). A document whose set
is read in full is still refused: storing one is not built yet.

The rules, the identity, the copy and the driver run on scripted workers and need no docling.
The rest run docling's reader, where docling is installed and opted in (SUBSTRATE_DOCLING_TESTS=1).
"""

from __future__ import annotations

import json
import os
import stat
import sys
import textwrap
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_convert_worker as _worker_tests  # noqa: E402
from test_convert_worker import ROOT, _fake  # noqa: E402
from test_latex_includes import _IN_WORKER, _ingest  # noqa: E402

from substrate.extract import conversion_quarantine as q  # noqa: E402
from substrate.extract import convert, latex_set, snapshot, worker  # noqa: E402

fast = _worker_tests.fast
DOCLING = os.environ.get("SUBSTRATE_DOCLING_TESTS") == "1"
NEEDS_DOCLING = pytest.mark.skipif(not DOCLING,
                                   reason="runs docling's reader: needs SUBSTRATE_DOCLING_TESTS=1")
# The bundle of `_GOLDEN_FILES`, measured identical on CPython 3.14.0, 3.14.4 and 3.14.7 on macOS
# and 3.14.4 and 3.14.7 on Linux. Never update it to make this test pass: a set's checksum is its
# quarantine record's key, and will be its stored original's. Reproduce the old bytes instead.
GOLDEN = "235bbd6e94e910025495bc295665f0ce7ae2fb299a8a65d668a432a1281c174a"
_GOLDEN_ROOT = b"\\documentclass{article}\\begin{document}\\input{b}\\input{a/c}\\end{document}\n"
_GOLDEN_FILES = {"a/c.tex": "C words, caf\u00e9.\n".encode(), "b.tex": b"B words.\n",
                 "caf\u00e9.tex": b"Accented name.\n", "empty.tex": b""}


def _n(**over) -> dict:
    return {"kind": "include", "macro": "input", "command": "\\input{chapter}", "line": 5,
            "name": "chapter", "read": False, "file": None, "target": "chapter.tex", "why": None,
            **over}


def _source(folder: Path, files: dict[str, bytes | str], root: bytes | str = b"Root.\n") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(data.encode() if isinstance(data, str) else data)
    src = folder / "paper.tex"
    src.write_bytes(root.encode() if isinstance(root, str) else root)
    return src


# ---------------------------------------------------------------- identity

def test_the_set_s_bytes_never_drift(tmp_path) -> None:
    src = _source(tmp_path / "p", _GOLDEN_FILES, _GOLDEN_ROOT)
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert latex.identity() == snap.checksum      # the source alone: today's checksum
        for name in _GOLDEN_FILES:
            latex.members[name] = snapshot.member(snap, name, (src.parent / name).resolve(), 10**9)
        assert latex.identity() == GOLDEN


def test_the_identity_holds_the_files_read_and_not_the_source_s_name(tmp_path) -> None:
    """Renaming the source changes nothing, and so does a file beside it that is not read."""
    ids = []
    for root_name in ("paper.tex", "thesis.tex"):
        folder = tmp_path / root_name
        src = _source(folder, {"b.tex": "B.", "unread.tex": "U."}, "\\input{b}")
        src = src.rename(folder / root_name)
        with snapshot.snapshot(src) as snap:
            latex = latex_set.LatexSet(snap)
            latex.members["b.tex"] = snapshot.member(snap, "b.tex", (folder / "b.tex").resolve(),
                                                       10**9)
            ids.append(latex.identity())
    assert ids[0] == ids[1]


# ---------------------------------------------------------------- what may be copied

@pytest.mark.parametrize(("target", "files", "said"), [
    ("/etc/passwd.tex", {}, "nothing outside the source's folder"),
    ("sub/../b.tex", {"b.tex": "B.", "sub/x.tex": "x"}, "climbs with `..`"),
    (".hidden/b.tex", {".hidden/b.tex": "B."}, "hidden file or folder"),
    ("sub/.b.tex", {"sub/.b.tex": "B."}, "hidden file or folder"),
    ("a\tb.tex", {}, "control character"),
    ("chap.v2", {"chap.v2": "A.", "chap.v2.tex": "B."}, "TeX would read chap.v2.tex"),
    ("gone.tex", {}, "gone.tex is not there"),
])
def test_a_target_the_rules_refuse_is_not_copied(tmp_path, target, files, said) -> None:
    src = _source(tmp_path / "p", files)
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert latex.grow([_n(target=target, name=target)]) == 0
        assert said in latex.refused[target] and not latex.members
        assert said in latex.why_not(_n(target=target, name=target))


def test_a_link_out_of_the_folder_is_refused_and_one_inside_is_copied_as_a_file(tmp_path) -> None:
    (tmp_path / "outside.tex").write_text("Outside.")
    src = _source(tmp_path / "p", {"real/in.tex": "In."})
    (src.parent / "out.tex").symlink_to(tmp_path / "outside.tex")
    (src.parent / "in.tex").symlink_to(src.parent / "real" / "in.tex")
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert latex.grow([_n(target="out.tex", name="out"), _n(target="in.tex", name="in")]) == 1
        assert "outside the source's folder" in latex.refused["out.tex"]
        copy = latex.members["in.tex"].path
        assert copy.read_text() == "In." and not copy.is_symlink()
        assert stat.S_IMODE(copy.stat().st_mode) == 0o400


def test_a_link_inside_the_folder_to_a_hidden_path_is_refused(tmp_path) -> None:
    """The hidden rule holds for the path a link resolves to, and for the name as written."""
    src = _source(tmp_path / "p", {".env.tex": "Secret.", ".secret/env.tex": "Secret.",
                                   "b.tex": "B."})
    (src.parent / "notes.tex").symlink_to(src.parent / ".env.tex")
    (src.parent / "deep.tex").symlink_to(src.parent / ".secret" / "env.tex")
    (src.parent / ".alias.tex").symlink_to(src.parent / "b.tex")
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert latex.grow([_n(target="notes.tex", name="notes"), _n(target="deep.tex", name="deep"),
                           _n(target=".alias.tex", name=".alias")]) == 0
        assert not latex.members
        for target in ("notes.tex", "deep.tex"):
            assert "leads to a hidden file or folder" in latex.refused[target]
        assert "a hidden file or folder is not read" in latex.refused[".alias.tex"]


def test_a_member_is_copied_once_into_private_folders(tmp_path) -> None:
    src = _source(tmp_path / "p", {"sub/deep/m.tex": "M."})
    with snapshot.snapshot(src) as snap:
        real = (src.parent / "sub" / "deep" / "m.tex").resolve()
        m = snapshot.member(snap, "sub/deep/m.tex", real, 10**9)
        assert m.path.read_text() == "M." and m.real == real and m.source == real
        assert stat.S_IMODE(m.path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(m.path.parent.parent.stat().st_mode) == 0o700
        with pytest.raises(FileExistsError):
            snapshot.member(snap, "sub/deep/m.tex", real, 10**9)
        (snap.path.parent / "gone.tex").symlink_to(tmp_path / "nowhere")
        with pytest.raises(FileExistsError):
            snapshot.member(snap, "gone.tex", real, 10**9)
        assert (snap.path.parent / "gone.tex").is_symlink()
        with pytest.raises(snapshot.TooLarge):
            snapshot.member(snap, "sub/m2.tex", real, 1)
        assert not (snap.path.parent / "sub" / "m2.tex").exists()


def test_a_member_that_is_not_a_regular_file_is_refused_without_blocking(tmp_path) -> None:
    src = _source(tmp_path / "p", {"sub/x.tex": "X."})
    os.mkfifo(src.parent / "sub" / "pipe.tex")
    done = threading.Event()

    def grow():
        with snapshot.snapshot(src) as snap:
            latex = latex_set.LatexSet(snap)
            assert latex.grow([_n(target="sub/pipe.tex", name="sub/pipe")]) == 0
            assert latex.refused["sub/pipe.tex"] == "sub/pipe.tex is not a regular file"
            assert not (snap.path.parent / "sub" / "pipe.tex").exists()
        done.set()

    thread = threading.Thread(target=grow, daemon=True)
    thread.start()
    thread.join(10)
    assert done.is_set(), "copying a FIFO blocked"


def test_a_member_that_fails_as_it_is_copied_leaves_nothing_in_the_copy(monkeypatch,
                                                                        tmp_path) -> None:
    """A file written to while it is copied is refused, and its part-copy removed, so the next
    round's docling cannot read it."""
    src = _source(tmp_path / "p", {"m.tex": "M."})
    written = snapshot._written

    def torn(fd, size, dest, name):
        written(fd, size, dest, name)
        raise snapshot.SourceUnreadable(f"{name} was written to while it was being read.")

    with snapshot.snapshot(src) as snap:
        monkeypatch.setattr(snapshot, "_written", torn)
        latex = latex_set.LatexSet(snap)
        assert latex.grow([_n(target="m.tex", name="m")]) == 0
        assert latex.refused["m.tex"] == "m.tex was written to while it was being read"
        assert not (snap.path.parent / "m.tex").exists()


def test_the_limits_stop_the_set_growing(monkeypatch, tmp_path) -> None:
    src = _source(tmp_path / "p", {"a.tex": "A" * 10, "b.tex": "B" * 10, "c.tex": "C" * 100})
    monkeypatch.setattr(latex_set, "MAX_FILES", 2)                  # the source and one more
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert latex.grow([_n(target="a.tex", name="a"), _n(target="b.tex", name="b")]) == 1
        assert "more than 2 files" in latex.refused["b.tex"]
    monkeypatch.setattr(latex_set, "MAX_FILES", 200)
    monkeypatch.setattr(convert, "LATEX_MAX_BYTES", src.stat().st_size + 50)
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert latex.grow([_n(target="a.tex", name="a"), _n(target="c.tex", name="c")]) == 1
        assert "MiB" in latex.refused["c.tex"]


def test_two_names_the_copy_folds_into_one_are_one_member_only_if_one_file(monkeypatch,
                                                                           tmp_path) -> None:
    """A copy on a volume that folds case holds one file for `Ch.tex` and `ch.tex`: the same source
    file under both is one member; two files are refused."""
    src = _source(tmp_path / "p", {"ch.tex": "Ch.", "other.tex": "Other."})
    os.link(src.parent / "ch.tex", src.parent / "same.tex")
    real_member = snapshot.member

    def folding(snap, rel, real, room):
        if rel in ("same.tex", "other.tex"):
            raise FileExistsError(rel)
        return real_member(snap, rel, real, room)

    monkeypatch.setattr(snapshot, "member", folding)
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        added = latex.grow([_n(target="ch.tex", name="ch"), _n(target="same.tex", name="same"),
                            _n(target="other.tex", name="other")])
        assert added == 2 and latex.aliases == {"same.tex": "ch.tex"}
        assert "takes its name for another file" in latex.refused["other.tex"]
        assert latex.read(_n(target="same.tex", read=True))


def test_a_read_counts_only_from_a_name_the_set_holds(tmp_path) -> None:
    src = _source(tmp_path / "p", {"ch.tex": "Ch."})
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert not latex.read(_n(target="ch.tex", read=True))
        latex.grow([_n(target="ch.tex", name="ch")])
        assert latex.read(_n(target="ch.tex", read=True))
        assert not latex.read(_n(target="ch.tex", read=False))
        assert latex.why_not(_n(target="ch.tex", read=False)) == "docling did not read it"
        assert latex.read(_n(target="paper.tex", read=True))     # the source including itself


def test_an_include_docling_reads_as_another_member_s_name_is_not_read(tmp_path) -> None:
    """`\\input body` reads `b`: with `b.tex` a member, docling's read is of the wrong file, so
    the include is refused, not counted read."""
    src = _source(tmp_path / "p", {"b.tex": "B.", "body.tex": "Body."})
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        latex.grow([_n(target="b.tex", name="b")])
        misread = _n(command="\\input body", name="b", target="b.tex", read=True,
                     why="written-differently")
        assert "b.tex" in latex.members and not latex.read(misread)
        with pytest.raises(convert.ConversionRefused,
                           match="docling reads it as b, not as it is written"):
            convert.latex_verdict([misread, _n(target="b.tex", name="b", read=True)],
                                  "paper.tex", latex)


@pytest.mark.parametrize(("why", "said"), [
    ("outside", "nothing outside the source's folder"),
    ("cycle", "already including it"),
    ("depth", "more than ten deep"),
    ("failed", "docling read it and could not convert it"),
    ("written-differently", "docling reads it as chapter, not as it is written"),
])
def test_docling_s_reason_for_not_reading_is_the_refusal_s_and_nothing_is_copied(tmp_path, why,
                                                                                said) -> None:
    src = _source(tmp_path / "p", {"chapter.tex": "C."})
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        assert latex.grow([_n(why=why)]) == 0 and not latex.members
        assert said in latex.why_not(_n(why=why))


# ---------------------------------------------------------------- the success line

def _watch(*records) -> worker._Watch:
    watch = worker._Watch(Path("/copy"))
    watch.seen = [{"macro": "input", "command": "\\input{x}", "name": "x", "read": False,
                   "file": None, "plain": True, "path": None, "decoded": False,
                   "confirmed": False, "why": None, **r} for r in records]
    return watch


def test_the_success_line_confirms_exactly_its_own_path() -> None:
    watch = _watch({"name": "ch10", "path": "/copy/ch10.tex", "decoded": True},
                   {"name": "ch1", "path": "/copy/ch1.tex", "decoded": True})
    worker._heard(watch, "Loaded input file: /copy/ch1.tex")
    assert [r["confirmed"] for r in watch.seen] == [False, True]
    worker._heard(watch, "Loaded input file: /copy/ch1")
    worker._heard(watch, "Loaded input file: /copy/ch10.tex.bak")
    assert [r["confirmed"] for r in watch.seen] == [False, True]


def test_docling_s_skips_and_failures_give_the_include_its_reason() -> None:
    watch = _watch({"name": "a"}, {"name": "b", "path": "/copy/b.tex", "decoded": True})
    worker._heard(watch, "Circular \\input detected: a")
    worker._heard(watch, "Failed to load input file b: maximum recursion depth exceeded")
    assert [r["why"] for r in watch.seen] == ["cycle", "failed"]


# ---------------------------------------------------------------- the rounds, on scripted workers

def _round(md: str, *notes: dict) -> str:
    return f"converted(r, {md!r}, {list(notes)!r})"


def _rounds(*answers: str, marker: Path | None = None) -> str:
    """A worker that answers each request with the next answer, and touches `marker` on each."""
    lines = ["hello()"]
    for answer in answers:
        touch = f"; open({str(marker)!r}, 'a').write('x')" if marker else ""
        lines.append(f"r = request(){touch}; {answer}")
    lines.append("bye()")
    return "; ".join(lines)


def _to_markdown(src: Path, store: Path, **kw):
    with snapshot.snapshot(src) as snap:
        return convert.to_markdown(snap.path, convert.spec_for(src), log=lambda *_: None,
                                   quarantine=lambda: store, checksum=snap.checksum, snap=snap,
                                   **kw)


def test_a_set_read_in_full_is_refused_naming_its_files(monkeypatch, fast, tmp_path) -> None:
    src = _source(tmp_path / "p", {"intro.tex": "Intro.", "sub/m.tex": "Method."},
                  "\\input{intro}\\input{sub/m}")
    one = [_n(command="\\input{intro}", name="intro", target="intro.tex"),
           _n(command="\\input{sub/m}", name="sub/m", target="sub/m.tex")]
    two = [{**n, "read": True} for n in one]
    _fake(monkeypatch, _rounds(_round("Root.", *one), _round("Root. Intro. Method.", *two)))
    said = []
    with snapshot.snapshot(src) as snap, pytest.raises(convert.ConversionRefused) as e:
        convert.to_markdown(snap.path, convert.spec_for(src), log=said.append,
                            quarantine=lambda: tmp_path / "store", checksum=snap.checksum,
                            snap=snap)
    assert ("latex: paper.tex reads 2 other files, all of which it may: intro.tex, sub/m.tex. A "
            "LaTeX source of several files is read but not stored yet.") in str(e.value)
    assert "reading   : 3 files: paper.tex, intro.tex, sub/m.tex" in said


def test_a_round_that_copies_nothing_is_the_last(monkeypatch, fast, tmp_path) -> None:
    """Each round's unread includes are copied; a name a later round no longer tries is never
    refused; a round that adds nothing ends it, with what is still unread refused by name."""
    src = _source(tmp_path / "p", {"a.tex": "A."}, "\\input{a}")
    marker = tmp_path / "rounds"
    _fake(monkeypatch, _rounds(
        _round("Root.", _n(name="a", target="a.tex", command="\\input{a}"),
               _n(name="early", target="early.tex", command="\\input{early}")),
        _round("Root. A.", _n(name="a", target="a.tex", command="\\input{a}", read=True),
               _n(name="gone", target="gone.tex", command="\\input{gone}", file="a.tex",
                  line=1)),
        marker=marker))
    with pytest.raises(convert.ConversionRefused) as e:
        _to_markdown(src, tmp_path / "store")
    assert marker.read_text() == "xx"
    assert "a.tex line 1, \\input{gone} (gone.tex is not there)" in str(e.value)
    assert "early" not in str(e.value)


def test_a_fault_is_recorded_against_the_set_it_faulted_on(monkeypatch, fast, tmp_path) -> None:
    src = _source(tmp_path / "p", {"a.tex": "A."}, "\\input{a}")
    store = tmp_path / "store"
    first = _round("Root.", _n(name="a", target="a.tex", command="\\input{a}"))
    hang = "time.sleep(60)"
    _fake(monkeypatch, _rounds(first, hang), _rounds(hang))
    with pytest.raises(convert.Quarantined):
        _to_markdown(src, store)
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        latex.grow([_n(name="a", target="a.tex")])
        two, one = latex.identity(), snap.checksum
    assert q.read(store, two)["faults"] == ["hang", "hang"]
    assert q.read(store, one) is None


def test_a_quarantined_set_is_blocked_before_its_round_runs(monkeypatch, fast, tmp_path) -> None:
    src = _source(tmp_path / "p", {"a.tex": "A."}, "\\input{a}")
    store = tmp_path / "store"
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        latex.grow([_n(name="a", target="a.tex")])
        q.write(store, latex.identity(), fmt="latex", models=False, docling="9.9",
                faults=["crash", "crash"])
    marker = tmp_path / "rounds"
    first = _round("Root.", _n(name="a", target="a.tex", command="\\input{a}"))
    _fake(monkeypatch, _rounds(first, _round("Root. A.", _n(name="a", target="a.tex",
                                                           read=True)), marker=marker))
    with pytest.raises(convert.Quarantined, match="is quarantined"):
        _to_markdown(src, store)
    assert marker.read_text() == "x"            # the second round never reached the worker


def test_retrying_a_quarantined_set_that_now_converts_removes_its_record(monkeypatch, fast,
                                                                         tmp_path) -> None:
    src = _source(tmp_path / "p", {"a.tex": "A.", "b.tex": "B."}, "\\input{a}")
    store = tmp_path / "store"
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        latex.grow([_n(name="a", target="a.tex")])
        key = latex.identity()
        q.write(store, key, fmt="latex", models=False, docling="9.9", faults=["crash", "crash"])
    a = _n(name="a", target="a.tex", command="\\input{a}")
    _fake(monkeypatch, _rounds(_round("Root.", a), _round("Root. A.", {**a, "read": True},
                                                          _n(name="b", target="b.tex",
                                                             command="\\input{b}", file="a.tex")),
                               _round("Root. A. B.", {**a, "read": True},
                                      _n(name="b", target="b.tex", command="\\input{b}",
                                         file="a.tex", read=True))))
    with pytest.raises(convert.ConversionRefused, match="read but not stored yet"):
        _to_markdown(src, store, retry_quarantined=True)
    assert q.read(store, key) is None


def test_an_edited_file_of_a_quarantined_set_is_a_new_set_and_tried_again(monkeypatch, fast,
                                                                          tmp_path) -> None:
    src = _source(tmp_path / "p", {"a.tex": "A."}, "\\input{a}")
    store = tmp_path / "store"
    with snapshot.snapshot(src) as snap:
        latex = latex_set.LatexSet(snap)
        latex.grow([_n(name="a", target="a.tex")])
        q.write(store, latex.identity(), fmt="latex", models=False, docling="9.9",
                faults=["crash", "crash"])
    (src.parent / "a.tex").write_text("A, fixed.")
    a = _n(name="a", target="a.tex", command="\\input{a}")
    _fake(monkeypatch, _rounds(_round("Root.", a), _round("Root. A.", {**a, "read": True})))
    with pytest.raises(convert.ConversionRefused, match="read but not stored yet"):
        _to_markdown(src, store)


def test_a_document_that_keeps_naming_new_files_stops(monkeypatch, fast, tmp_path) -> None:
    files = {f"f{i}.tex": f"F{i}." for i in range(20)}
    src = _source(tmp_path / "p", files, "\\input{f0}")
    monkeypatch.setattr(latex_set, "MAX_ROUNDS", 3)
    answers = [_round("x", *[_n(name=f"f{j}", target=f"f{j}.tex", read=j < i,
                                command=f"\\input{{f{j}}}") for j in range(i + 1)])
               for i in range(3)]
    _fake(monkeypatch, _rounds(*answers))
    with pytest.raises(convert.ConversionRefused,
                       match="latex: paper.tex: it still names new files after 3 rounds"):
        _to_markdown(src, tmp_path / "store")


def test_an_ingest_of_a_set_refuses_through_the_cli_and_writes_nothing(monkeypatch, fast,
                                                                       tmp_path) -> None:
    src = _source(tmp_path / "p", {"a.tex": "A."}, "\\input{a}")
    a = _n(name="a", target="a.tex", command="\\input{a}")
    _fake(monkeypatch, _rounds(_round("Root.", a), _round("Root. A.", {**a, "read": True})))
    out = tmp_path / "out"
    rc, said, err = _ingest(["ingest", str(src), "--out", str(out)])
    assert rc == 3 and "reads 1 other file, all of which it may: a.tex" in err, err
    assert "reading   : 2 files: paper.tex, a.tex" in said and not out.exists()


# ---------------------------------------------------------------- against docling's own reader

_CHANGE_LOG = textwrap.dedent('''
    import logging
    from docling.backend.latex.handlers import macros
    log = logging.getLogger(macros.__name__)
    before = (log.level, list(log.handlers))
    loaded = []
    class Heard(logging.Handler):
        def emit(self, entry):
            if entry.getMessage().startswith("Loaded input file: "):
                loaded.append(entry.getMessage())
    import atexit
    def report():
        log.removeHandler(spy)
        print(json.dumps({"restored": (log.level, list(log.handlers)) == before,
                          "loaded": loaded}), file=sys.stderr)
    atexit.register(report)
    spy = Heard(logging.DEBUG)
''')


def _run_worker(sources: dict[str, Path], change: str) -> tuple[dict, dict]:
    import subprocess

    run = subprocess.run([sys.executable, "-B", "-E", "-s", "-P", "-c", _IN_WORKER, str(ROOT),
                          json.dumps({c: str(p) for c, p in sources.items()}), change],
                         capture_output=True, text=True, timeout=600,
                         env={"PATH": os.environ.get("PATH", ""), "HF_HUB_OFFLINE": "1"})
    assert run.returncode == 0, run.stderr[-3000:]
    return (json.loads(run.stdout.strip().splitlines()[-1]),
            json.loads(run.stderr.strip().splitlines()[-1]))


@NEEDS_DOCLING
def test_a_directory_docling_logs_as_loaded_is_not_read(tmp_path) -> None:
    """The success line alone is not a read: docling logs it for a folder it could not read. Here
    the line is seen, and the include still counts as not read."""
    src = _source(tmp_path / "p", {}, "\\documentclass{article}\\begin{document}Words.\n"
                                      "\\input{adir}\n\\end{document}\n")
    (src.parent / "adir.tex").mkdir()
    replies, seen = _run_worker({"src": src}, _CHANGE_LOG + "log.addHandler(spy)\n"
                                              "log.setLevel(logging.DEBUG)\n")
    assert any(line.endswith("adir.tex") for line in seen["loaded"]), seen
    assert [(n["name"], n["read"]) for n in replies["src"]["notes"]] == [("adir", False)]


@NEEDS_DOCLING
def test_the_logger_is_as_it_was_after_every_conversion(tmp_path) -> None:
    """The canary and each round lower the logger's level and add a handler; both are put back,
    so a worker that converts another format afterwards logs as it did."""
    src = _source(tmp_path / "p", {"t1.tex": "MK1 words."},
                  "\\documentclass{article}\\begin{document}Words.\n\\input{t1}\n\\end{document}\n")
    _, seen = _run_worker({"a": src, "b": src}, _CHANGE_LOG)
    assert seen["restored"] is True


@NEEDS_DOCLING
def test_a_member_docling_fails_on_after_reading_it_is_refused(tmp_path) -> None:
    """Injected: docling's processing raises for the member, which docling catches and only logs,
    so the read seam saw text and no success line followed. The member is not read."""
    src = _source(tmp_path / "p", {"m.tex": "Member words."},
                  "\\documentclass{article}\\begin{document}Words.\n\\input{m}\n\\end{document}\n")
    change = ("from docling.backend.latex import backend\n"
              "real = backend.LatexDocumentBackend._process_nodes\n"
              "def failing(self, nodes, *a, **kw):\n"
              "    if any('Member' in getattr(n, 'chars', '') for n in nodes or []):\n"
              "        raise RuntimeError('injected')\n"
              "    return real(self, nodes, *a, **kw)\n"
              "backend.LatexDocumentBackend._process_nodes = failing\n")
    replies, _ = _run_worker({"src": src}, _CHANGE_LOG + change)
    assert [(n["name"], n["read"], n["why"]) for n in replies["src"]["notes"]] == [
        ("m", False, "failed")]


@NEEDS_DOCLING
def test_a_member_deeper_than_docling_can_convert_is_refused(tmp_path) -> None:
    """Real: 400 nested braces decode, and docling's processing passes the recursion limit, which
    it catches and only logs, with the member's text missing. The walk of the member fails first."""
    src = _source(tmp_path / "p", {"m.tex": "{" * 400 + "x" + "}" * 400},
                  "\\documentclass{article}\\begin{document}Words.\n\\input{m}\n\\end{document}\n")
    rc, _, err = _ingest(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and "could not be walked (RecursionError" in err, err


@NEEDS_DOCLING
def test_a_docling_without_its_success_line_refuses_any_include(tmp_path) -> None:
    src = _source(tmp_path / "p", {"t1.tex": "MK1."},
                  "\\documentclass{article}\\begin{document}Words.\n\\input{t1}\n\\end{document}\n")
    plain = _source(tmp_path / "q", {}, "\\documentclass{article}\\begin{document}Words.\n"
                                        "\\end{document}\n")
    change = ("from docling.backend.latex.handlers import macros\n"
              "real = macros._log.debug\n"
              "macros._log.debug = lambda msg, *a, **k: None if str(msg).startswith("
              "'Loaded input file') else real(msg, *a, **k)\n")
    replies, _ = _run_worker({"src": src, "plain": plain}, _CHANGE_LOG + change)
    assert replies["src"]["type"] == "refused", replies["src"]
    assert replies["src"]["reason"].startswith("this docling cannot report includes")
    assert replies["plain"]["type"] == "converted"


@NEEDS_DOCLING
def test_a_set_is_read_through_docling_in_rounds_and_refused_by_name(tmp_path) -> None:
    """The real worker and reader: a root, a chapter it includes and one that includes, read in
    three rounds into the private copy, then refused as not stored yet; and each rule's refusal,
    placed in the file and on the line that holds the include."""
    root = "\\documentclass{article}\\begin{document}Harbour words.\n{}\n\\end{document}\n"
    (tmp_path / "outside.tex").write_text("Outside.")
    cases = {
        "nested": ("\\input{intro}\n\\input{sub/m}",
                   {"intro.tex": "Intro. \\input{detail}", "detail.tex": "D.", "sub/m.tex": "M."},
                   "reads 3 other files, all of which it may: detail.tex, intro.tex, sub/m.tex"),
        "missing": ("\\input{intro}", {"intro.tex": "Intro \\input{gone}\n"},
                    "intro.tex line 1, \\input{gone} (gone.tex is not there)"),
        "hidden": ("\\input{.x/y}", {".x/y.tex": "S."}, "a hidden file or folder"),
        "dotdot": ("\\input{sub/../intro}", {"intro.tex": "I.", "sub/k.tex": "k"},
                   "climbs with `..`"),
        "link-out": ("\\input{lo}", {}, "leads outside the source's folder"),
        "textbf-in-member": ("\\input{ch}", {"ch.tex": "Chapter \\textbf{\\input{deep}}",
                                             "deep.tex": "D."},
                             "ch.tex line 1, \\input{deep} (docling does not read an include "
                             "there)"),
        "ambiguous": ("\\input{chap.v2}", {"chap.v2": "A.", "chap.v2.tex": "B."},
                      "TeX would read chap.v2.tex"),
        "written-differently": ("\\input body", {"b.tex": "B.", "body.tex": "Body."},
                                "docling reads it as b, not as it is written"),
        "directory": ("\\input{adir}", {}, "adir.tex is not a regular file"),
        "underscore": ("\\input{chapter_1}\n\\input{a^b}",
                       {"chapter_1.tex": "C.", "a^b.tex": "A."},
                       "reads 2 other files, all of which it may: a^b.tex, chapter_1.tex"),
        "tilde": ("\\input{ch~one}", {"chone.tex": "C."},
                  "docling reads it as chone, not as it is written"),
        "misread-member": ("\\input body\n\\input{b}", {"b.tex": "B.", "body.tex": "Body."},
                           "docling reads it as b, not as it is written"),
        "link-hidden": ("\\input{notes}", {".secret/env.tex": "S."},
                        "leads to a hidden file or folder"),
        "cycle": ("\\input{ca}", {"ca.tex": "A \\input{cb}", "cb.tex": "B \\input{ca}"},
                  "cb.tex line 1, \\input{ca} (it includes a file that is already including it)"),
    }
    for case, (body, files, said) in cases.items():
        src = _source(tmp_path / case, files, root.replace("{}", body))
        if case == "link-out":
            (src.parent / "lo.tex").symlink_to(tmp_path / "outside.tex")
        if case == "directory":
            (src.parent / "adir.tex").mkdir()
        if case == "link-hidden":
            (src.parent / "notes.tex").symlink_to(src.parent / ".secret" / "env.tex")
        rc, _, err = _ingest(["ingest", str(src), "--out", str(tmp_path / "out" / case)])
        assert rc == 3 and said in err, (case, err)
