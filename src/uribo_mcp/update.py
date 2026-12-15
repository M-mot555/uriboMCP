"""``uribo-mcp update``: bring a git checkout up to date without downloading it again.

Every call to git, uv and PowerShell goes through a *runner* (``Runner``) so that
tests can replace it.  The command never rewinds anything by itself: when
``uv sync`` fails after the checkout moved, it reports the old and new HEAD and
how to repair or revert by hand, because a hard reset could discard changes the
user made in the working tree.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout

from uribo_mcp.subprocesses import hidden_process_kwargs

PROJECT_NAME = "uribo-mcp"
LAUNCHER_NAMES = frozenset({"uribo-mcp", "uribo-mcp.exe"})
MAX_LISTED_COMMITS = 50
STDERR_TAIL_LINES = 20
STDERR_TAIL_CHARS = 2000

EXIT_CODES = {
    "up_to_date": 0,
    "updated": 0,
    "check": 0,
    "failed": 1,
    "refused": 2,
    "not_git": 3,
}

_PROCESS_QUERY = (
    "Get-CimInstance Win32_Process | "
    "Select-Object ProcessId,ParentProcessId,ExecutablePath | ConvertTo-Json -Compress"
)


@dataclass(frozen=True)
class RunResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


# (argv, cwd, timeout seconds) -> RunResult.  Must not raise for a failing command.
Runner = Callable[..., RunResult]


def subprocess_runner(
    argv: Sequence[str], cwd: Path | None = None, timeout: float | None = None
) -> RunResult:
    """Run one command for real; failures to start or to finish become a RunResult."""
    env = dict(os.environ)
    env.setdefault("GIT_TERMINAL_PROMPT", "0")  # never wait for a password prompt
    try:
        done = subprocess.run(
            list(argv),
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **hidden_process_kwargs(),
        )
    except FileNotFoundError as exc:
        return RunResult(127, "", str(exc))
    except subprocess.TimeoutExpired:
        return RunResult(124, "", f"timed out after {timeout} seconds")
    except OSError as exc:
        return RunResult(126, "", str(exc))
    return RunResult(done.returncode, done.stdout or "", done.stderr or "")


@dataclass
class Environment:
    """Facts about the running process; replaced wholesale in tests."""

    platform: str = field(default_factory=lambda: sys.platform)
    pid: int = field(default_factory=os.getpid)
    argv0: str = field(default_factory=lambda: sys.argv[0] if sys.argv else "")
    which: Callable[[str], str | None] = shutil.which
    start: Path = field(default_factory=lambda: Path(__file__).resolve().parent)

    @property
    def windows(self) -> bool:
        return self.platform == "win32"


@dataclass
class UpdateResult:
    status: str = "refused"
    root: Path | None = None
    old_head: str | None = None
    new_head: str | None = None
    behind: int | None = None
    commits: list[str] = field(default_factory=list)
    reason: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.status]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "root": self.root,
            "old_head": self.old_head,
            "new_head": self.new_head,
            "behind": self.behind,
            "commits": self.commits,
            "reason": self.reason,
            "steps": self.steps,
            "next_steps": self.next_steps,
        }

    def step(self, name: str, ok: bool, detail: str | None = None) -> None:
        entry: dict[str, Any] = {"step": name, "ok": ok}
        if detail:
            entry["detail"] = detail
        self.steps.append(entry)

    def refuse(self, name: str, reason: str, *next_steps: str) -> UpdateResult:
        self.step(name, False, reason)
        self.status = "refused"
        self.reason = reason
        self.next_steps.extend(next_steps)
        return self

    def fail(self, name: str, detail: str, *next_steps: str) -> UpdateResult:
        self.step(name, False, detail)
        self.status = "failed"
        self.reason = detail
        self.next_steps.extend(next_steps)
        return self


def find_install_root(start: Path) -> Path | None:
    """Nearest ancestor of ``start`` whose pyproject.toml names this project."""
    for directory in (start, *start.parents):
        pyproject = directory / "pyproject.toml"
        if not pyproject.is_file():
            continue
        try:
            name = tomllib.loads(pyproject.read_text(encoding="utf-8")).get("project", {}).get("name")
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if name == PROJECT_NAME:
            return directory
    return None


def _tail(text: str) -> str:
    lines = text.strip().splitlines()[-STDERR_TAIL_LINES:]
    return "\n".join(lines)[-STDERR_TAIL_CHARS:]


def _norm(path: str | Path) -> str:
    return str(path).replace("/", "\\").rstrip("\\").lower()


def other_venv_processes(
    runner: Runner, env: Environment, root: Path
) -> tuple[list[dict[str, Any]] | None, str]:
    """Processes running from ``<root>/.venv`` other than this one and its ancestors.

    A venv's ``Scripts\\python.exe`` can be a thin relay that starts the real
    interpreter as its child, so the parent of this process is often a venv
    executable too.  Only strangers count.  Returns ``(None, why)`` when the
    process list could not be read.
    """
    shell = env.which("powershell") or env.which("pwsh")
    if not shell:
        return None, "PowerShell was not found on PATH"
    done = runner([shell, "-NoProfile", "-NonInteractive", "-Command", _PROCESS_QUERY], None, 60)
    if done.returncode != 0:
        return None, f"process list failed: {_tail(done.stderr)}"
    try:
        rows = json.loads(done.stdout or "[]")
    except json.JSONDecodeError:
        return None, "process list was not valid JSON"
    if isinstance(rows, dict):
        rows = [rows]
    parents: dict[int, int] = {}
    for row in rows:
        try:
            parents[int(row["ProcessId"])] = int(row.get("ParentProcessId") or 0)
        except (KeyError, TypeError, ValueError):
            continue
    own = {env.pid}
    current = env.pid
    while current in parents and parents[current] not in own and parents[current] > 0:
        current = parents[current]
        own.add(current)
    prefix = _norm(root / ".venv") + "\\"
    strangers: list[dict[str, Any]] = []
    for row in rows:
        exe = row.get("ExecutablePath")
        try:
            pid = int(row["ProcessId"])
        except (KeyError, TypeError, ValueError):
            continue
        if exe and pid not in own and _norm(exe).startswith(prefix):
            strangers.append({"pid": pid, "exe": str(exe)})
    return strangers, ""


def _not_git(result: UpdateResult, root: Path | None) -> UpdateResult:
    result.status = "not_git"
    if root is not None and (root / "manifest.json").is_file():
        result.reason = "This copy is an MCPB bundle (manifest.json, no .git)."
        result.next_steps = [
            "Download the newest uribo-mcp.mcpb from "
            "https://github.com/Pinati-kobe/uriboMCP/releases.",
            "Install it from Claude Desktop (Settings > Extensions) over this one, then restart Claude Desktop.",
        ]
    elif root is not None:
        result.reason = "This copy has no .git (it looks like a zip download)."
        result.next_steps = [
            "Install the new version into a new folder: `git clone https://github.com/Pinati-kobe/uriboMCP.git` "
            "and `uv sync` there (docs/install-for-agents.md).",
            "Copy config.local.toml from this folder into the new one, then run `uv run uribo-mcp doctor`.",
            "Point your MCP client at the new folder and restart it; this folder can then be removed.",
        ]
    else:
        result.reason = "No uriboMCP checkout was found above the installed package."
        result.next_steps = [
            "Install from a git clone (docs/install-for-agents.md); this install cannot be updated in place.",
        ]
    result.step("find_root", False, result.reason)
    return result


def run_update(
    *,
    check: bool = False,
    lock_path: Callable[[], Path],
    runner: Runner = subprocess_runner,
    env: Environment | None = None,
    doctor_args: Sequence[str] = (),
) -> UpdateResult:
    """Update the checkout, or only report how far behind it is when ``check``."""
    env = env or Environment()
    root = find_install_root(env.start)
    result = UpdateResult(root=root)
    if root is None or not (root / ".git").exists():
        return _not_git(result, root)
    with ExitStack() as stack:
        return _update(result, root, check, lock_path, runner, env, tuple(doctor_args), stack)


def _git(runner: Runner, root: Path, *args: str, timeout: float = 120) -> RunResult:
    return runner(["git", *args], root, timeout)


def _update(
    result: UpdateResult,
    root: Path,
    check: bool,
    lock_path: Callable[[], Path],
    runner: Runner,
    env: Environment,
    doctor_args: tuple[str, ...],
    stack: ExitStack,
) -> UpdateResult:
    # --- preconditions: refuse without changing anything -------------------------
    missing = [name for name in ("git", "uv") if not env.which(name)]
    if missing:
        return result.refuse(
            "tools", f"{' and '.join(missing)} not found on PATH",
            "Install Git and uv (winget install --id Git.Git -e / astral-sh.uv -e), then run this again.",
        )
    result.step("tools", True)

    status = _git(runner, root, "status", "--porcelain", "--untracked-files=no")
    if status.returncode != 0:
        return result.refuse("working_tree", f"git status failed: {_tail(status.stderr)}")
    if status.stdout.strip():
        changed = [line.rstrip() for line in status.stdout.splitlines() if line.strip()]
        return result.refuse(
            "working_tree",
            f"working tree has {len(changed)} uncommitted change(s): " + "; ".join(changed[:10]),
            "Commit or discard those changes (git status shows them), then run this again.",
        )
    result.step("working_tree", True, "clean")

    upstream = _git(runner, root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream.returncode != 0 or not upstream.stdout.strip():
        return result.refuse(
            "upstream", "the current branch has no upstream branch",
            "Set one, for example: git branch --set-upstream-to=origin/main",
        )
    result.step("upstream", True, upstream.stdout.strip())

    if env.windows and not check:
        launcher = Path(env.argv0.replace("\\", "/")).name.lower() in LAUNCHER_NAMES
        if launcher:
            return result.refuse(
                "launcher",
                "started from uribo-mcp.exe, which Windows keeps open while uv replaces it",
                f'Run: uv run --directory "{root}" python -m uribo_mcp update',
            )
        strangers, why = other_venv_processes(runner, env, root)
        if strangers is None:
            return result.refuse("venv_processes", f"could not list processes: {why}")
        if strangers:
            shown = ", ".join(f"{p['pid']} ({Path(p['exe'].replace(chr(92), '/')).name})" for p in strangers[:10])
            return result.refuse(
                "venv_processes",
                f"{len(strangers)} other process(es) run from {root}\\.venv: {shown}",
                "Close MCP clients (Claude, Codex, ...) and stop scheduled syncs that use uriboMCP, then run this again.",
            )
        result.step("venv_processes", True, "none besides this process and its parents")

    if not check:
        try:
            path = lock_path()
        except Exception as exc:  # unreadable config: the lock cannot be located
            return result.refuse("sync_lock", f"cannot locate sync.lock: {exc}")
        lock = FileLock(str(path))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock.acquire(timeout=0)
        except Timeout:
            return result.refuse(
                "sync_lock", f"a sync is running ({path})",
                "Wait for the sync to finish (get_refresh_status), then run this again.",
            )
        stack.callback(lock.release)
        result.step("sync_lock", True, "held until the update ends")

    # --- compare with upstream ------------------------------------------------------
    head = _git(runner, root, "rev-parse", "HEAD")
    if head.returncode != 0:
        return result.refuse("head", f"git rev-parse HEAD failed: {_tail(head.stderr)}")
    result.old_head = head.stdout.strip()

    fetch = _git(runner, root, "fetch", timeout=300)
    if fetch.returncode != 0:
        return result.fail(
            "fetch", f"git fetch failed: {_tail(fetch.stderr)}",
            "Nothing was changed. Check the network connection and run this again.",
        )
    result.step("fetch", True)

    counts = _git(runner, root, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    try:
        ahead, behind = (int(part) for part in counts.stdout.split())
    except ValueError:
        return result.fail("compare", f"could not compare with upstream: {_tail(counts.stderr or counts.stdout)}")
    result.behind = behind
    if behind and ahead:
        return result.refuse(
            "diverged",
            f"local branch has {ahead} commit(s) not upstream and is {behind} behind: not a fast-forward",
            "Merge or rebase by hand (git status, git log @{u}..), then run this again.",
        )
    if behind == 0:
        result.status = "up_to_date"
        result.new_head = result.old_head
        result.step("compare", True, "already up to date" + (f" ({ahead} local commit(s) ahead)" if ahead else ""))
        return result

    listing = _git(runner, root, "log", "--format=%h %s", "-n", str(MAX_LISTED_COMMITS), "HEAD..@{u}")
    result.commits = [line for line in listing.stdout.splitlines() if line.strip()]
    result.step("compare", True, f"{behind} commit(s) behind")
    if check:
        result.status = "check"
        result.new_head = result.old_head
        result.next_steps.append("Run `uribo-mcp update` to apply.")
        return result

    # --- apply ------------------------------------------------------------------------
    pull = _git(runner, root, "pull", "--ff-only", timeout=300)
    if pull.returncode != 0:
        return result.fail(
            "pull", f"git pull --ff-only failed: {_tail(pull.stderr)}",
            f"The checkout is still at {result.old_head}. Fix the cause above and run this again.",
        )
    new_head = _git(runner, root, "rev-parse", "HEAD")
    result.new_head = new_head.stdout.strip() if new_head.returncode == 0 else None
    result.step("pull", True, f"{result.old_head[:10]} -> {(result.new_head or '?')[:10]}")

    sync = runner(["uv", "sync", "--locked"], root, 1800)
    if sync.returncode != 0:
        result.fail(
            "uv_sync", f"uv sync --locked failed (exit {sync.returncode}): {_tail(sync.stderr)}",
            "Nothing was rewound. Close every MCP client that runs uriboMCP, then run `uv sync --locked` "
            f'in "{root}" to finish the update.',
            f"To go back instead: git checkout {result.old_head} && uv sync --locked "
            f"(the update moved HEAD from {result.old_head} to {result.new_head}).",
        )
        return result
    result.step("uv_sync", True)

    doctor = runner(["uv", "run", "uribo-mcp", *doctor_args, "doctor"], root, 300)
    detail = _doctor_detail(doctor)
    result.step("doctor", doctor.returncode == 0, detail)
    result.status = "updated"
    if doctor.returncode != 0:
        result.next_steps.append("`uribo-mcp doctor` reported problems; run it again and read its output.")
    result.next_steps.append(
        "Restart your MCP clients (or any running `uribo-mcp serve`) so they load the new version."
    )
    return result


def _doctor_detail(done: RunResult) -> str:
    try:
        report = json.loads(done.stdout)
    except (json.JSONDecodeError, TypeError):
        return "" if done.returncode == 0 else _tail(done.stderr)
    failing = [
        name
        for name, value in report.items()
        if isinstance(value, dict) and not value.get("ok", True) and value.get("required", True)
    ]
    return ("failing checks: " + ", ".join(failing)) if failing else "all required checks passed"


__all__ = [
    "Environment",
    "RunResult",
    "UpdateResult",
    "find_install_root",
    "other_venv_processes",
    "run_update",
    "subprocess_runner",
]
