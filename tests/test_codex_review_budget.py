"""Tests: codex-review enforces a two-tier rolling review budget circuit breaker.

Contract:
- Per-branch cap is 5 runs per rolling 12h window (warns at 4+); shared repository
  emergency cap is 25 runs per rolling 12h window across all branches and linked
  worktrees (`git-common-dir`, warns at 20+).
- Distinct named branches in the same repository have independent 5-run branch budgets
  (so parallel tasks in a monorepo do not block each other), while sharing the 25-run
  repo emergency cap. Detached worktrees share one `detached` branch counter so
  creating fresh detached worktrees cannot reset the 5-run limit.
- Stored in `$CODEX_REVIEW_BUDGET_LOG` (default `~/.local/state/codex-review/runs.jsonl`;
  empty env var falls back to the default; relative paths resolve against the shared repo base).
- Legacy ledger lines without `branch_key` still count against the repository cap.
- All review modes (`commit`, `unpushed`, `arch`, pinned or unpinned) consume budget right
  before Codex starts; `--print-model`, `--budget-status`, `--unpushed` with 0 commits,
  and failed MCP isolation do not consume a slot.
- Exhausting either cap exits with code 2 before creating a worktree, overwriting the
  output file, running MCP checks, or starting Codex, and writes no verdict record.
- `--grant-extra N --reason TEXT` (1 <= N <= 5, non-empty reason, standalone flag)
  appends a bounded rolling-window grant for the current branch and repository.
- Future-dated grants (> now + 60s), out-of-range grants, bool amounts, and malformed lines
  in the ledger are ignored; I/O errors reading/writing the ledger or resolving git scope
  fail closed with exit 2.
"""
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "codex-review"


