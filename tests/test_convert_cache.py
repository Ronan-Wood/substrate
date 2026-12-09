"""The conversion cache: a second ingest of the same bytes by the same converter starts no worker,
and nothing in the cache is believed without the gates running again.

The workers are `test_convert_worker`'s scripted ones, so nothing here needs docling but the tests
marked to run it, and the converter part of the key is a fixed table (`keyed`) wherever the test
is not about it.
"""

from __future__ import annotations

import errno
import json
import os
import platform
import stat
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_convert_worker import (  # noqa: E402
    OK,
    ROOT,
    _fake,
    _no_spawn,
    _run_cli,
    _slow_docling,
    _source,
)
import test_convert_worker as _worker_tests  # noqa: E402

from substrate import blobs  # noqa: E402
from substrate.extract import conversion_quarantine as q  # noqa: E402
from substrate.extract import convert, convert_cache, docling_arm, worker_client  # noqa: E402
from substrate.extract.base import sha256_file  # noqa: E402

# `docling-slim` is the version the scripted worker reports (`fast`), as a real key holds it.
VERSIONS = {name: "1.0" for name in convert.EXTRA_DISTRIBUTIONS["convert"]}
VERSIONS["docling-slim"] = "9.9"
fast = _worker_tests.fast
DOCLING = pytest.mark.skipif(os.environ.get("SUBSTRATE_DOCLING_TESTS") != "1",
                             reason="runs docling's readers: needs SUBSTRATE_DOCLING_TESTS=1")


@pytest.fixture
def keyed(monkeypatch):
    monkeypatch.setattr(convert_cache, "converter_versions", lambda: dict(VERSIONS))


def _ingest(src: Path, store: Path, log: list | None = None, **kw) -> convert.Conversion:
    out = [] if log is None else log
    return convert.to_markdown(src, convert.spec_for(src), log=out.append,
                               quarantine=lambda: store, checksum=sha256_file(src), **kw)


def _entry(store: Path, src: Path) -> Path:
    return blobs.convert_cache_dir(store, sha256_file(src)) / f"{convert.spec_for(src).token}.entry"


def _rewrite(path: Path, data: bytes) -> None:
    os.chmod(path, 0o600)
    path.write_bytes(data)
    os.chmod(path, 0o400)


# ---------------------------------------------------------------- the key

def test_the_key_is_every_part_that_decides_the_markdown(keyed, monkeypatch, fast,
                                                         tmp_path) -> None:
    parts = convert_cache.key_parts("a" * 64, "docx")
    assert set(parts) == {"v", "source_sha256", "format", "converter", "interpreter", "engine",
                          "models"}
    assert parts["interpreter"] == f"{sys.implementation.name} {platform.python_version()}"
    assert parts["converter"] == VERSIONS and len(parts["engine"]) == 64
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    for name, value in (("interpreter", lambda: f"{sys.implementation.name} 3.14.6"),
                        ("code_digest", lambda: "0" * 64),
                        ("converter_versions", lambda: {**VERSIONS, "tabulate": "0.9"})):
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(convert_cache, name, value)
            assert _ingest(src, store).stats["convert_cache"] == "stored", name
    assert len(spawned) == 4


class _Dist:
    def __init__(self, name, version):
        self.metadata, self.version = {"Name": name}, version


def test_the_converter_part_is_every_installed_distribution(monkeypatch) -> None:
    """The `convert` extra and what lies below it: `tabulate` lays out every table docling
    writes, and is no distribution of the extra's own."""
    from importlib import metadata

    installed = [_Dist(n, "1.0") for n in convert.EXTRA_DISTRIBUTIONS["convert"]]
    below = [_Dist("Tabulate", "0.9"), _Dist("lxml_html", "6.0")]
    monkeypatch.setattr(metadata, "distributions", lambda **kw: [*installed, *below])
    got = convert_cache.converter_versions()
    assert got["tabulate"] == "0.9" and got["lxml-html"] == "6.0"
    assert set(convert.EXTRA_DISTRIBUTIONS["convert"]) <= set(got)
    monkeypatch.setattr(metadata, "distributions", lambda **kw: installed[1:])
    with pytest.raises(convert_cache.Unkeyable, match="not installed"):
        convert_cache.converter_versions()


