"""Status file and Trinity metric points for the sync.

Values go to Trinity's metric store through the agent's own key
(POST /api/agents/<name>/metrics/points), the REST twin of record_metrics.
Best effort: when the platform is unreachable the sync still succeeds and the
summary says metrics_recorded: false, so the calling playbook can record them
with the record_metrics tool instead.
"""
from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path
from typing import Dict, List

from .notes import write_atomic

METRIC_NAMES = {
    "status": "refsync_status",
    "pages": "refsync_pages_synced",
    "restricted": "refsync_skipped_restricted",
    "masked": "refsync_masked_values",
}


def write_status(data_dir: Path, name: str, summary: dict) -> None:
    p = data_dir / "status.json"
    try:
        allst = json.loads(p.read_text()) if p.exists() else {}
    except ValueError:
        allst = {}
    allst[name] = summary
    write_atomic(p, json.dumps(allst, indent=1, sort_keys=True))


def read_status(data_dir: Path) -> Dict[str, dict]:
    p = data_dir / "status.json"
    try:
        return json.loads(p.read_text()) if p.exists() else {}
    except ValueError:
        return {}


def points(summary: dict, ts: str) -> List[dict]:
    dims = {"source": summary.get("source", "")}
    pts = [{"metric": METRIC_NAMES["status"], "value": summary.get("state", "error"), "ts": ts, "dims": dims}]
    for key, metric in (("pages_held", "pages"), ("skipped_restricted", "restricted"), ("masked_values", "masked")):
        if isinstance(summary.get(key), int):
            pts.append({"metric": METRIC_NAMES[metric], "value": summary[key], "ts": ts, "dims": dims})
    return pts


def record(summary: dict, ts: str, timeout: float = 10.0) -> bool:
    base = os.environ.get("TRINITY_BACKEND_URL", "").rstrip("/")
    key = os.environ.get("TRINITY_MCP_API_KEY", "")
    agent = os.environ.get("AGENT_NAME", "")
    if not (base and key and agent):
        return False
    body = json.dumps({"points": points(summary, ts),
                       "idempotency_key": f"refsync:{summary.get('source')}:{ts}"}).encode()
    req = urllib.request.Request(f"{base}/api/agents/{agent}/metrics/points", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except Exception:  # noqa: BLE001 - metrics never fail a sync
        return False
