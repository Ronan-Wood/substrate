"""``ingest --pages`` is PDF only: every other arm refuses it before reading the source."""

from __future__ import annotations

import contextlib
import io

import pytest

pytest.importorskip("fcntl", reason="substrate's CLI imports fcntl; ingest runs on POSIX")

from substrate import cli  # noqa: E402


def _ingest(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["ingest", *argv])
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize(
    ("filename", "token"),
    [("note.md", "markdown"), ("note.txt", "text"), ("slide.docx", "docx")],
)
def test_pages_is_refused_before_reading_a_non_pdf_source(tmp_path, filename, token):
    src = tmp_path / filename
    src.write_text("a body that must not be ingested", encoding="utf-8")
    out_dir = tmp_path / "out"

    code, _stdout, stderr = _ingest(str(src), "--out", str(out_dir), "--pages", "1-2")

    assert code == 2
    assert "--pages is PDF only" in stderr
    assert token in stderr
    assert not out_dir.exists()


def test_an_empty_pages_value_is_refused_too(tmp_path):
    src = tmp_path / "note.md"
    src.write_text("a body that must not be ingested", encoding="utf-8")

    code, _stdout, stderr = _ingest(str(src), "--out", str(tmp_path / "out"), "--pages", "")

    assert code == 2
    assert "--pages is PDF only" in stderr
