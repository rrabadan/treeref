from types import SimpleNamespace

from service import backfill


def _doc(i, **meta):
    return {"id": f"d{i}", "metadata": {"source": "inspire", "inspire_id": i, "title": f"t{i}", **meta}}


REC = {"control_number": 1, "titles": [{"title": "t1"}], "refereed": True,
       "publication_info": [{"journal_title": "Phys.Rev.D"}], "citation_count": 7,
       "earliest_date": "2026-01-02", "document_type": ["article"]}


def test_plan_fills_missing_fields_and_keeps_others():
    docs = [_doc(1, tags=["primary"]), _doc(2, published=True), {"id": "x", "metadata": {"kind": "internal_note"}}]
    ch = backfill.plan(docs, {1: REC, 2: REC}, refresh_all=False, today="2026-12-08")
    assert set(ch) == {"d1"}                                    # d2 already has it, note is not INSPIRE
    assert ch["d1"]["published"] is True and ch["d1"]["journal"] == "Phys.Rev.D"
    assert ch["d1"]["tags"] == ["primary"] and ch["d1"]["title"] == "t1"   # untouched


def test_plan_refresh_all_updates_citations_and_unpublished_default():
    docs = [_doc(1, published=True, citation_count=1)]
    ch = backfill.plan(docs, {1: REC}, refresh_all=True, today="2026-12-08")
    assert ch["d1"]["citation_count"] == 7 and ch["d1"]["citation_count_on"] == "2026-12-08"
    pre = {"control_number": 3, "titles": [{"title": "t3"}], "document_type": ["article"]}
    ch = backfill.plan([_doc(3)], {3: pre}, refresh_all=False, today="x")
    assert ch["d3"]["published"] is False                       # preprint: recorded, not left unset


def test_apply_rewrites_metadata_only():
    saved = {}
    store = SimpleNamespace(
        lock=lambda: __import__("contextlib").nullcontext(),
        get_meta=lambda i: {"id": i, "metadata": {"a": 1}},
        get_tree=lambda i: ["tree"], get_pages=lambda i: ["pages"],
        save_document=lambda i, m, t, p: saved.update({i: (m, t, p)}))
    client = SimpleNamespace(_api=SimpleNamespace(_store=store))
    assert backfill.apply(client, {"d1": {"published": True}}) == 1
    m, t, p = saved["d1"]
    assert m["metadata"] == {"published": True} and t == ["tree"] and p == ["pages"]
