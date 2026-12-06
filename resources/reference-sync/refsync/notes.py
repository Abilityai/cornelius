"""Writing reference notes, and the host-local (never synced to git) guard."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import unicodedata
from pathlib import Path
from typing import Iterable, List, Optional


class NotIgnored(RuntimeError):
    """The scope folder would be committed by the agent's git sync."""


def slugify(title: str, limit: int = 60) -> str:
    s = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return (s[:limit].rstrip("-")) or "untitled"


def note_relpath(scope_folder: str, space: str, content_id: str, title: str) -> str:
    return f"{scope_folder}/{space}/{content_id}-{slugify(title)}.md"


def _y(v) -> str:
    """A YAML scalar/sequence written as JSON (JSON is valid YAML)."""
    return json.dumps(v, ensure_ascii=False)


def render(meta: dict, body: str) -> str:
    order = ["provenance", "scope", "type", "status", "title", "source_url", "page_id", "version",
             "space", "ancestors", "labels", "source_modified", "as_of", "synced_at", "masked",
             "created", "updated", "created_by", "updated_by"]
    lines = ["---"]
    for k in order + [k for k in meta if k not in order]:
        if k in meta and meta[k] is not None:
            lines.append(f"{k}: {_y(meta[k])}")
    lines.append("---")
    return "\n".join(lines) + "\n" + body


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".refsync-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def remove(path: Path, stop_at: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    d = path.parent
    while d != stop_at and stop_at in d.parents:
        try:
            d.rmdir()
        except OSError:
            break
        d = d.parent


def _git(root: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30)


def ensure_host_local(root: Path, scope_dir: Path) -> None:
    """Refuse to write unless git would ignore everything under scope_dir.

    Passes when root is not a git work tree (nothing can sync it). Fails when a
    probe path under the folder is not ignored, or when anything under it is
    already tracked (an ignore rule does not untrack files).
    """
    try:
        inside = _git(root, "rev-parse", "--is-inside-work-tree")
    except (OSError, subprocess.TimeoutExpired):
        return
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        return
    try:
        rel = scope_dir.resolve().relative_to(root.resolve())
    except ValueError:
        return  # outside the repository: git cannot sync it
    probe = (rel / "_refsync_probe" / "probe.md").as_posix()
    r = _git(root, "check-ignore", "-q", "--no-index", probe)
    if r.returncode != 0:
        raise NotIgnored(
            f"{rel.as_posix()}/ is not ignored by git, so the agent's git sync would publish it. "
            f"Add '/{rel.as_posix()}/' to .gitignore (below the managed blocks) before syncing.")
    tracked = _git(root, "ls-files", "--", rel.as_posix())
    if tracked.stdout.strip():
        raise NotIgnored(
            f"files under {rel.as_posix()}/ are already tracked by git; untrack them "
            f"(git rm -r --cached '{rel.as_posix()}') before syncing.")


def existing_notes(scope_dir: Path) -> List[Path]:
    if not scope_dir.is_dir():
        return []
    return [p for p in scope_dir.rglob("*.md") if p.is_file()]
