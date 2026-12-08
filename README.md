# TreeRef: retrieval service for HEP literature (PageIndex + MCP + InspireHEP)

Read-only MCP server over a local PageIndex store, for orchestrator/subagent research.
Queries never call an LLM; only indexing does (by default via your Claude subscription, `claude-code/haiku`).

**Built on [PageIndex](https://github.com/VectifyAI/PageIndex)** (the `pageindex` Python package, MIT, vectorless tree-index RAG by VectifyAI):
it builds and stores the document trees and page text; this repo adds the HEP-specific layer on top (INSPIRE ingest,
citation graph, author-list trimming, guarded auto-indexing, MCP serving, agent protocols).

It works with any MCP-capable harness; `.claude/agents/` is only a Claude Code convenience (see Serve).

## 0. Choose the indexing model (subscription or API keys)
Indexing is the only step that calls an LLM, and PageIndex routes it through LiteLLM, so any LiteLLM
model works. The default needs no key: your Claude subscription via the `claude` CLI.

| to use | `--index-model` / `HEP_INDEX_MODEL` | credentials |
|---|---|---|
| Claude subscription (default) | `claude-code/haiku` | none (logged-in `claude` CLI) |
| Gemini (Google AI Studio) | `gemini/gemini-3.5-flash` | `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) |
| Gemini on Vertex | `vertex_ai/gemini-3.5-flash` | `VERTEXAI_PROJECT`, `VERTEXAI_LOCATION`, gcloud credentials |
| Anthropic API | `anthropic/claude-haiku-5-5` | `ANTHROPIC_API_KEY` |
| OpenAI | `gpt-5-mini` | `OPENAI_API_KEY` |
| OpenRouter / local | `openrouter/<model>`, `ollama/<model>` | `OPENROUTER_API_KEY`, `OLLAMA_API_BASE` |

Put keys in `.env` (copy `.env.example`; it never overrides variables already set in your shell) or the
environment. Examples:
```bash
uv run python -m service.ingest_inspire --collaboration ATLAS --year 2023 --index-model gemini/gemini-3.5-flash ...
HEP_INDEX_MODEL=gemini/gemini-3.5-flash uv run python -m service.server   # model used for auto-indexing too
```
Note: Gemini models only run in `standard` mode, which needs a section hierarchy; heading-less Letters fail there too (use
`--max-flat-pages`, see below). `gemini-2.5-flash` is no longer offered to new accounts.

Missing credentials are detected **before** anything is downloaded or spent. Each document's metadata records
`indexed_with` (provenance only: switching models alone never re-indexes; use `--force` to re-index).
The index model only summarizes nodes, so a cheap model is enough. Retrieval by agents makes no LLM call here.
Budgets (`HEP_AUTO_INDEX_*`) are counted in tokens whichever provider is used; for a paid API a token cap is
a spending cap, so set it deliberately. Only the default route was tested end to end here; API models are
checked for credentials and wiring, but have not been run against a live key.

## 1. Get documents in

**From InspireHEP** (papers and collaboration notes; metadata is filled in automatically):
```bash
# ALWAYS dry-run first: indexing spends your subscription
uv run python -m service.ingest_inspire --collaboration ATLAS --year 2022-2024 \
    --topic "higgs,diphoton" --kind paper,note --max-docs 10 --dry-run
# then the same command without --dry-run
```
Filters: `--collaboration LHCb` (exact, same count as the website facet; a comma list `ATLAS,CMS` is OR, with
sub-groups such as "LHCb RICH" dropped), `--status published|preprint` (published = refereed; preprint = not yet published, has an arXiv id),
`--journal "Phys.Rev.D"`, `--kind paper` (journal-article type; `proceedings`, `note`, `thesis` are separate kinds; `any` = no type
filter, which matches the website's "Published" count: LHCb + published = 963),
`--sort mostcited|mostrecent` (which records `--max-docs` keeps). Example, the 30 most recent published LHCb papers:
`--collaboration LHCb --kind paper --status published --sort mostrecent --max-docs 30`.
Documents are downloaded and indexed in parallel (`--workers`, default 4; `1` = sequential). arXiv requests stay
spaced globally; lower `--workers` if the subscription or API starts rate-limiting.
Papers without section headings (PRL-style Letters, 10-16 pages) make flash mode fail with "no layout structure";
`--mode standard` does not help (the model finds no sections either, and `claude-code/` cannot run it).
Use `--max-flat-pages 40` to accept them as one summarised node per page (PageIndex refuses that past 10 pages).
Other options: `--category Experiment-HEP`, `--min-citations N`, `--max-pages N`, `--query '<raw INSPIRE>'`,
`--mode standard`. Results are ordered by citation count so `--max-docs` keeps the most cited.
PDFs and sidecars land in `pdfs/inspire/`; abstracts in `.pageindex/inspire/`.
Re-runs skip unchanged files (citation counts changing do not trigger re-indexing).

**Author lists are trimmed.** Collaboration papers end with pages of names and affiliations. Before
indexing, `service/trim.py` detects a *trailing* author list (local rule, no LLM) and indexes a copy
without it (a temporary file, deleted after indexing). Page numbers are unchanged, the original PDF is kept, and the metadata records it
(`indexed_pages: "1-8 of 19"`). Measured on one ATLAS paper: 125,837 -> 42,195 indexing tokens.
Disable with `--keep-authors`. Only trailing lists are removed; a list at the front is left alone.

**Cost:** observed flash-mode indexing was ~2.7k tokens/page (15-page NLP paper) to ~6.6k tokens/page
(19-page ATLAS paper, before trimming). Notes report no page count, so their estimate is a lower bound;
for collaboration papers the dry-run estimate is an upper bound because it ignores trimming.

**Stored page text.** PageIndex extracts page text with PyPDF2, which drops special glyphs: in an LHCb analysis
note `(1.29 ± 0.13 ± 0.10)×10⁻⁵` came out as `(1.290.130:10)10 5`. Documents with `kind: internal_note` are
therefore stored with pymupdf4llm (markdown with tables, ±, ×, exponents; `service/extract.py`); the tree is still
built by PageIndex. Papers keep PyPDF2. Override with `--extractor auto|pypdf2|pymupdf4llm`; the choice is recorded
as `text_extractor` in the metadata, so switching re-indexes. Falls back to PyPDF2 if the page counts differ.
Note: PyMuPDF is AGPL-licensed; fine for local use, mind it if you redistribute.

**Your own PDFs** (internal notes, etc.): put them in `pdfs/` with an optional `<name>.meta.json`
(`{"kind":"internal_note","experiment":"ATLAS","year":2024,"title":"...","tags":["higgs"]}`), then
`uv run python -m service.ingest`.
For a single note you can skip the sidecar and use flags (they override it and are written back to it, so a plain
re-run is a no-op): `uv run python -m service.ingest pdfs/internal/note.pdf --kind internal_note --title "..."
--experiment LHCb --year 2021 --report-number LHCb-ANA-2021-027 --version v1r0 --status draft --tag primary
--summary "..."`; `--set key=value` adds any other field. `--tag primary` marks a main reference. Changing metadata
re-indexes the document (it is part of the stored record).

Metadata added after a document was indexed (`published`, `journal`) or refreshed citation counts can be filled in
without re-indexing, at no token cost: `uv run python -m service.backfill [--all] [--dry-run]`.

## 2. Serve
```bash
uv run python -m service.server     # http://127.0.0.1:8765/mcp (--transport stdio also works)
```
Claude Code reads `.mcp.json` at session start (restart after changes). Call `reload_library` after
ingesting while the server runs. The server `instructions` carry the retrieval rules and the orchestrator loop,
so any MCP client receives them.

**Subagents.** Claude Code: `.claude/agents/literature-researcher.md` (a verbatim copy of
[`docs/researcher-protocol.md`](docs/researcher-protocol.md), kept in sync by a test). Other harnesses: use that
document as the subagent prompt, give it only the read-only tools, and never `request_indexing`.

**Storage** (all under `.pageindex/`, git-ignored): `manifest.json` and `docs/<id>/{doc,pages,tree}.json` are
PageIndex's own format (written compact; do not reformat in place); `inspire/` abstracts and cached reference
lists; `index_ledger.jsonl` audit log; `DISABLE_AUTO_INDEX` kill switch. Deleting the folder also deletes the
audit log and budget history. `pdfs/` holds the source PDFs.

## Tools
`list_documents` (kind, collaboration, year, category, min_citations, `published`, `journal`, `doi`, tags, text, or exact
`arxiv_id` / `inspire_id` / `report_number`) -> `search_tree` (lexical BM25 shortlist of tree nodes)
-> `get_document_structure(doc[, node_id])` -> `get_page_content(doc, pages)`. Cite (document, page).

## 3. Following the citation graph (unattended)
For INSPIRE-sourced documents, agents can follow citations and have missing papers indexed
**without a human in the loop**. Because nobody approves each request, the server enforces the limits
(`service/autoindex.py`), and an agent cannot change them:

| tool | who | what |
|---|---|---|
| `get_references(doc, label="54")` | researchers | what "[54]" is, its citation count, whether it is already indexed (`indexed_as`) |
| `get_citations(doc, collaboration, min_citations, year_min)` | researchers | later papers citing it, with indexed status |
| `request_indexing(inspire_ids, reason, source_doc)` | **orchestrator only** | download + index in the background (citation-graph only) |
| `ingest_documents(documents, mode="flash")` | **orchestrator only** | ingest seed local/uploaded PDFs, `inspire:`/`arxiv:` IDs, or URLs |
| `indexing_status(job_id)` | everyone | job progress and remaining budget |

- **Graph-only:** a paper may be requested only if it is cited by, or cites, a document already in the library.
- **Budget (defaults):** 5 documents and 300k indexing tokens per rolling 24 h, 2 papers per request, at most
  60 pages actually indexed (after author-list trimming, checked after download and before any tokens are spent).
  Override with `HEP_AUTO_INDEX_MAX_DOCS_PER_DAY`, `..._MAX_TOKENS_PER_DAY`, `..._MAX_PER_REQUEST`, `..._MAX_PAGES`.
- **Kill switch:** `touch .pageindex/DISABLE_AUTO_INDEX` stops new requests and queued papers immediately;
  delete the file to re-enable.
- **Audit:** every request, refusal and outcome is appended to `.pageindex/index_ledger.jsonl`.
- **Orchestrator-only is enforced by tool allowlists:** `.claude/agents/literature-researcher.md` does not list
  `request_indexing`. Keep it that way for any other subagent definition. A paper a researcher needs but cannot
  find is reported with its `inspire_id`; the orchestrator then calls `request_indexing` and polls `indexing_status`
  (about 20 s for a 6-page paper; minutes for a long one). The library reloads itself when a paper finishes.
- **A blocked researcher keeps its work.** It returns a structured BLOCKED report instead of a final answer; after
  indexing, the orchestrator resumes that same named subagent with `SendMessage`. See
  [`docs/orchestrator-protocol.md`](docs/orchestrator-protocol.md) (researcher prompt for any harness: [`docs/researcher-protocol.md`](docs/researcher-protocol.md)).
- Internal notes and other non-INSPIRE documents have no citation graph.

## Limitations
- Indexing is text-based: equations, tables and figures can extract poorly; agents should flag garbled pages.
- `search_tree` is lexical: reformulation/synonyms matter. Embedding-based routing for large
  libraries is planned (phase B) and only worth enabling after a recall evaluation.
- INSPIRE `citation_count` is a snapshot. Be polite to INSPIRE/arXiv: the fetcher honours rate limits
  and spaces arXiv requests; keep `--max-docs` modest.
- `mcp` is pinned `<2` (FastMCP API).

## Tests
`uv run pytest` (no network, no LLM)
