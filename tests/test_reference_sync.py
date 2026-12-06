"""Reference-scope sync (resources/reference-sync) - stdlib only, no network.

A fake Confluence Cloud site (tests/fixtures/reference_sync/site.json) answers
with REST v2 / v1 shaped responses, paginated two items at a time, so the whole
path - listing, permission checks, conversion, masking, writing, incremental
updates, reconcile and the scheduler pre-check - runs without a real call.
"""
import base64
import contextlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "resources" / "reference-sync"))
sys.path.insert(0, str(REPO / "resources" / "local-brain-search"))

from refsync import cli                                  # noqa: E402
from refsync import config as C                          # noqa: E402
from refsync.http import Client, HttpError               # noqa: E402
from refsync.mask import mask                            # noqa: E402
from refsync.storage_md import to_markdown               # noqa: E402

SITE = json.loads((REPO / "tests" / "fixtures" / "reference_sync" / "site.json").read_text())
EMAIL, TOKEN = "person@example.com", "ATATTfaketoken0123456789abcdefXYZ"
GW = "https://api.atlassian.com/ex/confluence/" + SITE["cloud_id"]


def _basic(e, t):
    return "Basic " + base64.b64encode(f"{e}:{t}".encode()).decode()


class FakeConfluence:
    PAGE = 2

    def __init__(self, site):
        self.site = copy.deepcopy(site)
        self.calls = []

    def page(self, pid):
        for p in self.site["pages"] + self.site["blogposts"]:
            if p["id"] == pid:
                return p
        raise KeyError(pid)

    def _item(self, p, kind, body=False, labels=False):
        sp = next(s for s in self.site["spaces"] if s["id"] == p["space"])
        d = {"id": p["id"], "status": "current", "title": p["title"], "spaceId": p["space"],
             "authorId": "abc", "createdAt": "2026-01-01T00:00:00.000Z",
             "version": {"number": p["version"], "createdAt": p["modified"], "message": "", "minorEdit": False,
                         "authorId": "abc"},
             "_links": {"webui": f"/spaces/{sp['key']}/{'pages' if kind == 'pages' else 'blog'}/{p['id']}/"
                                 + urllib.parse.quote_plus(p["title"])}}
        if kind == "pages":
            d.update({"parentId": p.get("parent"),
                      "parentType": p.get("parentType", "page" if p.get("parent") else None), "position": 0})
        if body:
            d["body"] = {"storage": {"value": p["body"], "representation": "storage"}}
        if labels:
            d["labels"] = {"results": [{"id": str(i), "name": n, "prefix": "global"}
                                       for i, n in enumerate(p.get("labels", []))], "meta": {}, "_links": {}}
        return d

    def _paged(self, items, path, q):
        start = int(q.get("cursor", ["0"])[0])
        out = {"results": items[start:start + self.PAGE], "_links": {"base": SITE["site"] + "/wiki"}}
        if start + self.PAGE < len(items):
            nq = {k: v[0] for k, v in q.items() if k != "cursor"}
            nq["cursor"] = str(start + self.PAGE)
            out["_links"]["next"] = "/wiki/api/v2" + path.split("/wiki/api/v2", 1)[1] + "?" + urllib.parse.urlencode(nq)
        return out

    def _ancestors(self, pid):
        chain = []
        cur = self.page(pid).get("parent")
        while cur:
            folder = next((f for f in self.site["folders"] if f["id"] == cur), None)
            if folder:
                chain.insert(0, {"id": cur, "type": "folder"})
                cur = folder.get("parent")
            else:
                chain.insert(0, {"id": cur, "type": "page"})
                cur = self.page(cur).get("parent")
        return chain

    def _restriction(self, cid):
        target = next((p for p in self.site["pages"] + self.site["blogposts"] + self.site["folders"]
                       if p["id"] == cid), None)
        if target is None:
            return 404, {"message": "not found"}
        kind = target.get("restricted")
        user = {"results": [], "start": 0, "limit": 100, "size": 0}
        group = {"results": [], "start": 0, "limit": 100, "size": 0}
        if kind == "user":
            user = {"results": [{"type": "known", "accountId": "x"}], "size": 1}
        if kind == "group":
            group = {"results": [{"type": "group", "name": "leads"}], "size": 1}
        if kind == "bad-shape":
            return 200, {"operation": "read", "restrictions": {"_expandable": {"user": "", "group": ""}}}
        return 200, {"operation": "read", "restrictions": {"user": user, "group": group}}

    def __call__(self, method, url, headers, timeout):
        self.calls.append(url)
        parts = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parts.query)
        if url.startswith(SITE["site"] + "/_edge/tenant_info"):
            assert "Authorization" not in headers, "credential sent to the tenant info endpoint"
            return 200, {}, json.dumps({"cloudId": SITE["cloud_id"]}).encode()
        assert url.startswith(GW), url
        if headers.get("Authorization") != _basic(EMAIL, TOKEN):
            return 401, {}, b'{"message":"Unauthorized"}'
        path = parts.path[len(urllib.parse.urlsplit(GW).path):]
        segs = path.strip("/").split("/")
        if path == "/wiki/api/v2/spaces":
            res = [s for s in self.site["spaces"] if not q.get("keys") or s["key"] in q["keys"][0].split(",")]
            return 200, {}, json.dumps({"results": res[:1] if q.get("limit") == ["1"] else res,
                                        "_links": {}}).encode()
        if segs[:4] == ["wiki", "api", "v2", "spaces"] and len(segs) == 6:
            sid, kind = segs[4], segs[5]
            items = [p for p in self.site["pages" if kind == "pages" else "blogposts"] if p["space"] == sid]
            if q.get("sort", [""])[0] == "-modified-date":
                items = sorted(items, key=lambda p: p["modified"], reverse=True)
            else:
                items = sorted(items, key=lambda p: int(p["id"]))
            rendered = [self._item(p, kind, body="body-format" in q) for p in items]
            if q.get("limit") == ["1"]:
                return 200, {}, json.dumps({"results": rendered[:1], "_links": {}}).encode()
            return 200, {}, json.dumps(self._paged(rendered, parts.path, q)).encode()
        if segs[:3] == ["wiki", "api", "v2"] and len(segs) >= 5 and segs[3] in ("pages", "blogposts"):
            kind, cid = segs[3], segs[4]
            try:
                p = self.page(cid)
            except KeyError:
                return 404, {}, b'{"message":"not found"}'
            if len(segs) == 5:
                return 200, {}, json.dumps(self._item(p, kind, body=True, labels=True)).encode()
            if segs[5] == "labels":
                return 200, {}, json.dumps({"results": [{"id": "1", "name": n, "prefix": "global"}
                                                        for n in p.get("labels", [])], "_links": {}}).encode()
            if segs[5] == "ancestors":
                return 200, {}, json.dumps({"results": self._ancestors(cid)}).encode()
        if segs[:4] == ["wiki", "rest", "api", "content"] and segs[5:] == ["restriction", "byOperation", "read"]:
            st, body = self._restriction(segs[4])
            return st, {}, json.dumps(body).encode()
        return 404, {}, b'{"message":"no route"}'


