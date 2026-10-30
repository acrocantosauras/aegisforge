"""Unit tests for the orphan-embedding cleanup gate.

The checker script is dry-run by default; the only way to obtain a deletion
list is ``plan_deletions(..., delete=True, confirmed=True)``. These tests lock
that double-gate in place so a future edit cannot make cleanup destructive by
accident. No database is touched.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check_orphan_embeddings.py"
_spec = importlib.util.spec_from_file_location("check_orphan_embeddings", _SCRIPT)
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

plan_deletions = _module.plan_deletions

_ORPHANS = [
    {"id": "c1", "organization_id": "org-a", "owner_id": "user-a", "document_id": ""},
    {"id": "c2", "organization_id": "org-b", "owner_id": "user-b", "document_id": "ghost"},
]


def test_dry_run_never_returns_deletions() -> None:
    assert plan_deletions(_ORPHANS, delete=False, confirmed=False) == []
    assert plan_deletions(_ORPHANS, delete=False, confirmed=True) == []


def test_delete_without_confirmation_returns_nothing() -> None:
    assert plan_deletions(_ORPHANS, delete=True, confirmed=False) == []


def test_delete_with_confirmation_returns_all_orphans() -> None:
    result = plan_deletions(_ORPHANS, delete=True, confirmed=True)
    assert result == _ORPHANS
    # Ensure the planner does not mutate caller-owned data.
    assert result is not _ORPHANS
