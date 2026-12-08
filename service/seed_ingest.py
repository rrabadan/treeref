"""Seed document ingestion for orchestrator MCP calls (local paths, inline uploads, IDs/URLs)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .autoindex import Ledger, Policy
from .ingest import load_meta

DEFAULT_MAX_INLINE_BYTES = 25 * 1024 * 1024


def max_inline_bytes_from_env() -> int:
    val = os.environ.get("HEP_INGEST_MAX_BYTES", "").strip()
    return int(val) if val.isdigit() else DEFAULT_MAX_INLINE_BYTES


def allowed_roots_from_env() -> list[Path] | None:
    raw = os.environ.get("HEP_INGEST_ALLOWED_ROOTS", "").strip()
    if not raw:
        return None
    return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


def _safe_pdf_filename(name: str, fallback: str = "uploaded.pdf") -> str:
    base = Path(name or fallback).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    if not cleaned:
        cleaned = fallback
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    return cleaned


def _merge_meta(base_meta: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base_meta)
    extra_meta = item.get("metadata") or {}
    if isinstance(extra_meta, dict):
        merged.update(extra_meta)
    if item.get("kind"):
        merged["kind"] = str(item["kind"])
    merged.setdefault("kind", "unknown")

    existing_tags = [str(t) for t in (merged.get("tags") or [])]
    caller_tags = [str(t) for t in (item.get("tags") or [])]
    all_tags = sorted(set(existing_tags) | set(caller_tags))
    if all_tags:
        merged["tags"] = all_tags
    return merged


def _write_pdf_atomic(dest: Path, raw: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    tmp.write_bytes(raw)
    tmp.replace(dest)


def _is_within_roots(path: Path, allowed_roots: list[Path] | None) -> bool:
    if not allowed_roots:
        return True
    return any(path.is_relative_to(root) for root in allowed_roots)


def ingest_seed_documents(
    documents: list[dict[str, Any]],
    *,
    mode: str = "flash",
    pdf_dir: Path,
    disable_file: Path,
    ledger: Ledger,
    policy: Policy,
    by_name: Callable[[str], Optional[dict[str, Any]]],
    fetch_inspire_record: Callable[[int], Optional[dict[str, Any]]],
    search_inspire_arxiv: Callable[[str], Optional[dict[str, Any]]],
    prepare_inspire: Callable[[dict[str, Any]], tuple[Path, dict[str, Any]]],
    download_url: Callable[[str], Optional[bytes]],
    pages_to_index: Callable[[Path], int],
    ingest_fn: Callable[[Path, dict[str, Any], str, bool], tuple[str, int]],
    on_change: Callable[[], None] = lambda: None,
    now: Callable[[], float] = time.time,
    max_inline_bytes: int | None = None,
    allowed_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Ingest user-supplied seed PDFs (local path, base64 upload, inspire:/arxiv:/URL)."""
    ts = now()
    if disable_file.exists():
        results = [
            {
                "source": str(d.get("source") or d.get("filename") or ""),
                "doc_id": None,
                "status": "refused",
                "tokens": 0,
                "error": "indexing disabled by DISABLE_AUTO_INDEX",
            }
            for d in documents
        ]
        ledger.append("seed_refused", ts, reason="DISABLE_AUTO_INDEX", count=len(documents))
        return {"disabled": True, "results": results, "reloaded": False}

    byte_cap = max_inline_bytes if max_inline_bytes is not None else max_inline_bytes_from_env()
    roots = allowed_roots if allowed_roots is not None else allowed_roots_from_env()
    results: list[dict[str, Any]] = []
    changed = False

    for item in documents:
        source = str(item.get("source") or "").strip()
        filename = str(item.get("filename") or "").strip()
        content_b64 = item.get("content_base64")
        force = bool(item.get("force", False))
        label = source or filename or "<unnamed>"

        try:
            pdf_path, meta, doc_id_override = _resolve_one(
                item=item,
                source=source,
                filename=filename,
                content_b64=content_b64,
                force=force,
                pdf_dir=pdf_dir,
                byte_cap=byte_cap,
                allowed_roots=roots,
                by_name=by_name,
                fetch_inspire_record=fetch_inspire_record,
                search_inspire_arxiv=search_inspire_arxiv,
                prepare_inspire=prepare_inspire,
                download_url=download_url,
            )
            if pdf_path is None:
                # Already indexed by doc_name
                ledger.append("seed_skipped", now(), source=label, doc_id=doc_id_override)
                results.append(
                    {
                        "source": label,
                        "doc_id": doc_id_override,
                        "status": "skipped",
                        "tokens": 0,
                    }
                )
                continue

            pages = pages_to_index(pdf_path)
            if pages > policy.max_pages:
                reason = f"page count {pages} exceeds max_pages cap ({policy.max_pages})"
                ledger.append("seed_refused", now(), source=label, reason=reason, pages=pages)
                results.append(
                    {
                        "source": label,
                        "doc_id": pdf_path.name,
                        "status": "refused",
                        "tokens": 0,
                        "error": reason,
                    }
                )
                continue

            status, tokens = ingest_fn(pdf_path, meta, mode, force)
            if status in ("indexed", "reindexed"):
                changed = True
            event = "seed_skipped" if status == "skipped" else "seed_done"
            ledger.append(event, now(), source=label, doc_id=pdf_path.name, status=status, tokens=tokens)
            results.append(
                {
                    "source": label,
                    "doc_id": pdf_path.name,
                    "status": status,
                    "tokens": tokens,
                }
            )
        except Exception as exc:
            ledger.append("seed_failed", now(), source=label, error=str(exc))
            results.append(
                {
                    "source": label,
                    "doc_id": None,
                    "status": "failed",
                    "tokens": 0,
                    "error": str(exc),
                }
            )

    if changed:
        on_change()
    return {"results": results, "reloaded": changed}


