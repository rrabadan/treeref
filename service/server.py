"""Read-only MCP server over the local PageIndex store.

Protocol for agents: list_documents -> search_tree -> get_document_structure
-> get_page_content -> cite (document, page). No tool calls an LLM.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from mcp.server.fastmcp import FastMCP
from pageindex.agent_tools import call_tool

from . import autoindex, catalog, config, inspire, seed_ingest, trim
from .ingest import ingest_pdf
from .ingest_inspire import prepare_record
from .library import Library

INSTRUCTIONS = """\
Literature retrieval over a library of long PDFs (papers, internal notes), each
with a hierarchical tree index. Work narrow-to-wide, and cite everything.
1. list_documents(...) to filter the library by metadata (kind, collaboration, year,
   category, min_citations, tags, text, or exact arxiv_id / inspire_id / report_number;
   many documents come from InspireHEP). Skip only if you know the document name.
2. search_tree(query, docs=[...]) for a ranked shortlist of tree nodes (lexical,
   so try several phrasings/synonyms). Results give document, node path and pages.
3. get_document_structure(doc[, node_id]) to see a document's tree; pass node_id
   to descend a single branch instead of loading the whole tree.
4. get_page_content(doc, pages) to read exact pages (e.g. "12-14"). Read the
   fewest pages that answer the question.
5. Citation graph (INSPIRE-sourced documents only): when a page cites work you need
   ("see Ref. [54]"), call get_references(doc, label="54") to see what it is, whether it is
   already indexed ("indexed_as"), and its citation count. get_citations(doc, ...) lists
   later papers citing the document. If a needed paper is not indexed, subagents must NOT
   try to index it: report its inspire_id and why it matters. Only the orchestrator
   calls request_indexing (enforced budget, graph-only), then polls indexing_status.
6. Internal notes (kind internal_note) are not peer-reviewed, often drafts, and usually the
   main reference for the analysis. For analysis questions check documents tagged "primary"
   first (list_documents(tags_any=["primary"])). Cite a note with its version and status from
   get_document: (document name, v1r0 draft, p.36). If a note and a published paper
   disagree, report both with citations; do not pick one.
Always cite as (document name, page N). If page text looks garbled (equations,
tables, figures), say so rather than guessing. Report what you did NOT find.
Do not conclude "not in the library" after one attempt: rephrase with synonyms
(e.g. diphoton / gamma gamma), widen filters, and retry first.

ORCHESTRATOR LOOP (only for the agent that spawns researcher subagents; researchers skip this):
- Spawn researchers with distinct NAMES (resume only works by name or agent id).
- A reply starting "STATUS: BLOCKED" lists `needs:` (inspire_id, why, where found) and
  "progress so far". Do not respawn from scratch.
- Batch and de-duplicate the needs across blocked researchers, then call
  request_indexing(inspire_ids=[...], reason="<one concrete sentence>", source_doc="<doc>").
  At most max_per_request are accepted per call (loop for more). Read `decisions`: refusals
  say why (not in citation graph, budget, kill switch).
- Poll indexing_status(job_id) no more than every ~20 s until `finished`; do other work meanwhile.
- Resume EACH blocked researcher with SendMessage to its name:
  "Papers now indexed: <inspire_id> -> <document name>. Continue from your progress; do not
  start over." or, if refused: "Request for <inspire_id> was refused (<reason>). Finish with
  what you have and state what is missing."
- If a resume fails (agent not found), spawn a new researcher whose prompt includes the old
  "progress so far" and "pages already read" plus the new document name.
- Budget is shared and enforced server-side; have researchers block only on papers their answer
  depends on, not tangential ones. Never grant request_indexing to researchers.
ON-DEMAND INDEXING OF A USER'S PDF (orchestrator only, never researchers; only when the user asks):
- Run from the TreeRef project directory: uv run python -m service.ingest <pdf> --kind
  internal_note --title "..." --experiment ... --year ... --report-number ... --version ...
  --status draft|reviewed|approved --tag primary --summary "...". Ask the user for missing
  title/version/status instead of guessing; tag "primary" only if they say it is a main reference.
- Before running, tell the user the page count and the cost (about 3k indexing tokens per
  page, so 100 pages is roughly 300k). Afterwards call reload_library.
