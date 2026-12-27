from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import uuid
from pathlib import Path


class VaultSyncError(RuntimeError):
    pass


def _inside(path: str, folder: str | None) -> bool:
    return folder is not None and (path == folder or path.startswith(folder + "/"))


class VaultSync:
    """Publish one vault folder of a Git checkout that may also hold a pull-only folder.

    Changes anywhere in ``vault`` are linted, committed and pushed. ``pull_only`` names a
    sibling folder whose remote updates are accepted and overwrite local edits, and whose
    local changes are never pushed. A change anywhere else in the checkout stops the sync.
    """

    def __init__(
        self,
        vault: Path,
        state_dir: Path,
        git_ssh_command: str | None = None,
        pull_only: str | None = None,
    ) -> None:
        if pull_only is not None and (
            pull_only in {"", ".", "..", ".git", vault.name} or "/" in pull_only
        ):
            raise VaultSyncError("pull-only folder must be one folder beside the vault")
        self.vault = vault
        self.pull_only = pull_only
        self.repo = vault.parent
        self.state_dir = state_dir
        self.git_env = os.environ.copy()
        if git_ssh_command:
            self.git_env["GIT_SSH_COMMAND"] = git_ssh_command

    def _git(self, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            text=True,
            capture_output=True,
            env=self.git_env,
        )
        if check and result.returncode:
            detail = (result.stderr or result.stdout).strip()
            raise VaultSyncError(f"git {' '.join(args)} failed: {detail}")
        return result

    def _changed_paths(self) -> list[str]:
        raw = subprocess.run(
            ["git", "-C", str(self.repo), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            check=True,
            capture_output=True,
        ).stdout
        entries = raw.split(b"\0")
        paths: list[str] = []
        index = 0
        while index < len(entries) and entries[index]:
            entry = entries[index]
            status = entry[:2]
            paths.append(entry[3:].decode("utf-8", "surrogateescape"))
            if b"R" in status or b"C" in status:
                index += 1
                paths.append(entries[index].decode("utf-8", "surrogateescape"))
            index += 1
        return paths

    def run(self, message: str = "Sync vault") -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        lock_fd = os.open(self.state_dir / "vault-sync.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            name, pull_only = self.vault.name, self.pull_only
            if not name or self.vault.resolve() != self.vault.absolute():
                raise VaultSyncError("vault must be a canonical folder of the checkout")
            if not (self.repo / ".git").exists():
                raise VaultSyncError("vault parent is not a Git checkout")
            for marker in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD"):
                if (self.repo / ".git" / marker).exists():
                    raise VaultSyncError(f"Git operation already in progress: {marker}")

            paths = self._changed_paths()
            outside = [
                path for path in paths
                if not _inside(path, name) and not _inside(path, pull_only)
            ]
            if outside:
                raise VaultSyncError(f"checkout has changes outside {name}: " + ", ".join(outside))
            ahead = self._git("rev-list", "--count", "origin/main..HEAD").stdout.strip() != "0"
            if not paths and not ahead:
                return

            stash_ref = None
            stash_applied = False
            try:
                self._git("fetch", "origin", "main")
                local_commit_paths = self._git(
                    "log", "--format=", "--name-only", "origin/main..HEAD"
                ).stdout.splitlines()
                if any(_inside(path, pull_only) for path in local_commit_paths):
                    raise VaultSyncError(f"local commits contain {pull_only} changes; refusing to publish")

                can_fast_forward = self._git(
                    "merge-base", "--is-ancestor", "HEAD", "origin/main", check=False
                ).returncode == 0
                if can_fast_forward:
                    remote_paths = self._git("diff", "--name-only", "HEAD", "origin/main").stdout.splitlines()
                    outside_remote = [
                        path for path in remote_paths
                        if not _inside(path, name) and not _inside(path, pull_only)
                    ]
                    if outside_remote:
                        raise VaultSyncError(
                            f"remote update changes paths outside {name}: " + ", ".join(outside_remote)
                        )
                    if pull_only and any(_inside(path, pull_only) for path in remote_paths):
                        self._git("restore", "--source=HEAD", "--staged", "--worktree", "--", pull_only)
                elif self._git("merge-base", "--is-ancestor", "origin/main", "HEAD", check=False).returncode != 0:
                    raise VaultSyncError("local and remote main have diverged")

                if any(_inside(path, name) for path in paths):
                    stash = self._git("stash", "create", "voice-note-vault-sync").stdout.strip()
                    if stash:
                        stash_ref = f"refs/voice-note-intake/stash/{uuid.uuid4().hex}"
                        self._git("update-ref", stash_ref, stash)
                        self._git(
                            "restore", "--source=HEAD", "--staged", "--worktree", "--", name
                        )

                if can_fast_forward:
                    self._git("merge", "--ff-only", "origin/main")

                if stash_ref:
                    applied = self._git("stash", "apply", stash_ref, check=False)
                    if applied.returncode:
                        raise VaultSyncError("restoring vault changes conflicted; stash was preserved")
                    stash_applied = True

                lint = subprocess.run(
                    [sys.executable, "-m", "voice_note_intake.lint_vault", "--vault", str(self.vault)],
                    text=True,
                    capture_output=True,
                )
                if lint.returncode:
                    raise VaultSyncError("vault lint failed: " + (lint.stdout or lint.stderr).strip())

                self._git("add", "-A", "--", name)
                staged = self._git("diff", "--cached", "--quiet", "--", name, check=False)
                if staged.returncode not in {0, 1}:
                    raise VaultSyncError("unable to inspect staged vault changes")
                if staged.returncode == 1:
                    self._git("commit", "-m", message, "--", name)

                self._git("push", "origin", "HEAD:main")
                head = self._git("rev-parse", "HEAD").stdout.strip()
                remote = self._git("ls-remote", "origin", "refs/heads/main").stdout.split()[0]
                if head != remote:
                    raise VaultSyncError("remote main does not match the synced commit")
                if stash_ref:
                    self._git("update-ref", "-d", stash_ref)
            except BaseException:
                if stash_ref and stash_applied:
                    self._git("update-ref", "-d", stash_ref, check=False)
                raise
        finally:
            os.close(lock_fd)
