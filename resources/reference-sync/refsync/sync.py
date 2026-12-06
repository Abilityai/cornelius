"""The sync engine: backfill, incremental update and reconcile for one source.

Permission rule (the reason this module exists in this shape): the credential
belongs to a person and can see pages most people cannot. The scope may only
hold what everyone with access to the listed spaces can read, so a page is
copied only when

  * its space is on the allowlist and is not a personal space,
  * neither the page nor any ancestor (page or folder) has a view restriction,
  * none of its labels is on exclude_labels.

Anything the engine cannot verify is treated as restricted (fail closed). The
reconcile pass re-checks every held page, because restrictions change without
a new page version.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from . import notes as N
from .config import SourceConfig, SpaceConfig, brain_dir
from .confluence import Confluence
from .http import HttpError
from .mask import mask
from .storage_md import to_markdown

OVERLAP = timedelta(minutes=10)
_TS = re.compile(r"^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$")


def parse_ts(s: str) -> Optional[datetime]:
    if not s:
        return None
    m = _TS.match(s.strip())
    if not m:
        return None
    frac = (m.group(3) or ".0")[1:7].ljust(6, "0")
    tz = m.group(4) or "Z"
    if tz == "Z":
        off = timezone.utc
    else:
        sign = 1 if tz[0] == "+" else -1
        hh, mm = int(tz[1:3]), int(tz[-2:])
        off = timezone(sign * timedelta(hours=hh, minutes=mm))
    return datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}.{frac}").replace(tzinfo=off).astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def reconcile_due(src: SourceConfig, state: dict, now: datetime, hour_utc: Optional[int] = None) -> bool:
    last = parse_ts(state.get("last_reconcile", ""))
    if last is None:
        return True
    age = (now - last).total_seconds() / 3600
    if age < src.reconcile_hours * 0.5:
        return False
    if hour_utc is None:
        return age >= src.reconcile_hours
    return (age >= src.reconcile_hours * 0.5 and now.hour == hour_utc) or age >= src.reconcile_hours * 1.5


class Engine:
    def __init__(self, src: SourceConfig, conn: Confluence, state: dict, now: datetime,
                 log=lambda *_: None, reconcile_hour_utc: Optional[int] = None):
        self.src = src
        self.conn = conn
        self.state = state
        self.now = now
        self.log = log
        self.reconcile_hour_utc = reconcile_hour_utc
        self.budget = src.max_pages_per_run
        self._restr: Dict[str, Tuple[bool, str]] = {}
        self.stats = {k: 0 for k in ("written", "unchanged", "deleted", "skipped_restricted_run",
                                     "skipped_label", "skipped_error", "out_of_scope")}
        self.errors: List[str] = []
        for k in ("restricted", "excluded"):
            if not isinstance(self.state.get(k), dict):
                self.state[k] = {}

    # -- bookkeeping ----------------------------------------------------------
    @property
    def scope_dir(self):
        return brain_dir() / self.src.scope_folder

    def _drop(self, cid: str, why: str) -> None:
        held = self.state["pages"].pop(cid, None)
        if held:
            N.remove(brain_dir() / held["path"], self.scope_dir)
            self.stats["deleted"] += 1
            self.log(f"removed {cid} ({why})")

    def _mark_restricted(self, cid: str, flag: bool, space: str = "", version: int = 0) -> None:
        if flag:
            self.state["restricted"][cid] = {"space": space, "version": version}
        else:
            self.state["restricted"].pop(cid, None)

    def _mark_excluded(self, cid: str, flag: bool, space: str = "", version: int = 0) -> None:
        if flag:
            self.state["excluded"][cid] = {"space": space, "version": version}
        else:
            self.state["excluded"].pop(cid, None)

    # -- permission -------------------------------------------------------------
    def _chain(self, tree: dict, cid: str, kind: str) -> Optional[List[str]]:
        """Ancestor ids top-down, or None when they cannot be established."""
        if kind != "pages":
            return []
        chain: List[str] = []
        seen = {cid}
        cur = (tree.get(cid) or {}).get("p", "")
        while cur:
            node = tree.get(cur)
            if node is None or cur in seen:
                # parent is not a listed page (a folder, a page in another state) - ask
                try:
                    return [a["id"] for a in self.conn.ancestors(cid)]
                except HttpError as e:
                    self.errors.append(f"{cid}: ancestors lookup failed (HTTP {e.status})")
                    return None
            seen.add(cur)
            chain.insert(0, cur)
            cur = node.get("p", "")
        return chain

    def _restricted(self, cid: str, chain: List[str]) -> Tuple[bool, str]:
        for x in chain + [cid]:
            if x not in self._restr:
                self._restr[x] = self.conn.read_restriction(x)
            r, why = self._restr[x]
            if r:
                return True, (why if x == cid else f"ancestor {x}: {why}")
        return False, ""

    # -- one item -------------------------------------------------------------
    def _write(self, space: str, kind: str, item: dict, chain: List[str], tree: dict, labels: List[str]) -> None:
        cid = str(item["id"])
        version = int((item.get("version") or {}).get("number") or 0)
        modified = (item.get("version") or {}).get("createdAt", "")
        storage = ((item.get("body") or {}).get("storage") or {}).get("value", "")
        title, n_title = mask(item.get("title") or "untitled")
        md, n_body = mask(to_markdown(storage, self.src.site))
        if len(md.encode()) > self.src.max_note_bytes:
            md = md.encode()[: self.src.max_note_bytes].decode("utf-8", "ignore") + \
                "\n\n[... truncated; open the source page for the rest ...]\n"
        url = self.conn.web_url(item)
        held = self.state["pages"].get(cid)
        rel = N.note_relpath(self.src.scope_folder, space, cid, title)
        if held and held.get("path") != rel:
            N.remove(brain_dir() / held["path"], self.scope_dir)
        today = self.now.date().isoformat()
        anc_titles = [mask(tree[a]["t"])[0] for a in chain if a in tree and tree[a].get("t")]
        meta = {
            "provenance": "reference",
            "scope": self.src.scope_folder,
            "type": "confluence-page" if kind == "pages" else "confluence-blogpost",
            "status": "active",
            "title": title,
            "source_url": url,
            "page_id": cid,
            "version": version,
            "space": space,
            "ancestors": anc_titles,
            "labels": labels,
            "source_modified": modified,
            "as_of": today,
            "synced_at": iso(self.now),
            "masked": n_title + n_body,
            "created": (held or {}).get("created", today),
            "updated": today,
            "created_by": "reference-sync",
            "updated_by": "reference-sync",
        }
        edited = (modified or "")[:10]
        header = (f"# {title}\n\n> Read-only copy of [{title}]({url}) from Confluence space {space}, "
                  f"version {version}" + (f", edited {edited}" if edited else "") +
                  f"; synced {iso(self.now)}. Check the source before relying on it.\n\n")
        N.write_atomic(brain_dir() / rel, N.render(meta, header + md))
        self.state["pages"][cid] = {"space": space, "kind": kind, "version": version, "path": rel,
                                    "title": title, "modified": modified, "created": meta["created"],
                                    "masked": meta["masked"]}
        self._mark_restricted(cid, False)
        self.stats["written"] += 1

    def _excluded(self, labels: List[str]) -> bool:
        ex = set(self.src.exclude_labels)
        return bool(ex and ex.intersection(x.lower() for x in labels))

    # -- one space --------------------------------------------------------------
    def _space(self, spc: SpaceConfig, full: bool, recheck: bool) -> Tuple[bool, bool]:
        """Returns (complete, ran_a_full_listing)."""
        info = self.conn.space(spc.key)
        if not info:
            raise HttpError(404, f"space {spc.key}", "space not found or not visible to this credential")
        if info.get("type") == "personal" or str(info.get("key", "")).startswith("~"):
            raise HttpError(0, f"space {spc.key}", "personal spaces are never synced")
        ss = self.state["spaces"].setdefault(spc.key, {"id": str(info["id"]), "watermark": "",
                                                       "backfilled": False, "tree": {}})
        ss["id"] = str(info["id"])
        tree = ss.setdefault("tree", {})
        kinds = ["pages"] + (["blogposts"] if spc.include_blogposts else [])
        cands: Dict[str, Tuple[str, dict]] = {}
        wm = parse_ts(ss.get("watermark", ""))
        full = full or not ss.get("backfilled") or wm is None
        if full:
            new_tree = {}
            for kind in kinds:
                for it in self.conn.list_content(kind, ss["id"]):
                    cid = str(it["id"])
                    cands[cid] = (kind, it)
                    if kind == "pages":
                        new_tree[cid] = {"p": str(it.get("parentId") or ""), "t": it.get("title", "")}
            ss["tree"] = tree = new_tree
        else:
            cutoff = wm - OVERLAP
            for kind in kinds:
                for it in self.conn.list_content(kind, ss["id"], sort="-modified-date"):
                    ts = parse_ts((it.get("version") or {}).get("createdAt", ""))
                    if ts is not None and ts < cutoff:
                        break
                    cid = str(it["id"])
                    cands[cid] = (kind, it)
                    if kind == "pages":
                        tree[cid] = {"p": str(it.get("parentId") or ""), "t": it.get("title", "")}
        complete = True
        newest = wm
        roots = set(spc.roots)
        for cid, (kind, it) in sorted(cands.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0):
            ts = parse_ts((it.get("version") or {}).get("createdAt", ""))
            chain = self._chain(tree, cid, kind)
            if chain is None:
                self.stats["skipped_error"] += 1
                complete = False
                self._drop(cid, "ancestry unknown")
                continue
            if roots and not (cid in roots or roots.intersection(chain)):
                self.stats["out_of_scope"] += 1
                self._drop(cid, "outside the configured roots")
                self._mark_restricted(cid, False)
                self._mark_excluded(cid, False)
                newest = max(filter(None, [newest, ts]), default=None)   # keeps the pre-check quiet
                continue
            held = self.state["pages"].get(cid)
            version = int((it.get("version") or {}).get("number") or 0)
            changed = not held or held.get("version") != version or held.get("space") != spc.key
            if not changed and not recheck:
                self.stats["unchanged"] += 1
                newest = max(filter(None, [newest, ts]), default=None)
                continue
            if not recheck and not held:
                # known-skipped at this version: no need to ask again until reconcile
                prev_r = self.state["restricted"].get(cid)
                prev_x = self.state["excluded"].get(cid)
                if (prev_r and prev_r.get("version") == version) or (prev_x and prev_x.get("version") == version):
                    self.stats["skipped_label" if prev_x else "skipped_restricted_run"] += 1
                    newest = max(filter(None, [newest, ts]), default=None)
                    continue
            restricted, why = self._restricted(cid, chain)
            if restricted:
                self.stats["skipped_restricted_run"] += 1
                self._mark_restricted(cid, True, spc.key, version)
                self._drop(cid, why)
                newest = max(filter(None, [newest, ts]), default=None)
                continue
            self._mark_restricted(cid, False)
            if not changed:                                   # reconcile of an unchanged page
                if self.src.exclude_labels:
                    try:
                        if self._excluded(self.conn.labels(kind, cid)):
                            self.stats["skipped_label"] += 1
                            self._mark_excluded(cid, True, spc.key, version)
                            self._drop(cid, "excluded label")
                            continue
                    except HttpError as e:
                        self.errors.append(f"{cid}: labels lookup failed (HTTP {e.status})")
                        complete = False
                        continue
                self.stats["unchanged"] += 1
                newest = max(filter(None, [newest, ts]), default=None)
                continue
            if self.budget <= 0:
                complete = False
                continue
            self.budget -= 1
            try:
                full_item = self.conn.get_content(kind, cid)
            except HttpError as e:
                if e.status == 404:                           # deleted between listing and fetch
                    self._drop(cid, "gone")
                    continue
                self.stats["skipped_error"] += 1
                self.errors.append(f"{cid}: fetch failed (HTTP {e.status})")
                complete = False
                continue
            labels = [lbl.get("name", "") for lbl in ((full_item.get("labels") or {}).get("results") or [])]
            if self._excluded(labels):
                self.stats["skipped_label"] += 1
                self._mark_excluded(cid, True, spc.key, version)
                self._drop(cid, "excluded label")
                newest = max(filter(None, [newest, ts]), default=None)
                continue
            self._mark_excluded(cid, False)
            self._write(spc.key, kind, full_item, chain, tree, labels)
            newest = max(filter(None, [newest, ts]), default=None)
        if full:
            for cid, h in list(self.state["pages"].items()):
                if h.get("space") == spc.key and cid not in cands:
                    self._drop(cid, "deleted, archived or moved out of the space")
            for k in ("restricted", "excluded"):
                for cid, rec in list(self.state[k].items()):
                    if rec.get("space") == spc.key and cid not in cands:
                        self.state[k].pop(cid, None)
            if complete:
                ss["backfilled"] = True
        if complete and newest is not None:
            ss["watermark"] = iso(newest)
        return complete, full

    # -- whole run ----------------------------------------------------------------
    def run(self, mode: str = "auto") -> dict:
        if self.src.local_only:
            N.ensure_host_local(brain_dir().parent, self.scope_dir)
        keys = {s.key for s in self.src.spaces}
        for cid, h in list(self.state["pages"].items()):
            if h.get("space") not in keys:
                self._drop(cid, "space no longer on the allowlist")
        for k in list(self.state["spaces"]):
            if k not in keys:
                del self.state["spaces"][k]
        for k in ("restricted", "excluded"):
            for cid, rec in list(self.state[k].items()):
                if rec.get("space") not in keys:
                    self.state[k].pop(cid, None)
        backfilled = all(self.state["spaces"].get(s.key, {}).get("backfilled") for s in self.src.spaces)
        # A full run re-checks restrictions and labels of held pages too, so it can count as a reconcile.
        recheck = mode in ("reconcile", "full") or (mode == "auto" and backfilled and
                                                    reconcile_due(self.src, self.state, self.now, self.reconcile_hour_utc))
        full = mode in ("full", "reconcile") or recheck
        complete = True
        all_full = True
        for spc in self.src.spaces:
            try:
                ok, ran_full = self._space(spc, full=full, recheck=recheck)
                complete = complete and ok
                all_full = all_full and ran_full
            except HttpError as e:
                if e.status in (401, 403):
                    raise                       # a bad credential fails the whole run, loudly
                complete = False
                self.errors.append(f"space {spc.key}: {e}")
        # A complete full pass checked every page it holds, so it counts as a reconcile.
        if complete and (recheck or all_full):
            known = {h["path"] for h in self.state["pages"].values()}
            for p in N.existing_notes(self.scope_dir):
                rel = p.relative_to(brain_dir()).as_posix()
                if rel not in known:
                    N.remove(p, self.scope_dir)
                    self.stats["deleted"] += 1
            self.state["last_reconcile"] = iso(self.now)
        mode_ran = "reconcile" if recheck else ("full" if full else "incremental")
        status = "ok" if complete and not self.errors else ("partial" if self.stats["written"] or
                                                            self.state["pages"] else "error")
        if complete and not self.errors:
            self.state["last_success"] = iso(self.now)
        summary = {
            "source": self.src.name,
            "state": status,
            "mode": mode_ran,
            "finished": iso(self.now),
            "pages_held": len(self.state["pages"]),
            "skipped_restricted": len(self.state["restricted"]),
            "masked_values": sum(int(h.get("masked") or 0) for h in self.state["pages"].values()),
            "backfill_complete": all(self.state["spaces"].get(s.key, {}).get("backfilled")
                                     for s in self.src.spaces),
            "last_reconcile": self.state.get("last_reconcile", ""),
            "api_calls": self.conn.c.calls,
            **self.stats,
            "errors": self.errors[:20],
        }
        self.state["last_run"] = summary
        return summary


def has_work(src: SourceConfig, conn: Confluence, state: dict, now: datetime,
             reconcile_hour_utc: Optional[int] = None) -> Tuple[bool, str]:
    """Cheap check for the scheduler pre-check: is a sync run worth starting?"""
    for spc in src.spaces:
        ss = state.get("spaces", {}).get(spc.key)
        if not ss or not ss.get("backfilled"):
            return True, f"{spc.key}: backfill not complete"
    if reconcile_due(src, state, now, reconcile_hour_utc):
        return True, "reconcile due"
    if {s.key for s in src.spaces} != set(state.get("spaces", {})) or \
            any(h.get("space") not in {s.key for s in src.spaces} for h in state.get("pages", {}).values()):
        return True, "allowlist changed"
    for spc in src.spaces:
        ss = state["spaces"][spc.key]
        wm = parse_ts(ss.get("watermark", ""))
        for kind in ["pages"] + (["blogposts"] if spc.include_blogposts else []):
            data = conn.c.get_json(f"/wiki/api/v2/spaces/{ss['id']}/{kind}",
                                   {"limit": 1, "sort": "-modified-date", "status": "current"})
            res = data.get("results") or []
            if res:
                ts = parse_ts((res[0].get("version") or {}).get("createdAt", ""))
                if wm is None or (ts and ts > wm):
                    return True, f"{spc.key}: {kind} changed since {ss.get('watermark')}"
    return False, ""
