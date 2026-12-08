import base64
import json
from pathlib import Path

from service.autoindex import Ledger, Policy
from service.seed_ingest import ingest_seed_documents

FAKE_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"


def _make_harness(tmp_path: Path, **overrides):
    pdf_dir = tmp_path / "pdfs"
    storage = tmp_path / ".pageindex"
    ledger = Ledger(storage / "index_ledger.jsonl")
    policy = Policy(max_pages=20)
    calls = []
    reloads = [0]

    def fake_ingest(path: Path, meta: dict, mode: str, force: bool):
        calls.append((path, meta, mode, force))
        return "indexed", 1234

    defaults = dict(
        pdf_dir=pdf_dir,
        disable_file=storage / "DISABLE_AUTO_INDEX",
        ledger=ledger,
        policy=policy,
        by_name=lambda n: None,
        fetch_inspire_record=lambda recid: {"control_number": recid, "title": "Paper"},
        search_inspire_arxiv=lambda aid: None,
        prepare_inspire=lambda rec: (
            _write_dummy(pdf_dir / "inspire" / f"{rec['control_number']}.pdf"),
            {"kind": "paper", "inspire_id": rec["control_number"], "tags": ["hep-ex"]},
        ),
        download_url=lambda url: FAKE_PDF,
        pages_to_index=lambda p: 5,
        ingest_fn=fake_ingest,
        on_change=lambda: reloads.__setitem__(0, reloads[0] + 1),
        now=lambda: 1000.0,
    )
    defaults.update(overrides)
    return defaults, calls, reloads, ledger


def _write_dummy(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(FAKE_PDF)
    return path


def test_local_pdf_ingest_with_sidecar_and_tags(tmp_path: Path):
    local_pdf = _write_dummy(tmp_path / "notes" / "CMS-AN-2023.pdf")
    local_pdf.with_suffix(".meta.json").write_text(
        json.dumps({"kind": "internal_note", "tags": ["zmm"]}),
        encoding="utf-8",
    )
    kwargs, calls, reloads, ledger = _make_harness(tmp_path)

    out = ingest_seed_documents(
        [{"source": str(local_pdf), "tags": ["core"]}],
        **kwargs,
    )
    assert out["reloaded"] is True
    assert reloads[0] == 1
    assert out["results"][0]["status"] == "indexed"
    assert out["results"][0]["doc_id"] == "CMS-AN-2023.pdf"
    _, meta, _, _ = calls[0]
    assert meta["kind"] == "internal_note"
    assert meta["tags"] == ["core", "zmm"]
    assert any(e["event"] == "seed_done" for e in ledger.events())


def test_inline_base64_upload_and_validation(tmp_path: Path):
    kwargs, calls, reloads, _ = _make_harness(tmp_path, max_inline_bytes=1024)
    b64 = base64.b64encode(FAKE_PDF).decode("ascii")

    out = ingest_seed_documents(
        [{"filename": "../../secret/remote_an", "content_base64": b64, "tags": ["core"]}],
        **kwargs,
    )
    assert out["reloaded"] is True
    res = out["results"][0]
    assert res["status"] == "indexed"
    assert res["doc_id"] == "remote_an.pdf"
    assert (tmp_path / "pdfs" / "uploads" / "remote_an.pdf").is_file()

    # Non-PDF rejected
    bad_b64 = base64.b64encode(b"not a pdf").decode("ascii")
    out_bad = ingest_seed_documents(
        [{"filename": "bad.pdf", "content_base64": bad_b64}],
        **kwargs,
    )
    assert out_bad["results"][0]["status"] == "failed"

    # Oversized upload rejected
    big_b64 = base64.b64encode(b"%PDF-" + b"0" * 2048).decode("ascii")
    out_big = ingest_seed_documents(
        [{"filename": "big.pdf", "content_base64": big_b64}],
        **kwargs,
    )
    assert out_big["results"][0]["status"] == "failed"


def test_inspire_arxiv_url_and_existing_doc(tmp_path: Path):
    kwargs, calls, reloads, _ = _make_harness(
        tmp_path,
        by_name=lambda n: {"name": "already.pdf"} if n == "already.pdf" else None,
    )
    out = ingest_seed_documents(
        [
            {"source": "inspire:2643451", "tags": ["core"]},
            {"source": "arxiv:2305.12345", "tags": ["broad"]},
            {"source": "https://example.org/notes/note.pdf", "tags": ["broad"]},
            {"source": "already.pdf"},
        ],
        **kwargs,
    )
    statuses = [r["status"] for r in out["results"]]
    assert statuses == ["indexed", "indexed", "indexed", "skipped"]
    assert out["reloaded"] is True
    assert len(calls) == 3


def test_kill_switch_page_cap_and_allowed_roots(tmp_path: Path):
    local_pdf = _write_dummy(tmp_path / "outside" / "note.pdf")
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()

    # Allowed roots enforcement
    kwargs, _, _, _ = _make_harness(tmp_path, allowed_roots=[allowed_dir])
    out_root = ingest_seed_documents([{"source": str(local_pdf)}], **kwargs)
    assert out_root["results"][0]["status"] == "failed"

    # Max pages refusal
    kwargs2, _, _, _ = _make_harness(tmp_path, pages_to_index=lambda p: 99)
    out_pages = ingest_seed_documents([{"source": str(local_pdf)}], **kwargs2)
    assert out_pages["results"][0]["status"] == "refused"

    # Kill switch
    kwargs3, _, _, ledger = _make_harness(tmp_path)
    kwargs3["disable_file"].parent.mkdir(parents=True, exist_ok=True)
    kwargs3["disable_file"].touch()
    out_kill = ingest_seed_documents([{"source": str(local_pdf)}], **kwargs3)
    assert out_kill["disabled"] is True
    assert out_kill["results"][0]["status"] == "refused"
    assert any(e["event"] == "seed_refused" for e in ledger.events())
