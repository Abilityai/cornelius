"""Per-source sync state (JSON, written atomically, kept with the host-local data)."""
from __future__ import annotations

import json
from pathlib import Path

from .notes import write_atomic

VERSION = 1


def empty() -> dict:
    return {"version": VERSION, "cloud_id": "", "spaces": {}, "pages": {},
            "last_reconcile": "", "last_success": "", "last_run": {}}


def load(path: Path) -> dict:
    if not path.exists():
        return empty()
    try:
        d = json.loads(path.read_text())
    except ValueError:
        # A corrupt state file is rebuilt by a full pass; the notes on disk are
        # reconciled against the fresh state, so nothing stale survives.
        return empty()
    base = empty()
    base.update(d if isinstance(d, dict) else {})
    return base


def save(path: Path, state: dict) -> None:
    write_atomic(path, json.dumps(state, indent=1, sort_keys=True))
