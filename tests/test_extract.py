import pymupdf
import pytest

from service import extract


@pytest.fixture
def pdf(tmp_path):
    doc = pymupdf.open()
    for i in range(3):
        page = doc.new_page()
        page.insert_text((72, 100), f"Result {i}: (1.29 ± 0.13) × 10")
    path = tmp_path / "t.pdf"
    doc.save(path)
    return path


def test_markdown_pages_one_per_page_and_keeps_symbols(pdf):
    pages = extract.markdown_pages(pdf)
    assert len(pages) == 3
    assert "±" in pages[0] and "Result 1" in pages[1]


class FakeApi:
    @staticmethod
    def _extract_page_texts(path):
        return ["pypdf", "pypdf", "pypdf"]


class FakeClient:
    def __init__(self):
        self._api = FakeApi()


def test_install_dispatches_by_context_and_falls_back(pdf, monkeypatch):
    c = FakeClient()
    extract.install(c)
    extract.install(c)                                    # idempotent
    assert c._api._extract_page_texts(str(pdf)) == ["pypdf"] * 3
    with extract.use(extract.NAME):
        out = c._api._extract_page_texts(str(pdf))
        assert "±" in out[0]
        monkeypatch.setattr(extract, "markdown_pages", lambda p: ["only one"])
        assert c._api._extract_page_texts(str(pdf)) == ["pypdf"] * 3   # page-count mismatch
        monkeypatch.setattr(extract, "markdown_pages", lambda p: 1 / 0)
        assert c._api._extract_page_texts(str(pdf)) == ["pypdf"] * 3   # extractor error
    assert c._api._extract_page_texts(str(pdf)) == ["pypdf"] * 3       # context restored


def test_clean_removes_per_glyph_emphasis():
    raw = "|(1.29 _±_ 0.13 _±_0_._10)_×_10<sup>_−_5</sup>|"
    assert extract.clean(raw) == "|(1.29 ± 0.13 ±0.10)×10<sup>−5</sup>|"
