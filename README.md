# TreeRef

A retrieval service that lets AI agents read high-energy-physics (HEP) literature the way a person does:
find the right paper, open its table of contents, and read only the pages that matter, with exact page citations.

TreeRef is a read-only [MCP](https://modelcontextprotocol.io) server over a local library of PDFs. It is built on
[PageIndex](https://github.com/VectifyAI/PageIndex) (the `pageindex` Python package, MIT licensed), which turns each
document into a hierarchical tree index instead of vector chunks. TreeRef adds the HEP-specific layer on top:
InspireHEP ingest, citation-graph navigation, author-list trimming, guarded auto-indexing, and agent protocols.

- **No LLM at query time.** Only indexing calls a model (by default through your Claude subscription, no API key).
- **Works with any MCP-capable client.** The `.claude/agents/` folder is a Claude Code convenience, not a requirement.
- **Papers and your own notes.** Published papers and collaboration notes come from INSPIRE with metadata filled in
  automatically; internal notes are indexed from your own PDFs.

## Contents
1. [Quick start](#quick-start)
2. [Choose the indexing model](#choose-the-indexing-model)
3. [Add documents](#add-documents)
4. [Serve and connect a client](#serve-and-connect-a-client)
5. [Tools](#tools)
6. [Agents](#agents)
7. [Citation graph and auto-indexing](#citation-graph-and-auto-indexing)
8. [Storage](#storage)
9. [Limitations](#limitations)
10. [Development](#development)

## Quick start
Requirements: Python 3.12+, [uv](https://docs.astral.sh/uv/), and, for the default indexing route, the
[`claude` CLI](https://claude.com/claude-code) logged in to a Claude account.

```bash
git clone https://github.com/rrabadan/treeref.git && cd treeref
uv sync

# 1. Preview what an INSPIRE query would cost, without spending anything
uv run python -m service.ingest_inspire --collaboration LHCb --year 2026 \
    --status published --kind paper --max-docs 5 --dry-run

# 2. Index it (same command without --dry-run)

# 3. Serve the library
uv run python -m service.server        # http://127.0.0.1:8765/mcp
```
Then point your MCP client at that URL (see [Serve and connect a client](#serve-and-connect-a-client)).

## Choose the indexing model
Indexing is the only step that calls an LLM. PageIndex routes it through LiteLLM, so any LiteLLM model works.
The default needs no key.

| to use | `--index-model` / `HEP_INDEX_MODEL` | credentials |
|---|---|---|
| Claude subscription (default) | `claude-code/haiku` | none (logged-in `claude` CLI) |
| Gemini (Google AI Studio) | `gemini/gemini-3.5-flash` | `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) |
| Gemini on Vertex | `vertex_ai/gemini-3.5-flash` | `VERTEXAI_PROJECT`, `VERTEXAI_LOCATION`, gcloud credentials |
| Anthropic API | `anthropic/claude-haiku-5-5` | `ANTHROPIC_API_KEY` |
| OpenAI | `gpt-5-mini` | `OPENAI_API_KEY` |
| OpenRouter / local | `openrouter/<model>`, `ollama/<model>` | `OPENROUTER_API_KEY`, `OLLAMA_API_BASE` |

Put keys in `.env` (copy `.env.example`; it never overrides variables already set in your shell). Missing
credentials are detected before anything is downloaded or spent.

```bash
uv run python -m service.ingest_inspire --collaboration ATLAS --year 2023 --index-model gemini/gemini-3.5-flash ...
HEP_INDEX_MODEL=gemini/gemini-3.5-flash uv run python -m service.server    # also used for auto-indexing
```

Notes:
- The model only summarizes tree nodes, so a cheap one is enough.
- `claude-code/` models index in PageIndex's *flash* mode only. Other providers can also run *standard* mode, which
  builds the tree with the LLM and needs the document to have a section hierarchy.
- Each document's metadata records `indexed_with` (provenance only; switching models never re-indexes by itself,
  use `--force` to re-index).
- Budgets (`HEP_AUTO_INDEX_*`) are counted in tokens whichever provider is used. For a paid API a token cap is a
  spending cap, so set it deliberately.
- API-key routes are checked for credentials and wiring but have not been exercised against a live key.

## Add documents

### From InspireHEP
Papers and collaboration notes, with metadata (collaboration, year, report numbers, DOI, journal, citation count,
categories) filled in automatically. Always dry-run first, because indexing spends tokens.

```bash
uv run python -m service.ingest_inspire --collaboration ATLAS --year 2022-2024 \
    --topic "higgs,diphoton" --kind paper,note --max-docs 10 --dry-run
```

| option | meaning |
|---|---|
| `--collaboration LHCb` | exact collaboration, same count as the INSPIRE website facet; `ATLAS,CMS` is an OR (sub-groups such as "LHCb RICH" are dropped) |
| `--status published\|preprint` | published = refereed; preprint = not yet published and has an arXiv id |
| `--journal "Phys.Rev.D"` | journal abbreviation |
| `--kind` | `paper` (journal articles), `note`, `thesis`, `proceedings`, or `any` (no type filter) |
| `--year`, `--topic`, `--category`, `--min-citations` | further filters |
| `--sort mostcited\|mostrecent` | which records `--max-docs` keeps |
| `--query '<raw INSPIRE query>'` | extra raw INSPIRE query terms |
| `--workers N` | parallel download and indexing (default 4; `1` = sequential) |
| `--mode flash\|standard`, `--max-pages N`, `--keep-authors` | indexing options |

PDFs and metadata sidecars land in `pdfs/inspire/`; abstracts in `.pageindex/inspire/`. Re-runs skip unchanged
files (changing citation counts do not trigger re-indexing). arXiv requests are spaced globally; lower `--workers`
if your model provider starts rate-limiting.

**Author lists are trimmed.** Collaboration papers end with pages of names and affiliations. Before indexing,
`service/trim.py` detects a *trailing* author list (a local rule, no LLM) and indexes a copy without it. Page numbers
are unchanged, the original PDF is kept, and the metadata records it (`indexed_pages: "1-8 of 19"`). On a large
ATLAS paper this cut indexing from about 126k to 42k tokens. Reference pages are kept.

**Papers without section headings** (for example PRL-style Letters of 10 to 16 pages) make flash mode fail with
"no layout structure". Standard mode does not help, because the model finds no sections either. Use
`--max-flat-pages 40` to accept them as one summarised node per page (PageIndex refuses that past 10 pages).
These papers get page-level navigation only.

**Cost.** Flash-mode indexing used roughly 3k to 7k tokens per page in practice, depending on the paper. The dry-run
estimate is an upper bound for collaboration papers because it ignores author-list trimming.

### Your own PDFs
Internal notes, theses, or any other PDF. Put them under `pdfs/` with an optional `<name>.meta.json` sidecar:
```json
{"kind": "internal_note", "experiment": "ATLAS", "year": 2024, "title": "...", "tags": ["higgs"]}
```
then run `uv run python -m service.ingest`. For a single file you can skip the sidecar and use flags, which override
it and are written back to it:

```bash
uv run python -m service.ingest pdfs/internal/note.pdf --kind internal_note --title "Bs to J/psi eta" \
    --experiment LHCb --year 2021 --report-number LHCb-ANA-2021-027 --version v1r0 --status draft \
    --tag primary --summary "..."
```
`--set key=value` adds any other field, and `--tag primary` marks a main reference. Metadata is part of the stored
record, so changing it re-indexes the document.

Notes are not peer reviewed, so agents are told to cite them with their version and status and to report
disagreements with published papers instead of picking one. A note's own reference list is its only citation graph.

**Stored page text.** PageIndex extracts page text with PyPDF2, which can drop special glyphs: `(1.29 ± 0.13 ± 0.10)×10⁻⁵`
may come out as `(1.290.130:10)10 5`. Documents with `kind: internal_note` are therefore stored with
[pymupdf4llm](https://github.com/pymupdf/PyMuPDF4LLM) (markdown with tables, `±`, `×` and exponents; see
`service/extract.py`); the tree is still built by PageIndex. Papers keep PyPDF2. Override with
`--extractor auto|pypdf2|pymupdf4llm`; the choice is recorded as `text_extractor`. It falls back to PyPDF2 if the
page counts differ. PyMuPDF is AGPL licensed: fine for local use, but check it before redistributing.

### Refreshing metadata
Fields added after a document was indexed (`published`, `journal`) and citation counts can be refreshed from INSPIRE
without re-indexing and at no token cost:
```bash
uv run python -m service.backfill [--all] [--dry-run]
```

## Serve and connect a client
```bash
uv run python -m service.server                      # HTTP, http://127.0.0.1:8765/mcp
uv run python -m service.server --transport stdio    # for clients that launch the server themselves
```
Example client entry (`.mcp.json` for Claude Code):
```json
{"mcpServers": {"treeref": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```
Clients read their MCP configuration at start, so restart after changing it. After ingesting while the server is
running, call `reload_library`. The server's `instructions` carry the retrieval rules and the orchestrator loop, so
any MCP client receives them. The server binds to localhost only.

## Tools
Typical flow: `list_documents` → `search_tree` → `get_document_structure` → `get_page_content`, citing (document, page).

| tool | purpose |
|---|---|
| `list_documents` | filter by kind, collaboration, year, category, min_citations, `published`, `journal`, `doi`, tags, free text, or exact `arxiv_id` / `inspire_id` / `report_number` |
| `search_tree` | lexical (BM25) shortlist of tree nodes, optionally scoped to documents |
| `get_document`, `get_document_structure` | document metadata; the tree, or one branch of it |
| `get_page_content` | exact pages, e.g. `"12-14"` |
| `get_references`, `get_citations` | citation graph for INSPIRE-sourced documents |
| `indexing_status` | progress of background indexing jobs and remaining budget |
| `reload_library` | pick up newly indexed documents |
| `request_indexing`, `ingest_documents` | orchestrator only, see below |

## Agents
TreeRef defines two roles, with prompts written to work in any harness:

- **Researchers** answer one focused question and return a cited report. They get the read-only tools only and must
  never be given `request_indexing`. Prompt: [`docs/researcher-protocol.md`](docs/researcher-protocol.md). For Claude
  Code, `.claude/agents/literature-researcher.md` is a verbatim copy (a test keeps them in sync).
- **The orchestrator** spawns researchers in parallel, one sub-question each, and handles papers that are not indexed
  yet. Protocol: [`docs/orchestrator-protocol.md`](docs/orchestrator-protocol.md).

A researcher that needs a paper that is not in the library returns a structured `BLOCKED` report instead of a final
answer. The orchestrator requests indexing, waits, and resumes the same named subagent so its progress is kept.

## Citation graph and auto-indexing
For INSPIRE-sourced documents, agents can follow citations and have missing papers indexed without a human in the loop.
Because nobody approves each request, the server enforces the limits (`service/autoindex.py`) and an agent cannot
change them.

| tool | who | what |
|---|---|---|
| `get_references(doc, label="54")` | researchers | what "[54]" is, its citation count, whether it is already indexed |
| `get_citations(doc, collaboration, min_citations, year_min)` | researchers | later papers citing it, with indexed status |
| `request_indexing(inspire_ids, reason, source_doc)` | orchestrator only | download and index in the background (citation graph only) |
| `ingest_documents(documents, mode="flash")` | orchestrator only | ingest seed local or uploaded PDFs, `inspire:` / `arxiv:` ids, or URLs |
| `indexing_status(job_id)` | everyone | job progress and remaining budget |

- **Graph-only:** a paper may be requested only if it cites, or is cited by, a document already in the library.
- **Budget (defaults):** 5 documents and 300k indexing tokens per rolling 24 hours, 2 papers per request, and at most
  60 pages actually indexed (after trimming, checked before any tokens are spent). Override with
  `HEP_AUTO_INDEX_MAX_DOCS_PER_DAY`, `HEP_AUTO_INDEX_MAX_TOKENS_PER_DAY`, `HEP_AUTO_INDEX_MAX_PER_REQUEST`,
  `HEP_AUTO_INDEX_MAX_PAGES`.
- **Kill switch:** `touch .pageindex/DISABLE_AUTO_INDEX` stops new requests and queued papers immediately; delete the
  file to re-enable.
- **Audit:** every request, refusal and outcome is appended to `.pageindex/index_ledger.jsonl`.
- **Orchestrator-only is enforced by tool allowlists**, not by the server: keep `request_indexing` out of every
  researcher definition.

## Storage
Everything lives under `.pageindex/` (git-ignored): `manifest.json` and `docs/<id>/{doc,pages,tree}.json` are
PageIndex's own format (written compact; do not reformat in place), `inspire/` holds abstracts and cached reference
lists, `index_ledger.jsonl` is the audit log, and `DISABLE_AUTO_INDEX` is the kill switch. Deleting the folder also
deletes the audit log and budget history. `pdfs/` holds the source PDFs.

## Limitations
- Indexing is text-based: equations, tables and figures can extract poorly, and agents are told to flag garbled pages.
  Scanned PDFs need OCR before indexing.
- `search_tree` is lexical, so reformulations and synonyms matter. For papers indexed as flat per-page nodes it
  searches page summaries, which can miss specifics such as a particular number or table.
- Embedding-based routing for very large libraries is not implemented.
- `citation_count` is a snapshot. Be polite to INSPIRE and arXiv: the fetcher honours rate limits and spaces arXiv
  requests, so keep `--max-docs` modest.
- `mcp` is pinned to `<2` (FastMCP API).

## Development
```bash
uv run pytest        # no network, no LLM
```

## Acknowledgements
[PageIndex](https://github.com/VectifyAI/PageIndex) by VectifyAI does the document indexing; literature metadata and
the citation graph come from [InspireHEP](https://inspirehep.net).
