"""Policy-enforced, unattended indexing of INSPIRE papers requested by agents.

There is no human in the loop, so the server enforces every limit itself and an
agent cannot raise them:
  * graph-only: a paper may be requested only if it is cited by, or cites, a
    document that is already in the library;
  * rolling 24 h budget on documents and indexing tokens, plus per-request and
    per-paper (pages after author-list trimming) caps;
  * one background worker, strictly sequential;
  * kill switch: create the file  <extra>/DISABLE_AUTO_INDEX  (checked per request
    and again before each queued paper starts);
  * append-only audit ledger (JSON lines) of every request, refusal and outcome.

All external actions (INSPIRE, download, indexing) are injected, so the policy can
be tested without network or LLM calls.
"""
from __future__ import annotations

import json
import os
import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


@dataclass
class Policy:
    max_docs_per_day: int = 5
    max_tokens_per_day: int = 300_000
    max_per_request: int = 2
    max_pages: int = 60            # pages actually indexed (after author-list trimming)
    tokens_per_page: int = 6000    # conservative estimate (observed 2.7k-6.6k)
    default_pages: int = 20        # assumed when INSPIRE reports no page count (notes)
    window_s: float = 24 * 3600

    @classmethod
    def from_env(cls) -> "Policy":
        d = cls()
        for name in ("max_docs_per_day", "max_tokens_per_day", "max_per_request", "max_pages",
                     "tokens_per_page", "default_pages"):
            v = os.environ.get("HEP_AUTO_INDEX_" + name.upper())
            if v:
                setattr(d, name, int(v))
        return d


