from service import catalog

DOCS = [
    {"id": "a", "name": "atlas_hgg.pdf", "description": "H to gamma gamma measurement",
     "metadata": {"kind": "paper", "experiment": "ATLAS", "year": 2022, "tags": ["higgs", "diphoton"]}},
    {"id": "b", "name": "cms_note.pdf", "description": "Internal note on ttbar cross section",
     "metadata": {"kind": "internal_note", "experiment": "CMS", "year": 2024, "tags": ["top"]}},
    {"id": "c", "name": "misc.pdf", "description": "unknown", "metadata": None},
]

TREE = [
    {"node_id": "0000", "title": "Introduction", "start_index": 1, "end_index": 3,
     "summary": "Overview of the analysis.", "nodes": []},
    {"node_id": "0001", "title": "Systematic uncertainties", "start_index": 4, "end_index": 9,
     "summary": "Jet energy scale and luminosity uncertainties.",
     "nodes": [{"node_id": "0002", "title": "Jet energy scale", "start_index": 5, "end_index": 6,
                "summary": "JES calibration and its uncertainty.", "nodes": []}]},
]


def names(hits):
    return [d["name"] for d in hits]


def test_filter_kind_experiment_year():
    assert names(catalog.filter_documents(DOCS, kind="paper")) == ["atlas_hgg.pdf"]
    assert names(catalog.filter_documents(DOCS, experiment="cms")) == ["cms_note.pdf"]
    assert names(catalog.filter_documents(DOCS, year_min=2023)) == ["cms_note.pdf"]
    assert names(catalog.filter_documents(DOCS, year_max=2022)) == ["atlas_hgg.pdf"]


def test_filter_tags_and_text():
    assert names(catalog.filter_documents(DOCS, tags_any=["top", "higgs"])) == ["atlas_hgg.pdf", "cms_note.pdf"]
    assert names(catalog.filter_documents(DOCS, tags_all=["higgs", "diphoton"])) == ["atlas_hgg.pdf"]
    assert names(catalog.filter_documents(DOCS, text="ttbar cross")) == ["cms_note.pdf"]
    assert names(catalog.filter_documents(DOCS, text="gamma")) == ["atlas_hgg.pdf"]


def test_missing_metadata_excluded_by_filters_but_listed_otherwise():
    assert "misc.pdf" in names(catalog.filter_documents(DOCS))
    assert "misc.pdf" not in names(catalog.filter_documents(DOCS, kind="paper"))


def test_search_nodes_ranks_and_paths():
    nodes = catalog.flatten_tree(TREE, "d.pdf", "x")
    assert len(nodes) == 3
    hits = catalog.search_nodes(nodes, "jet energy scale uncertainty")
    assert hits[0]["title"] == "Jet energy scale"
    assert hits[0]["path"] == "Systematic uncertainties > Jet energy scale"
    assert hits[0]["pages"] == "5-6"
    assert catalog.search_nodes(nodes, "nonexistent term") == []


def test_tokenize_hep():
    assert "gamma" in catalog.tokenize("H→γγ")
    assert catalog.tokenize("ttbar pT") == ["ttbar", "pt"]


def test_subtree_and_strip():
    node = catalog.find_subtree(TREE, "0002")
    assert node["title"] == "Jet energy scale"
    assert catalog.find_subtree(TREE, "nope") is None
    t = catalog.strip_text({"node_id": "1", "text": "big", "nodes": [{"node_id": "2", "text": "x"}]})
    assert "text" not in t and "text" not in t["nodes"][0]


def test_single_wrapper_root_is_left_out_of_breadcrumbs():
    wrapped = [{"node_id": "r", "title": "The Whole Paper Title", "start_index": 1, "end_index": 9,
                "summary": "", "nodes": [
                    {"node_id": "a", "title": "Results", "start_index": 5, "end_index": 8, "summary": "",
                     "nodes": [{"node_id": "b", "title": "Limits", "start_index": 7, "end_index": 8,
                                "summary": "", "nodes": []}]}]}]
    paths = {n["node_id"]: n["path"] for n in catalog.flatten_tree(wrapped, "d", "x")}
    assert paths == {"r": "The Whole Paper Title", "a": "Results", "b": "Results > Limits"}
    # several top-level nodes: nothing is dropped
    paths = {n["node_id"]: n["path"] for n in catalog.flatten_tree(TREE, "d", "x")}
    assert paths["0002"] == "Systematic uncertainties > Jet energy scale"


def test_filter_published_and_journal():
    docs = [{"id": "a", "name": "a", "metadata": {"published": True, "journal": "Phys.Rev.D"}},
            {"id": "b", "name": "b", "metadata": {"published": False}}]
    assert [d["id"] for d in catalog.filter_documents(docs, published=True)] == ["a"]
    assert [d["id"] for d in catalog.filter_documents(docs, published=False)] == ["b"]
    assert [d["id"] for d in catalog.filter_documents(docs, journal="phys.rev")] == ["a"]


def test_filter_doi():
    docs = [{"id": "a", "name": "a", "metadata": {"dois": ["10.1/abc"]}},
            {"id": "b", "name": "b", "metadata": {}}]
    assert [d["id"] for d in catalog.filter_documents(docs, doi="https://doi.org/10.1/ABC")] == ["a"]
