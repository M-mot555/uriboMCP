"""`uribo-mcp update`: every git / uv / PowerShell call goes through a fake runner."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from filelock import FileLock

from uribo_mcp import cli
from uribo_mcp.update import (
    Environment,
    RunResult,
    UpdateResult,
    find_install_root,
    run_update,
    subprocess_runner,
)

OLD = "a" * 40
NEW = "b" * 40
SELF_PID = 4000


class FakeRunner:
    """Answers by argv prefix; remembers every call so tests can see what ran."""

    def __init__(self, *, behind=2, ahead=0, dirty="", upstream=True, pull_rc=0,
                 sync_rc=0, doctor_rc=0, processes=None, fetch_rc=0):
        self.calls: list[tuple[str, ...]] = []
        self.pulled = False
        self.behind, self.ahead, self.dirty = behind, ahead, dirty
        self.upstream, self.pull_rc, self.sync_rc = upstream, pull_rc, sync_rc
        self.doctor_rc, self.processes, self.fetch_rc = doctor_rc, processes, fetch_rc

    def __call__(self, argv, cwd=None, timeout=None) -> RunResult:
        argv = tuple(argv)
        self.calls.append(argv)
        if argv[:2] == ("git", "status"):
            return RunResult(0, self.dirty)
        if argv[:3] == ("git", "rev-parse", "--abbrev-ref"):
            return RunResult(0, "origin/main\n") if self.upstream else RunResult(128, "", "no upstream")
        if argv[:3] == ("git", "rev-parse", "HEAD"):
            return RunResult(0, (NEW if self.pulled else OLD) + "\n")
        if argv[:2] == ("git", "fetch"):
            return RunResult(self.fetch_rc, "", "could not resolve host" if self.fetch_rc else "")
        if argv[:2] == ("git", "rev-list"):
            return RunResult(0, f"{self.ahead}\t{self.behind}\n")
        if argv[:2] == ("git", "log"):
            return RunResult(0, "".join(f"c{i:06d} commit {i}\n" for i in range(self.behind)))
        if argv[:2] == ("git", "pull"):
            self.pulled = self.pull_rc == 0
            return RunResult(self.pull_rc, "", "pull failed" if self.pull_rc else "")
        if argv[:2] == ("uv", "sync"):
            return RunResult(self.sync_rc, "", "error: failed to remove python.exe\n" if self.sync_rc else "")
        if argv[:2] == ("uv", "run"):
            return RunResult(self.doctor_rc, json.dumps({"ok": not self.doctor_rc, "python": {"ok": True}}))
        if argv[0] in {"powershell", "pwsh"} or argv[0].endswith("powershell"):
            return RunResult(0, json.dumps(self.processes or []))
        raise AssertionError(f"unexpected command {argv}")

    def ran(self, *prefix: str) -> bool:
        return any(call[: len(prefix)] == prefix for call in self.calls)


def make_install(tmp_path: Path, *, git: bool = True, mcpb: bool = False) -> Path:
    root = tmp_path / "uriboMCP"
    (root / "src" / "uribo_mcp").mkdir(parents=True)
    (root / "pyproject.toml").write_text('[project]\nname = "uribo-mcp"\n', encoding="utf-8")
    (root / "src" / "uribo_mcp" / "__init__.py").write_text("", encoding="utf-8")
    if git:
        (root / ".git").mkdir()
    if mcpb:
        (root / "manifest.json").write_text("{}", encoding="utf-8")
    return root


def environment(root: Path, *, platform="darwin", argv0="/venv/bin/python", pid=SELF_PID) -> Environment:
    return Environment(
        platform=platform,
        pid=pid,
        argv0=argv0,
        which=lambda name: f"/usr/bin/{name}",
        start=root / "src" / "uribo_mcp",
    )


def snapshot(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): (path.read_bytes() if path.is_file() else None)
        for path in sorted(root.rglob("*"))
    }


@pytest.fixture
def root(tmp_path) -> Path:
    return make_install(tmp_path)


@pytest.fixture
def lock_path(tmp_path) -> Path:
    return tmp_path / "data" / "sync.lock"


def update(root, lock_path, runner, *, check=False, env=None, **env_kwargs) -> UpdateResult:
    return run_update(
        check=check,
        lock_path=lambda: lock_path,
        runner=runner,
        env=env or environment(root, **env_kwargs),
    )


def assert_nothing_changed(runner: FakeRunner) -> None:
    for verb in ("fetch", "pull", "reset", "checkout", "merge"):
        assert not runner.ran("git", verb), verb
    assert not runner.ran("uv")


# --- results -------------------------------------------------------------------------


def test_up_to_date(root, lock_path):
    runner = FakeRunner(behind=0)
    result = update(root, lock_path, runner)
    assert result.status == "up_to_date" and result.exit_code == 0
    assert result.old_head == result.new_head == OLD
    assert result.behind == 0
    assert not runner.ran("git", "pull") and not runner.ran("uv")


def test_local_commits_ahead_count_as_up_to_date(root, lock_path):
    result = update(root, lock_path, FakeRunner(behind=0, ahead=3))
    assert result.status == "up_to_date"


def test_check_lists_commits_and_changes_nothing(root, lock_path):
    runner = FakeRunner(behind=3)
    result = update(root, lock_path, runner, check=True)
    assert result.status == "check" and result.exit_code == 0
    assert result.behind == 3
    assert result.commits == ["c000000 commit 0", "c000001 commit 1", "c000002 commit 2"]
    assert result.old_head == OLD
    assert runner.ran("git", "fetch")
    assert not runner.ran("git", "pull") and not runner.ran("uv")
    assert not lock_path.exists()  # --check does not take sync.lock


def test_updated_pulls_syncs_and_runs_doctor(root, lock_path):
    runner = FakeRunner(behind=2)
    result = update(root, lock_path, runner)
    assert result.status == "updated" and result.exit_code == 0
    assert (result.old_head, result.new_head, result.behind) == (OLD, NEW, 2)
    order = [call[:2] for call in runner.calls if call[0] == "uv" or call[:2] == ("git", "pull")]
    assert order == [("git", "pull"), ("uv", "sync"), ("uv", "run")]
    assert ("git", "pull", "--ff-only") in runner.calls
    assert ("uv", "sync", "--locked") in runner.calls
    assert ("uv", "run", "uribo-mcp", "doctor") in runner.calls
    assert any("Restart" in text for text in result.next_steps)
    assert [step["step"] for step in result.steps][-2:] == ["uv_sync", "doctor"]
    payload = json.loads(json.dumps(result.to_dict(), default=str))
    assert {"status", "root", "old_head", "new_head", "behind", "steps", "next_steps"} <= set(payload)


def test_doctor_problems_do_not_undo_the_update(root, lock_path):
    result = update(root, lock_path, FakeRunner(doctor_rc=1))
    assert result.status == "updated"
    assert result.steps[-1]["ok"] is False
    assert any("doctor" in text for text in result.next_steps)


# --- refusals: nothing changes, exit code 2 ------------------------------------------------


def test_dirty_working_tree_is_refused(root, lock_path):
    runner = FakeRunner(dirty=" M src/uribo_mcp/server.py\n")
    result = update(root, lock_path, runner)
    assert result.status == "refused" and result.exit_code == 2
    assert "server.py" in (result.reason or "")
    assert_nothing_changed(runner)


def test_diverged_branch_is_refused(root, lock_path):
    runner = FakeRunner(ahead=1, behind=2)
    result = update(root, lock_path, runner)
    assert result.status == "refused" and result.exit_code == 2
    assert "fast-forward" in (result.reason or "")
    assert not runner.ran("git", "pull") and not runner.ran("uv")
    assert not runner.ran("git", "reset")


def test_missing_upstream_is_refused(root, lock_path):
    runner = FakeRunner(upstream=False)
    result = update(root, lock_path, runner, check=True)
    assert result.status == "refused" and result.exit_code == 2
    assert "upstream" in (result.reason or "")
    assert_nothing_changed(runner)


def test_missing_git_or_uv_is_refused(root, lock_path):
    runner = FakeRunner()
    env = environment(root)
    env.which = lambda name: None if name == "uv" else f"/usr/bin/{name}"
    result = update(root, lock_path, runner, env=env)
    assert result.status == "refused" and "uv" in (result.reason or "")
    assert runner.calls == []


def test_sync_lock_in_use_is_refused(root, lock_path):
    lock_path.parent.mkdir(parents=True)
    runner = FakeRunner()
    with FileLock(str(lock_path)):  # a running sync holds this
        result = update(root, lock_path, runner)
    assert result.status == "refused" and result.exit_code == 2
    assert "sync" in (result.reason or "")
    assert not runner.ran("git", "fetch") and not runner.ran("git", "pull") and not runner.ran("uv")


def test_sync_lock_is_held_until_the_update_ends(root, lock_path):
    seen: list[bool] = []

    class Probe(FakeRunner):
        def __call__(self, argv, cwd=None, timeout=None):
            if tuple(argv)[:2] == ("uv", "sync"):
                try:
                    other = FileLock(str(lock_path))
                    other.acquire(timeout=0)
                    other.release()
                    seen.append(False)
                except Exception:
                    seen.append(True)
            return super().__call__(argv, cwd, timeout)

    assert update(root, lock_path, Probe()).status == "updated"
    assert seen == [True]
    free = FileLock(str(lock_path))
    free.acquire(timeout=0)  # released afterwards
    free.release()


# --- failure: report, never rewind -----------------------------------------------------------


def test_uv_sync_failure_reports_both_heads_and_does_not_reset(root, lock_path):
    runner = FakeRunner(sync_rc=2)
    result = update(root, lock_path, runner)
    assert result.status == "failed" and result.exit_code == 1
    assert result.old_head == OLD and result.new_head == NEW
    assert "failed to remove python.exe" in (result.reason or "")
    text = "\n".join(result.next_steps)
    assert f"git checkout {OLD}" in text and "uv sync --locked" in text
    assert not runner.ran("git", "reset") and not runner.ran("git", "checkout")
    assert not any("reset" in part for call in runner.calls for part in call)
    assert not runner.ran("uv", "run")  # no doctor on a broken environment


def test_fetch_failure_is_reported_and_changes_nothing(root, lock_path):
    runner = FakeRunner(fetch_rc=128)
    result = update(root, lock_path, runner)
    assert result.status == "failed" and result.old_head == OLD
    assert not runner.ran("git", "pull") and not runner.ran("uv")


def test_pull_failure_is_reported_and_stops(root, lock_path):
    runner = FakeRunner(pull_rc=1)
    result = update(root, lock_path, runner)
    assert result.status == "failed" and result.exit_code == 1
    assert not runner.ran("uv")


# --- not a git checkout: exit 3, files untouched ---------------------------------------------------


@pytest.mark.parametrize("mcpb", [True, False], ids=["mcpb", "zip"])
def test_checkout_without_git_exits_3_and_changes_nothing(tmp_path, lock_path, mcpb):
    root = make_install(tmp_path, git=False, mcpb=mcpb)
    before = snapshot(root)
    runner = FakeRunner()
    result = update(root, lock_path, runner)
    assert result.status == "not_git" and result.exit_code == 3
    assert runner.calls == []
    assert snapshot(root) == before
    assert not lock_path.exists()
    text = " ".join(result.next_steps)
    assert (".mcpb" in text) is mcpb
    assert ("git clone" in text) is (not mcpb)


def test_no_checkout_at_all_exits_3(tmp_path, lock_path):
    stray = tmp_path / "site-packages" / "uribo_mcp"
    stray.mkdir(parents=True)
    result = update(tmp_path, lock_path, FakeRunner(), env=Environment(start=stray))
    assert result.status == "not_git" and result.root is None


def test_find_install_root_ignores_other_projects(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "other"\n', encoding="utf-8")
    inner = tmp_path / "pkg"
    inner.mkdir()
    assert find_install_root(inner) is None


# --- Windows ------------------------------------------------------------------------------------------


def venv_exe(root: Path, name: str) -> str:
    return str(root / ".venv" / "Scripts" / name)


def test_windows_launcher_is_refused_with_the_python_m_command(root, lock_path):
    runner = FakeRunner()
    result = update(
        root, lock_path, runner, platform="win32", argv0=venv_exe(root, "uribo-mcp.exe")
    )
    assert result.status == "refused" and result.exit_code == 2
    assert f'uv run --directory "{root}" python -m uribo_mcp update' in " ".join(result.next_steps)
    assert not runner.ran("git", "pull") and not runner.ran("uv")


def test_windows_other_venv_process_is_refused(root, lock_path):
    stranger = {"ProcessId": 777, "ParentProcessId": 1, "ExecutablePath": venv_exe(root, "pythonw.exe")}
    me = {"ProcessId": SELF_PID, "ParentProcessId": 3000, "ExecutablePath": venv_exe(root, "python.exe")}
    runner = FakeRunner(processes=[stranger, me])
    result = update(root, lock_path, runner, platform="win32", argv0="python")
    assert result.status == "refused" and result.exit_code == 2
    assert "777" in (result.reason or "")
    assert not runner.ran("git", "pull") and not runner.ran("uv")


def test_windows_relay_python_exe_parent_does_not_block(root, lock_path):
    # `.venv\Scripts\python.exe` starts the real interpreter as its child, so the
    # parent of this process is itself a venv executable.
    relay = {"ProcessId": 3000, "ParentProcessId": 2000, "ExecutablePath": venv_exe(root, "python.exe")}
    me = {"ProcessId": SELF_PID, "ParentProcessId": 3000, "ExecutablePath": r"C:\Python\python.exe"}
    shell = {"ProcessId": 2000, "ParentProcessId": 1, "ExecutablePath": r"C:\Windows\System32\cmd.exe"}
    elsewhere = {"ProcessId": 9, "ParentProcessId": 1, "ExecutablePath": r"D:\other\.venv\Scripts\python.exe"}
    runner = FakeRunner(processes=[relay, me, shell, elsewhere])
    result = update(root, lock_path, runner, platform="win32", argv0="python")
    assert result.status == "updated", result.reason
    assert runner.ran("git", "pull") and runner.ran("uv", "sync")


def test_windows_single_process_object_and_unlisted_paths(root, lock_path):
    # ConvertTo-Json yields an object, not an array, for a single process.
    me = {"ProcessId": SELF_PID, "ParentProcessId": 1, "ExecutablePath": None}
    runner = FakeRunner()
    runner.processes = me
    result = update(root, lock_path, runner, platform="win32", argv0="python")
    assert result.status == "updated", result.reason


def test_windows_check_skips_the_process_and_launcher_checks(root, lock_path):
    runner = FakeRunner(behind=1)
    result = update(
        root, lock_path, runner, check=True, platform="win32", argv0=venv_exe(root, "uribo-mcp.exe")
    )
    assert result.status == "check"
    assert not any("powershell" in call[0] for call in runner.calls)


def test_windows_process_list_failure_refuses(root, lock_path):
    class Broken(FakeRunner):
        def __call__(self, argv, cwd=None, timeout=None):
            if "powershell" in tuple(argv)[0]:
                return RunResult(1, "", "access denied")
            return super().__call__(argv, cwd, timeout)

    runner = Broken()
    result = update(root, lock_path, runner, platform="win32", argv0="python")
    assert result.status == "refused"
    assert not runner.ran("git", "pull")


# --- real git, fake uv ------------------------------------------------------------------------------------


needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, capture_output=True, text=True, check=True,
    )
    return done.stdout


class RealGitFakeUv:
    def __init__(self):
        self.uv_calls: list[tuple[str, ...]] = []

    def __call__(self, argv, cwd=None, timeout=None):
        if argv[0] == "git":
            return subprocess_runner(argv, cwd, timeout)
        self.uv_calls.append(tuple(argv))
        return RunResult(0, "{}")


@pytest.fixture
def clones(tmp_path, monkeypatch):
    for key in ("NAME", "EMAIL"):
        monkeypatch.setenv(f"GIT_AUTHOR_{key}", "t")
        monkeypatch.setenv(f"GIT_COMMITTER_{key}", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.invalid")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.invalid")
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    (origin / "pyproject.toml").write_text('[project]\nname = "uribo-mcp"\n', encoding="utf-8")
    (origin / "src" / "uribo_mcp").mkdir(parents=True)
    (origin / "src" / "uribo_mcp" / "__init__.py").write_text("", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "first")
    work = tmp_path / "work"
    git(tmp_path, "clone", "-q", str(origin), str(work))
    return origin, work


@needs_git
def test_real_git_check_then_update(clones, lock_path):
    origin, work = clones
    (origin / "new.txt").write_text("x", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "second commit")
    runner = RealGitFakeUv()
    env = environment(work)

    checked = run_update(check=True, lock_path=lambda: lock_path, runner=runner, env=env)
    assert checked.status == "check" and checked.behind == 1
    assert checked.commits[0].endswith("second commit")
    assert not (work / "new.txt").exists() and runner.uv_calls == []

    done = run_update(lock_path=lambda: lock_path, runner=runner, env=env)
    assert done.status == "updated"
    assert (work / "new.txt").read_text(encoding="utf-8") == "x"
    assert done.new_head == git(work, "rev-parse", "HEAD").strip() != done.old_head
    assert [call[:2] for call in runner.uv_calls] == [("uv", "sync"), ("uv", "run")]

    again = run_update(lock_path=lambda: lock_path, runner=runner, env=env)
    assert again.status == "up_to_date"


@needs_git
def test_real_git_diverged_and_dirty_are_refused(clones, lock_path):
    origin, work = clones
    (origin / "upstream.txt").write_text("u", encoding="utf-8")
    git(origin, "add", ".")
    git(origin, "commit", "-q", "-m", "upstream change")
    (work / "local.txt").write_text("l", encoding="utf-8")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "local change")
    head = git(work, "rev-parse", "HEAD")
    runner = RealGitFakeUv()
    env = environment(work)

    diverged = run_update(lock_path=lambda: lock_path, runner=runner, env=env)
    assert diverged.status == "refused" and "fast-forward" in (diverged.reason or "")
    assert git(work, "rev-parse", "HEAD") == head and runner.uv_calls == []

    (work / "pyproject.toml").write_text('[project]\nname = "uribo-mcp"\n# edit\n', encoding="utf-8")
    dirty = run_update(lock_path=lambda: lock_path, runner=runner, env=env)
    assert dirty.status == "refused" and "uncommitted" in (dirty.reason or "")
    assert "# edit" in (work / "pyproject.toml").read_text(encoding="utf-8")


def test_subprocess_runner_reports_a_missing_program():
    done = subprocess_runner(["uribo-mcp-no-such-program"])
    assert done.returncode == 127 and done.stderr


# --- CLI --------------------------------------------------------------------------------------------------


def test_cli_prints_json_and_returns_the_exit_code(monkeypatch, capsys):
    from uribo_mcp import update as update_module

    seen = {}

    def fake(**kwargs):
        seen.update(kwargs)
        return UpdateResult(status="refused", reason="no upstream", root=Path("/x"))

    monkeypatch.setattr(update_module, "run_update", fake)
    code = cli.main(["update", "--check"])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    # The CLI prints str(Path); that is "\\x" on Windows, so compare with the same conversion.
    assert payload["status"] == "refused" and payload["root"] == str(Path("/x"))
    assert seen["check"] is True


def test_cli_update_passes_config_to_doctor_and_locates_the_lock(monkeypatch, capsys, tmp_path):
    from uribo_mcp import update as update_module

    config = tmp_path / "c.toml"
    config.write_text(f'[paths]\ndata_dir = "{(tmp_path / "d").as_posix()}"\n', encoding="utf-8")
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs, lock=kwargs["lock_path"]())
        return UpdateResult(status="up_to_date")

    monkeypatch.setattr(update_module, "run_update", fake)
    assert cli.main(["--config", str(config), "--root", str(tmp_path), "update"]) == 0
    assert seen["doctor_args"] == ["--config", str(config), "--root", str(tmp_path)]
    assert seen["lock"] == tmp_path / "d" / "sync.lock"
    assert seen["check"] is False
    capsys.readouterr()


def test_cli_update_without_root_uses_the_found_install_for_the_lock_and_the_relative_config(
    monkeypatch, capsys, tmp_path
):
    """From outside the checkout, `update` locks the install's sync.lock, not <cwd>/data/sync.lock."""
    from uribo_mcp import update as update_module

    install = tmp_path / "install"
    install.mkdir()
    (install / "config.local.toml").write_text(
        f'[paths]\ndata_dir = "{(tmp_path / "install-data").as_posix()}"\n', encoding="utf-8"
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "my.toml").write_text(
        f'[paths]\ndata_dir = "{(tmp_path / "my-data").as_posix()}"\n', encoding="utf-8"
    )
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("URIBO_MCP_CONFIG", raising=False)
    monkeypatch.setattr(update_module, "find_install_root", lambda start: install)
    seen = {}

    def fake(**kwargs):
        seen.update(kwargs, lock=kwargs["lock_path"]())
        return UpdateResult(status="up_to_date")

    monkeypatch.setattr(update_module, "run_update", fake)

    assert cli.main(["update"]) == 0
    assert seen["lock"] == (tmp_path / "install-data" / "sync.lock").resolve()
    assert seen["doctor_args"] == []
    assert sorted(path.name for path in elsewhere.iterdir()) == ["my.toml"]  # no data/, exports/, credentials/

    assert cli.main(["--config", "my.toml", "update"]) == 0
    assert seen["lock"] == (tmp_path / "my-data" / "sync.lock").resolve()
    assert seen["doctor_args"] == ["--config", str((elsewhere / "my.toml").resolve())]
    assert sorted(path.name for path in elsewhere.iterdir()) == ["my.toml"]
    capsys.readouterr()
