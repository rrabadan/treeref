from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_claude_subagent_body_matches_neutral_protocol():
    agent = (ROOT / ".claude/agents/literature-researcher.md").read_text().split("---\n", 2)[2]
    doc = (ROOT / "docs/researcher-protocol.md").read_text().split("\n---\n", 1)[1]
    assert agent.strip() == doc.strip()
