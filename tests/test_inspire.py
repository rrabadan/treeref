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
                 "and document_type:article and inspire_categories.term:Experiment-HEP and topcite 50+")


def test_build_query_kinds_and_single_year():
    q = inspire.build_query(collaboration="CMS", year_from=2023, year_to=2023,
                            kinds=("paper", "note"))
    assert q == "collaboration:CMS and date 2023 and (document_type:article or tc note)"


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


def test_build_query_multi_collaboration_status_journal():
    q = inspire.build_query(collaboration="ATLAS, CMS", status="published",
                            journal="Phys.Rev.D", kinds=("paper",))
    assert q == ('(collaboration:ATLAS or collaboration:CMS) and refereed:true '
                 'and j "Phys.Rev.D" and document_type:article')
    assert "not refereed:true" in inspire.build_query(collaboration="LHCb", status="preprint")
    with pytest.raises(ValueError):
        inspire.build_query(collaboration="LHCb", status="draft")


def test_to_metadata_published_and_journal():
    rec = {"control_number": 5, "titles": [{"title": "t"}], "document_type": ["article"],
           "refereed": True, "publication_info": [{"journal_title": "Phys.Rev.D"}]}
    m = inspire.to_metadata(rec, "2026-01-01")
    assert m["published"] is True and m["journal"] == "Phys.Rev.D"
    assert inspire.to_metadata({**rec, "refereed": False}, "x")["published"] is False


def test_collaboration_names_and_search_facets(monkeypatch):
    assert inspire.collaboration_names("ATLAS, CMS,") == ["ATLAS", "CMS"]
    seen = {}

    class R:
        status_code = 200
        headers = {}
        def json(self):
            return {"hits": {"total": 3, "hits": [
                {"metadata": {"control_number": 1, "collaborations": [{"value": "LHCb RICH"}]}},
                {"metadata": {"control_number": 2, "collaborations": [{"value": "LHCb"}]}},
                {"metadata": {"control_number": 3, "collaborations": [{"value": "CMS"}]}}]},
                    "links": {}}

    def fake_get(url, params=None, **kw):
        seen.update(params or {})
        return R()
    monkeypatch.setattr(inspire, "_get", fake_get)
    total, it = inspire.search("q", max_docs=5, facets={"collaboration": "LHCb"},
                               only_collaborations=["LHCb", "CMS"])
    assert seen["collaboration"] == "LHCb"
    assert [r["control_number"] for r in it] == [2, 3]   # sub-group dropped


def test_ingest_runs_in_parallel_and_isolates_failures(monkeypatch, capsys):
    import threading, time
    from service import ingest_inspire as ii
    recs = [{"control_number": i, "titles": [{"title": "t"}], "number_of_pages": 5,
             "documents": [{"url": "http://x", "fulltext": True}]} for i in range(1, 7)]
    monkeypatch.setattr(ii.inspire, "search", lambda *a, **k: (6, iter(recs)))
    monkeypatch.setattr(ii.inspire, "pdf_candidates", lambda r: ["u"])
    monkeypatch.setattr(ii.config, "require_credentials", lambda m: None)
    monkeypatch.setattr(ii.config, "make_client", lambda m: object())
    active, peak, lock = 0, 0, threading.Lock()

    def fake_prepare(rec, out):
        return rec["control_number"], {}

    def fake_ingest(client, pdf, meta, mode, **kw):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.15)
        with lock:
            active -= 1
        if str(pdf) == "3":
            raise RuntimeError("boom")
        return "indexed", 10

    from concurrent.futures import ThreadPoolExecutor
    monkeypatch.setattr(ii, "prepare_record", fake_prepare)
    monkeypatch.setattr(ii, "ingest_pdf", fake_ingest)
    monkeypatch.setattr(ii, "_CLIENT", object())
    monkeypatch.setattr(ii, "make_executor", lambda w: ThreadPoolExecutor(max_workers=w))
    rc = ii.main(["--collaboration", "X", "--workers", "3", "--max-docs", "6"])
    out = capsys.readouterr()
    assert rc == 1 and peak > 1
    assert "'indexed': 5" in out.out and "'failed': 1" in out.out
    assert "tokens used: 50" in out.out
