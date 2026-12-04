from pathlib import Path

import pytest

from service import trim

BODY = "We measure the Higgs boson invisible branching ratio using the full dataset. " * 40
NAMES = " ".join(f"A. Person {i % 90 + 1}a, B.C. De Other {i % 90 + 1}," for i in range(80))
AFFILS = " ".join(f"{i + 1} (a) Department of Physics, University of Town{i}; (b) LAPP, Annecy; Country"
                  for i in range(60))
MIXED = "[54] G. Cowan, K. Cranmer, Eur. Phys. J. C 71 (2011) 1554. " * 10 + NAMES[:600]


def test_body_scores_zero_names_score_high():
    assert trim.page_score(BODY) == 0.0
    assert trim.page_score(NAMES) > 10
    assert trim.page_score(AFFILS) > 1
    assert trim.page_score("") == 0.0


def test_no_author_list():
    assert trim.find_author_pages([BODY] * 12) is None


def test_trailing_author_list_with_affiliations_tail():
    pages = [BODY] * 7 + [NAMES] * 5 + [AFFILS] * 3
    assert trim.find_author_pages(pages) == (8, 7)  # pure name page 8 is dropped too


def test_mixed_boundary_page_is_kept():
    pages = [BODY] * 6 + [MIXED] + [NAMES] * 6
    first, keep = trim.find_author_pages(pages)
    assert first == 7 and keep == 7  # boundary page 7 (references + first names) stays


def test_never_starts_on_first_page_and_needs_two_pages():
    assert trim.find_author_pages([NAMES] * 5) is None            # all names: not a paper body
    assert trim.find_author_pages([BODY] * 5 + [NAMES]) is None   # single trailing page: leave it


def test_body_page_after_names_means_not_trailing():
    # an author-like page followed by body text is NOT a trailing run
    assert trim.find_author_pages([BODY, BODY, NAMES, BODY, BODY]) is None


def make_pdf(path: Path, n: int) -> None:
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument.new()
    for _ in range(n):
        doc.new_page(200, 200)
    doc.save(str(path))
    doc.close()


def test_write_subset_keeps_leading_pages(tmp_path):
    import pypdfium2 as pdfium
    src = tmp_path / "a.pdf"
    make_pdf(src, 6)
    out = tmp_path / "w" / "a.pdf"
    trim.write_subset(src, out, 4)
    assert len(pdfium.PdfDocument(str(out))) == 4
    assert not out.with_suffix(".part").exists()


def test_analyse_untouched_when_nothing_to_trim(tmp_path):
    src = tmp_path / "a.pdf"
    make_pdf(src, 3)  # blank pages -> no text -> no author list
    assert trim.analyse(src) == (None, {})


REAL = Path(__file__).resolve().parent.parent / "pdfs/inspire/2626403_2301.10731.pdf"


@pytest.mark.skipif(not REAL.exists(), reason="real ATLAS paper not downloaded")
def test_real_atlas_paper():
    keep, meta = trim.analyse(REAL)
    assert keep == 8
    assert meta["indexed_pages"] == "1-8 of 19"
    assert meta["trimmed"] == "author list (pages 9-19)"
