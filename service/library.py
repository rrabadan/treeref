"""In-memory view of the stored library (docs + trees), refreshable."""
from __future__ import annotations

import threading
from typing import Any

import json

from . import catalog, config


class Library:
    def __init__(self, client):
        self.client = client
        self._lock = threading.RLock()
        self.docs: list[dict[str, Any]] = []
        self.trees: dict[str, list[dict]] = {}
        self.nodes: list[dict] = []
        self.reload()

    def reload(self) -> int:
        with self._lock:
            docs, offset = [], 0
            while True:
                page = self.client.list_documents(limit=100, offset=offset)
                batch = page.get("documents") or []
                docs.extend(batch)
                offset += len(batch)
                if not batch or offset >= (page.get("total") or 0):
                    break
            trees, nodes = {}, []
            for d in docs:
                iid = (d.get("metadata") or {}).get("inspire_id")
                extra = config.EXTRA / "inspire" / f"{iid}.json"
                if iid and extra.exists():
                    try:
                        d["abstract"] = json.loads(extra.read_text()).get("abstract", "")
                    except (OSError, ValueError):
                        pass
                if d.get("status") != "completed":
                    continue
                tree = self.client.get_tree(d["id"], node_summary=True,
                                            include_text=False).get("result") or []
                trees[d["id"]] = tree
                nodes.extend(catalog.flatten_tree(tree, d["name"], d["id"]))
            self.docs, self.trees, self.nodes = docs, trees, nodes
            return len(docs)

    def by_name(self, name: str) -> dict | None:
        return next((d for d in self.docs if d["name"] == name), None)

    def names_to_ids(self, names: list[str] | None) -> set[str] | None:
        if not names:
            return None
        return {d["id"] for d in self.docs if d["name"] in set(names)}