Full text: docs/orchestrator-protocol.md.
"""

mcp = FastMCP("treeref", instructions=INSTRUCTIONS,
              host=config.HOST, port=config.PORT)
_lib: Optional[Library] = None


def lib() -> Library:
    global _lib
    if _lib is None:
        _lib = Library(config.make_client())
    return _lib


def _slim(d: dict) -> dict:
    m = d.get("metadata") or {}
    return {"name": d["name"], "title": m.get("title"), "description": d.get("description"),
            "pages": d.get("pageNum"),
            "metadata": {k: v for k, v in m.items() if k not in ("sha256", "citation_count_on")},
            "status": d.get("status")}


@mcp.tool()
def list_documents(kind: Optional[str] = None, experiment: Optional[str] = None,
                   year_min: Optional[int] = None, year_max: Optional[int] = None,
                   tags_any: Optional[list[str]] = None,
                   tags_all: Optional[list[str]] = None,
                   text: Optional[str] = None,
                   collaboration: Optional[str] = None,
                   min_citations: Optional[int] = None,
                   category: Optional[str] = None,
                   inspire_id: Optional[int] = None,
                   arxiv_id: Optional[str] = None,
                   report_number: Optional[str] = None,
                   published: Optional[bool] = None,
                   journal: Optional[str] = None,
                   doi: Optional[str] = None) -> str:
    """Filter the library by metadata. `kind`: paper | note | thesis | proceedings |
    internal_note. `collaboration` e.g. ATLAS/CMS; `category` e.g. Experiment-HEP;
    `published` true = refereed/journal-published, false = preprint only; `journal` e.g.
    "Phys.Rev.D" (substring); `doi` exact lookup. `min_citations` uses an INSPIRE snapshot. `text` must match (all words) in name,
    title, abstract, description or tags. `inspire_id`/`arxiv_id`/`report_number`
    (e.g. CMS-PAS-HIG-20-002) look up a specific document."""
    hits = catalog.filter_documents(
        lib().docs, kind=kind, experiment=experiment, year_min=year_min,
        year_max=year_max, tags_any=tags_any, tags_all=tags_all, text=text,
        collaboration=collaboration, min_citations=min_citations, category=category,
        inspire_id=inspire_id, arxiv_id=arxiv_id, report_number=report_number,
        published=published, journal=journal, doi=doi)
    return json.dumps({"count": len(hits), "documents": [_slim(d) for d in hits]},
                      ensure_ascii=False, indent=1)


@mcp.tool()
def search_tree(query: str, docs: Optional[list[str]] = None, top_k: int = 10) -> str:
    """Ranked shortlist of tree nodes (title + summary, lexical BM25) across the
    library or only the named `docs`. A pointer to where to read, not an answer."""
    L = lib()
    ids = L.names_to_ids(docs)
    nodes = [n for n in L.nodes if ids is None or n["doc_id"] in ids]
    hits = catalog.search_nodes(nodes, query, top_k=max(1, min(top_k, 30)))
    return json.dumps({"query": query, "results": hits}, ensure_ascii=False, indent=1)


@mcp.tool()
def get_document(doc: str) -> str:
    """Metadata and description for one document (by name)."""
    return call_tool(lib().client, "get_document", {"doc_name": doc})[0]


@mcp.tool()
def get_document_structure(doc: str, node_id: Optional[str] = None, part: int = 1) -> str:
    """Tree structure (titles, page ranges, summaries) of a document. With
    `node_id`, only that node's subtree. `part` pages through oversized trees."""
    L = lib()
    if node_id is None:
        return call_tool(L.client, "get_document_structure",
                         {"doc_name": doc, "part": part})[0]
    d = L.by_name(doc)
    if not d:
        return json.dumps({"error": f"No document named {doc!r}"})
    node = catalog.find_subtree(L.trees.get(d["id"], []), node_id)
    if not node:
        return json.dumps({"error": f"No node {node_id!r} in {doc!r}"})
    return json.dumps({"doc": doc, "node": catalog.strip_text(node)},
                      ensure_ascii=False, indent=1)


@mcp.tool()
def get_page_content(doc: str, pages: str) -> str:
    """Text of specific pages of a document, e.g. "5", "5-7", "3,8". Cite as (doc, page)."""
    return call_tool(lib().client, "get_page_content",
                     {"doc_name": doc, "pages": pages})[0]


# ── citation graph and unattended indexing ──

_auto: Optional[autoindex.AutoIndexer] = None
_worker_client = None
_refs_mem: dict[int, list[dict]] = {}
_rec_mem: dict[int, dict] = {}


def _indexed_map() -> dict[int, str]:
    """INSPIRE id -> stored document name, for everything in the library."""
    out = {}
    for d in lib().docs:
        iid = (d.get("metadata") or {}).get("inspire_id")
        if isinstance(iid, int):
            out[iid] = d["name"]
    return out


