"""Minimal JSON-over-HTTPS client (stdlib) with retries and a pluggable transport.

The Authorization header is held by the client and never logged, printed or
included in an exception. Requests are only ever sent to the configured base
URL: a pagination link pointing anywhere else is refused, so a hostile or
misconfigured response cannot make the client send the credential elsewhere.
"""
from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Dict, Optional, Tuple

USER_AGENT = "cornelius-reference-sync/1.0"
RETRY_STATUS = {429, 500, 502, 503, 504}

# transport(method, url, headers, timeout) -> (status, headers, body_bytes)
Transport = Callable[[str, str, Dict[str, str], float], Tuple[int, Dict[str, str], bytes]]


class HttpError(Exception):
    def __init__(self, status: int, path: str, detail: str = ""):
        self.status = status
        self.path = path
        super().__init__(f"HTTP {status} for {path}" + (f": {detail}" if detail else ""))


def urllib_transport(method: str, url: str, headers: Dict[str, str], timeout: float):
    req = urllib.request.Request(url, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        body = b""
        try:
            body = e.read()[:2000]
        except Exception:  # noqa: BLE001
            pass
        return e.code, {k.lower(): v for k, v in (e.headers or {}).items()}, body


class Client:
    def __init__(self, base: str, auth_header: Optional[str] = None, transport: Optional[Transport] = None,
                 min_interval: float = 0.15, max_retries: int = 5, timeout: float = 30.0,
                 sleep: Callable[[float], None] = time.sleep):
        self.base = base.rstrip("/")
        self._auth = auth_header
        self.transport = transport or urllib_transport
        self.min_interval = min_interval
        self.max_retries = max_retries
        self.timeout = timeout
        self.sleep = sleep
        self._last = 0.0
        self.calls = 0

    def __repr__(self):  # never show the credential
        return f"Client(base={self.base!r})"

    def _url(self, path_or_url: str, params: Optional[dict]) -> str:
        if path_or_url.startswith(("http://", "https://")):
            base_parts = urllib.parse.urlsplit(self.base)
            parts = urllib.parse.urlsplit(path_or_url)
            if (parts.scheme, parts.netloc) != (base_parts.scheme, base_parts.netloc) or \
                    not parts.path.startswith(base_parts.path):
                raise HttpError(0, parts.path, "refusing a URL outside the configured base")
            url = path_or_url
        else:
            url = self.base + "/" + path_or_url.lstrip("/")
        if params:
            q = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}, doseq=True)
            url += ("&" if "?" in url else "?") + q
        return url

    def get_json(self, path_or_url: str, params: Optional[dict] = None) -> dict:
        url = self._url(path_or_url, params)
        path = urllib.parse.urlsplit(url).path
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if self._auth:
            headers["Authorization"] = self._auth
        attempt = 0
        while True:
            wait = self.min_interval - (time.monotonic() - self._last)
            if wait > 0:
                self.sleep(wait)
            self._last = time.monotonic()
            self.calls += 1
            try:
                status, rh, body = self.transport("GET", url, headers, self.timeout)
            except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError) as e:
                status, rh, body = -1, {}, str(getattr(e, "reason", e)).encode()
            if 200 <= status < 300:
                try:
                    return json.loads(body.decode("utf-8") or "{}")
                except ValueError:
                    raise HttpError(status, path, "response was not JSON")
            if (status in RETRY_STATUS or status == -1) and attempt < self.max_retries:
                attempt += 1
                delay = min(2 ** attempt, 30)
                ra = rh.get("retry-after") if isinstance(rh, dict) else None
                if ra:
                    try:
                        delay = min(max(float(ra), 1.0), 60.0)
                    except ValueError:
                        pass
                self.sleep(delay)
                continue
            detail = ""
            if status == -1:
                detail = body.decode("utf-8", "replace")[:200]
            raise HttpError(status, path, detail)