class Env:
    """A throwaway agent root: git repo, .gitignore, Brain/, config, data dir."""

    def __init__(self, sources, gitignore="/Brain/Confluence/\n/resources/reference-sync/data/\n",
                 creds=True, now="2026-12-06T12:00:00Z"):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "Brain").mkdir()
        (self.root / ".gitignore").write_text(gitignore)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.cfg = self.root / "sources.json"
        self.cfg.write_text(json.dumps({"sources": sources}))
        self.env = {"REFSYNC_ROOT": str(self.root), "REFSYNC_CONFIG": str(self.cfg),
                    "REFSYNC_DATA": str(self.root / "resources" / "reference-sync" / "data"),
                    "REFSYNC_BRAIN": "", "REFSYNC_NOW": now}
        if creds:
            self.env.update({"CONFLUENCE_EMAIL": EMAIL, "CONFLUENCE_API_TOKEN": TOKEN})
        self.fake = FakeConfluence(SITE)

    KEYS = ("CONFLUENCE_EMAIL", "CONFLUENCE_API_TOKEN", "TRINITY_BACKEND_URL", "TRINITY_SCHEDULE_MESSAGE")

    def run(self, *argv, now=None):
        saved = {k: os.environ.get(k) for k in list(self.env) + list(self.KEYS)}
        try:
            for k in self.KEYS:
                os.environ.pop(k, None)
            for k, v in self.env.items():
                if v:
                    os.environ[k] = v
                else:
                    os.environ.pop(k, None)
            if now:
                os.environ["REFSYNC_NOW"] = now
            cli.TRANSPORT = self.fake
            cli.CLIENT_KW = {"min_interval": 0, "sleep": lambda s: None}
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(list(argv))
            return rc, out.getvalue(), err.getvalue()
        finally:
            cli.TRANSPORT = None
            cli.CLIENT_KW = {}
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def sync(self, *extra, now=None):
        rc, out, err = self.run("sync", "--no-reindex", *extra, now=now)
        return rc, [json.loads(ln) for ln in out.splitlines() if ln.strip()], out + err

    def notes(self, folder="Confluence"):
        d = self.root / "Brain" / folder
        return {p.relative_to(d).as_posix(): p.read_text() for p in d.rglob("*.md")} if d.exists() else {}

    def close(self):
        self.tmp.cleanup()