def _refs_of(recid: int) -> list[dict]:
    """References of an INSPIRE record, cached in memory and on disk."""
    if recid in _refs_mem:
        return _refs_mem[recid]
    f = config.INSPIRE_DIR / f"refs_{recid}.json"
    if f.exists():
        try:
            _refs_mem[recid] = json.loads(f.read_text())
            return _refs_mem[recid]
        except ValueError:
            pass
    refs = inspire.get_references(recid)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(refs))
    _refs_mem[recid] = refs
    return refs


def _graph_check(recid: int) -> Optional[str]:
    """Why `recid` is adjacent to the library in the citation graph, or None."""
    indexed = set(_indexed_map())
    for iid in indexed:
        if any(r["recid"] == recid for r in _refs_of(iid)):
            return f"cited by indexed paper {iid}"
    hit = inspire.cites_any(recid, indexed)
    return f"cites indexed paper {hit}" if hit else None


def _pages_to_index(pdf) -> int:
    keep, _ = trim.analyse(pdf)
    if keep:
        return keep
    import pypdfium2 as pdfium
    doc = pdfium.PdfDocument(str(pdf))
    try:
        return len(doc)
    finally:
        doc.close()


def _ingest_for_auto(pdf, meta):
    return _ingest_for_seed(pdf, meta, "flash", False)


def _ingest_for_seed(pdf, meta, mode: str = "flash", force: bool = False):
    global _worker_client
    if _worker_client is None:
        config.require_credentials(config.INDEX_MODEL)   # clear error in the job, before any spend
        _worker_client = config.make_client()
    return ingest_pdf(_worker_client, pdf, meta, mode, force=force,
                      trim_authors=True, model=config.INDEX_MODEL)


def _search_inspire_arxiv(arxiv_id: str) -> Optional[dict]:
    _, recs = inspire.search(f"eprint:{arxiv_id}", max_docs=1)
    return next(recs, None)


def auto() -> autoindex.AutoIndexer:
    global _auto
    if _auto is None:
        _auto = autoindex.AutoIndexer(
            policy=autoindex.Policy.from_env(),
            ledger=autoindex.Ledger(config.LEDGER), disable_file=config.DISABLE_AUTO_INDEX,
            indexed_recids=lambda: set(_indexed_map()),
            graph_check=_graph_check, fetch_record=inspire.get_record,
            prepare=lambda rec: prepare_record(rec, config.PDF_DIR / "inspire"),
            pages_to_index=_pages_to_index, ingest=_ingest_for_auto,
            on_change=lambda: lib().reload())
    return _auto


def _row(recid: Optional[int], rec: Optional[dict], idx: dict[int, str],
         label: Optional[str] = None, fallback: Optional[dict] = None) -> dict:
    row: dict = {}
    if label is not None:
        row["label"] = label
    row["inspire_id"] = recid
    if rec:
        collabs = [c["value"] for c in rec.get("collaborations") or []]
        row.update({
            "title": inspire._title(rec), "year": (rec.get("earliest_date") or "")[:4] or None,
            "kind": inspire.kind_of(rec), "collaboration": collabs[0] if collabs else None,
            "citations": rec.get("citation_count"), "arxiv_id": inspire.arxiv_id(rec),
            "pages": rec.get("number_of_pages"), "pdf_available": bool(inspire.pdf_candidates(rec)),
        })
    else:  # reference INSPIRE could not resolve to a record
        fb = fallback or {}
        row.update({"title": fb.get("title"), "year": fb.get("year"), "arxiv_id": fb.get("arxiv_id"),
                    "pdf_available": False, "note": "not resolved to an INSPIRE record"})
    row["indexed"] = recid in idx
    row["indexed_as"] = idx.get(recid)
    return {k: v for k, v in row.items() if v is not None or k in ("inspire_id", "indexed_as")}


def _inspire_id_of(doc: str) -> tuple[Optional[int], Optional[str]]:
    d = lib().by_name(doc)
    if not d:
        return None, f"No document named {doc!r}"
    iid = (d.get("metadata") or {}).get("inspire_id")
    if not isinstance(iid, int):
        return None, f"{doc!r} has no INSPIRE id (not fetched from INSPIRE), so its citation graph is unavailable"
    return iid, None


