import json
from pathlib import Path

import pytest

from service.autoindex import AutoIndexer, Ledger, Policy


class Env:
    """Fakes for everything external. `graph` maps recid -> reason it is adjacent."""

    def __init__(self, tmp_path, **policy):
        self.tmp = tmp_path
        self.indexed: set[int] = set()
        self.graph = {10: "cited by indexed 1", 11: "cited by indexed 1", 12: "cites indexed 1",
                      13: "cited by indexed 1"}
        self.pages = {}          # recid -> pages after trimming
        self.tokens = {}         # recid -> actual tokens
        self.calls = {"ingest": [], "prepare": [], "changed": 0}
        self.records = {r: {"control_number": r, "number_of_pages": 10} for r in (10, 11, 12, 13, 99)}
        self.clock = [1_000_000.0]
        self.ledger = Ledger(tmp_path / "ledger.jsonl")
        self.disable = tmp_path / "DISABLE_AUTO_INDEX"
        self.ix = AutoIndexer(
            policy=Policy(**policy), ledger=self.ledger, disable_file=self.disable,
            indexed_recids=lambda: set(self.indexed),
            graph_check=lambda r: self.graph.get(r),
            fetch_record=lambda r: self.records.get(r),
            prepare=self._prepare, pages_to_index=lambda p: self.pages.get(int(p.stem), 10),
            ingest=self._ingest, on_change=self._changed, now=lambda: self.clock[0],
            start_worker=False)

    def _prepare(self, rec):
        self.calls["prepare"].append(rec["control_number"])
        return Path(f"{rec['control_number']}.pdf"), {"inspire_id": rec["control_number"]}

    def _ingest(self, pdf, meta):
        r = int(pdf.stem)
        self.calls["ingest"].append(r)
        self.indexed.add(r)
        return "indexed", self.tokens.get(r, 40_000)

    def _changed(self):
        self.calls["changed"] += 1

    def run_queue(self):
        while not self.ix._q.empty():
            _, item = self.ix._q.get()
            try:
                self.ix._process(item)
            finally:
                self.ix._active.pop(item.recid, None)

    def events(self):
        return [e["event"] for e in self.ledger.events()]


def decisions(res):
    return {d["inspire_id"]: d for d in res["decisions"]}


def test_accepts_graph_neighbour_and_indexes(tmp_path):
    e = Env(tmp_path)
    res = e.ix.request([10], "need the cited method", source="doc.pdf")
    assert decisions(res)[10]["accepted"] and res["job_id"]
    e.run_queue()
    assert e.calls["ingest"] == [10] and e.calls["changed"] == 1
    st = e.ix.status(res["job_id"])
    assert st["jobs"][0]["items"][0]["state"] == "done" and st["jobs"][0]["finished"]
    assert e.events() == ["requested", "done"]


def test_refuses_outside_citation_graph(tmp_path):
    e = Env(tmp_path)
    res = e.ix.request([99], "random paper")
    d = decisions(res)[99]
    assert not d["accepted"] and "does not cite" in d["reason"] and res["job_id"] is None
    assert e.calls["prepare"] == [] and "refused" in e.events()


def test_already_indexed_and_duplicate(tmp_path):
    e = Env(tmp_path)
    e.indexed.add(10)
    assert decisions(e.ix.request([10], "x"))[10]["reason"] == "already indexed"
    e.ix.request([11], "x")
    assert decisions(e.ix.request([11], "again"))[11]["reason"] == "already queued or running"


def test_reason_required(tmp_path):
    e = Env(tmp_path)
    res = e.ix.request([10], "   ")
    assert not decisions(res)[10]["accepted"] and "reason" in decisions(res)[10]["reason"]


def test_per_request_cap(tmp_path):
    e = Env(tmp_path, max_per_request=2)
    d = decisions(e.ix.request([10, 11, 12], "x"))
    assert [d[i]["accepted"] for i in (10, 11, 12)] == [True, True, False]
    assert "per-request cap" in d[12]["reason"]


