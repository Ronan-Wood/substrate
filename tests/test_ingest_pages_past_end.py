"""A --pages range past the last PDF page is a usage error, not a refused document."""

from __future__ import annotations

import contextlib
import io
from pathlib import Path

import pypdfium2 as pdfium
import pytest

from substrate import cli, paths


def _two_page_pdf(path: Path) -> Path:
    pdf = pdfium.PdfDocument.new()
    pdf.new_page(200, 200)
    pdf.new_page(200, 200)
    pdf.save(str(path))
    pdf.close()
    return path


def _models(root: Path) -> Path:
    for name in (paths.LAYOUT_MODELS, paths.TABLE_MODELS):
        (root / name).mkdir(parents=True)
    return root


def _ingest(*argv: str) -> tuple[int, str]:
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        code = cli.main(["ingest", *argv, "--doc-class", "reference-frozen"])
    return code, err.getvalue()


@pytest.mark.parametrize("with_models", [False, True])
def test_pages_past_the_last_page_is_exit_2_before_any_output(tmp_path, with_models):
    pdf = _two_page_pdf(tmp_path / "two-pages.pdf")
    out_dir = tmp_path / "out"
    models = ["--docling-models", str(_models(tmp_path / "models"))] if with_models else []

    code, err = _ingest(str(pdf), "--out", str(out_dir), "--pages", "5-6", *models)

    assert code == 2, err
    assert "--pages starts at page 5" in err and "2 pages" in err
    assert not out_dir.exists()


def test_an_unreadable_pdf_with_pages_is_a_read_error(tmp_path):
    pdf = tmp_path / "not-a-pdf.pdf"
    pdf.write_bytes(b"this is not a PDF")
    out_dir = tmp_path / "out"

    code, err = _ingest(str(pdf), "--out", str(out_dir), "--pages", "1-2")

    assert code == 2, err
    assert "FATAL (read)" in err
    assert not out_dir.exists()