def src(**kw):
    d = {"name": "confluence", "type": "confluence", "site": SITE["site"],
         "spaces": [{"key": "ENG", "include_blogposts": True}], "exclude_labels": ["no-ai"]}
    d.update(kw)
    return d


def ids(notes):
    return sorted(k.split("/")[-1].split("-")[0] for k in notes)


class Backfill(unittest.TestCase):
    def setUp(self):
        self.e = Env([src()])

    def tearDown(self):
        self.e.close()

    def test_only_unrestricted_unexcluded_pages_are_written(self):
        rc, [s], _ = self.e.sync()
        self.assertEqual(rc, 0, s)
        notes = self.e.notes()
        # 4 restricted, 5 under a restricted page, 7 in a restricted folder,
        # 12 has an unreadable restriction answer, 6 carries an excluded label
        self.assertEqual(ids(notes), ["1", "2", "3", "50", "8"])
        self.assertEqual(s["skipped_restricted"], 4)
        self.assertEqual(s["skipped_label"], 1)
        self.assertEqual(s["state"], "ok")
        joined = "\n".join(notes.values())
        for marker in ("PAGE4-MARKER", "PAGE5-MARKER", "PAGE6-MARKER", "PAGE7-MARKER", "PAGE12-MARKER"):
            self.assertNotIn(marker, joined)

    def test_note_frontmatter_and_citation(self):
        self.e.sync()
        n = self.e.notes()["ENG/3-restart-the-api.md"]
        for line in ['provenance: "reference"', 'scope: "Confluence"', 'page_id: "3"', "version: 5",
                     'space: "ENG"', 'ancestors: ["Engineering Home", "Runbooks"]', 'labels: ["runbook"]',
                     'source_url: "https://example.atlassian.net/wiki/spaces/ENG/pages/3/Restart+the+API"',
                     'as_of: "2026-12-06"', 'source_modified: "2026-11-20T09:30:00.000Z"']:
            self.assertIn(line, n)
        self.assertIn("# Restart the API", n)
        self.assertIn("Read-only copy of [Restart the API](https://example.atlassian.net/wiki/spaces/ENG/pages/3/", n)

    def test_credentials_in_bodies_are_masked(self):
        self.e.sync()
        notes = self.e.notes()
        n = notes["ENG/3-restart-the-api.md"]
        for secret in ("Hunter2Hunter2", "pa55w0rd", "Sup3rS3cret"):
            self.assertNotIn(secret, n)
        self.assertIn("DB_PASSWORD=****", n)
        self.assertIn("postgres://svc:****@db.example.com/app", n)
        self.assertIn("| Admin password | **** |", n)
        self.assertIn("Reset your password in the portal.", n)
        self.assertIn("masked: 3", n)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123", notes["ENG/50-release-notes.md"])

    def test_roots_limit_the_subtree(self):
        e = Env([src(spaces=[{"key": "ENG", "roots": ["2"]}])])
        try:
            e.sync()
            self.assertEqual(ids(e.notes()), ["2", "3"])     # blog posts are off by default with roots
        finally:
            e.close()

    def test_state_and_status_written(self):
        self.e.sync()
        data = Path(self.e.env["REFSYNC_DATA"])
        st = json.loads((data / "confluence.state.json").read_text())
        self.assertTrue(st["spaces"]["ENG"]["backfilled"])
        self.assertEqual(st["spaces"]["ENG"]["watermark"], "2026-11-20T09:30:00Z")
        self.assertEqual(sorted(st["restricted"]), ["12", "4", "5", "7"])
        self.assertEqual(json.loads((data / "status.json").read_text())["confluence"]["pages_held"], 5)

    def test_budget_resumes_backfill(self):
        e = Env([src(max_pages_per_run=2)])
        try:
            rc, [s1], _ = e.sync()
            self.assertEqual(s1["written"], 2)
            self.assertFalse(s1["backfill_complete"])
            self.assertEqual(s1["state"], "partial")
            e.sync(now="2026-12-06T12:15:00Z")
            _, [s3], _ = e.sync(now="2026-12-06T12:30:00Z")
            self.assertTrue(s3["backfill_complete"])
            self.assertEqual(ids(e.notes()), ["1", "2", "3", "50", "8"])
        finally:
            e.close()


