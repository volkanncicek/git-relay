"""Tests for git_relay.

These run against real git repositories in a tmp_path rather than against mocks. The behaviour under test is git's, not ours -- `receive.denyCurrentBranch=updateInstead` engaging (or not) is the whole safety model, and a mock would only assert that we believe what the docs say. Every guard here exists because the failure it prevents was reproduced first.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

import git_relay

# Captured before the autouse fixture below stubs it out, so the check can still be tested on its own.
_REAL_UPDATE_INSTEAD_CHECK = git_relay._check_update_instead


# --------------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------------


def run(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        encoding="utf-8",
        check=False,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "PATH": __import__("os").environ["PATH"],
            "HOME": str(repo),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
        },
    )
    assert proc.returncode == 0, f"git {' '.join(args)}\n{proc.stderr}"
    return proc.stdout.strip()


def commit(repo: Path, name: str, text: str = "x") -> None:
    (repo / name).write_text(text, encoding="utf-8")
    run(repo, "add", name)
    run(repo, "commit", "-m", f"add {name}")


@pytest.fixture
def world(tmp_path: Path):
    """origin (bare) <- workstation clone, plus a `host` clone standing in for the isolated machine. Local paths stand in for SSH URLs: git treats them identically for push/fetch/ls-remote, and the SSH layer is not what these tests are about."""
    origin, seed = tmp_path / "origin", tmp_path / "seed"
    run(tmp_path, "init", "--bare", "-b", "master", str(origin))
    seed.mkdir()
    run(seed, "init", "-b", "master")
    commit(seed, "a.txt")
    run(seed, "remote", "add", "origin", str(origin))
    run(seed, "push", "origin", "master")

    host, ws = tmp_path / "host", tmp_path / "ws"
    run(tmp_path, "clone", str(origin), str(host))
    run(tmp_path, "clone", str(origin), str(ws))
    run(host, "config", "receive.denyCurrentBranch", "updateInstead")

    # Identity has to live in each repo's own config, not just in this file's `run` helper. The code under test shells out to git with the ambient environment, and a developer whose real identity comes from an includeIf on a path pattern has none at all under a tmp directory -- which surfaced as `git rebase` failing with "Committer identity unknown" on Windows while passing on Linux.
    for repo in (host, ws):
        run(repo, "config", "user.name", "t")
        run(repo, "config", "user.email", "t@t")

    key = tmp_path / "fake_key"
    key.write_text("not a real key", encoding="utf-8")
    target = git_relay.Target(
        name="t",
        remote_host="ignored",
        remote_user="ignored",
        remote_path=str(host),
        remote_ssh_key=key,
        local_path=ws,
        git_ssh_key=key,
        branch="master",
    )
    # remote_url would normally be user@host:path; point it straight at the directory.
    object.__setattr__(target, "remote_path", str(host))
    return type(
        "World", (), {"origin": origin, "host": host, "ws": ws, "target": target}
    )


# Kept from before `_local_url` replaces it, for the test that asserts the printed address.
_REAL_REMOTE_URL = git_relay.Target.remote_url


@pytest.fixture(autouse=True)
def _local_url(monkeypatch):
    """Point the tool at local directories instead of scp-style URLs.

    git treats a path and an SSH URL identically for push/fetch/ls-remote, so the guards can be exercised for real without a host. The one thing that genuinely needs SSH is the receive.denyCurrentBranch lookup; it is stubbed here and tested on its own below.
    """
    monkeypatch.setattr(
        git_relay.Target,
        "remote_url",
        property(lambda self: self.remote_path),
    )
    monkeypatch.setattr(git_relay, "_check_update_instead", lambda _t: None)


# --------------------------------------------------------------------------------
# preflight_remote -- the two silent-drift cases
# --------------------------------------------------------------------------------


def test_remote_on_matching_branch_passes(world):
    git_relay.preflight_remote(world.target, "master")


def test_remote_detached_head_is_refused(world):
    """A push to a detached-HEAD host moves the ref and leaves the working tree behind, silently. Reproduced before this guard existed."""
    run(world.host, "checkout", "--detach", "HEAD")
    with pytest.raises(git_relay.Abort, match="detached HEAD"):
        git_relay.preflight_remote(world.target, "master")


def test_remote_on_other_branch_is_refused(world):
    """Same silent drift when the host is on a different branch: updateInstead only engages for the checked-out branch."""
    run(world.host, "checkout", "-b", "main")
    with pytest.raises(git_relay.Abort, match="has 'main' checked out"):
        git_relay.preflight_remote(world.target, "master")


def test_guard_actually_prevents_the_drift(world):
    """The guard is only worth having if the unguarded push really does drift. Assert the failure mode itself, so a future git that fixed this makes this test fail loudly rather than leaving a guard nobody can justify."""
    run(world.host, "checkout", "--detach", "HEAD")
    commit(world.ws, "n.txt")
    before = run(world.host, "rev-parse", "master")
    run(world.ws, "push", str(world.host), "master")
    assert run(world.host, "rev-parse", "master") != before, "ref did not move"
    assert not (world.host / "n.txt").exists(), (
        "worktree updated; guard may be obsolete"
    )


@pytest.mark.parametrize(
    "value, should_raise",
    [("updateInstead", False), ("", True), ("refuse", True), ("warn", True)],
)
def test_update_instead_must_be_set_on_the_host(
    world, monkeypatch, value, should_raise
):
    """`git push --dry-run` reports success even when the host would refuse the real push, so the setting is read directly rather than inferred from a dry run."""
    monkeypatch.setattr(
        git_relay.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=value, stderr=""),
    )
    if should_raise:
        with pytest.raises(git_relay.Abort, match="denyCurrentBranch"):
            _REAL_UPDATE_INSTEAD_CHECK(world.target)
    else:
        _REAL_UPDATE_INSTEAD_CHECK(world.target)


def test_an_unreachable_host_is_not_reported_as_a_missing_setting(world, monkeypatch):
    """ssh exits 255 with nothing on stdout, which read as an unset key: a dropped VPN told the user to reconfigure a host that was set up correctly."""
    monkeypatch.setattr(
        git_relay.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 255, "", "Connection timed out"),
    )
    with pytest.raises(git_relay.Abort, match="Connection timed out") as exc:
        _REAL_UPDATE_INSTEAD_CHECK(world.target)
    assert "config receive.denyCurrentBranch" not in str(exc.value)


def test_dry_run_would_have_missed_a_refusing_host(world):
    """The reason the check above exists, asserted against real git: a host left at the default accepts --dry-run and refuses the real push."""
    run(world.host, "config", "--unset", "receive.denyCurrentBranch")
    commit(world.ws, "n.txt")
    run(world.ws, "push", "--dry-run", str(world.host), "master")  # no raise
    proc = subprocess.run(
        ["git", "-C", str(world.ws), "push", str(world.host), "master"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0
    assert "denyCurrentBranch" in proc.stderr


# --------------------------------------------------------------------------------
# preflight_local
# --------------------------------------------------------------------------------


def test_dirty_local_clone_is_refused(world):
    (world.ws / "a.txt").write_text("modified", encoding="utf-8")
    with pytest.raises(git_relay.Abort, match="uncommitted tracked changes"):
        git_relay.preflight_local(world.target)


def test_untracked_local_file_does_not_block(world):
    """Untracked files are noise, not a reason to stop -- and unlike the rsync design they are never deleted, so blocking would buy nothing."""
    (world.ws / "scratch.txt").write_text("wip", encoding="utf-8")
    assert git_relay.preflight_local(world.target) == "master"


def test_untracked_survives_a_full_sync(world):
    """The one guarantee that replaces rsync's silent delete."""
    (world.ws / "wip.txt").write_text("my notes", encoding="utf-8")
    commit(world.ws, "b.txt")
    git_relay.sync(world.target, dry_run=False)
    assert (world.ws / "wip.txt").read_text(encoding="utf-8") == "my notes"


