"""Shared configuration and client construction."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_env() -> None:
    """Read API keys from <project>/.env (never overrides variables already set)."""
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    except ImportError:  # python-dotenv ships with pageindex; tolerate its absence
        pass


_load_env()


STORAGE = Path(os.environ.get("HEP_STORAGE", ROOT / ".pageindex"))
PDF_DIR = Path(os.environ.get("HEP_PDF_DIR", ROOT / "pdfs"))
# Everything lives under STORAGE; PageIndex itself only touches manifest.json and docs/.
INSPIRE_DIR = STORAGE / "inspire"                      # abstracts and cached reference lists
LEDGER = STORAGE / "index_ledger.jsonl"                # audit log of auto-index requests
DISABLE_AUTO_INDEX = STORAGE / "DISABLE_AUTO_INDEX"    # create this file = kill switch
INDEX_MODEL = os.environ.get("HEP_INDEX_MODEL", "claude-code/haiku")
HOST = os.environ.get("HEP_HOST", "127.0.0.1")
PORT = int(os.environ.get("HEP_PORT", "8765"))


class ModelConfigError(RuntimeError):
    """The chosen indexing model cannot be used as configured."""


def require_credentials(model: str) -> None:
    """Fail early, before any tokens are spent, if `model` cannot be called.

    * `claude-code/<m>`: uses your Claude subscription through the `claude` CLI (no API key).
    * anything else is routed by LiteLLM (`gemini/...`, `anthropic/...`, `vertex_ai/...`,
      `openrouter/...`, `ollama/...`, bare OpenAI names) and needs that provider's credentials.
    """
    import shutil

    if model.startswith("claude-code/"):
        if not shutil.which("claude"):
            raise ModelConfigError(
                f"{model!r} runs on your Claude subscription through the `claude` CLI, "
                "which was not found on PATH. Install and log in to Claude Code, or choose an "
                "API model, e.g. --index-model gemini/gemini-2.5-flash")
        return
    import litellm

    try:
        check = litellm.validate_environment(model)
    except Exception as e:  # unknown provider/model naming
        raise ModelConfigError(f"cannot resolve model {model!r}: {e}") from e
    if not check.get("keys_in_environment"):
        missing = check.get("missing_keys") or ["(provider credentials)"]
        raise ModelConfigError(
            f"model {model!r} needs credentials: set one of {', '.join(missing)} "
            f"in the environment or in {ROOT / '.env'} (see .env.example)")


def make_client(index_model: str | None = None):
    """Local-mode PageIndex client. Queries never call an LLM; only ingestion does."""
    from pageindex import PageIndexClient

    from . import extract

    client = PageIndexClient(index={"model": index_model or INDEX_MODEL,
                                    "storage_path": str(STORAGE)})
    extract.install(client)
    return client