@mcp.tool()
def get_references(doc: str, label: Optional[str] = None, only_unindexed: bool = False,
                   limit: int = 40) -> str:
    """References of an INSPIRE-sourced document. `label` is the number printed in the text
    ("54" for "[54]"). Each row says whether that paper is already indexed ("indexed_as")."""
    iid, err = _inspire_id_of(doc)
    if err:
        return json.dumps({"error": err})
    refs = _refs_of(iid)
    if label is not None:
        want = str(label).strip("[] ")
        refs = [r for r in refs if r["label"] == want]
    idx = _indexed_map()
    ids = [r["recid"] for r in refs if r["recid"]]
    missing = [i for i in ids if i not in _rec_mem and i not in idx]
    _rec_mem.update(inspire.get_records(missing)) if missing else None
    rows = [_row(r["recid"], _rec_mem.get(r["recid"]), idx, label=r["label"], fallback=r) for r in refs]
    if only_unindexed:
        rows = [r for r in rows if not r["indexed"]]
    limit = max(1, min(limit, 100))
    return json.dumps({"doc": doc, "inspire_id": iid, "total_matching": len(rows),
                       "references": rows[:limit]}, ensure_ascii=False, indent=1)


@mcp.tool()
def get_citations(doc: str, collaboration: Optional[str] = None,
                  min_citations: Optional[int] = None, year_min: Optional[int] = None,
                  limit: int = 15) -> str:
    """Papers citing an INSPIRE-sourced document, most cited first, with indexed status."""
    iid, err = _inspire_id_of(doc)
    if err:
        return json.dumps({"error": err})
    total, recs = inspire.citing(iid, collaboration=collaboration, min_citations=min_citations,
                                 year_from=year_min, limit=max(1, min(limit, 50)))
    idx = _indexed_map()
    return json.dumps({"doc": doc, "inspire_id": iid, "total_citing": total,
                       "citations": [_row(r["control_number"], r, idx) for r in recs]},
                      ensure_ascii=False, indent=1)


@mcp.tool()
def request_indexing(inspire_ids: list[int], reason: str, source_doc: Optional[str] = None) -> str:
    """ORCHESTRATOR ONLY. Ask the server to download and index INSPIRE papers (runs in the
    background, takes minutes, spends the Claude subscription). The server enforces:
    only papers that cite, or are cited by, a document already in the library; a rolling
    24 h budget of documents and tokens; a per-request and a per-paper page cap. Refusals
    are explained in the reply. Give a concrete `reason`. Then poll indexing_status(job_id)."""
    return json.dumps(auto().request(inspire_ids, reason, source=source_doc or ""),
                      ensure_ascii=False, indent=1)


@mcp.tool()
def indexing_status(job_id: Optional[str] = None) -> str:
    """Progress of an indexing job (or the last few), plus the remaining auto-index budget."""
    return json.dumps(auto().status(job_id), ensure_ascii=False, indent=1)


@mcp.tool()
def ingest_documents(documents: list[dict], mode: str = "flash") -> str:
    """ORCHESTRATOR ONLY. Ingest seed documents into the PageIndex library without the
    citation-graph restriction. Each entry accepts either a local/shared PDF `source` path,
    an `inspire:<id>` / `arxiv:<id>` / `https://...` URL, an already-indexed doc name, or
    inline `filename` + `content_base64` for remote clients. Optional: `kind`, `tags`,
    `metadata`, `force`. Idempotent by SHA-256; reloads library automatically."""
    out = seed_ingest.ingest_seed_documents(
        documents,
        mode=mode,
        pdf_dir=config.PDF_DIR,
        disable_file=config.DISABLE_AUTO_INDEX,
        ledger=autoindex.Ledger(config.LEDGER),
        policy=autoindex.Policy.from_env(),
        by_name=lambda name: lib().by_name(name),
        fetch_inspire_record=inspire.get_record,
        search_inspire_arxiv=_search_inspire_arxiv,
        prepare_inspire=lambda rec: prepare_record(rec, config.PDF_DIR / "inspire"),
        download_url=inspire._download,
        pages_to_index=_pages_to_index,
        ingest_fn=_ingest_for_seed,
        on_change=lambda: lib().reload(),
    )
    return json.dumps(out, ensure_ascii=False, indent=1)


@mcp.tool()
def reload_library() -> str:
    """Re-read the store (after new documents were ingested)."""
    return json.dumps({"documents": lib().reload()})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--transport", choices=["http", "stdio"], default="http")
    args = ap.parse_args()
    lib()  # warm cache; fail fast if the store is unreadable
    try:
        mcp.run(transport="streamable-http" if args.transport == "http" else "stdio")
    except KeyboardInterrupt:   # Ctrl-C: asyncio re-raises it after cancelling the loop
        print("TreeRef server stopped", file=sys.stderr)


if __name__ == "__main__":
    main()
