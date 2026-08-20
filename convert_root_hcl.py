#!/usr/bin/env python3
"""Split an environment root.hcl into an infra stub + root.hcl.json (inputs/locals).

The stub keeps remote_state / terraform config and re-exports JSON `inputs` so
child `include { path = find_in_parent_folders("root.hcl") }` still merges
root-level variables (e.g. global_tags) the way the pre-split file did.

Usage:
  python convert_root_hcl.py --repo /path/to/infra-terraform-environments --env qa-prod
  python convert_root_hcl.py --repo /path/to/infra-terraform-environments --env qa1 --force
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

import hcl2

from common import resolve_env_root

META_KEYS = {"__inline_comments__", "__is_block__"}

# Original payload in unmigrated root.hcl (data moves to JSON).
DATA_BLOCK_RE = re.compile(r"(?m)^(inputs\s*=\s*\{|locals\s*\{)")
LEGACY_INPUTS_MAP_RE = re.compile(r"(?m)^inputs\s*=\s*\{")

# Appended to every infra stub so include-merge still delivers JSON inputs.
INPUTS_REEXPORT_BLOCK = """
# Child units include this file. Re-export JSON inputs so they merge into each
# unit the same way they did when the inputs block lived in this file.
locals {
  root_vars = read_terragrunt_config(find_in_parent_folders("root.hcl.json"))
}

inputs = local.root_vars.inputs
"""


def clean(val: Any) -> Any:
    """Normalize python-hcl2 output into JSON-friendly Python values."""
    if isinstance(val, dict):
        return {k: clean(v) for k, v in val.items() if k not in META_KEYS}
    if isinstance(val, list):
        return [clean(v) for v in val]
    if isinstance(val, str):
        return _clean_string(val)
    return val


def _clean_string(s: str) -> Any:
    # python-hcl2 often wraps string literals in an extra layer of quotes.
    while len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            decoded = json.loads(s)
        except json.JSONDecodeError:
            s = s[1:-1]
            break
        if not isinstance(decoded, str):
            return decoded
        s = decoded

    # Collapse double-escaped JSON-looking strings: {\"key\":...} -> {"key":...}
    if '\\"' in s and s[:1] in ("{", "["):
        try:
            unescaped = s.encode("utf-8").decode("unicode_escape")
            json.loads(unescaped)
            return unescaped
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            pass
    return s


def unwrap_locals(locals_raw: Any) -> dict[str, Any]:
    """python-hcl2 represents `locals { }` as a list of attribute maps."""
    cleaned = clean(locals_raw)
    if isinstance(cleaned, list):
        merged: dict[str, Any] = {}
        for item in cleaned:
            if isinstance(item, dict):
                merged.update(item)
        return merged
    if isinstance(cleaned, dict):
        return cleaned
    raise TypeError(f"Unexpected locals shape: {type(cleaned).__name__}")


def has_data_blocks(content: str) -> bool:
    return DATA_BLOCK_RE.search(content) is not None


def has_legacy_inputs_map(content: str) -> bool:
    """True when root.hcl still has the original `inputs = { ... }` payload."""
    return LEGACY_INPUTS_MAP_RE.search(content) is not None


def has_inputs_reexport(content: str) -> bool:
    return "inputs = local.root_vars.inputs" in content


def append_inputs_reexport(stub: str) -> str:
    """Ensure the stub re-exports inputs from root.hcl.json. Idempotent."""
    body = stub.rstrip() + "\n"
    if has_inputs_reexport(body):
        return body
    return body + INPUTS_REEXPORT_BLOCK


def extract_stub(content: str) -> str:
    """Keep infra content before inputs/locals, then re-export JSON inputs."""
    match = DATA_BLOCK_RE.search(content)
    stub = content if not match else content[: match.start()]
    return append_inputs_reexport(stub)


def build_json_payload(content: str) -> dict[str, Any]:
    parsed = hcl2.loads(content)
    if "inputs" not in parsed and "locals" not in parsed:
        raise ValueError("Parsed HCL has neither inputs nor locals")

    payload: dict[str, Any] = {}
    if "inputs" in parsed:
        payload["inputs"] = clean(parsed["inputs"])
    if "locals" in parsed:
        payload["locals"] = unwrap_locals(parsed["locals"])
    return payload


def convert(env_dir: Path, *, force: bool = False) -> None:
    root_hcl = env_dir / "root.hcl"
    root_json = env_dir / "root.hcl.json"
    backup = env_dir / "old.root.hcl.old"

    if not root_hcl.is_file():
        raise FileNotFoundError(f"Missing {root_hcl}")

    current = root_hcl.read_text(encoding="utf-8")
    already_split = (not has_legacy_inputs_map(current)) and root_json.is_file()

    if already_split and not force:
        if not has_inputs_reexport(current):
            root_hcl.write_text(append_inputs_reexport(current), encoding="utf-8")
            print(
                f"Upgraded infra stub {root_hcl} to re-export inputs from "
                f"{root_json.name} (JSON left unchanged)."
            )
            return
        print(
            f"Already migrated: {root_hcl} re-exports {root_json.name}.\n"
            f"Re-run with --force to regenerate from {backup.name}."
        )
        return

    if force and already_split:
        if not backup.is_file():
            raise FileNotFoundError(
                f"--force requested but backup missing: {backup}"
            )
        source = backup.read_text(encoding="utf-8")
        print(f"Force regenerating from {backup}")
    else:
        source = current
        if not has_data_blocks(source):
            raise ValueError(
                f"{root_hcl} has no inputs/locals to extract and {root_json.name} "
                f"is missing. Nothing to convert."
            )

    if not backup.is_file():
        backup.write_text(source, encoding="utf-8")
        print(f"Backed up original to {backup}")
    else:
        print(f"Backup already exists, leaving {backup} unchanged")

    payload = build_json_payload(source)
    stub = extract_stub(source)

    root_json.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    root_hcl.write_text(stub, encoding="utf-8")

    input_count = len(payload.get("inputs", {}))
    local_count = len(payload.get("locals", {}))
    print(f"Wrote {root_json} (inputs={input_count}, locals={local_count})")
    print(f"Wrote infra stub {root_hcl} ({len(stub.splitlines())} lines)")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Split root.hcl into an infra stub (HCL, including an inputs "
            "re-export) and root.hcl.json (inputs + locals)."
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
        "--force",
        action="store_true",
        help="Regenerate from old.root.hcl.old even if already split",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        env_dir = resolve_env_root(args.repo, args.env)
        print(f"Resolved env dir: {env_dir}")
        convert(env_dir, force=args.force)
    except (FileNotFoundError, ValueError, TypeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