def load():
    loader = importlib.machinery.SourceFileLoader("codex_review_budget_mod", str(SCRIPT))
    spec = importlib.util.spec_from_loader("codex_review_budget_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeCodex:
    calls = 0
    lines = ["No actionable defects were found.\n"]
    code = 0

    def __init__(self, cmd, **kw):
        FakeCodex.calls += 1
        self.stdout = iter(FakeCodex.lines)
        self.stderr = iter([])
        self.returncode = FakeCodex.code

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        pass


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    run = lambda *a: subprocess.run(["git", "-C", str(path), *a], check=True, capture_output=True, text=True)  # noqa: E731
    run("init", "-q")
    run("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
    return path, run


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path, run = _init_repo(tmp_path / "repo")
    monkeypatch.chdir(path)
    monkeypatch.setenv("CODEX_REVIEW_VERDICTS", str(tmp_path / "state" / "verdicts.jsonl"))
    monkeypatch.setenv("CODEX_REVIEW_BUDGET_LOG", str(tmp_path / "state" / "runs.jsonl"))
    return path, run


def run_cli(monkeypatch, tmp_path, argv, *, lines=None, code=0, prepare=None, output_file=None):
    m = load()
    monkeypatch.setattr(m, "OUTPUT_FILE", str(tmp_path / "codex-review.txt") if output_file is None else str(output_file))
    if prepare is not None:
        prepare(m)
    real_popen = subprocess.Popen
    FakeCodex.calls = 0
    FakeCodex.lines = ["No actionable defects were found.\n"] if lines is None else lines
    FakeCodex.code = code
    monkeypatch.setattr(
        m.subprocess, "Popen",
        lambda cmd, **kw: FakeCodex(cmd, **kw) if cmd and cmd[0] == "codex" else real_popen(cmd, **kw),
    )
    monkeypatch.setattr(sys, "argv", ["codex-review", *argv])
    prev_cwd = Path.cwd()
    exit_code = 0
    try:
        m.main()
    except SystemExit as exc:
        exit_code = 0 if exc.code is None else exc.code
    finally:
        if prev_cwd.exists():
            import os
            os.chdir(prev_cwd)
    return exit_code, FakeCodex.calls


def test_blocks_sixth_branch_run_and_warns_starting_at_fourth(repo, monkeypatch, tmp_path, capsys):
    for expected in range(1, 6):
        code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"])
        io = capsys.readouterr()
        assert (code, calls) == (0, 1)
        assert f"Review budget: branch {expected}/5, repo {expected}/25 in the last 12h" in io.out
        if expected >= 4:
            assert "WARNING: High review count" in io.err
        else:
            assert "WARNING: High review count" not in io.err

    # Pre-seed previous output file to prove refused run does not wipe it.
    out_file = tmp_path / "codex-review.txt"
    out_file.write_text("previous verdict\n")

    code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"])
    io = capsys.readouterr()
    assert code == 2
    assert calls == 0
    assert "Review budget exhausted for branch" in io.err
    assert "branch 5/5, repo 5/25 runs in the last 12h" in io.err
    assert "Next slot opens at" in io.err
    assert out_file.read_text() == "previous verdict\n"
    verdicts = (tmp_path / "state" / "verdicts.jsonl").read_text().splitlines()
    assert len(verdicts) == 5, "refused run writes no verdict record"


def test_distinct_named_branches_do_not_block_each_other_but_hit_repo_emergency_cap(repo, monkeypatch, tmp_path, capsys):
    path, run = repo
    # 5 separate named branches x 5 runs each = 25 runs total (repo cap reached).
    for idx in range(5):
        wt = tmp_path / f"wt-task-{idx}"
        run("worktree", "add", "-q", "-b", f"task-{idx}", str(wt), "HEAD")
        monkeypatch.chdir(wt)
        for step in range(1, 6):
            code, calls = run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"])
            io = capsys.readouterr()
            assert (code, calls) == (0, 1)
            repo_total = idx * 5 + step
            if repo_total >= 20 or step >= 4:
                assert "WARNING: High review count" in io.err
        # 6th run on the same branch is blocked by branch cap.
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (2, 0)
        capsys.readouterr()

    # A brand-new 6th branch has 0/5 branch runs, but is blocked by the 25/25 repo cap.
    wt6 = tmp_path / "wt-task-5"
    run("worktree", "add", "-q", "-b", "task-5", str(wt6), "HEAD")
    monkeypatch.chdir(wt6)
    code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"])
    io = capsys.readouterr()
    assert (code, calls) == (2, 0)
    assert "Repository review budget exhausted" in io.err
    assert "repo 25/25" in io.err

    # An unrelated repository still has its own fresh budget.
    other, _ = _init_repo(tmp_path / "other_repo")
    monkeypatch.chdir(other)
    assert run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"]) == (0, 1)


def test_detached_worktrees_share_one_detached_branch_counter(repo, monkeypatch, tmp_path, capsys):
    _, run = repo
    wt1 = tmp_path / "wt1"
    wt2 = tmp_path / "wt2"
    wt3 = tmp_path / "wt3"
    run("worktree", "add", "-q", "--detach", str(wt1), "HEAD")
    run("worktree", "add", "-q", "--detach", str(wt2), "HEAD")
    run("worktree", "add", "-q", "--detach", str(wt3), "HEAD")

    monkeypatch.chdir(wt1)
    for _ in range(3):
        assert run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"]) == (0, 1)

    monkeypatch.chdir(wt2)
    for _ in range(2):
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)

    # A third fresh detached worktree cannot reset the detached 5-run cap.
    monkeypatch.chdir(wt3)
    code, calls = run_cli(monkeypatch, tmp_path, ["--arch"])
    assert (code, calls) == (2, 0)
    assert "branch 'detached'" in capsys.readouterr().err


def test_arch_and_unpinned_runs_also_consume_budget(repo, monkeypatch, tmp_path):
    assert run_cli(monkeypatch, tmp_path, ["--arch"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--arch", "--pin", "HEAD"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--arch"]) == (2, 0)


def test_failed_mcp_guard_and_zero_unpushed_do_not_consume_budget(repo, mcp_list, monkeypatch, tmp_path):
    # Failed MCP isolation does not spend a slot.
    mcp_list.pinned.add("plugins")
    code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"])
    assert (code, calls) == (1, 0)
    mcp_list.pinned.clear()

    # --unpushed with 0 commits ahead does not spend a slot.
    code, calls = run_cli(
        monkeypatch, tmp_path, ["--pin", "HEAD", "--unpushed"],
        prepare=lambda m: monkeypatch.setattr(m, "git_unpushed_base", lambda: "HEAD"),
    )
    assert (code, calls) == (0, 0)

    budget_file = tmp_path / "state" / "runs.jsonl"
    assert not budget_file.exists() or budget_file.read_text().strip() == ""


def test_budget_exhausted_fails_before_mcp_listing_or_worktree_creation(repo, mcp_list, monkeypatch, tmp_path):
    for _ in range(5):
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)
    mcp_list.calls.clear()
    mcp_list.feature_calls.clear()
    code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"])
    assert (code, calls) == (2, 0)
    assert mcp_list.calls == [] and mcp_list.feature_calls == []


