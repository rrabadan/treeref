"""Index PDFs into the local store with metadata. Idempotent by name + SHA-256.
This is the only step that spends LLM calls (indexing model, via your subscription)."""
from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from pathlib import Path

from . import config, extract, trim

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


STATUSES = ("draft", "reviewed", "approved", "superseded")


def add_metadata_args(ap: argparse.ArgumentParser) -> None:
    g = ap.add_argument_group("metadata (single PDF only; overrides and updates the .meta.json sidecar)")
    g.add_argument("--title")
    g.add_argument("--kind", help="e.g. internal_note (default for non-INSPIRE: unknown)")
    g.add_argument("--experiment", help="e.g. LHCb")
    g.add_argument("--year", type=int)
    g.add_argument("--report-number", dest="report_number")
    g.add_argument("--version", help="document version, e.g. v1r0")
    g.add_argument("--status", choices=STATUSES)
    g.add_argument("--summary", help="one or two sentences on what the document covers")
    g.add_argument("--tag", action="append", default=[],
                   help="repeatable; 'primary' marks a main reference")
    g.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                   help="any other metadata field (value parsed as JSON if possible)")


def apply_cli_metadata(meta: dict, args: argparse.Namespace) -> tuple[dict, bool]:
    """Overlay CLI metadata on the sidecar's. Returns (meta, changed)."""
    meta = dict(meta)
    changed = False
    for key in ("title", "kind", "experiment", "year", "report_number", "version", "status",
                "summary"):
        val = getattr(args, key, None)
        if val is not None:
            meta[key] = val
            changed = True
    if args.tag:
        tags = [str(t) for t in meta.get("tags") or []]   # keep order: reordering would re-index
        meta["tags"] = tags + [t for t in dict.fromkeys(args.tag) if t not in tags]
        changed = True
    for item in args.set:
        key, sep, raw = item.partition("=")
        if not sep or not key.strip():
            raise SystemExit(f"error: --set expects KEY=VALUE, got {item!r}")
        try:
            val = json.loads(raw)
        except ValueError:
            val = raw
        meta[key.strip()] = val
        changed = True
    return meta, changed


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
               model: str = "", extractor: str = "auto",
               max_flat_pages: int | None = None) -> tuple[str, int]:
    """Index one PDF. Returns (status, tokens) with status in
    {"skipped", "indexed", "reindexed"}. Skips when file hash and stable metadata match.

    With trim_authors, a trailing collaboration author list is left out of the
    indexed copy (see service/trim.py). The hash is of the ORIGINAL file (a
    re-saved subset is not byte-reproducible); the trim decision is part of the
    metadata, so a changed rule or file triggers a re-index."""
    if max_flat_pages:
        # Letters without section headings get one "Page N" node per page; PageIndex refuses
        # that past 10 pages. Raising the cap keeps them (with per-page summaries).
        from pageindex.flash import api as flash_api
        flash_api.FLAT_TREE_MAX_NODES = max(flash_api.FLAT_TREE_MAX_NODES, max_flat_pages)
    meta = {k: v for k, v in meta.items()
            if k not in ("indexed_pages", "trimmed", "trim_version")}
    meta["sha256"] = sha256(pdf)
    if extractor == "auto":
        # internal notes are LaTeX/Word analysis documents whose numbers and tables matter
        extractor = extract.NAME if meta.get("kind") == "internal_note" else "pypdf2"
    meta.pop("text_extractor", None)
    if extractor == extract.NAME:
        meta["text_extractor"] = extract.NAME   # part of the stable metadata: switching re-indexes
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
            with extract.use(extractor):
                res = client.submit_document(str(trim.materialize(pdf, keep, Path(tmp))),
                                             mode=mode, metadata=meta)
    else:
        with extract.use(extractor):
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
    ap.add_argument("--max-flat-pages", type=int, metavar="N",
                    help="accept documents without section headings as one summarised node per "
                         "page, up to N pages (PageIndex's own cap is 10)")
    ap.add_argument("--extractor", choices=["auto", "pypdf2", extract.NAME], default="auto",
                    help="stored page-text extractor; auto = pymupdf4llm for internal notes "
                         "(keeps symbols, numbers, tables), PyPDF2 otherwise")
    add_metadata_args(ap)
    args = ap.parse_args()

    pdfs: list[Path] = []
    for p in args.paths:
        pdfs += sorted(p.glob("*.pdf")) if p.is_dir() else [p]
    _, wants_meta = apply_cli_metadata({}, args)
    if wants_meta and len(pdfs) != 1:
        raise SystemExit("error: metadata flags apply to exactly one PDF; "
                         f"got {len(pdfs)} (use per-file .meta.json sidecars for several)")
    try:
        config.require_credentials(args.index_model)
    except config.ModelConfigError as e:
        raise SystemExit(f"error: {e}")
    client = config.make_client(args.index_model)
    for pdf in pdfs:
        print(f"{pdf.name}: ", end="", flush=True)
        meta, changed = apply_cli_metadata(load_meta(pdf), args)
        if changed:   # persist, so a plain re-run keeps the metadata instead of re-indexing
            pdf.with_suffix(".meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=2))
        status, tokens = ingest_pdf(client, pdf, meta, args.mode, args.force,
                                      trim_authors=not args.keep_authors, model=args.index_model,
                                      extractor=args.extractor, max_flat_pages=args.max_flat_pages)
        print(f"{status}" + (f" ({tokens} tokens)" if tokens else ""))


if __name__ == "__main__":
    main()
