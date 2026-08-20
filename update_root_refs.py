#!/usr/bin/env python3
"""Rewrite read_terragrunt_config references from root.hcl to root.hcl.json.

Does NOT change include { path = find_in_parent_folders("root.hcl") }.
Does NOT rewrite mockoutput.hcl filename references.

Usage:
  python update_root_refs.py --repo /path/to/infra-terraform-environments --env qa-prod
  python update_root_refs.py --repo /path/to/infra-terraform-environments --env qa-prod --dry-run
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

from common import resolve_env_root

# Only rewrite inside read_terragrunt_config(...), never include paths.
FIND_IN_PARENT = re.compile(
    r'(read_terragrunt_config\(\s*find_in_parent_folders\(\s*")root\.hcl("\s*\)\s*\))'
)
DIRECT_READ = re.compile(
    r'(read_terragrunt_config\(\s*")root\.hcl("\s*\))'
)

TARGET_FILENAMES = ("terragrunt.hcl", "mockoutput.hcl")


def rewrite_content(content: str) -> tuple[str, int]:
    """Return rewritten content and number of replacements made."""
    count = 0

    def repl_find(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{match.group(1)}root.hcl.json{match.group(2)}"

    def repl_direct(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"{match.group(1)}root.hcl.json{match.group(2)}"

    updated = FIND_IN_PARENT.sub(repl_find, content)
    updated = DIRECT_READ.sub(repl_direct, updated)
    return updated, count


def iter_target_files(env_dir: Path) -> list[Path]:
    files: list[Path] = []
    for name in TARGET_FILENAMES:
        files.extend(sorted(env_dir.rglob(name)))
    # Prefer stable order; rglob already sorted per name
    return files


def update_refs(env_dir: Path, *, dry_run: bool = False) -> int:
    files = iter_target_files(env_dir)
    changed_files = 0
    total_replacements = 0

    for path in files:
        # Skip terragrunt cache / .terraform dirs if present
        parts = set(path.parts)
        if ".terragrunt-cache" in parts or ".terraform" in parts:
            continue

        original = path.read_text(encoding="utf-8")
        updated, count = rewrite_content(original)
        if count == 0:
            continue

        changed_files += 1
        total_replacements += count
        rel = path.relative_to(env_dir)
        action = "Would update" if dry_run else "Updated"
        print(f"{action} {rel} ({count} replacement(s))")

        if not dry_run:
            path.write_text(updated, encoding="utf-8")

    mode = "Dry-run" if dry_run else "Done"
    print(
        f"{mode}: {changed_files} file(s), {total_replacements} replacement(s) "
        f"under {env_dir}"
    )
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Update read_terragrunt_config(...) calls to use root.hcl.json "
            "instead of root.hcl. Leaves include paths unchanged."
        )
    )
    parser.add_argument(
        "--repo",
        required=True,
        type=Path,
        help="Path to infra-terraform-environments repository root",
    )
    parser.add_argument(
        "--env",
        required=True,
        help="Environment name under env/ (e.g. qa-prod, qa1)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned changes without writing files",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        env_dir = resolve_env_root(args.repo, args.env)
        print(f"Resolved env dir: {env_dir}")
        return update_refs(env_dir, dry_run=args.dry_run)
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