def test_daily_document_budget_includes_reservations_and_history(tmp_path):
    e = Env(tmp_path, max_docs_per_day=2, max_per_request=5)
    d = decisions(e.ix.request([10, 11, 12], "x"))
    assert [d[i]["accepted"] for i in (10, 11, 12)] == [True, True, False]
    assert "document budget" in d[12]["reason"]
    e.run_queue()
    d = decisions(e.ix.request([13], "later"))
    assert not d[13]["accepted"] and "document budget" in d[13]["reason"]


def test_budget_window_rolls(tmp_path):
    e = Env(tmp_path, max_docs_per_day=1)
    e.ix.request([10], "x")
    e.run_queue()
    assert not decisions(e.ix.request([11], "x"))[11]["accepted"]
    e.clock[0] += 25 * 3600                       # a day later the spend has aged out
    assert decisions(e.ix.request([11], "x"))[11]["accepted"]


def test_token_budget_uses_actual_spend(tmp_path):
    e = Env(tmp_path, max_tokens_per_day=100_000, tokens_per_page=1000, max_per_request=5)
    e.tokens[10] = 95_000                         # one paper turned out expensive
    e.ix.request([10], "x")
    e.run_queue()
    d = decisions(e.ix.request([11], "x"))        # needs ~10k, only 5k left
    assert not d[11]["accepted"] and "token budget" in d[11]["reason"]


def test_page_cap_enforced_after_trimming_before_spending(tmp_path):
    e = Env(tmp_path, max_pages=30)
    e.pages[10] = 80
    res = e.ix.request([10], "x")
    e.run_queue()
    assert e.calls["ingest"] == []                # downloaded, but nothing indexed
    item = e.ix.status(res["job_id"])["jobs"][0]["items"][0]
    assert item["state"] == "refused" and "page cap" in item["detail"]


def test_kill_switch_at_request_and_before_start(tmp_path):
    e = Env(tmp_path)
    res = e.ix.request([10], "x")                 # queued while enabled
    e.disable.write_text("")
    e.run_queue()
    assert e.calls["prepare"] == [] and e.calls["ingest"] == []
    assert e.ix.status(res["job_id"])["jobs"][0]["items"][0]["state"] == "refused"
    d = decisions(e.ix.request([11], "x"))
    assert not d[11]["accepted"] and "disabled" in d[11]["reason"]
    assert e.ix.budget()["enabled"] is False


def test_failure_does_not_kill_worker_or_charge_budget(tmp_path):
    e = Env(tmp_path)
    e._prepare = lambda rec: (_ for _ in ()).throw(RuntimeError("no PDF"))
    e.ix._prepare = e._prepare
    res = e.ix.request([10], "x")
    e.run_queue()
    assert e.ix.status(res["job_id"])["jobs"][0]["items"][0]["state"] == "failed"
    assert e.ix.budget()["documents"]["used"] == 0 and e.ix.budget()["documents"]["reserved"] == 0


def test_real_worker_thread_end_to_end(tmp_path):
    e = Env(tmp_path)
    ix = AutoIndexer(policy=Policy(), ledger=e.ledger, disable_file=e.disable,
                     indexed_recids=lambda: set(e.indexed), graph_check=lambda r: e.graph.get(r),
                     fetch_record=lambda r: e.records.get(r), prepare=e._prepare,
                     pages_to_index=lambda p: 10, ingest=e._ingest, on_change=e._changed)
    res = ix.request([10, 11], "x")
    assert ix.wait_idle()
    assert sorted(e.calls["ingest"]) == [10, 11]
    assert all(i["state"] == "done" for i in ix.status(res["job_id"])["jobs"][0]["items"])


def test_ledger_lines_are_valid_json(tmp_path):
    e = Env(tmp_path)
    e.ix.request([10, 99], "because", source="a.pdf")
    for line in (tmp_path / "ledger.jsonl").read_text().splitlines():
        rec = json.loads(line)
        assert {"ts", "event"} <= set(rec)
