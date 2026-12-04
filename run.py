"""Index every PDF in ./pdfs with PageIndex (local mode) via your Claude subscription
(default) or API keys (.env), print each tree, then ask a question."""
import json, sys
from pathlib import Path
import os
from pageindex import PageIndexClient
from service import config

config.require_credentials(config.INDEX_MODEL)
client = PageIndexClient(
    index=config.INDEX_MODEL,    # cheap model: only summarizes/refines the tree (HEP_INDEX_MODEL)
    chat=os.environ.get("HEP_CHAT_MODEL", "claude-code/sonnet"),   # e.g. gemini/gemini-2.5-pro
)

docs = {}
for pdf in sorted(Path("pdfs").glob("*.pdf")):
    try:
        docs[pdf.name] = client.get_document_id(pdf.name)
        print(f"Reusing stored index for {pdf.name}", flush=True)
    except Exception:
        print(f"Indexing {pdf.name} ...", flush=True)
        docs[pdf.name] = client.submit_document(str(pdf))["doc_id"]

for name, doc_id in docs.items():
    print(f"\n=== {name} ({doc_id}) ===")
    print(json.dumps(client.get_tree(doc_id), indent=2)[:3000])

question = " ".join(sys.argv[1:]) or "Summarize the main contribution of this document."
for name, doc_id in docs.items():
    print(f"\n--- Q on {name}: {question}")
    print(client.chat(question, doc_id=doc_id))
