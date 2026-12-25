#!/usr/bin/env python3
"""
Regression tests covering Room 1 (Extraction) bug fixes:
1. EPUB URL-encoded and '../' relative manifest/nav hrefs.
2. ExtractionEngine rejects unsupported formats before creating project directories.
3. ExtractionEngine refreshes archived raw source copy when SHA-256 changes.
4. ForensicPDFEngine fails loudly on encrypted PDFs.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from audiobook_factory.extraction.engine import ExtractionEngine, compute_sha256
from audiobook_factory.extraction.parsers.epub import ForensicEPUBParser, _resolve_epub_href
from audiobook_factory.extraction.parsers.pdf.forensic_engine import ForensicPDFEngine


def test_resolve_epub_href_url_decoded_and_normalized():
    assert _resolve_epub_href("OEBPS/toc", "../Text/Chapter%201.xhtml#ch1") == "OEBPS/Text/Chapter 1.xhtml#ch1"
    assert _resolve_epub_href("OEBPS", "OEBPS/Text/ch1.xhtml") == "OEBPS/Text/ch1.xhtml"
    assert _resolve_epub_href("", "/Text/Part%20Two.xhtml") == "Text/Part Two.xhtml"


def test_epub_parser_handles_url_encoded_and_parent_relative_nav(tmp_path: Path):
    epub_path = tmp_path / "encoded_book.epub"
    container_xml = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>"""
    opf_xml = """<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:title>Encoded Book</dc:title>
    <dc:creator>Test Author</dc:creator>
  </metadata>
  <manifest>
    <item id="nav" href="toc/nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="ch1" href="Text/Chapter%201.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine>
    <itemref idref="ch1"/>
  </spine>
</package>"""
    nav_xhtml = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<body>
  <nav epub:type="toc">
    <ol>
      <li><a href="../Text/Chapter%201.xhtml">Chapter 1: Harbor Lights</a></li>
    </ol>
  </nav>
</body>
</html>"""
    ch1_xhtml = """<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<body>
  <h1>Chapter 1: Harbor Lights</h1>
  <p>The lantern flickered across the wet stone pier while the fishing boats returned from the outer reef before midnight. Sailors tied heavy hemp ropes to the iron bollards and walked slowly toward the warm harbor inn.</p>
  <p>Inside the watchtower, old Marcus carefully updated the brass barometer reading and logged the shifting northern wind for the morning crew. Everything in the quiet port village smelled of brine, coal smoke, and fresh pine resin.</p>
</body>
</html>"""
    with zipfile.ZipFile(epub_path, "w") as zf:
        zf.writestr("META-INF/container.xml", container_xml)
        zf.writestr("OEBPS/content.opf", opf_xml)
        zf.writestr("OEBPS/toc/nav.xhtml", nav_xhtml)
        zf.writestr("OEBPS/Text/Chapter 1.xhtml", ch1_xhtml)

    book, _ = ForensicEPUBParser(epub_path).parse()
    assert len(book.chapters) == 1
    assert book.chapters[0].title == "Chapter 1: Harbor Lights"
    assert book.chapters[0].words >= 55
    assert "Harbor" in book.chapters[0].title


def test_engine_rejects_unsupported_extension_without_creating_dir(tmp_path: Path):
    bad_file = tmp_path / "notes.docx"
    bad_file.write_text("dummy", encoding="utf-8")
    out_dir = tmp_path / "projects"

    with pytest.raises(ValueError, match="Unsupported file format"):
        ExtractionEngine.extract(bad_file, out_dir, quiet=True)

    assert not out_dir.exists()


def test_engine_refreshes_raw_copy_when_source_changes(tmp_path: Path):
    src = tmp_path / "evolving.txt"
    out_dir = tmp_path / "projects"
    v1 = "# Chapter 1\n\n" + " ".join(["alpha"] * 60)
    v2 = "# Chapter 1\n\n" + " ".join(["beta"] * 65)

    src.write_text(v1, encoding="utf-8")
    ExtractionEngine.extract(src, out_dir, quiet=True)
    raw_copy = out_dir / "evolving" / "raw" / "source_original.txt"
    assert compute_sha256(raw_copy) == compute_sha256(src)

    src.write_text(v2, encoding="utf-8")
    ExtractionEngine.extract(src, out_dir, quiet=True)
    manifest = json.loads((out_dir / "evolving" / "raw" / "source_manifest.json").read_text(encoding="utf-8"))
    assert compute_sha256(raw_copy) == compute_sha256(src)
    assert manifest["sha256"] == compute_sha256(src)


def test_pdf_engine_fails_loudly_on_encrypted_pdf(tmp_path: Path):
    pdf_path = tmp_path / "locked.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%%EOF\n")
    fake_reader = MagicMock()
    fake_reader.is_encrypted = True

    with patch("pypdf.PdfReader", return_value=fake_reader):
        engine = ForensicPDFEngine(pdf_path, escalation_engine=None)
        with pytest.raises(ValueError, match="encrypted"):
            engine.extract_pages()
