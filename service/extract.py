"""Page-text extraction for the stored pages (what `get_page_content` returns).

PageIndex extracts page text with PyPDF2, which drops special glyphs: in a LaTeX analysis note
"(1.29 ± 0.13 ± 0.10)x10^-5" comes out as "(1.290.130:10)10 5". For documents where numbers matter
(internal notes) we use pymupdf4llm instead, which keeps ±, ×, exponents and table structure.
The tree is still built by PageIndex from the PDF itself; only the stored page text changes.
Exactly one string per PDF page is required so tree page ranges stay valid.
"""
from __future__ import annotations

import contextlib
import contextvars
import re
import warnings
from pathlib import Path
from typing import Callable

_EXTRACTOR: contextvars.ContextVar[str] = contextvars.ContextVar("treeref_extractor",
                                                                  default="pypdf2")
NAME = "pymupdf4llm"
_SURROGATES = re.compile("[\ud800-\udfff]")
# pymupdf4llm italicises each math glyph separately ("0_._10", "_±_"): drop the markers
_GLYPH_EMPH = re.compile(r"_([±×−→←≈≤≥∼.,/()+\-])_")


def clean(text: str) -> str:
    return _GLYPH_EMPH.sub(r"\1", _SURROGATES.sub("", text))


def markdown_pages(pdf: str | Path) -> list[str]:
    """One markdown string per page (empty string for an unreadable page)."""
    import pymupdf4llm

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        chunks = pymupdf4llm.to_markdown(str(pdf), page_chunks=True, show_progress=False)
    return [clean(c.get("text") or "") for c in chunks]


@contextlib.contextmanager
def use(extractor: str):
    """Select the extractor ('pypdf2' | 'pymupdf4llm') for submits made in this thread."""
    token = _EXTRACTOR.set(extractor)
    try:
        yield
    finally:
        _EXTRACTOR.reset(token)


def install(client) -> None:
    """Route the local client's page extraction through `use()`. Idempotent. Falls back to the
    PageIndex default if the markdown extractor fails or returns the wrong number of pages."""
    api = getattr(client, "_api", None)
    if api is None or getattr(api, "_treeref_extract_installed", False):
        return
    original: Callable[[str], list[str]] = api._extract_page_texts

    def extract(file_path: str) -> list[str]:
        base = original(file_path)
        if _EXTRACTOR.get() != NAME:
            return base
        try:
            md = markdown_pages(file_path)
        except Exception:
            return base
        if len(md) != len(base):
            return base
        # a page the markdown extractor left empty keeps the PyPDF2 text
        return [m if m.strip() else b for m, b in zip(md, base)]

    api._extract_page_texts = extract
    api._treeref_extract_installed = True