class Incremental(unittest.TestCase):
    def setUp(self):
        self.e = Env([src()])
        self.e.sync()

    def tearDown(self):
        self.e.close()

    def test_changed_renamed_and_new_pages(self):
        f = self.e.fake
        f.page("3").update(version=6, title="Restart the API service", modified="2026-12-06T12:05:00.000Z",
                           body="<p>New steps.</p>")
        f.site["pages"].append({"id": "9", "space": "100", "parent": "2", "title": "New runbook", "version": 1,
                                "modified": "2026-12-06T12:06:00.000Z", "body": "<p>fresh</p>"})
        f.calls.clear()
        rc, [s], _ = self.e.sync(now="2026-12-06T12:15:00Z")
        self.assertEqual(s["mode"], "incremental")
        notes = self.e.notes()
        self.assertNotIn("ENG/3-restart-the-api.md", notes)
        self.assertIn("New steps.", notes["ENG/3-restart-the-api-service.md"])
        self.assertIn("ENG/9-new-runbook.md", notes)
        self.assertEqual(s["written"], 2)
        self.assertLess(len(f.calls), 15, f.calls)       # newest-first listing stops at the watermark

    def test_new_page_under_restricted_parent_is_skipped(self):
        self.e.fake.site["pages"].append({"id": "13", "space": "100", "parent": "4", "title": "Also secret",
                                          "version": 1, "modified": "2026-12-06T12:06:00.000Z",
                                          "body": "<p>PAGE13-MARKER</p>"})
        self.e.sync(now="2026-12-06T12:15:00Z")
        self.assertNotIn("PAGE13-MARKER", "\n".join(self.e.notes().values()))

    def test_nothing_changed_writes_nothing(self):
        rc, [s], _ = self.e.sync(now="2026-12-06T12:15:00Z")
        self.assertEqual((s["written"], s["deleted"]), (0, 0))


