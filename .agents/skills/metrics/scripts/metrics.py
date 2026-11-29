"""Objective static measurements of the Tempo backend, saved for before/after comparison.

Run from the repository root (the `analysis` group holds the tools):

    uv run --project backend --group analysis python .claude/skills/metrics/scripts/metrics.py \
        [--label NAME] [--coverage] [--compare NAME]

Raw tool outputs and `summary.json` land in `.analysis/<label>/` (git-ignored). Numbers are
indicators for humans and agents: no threshold here is a project rule.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
BACKEND = ROOT / "backend"
SRC = BACKEND / "src"
OUT_ROOT = ROOT / ".analysis"
TOP = 10
ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}


def run(args: list[str], cwd: Path = BACKEND) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed tool invocations
        args, cwd=cwd, env=ENV, capture_output=True, text=True, encoding="utf-8", check=False
    )


def tool(name: str) -> list[str]:
    """Console script installed next to the interpreter of the analysis environment."""
    found = shutil.which(name, path=str(Path(sys.executable).parent))
    if not found:
        raise SystemExit(f"{name} missing: run with `uv run --project backend --group analysis`")
    return [found]


def rel(path: str) -> str:
    p = Path(path.removeprefix("//?/"))
    try:
        return p.resolve().relative_to(BACKEND).as_posix()
    except ValueError:
        return p.as_posix()


def radon(out: Path, s: dict[str, Any]) -> dict[str, int]:
    raw = json.loads(run([*tool("radon"), "raw", "-j", "src"]).stdout)
    cc = json.loads(run([*tool("radon"), "cc", "-j", "src"]).stdout)
    mi = json.loads(run([*tool("radon"), "mi", "-j", "src"]).stdout)
    for name, data in (("radon_raw", raw), ("radon_cc", cc), ("radon_mi", mi)):
        (out / f"{name}.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    blocks = [
        (
            b["complexity"],
            f"{rel(f)}:{b['lineno']} {b.get('classname', '') and b['classname'] + '.'}{b['name']}",
        )
        for f, items in cc.items()
        for b in items
        if b.get("type") in ("function", "method")
    ]
    blocks.sort(reverse=True)
    max_cc = Counter[str]()
    for f, items in cc.items():
        for b in items:
            max_cc[rel(f)] = max(max_cc[rel(f)], b["complexity"])
    s["files"] = len(raw)
    s["sloc"] = sum(v["sloc"] for v in raw.values())
    s["functions"] = len(blocks)
    s["cc_avg"] = round(sum(c for c, _ in blocks) / len(blocks), 2) if blocks else 0
    s["cc_max"] = blocks[0][0] if blocks else 0
    s["cc_over_10"] = sum(c > 10 for c, _ in blocks)
    s["cc_over_20"] = sum(c > 20 for c, _ in blocks)
    s["mi_not_A_files"] = sum(v["rank"] != "A" for v in mi.values())
    s["top_cc"] = [f"{c} {n}" for c, n in blocks[:TOP]]
    s["low_mi"] = sorted(f"{v['mi']:.1f} {rel(f)}" for f, v in mi.items() if v["rank"] != "A")
    return dict(max_cc)


def cognitive(out: Path, s: dict[str, Any]) -> None:
    path = out / "complexipy.json"
    run([*tool("complexipy"), "src", "--output-format", "json", "--output", str(path), "-q"])
    items = json.loads(path.read_text(encoding="utf-8"))
    items.sort(key=lambda i: i["complexity"], reverse=True)
    s["cognitive_total"] = sum(i["complexity"] for i in items)
    s["cognitive_over_15"] = sum(i["complexity"] > 15 for i in items)
    s["top_cognitive"] = [
        f"{i['complexity']} {rel(i['path'])}:{i['line_start']} {i['function_name']}"
        for i in items[:TOP]
    ]


def duplication(out: Path, s: dict[str, Any]) -> None:
    npx = shutil.which("npx")
    if not npx:
        s["duplication"] = "skipped: npx not found"
        return
    run([npx, "-y", "jscpd@4.0.5", "src", "--format", "python", "--min-lines", "6",
         "--reporters", "json", "--output", str(out), "--silent"])  # fmt: skip
    report = out / "jscpd-report.json"
    if not report.exists():
        s["duplication"] = "skipped: jscpd produced no report"
        return
    data = json.loads(report.read_text(encoding="utf-8"))
    total = data["statistics"]["total"]
    s["duplicated_pct"] = round(total["percentage"], 2)
    s["duplicated_lines"] = total["duplicatedLines"]
    s["clones"] = total["clones"]
    s["top_clones"] = [
        f"{d['lines']} lines {rel(d['firstFile']['name'])}:{d['firstFile']['start']} "
        f"<-> {rel(d['secondFile']['name'])}:{d['secondFile']['start']}"
        for d in sorted(data["duplicates"], key=lambda d: d["lines"], reverse=True)[:TOP]
    ]


def dead_code(out: Path, s: dict[str, Any]) -> None:
    text = run([*tool("vulture")]).stdout  # paths and confidence from [tool.vulture]
    (out / "vulture.txt").write_text(text, encoding="utf-8")
    lines = [line for line in text.splitlines() if line.strip()]
    s["dead_code_items"] = len(lines)
    s["dead_code"] = [line.replace("\\", "/") for line in lines[: TOP * 3]]


def dependencies(out: Path, s: dict[str, Any]) -> None:
    path = out / "deptry.json"
    run([*tool("deptry"), ".", "--json-output", str(path)])
    issues = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    s["dependency_issues"] = len(issues)
    s["dependency_findings"] = [f"{i['error']['code']} {i['module']}" for i in issues]


def imports(out: Path, s: dict[str, Any]) -> None:
    proc = run([*tool("lint-imports"), "--no-cache"])
    (out / "import-linter.txt").write_text(proc.stdout + proc.stderr, encoding="utf-8")
    m = re.search(r"Contracts: (\d+) kept, (\d+) broken", proc.stdout)
    s["import_contracts_kept"], s["import_contracts_broken"] = (
        (int(m[1]), int(m[2])) if m else ("error", "error")
    )


def coupling(out: Path, s: dict[str, Any]) -> None:
    import grimp  # provided by the analysis group (import-linter)

    sys.path.insert(0, str(SRC))
    graph = grimp.build_graph("tempo", cache_dir=None)
    modules = sorted(m for m in graph.modules if m.startswith("tempo"))

    def package(m: str) -> str:
        parts = m.split(".")
        return ".".join(parts[:2])

    edges: Counter[tuple[str, str]] = Counter()
    fan_out = {
        m: {i for i in graph.find_modules_directly_imported_by(m) if i.startswith("tempo")}
        for m in modules
    }
    fan_in = Counter(i for targets in fan_out.values() for i in targets)
    for m, targets in fan_out.items():
        for t in targets:
            if package(m) != package(t):
                edges[package(m), package(t)] += 1
    data = {
        "package_edges": {f"{a} -> {b}": n for (a, b), n in sorted(edges.items())},
        "fan_out": {m: len(t) for m, t in fan_out.items()},
        "fan_in": dict(fan_in),
    }
    (out / "coupling.json").write_text(json.dumps(data, indent=1), encoding="utf-8")
    s["modules"] = len(modules)
    s["package_edges"] = len(edges)
    s["internal_imports"] = sum(len(t) for t in fan_out.values())
    s["top_fan_out"] = [f"{n} {m}" for m, n in Counter(data["fan_out"]).most_common(TOP)]
    s["top_fan_in"] = [f"{n} {m}" for m, n in fan_in.most_common(TOP)]


def hotspots(s: dict[str, Any], max_cc: dict[str, int]) -> None:
    log = run(
        ["git", "log", "--since=6.months", "--format=", "--name-only", "--", "backend/src/tempo"],
        ROOT,
    )
    churn = Counter(
        line.removeprefix("backend/") for line in log.stdout.splitlines() if line.endswith(".py")
    )
    scores = sorted(
        ((churn[f] * cc, churn[f], cc, f) for f, cc in max_cc.items() if churn[f]), reverse=True
    )
    s["hotspots"] = [f"{score} = {c} commits x max CC {cc} {f}" for score, c, cc, f in scores[:TOP]]


def coverage(out: Path, s: dict[str, Any]) -> None:
    path = out / "coverage.json"
    pytest = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--cov=tempo"]
    proc = run([*pytest, "--cov-branch", f"--cov-report=json:{path}", "--cov-report="])
    (out / "pytest.txt").write_text(proc.stdout[-20000:] + proc.stderr[-5000:], encoding="utf-8")
    s["tests_exit_code"] = proc.returncode
    s["tests_database"] = bool(os.environ.get("TEMPO_TEST_DATABASE_URL"))
    tail = proc.stdout.strip().splitlines()[-1:] or [""]
    s["tests_result"] = tail[0]
    if path.exists():
        totals = json.loads(path.read_text(encoding="utf-8"))["totals"]
        s["coverage_pct"] = round(totals["percent_covered"], 2)
        s["coverage_lines_pct"] = round(
            100 * totals["covered_lines"] / max(totals["num_statements"], 1), 2
        )
        s["coverage_branches_pct"] = round(
            100 * totals.get("covered_branches", 0) / max(totals.get("num_branches", 0), 1), 2
        )


def git_state(s: dict[str, Any]) -> None:
    s["git_head"] = run(["git", "rev-parse", "--short", "HEAD"], ROOT).stdout.strip()
    dirty = run(["git", "status", "--porcelain", "--", "backend"], ROOT).stdout.splitlines()
    s["git_dirty_backend_files"] = len(dirty)


def compare(current: dict[str, Any], label: str) -> None:
    base_path = OUT_ROOT / label / "summary.json"
    if not base_path.exists():
        print(f"\nNo baseline at {base_path}")
        return
    base = json.loads(base_path.read_text(encoding="utf-8"))
    print(f"\n## Comparaison avec `{label}` ({base.get('git_head')})\n")
    print("| Indicateur | Référence | Actuel | Écart |\n|---|---:|---:|---:|")
    for key, value in current.items():
        old = base.get(key)
        if (
            isinstance(value, int | float)
            and isinstance(old, int | float)
            and not isinstance(value, bool)
        ):
            print(f"| {key} | {old} | {value} | {round(value - old, 2):+} |")
    for key in ("top_cc", "top_cognitive", "dead_code", "dependency_findings"):
        gone = sorted(set(base.get(key, [])) - set(current.get(key, [])))
        new = sorted(set(current.get(key, [])) - set(base.get(key, [])))
        if gone or new:
            print(f"\n{key}: +{len(new)} / -{len(gone)}")
            print("".join(f"\n  + {n}" for n in new) + "".join(f"\n  - {g}" for g in gone))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", default=datetime.now().strftime("%Y%m%d-%H%M%S"))  # noqa: DTZ005
    parser.add_argument(
        "--coverage", action="store_true", help="also run pytest with branch coverage"
    )
    parser.add_argument("--compare", metavar="LABEL", help="compare with .analysis/LABEL")
    args = parser.parse_args()
    out = OUT_ROOT / args.label
    out.mkdir(parents=True, exist_ok=True)
    s: dict[str, Any] = {"label": args.label, "date": datetime.now().isoformat(timespec="seconds")}  # noqa: DTZ005
    git_state(s)
    max_cc = radon(out, s)
    for step in (cognitive, duplication, dead_code, dependencies, imports, coupling):
        step(out, s)
    hotspots(s, max_cc)
    if args.coverage:
        coverage(out, s)
    (out / "summary.json").write_text(json.dumps(s, indent=1, ensure_ascii=False), encoding="utf-8")
    dirty = s["git_dirty_backend_files"]
    print(f"# Mesures `{args.label}` ({s['git_head']}, {dirty} fichiers backend modifiés)\n")
    for key, value in s.items():
        if isinstance(value, list):
            print(f"\n{key}:" + ("".join(f"\n  {v}" for v in value) if value else " (aucun)"))
        elif key not in ("label", "date", "git_head"):
            print(f"- {key}: {value}")
    print(f"\nSorties brutes : {out.relative_to(ROOT).as_posix()}/")
    if args.compare:
        compare(s, args.compare)


if __name__ == "__main__":
    main()
