"""A --pages range past the last PDF page is a usage error, not a refused document."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("fcntl", reason="substrate's CLI imports fcntl; ingest runs on POSIX")

import pypdfium2 as pdfium  # noqa: E402

from substrate import cli  # noqa: E402


def _two_page_pdf(path: Path) -> Path:
    pdf = pdfium.PdfDocument.new()
    pdf.new_page(200, 200)
    pdf.new_page(200, 200)
    pdf.save(str(path))
    pdf.close()
    return path


def test_unreadable_pdf_with_pages_is_a_read_error(tmp_path, capsys):
    pdf = tmp_path / "not-a-pdf.pdf"
    pdf.write_bytes(b"this is not a PDF")
    out_dir = tmp_path / "out"
    args = argparse.Namespace(pages="1-2", out=str(out_dir), doc_class="reference-frozen")
    snap = SimpleNamespace(path=pdf)

    code = cli._ingest_pdf(args, pdf, None, snap)

    assert code == 2
    assert "FATAL (read)" in capsys.readouterr().err
    assert not out_dir.exists()


@pytest.mark.parametrize("with_models", [False, True])
def test_pages_past_the_last_page_is_exit_2_before_any_output(tmp_path, capsys, with_models):
    pdf = _two_page_pdf(tmp_path / "two-pages.pdf")
    out_dir = tmp_path / "out"
    models = tmp_path / "models" if with_models else None
    args = argparse.Namespace(pages="5-6", out=str(out_dir), doc_class="reference-frozen")
    snap = SimpleNamespace(path=pdf)

    code = cli._ingest_pdf(args, pdf, models, snap)

    assert code == 2
    err = capsys.readouterr().err
    assert "--pages starts at page 5" in err
    assert "2 pages" in err
    assert "class policy" not in err
    assert not out_dir.exists()
