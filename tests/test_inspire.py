import pytest

from service import catalog, inspire

PAPER = {
    "control_number": 2626403,
    "titles": [{"source": "Elsevier", "title": "Combination of searches for invisible Higgs decays"},
               {"source": "arXiv", "title": "Combination of searches for invisible decays of the Higgs boson"}],
    "abstracts": [{"value": "A combination of searches for invisible decays."}],
    "arxiv_eprints": [{"value": "2301.10731", "categories": ["hep-ex"]}],
    "document_type": ["article"],
    "collaborations": [{"value": "ATLAS"}],
    "earliest_date": "2023-01-25",
    "citation_count": 297,
    "number_of_pages": 19,
    "documents": [{"fulltext": True, "key": "k1", "url": "https://inspirehep.net/files/k1"}],
    "inspire_categories": [{"term": "Experiment-HEP"}],
    "report_numbers": [{"value": "CERN-EP-2022-278"}],
    "dois": [{"value": "10.1016/j.x"}],
    "keywords": [{"value": "Higgs"}],
}
NOTE = {
    "control_number": 2646683,
    "titles": [{"title": "Search for a SM-like Higgs boson 70-110 GeV"}],
    "document_type": ["note"],
    "collaborations": [{"value": "CMS"}],
    "earliest_date": "2023",
    "report_numbers": [{"value": "CMS-PAS-HIG-20-002"}],
    "documents": [{"url": "https://inspirehep.net/files/a"}, {"url": "https://inspirehep.net/files/b"}],
}
NO_PDF = {"control_number": 1, "titles": [{"title": "t"}], "document_type": ["article"]}


def test_build_query_matches_verified_syntax():
    q = inspire.build_query(collaboration="ATLAS", year_from=2022, year_to=2024,
                            topic="higgs, higgs boson", kinds=("paper",),
                            category="Experiment-HEP", min_citations=50)
    assert q == ('collaboration:ATLAS and date 2022->2024 and t higgs and t "higgs boson" '
                 "and tc p and inspire_categories.term:Experiment-HEP and topcite 50+")


def test_build_query_kinds_and_single_year():
    q = inspire.build_query(collaboration="CMS", year_from=2023, year_to=2023,
                            kinds=("paper", "note"))
    assert q == "collaboration:CMS and date 2023 and (tc p or tc note)"


def test_build_query_rejects_empty_and_bad_kind():
    with pytest.raises(ValueError):
        inspire.build_query(kinds=())
    with pytest.raises(ValueError):
        inspire.build_query(collaboration="ATLAS", kinds=("blog",))


def test_to_metadata_paper():
    m = inspire.to_metadata(PAPER, "2026-12-03")
    assert m["kind"] == "paper" and m["experiment"] == "ATLAS" and m["year"] == 2023
    assert m["title"].startswith("Combination of searches for invisible decays")  # arXiv title
    assert m["arxiv_id"] == "2301.10731" and m["inspire_id"] == 2626403
    assert {"higgs", "experiment-hep"} <= set(m["tags"])
    assert "abstract" not in m  # bulky text stays out of PageIndex metadata


def test_to_metadata_note_has_no_arxiv():
    m = inspire.to_metadata(NOTE, "2026-12-03")
    assert m["kind"] == "note" and "arxiv_id" not in m
    assert m["report_numbers"] == ["CMS-PAS-HIG-20-002"] and m["year"] == 2023


def test_pdf_candidates_paper_prefers_fulltext_then_arxiv():
    assert inspire.pdf_candidates(PAPER) == [
        "https://inspirehep.net/files/k1", "https://arxiv.org/pdf/2301.10731"]
    assert len(inspire.pdf_candidates(NOTE)) == 2
    assert inspire.pdf_candidates(NO_PDF) == []


def test_file_stem_is_safe_and_unique():
    assert inspire.file_stem(PAPER) == "2626403_2301.10731"
    assert inspire.file_stem(NOTE) == "2646683_CMS-PAS-HIG-20-002"
    assert inspire.file_stem({"control_number": 9}) == "9_doc"


def test_fetch_pdf_keeps_largest_valid_pdf_for_notes(tmp_path, monkeypatch):
    blobs = {"https://inspirehep.net/files/a": b"%PDF-small",
             "https://inspirehep.net/files/b": b"%PDF-" + b"x" * 100}
    monkeypatch.setattr(inspire, "_download", lambda url: blobs.get(url))
    dest = tmp_path / "n.pdf"
    assert inspire.fetch_pdf(NOTE, dest)
    assert dest.read_bytes() == blobs["https://inspirehep.net/files/b"]


def test_fetch_pdf_fails_cleanly(tmp_path, monkeypatch):
    monkeypatch.setattr(inspire, "_download", lambda url: None)
    assert not inspire.fetch_pdf(PAPER, tmp_path / "p.pdf")
    assert not (tmp_path / "p.pdf").exists()


def test_filters_on_inspire_metadata():
    docs = [
        {"id": "1", "name": "a.pdf", "description": "", "abstract": "invisible decays search",
         "metadata": inspire.to_metadata(PAPER, "d")},
        {"id": "2", "name": "b.pdf", "description": "",
         "metadata": inspire.to_metadata(NOTE, "d")},
    ]
    names = lambda **kw: [d["name"] for d in catalog.filter_documents(docs, **kw)]
    assert names(collaboration="cms") == ["b.pdf"]
    assert names(min_citations=100) == ["a.pdf"]
    assert names(category="Experiment-HEP") == ["a.pdf"]
    assert names(arxiv_id="arXiv:2301.10731") == ["a.pdf"]
    assert names(report_number="cms-pas-hig-20-002") == ["b.pdf"]
    assert names(inspire_id=2646683) == ["b.pdf"]
    assert names(text="invisible") == ["a.pdf"]  # abstract is searchable