class Reconcile(unittest.TestCase):
    def setUp(self):
        self.e = Env([src(spaces=[{"key": "ENG", "include_blogposts": True}, {"key": "OPS"}])])
        self.e.sync()

    def tearDown(self):
        self.e.close()

    def test_newly_restricted_deleted_and_orphans_are_purged(self):
        f = self.e.fake
        f.page("8")["restricted"] = "group"                       # no new version
        f.site["blogposts"] = []                                    # blog post deleted
        orphan = self.e.root / "Brain" / "Confluence" / "ENG" / "999-stray.md"
        orphan.write_text("stray")
        rc, [s], _ = self.e.sync("--mode", "reconcile", now="2026-12-07T03:00:00Z")
        notes = self.e.notes()
        self.assertNotIn("ENG/8-design-doc.md", notes)
        self.assertNotIn("ENG/50-release-notes.md", notes)
        self.assertFalse(orphan.exists())
        self.assertEqual(s["mode"], "reconcile")
        st = json.loads((Path(self.e.env["REFSYNC_DATA"]) / "confluence.state.json").read_text())
        self.assertIn("8", st["restricted"])

    def test_ancestor_restricted_later_purges_descendants(self):
        self.e.fake.page("2")["restricted"] = "user"
        self.e.sync("--mode", "reconcile", now="2026-12-07T03:00:00Z")
        self.assertEqual(ids(self.e.notes()), ["1", "10", "11", "50", "8"])

    def test_full_mode_rechecks_held_pages(self):
        self.e.fake.page("8")["restricted"] = "group"             # no new version
        rc, [s], _ = self.e.sync("--mode", "full", now="2026-12-06T13:00:00Z")
        self.assertNotIn("ENG/8-design-doc.md", self.e.notes())
        self.assertEqual(s["mode"], "reconcile")

    def test_reconcile_runs_by_itself_when_due(self):
        rc, [s], _ = self.e.sync(now="2026-12-07T13:00:00Z")      # > 24 h after the first full pass
        self.assertEqual(s["mode"], "reconcile")

    def test_space_removed_from_allowlist_is_purged(self):
        self.e.cfg.write_text(json.dumps({"sources": [src()]}))
        self.e.sync(now="2026-12-06T12:15:00Z")
        self.assertFalse(any(k.startswith("OPS/") for k in self.e.notes()))


class Refusals(unittest.TestCase):
    def test_personal_space_key_is_a_config_error(self):
        e = Env([src(spaces=[{"key": "~someone"}])])
        try:
            rc, [s], _ = e.sync()
            self.assertEqual(rc, 2)
            self.assertIn("personal space", s["reason"])
        finally:
            e.close()

    def test_personal_space_type_is_refused(self):
        e = Env([src(spaces=[{"key": "PERS"}])])
        try:
            rc, [s], _ = e.sync()
            self.assertNotEqual(s["state"], "ok")
            self.assertEqual(e.notes(), {})
            self.assertIn("personal", " ".join(s["errors"]))
        finally:
            e.close()

    def test_refuses_when_scope_folder_would_be_committed(self):
        e = Env([src()], gitignore="# nothing\n")
        try:
            rc, [s], _ = e.sync()
            self.assertEqual(rc, 1)
            self.assertIn("not ignored by git", s["reason"])
            self.assertEqual(e.notes(), {})
        finally:
            e.close()

    def test_refuses_when_notes_are_already_tracked(self):
        e = Env([src()], gitignore="")
        try:
            d = e.root / "Brain" / "Confluence" / "ENG"
            d.mkdir(parents=True)
            (d / "x.md").write_text("x")
            subprocess.run(["git", "-C", str(e.root), "add", "-A"], check=True)
            (e.root / ".gitignore").write_text("/Brain/Confluence/\n")
            rc, [s], _ = e.sync()
            self.assertIn("already tracked", s["reason"])
        finally:
            e.close()

    def test_dormant_without_credentials(self):
        e = Env([src()], creds=False)
        try:
            rc, [s], _ = e.sync()
            self.assertEqual((rc, s["state"]), (0, "dormant"))
            self.assertEqual(e.notes(), {})
            self.assertEqual(e.fake.calls, [])
            self.assertEqual(e.run("precheck")[1], "")
        finally:
            e.close()

    def test_dormant_without_config(self):
        e = Env([])
        try:
            e.cfg.unlink()
            rc, [s], _ = e.sync()
            self.assertEqual(s["state"], "dormant")
        finally:
            e.close()

    def test_credentials_read_from_agent_env_file(self):
        e = Env([src()], creds=False)
        try:
            (e.root / ".env").write_text(f"CONFLUENCE_EMAIL={EMAIL}\nCONFLUENCE_API_TOKEN='{TOKEN}'\n")
            rc, [s], _ = e.sync()
            self.assertEqual(s["state"], "ok")
        finally:
            e.close()