def test_a_conflicting_sync_leaves_the_rebase_in_progress(world):
    """What actually happens when both sides edited the same lines.

    Measured before the guard below was written: `git rebase FETCH_HEAD` exits 1, the tool aborts, and the clone is left in `.git/rebase-merge` with a conflicted index. Nothing is lost -- but the run does not clean up after itself, because unpicking a conflict is the user's call and `--abort` would throw away the host's commits the fetch just brought in.
    """
    (world.host / "a.txt").write_text("host edit", encoding="utf-8")
    run(world.host, "commit", "-am", "host change")
    (world.ws / "a.txt").write_text("ws edit", encoding="utf-8")
    run(world.ws, "commit", "-am", "ws change")

    # Not matched on git's conflict wording: that text is translated, and the code under test inherits the ambient locale. The state on disk says the same thing in any language.
    with pytest.raises(git_relay.Abort):
        git_relay.sync(world.target, dry_run=False)

    assert (world.ws / ".git" / "rebase-merge").is_dir(), "expected a paused rebase"
    # The two signals preflight_local reads are both misleading in this state: the conflicted file shows up as a tracked modification, and HEAD is detached onto the commit being replayed. Assert them, so the guard below cannot be mistaken for defensiveness against a state that does not occur.
    assert run(world.ws, "status", "--porcelain", "--untracked-files=no") == "UU a.txt"
    assert run(world.ws, "branch", "--show-current") == ""


