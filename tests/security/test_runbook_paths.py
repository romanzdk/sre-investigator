import os

import pytest

from sre_investigator.sources import RunbookStore

RUNBOOK = """<!-- SYNTHETIC runbook -->
service: orders-etl
symptoms: missing column, schema
updated: 2026-03-01
---
Check the upstream schema change.
"""


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "runbooks"
    r.mkdir()
    (r / "schema.md").write_text(RUNBOOK)
    return r


def test_runbook_found_by_service_and_symptom(root):
    hit = RunbookStore(root).find("orders-etl", "missing column in load")
    assert hit is not None
    assert hit.name == "schema.md"
    assert len(hit.version) == 12
    assert hit.updated == "2026-03-01"
    assert "upstream schema" in hit.text


def test_other_service_gets_nothing(root):
    assert RunbookStore(root).find("billing-sync", "missing column") is None


def test_symptom_with_path_segments_reads_nothing_outside(root, tmp_path):
    (tmp_path / "secret.md").write_text(RUNBOOK.replace("Check", "SECRET"))
    assert RunbookStore(root).find("orders-etl", "../secret.md") is None


def test_symlink_escaping_root_is_ignored(root, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text(RUNBOOK.replace("symptoms: missing column, schema", "symptoms: disk full"))
    os.symlink(outside, root / "evil.md")
    assert RunbookStore(root).find("orders-etl", "disk full") is None


def test_subdirectories_are_not_searched(root):
    sub = root / "nested"
    sub.mkdir()
    (sub / "x.md").write_text(RUNBOOK.replace("schema", "quota"))
    assert RunbookStore(root).find("orders-etl", "quota") is None
