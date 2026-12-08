"""Index PDFs into the local store with metadata. Idempotent by name + SHA-256.
This is the only step that spends LLM calls (indexing model, via your subscription)."""
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

from . import config, trim

# Fields that legitimately change between INSPIRE fetches; never a reason to re-index.
VOLATILE_KEYS = ("citation_count", "citation_count_on", "indexed_with", "published", "journal")


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_meta(pdf: Path) -> dict:
    side = pdf.with_suffix(".meta.json")
    meta = json.loads(side.read_text()) if side.exists() else {}
    meta.setdefault("kind", "unknown")
    return meta


def stored(client, name: str):
    try:
        doc_id = client.get_document_id(name)
    except Exception:
        return None
    return doc_id, client.get_document(doc_id)


def _stable(meta: dict) -> dict:
    return {k: v for k, v in meta.items() if k not in VOLATILE_KEYS}


def ingest_pdf(client, pdf: Path, meta: dict, mode: str = "flash",
               force: bool = False, trim_authors: bool = True,
               model: str = "") -> tuple[str, int]:
    """Index one PDF. Returns (status, tokens) with status in
    {"skipped", "indexed", "reindexed"}. Skips when file hash and stable metadata match.

    With trim_authors, a trailing collaboration author list is left out of the
    indexed copy (see service/trim.py). The hash is of the ORIGINAL file (a
    re-saved subset is not byte-reproducible); the trim decision is part of the
    metadata, so a changed rule or file triggers a re-index."""
    meta = {k: v for k, v in meta.items()
            if k not in ("indexed_pages", "trimmed", "trim_version")}
    meta["sha256"] = sha256(pdf)
    if model:
        meta["indexed_with"] = model   # provenance only; switching models alone never re-indexes
    keep, trim_meta = trim.analyse(pdf) if trim_authors else (None, {})
    meta.update(trim_meta)
    found = stored(client, pdf.name)
    status = "indexed"
    if found:
        doc_id, info = found
        if _stable(info.get("metadata") or {}) == _stable(meta) and not force:
            return "skipped", 0
        client.delete_document(doc_id)
        status = "reindexed"
    if keep:  # the trimmed copy is only an input: PageIndex stores page text, not the PDF
        with tempfile.TemporaryDirectory(prefix="treeref-") as tmp:
            res = client.submit_document(str(trim.materialize(pdf, keep, Path(tmp))),
                                         mode=mode, metadata=meta)
    else:
        res = client.submit_document(str(pdf), mode=mode, metadata=meta)
    tokens = (res.get("usage") or {}).get("total_tokens") or 0
    return status, int(tokens)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("paths", nargs="*", type=Path, default=[config.PDF_DIR])
    ap.add_argument("--mode", choices=["flash", "standard"], default="flash")
    ap.add_argument("--force", action="store_true", help="re-index even if unchanged")
    ap.add_argument("--index-model", default=config.INDEX_MODEL,
                    help="indexing model: claude-code/haiku (subscription, default) or any "
                         "LiteLLM id with API keys, e.g. gemini/gemini-2.5-flash")
    ap.add_argument("--keep-authors", action="store_true",
                    help="do not trim a trailing collaboration author list")
    args = ap.parse_args()

    pdfs: list[Path] = []
    for p in args.paths:
        pdfs += sorted(p.glob("*.pdf")) if p.is_dir() else [p]
    try:
        config.require_credentials(args.index_model)
    except config.ModelConfigError as e:
        raise SystemExit(f"error: {e}")
    client = config.make_client(args.index_model)
    for pdf in pdfs:
        print(f"{pdf.name}: ", end="", flush=True)
        status, tokens = ingest_pdf(client, pdf, load_meta(pdf), args.mode, args.force,
                                      trim_authors=not args.keep_authors, model=args.index_model)
        print(f"{status}" + (f" ({tokens} tokens)" if tokens else ""))


if __name__ == "__main__":
    main()