def test_a_paused_rebase_is_named_rather_than_called_dirty(world):
    """The reason the guard exists.

    Without it the re-run says "commit or discard them first", which is the wrong instruction mid-rebase: committing a file that still holds conflict markers is exactly what a user following that message does. Name the state and the two commands that end it instead.
    """
    run(world.ws, "checkout", "-b", "side")
    (world.ws / "a.txt").write_text("side edit", encoding="utf-8")
    run(world.ws, "commit", "-am", "side change")
    run(world.ws, "checkout", "master")
    (world.ws / "a.txt").write_text("master edit", encoding="utf-8")
    run(world.ws, "commit", "-am", "master change")
    proc = subprocess.run(
        ["git", "-C", str(world.ws), "rebase", "side"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode != 0, "expected a conflict to set up the state under test"

    with pytest.raises(git_relay.Abort, match="rebase is in progress"):
        git_relay.preflight_local(world.target)


def test_detached_local_clone_is_refused(world):
    run(world.ws, "checkout", "--detach", "HEAD")
    with pytest.raises(git_relay.Abort, match="detached HEAD"):
        git_relay.preflight_local(world.target)


def test_missing_remote_tracking_ref_is_named(world, tmp_path):
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    run(fresh, "init", "-b", "master")
    commit(fresh, "z.txt")
    object.__setattr__(world.target, "local_path", fresh)
    with pytest.raises(git_relay.Abort, match="origin/master does not exist"):
        git_relay.preflight_local(world.target)


def test_origin_head_outranks_the_main_master_guess(world):
    """A target without [sync] branch syncs whatever origin calls default. A local `main` must not win over it, or the relay pushes a branch origin never chose."""
    run(world.ws, "branch", "main")
    assert git_relay.detect_branch(world.ws) == "master"


def test_an_undetectable_branch_points_at_the_config_key(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    run(repo, "init", "-b", "trunk")
    commit(repo, "z.txt")
    with pytest.raises(git_relay.Abort, match=r"set \[sync\] branch"):
        git_relay.detect_branch(repo)


# --------------------------------------------------------------------------------
# sync
# --------------------------------------------------------------------------------


def test_host_commit_reaches_origin(world):
    """The relay's entire reason to exist: the host cannot push to origin itself."""
    commit(world.host, "from_host.txt")
    git_relay.sync(world.target, dry_run=False)
    assert "from_host.txt" in run(world.origin, "ls-tree", "--name-only", "master")


def test_workstation_commit_reaches_the_host_worktree(world):
    commit(world.ws, "from_ws.txt")
    git_relay.sync(world.target, dry_run=False)
    assert (world.host / "from_ws.txt").exists(), (
        "updateInstead did not update the worktree"
    )


def test_divergent_sides_both_survive(world):
    commit(world.host, "h.txt")
    commit(world.ws, "w.txt")
    git_relay.sync(world.target, dry_run=False)
    tree = run(world.origin, "ls-tree", "--name-only", "master")
    assert "h.txt" in tree and "w.txt" in tree


def _commit_on_origin(world, tmp_path, name: str, text: str = "x") -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", str(world.origin), str(other)], check=True)
    (other / name).write_text(text, encoding="utf-8")
    run(other, "add", name)
    # A subject of its own: every commit here has one author and, on a fast machine, one timestamp, so with the host's subject too it would pass for the host's commit.
    run(other, "commit", "-m", f"origin adds {name}")
    run(other, "push", "-q", "origin", "HEAD:master")


def _tips(world) -> set[str]:
    return {run(r, "rev-parse", "master") for r in (world.ws, world.host, world.origin)}


def test_host_and_origin_both_ahead_converge(world, tmp_path):
    """Rebasing the host's commit onto origin gives it a new hash, so the host's own branch no longer fast-forwards. A plain push was refused after origin had already been updated, and every later run was refused the same way."""
    commit(world.host, "h.txt")
    _commit_on_origin(world, tmp_path, "o.txt")
    git_relay.sync(world.target, dry_run=False)
    assert len(_tips(world)) == 1
    assert (world.host / "h.txt").exists() and (world.host / "o.txt").exists()
    assert run(world.host, "status", "--porcelain") == ""


def test_merge_commits_survive_the_rebase(world, tmp_path):
    """A plain rebase replays only the ordinary commits, so a merge made on either side reached origin as a straight line whenever the other side had moved."""
    for repo, side in ((world.host, "h"), (world.ws, "w")):
        run(repo, "checkout", "-q", "-b", f"feature-{side}")
        commit(repo, f"{side}.txt")
        run(repo, "checkout", "-q", "master")
        run(repo, "merge", "-q", "--no-ff", "-m", f"merge {side}", f"feature-{side}")
    _commit_on_origin(world, tmp_path, "o.txt")
    git_relay.sync(world.target, dry_run=False)
    merges = run(world.origin, "log", "--merges", "--format=%s", "master").splitlines()
    assert sorted(merges) == ["merge h", "merge w"]
    assert len(_tips(world)) == 1
    assert {"h.txt", "w.txt", "o.txt"} <= {p.name for p in world.host.iterdir()}


def test_a_host_commit_made_during_the_run_is_not_overwritten(
    world, tmp_path, monkeypatch
):
    """The push to the host may rewrite only the tip this run fetched. A commit that lands there in between has to refuse the push, or it is gone."""
    commit(world.host, "h.txt")
    _commit_on_origin(world, tmp_path, "o.txt")
    real_git = git_relay.git

    def git(repo, *args, **kwargs):
        if args[:1] == ("push",) and world.target.remote_url in args:
            commit(world.host, "late.txt")
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(git_relay, "git", git)
    with pytest.raises(git_relay.Abort):
        git_relay.sync(world.target, dry_run=False)
    assert (world.host / "late.txt").exists()
    assert "add late.txt" in run(world.host, "log", "--format=%s", "master")


@pytest.fixture
def resolved(world, tmp_path):
    """The host and origin changed the same file, the run stopped on it, and the user resolved it and finished the rebase."""
    commit(world.host, "same.txt", "host")
    _commit_on_origin(world, tmp_path, "same.txt", "origin")
    with pytest.raises(git_relay.Abort):
        git_relay.sync(world.target, dry_run=False)
    (world.ws / "same.txt").write_text("resolved", encoding="utf-8")
    run(world.ws, "add", "same.txt")
    run(world.ws, "-c", "core.editor=true", "rebase", "--continue")
    return world


def test_a_resolved_conflict_is_not_asked_again(resolved):
    """The host still holds its commit from before the resolution, so the next run rebased onto it and stopped on the conflict the user had just resolved."""
    git_relay.sync(resolved.target, dry_run=False)
    assert len(_tips(resolved)) == 1
    assert (resolved.host / "same.txt").read_text(encoding="utf-8") == "resolved"


def test_a_host_commit_amended_after_the_resolution_is_not_overwritten(resolved):
    """An amend keeps the author, date and subject, so those alone would pass the new commit off as the one already resolved and the push would destroy it."""
    (resolved.host / "same.txt").write_text("amended", encoding="utf-8")
    run(resolved.host, "commit", "-a", "--amend", "--no-edit")
    with pytest.raises(git_relay.Abort):
        git_relay.sync(resolved.target, dry_run=False)
    assert run(resolved.host, "show", "master:same.txt") == "amended"


def test_a_host_commit_dropped_from_the_workstation_is_not_overwritten(resolved):
    """The run remembers which host tip it took in, but a reset on the workstation can throw that commit away again. The memory alone would then let the push delete the only copy left."""
    run(resolved.ws, "reset", "--hard", "origin/master")
    with pytest.raises(git_relay.Abort):
        git_relay.sync(resolved.target, dry_run=False)
    assert run(resolved.host, "show", "master:same.txt") == "host"


def test_host_tracking_ref_follows_origin(world):
    """The host never fetches from origin, so without this its `git status` reports itself ever further ahead of an origin/master frozen at the day it was cloned."""
    commit(world.host, "h.txt")
    commit(world.ws, "w.txt")
    git_relay.sync(world.target, dry_run=False)
    assert run(world.host, "rev-parse", "origin/master") == run(
        world.origin, "rev-parse", "master"
    )
    assert "ahead" not in run(world.host, "status", "-sb")


def test_a_host_left_behind_by_an_interrupted_run_catches_up(world):
    """A run that dies between the push to origin and the push to the host leaves nothing outgoing for the next one. The host push looks skippable in that state, and skipping it strands the host on old code with every later run agreeing that there is nothing to do."""
    commit(world.ws, "w.txt")
    run(world.ws, "push", "origin", "master")
    assert not (world.host / "w.txt").exists()
    git_relay.sync(world.target, dry_run=False)
    assert (world.host / "w.txt").exists()


def test_a_non_ascii_commit_message_is_relayed(world):
    """git writes commit messages as UTF-8, but `text=True` decodes with the locale's code page. On a cp1252 Windows box the 0x8D byte inside this emoji has no mapping, so the subprocess call raised UnicodeDecodeError and the run died with a traceback instead of an Abort."""
    (world.host / "h.txt").write_text("x", encoding="utf-8")
    run(world.host, "add", "h.txt")
    run(world.host, "commit", "-m", "café 😍")
    git_relay.sync(world.target, dry_run=False)
    assert run(world.origin, "log", "-1", "--format=%s", "master") == "café 😍"


def test_dirty_host_is_refused_by_git_itself(world):
    """This replaces the old remote pre-flight: git refuses rather than us checking."""
    (world.host / "a.txt").write_text("host edit", encoding="utf-8")
    commit(world.ws, "w.txt")
    with pytest.raises(git_relay.Abort):
        git_relay.sync(world.target, dry_run=False)
    assert (world.host / "a.txt").read_text(encoding="utf-8") == "host edit"


def test_dry_run_changes_nothing(world):
    commit(world.ws, "w.txt")
    before_origin = run(world.origin, "rev-parse", "master")
    before_host = run(world.host, "rev-parse", "master")
    before_host_tracking = run(world.host, "rev-parse", "origin/master")
    git_relay.sync(world.target, dry_run=True)
    assert run(world.origin, "rev-parse", "master") == before_origin
    assert run(world.host, "rev-parse", "master") == before_host
    assert run(world.host, "rev-parse", "origin/master") == before_host_tracking


def test_dry_run_passes_when_every_side_has_new_commits(world, tmp_path, capsys):
    """Nothing is rebased in a dry run, so pushing HEAD as it stands was refused as a non-fast-forward and the dry run failed where the real run goes through."""
    commit(world.host, "h.txt")
    commit(world.ws, "w.txt")
    _commit_on_origin(world, tmp_path, "o.txt")
    before = _tips(world)
    git_relay.sync(world.target, dry_run=True)
    assert "would push 2 commit(s) to origin" in capsys.readouterr().err
    assert _tips(world) == before
    git_relay.sync(world.target, dry_run=False)
    assert len(_tips(world)) == 1


# --------------------------------------------------------------------------------
# Config + migration
# --------------------------------------------------------------------------------


def test_config_dir_prefers_the_override(monkeypatch, tmp_path):
    monkeypatch.setenv("GIT_RELAY_CONFIG_DIR", str(tmp_path / "cfg"))
    assert git_relay.config_dir() == tmp_path / "cfg"


def test_missing_required_key_names_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_RELAY_CONFIG_DIR", str(tmp_path))
    (tmp_path / "x.toml").write_text('[remote]\nhost = "h"\n', encoding="utf-8")
    with pytest.raises(git_relay.Abort, match=r"\[remote\] user"):
        git_relay.load_target("x")


@pytest.mark.parametrize(
    "broken, match",
    [
        ('remote = "h"\n', r"\[remote\] host"),
        ("[sync]\nbranch = 5\n", r"\[sync\] branch"),
        ('sync = "main"\n', r"\[sync\] branch"),
    ],
)
def test_a_value_of_the_wrong_type_names_the_key(tmp_path, monkeypatch, broken, match):
    """These were a TypeError traceback, or a number that travelled on into git's arguments."""
    monkeypatch.setenv("GIT_RELAY_CONFIG_DIR", str(tmp_path))
    tables = (
        '[remote]\nhost = "h"\nuser = "u"\npath = "/p"\nssh_key = "k"\n'
        '[local]\npath = "p"\ngit_ssh_key = "k"\n'
    )
    text = broken if broken.startswith("remote") else f"{broken}{tables}"
    (tmp_path / "x.toml").write_text(text, encoding="utf-8")
    with pytest.raises(git_relay.Abort, match=match):
        git_relay.load_target("x")


# --------------------------------------------------------------------------------
# CLI -- the contract schedulers and wrapper scripts parse
# --------------------------------------------------------------------------------

# Every line a caller logs or greps has this shape. The timestamp carries no zone and no colour, because a captured log is read by a person or a regex, never a terminal.
_LINE = re.compile(
    r"^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \[(INFO|WARN|SUCCESS|ERROR)\] "
)


@pytest.fixture
def configured(world, tmp_path, monkeypatch):
    """`world` reached through a real TOML file, so main() runs the path a caller does.

    Paths go in as POSIX strings: a Windows path in a TOML basic string turns its backslashes into escape sequences.
    """
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    key = world.target.remote_ssh_key.as_posix()
    (cfg / "t.toml").write_text(
        f'[remote]\nhost = "ignored"\nuser = "ignored"\npath = "{world.host.as_posix()}"\n'
        f'ssh_key = "{key}"\n'
        f'[local]\npath = "{world.ws.as_posix()}"\ngit_ssh_key = "{key}"\n'
        '[sync]\nbranch = "master"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_RELAY_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    # Decided once at import from whatever stdout pytest had then; pinned so the test asserts the captured-output contract rather than the terminal it happens to run in.
    monkeypatch.setattr(git_relay, "_TTY", False)
    # `_log` binds its default stream when the module is imported, which under pytest is the session's own capture object: info() and ok() lines reached neither capsys nor capfd. Rebinding it to sys.stdout as it is here fails too, because pytest captures setup and call separately and that object is closed before the test body runs. Resolving sys.stdout on every write is what reaches capsys.
    monkeypatch.setattr(git_relay._log, "__defaults__", (_CurrentStdout(),))
    return world


class _CurrentStdout:
    def write(self, text: str) -> int:
        return sys.stdout.write(text)

    def flush(self) -> None:
        sys.stdout.flush()


def test_a_successful_run_exits_0_with_parseable_lines(configured, capsys):
    commit(configured.ws, "w.txt")
    assert git_relay.main(["t"]) == 0
    out, err = capsys.readouterr()
    lines = out.splitlines()
    assert lines and all(_LINE.match(line) for line in lines), out
    assert "\033" not in out + err
    assert lines[-1].endswith("[SUCCESS] Sync completed for t")


def test_a_refusal_exits_1_with_the_error_on_stderr(configured, capsys):
    (configured.ws / "a.txt").write_text("modified", encoding="utf-8")
    assert git_relay.main(["t"]) == 1
    out, err = capsys.readouterr()
    error = [line for line in err.splitlines() if "[ERROR]" in line]
    assert error and _LINE.match(error[0]), err
    assert "uncommitted tracked changes" in error[0]
    assert "[ERROR]" not in out


def test_an_unknown_target_exits_1(configured, capsys):
    assert git_relay.main(["nope"]) == 1
    assert "No config for target 'nope'" in capsys.readouterr().err


def test_no_target_exits_2():
    assert git_relay.main([]) == 2


def test_an_interrupt_exits_130(configured, monkeypatch):
    def interrupted(*_a, **_k):
        raise KeyboardInterrupt

    monkeypatch.setattr(git_relay, "sync", interrupted)
    assert git_relay.main(["t"]) == 130


def test_list_names_targets_and_exits_1_when_there_are_none(
    configured, tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(git_relay.Target, "remote_url", _REAL_REMOTE_URL)
    assert git_relay.main(["--list"]) == 0
    ws, host = configured.ws.as_posix(), configured.host.as_posix()
    listed = capsys.readouterr().out.splitlines()
    assert f"  t  ignored@ignored:{host} -> {ws}" in listed
    monkeypatch.setenv("GIT_RELAY_CONFIG_DIR", str(tmp_path / "empty"))
    assert git_relay.main(["--list"]) == 1


@pytest.mark.parametrize("content", [b"[remote", b'[remote]\nhost = "\xff"\n'])
def test_list_reports_a_broken_target_and_goes_on(
    configured, tmp_path, capsys, content
):
    (tmp_path / "cfg" / "broken.toml").write_bytes(content)
    assert git_relay.main(["--list"]) == 0
    _, broken, good = capsys.readouterr().out.splitlines()
    assert broken.startswith("  broken  ERROR: ") and "invalid TOML" in broken
    assert good.startswith("  t  ")


# --------------------------------------------------------------------------------
# Lock
# --------------------------------------------------------------------------------


def test_second_run_is_refused_while_the_first_holds_the_lock(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    with (
        git_relay.TargetLock("t"),
        pytest.raises(git_relay.Abort, match="Another run is in progress"),
        git_relay.TargetLock("t"),
    ):
        pass


def test_a_second_process_is_refused_while_the_first_holds_the_lock(
    monkeypatch, tmp_path
):
    """The test above takes both locks in one process, so it cannot see what the lock file is named after. On Windows the name carried the pid, every process locked a file of its own, and two relays for the same target ran at once."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    second = (
        "import git_relay, sys\n"
        "try:\n"
        "    with git_relay.TargetLock('t'):\n"
        "        sys.exit(0)\n"
        "except git_relay.Abort:\n"
        "    sys.exit(3)\n"
    )
    with git_relay.TargetLock("t"):
        proc = subprocess.run([sys.executable, "-c", second], check=False)
    assert proc.returncode == 3, "a second process took the lock the first one holds"


def test_lock_is_released_after_the_block(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("TEMP", str(tmp_path))
    with git_relay.TargetLock("t"):
        pass
    with git_relay.TargetLock("t"):
        pass  # no raise
