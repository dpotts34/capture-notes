import os
from pathlib import Path
import shlex
import subprocess

from .vault_sync import VaultSync, VaultSyncError


def create_vault_sync(*, vault: Path, state_dir: Path, repo: Path, remote: str,
                      branch: str = "main", ssh_key: Path | None = None) -> VaultSync:
    """Build the publisher for the app's VOICE_VAULT_SYNC_FACTORY hook."""
    if repo != vault.parent:
        raise VaultSyncError("repo must be the vault checkout root")
    if branch != "main":
        raise VaultSyncError("this vault sync only supports the main branch")
    configured_remote = subprocess.run(
        ["git", "-C", str(repo), "remote", "get-url", "origin"],
        text=True, capture_output=True,
    )
    if configured_remote.returncode or configured_remote.stdout.strip() != remote:
        raise VaultSyncError("configured origin does not match the requested remote")
    git_ssh_command = None
    if ssh_key is not None:
        if not ssh_key.is_absolute() or ssh_key.resolve() != ssh_key or not ssh_key.is_file():
            raise VaultSyncError("SSH key boundary must be an explicit canonical regular file")
        git_ssh_command = (
            f"ssh -F /dev/null -i {shlex.quote(str(ssh_key))} "
            "-o IdentitiesOnly=yes -o BatchMode=yes"
        )
    pull_only = os.environ.get("VOICE_VAULT_PULL_ONLY_DIR", "").strip() or None
    return VaultSync(vault, state_dir, git_ssh_command, pull_only)


__all__ = ["VaultSync", "VaultSyncError", "create_vault_sync"]

