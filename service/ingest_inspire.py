"""Fetch HEP literature from InspireHEP, download PDFs, index them with PageIndex.

Always start with --dry-run: indexing spends your Claude subscription
(observed flash-mode cost: ~3k-7k tokens per page; HEP papers with many
sections are at the high end, so treat estimates as rough).

  uv run python -m service.ingest_inspire --collaboration ATLAS --year 2023 \
      --topic higgs --kind paper --max-docs 5 --dry-run
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import multiprocessing
from concurrent.futures import Executor, ProcessPoolExecutor, as_completed
from pathlib import Path

from . import config, inspire
from .ingest import ingest_pdf

TOKENS_PER_PAGE = 6000  # observed: 6.6k/page (19-page ATLAS paper), 2.7k/page (15-page NLP paper)


class NoPdf(RuntimeError):
    pass


def prepare_record(rec: dict, out_dir: Path) -> tuple[Path, dict]:
    """Download the record's PDF (cached), write its sidecar and abstract file.
    Returns (pdf_path, metadata). Raises NoPdf if no valid PDF could be fetched."""
    pdf = out_dir / f"{inspire.file_stem(rec)}.pdf"
    if not inspire.fetch_pdf(rec, pdf):
        raise NoPdf("no valid PDF could be downloaded")
    meta = inspire.to_metadata(rec, dt.date.today().isoformat())
    inspire.save_extra(config.INSPIRE_DIR, rec)
    pdf.with_suffix(".meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    return pdf, meta


_CLIENT = None   # one PageIndex client per worker process


def index_job(pdf: str, meta: dict, mode: str, trim_authors: bool, model: str,
              max_flat_pages: int | None = None) -> tuple[str, int]:
    """Runs in a worker process. pdfium (used by author-list trimming and PageIndex's flash
    parser) is not thread-safe: threads crashed with `free(): invalid pointer`. Processes are safe;
    the store's file lock serialises the final writes."""
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = config.make_client(model)
    return ingest_pdf(_CLIENT, Path(pdf), meta, mode, trim_authors=trim_authors, model=model,
                      max_flat_pages=max_flat_pages)


def make_executor(workers: int) -> Executor:
    return ProcessPoolExecutor(max_workers=max(1, workers),
                               mp_context=multiprocessing.get_context("spawn"))


