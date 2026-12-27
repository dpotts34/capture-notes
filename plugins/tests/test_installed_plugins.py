from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from voice_note_intake.config import Config
from voice_note_intake.main import WORKER_KEY, create_app
from voice_note_intake.vault_sync import main as scheduled_sync

FACTORY = "local_voice_vault_sync:create_vault_sync"


def make_config(tmp_path: Path, *, enabled: bool) -> Config:
    vault = tmp_path / "checkout" / "vault"
    vault.mkdir(parents=True)
    state = tmp_path / "state"
    return Config(
        state_dir=state, archive_dir=tmp_path / "archive", vault_dir=vault,
        inbox=Path("Voice Inbox"), bind_host="127.0.0.1", bind_port=8791,
        asr_url="http://127.0.0.1/asr", llm_url="http://127.0.0.1/llm",
        llm_model="test", llm_fallback_url=None, llm_fallback_model=None,
        llm_primary_timeout_seconds=1, llm_fallback_timeout_seconds=1,
        ntfy_url="http://127.0.0.1/ntfy", max_upload_bytes=1024,
        http_timeout_seconds=1, max_retries=0, require_nfs_mount=False,
        archive_max_bytes=1024, vault_sync=enabled,
        vault_repo_dir=vault.parent if enabled else None,
        vault_remote=str(tmp_path / "remote.git") if enabled else None,
    )


def test_imports_are_installed_wheels_not_source_trees():
    public = importlib.import_module("voice_note_intake")
    private = importlib.import_module("local_voice_vault_sync")
    assert "site-packages" in str(Path(public.__file__).resolve())
    assert "site-packages" in str(Path(private.__file__).resolve())


def test_app_uses_plugin_factory_when_environment_hook_is_set(tmp_path: Path, monkeypatch):
    config = make_config(tmp_path, enabled=True)
    repo = config.vault_repo_dir
    remote = Path(config.vault_remote)
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True, capture_output=True)
    monkeypatch.setenv("VOICE_VAULT_SYNC_FACTORY", FACTORY)
    app = create_app(config)
    syncer = app[WORKER_KEY].syncer
    assert type(syncer).__module__.startswith("local_voice_vault_sync.")


def test_app_and_scheduled_cli_keep_default_sync_unset_behavior(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("VOICE_VAULT_SYNC_FACTORY", raising=False)
    app = create_app(make_config(tmp_path, enabled=False))
    assert app[WORKER_KEY].syncer is None

    env = {
        **os.environ,
        "VOICE_STATE_DIR": str(tmp_path / "cli-state"),
        "VOICE_ARCHIVE_DIR": str(tmp_path / "archive"),
        "VOICE_VAULT_DIR": str(tmp_path / "checkout" / "vault"),
        "VOICE_ASR_URL": "http://127.0.0.1/asr",
        "VOICE_LLM_URL": "http://127.0.0.1/llm",
        "VOICE_LLM_MODEL": "test",
        "VOICE_NTFY_URL": "http://127.0.0.1/ntfy",
        "VOICE_VAULT_SYNC": "false",
    }
    env.pop("VOICE_VAULT_SYNC_FACTORY", None)
    result = subprocess.run(
        [sys.executable, "-c", "from voice_note_intake.vault_sync import main; main()"],
        cwd=tmp_path, env=env, text=True, capture_output=True,
    )
    assert result.returncode == 0, result.stderr


def test_scheduled_cli_resolves_plugin_factory_with_disposable_git(tmp_path: Path, monkeypatch):
    repo = tmp_path / "checkout"
    vault = repo / "vault"
    vault.mkdir(parents=True)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True)
    (vault / "note.md").write_text("safe\n")
    subprocess.run(["git", "-C", str(repo), "add", "vault"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
    (vault / "note.md").write_text("# synced through installed lint module\n")

    monkeypatch.setenv("VOICE_VAULT_SYNC_FACTORY", FACTORY)
    monkeypatch.setenv("VOICE_VAULT_SYNC", "true")
    monkeypatch.setenv("VOICE_VAULT_REPO_DIR", str(repo))
    monkeypatch.setenv("VOICE_VAULT_REMOTE", str(remote))
    monkeypatch.setenv("VOICE_VAULT_DIR", str(vault))
    monkeypatch.setenv("VOICE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VOICE_ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("VOICE_ASR_URL", "http://127.0.0.1/asr")
    monkeypatch.setenv("VOICE_LLM_URL", "http://127.0.0.1/llm")
    monkeypatch.setenv("VOICE_LLM_MODEL", "test")
    monkeypatch.setenv("VOICE_NTFY_URL", "http://127.0.0.1/ntfy")
    monkeypatch.setattr(sys, "argv", ["voice-note-vault-sync"])
    scheduled_sync()
    assert subprocess.run(
        ["git", "-C", str(repo), "ls-remote", "origin", "refs/heads/main"],
        check=True, text=True, capture_output=True,
    ).stdout.split()[0] == subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"],
        check=True, text=True, capture_output=True,
    ).stdout.strip()
