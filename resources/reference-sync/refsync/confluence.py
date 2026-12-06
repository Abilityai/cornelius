"""Confluence Cloud connector (REST v2, plus the v1 restriction endpoint).

Read-only. Calls go through the Atlassian API gateway
(https://api.atlassian.com/ex/confluence/<cloudId>), which is what scoped API
tokens require. Granular scopes used:

  read:space:confluence             GET /wiki/api/v2/spaces
  read:page:confluence              GET /wiki/api/v2/spaces/{id}/pages|blogposts, /pages/{id}, /blogposts/{id}
  read:content.metadata:confluence  GET /wiki/api/v2/pages/{id}/ancestors
  read:content-details:confluence   GET /wiki/rest/api/content/{id}/restriction/byOperation/read
"""
from __future__ import annotations

import base64
import json
from typing import Dict, Iterator, List, Optional, Tuple

from .http import Client, HttpError, Transport, urllib_transport

GATEWAY = "https://api.atlassian.com/ex/confluence/"
SCOPES = ("read:space:confluence", "read:page:confluence",
          "read:content.metadata:confluence", "read:content-details:confluence")


def basic_auth(email: str, token: str) -> str:
    return "Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()


def discover_cloud_id(site: str, transport: Optional[Transport] = None, timeout: float = 15.0) -> str:
    """Read the site's public tenant info (no credential sent)."""
    t = transport or urllib_transport
    url = site.rstrip("/") + "/_edge/tenant_info"
    status, _h, body = t("GET", url, {"Accept": "application/json"}, timeout)
    if status != 200:
        raise HttpError(status, "/_edge/tenant_info", "could not read the site's cloud id")
    cid = json.loads(body.decode()).get("cloudId", "")
    if not cid:
        raise HttpError(status, "/_edge/tenant_info", "no cloudId in tenant info")
    return cid


class Confluence:
    def __init__(self, client: Client, site: str):
        self.c = client
        self.site = site.rstrip("/")

    @classmethod
    def connect(cls, site: str, cloud_id: str, email: str, token: str,
                transport: Optional[Transport] = None, **kw) -> "Confluence":
        client = Client(GATEWAY + cloud_id, basic_auth(email, token), transport=transport, **kw)
        return cls(client, site)

    # -- helpers ------------------------------------------------------------
    def _paged(self, path: str, params: dict) -> Iterator[dict]:
        data = self.c.get_json(path, params)
        while True:
            for r in data.get("results", []):
                yield r
            nxt = (data.get("_links") or {}).get("next")
            if not nxt:
                return
            data = self.c.get_json(nxt)

    def web_url(self, item: dict) -> str:
        webui = (item.get("_links") or {}).get("webui", "")
        if webui.startswith("http"):
            return webui
        if webui:
            return f"{self.site}/wiki{webui if webui.startswith('/') else '/' + webui}"
        return f"{self.site}/wiki/pages/viewpage.action?pageId={item.get('id', '')}"

    # -- reads --------------------------------------------------------------
    def check(self) -> None:
        """One cheap authenticated read; raises HttpError on a bad credential."""
        self.c.get_json("/wiki/api/v2/spaces", {"limit": 1})

    def space(self, key: str) -> Optional[dict]:
        data = self.c.get_json("/wiki/api/v2/spaces", {"keys": key, "limit": 1})
        res = data.get("results") or []
        return res[0] if res else None

    def list_content(self, kind: str, space_id: str, sort: Optional[str] = None,
                     body: bool = False) -> Iterator[dict]:
        """kind: 'pages' | 'blogposts'. Current items only."""
        params = {"limit": 250, "status": "current"}
        if sort:
            params["sort"] = sort
        if body:
            params["body-format"] = "storage"
        return self._paged(f"/wiki/api/v2/spaces/{space_id}/{kind}", params)

    def get_content(self, kind: str, content_id: str) -> dict:
        return self.c.get_json(f"/wiki/api/v2/{kind}/{content_id}",
                               {"body-format": "storage", "include-labels": "true"})

    def labels(self, kind: str, content_id: str) -> List[str]:
        return [lbl.get("name", "") for lbl in
                self._paged(f"/wiki/api/v2/{kind}/{content_id}/labels", {"limit": 250})]

    def ancestors(self, page_id: str) -> List[dict]:
        """Ancestors top-down: [{'id':..., 'type': 'page'|'folder'|...}]."""
        data = self.c.get_json(f"/wiki/api/v2/pages/{page_id}/ancestors", {"limit": 250})
        return [{"id": str(a.get("id")), "type": a.get("type", "page")} for a in data.get("results", [])]

    def read_restriction(self, content_id: str) -> Tuple[bool, str]:
        """(restricted, reason). Fails closed: anything unexpected is 'restricted'."""
        try:
            data = self.c.get_json(f"/wiki/rest/api/content/{content_id}/restriction/byOperation/read",
                                   {"expand": "restrictions.user,restrictions.group"})
        except HttpError as e:
            return True, f"restriction check failed (HTTP {e.status})"
        r = data.get("restrictions")
        if not isinstance(r, dict) or not isinstance(r.get("user"), dict) or not isinstance(r.get("group"), dict):
            return True, "restriction check returned an unexpected shape"
        users = r["user"].get("results") or []
        groups = r["group"].get("results") or []
        if users or groups or int(r["user"].get("size") or 0) or int(r["group"].get("size") or 0):
            return True, "view-restricted"
        return False, ""
