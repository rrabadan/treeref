"""InspireHEP client: query builder, record -> metadata mapper, PDF fetcher.

Only physics search terms are sent to INSPIRE/arXiv. Requests use a generic
User-Agent and respect the API's rate-limit headers.
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

import requests

API = "https://inspirehep.net/api/literature"
UA = "treeref-indexer/0.1 (research tool)"
FIELDS = ",".join([
    "titles", "abstracts", "arxiv_eprints", "control_number", "collaborations",
    "earliest_date", "citation_count", "number_of_pages", "documents",
    "inspire_categories", "dois", "document_type", "report_numbers",
    "publication_info", "keywords", "refereed",
])
# kind -> INSPIRE query fragment. "paper" is the journal-article document type; whether it is
# *published* (refereed) is a separate filter (`status`), since `tc p` mixes in published proceedings.
TYPE_CODES = {"paper": "document_type:article", "note": "tc note", "thesis": "tc t",
              "proceedings": "tc c"}
# published = refereed (the INSPIRE "published" facet); preprint = not refereed, with an arXiv id
STATUS = {"published": "refereed:true", "preprint": "(not refereed:true and arxiv_eprints.value:*)"}
# INSPIRE document_type -> our kind
KIND_OF = {"article": "paper", "note": "note", "thesis": "thesis",
           "conference paper": "proceedings", "proceedings": "proceedings"}

_ARXIV_MIN_GAP = 3.0
_last_arxiv = 0.0
_arxiv_lock = threading.Lock()   # downloads run in parallel; arXiv spacing is global


class InspireError(RuntimeError):
    pass


# ── query ──

def collaboration_names(collaboration: Optional[str]) -> list[str]:
    return [c.strip() for c in (collaboration or "").split(",") if c.strip()]


def build_query(*, collaboration: Optional[str] = None,
                year_from: Optional[int] = None, year_to: Optional[int] = None,
                topic: Optional[str] = None, kinds: tuple[str, ...] = ("paper", "note"),
                category: Optional[str] = None, min_citations: Optional[int] = None,
                extra: Optional[str] = None, status: Optional[str] = None,
                journal: Optional[str] = None) -> str:
    """`collaboration` may be a comma list (OR); note INSPIRE also matches sub-groups
    (e.g. "LHCb" includes "LHCb RICH"). `status`: published | preprint | None (any).
    `journal` is an INSPIRE journal abbreviation, e.g. "Phys.Rev.D"."""
    parts: list[str] = []
    if collaboration:
        names = [c.strip() for c in collaboration.split(",") if c.strip()]
        terms = [f'collaboration:"{n}"' if " " in n else f"collaboration:{n}" for n in names]
        parts.append(terms[0] if len(terms) == 1 else "(" + " or ".join(terms) + ")")
    if status:
        if status not in STATUS:
            raise ValueError(f"unknown status {status!r}; choose from {sorted(STATUS)}")
        parts.append(STATUS[status])
    if journal:
        parts.append(f'j "{journal}"')
    if year_from and year_to and year_from != year_to:
        parts.append(f"date {year_from}->{year_to}")
    elif year_from or year_to:
        parts.append(f"date {year_from or year_to}")
    if topic:
        # comma-separated terms are ANDed; multi-word terms become phrases
        for term in (t.strip() for t in topic.split(",")):
            if term:
                parts.append(f't "{term}"' if " " in term else f"t {term}")
    if kinds:
        codes = []
        for k in kinds:
            if k not in TYPE_CODES:
                raise ValueError(f"unknown kind {k!r}; choose from {sorted(TYPE_CODES)}")
            codes.append(TYPE_CODES[k])
        parts.append(codes[0] if len(codes) == 1 else "(" + " or ".join(codes) + ")")
    if category:
        parts.append(f"inspire_categories.term:{category}")
    if min_citations:
        parts.append(f"topcite {int(min_citations)}+")
    if extra:
        parts.append(f"({extra})")
    if not parts:
        raise ValueError("refusing an empty INSPIRE query; give at least one filter")
    return " and ".join(parts)


# ── http ──

def _get(url: str, *, params: Optional[dict] = None, stream: bool = False,
         retries: int = 4) -> requests.Response:
    for attempt in range(retries):
        r = requests.get(url, params=params, headers={"User-Agent": UA},
                         timeout=(10, 120), stream=stream)
        if r.status_code == 429 or r.status_code >= 500:
            wait = float(r.headers.get("Retry-After", 2 ** (attempt + 1)))
            time.sleep(min(wait, 60))
            continue
        remaining = r.headers.get("X-RateLimit-Remaining")
        if remaining is not None and remaining.isdigit() and int(remaining) <= 1:
            time.sleep(1.5)
        return r
    raise InspireError(f"giving up on {url} (HTTP {r.status_code})")


def search(query: str, max_docs: int = 50, sort: str = "mostcited",
           page_size: int = 25, facets: Optional[dict[str, str]] = None,
           only_collaborations: Optional[list[str]] = None) -> tuple[int, Iterator[dict]]:
    """Return (total_hits, iterator of records' `metadata` dicts, up to max_docs).
    `facets` are INSPIRE facet filters as on the website (e.g. {"collaboration": "LHCb"} is an
    *exact* collaboration match, unlike the `collaboration:` query term, which includes sub-groups).
    `only_collaborations` additionally drops records with none of these exact collaborations."""
    params = {"q": query, "sort": sort, "size": min(page_size, max_docs), "fields": FIELDS,
              **(facets or {})}
    want = {c.lower() for c in only_collaborations or []}
    r = _get(API, params=params)
    if r.status_code != 200:
        raise InspireError(f"INSPIRE query failed (HTTP {r.status_code}): {r.text[:200]}")
    first = r.json()
    total = first["hits"]["total"]

    def gen() -> Iterator[dict]:
        n, page = 0, first
        while True:
            for h in page["hits"]["hits"]:
                if n >= max_docs:
                    return
                if want and not want & {c["value"].lower()
                                        for c in h["metadata"].get("collaborations") or []}:
                    continue
                n += 1
                yield h["metadata"]
            nxt = page.get("links", {}).get("next")
            if not nxt or n >= max_docs:
                return
            rr = _get(nxt)
            if rr.status_code != 200:
                raise InspireError(f"INSPIRE paging failed (HTTP {rr.status_code})")
            page = rr.json()

    return total, gen()


# ── record -> metadata ──

def _title(rec: dict) -> str:
    titles = rec.get("titles") or []
    for t in titles:
        if (t.get("source") or "").lower() == "arxiv":
            return t["title"]
    return titles[0]["title"] if titles else ""


def kind_of(rec: dict) -> str:
    for dt in rec.get("document_type") or []:
        if dt in KIND_OF:
            return KIND_OF[dt]
    return "unknown"


def arxiv_id(rec: dict) -> Optional[str]:
    eps = rec.get("arxiv_eprints") or []
    return eps[0]["value"] if eps else None


def to_metadata(rec: dict, fetched_on: str) -> dict[str, Any]:
    """Map an INSPIRE record onto the service's metadata schema (flat, JSON-safe)."""
    collabs = [c["value"] for c in rec.get("collaborations") or []]
    date = rec.get("earliest_date") or ""
    year = int(date[:4]) if date[:4].isdigit() else None
    cats = [c["term"] for c in rec.get("inspire_categories") or []]
    kws = [k["value"] for k in rec.get("keywords") or [] if k.get("value")]
    meta: dict[str, Any] = {
        "kind": kind_of(rec),
        "experiment": collabs[0] if collabs else None,
        "collaborations": collabs,
        "year": year,
        "title": _title(rec),
        "inspire_id": rec.get("control_number"),
        "arxiv_id": arxiv_id(rec),
        "report_numbers": [r["value"] for r in rec.get("report_numbers") or []],
        "dois": [d["value"] for d in rec.get("dois") or []],
        "published": bool(rec.get("refereed")),
        "journal": next((p["journal_title"] for p in rec.get("publication_info") or []
                         if p.get("journal_title")), None),
        "citation_count": rec.get("citation_count"),
        "citation_count_on": fetched_on,
        "categories": cats,
        "tags": sorted({k.lower() for k in kws} | {c.lower() for c in cats}),
        "source": "inspire",
    }
    return {k: v for k, v in meta.items() if v not in (None, [], "")}


def abstract_of(rec: dict) -> str:
    ab = rec.get("abstracts") or []
    return ab[0]["value"] if ab else ""


def file_stem(rec: dict) -> str:
    """Stable, unique, filesystem-safe file name stem (PageIndex names are unique)."""
    tail = arxiv_id(rec) or next((r["value"] for r in rec.get("report_numbers") or []), "doc")
    return re.sub(r"[^A-Za-z0-9._-]+", "-", f"{rec['control_number']}_{tail}")


# ── pdf ──

def pdf_candidates(rec: dict) -> list[str]:
    """Candidate URLs, best first. Papers: INSPIRE fulltext, then arXiv. Notes: all attachments."""
    urls: list[str] = []
    docs = rec.get("documents") or []
    full = [d["url"] for d in docs if d.get("fulltext") and d.get("url")]
    urls += full or [d["url"] for d in docs if d.get("url")]
    aid = arxiv_id(rec)
    if aid:
        urls.append(f"https://arxiv.org/pdf/{aid}")
    return list(dict.fromkeys(urls))


def _download(url: str, max_bytes: int = 200 * 1024 * 1024) -> Optional[bytes]:
    global _last_arxiv
    if "arxiv.org" in url:
        with _arxiv_lock:
            wait = _ARXIV_MIN_GAP - (time.time() - _last_arxiv)
            if wait > 0:
                time.sleep(wait)
            _last_arxiv = time.time()
    r = _get(url, stream=True)
    if r.status_code != 200:
        return None
    buf = bytearray()
    for chunk in r.iter_content(1 << 16):
        buf += chunk
        if len(buf) > max_bytes:
            return None
    return bytes(buf) if bytes(buf[:5]) == b"%PDF-" else None


def fetch_pdf(rec: dict, dest: Path, max_candidates: int = 3) -> bool:
    """Download the best PDF to `dest`. Notes with several attachments: keep the largest valid PDF."""
    if dest.exists() and dest.stat().st_size > 0:
        return True
    best: Optional[bytes] = None
    tried = 0
    for url in pdf_candidates(rec):
        if tried >= max_candidates:
            break
        tried += 1
        data = _download(url)
        if data and (best is None or len(data) > len(best)):
            best = data
        if best is not None and kind_of(rec) == "paper":
            break  # one good PDF is enough for a paper
    if best is None:
        return False
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(best)
    tmp.replace(dest)
    return True


def save_extra(extra_dir: Path, rec: dict) -> None:
    """Abstract and other bulky fields live outside PageIndex metadata."""
    extra_dir.mkdir(parents=True, exist_ok=True)
    (extra_dir / f"{rec['control_number']}.json").write_text(json.dumps({
        "inspire_id": rec["control_number"], "title": _title(rec),
        "abstract": abstract_of(rec),
    }, ensure_ascii=False, indent=2))


# ── citation graph ──

_REC = re.compile(r"/literature/(\d+)")
SUMMARY_FIELDS = ",".join([
    "control_number", "titles", "earliest_date", "citation_count", "arxiv_eprints",
    "document_type", "collaborations", "number_of_pages", "documents", "report_numbers",
])


def _recid(ref_url: str) -> Optional[int]:
    m = _REC.search(ref_url or "")
    return int(m.group(1)) if m else None


def get_record(recid: int, fields: str = FIELDS) -> Optional[dict]:
    """One literature record's `metadata`, or None if INSPIRE does not know it."""
    r = _get(f"{API}/{int(recid)}", params={"fields": fields})
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise InspireError(f"INSPIRE record {recid} failed (HTTP {r.status_code})")
    return r.json()["metadata"]


def get_references(recid: int) -> list[dict]:
    """References of a record: [{label, recid (None if unresolved), title, year, arxiv_id}].
    `reference.label` is the "[54]" number as printed in the paper."""
    rec = get_record(recid, "references")
    out = []
    for ref in (rec or {}).get("references") or []:
        info = ref.get("reference") or {}
        title = (info.get("title") or {}).get("title") if isinstance(info.get("title"), dict) else None
        out.append({
            "label": str(info.get("label", "")),
            "recid": _recid((ref.get("record") or {}).get("$ref", "")),
            "title": title,
            "year": info.get("publication_info", {}).get("year") if isinstance(info.get("publication_info"), dict) else None,
            "arxiv_id": info.get("arxiv_eprint"),
        })
    return out


def get_records(recids: list[int], fields: str = SUMMARY_FIELDS, chunk: int = 40) -> dict[int, dict]:
    """Batch lookup -> {recid: metadata}. Missing ids are simply absent."""
    out: dict[int, dict] = {}
    ids = list(dict.fromkeys(int(i) for i in recids))
    for i in range(0, len(ids), chunk):
        part = ids[i:i + chunk]
        r = _get(API, params={"q": " or ".join(f"recid:{x}" for x in part),
                              "size": len(part), "fields": fields})
        if r.status_code != 200:
            raise InspireError(f"INSPIRE batch lookup failed (HTTP {r.status_code})")
        for h in r.json()["hits"]["hits"]:
            out[h["metadata"]["control_number"]] = h["metadata"]
    return out


def citing(recid: int, *, collaboration: Optional[str] = None, min_citations: Optional[int] = None,
           year_from: Optional[int] = None, limit: int = 20) -> tuple[int, list[dict]]:
    """Papers citing `recid`, most cited first: (total, records)."""
    parts = [f"refersto:recid:{int(recid)}"]
    if collaboration:
        parts.append(f"collaboration:{collaboration}")
    if min_citations:
        parts.append(f"topcite {int(min_citations)}+")
    if year_from:
        parts.append(f"date {int(year_from)}->2100")
    total, it = search(" and ".join(parts), max_docs=limit, sort="mostcited")
    return total, list(it)


def cites_any(recid: int, targets: set[int]) -> Optional[int]:
    """First of `targets` that record `recid` references, else None."""
    for ref in get_references(recid):
        if ref["recid"] in targets:
            return ref["recid"]
    return None
