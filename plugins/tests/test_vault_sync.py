import subprocess
from pathlib import Path

import pytest

from local_voice_vault_sync import VaultSync, VaultSyncError, create_vault_sync


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, text=True, capture_output=True
    ).stdout.strip()


def init_repo(tmp_path: Path) -> tuple[Path, Path, Path]:
    remote, repo = tmp_path / "remote.git", tmp_path / "repo"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "remote", "add", "origin", str(remote))
    vault = repo / "notes"
    vault.mkdir()
    (vault / "note.md").write_text("base\n")
    (repo / "personal").mkdir()
    (repo / "personal" / "private.md").write_text("base private\n")
    git(repo, "add", "notes", "personal")
    git(repo, "commit", "-m", "initial")
    git(repo, "push", "-u", "origin", "main")
    return repo, vault, remote


def sync(repo: Path, vault: Path, tmp_path: Path) -> VaultSync:
    return VaultSync(vault, tmp_path / "state", pull_only="personal")


def clone(remote: Path, target: Path) -> Path:
    subprocess.run(["git", "clone", "-b", "main", str(remote), str(target)], check=True, capture_output=True)
    git(target, "config", "user.name", "Remote")
    git(target, "config", "user.email", "remote@example.invalid")
    return target


def test_remote_personal_updates_overwrite_local_but_local_personal_is_never_published(tmp_path: Path):
    repo, vault, remote = init_repo(tmp_path)
    upstream = clone(remote, tmp_path / "upstream")
    (upstream / "personal" / "private.md").write_text("remote private\n")
    (upstream / "personal" / "incoming.md").write_text("incoming\n")
    git(upstream, "add", "personal")
    git(upstream, "commit", "-m", "remote personal update")
    git(upstream, "push", "origin", "main")
    (repo / "personal" / "private.md").write_text("local private\n")
    (vault / "local.md").write_text("local agent note\n")

    sync(repo, vault, tmp_path).run()

    assert (repo / "personal" / "private.md").read_text() == "remote private\n"
    assert (repo / "personal" / "incoming.md").read_text() == "incoming\n"
    check = clone(remote, tmp_path / "check")
    assert (check / "personal" / "private.md").read_text() == "remote private\n"
    assert (check / "notes" / "local.md").read_text() == "local agent note\n"
    assert git(repo, "status", "--short") == ""


def test_local_personal_commit_blocks_push(tmp_path: Path):
    repo, vault, remote = init_repo(tmp_path)
    (repo / "personal" / "private.md").write_text("private change\n")
    git(repo, "add", "personal")
    git(repo, "commit", "-m", "local private change")

    with pytest.raises(VaultSyncError, match="local commits contain personal"):
        sync(repo, vault, tmp_path).run()

    assert git(remote, "rev-parse", "refs/heads/main") == git(repo, "rev-parse", "origin/main")


def test_changes_outside_the_vault_stop_the_sync_without_a_pull_only_folder(tmp_path: Path):
    repo, vault, remote = init_repo(tmp_path)
    before = git(remote, "rev-parse", "refs/heads/main")
    (repo / "personal" / "private.md").write_text("private change\n")
    (vault / "note.md").write_text("changed\n")

    with pytest.raises(VaultSyncError, match="changes outside notes: personal/private.md"):
        VaultSync(vault, tmp_path / "state").run()

    assert git(remote, "rev-parse", "refs/heads/main") == before


@pytest.mark.parametrize("folder", ["notes", "..", ".git", "a/b", ""])
def test_pull_only_must_be_another_folder_beside_the_vault(tmp_path: Path, folder: str):
    with pytest.raises(VaultSyncError, match="pull-only folder"):
        VaultSync(tmp_path / "repo" / "notes", tmp_path / "state", pull_only=folder)


def test_lint_failure_cleans_only_its_temporary_ref_and_preserves_old_stash(tmp_path: Path):
    repo, vault, _ = init_repo(tmp_path)
    (repo / "unrelated.txt").write_text("old recovery\n")
    git(repo, "stash", "push", "--include-untracked", "-m", "pre-existing")
    old_stash = git(repo, "rev-parse", "refs/stash")
    (vault / "note.md").write_text("# valid\n### invalid heading jump\n")

    with pytest.raises(VaultSyncError, match="vault lint failed"):
        sync(repo, vault, tmp_path).run()

    assert git(repo, "rev-parse", "refs/stash") == old_stash
    assert git(repo, "for-each-ref", "--format=%(refname)", "refs/voice-note-intake/stash") == ""
    assert (vault / "note.md").read_text() == "# valid\n### invalid heading jump\n"


def test_conflicted_restore_keeps_stash_ref(tmp_path: Path):
    repo, vault, remote = init_repo(tmp_path)
    upstream = clone(remote, tmp_path / "upstream")
    (upstream / "notes" / "note.md").write_text("remote edit\n")
    git(upstream, "add", "notes/note.md")
    git(upstream, "commit", "-m", "remote edit")
    git(upstream, "push", "origin", "main")
    (vault / "note.md").write_text("local edit\n")

    with pytest.raises(VaultSyncError, match="restoring vault changes conflicted"):
        sync(repo, vault, tmp_path).run()

    refs = git(repo, "for-each-ref", "--format=%(refname)", "refs/voice-note-intake/stash").splitlines()
    assert len(refs) == 1
    assert refs[0].startswith("refs/voice-note-intake/stash/")
    conflicted = (repo / "notes" / "note.md").read_text()
    assert "<<<<<<< Updated upstream" in conflicted
    assert "remote edit" in conflicted and "local edit" in conflicted
    stash_commit = git(repo, "rev-parse", refs[0])
    assert git(repo, "show", f"{stash_commit}:notes/note.md") == "local edit"


@pytest.mark.parametrize("setting", [None, "personal"])
def test_factory_builds_the_publisher(tmp_path: Path, monkeypatch, setting):
    repo, vault, remote = init_repo(tmp_path)
    if setting is None:
        monkeypatch.delenv("VOICE_VAULT_PULL_ONLY_DIR", raising=False)
    else:
        monkeypatch.setenv("VOICE_VAULT_PULL_ONLY_DIR", setting)

    syncer = create_vault_sync(
        vault=vault, state_dir=tmp_path / "state", repo=repo, remote=str(remote),
        branch="main", ssh_key=None,
    )

    assert isinstance(syncer, VaultSync)
    assert syncer.repo == repo
    assert syncer.vault == vault
    assert syncer.pull_only == setting


def test_factory_rejects_repo_that_does_not_contain_vault(tmp_path: Path):
    repo, vault, remote = init_repo(tmp_path)
    wrong_repo = tmp_path / "wrong-repo"
    wrong_repo.mkdir()

    with pytest.raises(VaultSyncError, match="repo must be the vault checkout root"):
        create_vault_sync(
            vault=vault, state_dir=tmp_path / "state", repo=wrong_repo,
            remote=str(remote), branch="main", ssh_key=None,
        )


@pytest.mark.parametrize(
    ("remote", "branch", "message"),
    [("https://example.invalid/wrong.git", "main", "configured origin"),
     (None, "other", "only supports the main branch")],
)
def test_factory_rejects_unsupported_remote_or_branch(
    tmp_path: Path, remote: str | None, branch: str, message: str,
):
    repo, vault, configured_remote = init_repo(tmp_path)

    with pytest.raises(VaultSyncError, match=message):
        create_vault_sync(
            vault=vault, state_dir=tmp_path / "state", repo=repo,
            remote=remote if remote is not None else str(configured_remote),
            branch=branch, ssh_key=None,
        )
