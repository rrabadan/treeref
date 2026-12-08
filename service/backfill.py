"""Refresh INSPIRE-derived metadata of already indexed documents, with no re-indexing.

Fills fields added after a document was indexed (published, journal) and, with --all,
refreshes citation counts. Rewrites only the stored metadata; tree and pages are kept.

    uv run python -m service.backfill [--all] [--dry-run]
"""
from __future__ import annotations

import argparse
import datetime as dt
from typing import Any

from . import config, inspire

REFRESH = ("published", "journal", "citation_count", "citation_count_on")


def plan(docs: list[dict], records: dict[int, dict], refresh_all: bool, today: str) -> dict[str, dict]:
    """{doc_id: new metadata dict} for the documents whose metadata would change."""
    out: dict[str, dict] = {}
    for d in docs:
        meta = d.get("metadata") or {}
        rid = meta.get("inspire_id")
        if meta.get("source") != "inspire" or rid not in records:
            continue
        if not refresh_all and "published" in meta:
            continue
        fresh = inspire.to_metadata(records[rid], today)
        new = {k: v for k, v in meta.items() if k not in REFRESH}
        new.update({k: fresh[k] for k in REFRESH if k in fresh})
        new.setdefault("published", False)
        if new != meta:
            out[d["id"]] = new
    return out


def apply(client, changes: dict[str, dict]) -> int:
    store = client._api._store
    n = 0
    with store.lock():
        for doc_id, new_meta in changes.items():
            meta = store.get_meta(doc_id)
            tree, pages = store.get_tree(doc_id), store.get_pages(doc_id)
            if meta is None or tree is None or pages is None:
                continue
            meta["metadata"] = new_meta
            store.save_document(doc_id, meta, tree, pages)
            n += 1
    return n


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--all", action="store_true",
                    help="refresh every INSPIRE document (citation counts too), not only those missing 'published'")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    client = config.make_client()
    docs, offset = [], 0
    while True:
        page: dict[str, Any] = client.list_documents(limit=100, offset=offset)
        batch = page.get("documents") or []
        docs.extend(batch)
        offset += len(batch)
        if not batch or offset >= (page.get("total") or 0):
            break
    ids = [d["metadata"]["inspire_id"] for d in docs
           if (d.get("metadata") or {}).get("source") == "inspire" and d["metadata"].get("inspire_id")]
    records = inspire.get_records(ids, fields=inspire.FIELDS)
    changes = plan(docs, records, args.all, dt.date.today().isoformat())
    print(f"{len(ids)} INSPIRE documents, {len(changes)} to update")
    if args.dry_run:
        return
    print(f"updated {apply(client, changes)}")


if __name__ == "__main__":
    main()