def parse_years(s: str | None) -> tuple[int | None, int | None]:
    if not s:
        return None, None
    a, _, b = s.partition("-")
    return int(a), int(b or a)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--collaboration", help="e.g. LHCb, or a comma list (OR): ATLAS,CMS")
    ap.add_argument("--year", help="2023 or 2022-2024")
    ap.add_argument("--topic", help="title terms, comma-separated (ANDed), e.g. 'higgs,diphoton'")
    ap.add_argument("--kind", default="paper,note",
                    help="comma list of: paper, note, thesis, proceedings, or any (no type filter)")
    ap.add_argument("--category", help="INSPIRE category, e.g. Experiment-HEP")
    ap.add_argument("--status", choices=["published", "preprint"],
                    help="published = refereed; preprint = not yet published (default: both)")
    ap.add_argument("--journal", help='INSPIRE journal abbreviation, e.g. "Phys.Rev.D"')
    ap.add_argument("--min-citations", type=int)
    ap.add_argument("--query", help="raw INSPIRE query fragment, ANDed with the rest")
    ap.add_argument("--max-docs", type=int, default=10)
    ap.add_argument("--sort", choices=["mostcited", "mostrecent"], default="mostcited",
                    help="which records --max-docs keeps (default: most cited)")
    ap.add_argument("--workers", type=int, default=4,
                    help="documents downloaded/indexed in parallel (default 4); 1 = sequential. "
                         "Lower it if your subscription or API starts rate-limiting")
    ap.add_argument("--max-flat-pages", type=int, metavar="N",
                    help="accept documents without section headings (e.g. PRL-style Letters) as one "
                         "summarised node per page, up to N pages (PageIndex's own cap is 10)")
    ap.add_argument("--max-pages", type=int, help="skip records longer than this")
    ap.add_argument("--mode", choices=["flash", "standard"], default="flash")
    ap.add_argument("--index-model", default=config.INDEX_MODEL,
                    help="indexing model: claude-code/haiku (subscription, default) or any "
                         "LiteLLM id with API keys, e.g. gemini/gemini-3.5-flash")
    ap.add_argument("--keep-authors", action="store_true",
                    help="do not trim a trailing collaboration author list before indexing")
    ap.add_argument("--dry-run", action="store_true",
                    help="list matches and estimated cost; download and index nothing")
    ap.add_argument("--out", type=Path, default=config.PDF_DIR / "inspire")
    args = ap.parse_args(argv)

    y0, y1 = parse_years(args.year)
    names = inspire.collaboration_names(args.collaboration)
    # one name: INSPIRE's exact facet filter (same count as the website); several: OR query, then
    # drop sub-groups (e.g. "LHCb RICH") client-side
    facets = {"collaboration": names[0]} if len(names) == 1 else None
    q = inspire.build_query(
        collaboration=None if facets else args.collaboration, year_from=y0, year_to=y1, topic=args.topic,
        kinds=tuple(k.strip() for k in args.kind.split(",") if k.strip() and k.strip() != "any"),
        category=args.category, min_citations=args.min_citations, extra=args.query,
        status=args.status, journal=args.journal)
    total, records = inspire.search(
        q, max_docs=args.max_docs, sort=args.sort, facets=facets,
        only_collaborations=names if len(names) > 1 else None)
    print(f"INSPIRE query: {q}" + (f"  [facet collaboration={names[0]}]" if facets else "") + f"\n{total} matching records; considering up to {args.max_docs} ({"most cited" if args.sort == "mostcited" else "most recent"} first)")

    today = dt.date.today().isoformat()
    selected, pages = [], 0
    for rec in records:
        n = rec.get("number_of_pages") or 0
        if args.max_pages and n and n > args.max_pages:
            print(f"  skip {rec['control_number']}: {n} pages > --max-pages")
            continue
        if not inspire.pdf_candidates(rec):
            print(f"  skip {rec['control_number']}: no PDF available")
            continue
        selected.append(rec)
        pages += n
        print(f"  {rec['control_number']:>8}  {inspire.kind_of(rec):<9} "
              f"{(rec.get('earliest_date') or '')[:4]}  {n or '?':>4}p  "
              f"cit={rec.get('citation_count', 0):<5} {inspire._title(rec)[:80]}")

    est = pages * TOKENS_PER_PAGE
    unknown = sum(1 for r in selected if not r.get("number_of_pages"))
    print(f"\n{len(selected)} documents, ~{pages} pages, estimated indexing cost ~{est:,} tokens"
          + (f" (lower bound: {unknown} document(s) have unknown page count)" if unknown else "")
          + ("" if args.keep_authors else
             "\nnote: trailing collaboration author lists are trimmed before indexing, so the "
             "real cost of large collaboration papers is usually well below this estimate"))
    if args.dry_run or not selected:
        print("dry run: nothing downloaded or indexed" if args.dry_run else "nothing to do")
        return 0

    try:
        config.require_credentials(args.index_model)
    except config.ModelConfigError as e:
        raise SystemExit(f"error: {e}")
    counts = {"skipped": 0, "indexed": 0, "reindexed": 0, "failed": 0}
    spent = 0

    with make_executor(args.workers) as pool:
        futures = {}
        for rec in selected:   # downloads run here (arXiv spacing stays global); indexing in workers
            stem = inspire.file_stem(rec)
            try:
                pdf, meta = prepare_record(rec, args.out)
                futures[pool.submit(index_job, str(pdf), meta, args.mode,
                                    not args.keep_authors, args.index_model,
                                    args.max_flat_pages)] = stem
            except Exception as e:
                counts["failed"] += 1
                print(f"  {stem}: FAILED ({e})", file=sys.stderr, flush=True)
        for fut in as_completed(futures):
            stem = futures[fut]
            try:
                status, tokens = fut.result()
                counts[status] += 1
                spent += tokens
                print(f"  {stem}: {status}" + (f" ({tokens:,} tokens)" if tokens else ""), flush=True)
            except Exception as e:  # one bad record must not abort the run
                counts["failed"] += 1
                print(f"  {stem}: FAILED ({e})", file=sys.stderr, flush=True)
    print(f"\ndone: {counts}; indexing tokens used: {spent:,}")
    print("If the server is running, call the reload_library tool to pick up new documents.")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