class Ledger:
    """Append-only JSONL audit log; also the source of truth for the rolling budget."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def append(self, event: str, now: float, **fields) -> None:
        rec = {"ts": round(now, 3), "event": event, **fields}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    def events(self) -> list[dict]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def usage(self, now: float, window_s: float) -> tuple[int, int]:
        """(documents, tokens) actually spent in the window."""
        docs = tokens = 0
        for e in self.events():
            if e.get("event") == "done" and now - e["ts"] <= window_s and e.get("tokens", 0) > 0:
                docs += 1
                tokens += int(e["tokens"])
        return docs, tokens


@dataclass
class Item:
    recid: int
    record: dict
    reason: str
    source: str
    est_tokens: int
    state: str = "queued"          # queued | running | done | skipped | failed | refused
    detail: str = ""
    tokens: int = 0
    name: str = ""


@dataclass
class Job:
    id: str
    items: list[Item] = field(default_factory=list)


class AutoIndexer:
    def __init__(self, *, policy: Policy, ledger: Ledger, disable_file: Path,
                 indexed_recids: Callable[[], set[int]],
                 graph_check: Callable[[int], Optional[str]],
                 fetch_record: Callable[[int], Optional[dict]],
                 prepare: Callable[[dict], tuple[Path, dict]],
                 pages_to_index: Callable[[Path], int],
                 ingest: Callable[[Path, dict], tuple[str, int]],
                 on_change: Callable[[], None] = lambda: None,
                 now: Callable[[], float] = time.time,
                 start_worker: bool = True):
        self.policy, self.ledger, self.disable_file = policy, ledger, disable_file
        self._indexed, self._graph, self._fetch = indexed_recids, graph_check, fetch_record
        self._prepare, self._pages, self._ingest = prepare, pages_to_index, ingest
        self._on_change, self._now = on_change, now
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._active: dict[int, Item] = {}      # recid -> queued/running item (reservations)
        self._q: "queue.Queue[tuple[Job, Item]]" = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        if start_worker:
            self._worker = threading.Thread(target=self._run, daemon=True, name="auto-index")
            self._worker.start()

    # ── budget ──

    def disabled(self) -> bool:
        return self.disable_file.exists()

    def budget(self) -> dict:
        now = self._now()
        docs, tokens = self.ledger.usage(now, self.policy.window_s)
        with self._lock:
            r_docs = len(self._active)
            r_tokens = sum(i.est_tokens for i in self._active.values())
        p = self.policy
        return {
            "enabled": not self.disabled(),
            "window_hours": p.window_s / 3600,
            "documents": {"used": docs, "reserved": r_docs, "limit": p.max_docs_per_day,
                          "remaining": max(p.max_docs_per_day - docs - r_docs, 0)},
            "tokens": {"used": tokens, "reserved": r_tokens, "limit": p.max_tokens_per_day,
                       "remaining": max(p.max_tokens_per_day - tokens - r_tokens, 0)},
            "max_per_request": p.max_per_request, "max_pages": p.max_pages,
        }

    def _fits(self, est_tokens: int, exclude: Optional[Item] = None) -> Optional[str]:
        """None if one more document of est_tokens fits the rolling budget, else the reason."""
        now = self._now()
        docs, tokens = self.ledger.usage(now, self.policy.window_s)
        with self._lock:
            others = [i for i in self._active.values() if i is not exclude]
        docs += len(others)
        tokens += sum(i.est_tokens for i in others)
        p = self.policy
        if docs + 1 > p.max_docs_per_day:
            return f"daily document budget exhausted ({p.max_docs_per_day}/24h)"
        if tokens + est_tokens > p.max_tokens_per_day:
            return (f"daily token budget would be exceeded (~{tokens:,} used/reserved + "
                    f"~{est_tokens:,} needed > {p.max_tokens_per_day:,})")
        return None

    # ── request (synchronous validation, then queue) ──

    def request(self, recids: list[int], reason: str, source: str = "") -> dict:
        now = self._now()
        reason = (reason or "").strip()[:500]
        ids = list(dict.fromkeys(int(i) for i in recids))
        decisions: list[dict] = []
        job = Job(id=uuid.uuid4().hex[:10])

        def refuse(recid, why):
            decisions.append({"inspire_id": recid, "accepted": False, "reason": why})
            self.ledger.append("refused", now, inspire_id=recid, why=why, reason=reason, source=source)

        if self.disabled():
            for r in ids:
                refuse(r, "auto-indexing is disabled (kill switch file present)")
            return {"job_id": None, "decisions": decisions, "budget": self.budget()}
        if not reason:
            for r in ids:
                refuse(r, "a reason is required")
            return {"job_id": None, "decisions": decisions, "budget": self.budget()}

        indexed = self._indexed()
        accepted = 0
        for recid in ids:
            if recid in indexed:
                decisions.append({"inspire_id": recid, "accepted": False, "reason": "already indexed"})
                continue
            with self._lock:
                if recid in self._active:
                    decisions.append({"inspire_id": recid, "accepted": False,
                                      "reason": "already queued or running"})
                    continue
            if accepted >= self.policy.max_per_request:
                refuse(recid, f"per-request cap of {self.policy.max_per_request} reached")
                continue
            why_graph = self._graph(recid)
            if not why_graph:
                refuse(recid, "not cited by, and does not cite, any document in the library")
                continue
            try:
                rec = self._fetch(recid)
            except Exception as e:  # network trouble must not break the request
                refuse(recid, f"could not fetch the INSPIRE record ({e})")
                continue
            if not rec:
                refuse(recid, "INSPIRE has no such record")
                continue
            pages = min(rec.get("number_of_pages") or self.policy.default_pages, self.policy.max_pages)
            est = pages * self.policy.tokens_per_page
            blocked = self._fits(est)
            if blocked:
                refuse(recid, blocked)
                continue
            item = Item(recid=recid, record=rec, reason=reason, source=source, est_tokens=est)
            with self._lock:
                self._active[recid] = item
            job.items.append(item)
            accepted += 1
            decisions.append({"inspire_id": recid, "accepted": True, "via": why_graph,
                              "estimated_tokens": est})
            self.ledger.append("requested", now, inspire_id=recid, via=why_graph, reason=reason,
                               source=source, est_tokens=est)
        if job.items:
            with self._lock:
                self._jobs[job.id] = job
            for it in job.items:
                self._q.put((job, it))
        return {"job_id": job.id if job.items else None, "decisions": decisions,
                "budget": self.budget()}

    # ── worker ──

    def _run(self) -> None:
        while True:
            job, item = self._q.get()
            try:
                self._process(item)
            finally:
                with self._lock:
                    self._active.pop(item.recid, None)
                self._q.task_done()

    def _finish(self, item: Item, state: str, detail: str = "", tokens: int = 0) -> None:
        item.state, item.detail, item.tokens = state, detail, tokens
        self.ledger.append("done" if state == "done" else state, self._now(),
                           inspire_id=item.recid, detail=detail, tokens=tokens,
                           doc=item.name, reason=item.reason, source=item.source)

    def _process(self, item: Item) -> None:
        if self.disabled():
            return self._finish(item, "refused", "kill switch was set before this paper started")
        item.state = "running"
        try:
            pdf, meta = self._prepare(item.record)
            item.name = pdf.name
            pages = self._pages(pdf)
            if pages > self.policy.max_pages:
                return self._finish(item, "refused",
                                    f"{pages} pages to index exceeds the {self.policy.max_pages}-page cap")
            est = pages * self.policy.tokens_per_page
            item.est_tokens = est
            blocked = self._fits(est, exclude=item)
            if blocked:
                return self._finish(item, "refused", blocked)
            status, tokens = self._ingest(pdf, meta)
            self._finish(item, "skipped" if status == "skipped" else "done",
                         f"{status}, {pages} pages indexed", tokens)
            if status != "skipped":
                self._on_change()
        except Exception as e:  # one failure must not kill the worker
            self._finish(item, "failed", f"{type(e).__name__}: {e}")

    # ── status ──

    def status(self, job_id: Optional[str] = None) -> dict:
        with self._lock:
            jobs = [self._jobs[job_id]] if job_id in self._jobs else (
                [] if job_id else list(self._jobs.values())[-5:])
        if job_id and not jobs:
            return {"error": f"unknown job_id {job_id!r}", "budget": self.budget()}
        return {
            "jobs": [{"job_id": j.id, "items": [
                {"inspire_id": i.recid, "state": i.state, "detail": i.detail,
                 "tokens": i.tokens, "document": i.name or None} for i in j.items],
                "finished": all(i.state in ("done", "skipped", "failed", "refused") for i in j.items)}
                for j in jobs],
            "budget": self.budget(),
        }

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """Test helper: block until the queue is drained."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self._q.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False
