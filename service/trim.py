"""Detect and drop a trailing collaboration author list before indexing.

Large HEP collaboration papers end with several pages of names and affiliations.
They carry no physics, but indexing sends them to the LLM and they pollute
search results. Only *trailing* pages are removed, so every remaining page keeps
its number in the original PDF and citations stay valid.

Deterministic, local, no LLM.
"""
from __future__ import annotations

import re
import statistics
from pathlib import Path
from typing import Optional, Sequence

TRIM_VERSION = 1  # bump when the rule changes: it is part of the stored metadata

# "G. Bella151", "M.J. Da Cunha Sargedas De Sousa 62a": initials + surname(s) + affiliation number
_NAME = re.compile(
    r"\b[A-Z]\.(?:\s?[A-Z]\.)*(?:\s?[A-Z][A-Za-z'\u2019\u00c0-\u017f-]+){1,4}\s?\d{1,3}[a-z]?\b")
# run-in affiliations: "3 (a) Department of Physics...; 4 LAPP, Univ. Savoie...; 5 APC, ..."
_AFFIL = re.compile(
    r"\b\d{1,3}\s?(?:\([a-z]\)\s?)?(?:Departments?|Dept|Institut[e]?|Universit\w*|Laborator\w*|"
    r"School|Division|Faculty|Cent(?:re|er)|INFN|CERN|Physics|[A-Z]{3,}\b)")

START_SCORE = 10.0   # hits per 100 words on the first author-list page
TAIL_SCORE = 1.0     # every later page must still look like a name/affiliation list
BODY_MAX = 1.0       # every earlier page must look like body text (verified papers: <= 0.5)
MIXED_RATIO = 0.8    # boundary page below this fraction of the list's median is mixed (refs + names)


def page_score(text: str) -> float:
    """Name and affiliation hits per 100 words."""
    words = len(text.split())
    if words == 0:
        return 0.0
    return (len(_NAME.findall(text)) + len(_AFFIL.findall(text))) / words * 100


def find_author_pages(texts: Sequence[str]) -> Optional[tuple[int, int]]:
    """Return (first_author_page, last_body_page_to_keep), 1-based, or None.

    The author list is the first page scoring >= START_SCORE such that every earlier
    page looks like body text (< BODY_MAX) and every later page still scores
    >= TAIL_SCORE, running to the end of the document (>= 2 pages, never starting
    on page 1). A boundary page that is mixed with references (score well below
    the rest of the list) is kept.
    """
    scores = [page_score(t) for t in texts]
    n = len(scores)
    for i in range(1, n - 1):                      # i is 0-based; never page 1, needs >= 2 pages
        if scores[i] < START_SCORE:
            continue
        head, tail = scores[:i], scores[i + 1:]
        if all(s < BODY_MAX for s in head) and all(s >= TAIL_SCORE for s in tail):
            mixed = scores[i] < MIXED_RATIO * statistics.median(tail)
            keep = i + 1 if mixed else i           # 1-based last page to keep
            return i + 1, keep
    return None


def pdf_texts(pdf: Path) -> list[str]:
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(pdf))
    try:
        return [doc[i].get_textpage().get_text_range() for i in range(len(doc))]
    finally:
        doc.close()


def write_subset(src: Path, dst: Path, keep_pages: int) -> None:
    """Write the first `keep_pages` pages of src to dst (atomic)."""
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(src))
    new = pdfium.PdfDocument.new()
    try:
        new.import_pages(doc, list(range(keep_pages)))
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_suffix(".part")
        new.save(str(tmp))
        tmp.replace(dst)
    finally:
        new.close()
        doc.close()


def analyse(pdf: Path) -> tuple[Optional[int], dict]:
    """Decide what to trim without writing anything.
    Returns (pages_to_keep or None, trim_metadata)."""
    texts = pdf_texts(pdf)
    found = find_author_pages(texts)
    total = len(texts)
    if not found or found[1] >= total:
        return None, {}
    keep = found[1]
    return keep, {
        "indexed_pages": f"1-{keep} of {total}",
        "trimmed": f"author list (pages {keep + 1}-{total})",
        "trim_version": TRIM_VERSION,
    }


def materialize(pdf: Path, keep: int, workdir: Path) -> Path:
    """Write the trimmed copy, keeping the original file name (document names must stay stable)."""
    out = workdir / pdf.name
    write_subset(pdf, out, keep)
    return out