class Secrets(unittest.TestCase):
    def test_token_never_printed_even_on_auth_failure(self):
        e = Env([src()])
        try:
            e.env["CONFLUENCE_API_TOKEN"] = TOKEN + "-wrong"
            rc, lines, raw = e.sync()
            self.assertEqual(rc, 1)
            self.assertIn("HTTP 401", lines[0]["reason"])
            self.assertNotIn(TOKEN, raw)
            for f in Path(e.env["REFSYNC_DATA"]).glob("*"):
                if f.is_file():
                    self.assertNotIn(TOKEN, f.read_text())
        finally:
            e.close()

    def test_client_refuses_links_to_another_host(self):
        sent = []
        c = Client("https://api.atlassian.com/ex/confluence/x", "Basic secret",
                   transport=lambda m, u, h, t: sent.append(u) or (200, {}, b"{}"), min_interval=0)
        with self.assertRaises(HttpError):
            c.get_json("https://evil.example.com/wiki/api/v2/pages")
        self.assertEqual(sent, [])
        self.assertNotIn("secret", repr(c))


class Precheck(unittest.TestCase):
    def setUp(self):
        self.e = Env([src()])

    def tearDown(self):
        self.e.close()

    def pre(self, now):
        self.e.env["TRINITY_SCHEDULE_MESSAGE"] = "/reference-sync"
        try:
            return self.e.run("precheck", now=now)[1]
        finally:
            self.e.env.pop("TRINITY_SCHEDULE_MESSAGE")

    def test_work_detection(self):
        self.assertEqual(self.pre("2026-12-06T11:00:00Z").strip(), "/reference-sync")   # backfill pending
        self.e.sync()
        self.assertEqual(self.pre("2026-12-06T12:15:00Z"), "")                         # nothing new
        self.e.fake.page("8").update(version=5, modified="2026-12-06T12:20:00.000Z")
        self.assertEqual(self.pre("2026-12-06T12:30:00Z").strip(), "/reference-sync")  # an edit
        self.e.sync(now="2026-12-06T12:31:00Z")
        self.assertEqual(self.pre("2026-12-07T12:45:00Z").strip(), "/reference-sync")  # reconcile due

    def test_edits_outside_the_roots_do_not_keep_triggering_runs(self):
        e = Env([src(spaces=[{"key": "ENG", "roots": ["2"]}])])
        try:
            e.env["TRINITY_SCHEDULE_MESSAGE"] = "/reference-sync"
            e.sync(now="2026-12-06T12:00:00Z")
            e.fake.page("8").update(version=5, modified="2026-12-06T12:20:00.000Z")   # outside root 2
            self.assertEqual(e.run("precheck", now="2026-12-06T12:30:00Z")[1].strip(), "/reference-sync")
            e.sync(now="2026-12-06T12:31:00Z")
            self.assertEqual(e.run("precheck", now="2026-12-06T12:45:00Z")[1], "")
        finally:
            e.close()

    def test_api_failure_skips_quietly_and_records_why(self):
        self.e.sync()
        self.e.env["CONFLUENCE_API_TOKEN"] = "wrong-token-value"
        self.assertEqual(self.pre("2026-12-06T12:15:00Z"), "")
        st = json.loads((Path(self.e.env["REFSYNC_DATA"]) / "status.json").read_text())
        self.assertIn("401", st["confluence"]["precheck_error"])

    def test_trinity_hook_passes_other_schedules_through(self):
        hook = REPO / ".trinity" / "pre-check"
        self.assertTrue(os.access(hook, os.X_OK), "the hook must be executable")
        env = dict(os.environ, TRINITY_SCHEDULE_ID="s1", TRINITY_SCHEDULE_NAME="daily",
                   TRINITY_SCHEDULE_MESSAGE="/daily-briefing", REFSYNC_CONFIG=str(self.e.root / "none.json"))
        out = subprocess.run([str(hook)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((out.returncode, out.stdout), (0, "/daily-briefing\n"))
        env["TRINITY_SCHEDULE_MESSAGE"] = "/reference-sync"
        out = subprocess.run([str(hook)], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual((out.returncode, out.stdout), (0, ""))          # dormant -> skip, zero cost
        env.pop("TRINITY_SCHEDULE_ID")
        env["TRINITY_SCHEDULE_MESSAGE"] = "/daily-briefing"
        out = subprocess.run([str(hook)], env=env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(out.returncode, 0)                           # no schedule context: fail open


class Fetch(unittest.TestCase):
    def setUp(self):
        self.e = Env([src()])
        self.e.sync()

    def tearDown(self):
        self.e.close()

    def test_fetch_held_page_returns_current_masked_text(self):
        self.e.fake.page("3")["body"] = "<p>Live text. token=abcd1234efgh</p>"
        rc, out, _ = self.e.run("fetch", "3")
        self.assertEqual(rc, 0)
        self.assertIn("Live text.", out)
        self.assertIn("token=****", out)
        self.assertIn("source_url: https://example.atlassian.net/wiki/spaces/ENG/pages/3/", out)

    def test_fetch_refuses_pages_outside_the_scope(self):
        rc, out, _ = self.e.run("fetch", "4")
        self.assertEqual(rc, 1)
        self.assertNotIn("PAGE4-MARKER", out)

    def test_fetch_refuses_a_page_labelled_excluded_since_the_sync(self):
        self.e.fake.page("8")["labels"] = ["no-ai"]
        rc, out, _ = self.e.run("fetch", "8")
        self.assertEqual(rc, 1)
        self.assertNotIn("PAGE8-MARKER", out)

    def test_fetch_refuses_a_page_restricted_since_the_sync(self):
        self.e.fake.page("8")["restricted"] = "user"
        rc, out, _ = self.e.run("fetch", "8")
        self.assertEqual(rc, 1)
        self.assertNotIn("PAGE8-MARKER", out)


class Masking(unittest.TestCase):
    MASKED = [
        ("password=hunter2abc", "password=****"),
        ("DB_PASSWORD: 'S3cr3t!x'", "DB_PASSWORD: '****'"),
        ("jdbc:postgresql://db/x?user=a&password=pa55word", "jdbc:postgresql://db/x?user=a&password=****"),
        ("mongodb://svc:pa55w0rd@db.example.com:27017", "mongodb://svc:****@db.example.com:27017"),
        ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456", "Authorization: Bearer ****"),
        ("key AKIAABCDEFGHIJKLMNOP here", "key **** here"),
        ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "aws_secret_access_key = ****"),
        ("ghp_abcdefghijklmnopqrstuvwxyz0123456789", "****"),
        ("glpat-abcdefghij1234567890", "****"),
        ("xoxb-1234567890-abcdefghij", "****"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N", "****"),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEabc\n-----END RSA PRIVATE KEY-----",
         "-----BEGIN RSA PRIVATE KEY-----\n****\n-----END RSA PRIVATE KEY-----"),
        ("| Password | hunter2 |", "| Password | **** |"),
        ("--password Sup3rSecret", "--password ****"),
        ("AccountKey=abcdefghijklmnop1234567890==;EndpointSuffix=core", "AccountKey=****;EndpointSuffix=core"),
        ("client_secret=abc123XYZdef", "client_secret=****"),
        ("ATATT3xFfGF0abcdefghijklmnopqrstuvwxyz", "****"),
        ("https://chat.googleapis.com/v1/spaces/AAA/messages?key=k&token=t",
         "https://chat.googleapis.com/v1/spaces/AAA/messages?****"),
    ]
    KEPT = ["Reset your password in the portal.", "password=$" "{DB_PASSWORD}", "password: <your password>",
            "The token expires hourly.", "Rotate the API key every 90 days.", "secret: ****"]

    def test_masked(self):
        for raw, want in self.MASKED:
            with self.subTest(raw=raw):
                got, n = mask(raw)
                self.assertEqual(got, want)
                self.assertGreaterEqual(n, 1)

    def test_prose_and_placeholders_kept(self):
        for raw in self.KEPT:
            with self.subTest(raw=raw):
                self.assertEqual(mask(raw), (raw, 0))


class Conversion(unittest.TestCase):
    def test_structures(self):
        md = to_markdown(
            '<h2>Steps</h2><ol><li>one</li><li>two<ul><li>two-a</li></ul></li></ol>'
            '<ac:structured-macro ac:name="warning"><ac:rich-text-body><p>Careful</p></ac:rich-text-body>'
            '</ac:structured-macro><table><tbody><tr><th>A</th><th>B</th></tr><tr><td>x|y</td><td>2</td></tr>'
            '</tbody></table><ac:structured-macro ac:name="code"><ac:parameter ac:name="language">sql'
            '</ac:parameter><ac:plain-text-body><![CDATA[select 1 < 2]]></ac:plain-text-body>'
            '</ac:structured-macro><p>See <ac:link><ri:page ri:content-title="Other"/></ac:link> and '
            '<a href="/wiki/x">rel</a> <ac:structured-macro ac:name="status"><ac:parameter ac:name="title">'
            'DONE</ac:parameter></ac:structured-macro></p><ac:task-list><ac:task><ac:task-status>complete'
            '</ac:task-status><ac:task-body>did</ac:task-body></ac:task></ac:task-list>'
            '<ac:structured-macro ac:name="toc"/><ac:image><ri:attachment ri:filename="a.png"/></ac:image>',
            "https://example.atlassian.net")
        for want in ["## Steps", "1. one", "2. two", "  - two-a", "> **Warning**", "> Careful",
                     "| A | B |", "| x\\|y | 2 |", "~~~sql\nselect 1 < 2\n~~~", "See Other and",
                     "[rel](https://example.atlassian.net/wiki/x)", "[DONE]", "- [x] did", "[image: a.png]"]:
            self.assertIn(want, md)

    def test_empty(self):
        self.assertEqual(to_markdown(""), "")


class Wiring(unittest.TestCase):
    def ignored(self, path):
        return subprocess.run(["git", "-C", str(REPO), "check-ignore", "-q", "--no-index", path]).returncode == 0

    def test_repo_gitignore_keeps_synced_content_local(self):
        self.assertTrue(self.ignored("Brain/Confluence/ENG/1-home.md"))
        self.assertTrue(self.ignored("resources/reference-sync/data/confluence.state.json"))
        self.assertFalse(self.ignored("resources/reference-sync/sources.json"))
        self.assertFalse(self.ignored(".trinity/pre-check"))

    def test_confluence_is_a_reference_scope_family(self):
        import memory_config as m
        self.assertTrue(m.is_reference_scope("Confluence/ENG/1-home.md"))
        self.assertEqual(m.scope_default_provenance("Confluence/ENG/1-home.md"), "reference")
        self.assertIn("confluence", m.ROLE_MOUNTS["@lookup"].split(","))

    def test_example_config_parses(self):
        cfg = json.loads((REPO / "resources" / "reference-sync" / "sources.example.json").read_text())
        srcs = [C.parse_source(s) for s in cfg["sources"]]
        self.assertTrue(srcs and all(s.local_only for s in srcs))


if __name__ == "__main__":
    unittest.main()
