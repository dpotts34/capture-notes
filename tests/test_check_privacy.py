"""The guard that runs before every push of this public repository."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NOREPLY = "1+tester@users.noreply.github.com"
LAN = "192.168.68.5"  # privacy: allow (fixture)


def git(repo: Path, *args: str, email: str = NOREPLY, check: bool = True):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(repo.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        **{f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER")
           for key, value in (("NAME", "t"), ("EMAIL", email))},
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=check, capture_output=True, text=True, env=env
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for name in ("tools/check-privacy", ".githooks/pre-push"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, repo / name)
    (repo / ".gitignore").write_text("local/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "initial")
    git(repo, "remote", "add", "origin", str(remote))
    subprocess.run([str(repo / "tools/check-privacy"), "--install"], cwd=repo, check=True, capture_output=True)
    assert git(repo, "push", "-qu", "origin", "main").returncode == 0
    return repo


def commit(repo: Path, content: str, message: str = "change", name: str = "a.txt", **kwargs) -> None:
    (repo / name).write_text(content)
    git(repo, "add", name)
    git(repo, "commit", "-qm", message, **kwargs)


def refused(repo: Path, expected: str, *refs: str) -> None:
    before = git(repo, "ls-remote", "origin").stdout
    result = git(repo, "push", "origin", *(refs or ("main",)), check=False)
    assert result.returncode != 0 and expected in result.stderr, result.stderr
    assert git(repo, "ls-remote", "origin").stdout == before


@pytest.mark.parametrize(
    "content,expected",
    [
        (f"http://{LAN}/", "LAN address"),
        ("http://100.99.1.2/", "Tailscale address"),  # privacy: allow (fixture)
        ("/home/someone/notes", "home path"),  # privacy: allow (fixture)
        ("ghp_abcdefghijklmnopqrstuvwxyz0123", "API token"),  # privacy: allow (fixture)
        ("++ " + LAN, "LAN address"),
    ],
)
def test_push_with_a_private_detail_is_refused(repo, content, expected):
    commit(repo, content + "\n")
    refused(repo, expected)


def test_detail_removed_in_a_later_commit_is_still_refused(repo):
    commit(repo, LAN + "\n")
    commit(repo, "clean\n")
    refused(repo, "LAN address")


def test_detail_added_by_a_merge_is_refused(repo):
    git(repo, "checkout", "-qb", "side")
    commit(repo, "side\n", name="side.txt")
    git(repo, "checkout", "-q", "main")
    commit(repo, "main\n", name="main.txt")
    git(repo, "merge", "-q", "--no-commit", "side")
    commit(repo, LAN + "\n", "merge", name="side.txt")
    refused(repo, "LAN address")


def test_message_path_and_identity_are_checked(repo):
    commit(repo, "x\n", f"Deploy to {LAN}")
    refused(repo, "commit message contains a LAN address")
    git(repo, "reset", "-q", "--hard", "origin/main")
    commit(repo, "x\n", name=f"{LAN}.txt")
    refused(repo, "file path contains a LAN address")
    git(repo, "reset", "-q", "--hard", "origin/main")
    commit(repo, "x\n", email="me@localhost")
    refused(repo, "author is not a GitHub noreply address")


def test_other_branches_and_tags_are_checked(repo):
    git(repo, "checkout", "-qb", "side")
    commit(repo, LAN + "\n")
    git(repo, "checkout", "-q", "main")
    refused(repo, "LAN address", "side")
    git(repo, "tag", "-a", "v1", "-m", f"runs on {LAN}")
    refused(repo, "contains a LAN address", "v1")


def test_personal_patterns_come_from_the_ignored_local_file(repo):
    (repo / "local").mkdir()
    (repo / "local/privacy-patterns.txt").write_text("# mine\nsecret-host\n")
    commit(repo, "ssh secret-host\n")
    refused(repo, "personal detail")


def test_clean_and_deliberately_marked_changes_are_pushed(repo):
    commit(repo, f"refuse {LAN}  # privacy: allow (fixture)\n127.0.0.1\n")
    assert git(repo, "push", "origin", "main").returncode == 0
    git(repo, "push", "origin", "HEAD:refs/heads/old")
    assert git(repo, "push", "origin", ":old", check=False).returncode == 0