def test_grant_extra_unlocks_current_branch_without_inflating_sibling_branch(repo, monkeypatch, tmp_path, capsys):
    path, run = repo
    for _ in range(5):
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (2, 0)

    # Reject missing reason, out-of-range amount, and combining with review flags.
    for bad in (
        ["--grant-extra", "3"],
        ["--grant-extra", "3", "--reason", "   "],
        ["--grant-extra", "0", "--reason", "owner ok"],
        ["--grant-extra", "6", "--reason", "owner ok"],
        ["--grant-extra", "2", "--reason", "owner ok", "--pin", "HEAD"],
        ["--reason", "stray reason", "--pin", "HEAD"],
    ):
        code, calls = run_cli(monkeypatch, tmp_path, bad)
        assert code == 2 and calls == 0

    # Valid grant of +2 unlocks exactly 2 more runs on current branch.
    capsys.readouterr()
    code, calls = run_cli(monkeypatch, tmp_path, ["--grant-extra", "2", "--reason", "owner approved fix"])
    io = capsys.readouterr()
    assert (code, calls) == (0, 0)
    assert "Granted +2 review rounds" in io.out
    assert "branch 5/7, repo 5/27" in io.out

    assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)
    assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (2, 0)

    # Sibling branch still keeps its standard 5-run branch cap (does not inherit the grant).
    wt_other = tmp_path / "wt-other"
    run("worktree", "add", "-q", "-b", "other-task", str(wt_other), "HEAD")
    monkeypatch.chdir(wt_other)
    capsys.readouterr()
    assert run_cli(monkeypatch, tmp_path, ["--budget-status"]) == (0, 0)
    assert "branch 0/5, repo 7/27" in capsys.readouterr().out


def test_budget_status_reports_without_creating_ledger_or_consuming_slot(repo, monkeypatch, tmp_path, capsys):
    budget_file = tmp_path / "state" / "runs.jsonl"
    code, calls = run_cli(monkeypatch, tmp_path, ["--budget-status"])
    io = capsys.readouterr()
    assert (code, calls) == (0, 0)
    assert "branch 0/5, repo 0/25 runs in the last 12h" in io.out
    assert not budget_file.exists()

    for _ in range(5):
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)
    capsys.readouterr()
    code, calls = run_cli(monkeypatch, tmp_path, ["--budget-status"])
    io = capsys.readouterr()
    assert (code, calls) == (0, 0)
    assert "branch 5/5, repo 5/25 runs in the last 12h (exhausted; next slot opens at" in io.out


