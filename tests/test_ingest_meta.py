import argparse

import pytest

from service import ingest


def parse(*argv):
    ap = argparse.ArgumentParser()
    ingest.add_metadata_args(ap)
    return ap.parse_args(list(argv))


def test_cli_overrides_sidecar_and_merges_tags():
    side = {"kind": "unknown", "tags": ["b-physics"], "year": 2020}
    meta, changed = ingest.apply_cli_metadata(
        side, parse("--kind", "internal_note", "--year", "2021", "--tag", "primary",
                    "--status", "draft", "--version", "v1r0"))
    assert changed
    assert meta["kind"] == "internal_note" and meta["year"] == 2021
    assert meta["tags"] == ["b-physics", "primary"]
    again, _ = ingest.apply_cli_metadata(meta, parse("--tag", "primary", "--tag", "b-physics"))
    assert again["tags"] == ["b-physics", "primary"]    # idempotent, order preserved
    assert meta["status"] == "draft" and meta["version"] == "v1r0"
    assert side["kind"] == "unknown"            # input not mutated


def test_set_parses_json_or_string_and_rejects_bad_pairs():
    meta, _ = ingest.apply_cli_metadata({}, parse("--set", "lumi_fb=6", "--set", "stage=ANA"))
    assert meta["lumi_fb"] == 6 and meta["stage"] == "ANA"
    with pytest.raises(SystemExit):
        ingest.apply_cli_metadata({}, parse("--set", "novalue"))


def test_no_flags_means_unchanged():
    meta, changed = ingest.apply_cli_metadata({"kind": "paper"}, parse())
    assert not changed and meta == {"kind": "paper"}
    with pytest.raises(SystemExit):
        parse("--status", "bogus")
