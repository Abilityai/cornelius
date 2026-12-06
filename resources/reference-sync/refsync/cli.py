"""Command line for reference-scope sync.

  run_refsync.sh sync [--source NAME] [--mode auto|full|reconcile] [--no-reindex]
  run_refsync.sh status
  run_refsync.sh precheck          (Trinity scheduler pre-check; prints the message or nothing)
  run_refsync.sh fetch PAGE_ID     (current text of a page the scope already holds, re-checked and masked)
  run_refsync.sh check-credentials

Output is JSON on stdout (one object per source for sync). Credentials are read
from the environment or the agent's .env and are never printed.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "refsync"

from refsync import config as C            # noqa: E402
from refsync import metrics as M           # noqa: E402
from refsync import state as S             # noqa: E402
from refsync.confluence import Confluence, discover_cloud_id   # noqa: E402
from refsync.http import HttpError         # noqa: E402
from refsync.mask import mask              # noqa: E402
from refsync.notes import NotIgnored       # noqa: E402
from refsync.storage_md import to_markdown  # noqa: E402
from refsync.sync import Engine, has_work, iso   # noqa: E402

TRANSPORT = None          # tests replace this with a fixture transport
CLIENT_KW: dict = {}      # tests set {"min_interval": 0, "sleep": ...}


def _now() -> datetime:
    fixed = os.environ.get("REFSYNC_NOW")
    if fixed:
        return datetime.fromisoformat(fixed.replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def _hour() -> int | None:
    v = os.environ.get("REFSYNC_RECONCILE_HOUR_UTC", "")
    return int(v) if v.isdigit() and 0 <= int(v) <= 23 else None


def _state_path(src) -> Path:
    return C.data_dir() / f"{src.name}.state.json"


def _connect(src, state: dict, creds, quick: bool = False) -> Confluence:
    cloud_id = src.cloud_id or state.get("cloud_id") or discover_cloud_id(src.site, TRANSPORT)
    state["cloud_id"] = cloud_id
    kw = dict(CLIENT_KW)
    if quick:
        kw.update(max_retries=1, timeout=10.0)
    return Confluence.connect(src.site, cloud_id, creds[0], creds[1], transport=TRANSPORT, **kw)


def _out(obj) -> None:
    print(json.dumps(obj, sort_keys=True))


def _dormant(src, reason: str, now: datetime) -> dict:
    return {"source": src.name, "state": "dormant", "reason": reason, "finished": iso(now)}


def _reindex() -> str:
    lbs = C.agent_root() / "resources" / "local-brain-search" / "run_index.sh"
    if not lbs.exists():
        return "skipped (no local-brain-search)"
    for _ in range(12):
        try:
            r = subprocess.run(["bash", str(lbs)], capture_output=True, text=True, timeout=3600,
                               cwd=str(lbs.parent))
        except subprocess.TimeoutExpired:
            return "failed: timed out"
        if r.returncode != 0:
            return "failed: " + (r.stdout + r.stderr).strip().splitlines()[-1][:200] if (r.stdout + r.stderr).strip() else "failed"
        last = [ln for ln in r.stdout.splitlines() if ln.startswith("RESULT")]
        if not last or "remaining=0" in last[-1]:
            return "done"
    return "partial (run again to finish)"


def cmd_sync(args) -> int:
    now = _now()
    try:
        sources = C.load()
    except C.ConfigError as e:
        _out({"state": "error", "reason": f"config: {e}"})
        return 2
    sources = [s for s in sources if s.enabled and (not args.source or s.name == args.source)]
    if not sources:
        _out({"state": "dormant", "reason": "no enabled source configured", "finished": iso(now)})
        return 0
    rc = 0
    C.data_dir().mkdir(parents=True, exist_ok=True)
    for src in sources:
        creds = C.credentials(src)
        if not creds:
            summary = _dormant(src, f"credentials not set ({src.email_env}, {src.token_env})", now)
            M.write_status(C.data_dir(), src.name, summary)
            summary["metrics_recorded"] = M.record(summary, iso(now))
            _out(summary)
            continue
        lock_path = C.data_dir() / f"{src.name}.lock"
        with open(lock_path, "w") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _out({"source": src.name, "state": "busy", "reason": "another sync of this source is running"})
                continue
            sp = _state_path(src)
            state = S.load(sp)
            try:
                conn = _connect(src, state, creds)
                eng = Engine(src, conn, state, now, reconcile_hour_utc=_hour())
                summary = eng.run(args.mode)
            except NotIgnored as e:
                summary = {"source": src.name, "state": "error", "reason": f"refused: {e}", "finished": iso(now)}
                rc = 1
            except HttpError as e:
                hint = " - check the credential and its scopes" if e.status in (401, 403) else ""
                summary = {"source": src.name, "state": "error", "reason": f"{e}{hint}", "finished": iso(now)}
                rc = 1
            S.save(sp, state)
            if summary.get("state") == "error":
                rc = 1
            changed = summary.get("written", 0) or summary.get("deleted", 0)
            summary["reindex"] = (_reindex() if (changed and src.reindex and not args.no_reindex)
                                  else "not needed" if not changed else "skipped")
            M.write_status(C.data_dir(), src.name, summary)
            summary["metrics_recorded"] = M.record(summary, iso(now))
            _out(summary)
    return rc


def cmd_status(_args) -> int:
    try:
        sources = C.load()
    except C.ConfigError as e:
        _out({"state": "error", "reason": f"config: {e}"})
        return 2
    st = M.read_status(C.data_dir())
    out = []
    for src in sources:
        state = S.load(_state_path(src))
        out.append({
            "source": src.name, "enabled": src.enabled, "scope_folder": src.scope_folder,
            "credentials_set": C.credentials(src) is not None,
            "spaces": {k: {"watermark": v.get("watermark"), "backfilled": v.get("backfilled"),
                           "pages": sum(1 for h in state["pages"].values() if h.get("space") == k)}
                       for k, v in state.get("spaces", {}).items()},
            "pages_held": len(state["pages"]),
            "skipped_restricted": len(state.get("restricted") or {}),
            "last_success": state.get("last_success"), "last_reconcile": state.get("last_reconcile"),
            "last_run": st.get(src.name),
        })
    _out({"sources": out} if out else {"state": "dormant", "reason": "no source configured"})
    return 0


def cmd_precheck(_args) -> int:
    """Print the schedule message when a sync is worth running, else nothing.

    Never fails loudly: a broken check prints nothing (Trinity records a skip,
    zero cost) and leaves the reason in status.json for the dashboard.
    """
    message = os.environ.get("TRINITY_SCHEDULE_MESSAGE") or "/reference-sync"
    now = _now()
    try:
        sources = [s for s in C.load() if s.enabled]
    except C.ConfigError:
        return 0
    for src in sources:
        creds = C.credentials(src)
        if not creds:
            continue
        state = S.load(_state_path(src))
        try:
            conn = _connect(src, state, creds, quick=True)
            work, _why = has_work(src, conn, state, now, _hour())
        except (HttpError, OSError, ValueError) as e:
            try:
                C.data_dir().mkdir(parents=True, exist_ok=True)
                st = M.read_status(C.data_dir()).get(src.name, {})
                st["precheck_error"] = f"{iso(now)} {e}"[:300]
                M.write_status(C.data_dir(), src.name, st)
            except OSError:
                pass
            continue
        if work:
            print(message)
            return 0
    return 0


def cmd_fetch(args) -> int:
    pid = str(args.page_id)
    if not pid.isdigit():
        _out({"error": "page id must be numeric"})
        return 2
    try:
        sources = C.load()
    except C.ConfigError as e:
        _out({"error": f"config: {e}"})
        return 2
    for src in sources:
        state = S.load(_state_path(src))
        held = state["pages"].get(pid)
        if not held:
            continue
        creds = C.credentials(src)
        if not creds:
            _out({"error": "credentials not set; use the synced note instead", "path": held["path"]})
            return 1
        conn = _connect(src, state, creds)
        tree = state["spaces"].get(held["space"], {}).get("tree", {})
        eng = Engine(src, conn, state, _now())
        chain = eng._chain(tree, pid, held.get("kind", "pages"))
        if chain is None:
            _out({"error": "could not verify the page's ancestry; not shown"})
            return 1
        restricted, _why = eng._restricted(pid, chain)
        if restricted:
            _out({"error": "the page is now view-restricted; it will be removed at the next sync"})
            return 1
        try:
            item = conn.get_content(held.get("kind", "pages"), pid)
        except HttpError as e:
            _out({"error": str(e)})
            return 1
        labels = [lbl.get("name", "") for lbl in ((item.get("labels") or {}).get("results") or [])]
        if eng._excluded(labels):
            _out({"error": "the page now carries an excluded label; it will be removed at the next sync"})
            return 1
        title, _ = mask(item.get("title", ""))
        body, n = mask(to_markdown(((item.get("body") or {}).get("storage") or {}).get("value", ""), src.site))
        print(f"# {title}\n\nsource_url: {conn.web_url(item)}\nversion: "
              f"{(item.get('version') or {}).get('number')}\nfetched_at: {iso(_now())}\nmasked: {n}\n\n{body}")
        return 0
    _out({"error": f"page {pid} is not in a synced reference scope (only pages already held can be fetched)"})
    return 1


def cmd_check(_args) -> int:
    try:
        sources = [s for s in C.load() if s.enabled]
    except C.ConfigError as e:
        _out({"ok": False, "reason": f"config: {e}"})
        return 2
    if not sources:
        _out({"ok": False, "reason": "no enabled source configured"})
        return 1
    rc = 0
    for src in sources:
        creds = C.credentials(src)
        if not creds:
            _out({"source": src.name, "ok": False, "reason": "credentials not set"})
            rc = 1
            continue
        state = S.load(_state_path(src))
        try:
            conn = _connect(src, state, creds)
            conn.check()
            visible = {s.key: bool(conn.space(s.key)) for s in src.spaces}
            _out({"source": src.name, "ok": all(visible.values()), "spaces_visible": visible})
            rc = rc or (0 if all(visible.values()) else 1)
        except HttpError as e:
            _out({"source": src.name, "ok": False, "reason": str(e)})
            rc = 1
    return rc


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="refsync", description="Reference-scope sync")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync")
    s.add_argument("--source")
    s.add_argument("--mode", choices=["auto", "full", "reconcile"], default="auto")
    s.add_argument("--no-reindex", action="store_true")
    sub.add_parser("status")
    sub.add_parser("precheck")
    f = sub.add_parser("fetch")
    f.add_argument("page_id")
    sub.add_parser("check-credentials")
    args = p.parse_args(argv)
    return {"sync": cmd_sync, "status": cmd_status, "precheck": cmd_precheck,
            "fetch": cmd_fetch, "check-credentials": cmd_check}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