def test_rolling_window_expires_old_runs_handles_legacy_entries_and_ignores_tampered_grants():
    m = load()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
    old_ts = (now - timedelta(hours=13)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_ts = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    future_ts = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = "/repo/.git"
    bkey = "branch:feat"

    lines = [
        "not json at all",
        json.dumps({"type": "run", "repo_key": key, "branch_key": bkey, "at": old_ts}),
        json.dumps({"type": "run", "repo_key": key, "branch_key": bkey, "at": recent_ts}),
        # Legacy entry without branch_key counts toward repo, not toward branch:feat.
        json.dumps({"type": "run", "repo_key": key, "at": recent_ts}),
        json.dumps({"type": "run", "repo_key": "/other/.git", "branch_key": bkey, "at": recent_ts}),
        # Invalid grants: future-dated, out-of-range, bool, expired.
        json.dumps({"type": "grant", "repo_key": key, "branch_key": bkey, "extra": 5, "at": future_ts}),
        json.dumps({"type": "grant", "repo_key": key, "branch_key": bkey, "extra": 999, "at": recent_ts}),
        json.dumps({"type": "grant", "repo_key": key, "branch_key": bkey, "extra": True, "at": recent_ts}),
        json.dumps({"type": "grant", "repo_key": key, "branch_key": bkey, "extra": -3, "at": recent_ts}),
        json.dumps({"type": "grant", "repo_key": key, "branch_key": bkey, "extra": 3, "at": old_ts}),
        # One valid grant of +2 on branch:feat.
        json.dumps({"type": "grant", "repo_key": key, "branch_key": bkey, "extra": 2, "at": recent_ts}),
    ]
    summary = m._summarize_budget(lines, key, now, branch_key=bkey)
    assert summary["branch"] == (1, 7, None)
    assert summary["repo"] == (2, 27, None)


def test_next_open_accounts_for_expiring_grants_before_runs():
    """Grant +1 at 00:00 and 6 runs at 01:00..06:00: at 13:00 both the grant and 1st run expired (5/5), so open is 14:00."""
    m = load()
    day = datetime(2026, 12, 21, 0, 0, 0, tzinfo=timezone.utc)
    key = "/repo/.git"
    bkey = "branch:main"
    lines = [
        json.dumps({"type": "grant", "repo_key": key, "branch_key": bkey, "extra": 1, "at": day.strftime("%Y-%m-%dT%H:%M:%SZ")}),
        *[
            json.dumps({"type": "run", "repo_key": key, "branch_key": bkey,
                        "at": (day + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")})
            for h in range(1, 7)
        ],
    ]
    now = day + timedelta(hours=7)
    used, limit, next_open = m._summarize_budget(lines, key, now, branch_key=bkey)["branch"]
    assert (used, limit) == (6, 6)
    expected_open = day + timedelta(hours=14)
    assert next_open == expected_open

    u_before, l_before, _ = m._summarize_budget(lines, key, expected_open - timedelta(seconds=1), branch_key=bkey)["branch"]
    assert u_before >= l_before
    u_at, l_at, no_at = m._summarize_budget(lines, key, expected_open, branch_key=bkey)["branch"]
    assert u_at < l_at and no_at is None


def test_empty_unpushed_succeeds_and_clears_stale_output_when_budget_is_exhausted(repo, monkeypatch, tmp_path, capsys):
    for _ in range(5):
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)

    out_file = tmp_path / "codex-review.txt"
    for argv in (["--unpushed"], ["--pin", "HEAD", "--unpushed"]):
        out_file.write_text("stale verdict\n")
        capsys.readouterr()
        code, calls = run_cli(
            monkeypatch, tmp_path, argv,
            prepare=lambda m: monkeypatch.setattr(m, "git_unpushed_base", lambda: "HEAD"),
        )
        io = capsys.readouterr()
        assert (code, calls) == (0, 0)
        assert "No unpushed commits vs" in io.out
        assert not out_file.exists(), "confirmed empty --unpushed clears stale output file"


def test_relative_and_empty_budget_log_env_resolution(repo, monkeypatch, tmp_path):
    path, run = repo
    m = load()
    monkeypatch.setenv("CODEX_REVIEW_BUDGET_LOG", "")
    assert m.budget_log_path(path) == Path(m.DEFAULT_BUDGET_LOG).expanduser()

    wt = tmp_path / "wt-rel"
    run("worktree", "add", "-q", "--detach", str(wt), "HEAD")
    monkeypatch.setenv("CODEX_REVIEW_BUDGET_LOG", "rel-budget/runs.jsonl")
    monkeypatch.chdir(wt)
    for _ in range(5):
        assert run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"]) == (0, 1)
    assert (path / "rel-budget" / "runs.jsonl").exists()
    assert not (wt / "rel-budget" / "runs.jsonl").exists()

    # Another detached worktree with the same relative CODEX_REVIEW_BUDGET_LOG hits the same shared ledger.
    wt2 = tmp_path / "wt-rel-2"
    run("worktree", "add", "-q", "--detach", str(wt2), "HEAD")
    monkeypatch.chdir(wt2)
    assert run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"]) == (2, 0)


def test_unreadable_or_unwritable_budget_log_fails_closed(repo, monkeypatch, tmp_path, capsys):
    as_dir = tmp_path / "not_a_file"
    as_dir.mkdir()
    monkeypatch.setenv("CODEX_REVIEW_BUDGET_LOG", str(as_dir))
    code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"])
    assert (code, calls) == (2, 0)
    assert "Cannot read review budget log" in capsys.readouterr().err


def test_concurrent_reservation_race_blocks_before_codex(repo, monkeypatch, tmp_path, capsys):
    path, _ = repo
    for _ in range(4):
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)

    out_file = tmp_path / "codex-review.txt"
    out_file.write_text("previous verdict\n")
    budget_file = tmp_path / "state" / "runs.jsonl"

    def fill_during_mcp(m):
        orig_mcp = m.mcp_off_args

        def racing_mcp(*a, **kw):
            key, label, bkey, blabel = m.budget_scope_key(path)
            m.reserve_review_budget(budget_file, key, label, bkey, blabel, "commit")
            return orig_mcp(*a, **kw)

        monkeypatch.setattr(m, "mcp_off_args", racing_mcp)

    code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD"], prepare=fill_during_mcp)
    assert (code, calls) == (2, 0)
    assert "Review budget exhausted" in capsys.readouterr().err
    assert out_file.read_text() == "previous verdict\n", "racing refusal preserves prior review output"


def test_subdirectory_shares_branch_and_repo_budget_and_unterminated_line_stays_isolated(repo, monkeypatch, tmp_path):
    path, _ = repo
    sub = path / "nested" / "pkg"
    sub.mkdir(parents=True)
    budget_file = tmp_path / "state" / "runs.jsonl"
    budget_file.parent.mkdir(parents=True, exist_ok=True)
    budget_file.write_text('{"corrupt_partial": true')  # no trailing newline

    monkeypatch.chdir(sub)
    assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)

    m = load()
    key_root, _, bkey_root, _ = m.budget_scope_key(path)
    key_sub, _, bkey_sub, _ = m.budget_scope_key(sub)
    assert key_root == key_sub and bkey_root == bkey_sub
    summary = m.read_review_budget(budget_file, key_root, bkey_root)
    assert summary["branch"][:2] == (1, 5) and summary["repo"][:2] == (1, 25)


def test_git_scope_lookup_failure_fails_closed_while_non_git_dir_falls_back(repo, monkeypatch, tmp_path, capsys):
    import errno
    for _ in range(5):
        assert run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"]) == (0, 1)

    # Transient OSError during git-common-dir or symbolic-ref lookup must NOT bypass the budget.
    for fail_subcmd in ("--git-common-dir", "symbolic-ref"):
        with monkeypatch.context() as scoped:
            def fail_scope(m, needle=fail_subcmd):
                real_run = m.subprocess.run

                def flaky_run(cmd, *a, **kw):
                    if isinstance(cmd, (list, tuple)) and needle in cmd:
                        raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
                    return real_run(cmd, *a, **kw)

                scoped.setattr(m.subprocess, "run", flaky_run)

            code, calls = run_cli(scoped, tmp_path, ["--commit", "HEAD"], prepare=fail_scope)
            assert (code, calls) == (2, 0)
            assert "Cannot determine" in capsys.readouterr().err

    plain = tmp_path / "plain_dir"
    plain.mkdir()
    m = load()
    key, label, bkey, blabel = m.budget_scope_key(plain)
    assert (key, label, bkey, blabel) == (str(plain.resolve()), str(plain.resolve()), "default", "default")


def test_pinned_unpushed_propagates_git_rev_list_error(repo, monkeypatch, tmp_path, capsys):
    def fail_rev_list(m):
        real_check = m.subprocess.check_output

        def broken_check(cmd, *a, **kw):
            if isinstance(cmd, (list, tuple)) and cmd[:3] == ["git", "rev-list", "--count"]:
                raise subprocess.CalledProcessError(128, cmd, "fatal: bad object")
            return real_check(cmd, *a, **kw)

        monkeypatch.setattr(m, "git_unpushed_base", lambda: "HEAD")
        monkeypatch.setattr(m.subprocess, "check_output", broken_check)

    code, calls = run_cli(monkeypatch, tmp_path, ["--pin", "HEAD", "--unpushed"], prepare=fail_rev_list)
    assert (code, calls) == (1, 0)
    assert "No unpushed commits" not in capsys.readouterr().out


def test_pre_launch_output_or_popen_failure_refunds_budget_slot(repo, monkeypatch, tmp_path):
    path, _ = repo
    budget_file = tmp_path / "state" / "runs.jsonl"

    bad_out = tmp_path / "out_dir"
    bad_out.mkdir()
    for _ in range(6):
        code, calls = run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"], output_file=bad_out)
        assert (code, calls) == (1, 0)

    m = load()
    monkeypatch.setattr(m, "OUTPUT_FILE", str(tmp_path / "codex-review.txt"))
    real_popen = subprocess.Popen
    monkeypatch.setattr(
        m.subprocess, "Popen",
        lambda cmd, **kw: (_ for _ in ()).throw(OSError("codex not found"))
        if cmd and cmd[0] == "codex" else real_popen(cmd, **kw),
    )
    monkeypatch.setattr(sys, "argv", ["codex-review", "--commit", "HEAD"])
    with pytest.raises(SystemExit) as exc:
        m.main()
    assert exc.value.code == 1

    key, _, bkey, _ = m.budget_scope_key(path)
    summary = m.read_review_budget(budget_file, key, bkey)
    assert summary["branch"][:2] == (0, 5) and summary["repo"][:2] == (0, 25)


def test_future_dated_runs_overflow_utc_and_malformed_releases_are_ignored():
    m = load()
    now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
    key = "/repo/.git"
    bkey = "branch:main"
    valid_ts = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    lines = [
        json.dumps({"type": "run", "id": "r1", "repo_key": key, "branch_key": bkey, "at": (now + timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")}),
        json.dumps({"type": "run", "id": "r2", "repo_key": key, "branch_key": bkey, "at": "9999-12-31T23:59:59Z"}),
        json.dumps({"type": "run", "id": "r3", "repo_key": key, "branch_key": bkey, "at": "9999-12-31T23:59:59-01:00"}),
        json.dumps({"type": "run", "id": "r4", "repo_key": key, "branch_key": bkey, "at": valid_ts}),
        json.dumps({"type": "release", "repo_key": key, "run_id": "r4", "at": "bad date"}),
        json.dumps({"type": "release", "repo_key": key, "run_id": "r4", "at": (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")}),
    ]
    summary = m._summarize_budget(lines, key, now, branch_key=bkey)
    assert summary["branch"] == (1, 5, None) and summary["repo"] == (1, 25, None)


def test_stdout_broken_pipe_after_reservation_refunds_slot(repo, monkeypatch, tmp_path):
    path, _ = repo
    budget_file = tmp_path / "state" / "runs.jsonl"

    def break_budget_print(m):
        real_print = print

        def flaky_print(*args, **kwargs):
            if args and isinstance(args[0], str) and args[0].startswith("Review budget:"):
                raise BrokenPipeError("stdout closed")
            return real_print(*args, **kwargs)

        monkeypatch.setattr("builtins.print", flaky_print)

    code, calls = run_cli(monkeypatch, tmp_path, ["--commit", "HEAD"], prepare=break_budget_print)
    assert (code, calls) == (1, 0)
    m = load()
    key, _, bkey, _ = m.budget_scope_key(path)
    summary = m.read_review_budget(budget_file, key, bkey)
    assert summary["branch"][:2] == (0, 5) and summary["repo"][:2] == (0, 25)
