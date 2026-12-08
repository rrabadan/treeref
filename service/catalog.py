"""Document filtering and lexical tree search. Pure functions, no LLM, no I/O
beyond the data passed in, so they are unit-testable with fakes."""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Any, Iterable, Optional

# Keeps HEP-ish tokens (ttbar, pT, H->gg, sqrt(s)) as words; splits on the rest.
_TOKEN = re.compile(r"[\wͰ-Ͽ]+", re.UNICODE)
_ALIASES = {"→": " to ", "->": " to ", "γ": " gamma "}


def tokenize(text: str) -> list[str]:
    text = text or ""
    for src, dst in _ALIASES.items():
        text = text.replace(src, dst)
    return [t.lower() for t in _TOKEN.findall(text) if len(t) > 1 or t.isalpha()]


def _as_set(value) -> set[str]:
    if value is None:
        return set()
    if isinstance(value, str):
        return {value.lower()}
    return {str(v).lower() for v in value}


def filter_documents(
    docs: Iterable[dict[str, Any]],
    *,
    kind: Optional[str] = None,
    experiment: Optional[str] = None,
    year_min: Optional[int] = None,
    year_max: Optional[int] = None,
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
    doi: Optional[str] = None,
    journal: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Filter document entries ({id, name, description, metadata, abstract?, ...}).
    `collaboration` is an alias of `experiment` (matches any listed collaboration)."""
    want_any, want_all = _as_set(tags_any), _as_set(tags_all)
    terms = tokenize(text) if text else []
    out = []
    for d in docs:
        m = d.get("metadata") or {}
        if kind and str(m.get("kind", "")).lower() != kind.lower():
            continue
        if experiment and str(m.get("experiment", "")).lower() != experiment.lower():
            continue
        if collaboration and collaboration.lower() not in _as_set(
                m.get("collaborations") or m.get("experiment")):
            continue
        if min_citations is not None and not (
                isinstance(m.get("citation_count"), int) and m["citation_count"] >= min_citations):
            continue
        if category and category.lower() not in _as_set(m.get("categories")):
            continue
        if inspire_id is not None and m.get("inspire_id") != inspire_id:
            continue
        if arxiv_id and str(m.get("arxiv_id", "")).lower() != arxiv_id.lower().removeprefix("arxiv:"):
            continue
        if report_number and report_number.lower() not in _as_set(m.get("report_numbers")):
            continue
        if published is not None and bool(m.get("published")) != published:
            continue
        if doi and doi.lower().removeprefix("https://doi.org/") not in _as_set(m.get("dois")):
            continue
        if journal and journal.lower() not in str(m.get("journal", "")).lower():
            continue
        year = m.get("year")
        if year_min is not None and not (isinstance(year, int) and year >= year_min):
            continue
        if year_max is not None and not (isinstance(year, int) and year <= year_max):
            continue
        tags = _as_set(m.get("tags"))
        if want_any and not (tags & want_any):
            continue
        if want_all and not want_all <= tags:
            continue
        if terms:
            hay = set(tokenize(" ".join(
                str(x) for x in (d.get("name"), d.get("description"), m.get("title"),
                                 d.get("abstract"), " ".join(sorted(tags))) if x)))
            if not all(t in hay for t in terms):
                continue
        out.append(d)
    return out


def flatten_tree(nodes: list[dict], doc: str, doc_id: str) -> list[dict]:
    """Depth-first node list with a breadcrumb path for each node.

    A lone top-level node is usually the document title wrapping everything;
    it is kept as a node but left out of its descendants' breadcrumbs, where
    it would add ranking noise and waste context."""
    nodes = nodes or []
    wrapper = len(nodes) == 1 and bool(nodes[0].get("nodes"))

    def walk(level: list[dict], trail: tuple, top: bool) -> list[dict]:
        out = []
        for n in level:
            title = n.get("title", "")
            out.append({
                "doc": doc, "doc_id": doc_id, "node_id": n.get("node_id"),
                "title": title, "path": " > ".join(trail + (title,)),
                "pages": f"{n.get('start_index')}-{n.get('end_index')}",
                "summary": n.get("summary") or "",
            })
            child_trail = trail if (top and wrapper) else trail + (title,)
            out.extend(walk(n.get("nodes") or [], child_trail, False))
        return out

    return walk(nodes, (), True)


def search_nodes(nodes: list[dict], query: str, top_k: int = 10,
                 snippet_chars: int = 240) -> list[dict]:
    """BM25 over title (weighted x3), breadcrumb and summary. A shortlist, not an answer."""
    q = tokenize(query)
    if not q or not nodes:
        return []
    bags = [Counter(tokenize(n["title"]) * 3 + tokenize(n["path"]) + tokenize(n["summary"]))
            for n in nodes]
    N = len(nodes)
    avg = (sum(sum(c.values()) for c in bags) / N) or 1.0
    df = Counter(t for c in bags for t in c)
    k1, b = 1.5, 0.75
    scored = []
    for n, c in zip(nodes, bags):
        length = sum(c.values())
        s = 0.0
        for t in set(q):
            f = c.get(t, 0)
            if not f:
                continue
            idf = math.log(1 + (N - df[t] + 0.5) / (df[t] + 0.5))
            s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * length / avg))
        if s > 0:
            scored.append((s, n))
    scored.sort(key=lambda x: -x[0])
    return [
        {"doc": n["doc"], "node_id": n["node_id"], "title": n["title"],
         "path": n["path"], "pages": n["pages"], "score": round(s, 3),
         "summary_snippet": n["summary"][:snippet_chars]}
        for s, n in scored[:top_k]
    ]


def find_subtree(nodes: list[dict], node_id: str) -> Optional[dict]:
    for n in nodes or []:
        if n.get("node_id") == node_id:
            return n
        hit = find_subtree(n.get("nodes") or [], node_id)
        if hit:
            return hit
    return None


def strip_text(node: dict) -> dict:
    out = {k: v for k, v in node.items() if k not in ("text", "nodes")}
    if node.get("nodes"):
        out["nodes"] = [strip_text(c) for c in node["nodes"]]
    return out
