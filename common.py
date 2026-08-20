"""Shared helpers for root.hcl JSON migration scripts."""

from __future__ import annotations

from pathlib import Path


def resolve_env_root(repo: Path, env: str) -> Path:
    """Locate the directory that contains root.hcl for an environment.

    Preference order:
      1. env/<env>/<env>/root.hcl  (qa1-style nested)
      2. env/<env>/root.hcl        (qa-prod-style flat)
    """
    repo = repo.resolve()
    env_base = repo / "env" / env
    nested = env_base / env / "root.hcl"
    flat = env_base / "root.hcl"

    if nested.is_file():
        return nested.parent
    if flat.is_file():
        return flat.parent

    raise FileNotFoundError(
        f"Could not find root.hcl for env={env!r}. Tried:\n"
        f"  - {nested}\n"
        f"  - {flat}"
    )
