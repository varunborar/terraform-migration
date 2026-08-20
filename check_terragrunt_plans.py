#!/usr/bin/env python3
"""Run terragrunt plan across every module in an environment and report drift.

Uses terraform/tofu `-detailed-exitcode`:
  0 = no changes
  1 = error
  2 = changes present

Usage:
  python check_terragrunt_plans.py --repo /path/to/infra-terraform-environments --env qa1 --dry-run
  python check_terragrunt_plans.py --repo /path/to/infra-terraform-environments --env qa1 --parallelism 4
  python check_terragrunt_plans.py --repo ... --env qa1 --only ap-south-1/k8s_manifests --only ap-south-1/sns/topics
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import signal
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from common import resolve_env_root

SKIP_DIR_NAMES = {".terragrunt-cache", ".terraform", ".git"}

# Default per-module timeout. Use --timeout 0 to disable.
DEFAULT_TIMEOUT_SEC = 600


@dataclass
class PlanResult:
    module: str
    path: str
    state_changes: str  # no | yes | error | skipped
    exit_code: int | None
    duration_sec: float
    error: str = ""


def discover_modules(env_dir: Path) -> list[Path]:
    """Discover terragrunt units under env_dir via `terragrunt find`."""
    terragrunt = shutil.which("terragrunt")
    if not terragrunt:
        raise FileNotFoundError("terragrunt not found on PATH")

    proc = subprocess.run(
        [terragrunt, "find", "--json", "--non-interactive"],
        cwd=env_dir,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"terragrunt find failed (exit {proc.returncode}):\n"
            f"{proc.stderr or proc.stdout}"
        )

    payload = json.loads(proc.stdout or "[]")
    modules: list[Path] = []
    for item in payload:
        if item.get("type") != "unit":
            continue
        rel = item.get("path")
        if not rel:
            continue
        path = (env_dir / rel).resolve()
        if not (path / "terragrunt.hcl").is_file():
            continue
        if SKIP_DIR_NAMES.intersection(path.parts):
            continue
        modules.append(path)

    return sorted(modules)


def module_name(module_dir: Path) -> str:
    return module_dir.name


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Terminate terragrunt and any terraform children in its process group."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=10)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def run_plan(
    module_dir: Path,
    env_dir: Path,
    *,
    lock: bool,
    timeout_sec: int | None,
    log_dir: Path | None,
) -> PlanResult:
    rel = str(module_dir.relative_to(env_dir))
    name = module_name(module_dir)
    terragrunt = shutil.which("terragrunt")
    assert terragrunt is not None

    cmd = [
        terragrunt,
        "plan",
        "-detailed-exitcode",
        "--non-interactive",
    ]
    if not lock:
        cmd.append("-lock=false")

    started = time.monotonic()
    proc: subprocess.Popen[str] | None = None
    try:
        # New session so timeout can kill the whole process group (terragrunt
        # + terraform + providers), not just the parent.
        proc = subprocess.Popen(
            cmd,
            cwd=module_dir,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            stdout, stderr = proc.communicate()
            duration = time.monotonic() - started
            combined = (stdout or "") + (stderr or "")
            timeout_msg = f"timed out after {timeout_sec}s"
            if log_dir is not None:
                safe = rel.replace("/", "__")
                log_path = log_dir / f"{safe}.log"
                log_path.write_text(
                    combined + f"\n\nERROR: {timeout_msg}\n",
                    encoding="utf-8",
                )
            return PlanResult(name, rel, "error", None, duration, timeout_msg)

        duration = time.monotonic() - started
        combined = (stdout or "") + (stderr or "")

        if log_dir is not None:
            safe = rel.replace("/", "__")
            log_path = log_dir / f"{safe}.log"
            log_path.write_text(combined, encoding="utf-8")

        if proc.returncode == 0:
            return PlanResult(name, rel, "no", 0, duration)
        if proc.returncode == 2:
            return PlanResult(name, rel, "yes", 2, duration)

        snippet = combined.strip().splitlines()
        err = snippet[-1] if snippet else f"exit {proc.returncode}"
        return PlanResult(name, rel, "error", proc.returncode, duration, err[:200])

    except OSError as exc:
        if proc is not None and proc.poll() is None:
            _kill_process_group(proc)
        duration = time.monotonic() - started
        return PlanResult(name, rel, "error", None, duration, str(exc))


def format_table(results: list[PlanResult]) -> str:
    headers = ("module", "path", "state_changes", "exit_code", "duration_sec")
    rows = [
        (
            r.module,
            r.path,
            r.state_changes,
            "" if r.exit_code is None else str(r.exit_code),
            f"{r.duration_sec:.1f}",
        )
        for r in results
    ]
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def fmt(row: tuple[str, ...]) -> str:
        return " | ".join(cell.ljust(widths[i]) for i, cell in enumerate(row))

    lines = [
        fmt(headers),
        "-+-".join("-" * w for w in widths),
        *[fmt(row) for row in rows],
    ]

    summary = _summary_line(results)
    lines.extend(["", summary])
    return "\n".join(lines)


def format_markdown(results: list[PlanResult]) -> str:
    lines = [
        "| module | path | state_changes | exit_code | duration_sec |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in results:
        exit_code = "" if r.exit_code is None else str(r.exit_code)
        lines.append(
            f"| {r.module} | `{r.path}` | {r.state_changes} | {exit_code} | "
            f"{r.duration_sec:.1f} |"
        )
    lines.extend(["", _summary_line(results)])
    return "\n".join(lines)


def write_csv(results: list[PlanResult], path: Path) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "module",
                "path",
                "state_changes",
                "exit_code",
                "duration_sec",
                "error",
            ],
        )
        writer.writeheader()
        for r in results:
            writer.writerow(asdict(r))


def _summary_line(results: list[PlanResult]) -> str:
    total = len(results)
    yes = sum(1 for r in results if r.state_changes == "yes")
    no = sum(1 for r in results if r.state_changes == "no")
    err = sum(1 for r in results if r.state_changes == "error")
    skipped = sum(1 for r in results if r.state_changes == "skipped")
    return (
        f"summary: total={total} no_changes={no} changes={yes} "
        f"errors={err} skipped={skipped}"
    )


def filter_modules(modules: list[Path], env_dir: Path, only: list[str]) -> list[Path]:
    """Keep modules whose relative path matches any --only value (exact or prefix)."""
    if not only:
        return modules
    wanted = [item.strip().rstrip("/") for item in only if item.strip()]
    selected: list[Path] = []
    for module_dir in modules:
        rel = str(module_dir.relative_to(env_dir))
        if any(rel == item or rel.startswith(item + "/") for item in wanted):
            selected.append(module_dir)
    missing = [
        item
        for item in wanted
        if not any(
            str(m.relative_to(env_dir)) == item
            or str(m.relative_to(env_dir)).startswith(item + "/")
            for m in selected
        )
    ]
    if missing:
        raise ValueError(f"--only matched no modules for: {', '.join(missing)}")
    return selected


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Run terragrunt plan on every module under an environment and "
            "report whether any state changes are planned."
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
        "--parallelism",
        type=int,
        default=4,
        help="Max concurrent terragrunt plan processes (default: 4)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Only process the first N modules (0 = all)",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        help=(
            "Only run this relative module path (repeatable). "
            "Example: --only ap-south-1/k8s_manifests"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT_SEC,
        help=(
            f"Per-module plan timeout in seconds "
            f"(default: {DEFAULT_TIMEOUT_SEC}; 0 = no timeout)"
        ),
    )
    parser.add_argument(
        "--lock",
        action="store_true",
        help="Acquire state lock during plan (default: -lock=false)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="List discovered modules without running plan",
    )
    parser.add_argument(
        "--format",
        choices=("table", "markdown", "csv"),
        default="table",
        help="Stdout report format (default: table)",
    )
    parser.add_argument(
        "--report-file",
        type=Path,
        help="Also write the report to this path (format follows --format)",
    )
    parser.add_argument(
        "--log-dir",
        type=Path,
        help="Directory to write per-module plan logs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    try:
        env_dir = resolve_env_root(args.repo, args.env)
        modules = discover_modules(env_dir)
        modules = filter_modules(modules, env_dir, args.only)
    except (FileNotFoundError, RuntimeError, json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.limit and args.limit > 0:
        modules = modules[: args.limit]

    print(f"Resolved env dir: {env_dir}")
    print(f"Discovered modules: {len(modules)}")

    if args.dry_run:
        results = [
            PlanResult(
                module=module_name(m),
                path=str(m.relative_to(env_dir)),
                state_changes="skipped",
                exit_code=None,
                duration_sec=0.0,
                error="dry-run",
            )
            for m in modules
        ]
    else:
        if args.log_dir is not None:
            args.log_dir.mkdir(parents=True, exist_ok=True)

        timeout = args.timeout if args.timeout > 0 else None
        results = []
        workers = max(1, args.parallelism)
        timeout_label = "none" if timeout is None else f"{timeout}s"
        print(
            f"Running plans with parallelism={workers} "
            f"timeout={timeout_label} "
            f"lock={'on' if args.lock else 'off'} "
            f"started={datetime.now(timezone.utc).isoformat()}",
            flush=True,
        )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    run_plan,
                    module_dir,
                    env_dir,
                    lock=args.lock,
                    timeout_sec=timeout,
                    log_dir=args.log_dir,
                ): module_dir
                for module_dir in modules
            }
            done = 0
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                done += 1
                extra = f" error={result.error}" if result.error else ""
                print(
                    f"[{done}/{len(modules)}] {result.path}: "
                    f"state_changes={result.state_changes} "
                    f"({result.duration_sec:.1f}s){extra}",
                    flush=True,
                )

        results.sort(key=lambda r: r.path)

    if args.format == "table":
        report = format_table(results)
    elif args.format == "markdown":
        report = format_markdown(results)
    else:
        buf = io.StringIO()
        writer = csv.DictWriter(
            buf,
            fieldnames=[
                "module",
                "path",
                "state_changes",
                "exit_code",
                "duration_sec",
                "error",
            ],
        )
        writer.writeheader()
        for r in results:
            writer.writerow(asdict(r))
        report = buf.getvalue().rstrip() + "\n" + _summary_line(results)

    print()
    print(report)

    if args.report_file is not None:
        args.report_file.parent.mkdir(parents=True, exist_ok=True)
        if args.format == "csv":
            write_csv(results, args.report_file)
            summary_path = args.report_file.with_suffix(
                args.report_file.suffix + ".summary.txt"
            )
            summary_path.write_text(_summary_line(results) + "\n", encoding="utf-8")
        else:
            args.report_file.write_text(report + "\n", encoding="utf-8")
        print(f"\nWrote report: {args.report_file}")

    if any(r.state_changes in {"yes", "error"} for r in results):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
