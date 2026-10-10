"""Bounded Git metadata discovery; never reads project source files."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit


IGNORED = {".git", ".nvm", ".cache", ".venv", "venv", "node_modules", "data", "__pycache__", "vendor"}
REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def github_slug(value: str | None) -> str | None:
    if not value:
        return None
    value = value.strip()
    if value.startswith("git@github.com:"):
        slug = value[len("git@github.com:"):]
    else:
        try:
            parts = urlsplit(value)
            port=parts.port
        except ValueError:
            return None
        if parts.scheme != "https" or (parts.hostname or "").lower() != "github.com" or port or parts.username or parts.password or parts.query or parts.fragment:
            return None
        slug = parts.path.lstrip("/")
    slug = slug.removesuffix(".git").rstrip("/")
    return slug if REPO.fullmatch(slug) else None


def github_url(value: str | None) -> str | None:
    slug = github_slug(value)
    return "https://github.com/" + slug if slug else None


def git_meta(path: str, *args: str) -> str | None:
    try:
        result = subprocess.run(["git", "-c", "safe.directory=" + path, "-c", "core.hooksPath=/dev/null",
                                 "-C", path, *args], capture_output=True, text=True, timeout=5,
                                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, check=False)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def local_repositories(roots: list[str]) -> list[Path]:
    found: list[Path] = []
    visited: set[str] = set()
    queue = [(Path(root), 0) for root in roots if root != "/"]
    while queue and len(visited) < 350:
        path, depth = queue.pop(0)
        try:
            resolved = str(path.resolve(strict=True))
            if resolved in visited or path.is_symlink() or not path.is_dir():
                continue
            visited.add(resolved)
            if (path / ".git").is_dir():
                found.append(path.resolve())
                continue
            if depth >= 4:
                continue
            for entry in os.scandir(path):
                if entry.name not in IGNORED and not entry.name.startswith(".") and entry.is_dir(follow_symlinks=False):
                    queue.append((Path(entry.path), depth + 1))
        except (OSError, PermissionError):
            continue
    return found


def commits_since(path: str, anchor: str) -> int | None:
    if not re.fullmatch(r"[0-9a-f]{40}", anchor):
        return None
    text = git_meta(path, "rev-list", "--count", anchor + "..HEAD")
    return int(text) if text and text.isdigit() else None