def _resolve_one(
    *,
    item: dict[str, Any],
    source: str,
    filename: str,
    content_b64: Any,
    force: bool,
    pdf_dir: Path,
    byte_cap: int,
    allowed_roots: list[Path] | None,
    by_name: Callable[[str], Optional[dict[str, Any]]],
    fetch_inspire_record: Callable[[int], Optional[dict[str, Any]]],
    search_inspire_arxiv: Callable[[str], Optional[dict[str, Any]]],
    prepare_inspire: Callable[[dict[str, Any]], tuple[Path, dict[str, Any]]],
    download_url: Callable[[str], Optional[bytes]],
) -> tuple[Optional[Path], dict[str, Any], Optional[str]]:
    # 1. Inline base64 upload (remote MCP client without shared filesystem)
    if content_b64 is not None:
        if not filename and not source:
            raise ValueError("inline content_base64 upload requires 'filename'")
        safe_name = _safe_pdf_filename(filename or source)
        try:
            raw = base64.b64decode(str(content_b64), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"invalid base64 payload for {safe_name}: {exc}") from exc
        if len(raw) > byte_cap:
            raise ValueError(
                f"inline PDF '{safe_name}' exceeds max size ({len(raw)} > {byte_cap} bytes)"
            )
        if raw[:5] != b"%PDF-":
            raise ValueError(f"uploaded payload '{safe_name}' is not a valid PDF (%PDF- header missing)")
        dest = pdf_dir / "uploads" / safe_name
        _write_pdf_atomic(dest, raw)
        meta = _merge_meta({"kind": "internal_note", "source": "upload"}, item)
        return dest, meta, None

    if not source:
        raise ValueError("document entry must specify 'source' or ('filename' + 'content_base64')")

    lower = source.lower()

    # 2. Public IDs & HTTP(S) URLs
    if lower.startswith("inspire:"):
        rec_str = source.split(":", 1)[1].strip()
        if not rec_str.isdigit():
            raise ValueError(f"invalid INSPIRE record id: {source!r}")
        recid = int(rec_str)
        rec = fetch_inspire_record(recid)
        if not rec:
            raise ValueError(f"INSPIRE record {recid} not found")
        pdf, base_meta = prepare_inspire(rec)
        return pdf, _merge_meta(base_meta, item), None

    if lower.startswith("arxiv:"):
        aid = source.split(":", 1)[1].strip()
        if not aid:
            raise ValueError("empty arXiv identifier")
        rec = search_inspire_arxiv(aid)
        if rec:
            pdf, base_meta = prepare_inspire(rec)
            return pdf, _merge_meta(base_meta, item), None
        safe_aid = re.sub(r"[^A-Za-z0-9._-]+", "_", aid)
        url = f"https://arxiv.org/pdf/{aid}"
        raw = download_url(url)
        if not raw or raw[:5] != b"%PDF-":
            raise ValueError(f"failed to download valid PDF for arXiv:{aid}")
        dest = pdf_dir / "remote" / f"arxiv_{safe_aid}.pdf"
        _write_pdf_atomic(dest, raw)
        meta = _merge_meta({"kind": "paper", "arxiv_id": aid, "source": "arxiv"}, item)
        return dest, meta, None

    if lower.startswith("http://") or lower.startswith("https://"):
        raw = download_url(source)
        if not raw or raw[:5] != b"%PDF-":
            raise ValueError(f"failed to download valid PDF from URL: {source}")
        url_name = source.rstrip("/").split("/")[-1] or "remote.pdf"
        digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:8]
        stem = Path(_safe_pdf_filename(filename or url_name)).stem
        dest = pdf_dir / "remote" / f"{stem}_{digest}.pdf"
        _write_pdf_atomic(dest, raw)
        meta = _merge_meta({"kind": "paper", "source_url": source}, item)
        return dest, meta, None

    # 3. Local/shared filesystem path or existing library document name
    candidate = Path(source).expanduser()
    if candidate.is_file():
        resolved = candidate.resolve()
        if not _is_within_roots(resolved, allowed_roots):
            raise PermissionError(f"local path '{resolved}' is outside HEP_INGEST_ALLOWED_ROOTS")
        if resolved.suffix.lower() != ".pdf":
            raise ValueError(f"only .pdf files are supported: {resolved}")
        with resolved.open("rb") as fh:
            if fh.read(5) != b"%PDF-":
                raise ValueError(f"file is not a valid PDF (%PDF- header missing): {resolved}")
        base_meta = load_meta(resolved)
        return resolved, _merge_meta(base_meta, item), None

    existing = by_name(source)
    if existing and not force:
        return None, {}, existing["name"]

    raise FileNotFoundError(f"document source not found locally or in library: {source!r}")
