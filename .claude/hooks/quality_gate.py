"""Claude Code hooks for Tempo (configured in .claude/settings.json and agent frontmatter).

    post-edit   PostToolUse Edit|Write: Ruff feedback on an edited backend Python file;
                records the file for the end-of-turn gate and marks the graph stale.
    stop        Stop/SubagentStop: Ruff on the recorded files and mypy on src and tests.
                Blocks the first stop on failure, then only warns (no loop).
    graph       Stop, async: `graphify update .` when code changed and a graph exists.
    tests-only  PreToolUse Edit|Write for the tester agent: writes limited to test trees.

Every mode answers with hook JSON and exits 0: a broken environment never blocks a session.
State lives in the session scratchpad, never in the repository. A file edited in an agent
worktree is checked against the backend tree that contains it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[2]).resolve()
MAX_OUTPUT = 6000


def state_dir(data: dict[str, Any]) -> Path:
    scratch = data.get("scratchpad_dir")
    base = Path(scratch) if scratch else Path(tempfile.gettempdir()) / "tempo-claude"
    path = base / f"tempo-hooks-{data.get('session_id', 'session')}"
    path.mkdir(parents=True, exist_ok=True)
    return path


def run(args: list[str], cwd: Path) -> tuple[int, str]:
    proc = subprocess.run(  # noqa: S603 - fixed tool invocations
        args, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def backend_of(path: Path) -> Path | None:
    """Backend tree holding the file: the main checkout or an agent worktree."""
    return next(
        (p for p in path.parents if p.name == "backend" and (p / "pyproject.toml").exists()),
        None,
    )


def ruff(files: list[Path], backend: Path) -> list[str]:
    names = [str(f) for f in files]
    python = [sys.executable, "-m", "ruff"]
    problems = []
    code, out = run([*python, "format", "--check", "--diff", *names], backend)
    if code:
        problems.append(f"ruff format (corrige avec `uv run ruff format <fichier>`) :\n{out}")
    code, out = run([*python, "check", "--output-format", "concise", *names], backend)
    if code:
        problems.append(f"ruff check :\n{out}")
    return problems


def emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload))  # ASCII escapes: safe whatever the console code page


def post_edit(data: dict[str, Any]) -> None:
    raw = (data.get("tool_input") or {}).get("file_path")
    if not raw or not raw.endswith(".py"):
        return
    path = Path(raw).resolve()
    if not within(path, ROOT):
        return
    state = state_dir(data)
    (state / "graph-stale").touch()
    backend = backend_of(path)
    if backend is None or not path.exists():
        return
    with (state / "edited.txt").open("a", encoding="utf-8") as f:
        f.write(f"{path}\n")
    problems = ruff([path], backend)
    if problems:
        context = f"Ruff signale des problèmes dans {path.name} :\n\n" + "\n\n".join(problems)
        emit(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PostToolUse",
                    "additionalContext": context[:MAX_OUTPUT],
                }
            }
        )


def stop(data: dict[str, Any]) -> None:
    edited_list = state_dir(data) / "edited.txt"
    if not edited_list.exists():
        return
    lines = edited_list.read_text(encoding="utf-8").splitlines()
    files = sorted({Path(p) for p in lines if p and Path(p).exists()})
    problems = []
    for backend in sorted({b for f in files if (b := backend_of(f))}):
        problems += ruff([f for f in files if backend_of(f) == backend], backend)
        code, out = run([sys.executable, "-m", "mypy", "src", "tests"], backend)
        if code:
            problems.append(f"mypy src tests ({backend}) :\n{out}")
    if not problems:
        edited_list.unlink()
        return
    if data.get("stop_hook_active"):
        emit({"systemMessage": "Tempo : ruff ou mypy reste en échec sur le backend."})
        return
    intro = (
        "Contrôles de fin de tour en échec sur le backend. Corrige ce qui provient de tes "
        "modifications ; signale sans les corriger les erreurs d'autres fichiers.\n\n"
    )
    emit({"decision": "block", "reason": (intro + "\n\n".join(problems))[:MAX_OUTPUT]})


def graph(data: dict[str, Any]) -> None:
    marker = state_dir(data) / "graph-stale"
    graphify = shutil.which("graphify")
    if not marker.exists() or not graphify or not (ROOT / "graphify-out/graph.json").exists():
        return
    marker.unlink()
    run([graphify, "update", "."], ROOT)


def in_test_tree(path: Path) -> bool:
    """Under the ``tests`` tree of the backend or of the Home Assistant integration
    (``homeassistant/tests``, next to ``custom_components/`` at the root), in the main checkout
    or in an agent worktree."""
    return any(
        tests.name == "tests"
        and (
            ((tests.parent / "pyproject.toml").exists() and (tests.parent / "src/tempo").is_dir())
            or (
                tests.parent.name == "homeassistant"
                and (tests.parent.parent / "custom_components/tempo").is_dir()
            )
        )
        for tests in path.parents
    )


def tests_only(data: dict[str, Any]) -> None:
    raw = (data.get("tool_input") or {}).get("file_path") or ""
    if raw and in_test_tree(Path(raw).resolve()):
        return
    reason = (
        "L'agent tester écrit uniquement sous backend/tests ou homeassistant/tests, "
        f"pas dans {raw!r}. Décris le changement applicatif nécessaire dans ton rapport."
    )
    emit(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        }
    )


MODES = {"post-edit": post_edit, "stop": stop, "graph": graph, "tests-only": tests_only}

if __name__ == "__main__":
    try:
        MODES[sys.argv[1]](json.loads(sys.stdin.buffer.read().decode("utf-8") or "{}"))
    except Exception as exc:  # a hook failure must never block the session
        print(f"quality_gate {sys.argv[1:]}: {exc}", file=sys.stderr)