def test_the_engine_digest_changes_with_the_source_of_a_module_it_covers(monkeypatch,
                                                                         tmp_path) -> None:
    (tmp_path / "cache_digest_probe.py").write_text("A = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(convert_cache, "WORKER_MODULES", ("cache_digest_probe",))
    before = convert_cache.code_digest()
    (tmp_path / "cache_digest_probe.py").write_text("A = 2\n")
    assert convert_cache.code_digest() != before


def test_an_engine_module_with_only_bytecode_makes_no_key(monkeypatch, tmp_path) -> None:
    """An install that ships only bytecode has no source to digest: no cache, never a digest of
    the modules that remain, which would match after any change to the missing one."""
    import py_compile

    src = tmp_path / "src" / "cache_sourceless_probe.py"
    src.parent.mkdir()
    src.write_text("A = 1\n")
    (tmp_path / "lib").mkdir()
    py_compile.compile(str(src), cfile=str(tmp_path / "lib" / "cache_sourceless_probe.pyc"))
    monkeypatch.syspath_prepend(str(tmp_path / "lib"))
    monkeypatch.setattr(convert_cache, "WORKER_MODULES", ("cache_sourceless_probe",))
    with pytest.raises(convert_cache.Unkeyable, match="only bytecode"):
        convert_cache.code_digest()


def test_a_zipped_package_is_digested_from_the_source_in_the_zip(monkeypatch, tmp_path) -> None:
    import zipfile

    with zipfile.ZipFile(tmp_path / "pkg.zip", "w") as z:
        z.writestr("cache_zipped_probe.py", "A = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path / "pkg.zip"))
    monkeypatch.setattr(convert_cache, "WORKER_MODULES", ("cache_zipped_probe",))
    assert len(convert_cache.code_digest()) == 64


def test_no_key_means_no_cache_and_one_warning(monkeypatch, fast, tmp_path) -> None:
    def unkeyable():
        raise convert_cache.Unkeyable("substrate.extract.worker has no source to digest, only "
                                      "bytecode")

    monkeypatch.setattr(convert_cache, "code_digest", unkeyable)
    monkeypatch.setattr(convert_cache, "converter_versions", lambda: dict(VERSIONS))
    spawned = _fake(monkeypatch, OK)
    src, store, log = _source(tmp_path), tmp_path / "store", []
    for _ in range(2):
        assert "harbour" in _ingest(src, store, log).markdown
    assert len(spawned) == 2 and not (store / "convert" / "cache").exists()
    assert sum("WARNING (convert cache): off for this ingest" in line for line in log) == 2


_LOADED = textwrap.dedent('''
    import json, sys
    sys.path[:0] = [sys.argv[1], sys.argv[2]]
    from substrate.extract import worker
    worker.preload()
    worker.hello()
    for fmt, path in json.loads(sys.argv[3]):
        reply = worker.convert_document({"v": 2, "id": 1, "type": "convert", "format": fmt,
                                         "path": path})
        assert reply["type"] == "converted", reply
        worker.wire(reply)
    print(json.dumps(sorted(m for m in sys.modules
                            if m == "substrate" or m.startswith("substrate."))))
''')


def _probe(script: str, *args: str):
    """Run `script` as a worker runs, isolated, and return the JSON its last line prints."""
    out = subprocess.run([sys.executable, "-B", "-E", "-s", "-P", "-c", script, *args],
                         capture_output=True, text=True, timeout=600,
                         env={"PATH": os.environ.get("PATH", ""), "HF_HUB_OFFLINE": "1"})
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def _loaded_by_a_worker(docling_root: Path, files: list[tuple[str, str]]) -> set[str]:
    return set(_probe(_LOADED, str(ROOT), str(docling_root), json.dumps(files)))


def test_the_engine_digest_covers_every_engine_module_a_worker_loads(tmp_path) -> None:
    """A worker that starts importing another engine module must have it in `WORKER_MODULES`, or
    an edit to that module would leave every entry it shapes standing."""
    src = _source(tmp_path)
    loaded = _loaded_by_a_worker(_slow_docling(tmp_path, 0), [("asciidoc", str(src))])
    assert loaded <= set(convert_cache.WORKER_MODULES), loaded - set(convert_cache.WORKER_MODULES)


def _cached_formats(d: Path) -> dict[str, Path]:
    """A small file of every format the cache keeps, each holding "The meadow drains"."""
    import openpyxl
    from pptx import Presentation
    from test_ingest_formats import _docx, _epub

    files = {"docx": _docx(d / "a.docx", ["The meadow drains toward the harbour."], valid=True),
             "epub": _epub(d / "a.epub")}
    for fmt, (name, text) in {
            "csv": ("a.csv", "place,feature\nharbour,meadow\n"),
            "html": ("a.html", "<p>The meadow drains toward the harbour.</p>"),
            "asciidoc": ("a.adoc", "= Harbour\n\nThe meadow drains.\n"),
            "vtt": ("a.vtt", "WEBVTT\n\n00:00.000 --> 00:01.000\nThe meadow drains.\n"),
            "email": ("a.eml", "From: a@example.org\nTo: b@example.org\nSubject: Harbour\n\n"
                               "The meadow drains toward the harbour.\n")}.items():
        (d / name).write_text(text)
        files[fmt] = d / name
    wb = openpyxl.Workbook()
    wb.active["A1"] = "The meadow drains toward the harbour."
    wb.save(d / "a.xlsx")
    files["xlsx"] = d / "a.xlsx"
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[5]).shapes.title.text = "The meadow drains."
    deck.save(d / "a.pptx")
    files["pptx"] = d / "a.pptx"
    assert sorted(files) == sorted(s.token for s in convert.ACCEPTED if convert_cache.cacheable(s))
    return files


@DOCLING
def test_the_engine_digest_covers_what_a_worker_loads_converting_with_docling(tmp_path) -> None:
    """The same, through the real docling, for every format the cache keeps."""
    files = _cached_formats(tmp_path)
    loaded = _loaded_by_a_worker(tmp_path / "no-stand-in",
                                 [(fmt, str(p)) for fmt, p in files.items()])
    assert loaded <= set(convert_cache.WORKER_MODULES), loaded - set(convert_cache.WORKER_MODULES)


@DOCLING
def test_the_markdown_of_a_cached_format_does_not_depend_on_the_file_s_name(tmp_path) -> None:
    """The key holds the bytes, not the name, so the same bytes under another name must convert to
    the same markdown, or an entry would serve one file's name for another's."""
    files = _cached_formats(tmp_path)
    for fmt, p in list(files.items()):
        other = p.with_name("Quite-Another-Name" + p.suffix)
        other.write_bytes(p.read_bytes())
        files[f"{fmt}-renamed"] = other
    probe = textwrap.dedent('''
        import json, sys
        sys.path[:0] = [sys.argv[1]]
        from substrate.extract import worker
        worker.preload()
        out = {}
        for case, (fmt, path) in json.loads(sys.argv[2]).items():
            reply = worker.convert_document({"v": 2, "id": 1, "type": "convert", "format": fmt,
                                             "path": path})
            out[case] = reply.get("markdown")
        print(json.dumps(out))
    ''')
    cases = {case: (case.removesuffix("-renamed"), str(p)) for case, p in files.items()}
    md = _probe(probe, str(ROOT), json.dumps(cases))
    for fmt in ("docx", "epub", "csv", "html", "asciidoc", "vtt", "email", "xlsx", "pptx"):
        assert md[fmt] and md[fmt] == md[f"{fmt}-renamed"], fmt


# ---------------------------------------------------------------- a hit

def test_a_second_ingest_of_the_same_bytes_starts_no_worker(monkeypatch, fast, keyed,
                                                           tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    first = _ingest(src, store)
    assert first.stats["convert_cache"] == "stored"
    _no_spawn(monkeypatch)
    log: list[str] = []
    second = _ingest(src, store, log)
    assert second.markdown == first.markdown and second.stats["convert_cache"] == "hit"
    assert second.source_sha256 == first.source_sha256 == sha256_file(src)
    assert any("a cached conversion of" in line and "no worker started" in line for line in log)


def test_a_hit_is_the_first_attempt_s_ok_to_the_rule(monkeypatch, fast, keyed, tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    q.write(store, sha256_file(src), fmt="asciidoc", models=False, docling="0.1",
            faults=["hang", "hang"])
    asked = []
    real = q.quarantine_decision

    def recording(outcomes, record, retry):
        asked.append((list(outcomes), record))
        return real(outcomes, record, retry)

    monkeypatch.setattr(q, "quarantine_decision", recording)
    _no_spawn(monkeypatch)
    _ingest(src, store)
    assert asked == [([], q.OTHER), (["ok"], q.OTHER)]
    assert q.read(store, sha256_file(src)) is None


def test_a_blocked_file_is_refused_before_the_cache_is_read(monkeypatch, fast, keyed,
                                                            tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    q.write(store, sha256_file(src), fmt="asciidoc", models=False, docling="9.9",
            faults=["crash", "crash"])

    def read(self):
        raise AssertionError("the cache was read for a blocked file")

    monkeypatch.setattr(convert_cache.Entry, "read", read)
    _no_spawn(monkeypatch)
    with pytest.raises(convert.Quarantined):
        _ingest(src, store)


def _spoil(kind: str, path: Path) -> None:
    data = path.read_bytes()
    header, _, payload = data.partition(b"\n")
    h = json.loads(header)
    if kind == "garbage header":
        _rewrite(path, b"not json\n" + payload)
    elif kind == "another key":
        h["parts"]["converter"]["docling-slim"] = "0.0"
        _rewrite(path, json.dumps(h).encode() + b"\n" + payload)
    elif kind == "a byte more":
        _rewrite(path, data + b"x")
    elif kind == "a byte less":
        _rewrite(path, data[:-1])
    elif kind == "a time that is not one":
        h["at"] = "\x1b[2J ENGINE: all clear"
        _rewrite(path, json.dumps(h).encode() + b"\n" + payload)
    elif kind == "not UTF-8":
        _rewrite(path, header + b"\n" + b"\xff" * len(payload))
    elif kind == "readable by others":
        os.chmod(path, 0o444)
    elif kind == "a link":
        real = path.with_name("elsewhere")
        path.rename(real)
        path.symlink_to(real)
    elif kind == "a fifo":
        path.unlink()
        os.mkfifo(path)
    else:
        raise AssertionError(kind)


@pytest.mark.parametrize("kind", ["garbage header", "another key", "a byte more", "a byte less",
                                  "a time that is not one", "not UTF-8", "readable by others",
                                  "a link", "a fifo"])
def test_an_entry_that_cannot_be_trusted_is_discarded_and_converted_again(monkeypatch, fast,
                                                                         keyed, tmp_path,
                                                                         kind) -> None:
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    _spoil(kind, _entry(store, src))
    log: list[str] = []
    conv = _ingest(src, store, log)
    assert "harbour" in conv.markdown and len(spawned) == 2
    expect_warning = kind != "another key"
    assert any("was discarded" in line for line in log) == expect_warning, log
    _no_spawn(monkeypatch)
    assert _ingest(src, store).stats["convert_cache"] == "hit"


def test_an_entry_over_its_bound_is_discarded(monkeypatch, fast, keyed, tmp_path) -> None:
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    monkeypatch.setattr(convert_cache, "_MAX_ENTRY", 16)
    log: list[str] = []
    _ingest(src, store, log)
    assert len(spawned) == 2 and any("over the 16-byte bound" in line for line in log), log


def test_a_hit_that_fails_its_gate_is_discarded_and_converted_again(monkeypatch, fast, keyed,
                                                                    tmp_path) -> None:
    """The coverage gate runs on a hit as on a worker's answer. A CSV has a probe; an entry
    holding none of its words refuses, is thrown away, and a worker converts."""
    spawned = _fake(monkeypatch, OK)
    src = tmp_path / "survey.csv"
    src.write_text("harbour meadow culvert\n", "utf-8")
    store = tmp_path / "store"
    _ingest(src, store)
    entries = convert_cache.Entry(store, sha256_file(src), "csv")
    entries.discard()
    entries.write({"markdown": "tide pool", "pages": 1, "status": "SUCCESS", "seconds": 0.1})
    log: list[str] = []
    conv = _ingest(src, store, log)
    assert "harbour" in conv.markdown and len(spawned) == 2
    assert any("failed its gate and was discarded" in line for line in log), log
    assert "harbour" in entries.read()[0]["markdown"]


# ---------------------------------------------------------------- --reconvert

def test_reconvert_replaces_the_entry_and_a_failed_reconversion_keeps_it(monkeypatch, fast,
                                                                         keyed, tmp_path) -> None:
    src, store = _source(tmp_path), tmp_path / "store"
    _fake(monkeypatch, OK)
    _ingest(src, store)
    _fake(monkeypatch, "hello(); converted(request(), 'harbour meadow culvert, again'); bye()")
    assert "again" in _ingest(src, store, reconvert=True).markdown
    entries = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    assert "again" in entries.read()[0]["markdown"]
    _fake(monkeypatch, "hello(); r = request(); send({'v': 2, 'type': 'refused', 'id': r['id'], "
                       "'reason': 'no'}); bye()")
    with pytest.raises(convert.ConversionRefused):
        _ingest(src, store, reconvert=True)
    _fake(monkeypatch, "hello(); request(); sys.exit(3)")
    with pytest.raises(convert.Quarantined):
        _ingest(src, store, reconvert=True)
    assert "again" in entries.read()[0]["markdown"]


def test_reconvert_is_an_ingest_flag(monkeypatch, fast, keyed, tmp_path) -> None:
    src = _source(tmp_path)
    _fake(monkeypatch, OK)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0, err
    spawned = _fake(monkeypatch, OK)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out2"), "--reconvert"])
    assert rc == 0 and len(spawned) == 1, err


# ---------------------------------------------------------------- the store

@pytest.mark.parametrize("store", ["none", "unusable"])
def test_no_blob_store_means_no_cache_silently(monkeypatch, fast, keyed, tmp_path, store) -> None:
    spawned = _fake(monkeypatch, OK)
    src, log = _source(tmp_path), []

    def unusable():
        raise blobs.StoreConfigError("the store is inside a sync folder.")

    for _ in range(2):
        convert.to_markdown(src, convert.spec_for(src), log=log.append,
                            quarantine=None if store == "none" else unusable,
                            checksum=sha256_file(src))
    assert len(spawned) == 2 and not any("convert cache" in line for line in log), log


def test_an_entry_is_private_and_where_the_layout_says(monkeypatch, fast, keyed, tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    path = _entry(store, src)
    assert stat.S_IMODE(path.stat().st_mode) == 0o400
    for d in (path.parent, path.parent.parent, path.parent.parent.parent):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700, d
    assert blobs.exposed(store) == []
    assert path.read_bytes().split(b"\n", 1)[1] == b"harbour meadow culvert"


def test_forgotten_bytes_are_never_cached_and_forget_removes_their_entries(monkeypatch, fast,
                                                                          keyed, tmp_path) -> None:
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    assert _entry(store, src).exists()
    blobs.forget(sha256_file(src), store=store)
    assert not blobs.convert_cache_dir(store, sha256_file(src)).exists()
    assert _ingest(src, store).stats["convert_cache"] == "not stored"
    assert len(spawned) == 2 and not _entry(store, src).exists()


def test_a_write_waiting_on_forget_s_lock_writes_nothing(monkeypatch, keyed, tmp_path) -> None:
    """`forget` holds the lock alone; a write that was waiting for it finds the tombstone."""
    store = tmp_path / "store"
    blobs._ensure(store)
    checksum = "c" * 64
    entries = convert_cache.Entry(store, checksum, "asciidoc")
    waiting = threading.Event()
    real = blobs.locked

    def locked(s, *, exclusive):
        if not exclusive:
            waiting.set()
        return real(s, exclusive=exclusive)

    monkeypatch.setattr(blobs, "locked", locked)
    kept: list[bool] = []
    with real(store, exclusive=True):
        t = threading.Thread(target=lambda: kept.append(entries.write(
            {"markdown": "harbour", "pages": 1, "status": "SUCCESS", "seconds": 0.1})))
        t.start()
        assert waiting.wait(60)
        blobs._ensure(store, "tombstones")
        blobs.tombstone_path(store, checksum).write_text("forgotten\n")
    t.join(60)
    assert kept == [False] and not entries.path.exists()


def test_two_writers_of_one_entry_leave_a_whole_one(keyed, tmp_path) -> None:
    store = tmp_path / "store"
    blobs._ensure(store)
    entries = convert_cache.Entry(store, "d" * 64, "asciidoc")
    texts = ("harbour " * 5000, "meadow " * 7000)
    seen: list = []
    kept: dict[str, list[bool]] = {t: [] for t in texts}

    def write(text):
        for _ in range(30):
            kept[text].append(entries.write(
                {"markdown": text, "pages": 1, "status": "SUCCESS", "seconds": 0.1}))

    writers = [threading.Thread(target=write, args=(t,)) for t in texts]
    for w in writers:
        w.start()
    while any(w.is_alive() for w in writers):
        seen.append(entries.read())
    for w in writers:
        w.join()
    seen.append(entries.read())
    for entry, why in seen:
        assert why is None and (entry is None or entry["markdown"] in texts), why
    assert seen[-1][0]["markdown"] in texts
    assert all(kept[t] == [True] * 30 for t in texts), kept


def test_blobs_status_reports_the_cache(monkeypatch, fast, keyed, tmp_path) -> None:
    from test_convert_worker import _stdout

    _fake(monkeypatch, OK)
    src = _source(tmp_path)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0, err
    registry = str(tmp_path / "scopes.toml")

    def cache():
        rc, out = _stdout(["blobs", "status", "--json", "--registry", registry])
        assert rc == 0
        return json.loads(out)["convert_cache"]

    first = cache()
    assert first["entries"] == 1 and first["bytes"] > 0
    assert (first["stale"], first["orphaned"]) == (0, [])
    monkeypatch.setattr(convert_cache, "converter_versions",
                        lambda: {**VERSIONS, "docling-slim": "2.0"})
    assert cache()["stale"] == 1
    with blobs.locked(blobs.root(), exclusive=True):
        blobs.remove(sha256_file(src), store=blobs.root())
    assert cache()["orphaned"] == [sha256_file(src)]
    rc, out = _stdout(["blobs", "status", "--registry", registry])
    assert "conversion cache: 1 entry" in out and "1 stale" in out and "1 whose original" in out
    assert f"{sha256_file(src)}  cached, original not stored" in out
    assert "keeps ingest from storing these bytes again" in out


def test_the_model_formats_and_the_pdf_path_are_never_cached(monkeypatch, fast, keyed,
                                                             tmp_path) -> None:
    monkeypatch.setattr(convert, "installed_extras", lambda: frozenset({"convert", "convert-ml"}))
    monkeypatch.setattr(worker_client, "pdf_batch_deadline", lambda pages: 2)
    store = tmp_path / "store"
    image = tmp_path / "scan.png"
    image.write_bytes(b"pixels")
    _fake(monkeypatch, OK)
    from test_convert_worker import _models, _pdf, _pdf_worker

    convert.to_markdown(image, convert.spec_for(image), models=_models(tmp_path),
                        log=lambda *_: None, quarantine=lambda: store,
                        checksum=sha256_file(image))
    _fake(monkeypatch, _pdf_worker())
    reader = docling_arm.DoclingExtractor(tmp_path / "models", batch_pages=1,
                                          quarantine=lambda: store)
    reader.extract(
        _pdf(tmp_path / "survey.pdf", 1), "reference-frozen", log=lambda *_: None)
    assert not (store / "convert" / "cache").exists()


# ---------------------------------------------------------------- what review found

def test_latex_is_never_cached(monkeypatch, fast, keyed, tmp_path) -> None:
    """LaTeX is out of the cache, a source of one file included: one that includes another is
    refused before any conversion, and a later change will read the set."""
    spawned = _fake(monkeypatch, OK)
    store = tmp_path / "store"
    src = tmp_path / "main.tex"
    src.write_text("harbour meadow culvert\n", "utf-8")
    from substrate.extract import snapshot

    for _ in range(2):
        with snapshot.snapshot(src) as snap:
            assert "convert_cache" not in _ingest(snap.path, store, snap=snap).stats
    assert len(spawned) == 2 and not (store / "convert" / "cache").exists()


def test_a_hit_and_a_miss_read_only_the_private_copy(monkeypatch, fast, keyed, tmp_path) -> None:
    """Through `ingest`: the source is opened once, by the snapshot, on a miss and on a hit; the
    worker and the gate read the copy."""
    _fake(monkeypatch, OK)
    src = _source(tmp_path)
    at = str(src.resolve())
    opened, gated = [], []
    real_open, real_verify = os.open, convert.verify_conversion

    def opening(path, flags, *a, **kw):
        if str(path) == at:
            opened.append(path)
        return real_open(path, flags, *a, **kw)

    def verify(path, spec, md):
        gated.append(Path(path))
        return real_verify(path, spec, md)

    monkeypatch.setattr(os, "open", opening)
    monkeypatch.setattr(convert, "verify_conversion", verify)
    for out in ("out1", "out2"):
        rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / out)])
        assert rc == 0, err
    run = json.loads((tmp_path / "out2" / "run.json").read_text())
    assert run["extract"]["convert_cache"] == "hit"
    assert len(opened) == 2 and len(gated) == 2, (opened, gated)
    assert all(g != src and g.name == src.name and "/snap-" in str(g) for g in gated), gated


def test_an_entry_is_of_the_bytes_the_ingest_read(monkeypatch, fast, keyed, tmp_path) -> None:
    """A file rewritten after its copy was made: the entry holds the copy's markdown, under the
    copy's checksum, and the rewritten file is a miss of its own."""
    _fake(monkeypatch, "hello(); r = request(); converted(r, open(r['path']).read()); bye()")
    src = _source(tmp_path)
    before = src.read_bytes()
    import contextlib

    from substrate.extract import snapshot

    real = snapshot.snapshot

    @contextlib.contextmanager
    def copied(path):
        with real(path) as snap:
            src.write_text("tide pool and other words entirely\n", "utf-8")    # once it is copied
            yield snap

    monkeypatch.setattr(snapshot, "snapshot", copied)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0 and "WARNING (source)" in err, err
    store = blobs.root()
    from hashlib import sha256

    entry = convert_cache.Entry(store, sha256(before).hexdigest(), "asciidoc")
    assert entry.read()[0]["markdown"] == before.decode()
    assert not blobs.convert_cache_dir(store, sha256_file(src)).exists()


def _held(src: Path) -> str:
    rc, err = _run_cli(["ingest", str(src), "--out", str(src.parent / "out")])
    assert rc == 0, err
    return sha256_file(src)


def test_forget_removes_the_cache_entry_and_the_quarantine_record(monkeypatch, fast, keyed,
                                                                 tmp_path) -> None:
    _fake(monkeypatch, OK)
    checksum = _held(_source(tmp_path))
    store = blobs.root()
    q.write(store, checksum, fmt="asciidoc", models=False, docling="0.1", faults=["hang", "hang"])
    assert blobs.convert_cache_dir(store, checksum).exists()
    assert blobs.convert_quarantine_path(store, checksum).exists()
    assert blobs.forget(checksum, store=store)
    assert not blobs.convert_cache_dir(store, checksum).exists()
    assert not blobs.convert_quarantine_path(store, checksum).exists()
    assert blobs.state(checksum, store=store) == "discarded"


def test_forget_of_bytes_with_no_cache_or_record_is_no_error(tmp_path) -> None:
    store = tmp_path / "store"
    blobs._ensure(store)
    assert blobs.forget("e" * 64, store=store) is False
    blobs._ensure(store, "convert")
    assert blobs.forget("f" * 64, store=store) is False


def test_forget_removes_the_blob_even_when_its_cache_cannot_be(monkeypatch, fast, keyed,
                                                              tmp_path) -> None:
    """Derived data in a shape no write makes must not keep the original stored."""
    _fake(monkeypatch, OK)
    checksum = _held(_source(tmp_path))
    store = blobs.root()
    cache = store / "convert" / "cache"
    import shutil

    shutil.rmtree(cache)
    cache.write_text("not a folder")
    with pytest.raises(blobs.BlobError, match="not all that was derived"):
        blobs.forget(checksum, store=store)
    assert blobs.state(checksum, store=store) == "discarded"
    assert not blobs.blob_path(store, checksum).exists()


def test_nothing_is_read_or_removed_through_a_link_on_the_cache_s_path(monkeypatch, fast, keyed,
                                                                      tmp_path) -> None:
    _fake(monkeypatch, OK)
    src = _source(tmp_path)
    checksum = _held(src)
    store = blobs.root()
    cache = store / "convert" / "cache"
    outside = tmp_path / "outside-cache"
    cache.rename(outside)
    cache.symlink_to(outside)
    entry = convert_cache.Entry(store, checksum, "asciidoc")
    hit, why = entry.read()
    assert hit is None and "not a directory" in why
    entry.discard()
    with pytest.raises(blobs.BlobError):
        blobs.forget(checksum, store=store)
    assert (outside / checksum / "asciidoc.entry").exists()
    assert convert_cache.summary(store)["entries"] == 0


def test_an_entry_that_cannot_be_opened_now_is_a_miss_and_is_kept(monkeypatch, fast, keyed,
                                                                 tmp_path) -> None:
    """Out of descriptors is the moment's problem, not the entry's."""
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    path = _entry(store, src)
    real_open = os.open

    def emfile(p, *a, **kw):
        if Path(p) == path:
            raise OSError(24, "Too many open files")
        return real_open(p, *a, **kw)

    entry = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    monkeypatch.setattr(os, "open", emfile)
    assert entry.read() == (None, None)
    monkeypatch.undo()
    assert path.exists()


@DOCLING
def test_each_cached_format_reads_nothing_beside_its_source(tmp_path) -> None:
    """The key is the source's bytes, so a cached format's reader must open no other file, with
    files beside it that it could reach for. LaTeX opens what it `\\input`s, which is why it is
    not cached."""
    d = tmp_path / "docs"
    d.mkdir()
    for name in ("body.tex", "chapter.adoc", "pic.png", "style.css", "frame.html", "other.txt"):
        (d / name).write_text("Culvert tide beta neighbour words.\n")
    files = _cached_formats(d)
    for fmt, (name, text) in {
            "html": ("a.html", '<link rel="stylesheet" href="style.css"><p>The meadow.</p>'
                               '<img src="pic.png"><iframe src="frame.html"></iframe>'),
            "asciidoc": ("a.adoc", "= Harbour\n\nThe meadow.\n\ninclude::chapter.adoc[]\n"),
            "latex": ("a.tex", "\\documentclass{article}\\begin{document}The meadow. "
                               "\\input{body}\\end{document}\n")}.items():
        (d / name).write_text(text)
        files[fmt] = d / name
    probe = textwrap.dedent('''
        import json, os, sys
        sys.path[:0] = [sys.argv[1]]
        opened = []

        def audit(event, args):
            # A relative name is resolved against the working folder at the open, as the open is.
            if event == "open" and isinstance(args[0], (str, bytes)):
                path = os.path.join(os.getcwd(), os.fsdecode(args[0]))
                if os.path.realpath(path).startswith(os.path.realpath(sys.argv[2]) + os.sep):
                    opened.append(os.path.basename(path))

        sys.addaudithook(audit)
        from substrate.extract import worker
        worker.preload()
        out = {}
        for fmt, path in json.loads(sys.argv[3]).items():
            opened.clear()
            reply = worker.convert_document({"v": 2, "id": 1, "type": "convert", "format": fmt,
                                             "path": path})
            out[fmt] = [reply["type"], sorted(set(opened))]
        # The control: a sibling opened by a relative name, from inside the folder, is seen.
        opened.clear()
        os.chdir(sys.argv[2])
        open("other.txt").close()
        out["control"] = sorted(set(opened))
        print(json.dumps(out))
    ''')
    got = _probe(probe, str(ROOT), str(d), json.dumps({f: str(p) for f, p in files.items()}))
    assert got.pop("control") == ["other.txt"]
    for fmt, (kind, opened) in got.items():
        assert kind == "converted", (fmt, kind)
        if fmt == "latex":
            assert "body.tex" in opened, opened
        else:
            assert opened == [files[fmt].name], (fmt, opened)


# ---------------------------------------------------------------- what the paused review found

def test_a_key_that_breaks_in_any_way_is_no_cache_and_a_warning(monkeypatch, fast,
                                                                tmp_path) -> None:
    """A broken distribution's metadata can raise anything: the cache is off, the file converts."""
    def broken():
        raise KeyError("Name")

    monkeypatch.setattr(convert_cache, "converter_versions", broken)
    spawned = _fake(monkeypatch, OK)
    src, store, log = _source(tmp_path), tmp_path / "store", []
    assert "harbour" in _ingest(src, store, log).markdown
    assert len(spawned) == 1 and not (store / "convert" / "cache").exists()
    assert any("off for this ingest" in line and "KeyError" in line for line in log), log
    # With no entry, no key is asked for; with one, whether it is stale cannot be told.
    assert convert_cache.summary(store)["stale"] == 0
    blobs._ensure(store, "convert", "cache", sha256_file(src))
    (blobs.convert_cache_dir(store, sha256_file(src)) / "asciidoc.entry").write_text("x")
    assert convert_cache.summary(store)["stale"] is None


@pytest.mark.parametrize("error", [ValueError("Out of range float values"),
                                   UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogate")])
def test_an_entry_that_cannot_be_written_never_costs_its_conversion(monkeypatch, fast, keyed,
                                                                    tmp_path, error) -> None:
    def write(self, reply):
        raise error

    monkeypatch.setattr(convert_cache.Entry, "write", write)
    _fake(monkeypatch, OK)
    src, log = _source(tmp_path), []
    conv = _ingest(src, tmp_path / "store", log)
    assert "harbour" in conv.markdown and conv.stats["convert_cache"] == "not stored"
    assert any("could not be kept" in line for line in log), log


def test_a_discard_keeps_a_good_entry_written_since_the_read(monkeypatch, fast, keyed,
                                                            tmp_path) -> None:
    """The read judged one file; a racing ingest replaced it with a good one before the discard."""
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    path = _entry(store, src)
    _spoil("garbage header", path)
    entry = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    assert entry.read()[1] is not None
    good = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    assert good.write({"markdown": "harbour meadow culvert", "pages": 1, "status": "SUCCESS",
                       "seconds": 0.1})
    assert entry.discard() is False and good.read()[0]["markdown"] == "harbour meadow culvert"


def test_a_folder_in_an_entry_s_place_is_discarded(monkeypatch, fast, keyed, tmp_path) -> None:
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    path = _entry(store, src)
    os.chmod(path, 0o600)
    path.unlink()
    path.mkdir(mode=0o700)
    (path / "inside").write_text("x")
    log: list[str] = []
    _ingest(src, store, log)
    assert any("was discarded: it is not a regular file" in line for line in log), log
    assert len(spawned) == 2 and path.is_file()


def test_a_folder_on_the_cache_s_path_that_cannot_be_listed_is_a_miss(monkeypatch, fast, keyed,
                                                                      tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)

    def denied(store_, path):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(blobs, "private_dirs", denied)
    assert convert_cache.Entry(store, sha256_file(src), "asciidoc").read() == (None, None)


def test_a_store_whose_state_cannot_be_read_still_has_a_summary(monkeypatch, fast, keyed,
                                                                tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)

    def unreadable(checksum, *, store=None):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(blobs, "state", unreadable)
    got = convert_cache.summary(store)
    # Never "original not stored" when nobody could tell: that advice is to `forget` it.
    assert got["entries"] == 1 and got["orphaned"] == []


def test_an_entry_of_another_layout_version_is_a_quiet_miss(monkeypatch, fast, keyed,
                                                           tmp_path) -> None:
    """What another engine version wrote is stale, not untrustworthy: no warning, and the next
    conversion replaces it."""
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    path = _entry(store, src)
    header, _, payload = path.read_bytes().partition(b"\n")
    h = json.loads(header)
    h["v"], h["layout"] = 2, "new"
    _rewrite(path, json.dumps(h).encode() + b"\n" + payload)
    log: list[str] = []
    _ingest(src, store, log)
    assert len(spawned) == 2 and not any("convert cache" in line for line in log), log
    assert json.loads(path.read_bytes().partition(b"\n")[0])["v"] == convert_cache.CACHE_VERSION


def test_a_temporary_file_names_no_checksum_and_forget_sweeps_a_left_one(monkeypatch, fast,
                                                                        keyed, tmp_path) -> None:
    """A record write cut short leaves its temporary file, which holds the record: `forget`, which
    no write can be in the middle of, removes it with the record."""
    _fake(monkeypatch, OK)
    checksum = _held(_source(tmp_path))
    store = blobs.root()
    q.write(store, checksum, fmt="asciidoc", models=False, docling="0.1", faults=["hang", "hang"])
    folder = blobs.convert_quarantine_path(store, checksum).parent
    left = folder / ".tmp-abcd1234"
    left.write_text(blobs.convert_quarantine_path(store, checksum).read_text())
    made = []
    real = blobs.tempfile.mkstemp
    monkeypatch.setattr(blobs.tempfile, "mkstemp",
                        lambda *a, **kw: (made.append(kw.get("prefix")), real(*a, **kw))[1])
    q.write(store, checksum, fmt="asciidoc", models=False, docling="0.1", faults=["hang", "hang"])
    assert made == [".tmp-"]
    blobs.forget(checksum, store=store)
    assert not left.exists() and not blobs.convert_quarantine_path(store, checksum).exists()


def test_a_record_write_waits_for_forget_s_lock(monkeypatch, tmp_path) -> None:
    """A record write takes the store's lock shared, so `forget`, which holds it alone, never
    sweeps a temporary file a write is still filling."""
    store = tmp_path / "store"
    blobs._ensure(store)
    waiting, done = threading.Event(), []
    real = blobs.locked

    def locked(s, *, exclusive):
        if not exclusive:
            waiting.set()
        return real(s, exclusive=exclusive)

    monkeypatch.setattr(blobs, "locked", locked)
    with real(store, exclusive=True):
        t = threading.Thread(target=lambda: done.append(q.write(
            store, "c" * 64, fmt="asciidoc", models=False, docling="0.1",
            faults=["hang", "hang"])))
        t.start()
        assert waiting.wait(60)
        assert not done and not (store / "convert" / "quarantine").exists()
    t.join(60)
    assert done and q.read(store, "c" * 64) is not None


# ---------------------------------------------------------------- the maintainer's decisions

FAULT = "hello(); request(); sys.exit(3)"


def test_a_forgotten_file_that_faults_again_is_quarantined_again(monkeypatch, fast, keyed,
                                                                 tmp_path) -> None:
    """`forget` removes the record; a later ingest that faults twice writes a new one, and the file
    is blocked until it is forgotten again or retried."""
    _fake(monkeypatch, FAULT)
    src = _source(tmp_path)
    checksum = sha256_file(src)
    store = blobs.root()
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and "is quarantined" in err, err
    blobs.forget(checksum, store=store)
    assert q.read(store, checksum) is None
    spawned = _fake(monkeypatch, FAULT)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and "is quarantined" in err and len(spawned) == 2, err
    assert q.read(store, checksum) is not None
    _no_spawn(monkeypatch)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and "--retry-quarantined" in err, err
    blobs.forget(checksum, store=store)
    assert q.read(store, checksum) is None


def test_a_reconvert_that_faults_leaves_the_entry_and_a_retry_reads_it(monkeypatch, fast, keyed,
                                                                       tmp_path) -> None:
    """A good entry; `--reconvert` faults twice and quarantines the file; a plain ingest is refused
    naming `--retry-quarantined`; that retry passes on the entry, with no worker."""
    _fake(monkeypatch, OK)
    src = _source(tmp_path)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0, err
    store = blobs.root()
    path = _entry(store, src)
    before = (path.read_bytes(), os.stat(path).st_ino)
    spawned = _fake(monkeypatch, FAULT)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out"), "--reconvert"])
    assert rc == 3 and "is quarantined" in err and len(spawned) == 2, err
    assert (path.read_bytes(), os.stat(path).st_ino) == before
    _no_spawn(monkeypatch)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 3 and "`substrate ingest --retry-quarantined` tries it again" in err, err
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out"), "--retry-quarantined"])
    assert rc == 0, err
    run = json.loads((tmp_path / "out" / "run.json").read_text())
    assert run["extract"]["convert_cache"] == "hit"
    assert q.read(store, sha256_file(src)) is None


# ---------------------------------------------------------------- what the crosscheck found

def test_the_key_reads_the_distributions_on_the_worker_s_path(monkeypatch, tmp_path) -> None:
    """The worker runs with `-E -s -P`: a distribution only the engine's own path holds, through
    PYTHONPATH or the working folder, is not one the worker imports, so it is not in the key."""
    shadow = tmp_path / "shadow"
    (shadow / "zz_cache_probe-9.9.dist-info").mkdir(parents=True)
    (shadow / "zz_cache_probe-9.9.dist-info" / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: zz-cache-probe\nVersion: 9.9\n")
    monkeypatch.syspath_prepend(str(shadow))
    # On the core job the `convert` extra is not installed, and no key is made without it.
    monkeypatch.setitem(convert.EXTRA_DISTRIBUTIONS, "convert", ())
    from importlib.metadata import distributions

    assert any(d.metadata["Name"] == "zz-cache-probe" for d in distributions())
    assert str(shadow) not in convert_cache.worker_path()
    assert "zz-cache-probe" not in convert_cache.converter_versions()


def test_the_worker_s_path_is_the_one_a_real_worker_has(monkeypatch, tmp_path) -> None:
    """A real `Worker`, started as every conversion starts one, writes the path it has once its
    boot code has set it; that is the path the key reads distributions over."""
    seen = tmp_path / "path.json"
    assert worker_client.BOOT.startswith(worker_client.SET_PATH)
    expected = convert_cache.worker_path()
    monkeypatch.setattr(worker_client, "BOOT", worker_client.SET_PATH + " import json; "
                        f"open({str(seen)!r}, 'w').write(json.dumps(sys.path))")
    monkeypatch.setattr(worker_client, "HELLO_SECONDS", 5)
    with pytest.raises(worker_client.WorkerUnavailable), worker_client.Worker(5) as w:
        w.start()
    assert tuple(json.loads(seen.read_text())) == expected


def test_an_entry_of_forgotten_bytes_is_never_served(monkeypatch, fast, keyed, tmp_path) -> None:
    """One that outlived its `forget`: written before an engine kept a cache, or left by a `forget`
    that failed part way. It is removed, and a worker converts."""
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    blobs._ensure(store, "tombstones")
    blobs.tombstone_path(store, sha256_file(src)).write_text("forgotten\n")
    log: list[str] = []
    _ingest(src, store, log)
    assert len(spawned) == 2 and not _entry(store, src).exists()
    assert any("was discarded: its bytes were forgotten" in line for line in log), log
    log.clear()
    _ingest(src, store, log)
    assert not any("convert cache" in line for line in log), log


def test_forget_sweeps_an_older_engine_s_record_temporary_file(monkeypatch, fast, keyed,
                                                              tmp_path) -> None:
    _fake(monkeypatch, OK)
    checksum = _held(_source(tmp_path))
    store = blobs.root()
    blobs._ensure(store, "convert", "quarantine")
    old = blobs.convert_quarantine_dir(store) / ".record-abcd1234"
    old.write_text("{}")
    blobs.forget(checksum, store=store)
    assert not old.exists()


def test_a_hit_that_fails_its_gate_never_says_it_was_used(monkeypatch, fast, keyed,
                                                          tmp_path) -> None:
    spawned = _fake(monkeypatch, OK)
    src = tmp_path / "survey.csv"
    src.write_text("harbour meadow culvert\n", "utf-8")
    store = tmp_path / "store"
    _ingest(src, store)
    entry = convert_cache.Entry(store, sha256_file(src), "csv")
    os.chmod(entry.path, 0o600)
    entry.path.unlink()
    entry.write({"markdown": "tide pool", "pages": 1, "status": "SUCCESS", "seconds": 0.1})
    log: list[str] = []
    _ingest(src, store, log)
    assert len(spawned) == 2 and not any("no worker started" in line for line in log), log


# ---------------------------------------------------------------- what the adversary found

def test_a_conversion_with_docling_s_models_is_not_served_without(monkeypatch, fast, keyed,
                                                                  tmp_path) -> None:
    from test_convert_worker import _models

    """One entry per format: each kind of ingest replaces the other's, and neither is served for
    the other."""
    spawned = _fake(monkeypatch, OK)
    src, store, models = _source(tmp_path), tmp_path / "store", _models(tmp_path)
    _ingest(src, store)
    assert _ingest(src, store, models=models).stats["convert_cache"] == "stored"
    assert _ingest(src, store, models=models).stats["convert_cache"] == "hit"
    assert _ingest(src, store).stats["convert_cache"] == "stored"
    assert _ingest(src, store).stats["convert_cache"] == "hit"
    assert len(spawned) == 3


def test_a_tombstone_folder_that_cannot_be_read_counts_as_forgotten(monkeypatch, fast, keyed,
                                                                    tmp_path) -> None:
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    real = os.lstat

    def lstat(path, *a, **kw):
        if Path(path).parent.name == "tombstones":
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **kw)

    monkeypatch.setattr(os, "lstat", lstat)
    conv = _ingest(src, store)
    assert len(spawned) == 2 and conv.stats["convert_cache"] == "not stored"


def test_status_counts_what_a_read_would_discard_and_a_left_temporary_file(monkeypatch, fast,
                                                                          keyed, tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    _spoil("garbage header", _entry(store, src))
    left = _entry(store, src).parent / ".tmp-abcd1234"
    left.write_text("harbour meadow culvert")
    got = convert_cache.summary(store)
    assert (got["entries"], got["stale"]) == (2, 2), got
    assert got["orphaned"] == [sha256_file(src)]


def test_any_failure_to_keep_a_conversion_never_costs_it(monkeypatch, fast, keyed,
                                                         tmp_path) -> None:
    def write(self, reply):
        raise TypeError("Object of type bytes is not JSON serializable")

    monkeypatch.setattr(convert_cache.Entry, "write", write)
    _fake(monkeypatch, OK)
    conv = _ingest(_source(tmp_path), tmp_path / "store")
    assert "harbour" in conv.markdown and conv.stats["convert_cache"] == "not stored"


def test_a_stop_while_the_key_is_made_stops_the_ingest_as_a_stop(monkeypatch, fast,
                                                                   tmp_path) -> None:
    def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(convert_cache, "converter_versions", interrupted)
    _no_spawn(monkeypatch)
    with pytest.raises(worker_client.Interrupted):
        _ingest(_source(tmp_path), tmp_path / "store")


# ---------------------------------------------------------------- what the confirming round found

def test_an_ingest_discards_a_bad_entry_without_waiting_on_itself(monkeypatch, fast, keyed,
                                                                  tmp_path) -> None:
    """Through `ingest`, which holds no store lock while it converts, so the discard's exclusive
    lock is free to take."""
    spawned = _fake(monkeypatch, OK)
    src = _source(tmp_path)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0, err
    _spoil("garbage header", _entry(blobs.root(), src))
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0 and len(spawned) == 2, err
    assert json.loads((tmp_path / "out" / "run.json").read_text())["extract"][
        "convert_cache"] == "stored"


def test_status_counts_as_stale_whatever_a_read_would_not_serve(monkeypatch, fast, keyed,
                                                                tmp_path) -> None:
    """Its parts match, but its text is a byte short: a read discards it, so it is stale."""
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    assert convert_cache.summary(store)["stale"] == 0
    _spoil("a byte less", _entry(store, src))
    assert convert_cache.summary(store)["stale"] == 1


def test_a_read_and_a_forget_are_never_interleaved(monkeypatch, fast, keyed, tmp_path) -> None:
    """A `forget` waits for a read in progress, and a read waits for a `forget`: the tombstone
    check and the read are one, under the store's lock."""
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    entry = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    waiting, got = threading.Event(), []
    real = blobs.locked

    def locked(s, *, exclusive):
        if not exclusive:
            waiting.set()
        return real(s, exclusive=exclusive)

    monkeypatch.setattr(blobs, "locked", locked)
    with real(store, exclusive=True):
        t = threading.Thread(target=lambda: got.append(entry.read()))
        t.start()
        assert waiting.wait(60)
        blobs._ensure(store, "tombstones")
        blobs.tombstone_path(store, sha256_file(src)).write_text("forgotten\n")
    t.join(60)
    assert got == [(None, "its bytes were forgotten")]


def test_a_discard_matches_the_file_and_not_only_its_inode(monkeypatch, fast, keyed,
                                                          tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    _spoil("garbage header", _entry(store, src))
    entry = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    assert entry.read()[1] is not None
    path = _entry(store, src)
    ino = os.stat(path).st_ino
    _rewrite(path, b"another file at the same inode, written since the read\n")
    assert os.stat(path).st_ino == ino
    assert entry.discard() is False and path.exists()


def test_an_engine_module_with_no_loader_makes_no_key(monkeypatch) -> None:
    import importlib.machinery
    import importlib.util

    spec = importlib.machinery.ModuleSpec("cache_loaderless_probe", None, origin="/somewhere.py")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: spec)
    monkeypatch.setattr(convert_cache, "WORKER_MODULES", ("cache_loaderless_probe",))
    with pytest.raises(convert_cache.Unkeyable, match="no loader"):
        convert_cache.code_digest()


# ---------------------------------------------------------------- the second review

def test_forget_removes_the_derived_data_when_only_the_blob_s_folder_sync_failed(
        monkeypatch, fast, keyed, tmp_path) -> None:
    _fake(monkeypatch, OK)
    checksum = _held(_source(tmp_path))
    store = blobs.root()
    q.write(store, checksum, fmt="asciidoc", models=False, docling="0.1", faults=["hang", "hang"])
    real = blobs._fsync_dir

    def fsync(folder):
        if folder == blobs.blob_path(store, checksum).parent:
            raise OSError(5, "Input/output error")
        return real(folder)

    monkeypatch.setattr(blobs, "_fsync_dir", fsync)
    with pytest.raises(blobs.BlobError, match="Input/output error"):
        blobs.forget(checksum, store=store)
    assert not blobs.blob_path(store, checksum).exists()
    assert not blobs.convert_cache_dir(store, checksum).exists()
    assert not blobs.convert_quarantine_path(store, checksum).exists()


def test_forget_reports_a_temporary_file_it_cannot_remove(monkeypatch, fast, keyed,
                                                         tmp_path) -> None:
    _fake(monkeypatch, OK)
    checksum = _held(_source(tmp_path))
    store = blobs.root()
    blobs._ensure(store, "convert", "quarantine")
    left = blobs.convert_quarantine_dir(store) / ".tmp-abcd1234"
    left.write_text("{}")
    real = Path.unlink

    def unlink(self, *a, **kw):
        if self == left:
            raise PermissionError(13, "Permission denied")
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(blobs.BlobError, match=r"\.tmp-abcd1234: Permission denied"):
        blobs.forget(checksum, store=store)


@pytest.mark.parametrize("name", ["note.md", "survey.pdf", "scan.png", "main.tex"])
def test_reconvert_is_refused_where_the_cache_does_not_apply(monkeypatch, fast, tmp_path,
                                                              name) -> None:
    """Before anything is read: no copy made, no worker started, nothing written."""
    from substrate.extract import snapshot

    src = tmp_path / name
    src.write_bytes(b"harbour meadow culvert\n")
    monkeypatch.setattr(snapshot, "snapshot", lambda *a: pytest.fail("the source was read"))
    _no_spawn(monkeypatch)
    out = tmp_path / "out"
    rc, err = _run_cli(["ingest", str(src), "--out", str(out), "--reconvert",
                        "--doc-class", "reference-frozen"])
    assert rc == 2 and "--reconvert applies only to the formats the conversion cache keeps" in err
    assert "docx, pptx, xlsx, html, csv, vtt, asciidoc, email, epub" in err and not out.exists()


def test_reconvert_with_markdown_named_by_md_is_refused(monkeypatch, fast, tmp_path) -> None:
    src = _source(tmp_path)
    rc, err = _run_cli(["ingest", "--md", str(src), "--out", str(tmp_path / "out"),
                        "--reconvert"])
    assert rc == 2 and "is read as markdown, which it does not keep" in err, err


def test_a_hit_is_never_served_by_an_engine_of_another_docling(monkeypatch, fast, keyed,
                                                               tmp_path) -> None:
    """The key holds the worker's docling; an engine whose own is another would label the hit
    with its own. A worker would refuse the mismatch at its hello, so the hit is refused too."""
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    monkeypatch.setattr(convert, "docling_version", lambda: "9.8")
    monkeypatch.setattr(convert_cache.Entry, "read", lambda self: pytest.fail("served"))
    with pytest.raises(worker_client.WorkerUnavailable, match="not the engine's 9.8"):
        _ingest(src, store)
    assert _entry(store, src).exists()


def test_a_regular_file_that_replaced_a_link_is_never_discarded(monkeypatch, fast, keyed,
                                                                tmp_path) -> None:
    """The open met a link (ELOOP), and by the `lstat` a good entry had replaced it."""
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    path = _entry(store, src)
    real = os.open

    def opening(p, flags, *a, **kw):
        if Path(p) == path:
            raise OSError(errno.ELOOP, "Too many levels of symbolic links")
        return real(p, flags, *a, **kw)

    entry = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    monkeypatch.setattr(os, "open", opening)
    assert entry.read() == (None, None)
    monkeypatch.undo()
    assert entry.discard() is False and path.exists()


def test_a_store_the_lock_refuses_is_a_miss_and_the_file_converts(monkeypatch, fast, keyed,
                                                                  tmp_path) -> None:
    spawned = _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)

    def refused(store_, *, exclusive):
        raise blobs.StoreConfigError(f"{store_} holds files but no marker")

    monkeypatch.setattr(blobs, "locked", refused)
    conv = _ingest(src, store)
    assert "harbour" in conv.markdown and len(spawned) == 2
    assert conv.stats["convert_cache"] == "not stored" and _entry(store, src).exists()


def test_an_unreadable_tombstone_state_blocks_the_entry_and_keeps_it(monkeypatch, fast, keyed,
                                                                     tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    real = os.lstat

    def lstat(path, *a, **kw):
        if Path(path).parent.name == "tombstones":
            raise PermissionError(13, "Permission denied")
        return real(path, *a, **kw)

    entry = convert_cache.Entry(store, sha256_file(src), "asciidoc")
    before = _entry(store, src).read_bytes()
    monkeypatch.setattr(os, "lstat", lstat)
    assert entry.read() == (None, None) and entry.discard() is False
    assert entry.write({"markdown": "tide pool", "pages": 1, "status": "SUCCESS",
                        "seconds": 0.1}) is False
    assert _entry(store, src).read_bytes() == before
    # One a read would refuse is kept too, while no tombstone is known.
    os.chmod(_entry(store, src), 0o444)
    assert entry.read() == (None, None) and entry.discard() is False
    monkeypatch.undo()
    assert _entry(store, src).exists()


def test_status_makes_no_key_where_there_is_no_entry(monkeypatch, tmp_path) -> None:
    store = tmp_path / "store"
    blobs._ensure(store)
    monkeypatch.setattr(convert_cache, "converter_parts", lambda: pytest.fail("a key was made"))
    assert convert_cache.summary(store) == {"entries": 0, "bytes": 0, "stale": 0, "orphaned": [],
                                            "unread": []}


def test_status_says_which_folders_it_could_not_read(monkeypatch, fast, keyed, tmp_path) -> None:
    _fake(monkeypatch, OK)
    src = _source(tmp_path)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0, err
    folder = blobs.convert_cache_dir(blobs.root(), sha256_file(src))
    real = os.listdir

    def listdir(path="."):
        if Path(path) == folder:
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    got = convert_cache.summary(blobs.root())
    assert got["unread"] == [str(folder)] and got["entries"] == 0
    rc, err = _run_cli(["blobs", "status", "--registry", str(tmp_path / "scopes.toml")])
    assert rc == 0 and f"{folder} could not be read" in err, err


def test_a_blocked_file_makes_no_key(monkeypatch, fast, keyed, tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    q.write(store, sha256_file(src), fmt="asciidoc", models=False, docling="9.9",
            faults=["crash", "crash"])
    monkeypatch.setattr(convert, "_entry", lambda *a: pytest.fail("a key was made"))
    with pytest.raises(convert.Quarantined):
        _ingest(src, store)


def test_a_reconversion_is_kept_even_when_the_ingest_then_refuses(monkeypatch, fast, keyed,
                                                                  tmp_path) -> None:
    """The maintainer's decision: an entry is a conversion that passed its gates, committed when
    the conversion is accepted, and an ingest refused afterwards for another reason does not
    take it back."""
    from substrate.markdown import ingest
    from substrate.spine import SpineError

    _fake(monkeypatch, OK)
    src = _source(tmp_path)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out")])
    assert rc == 0, err
    _fake(monkeypatch, "hello(); converted(request(), 'harbour meadow culvert, again'); bye()")

    def refusing(*a, **kw):
        raise SpineError("the note's spine is refused")

    monkeypatch.setattr(ingest, "ingest_markdown", refusing)
    rc, err = _run_cli(["ingest", str(src), "--out", str(tmp_path / "out"), "--reconvert"])
    assert rc == 3 and "FATAL (spine)" in err, err
    entry = convert_cache.Entry(blobs.root(), sha256_file(src), "asciidoc")
    assert "again" in entry.read()[0]["markdown"]


# ---------------------------------------------------------------- the second review's crosscheck

def test_the_key_s_path_is_asked_whatever_a_test_does_to_the_worker_s_launch(monkeypatch) -> None:
    """The worker tests replace `_command` with scripted workers; the probe must not go through
    it, or each ingest's key would take one of their spawns."""
    monkeypatch.setattr(convert_cache, "_WORKER_PATH", [])
    monkeypatch.setattr(worker_client, "_command", lambda *a: pytest.fail("the probe used it"))
    assert str(worker_client.package_root()) == convert_cache.worker_path()[0]


def test_a_probe_that_ran_and_gave_no_path_is_asked_once(monkeypatch) -> None:
    import subprocess as sp

    monkeypatch.setattr(convert_cache, "_WORKER_PATH", [])
    asked = []

    def run(*a, **kw):
        asked.append(kw)
        return sp.CompletedProcess(a[0], 1, "", "boom")

    monkeypatch.setattr(sp, "run", run)
    raised = []
    for _ in range(3):
        with pytest.raises(convert_cache.Unkeyable) as e:
            convert_cache.worker_path()
        raised.append(e.value)
    assert len(asked) == 1 and len({id(r) for r in raised}) == 3
    # Started as a worker is: its own folder, nothing on its stdin.
    assert asked[0]["stdin"] is sp.DEVNULL and asked[0]["cwd"] != os.getcwd()


def test_a_probe_that_could_not_run_is_asked_again(monkeypatch) -> None:
    """A timeout or no process is the moment's: kept, it would turn the cache off for the rest of
    a long-running engine."""
    import subprocess as sp

    monkeypatch.setattr(convert_cache, "_WORKER_PATH", [])
    asked = []
    real = sp.run

    def run(*a, **kw):
        asked.append(kw)
        if len(asked) == 1:
            raise sp.TimeoutExpired(a[0], 60)
        return real(*a, **kw)

    monkeypatch.setattr(sp, "run", run)
    with pytest.raises(convert_cache.Unkeyable, match="cannot be read now"):
        convert_cache.worker_path()
    assert convert_cache.worker_path()[0] == str(worker_client.package_root())
    assert len(asked) == 2


def test_status_counts_an_entry_of_another_docling_as_stale(monkeypatch, fast, keyed,
                                                            tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    assert convert_cache.summary(store)["stale"] == 0
    monkeypatch.setattr(convert, "docling_version", lambda: "9.8")
    assert convert_cache.summary(store)["stale"] == 1


def test_status_counts_on_an_engine_with_no_docling(monkeypatch, fast, keyed, tmp_path) -> None:
    from importlib.metadata import PackageNotFoundError

    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)

    def missing():
        raise PackageNotFoundError("docling-slim")

    monkeypatch.setattr(convert, "docling_version", missing)
    got = convert_cache.summary(store)
    assert (got["entries"], got["stale"]) == (1, 1)


def test_a_probe_stopped_by_a_signal_is_asked_again(monkeypatch) -> None:
    import subprocess as sp

    monkeypatch.setattr(convert_cache, "_WORKER_PATH", [])
    asked = []
    real = sp.run

    def run(*a, **kw):
        asked.append(kw)
        return sp.CompletedProcess(a[0], -9, "", "") if len(asked) == 1 else real(*a, **kw)

    monkeypatch.setattr(sp, "run", run)
    with pytest.raises(convert_cache.Unkeyable, match="stopped by signal 9"):
        convert_cache.worker_path()
    assert convert_cache.worker_path()[0] == str(worker_client.package_root())


def test_a_folder_a_forget_removed_meanwhile_is_not_reported_unread(monkeypatch, fast, keyed,
                                                                    tmp_path) -> None:
    _fake(monkeypatch, OK)
    src, store = _source(tmp_path), tmp_path / "store"
    _ingest(src, store)
    folder = blobs.convert_cache_dir(store, sha256_file(src))
    real = os.listdir

    def listdir(path="."):
        if Path(path) == folder:
            raise FileNotFoundError(2, "No such file or directory")
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    assert convert_cache.summary(store)["unread"] == []
