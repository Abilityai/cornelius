"""Configuration and paths for reference-scope sync.

Config file: resources/reference-sync/sources.json (override: REFSYNC_CONFIG).
No file, or no enabled source, means the feature is dormant.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

PKG_DIR = Path(__file__).resolve().parent            # .../resources/reference-sync/refsync
SYNC_DIR = PKG_DIR.parent                            # .../resources/reference-sync
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
_FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,60}$")
_SPACE_KEY = re.compile(r"^[A-Za-z0-9_]{1,255}$")


class ConfigError(ValueError):
    pass


def agent_root() -> Path:
    return Path(os.environ.get("REFSYNC_ROOT") or SYNC_DIR.parent.parent).resolve()


def brain_dir() -> Path:
    return Path(os.environ.get("REFSYNC_BRAIN") or agent_root() / "Brain").resolve()


def data_dir() -> Path:
    return Path(os.environ.get("REFSYNC_DATA") or SYNC_DIR / "data").resolve()


def config_path() -> Path:
    return Path(os.environ.get("REFSYNC_CONFIG") or SYNC_DIR / "sources.json")


@dataclass
class SpaceConfig:
    key: str
    roots: List[str] = field(default_factory=list)
    include_blogposts: bool = True


@dataclass
class SourceConfig:
    name: str
    type: str
    site: str
    spaces: List[SpaceConfig]
    cloud_id: str = ""
    enabled: bool = True
    scope_folder: str = "Confluence"
    local_only: bool = True
    exclude_labels: List[str] = field(default_factory=list)
    reconcile_hours: float = 24.0
    max_pages_per_run: int = 400
    max_note_bytes: int = 200_000
    reindex: bool = True
    email_env: str = "CONFLUENCE_EMAIL"
    token_env: str = "CONFLUENCE_API_TOKEN"

    @property
    def scope_dir(self) -> Path:
        return brain_dir() / self.scope_folder


def _bool(v, name):
    if not isinstance(v, bool):
        raise ConfigError(f"{name} must be true or false")
    return v


def parse_source(d: dict) -> SourceConfig:
    if not isinstance(d, dict):
        raise ConfigError("each source must be an object")
    name = d.get("name", "")
    if not _NAME.match(str(name)):
        raise ConfigError(f"source name {name!r}: lowercase letters, digits and '-' only")
    typ = d.get("type", "")
    if typ != "confluence":
        raise ConfigError(f"source {name}: unsupported type {typ!r} (supported: confluence)")
    site = str(d.get("site", "")).rstrip("/")
    if not re.match(r"^https://[A-Za-z0-9.-]+(:\d+)?$", site):
        raise ConfigError(f"source {name}: site must be an https origin like https://example.atlassian.net")
    spaces = []
    for s in d.get("spaces") or []:
        key = str(s.get("key", "")) if isinstance(s, dict) else ""
        if key.startswith("~"):
            raise ConfigError(f"source {name}: personal space {key!r} is never synced")
        if not _SPACE_KEY.match(key):
            raise ConfigError(f"source {name}: bad space key {key!r}")
        roots = [str(r) for r in (s.get("roots") or [])]
        if any(not r.isdigit() for r in roots):
            raise ConfigError(f"source {name}: space {key} roots must be numeric page ids")
        spaces.append(SpaceConfig(key=key, roots=roots,
                                  include_blogposts=_bool(s.get("include_blogposts", not roots),
                                                          f"{key}.include_blogposts")))
    if not spaces:
        raise ConfigError(f"source {name}: list at least one space")
    if len({s.key for s in spaces}) != len(spaces):
        raise ConfigError(f"source {name}: a space is listed twice")
    folder = str(d.get("scope_folder", "Confluence"))
    if not _FOLDER.match(folder):
        raise ConfigError(f"source {name}: scope_folder must be a plain folder name")
    cfg = SourceConfig(
        name=name, type=typ, site=site, spaces=spaces,
        cloud_id=str(d.get("cloud_id", "")),
        enabled=_bool(d.get("enabled", True), "enabled"),
        scope_folder=folder,
        local_only=_bool(d.get("local_only", True), "local_only"),
        exclude_labels=[str(x).lower() for x in d.get("exclude_labels", [])],
        reconcile_hours=float(d.get("reconcile_hours", 24)),
        max_pages_per_run=int(d.get("max_pages_per_run", 400)),
        max_note_bytes=int(d.get("max_note_bytes", 200_000)),
        reindex=_bool(d.get("reindex", True), "reindex"),
        email_env=str((d.get("credentials") or {}).get("email_env", "CONFLUENCE_EMAIL")),
        token_env=str((d.get("credentials") or {}).get("token_env", "CONFLUENCE_API_TOKEN")),
    )
    if cfg.cloud_id and not re.match(r"^[0-9a-f-]{36}$", cfg.cloud_id):
        raise ConfigError(f"source {name}: cloud_id must be a UUID")
    if cfg.max_pages_per_run < 1 or cfg.reconcile_hours <= 0:
        raise ConfigError(f"source {name}: max_pages_per_run and reconcile_hours must be positive")
    return cfg


def load(path: Optional[Path] = None) -> List[SourceConfig]:
    p = path or config_path()
    if not p.exists():
        return []
    try:
        raw = json.loads(p.read_text())
    except ValueError as e:
        raise ConfigError(f"{p.name} is not valid JSON: {e}")
    sources = [parse_source(s) for s in (raw.get("sources") or [])]
    if len({s.name for s in sources}) != len(sources):
        raise ConfigError("two sources share a name")
    folders = [s.scope_folder for s in sources]
    if len(set(folders)) != len(folders):
        raise ConfigError("two sources share a scope_folder; each source owns its folder")
    return sources


def read_env_file(path: Path) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        text = path.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:]
        k, v = line.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def credentials(src: SourceConfig) -> Optional[tuple]:
    """(email, token) from the environment, else the agent's .env; None if unset."""
    env_file = None
    vals = []
    for var in (src.email_env, src.token_env):
        v = os.environ.get(var, "")
        if not v:
            if env_file is None:
                env_file = read_env_file(agent_root() / ".env")
            v = env_file.get(var, "")
        vals.append(v.strip())
    if not all(vals):
        return None
    return vals[0], vals[1]
