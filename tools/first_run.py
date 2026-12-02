"""First-run check (NFR5, NFR1): a new user's path from install to a first successful extraction.

Replays what a new user does on a machine with nothing set up, and times it:

1. create a fresh virtual environment (what pipx does);
2. install the DUE wheel into it, resolving every dependency from PyPI;
3. `due init demo --from-url <public API>`;
4. `due validate`, then `due preview` of the drafted stream;
5. `due run`, and check its summary: every unit committed, records written.

It fails when a step fails, when the install takes longer than NFR1 allows (30 s), or when the whole path
takes longer than NFR5 allows (5 minutes). It prints a timing table, and on GitHub Actions also writes
it to the job summary. Standard library only, so it runs before anything is installed.

Usage: python tools/first_run.py --wheel dist/due_extractor-1.0.0-py3-none-any.whl
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

URL = "https://dummyjson.com/users?limit=30&skip=0"
"""The README's first-run example: a public API with no key, paged, a few hundred records."""
STREAM = "dummyjson.users"
INSTALL_BUDGET_S = 30.0  # NFR1: `pipx install due-extractor` finishes in under 30 s
TOTAL_BUDGET_S = 300.0  # NFR5: install to first successful extraction in under 5 minutes
STEP_TIMEOUT_S = 240.0  # one hung step must not hang the job


class StepFailed(Exception):
    pass


def bin_dir(venv: Path) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin")


def step(timings: list[tuple[str, float]], name: str, cmd: list[str], cwd: Path) -> str:
    start = time.monotonic()
    proc = subprocess.run(  # nosec B603 — fixed argv, no shell
        cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace",
        stdin=subprocess.DEVNULL, timeout=STEP_TIMEOUT_S, env={**os.environ, "NO_COLOR": "1"},
    )  # fmt: skip
    timings.append((name, time.monotonic() - start))
    if proc.returncode != 0:
        raise StepFailed(f"{name} failed (exit {proc.returncode}):\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def check_run(project: Path) -> tuple[int, int]:
    """(units, records written) of the only run, after checking every unit committed."""
    summaries = sorted((project / "lake" / "_due" / "runs").glob("*.json"))
    if len(summaries) != 1:
        raise StepFailed(f"expected one run summary, found {len(summaries)}")
    summary = json.loads(summaries[0].read_text(encoding="utf-8"))
    units = summary.get("units", [])
    bad = [u for u in units if u.get("status") != "committed"]
    written = sum(int((u.get("counts") or {}).get("written", 0)) for u in units)
    if not units or bad or written == 0 or summary.get("exit_code") != 0:
        raise StepFailed(f"the run did not land records: {json.dumps(summary.get('units'), indent=1)[:2000]}")
    return len(units), written


def report(timings: list[tuple[str, float]], outcome: str, records: int | None) -> str:
    total = sum(t for _, t in timings)
    lines = [
        f"### First-run check: {outcome}",
        f"{platform.system()} {platform.machine()}, Python {platform.python_version()}",
        "",
        "| step | seconds |",
        "|---|---|",
        *(f"| {name} | {secs:.1f} |" for name, secs in timings),
        f"| **total** (budget {TOTAL_BUDGET_S:.0f}) | **{total:.1f}** |",
    ]
    if records is not None:
        lines.append(f"\n{records} records landed from `{STREAM}`.")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--wheel", type=Path, required=True, help="The built due-extractor wheel.")
    parser.add_argument("--url", default=URL, help="Public API URL for `due init --from-url`.")
    parser.add_argument("--stream", default=STREAM, help="The stream `due init` drafts from --url.")
    args = parser.parse_args()
    wheel = args.wheel.resolve()
    timings: list[tuple[str, float]] = []
    records = None
    work = Path(tempfile.mkdtemp(prefix="due-first-run-"))
    try:
        venv = work / "venv"
        step(timings, "create environment", [sys.executable, "-m", "venv", str(venv)], work)
        py = bin_dir(venv) / ("python.exe" if os.name == "nt" else "python")
        due = str(bin_dir(venv) / ("due.exe" if os.name == "nt" else "due"))
        step(timings, "install DUE", [str(py), "-m", "pip", "install", "-q", "--disable-pip-version-check",
                                      str(wheel)], work)  # fmt: skip
        step(timings, "due --version", [due, "--version"], work)
        step(timings, "due init --from-url", [due, "init", "demo", "--from-url", args.url], work)
        project = work / "demo"
        step(timings, "due validate", [due, "validate", str(project)], work)
        step(timings, "due preview", [due, "preview", args.stream, "-C", str(project), "-n", "5"], work)
        step(timings, "due run", [due, "run", "-C", str(project)], work)
        _, records = check_run(project)
        install = dict(timings)["install DUE"] + dict(timings)["create environment"]
        total = sum(t for _, t in timings)
        problems = []
        if install > INSTALL_BUDGET_S:
            problems.append(f"install took {install:.1f} s (NFR1 budget {INSTALL_BUDGET_S:.0f} s)")
        if total > TOTAL_BUDGET_S:
            problems.append(f"first run took {total:.1f} s (NFR5 budget {TOTAL_BUDGET_S:.0f} s)")
        outcome = "passed" if not problems else "over budget: " + "; ".join(problems)
        code = 0 if not problems else 1
    except (StepFailed, subprocess.TimeoutExpired) as exc:
        outcome, code = "failed", 1
        print(str(exc), file=sys.stderr)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    text = report(timings, outcome, records)
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
