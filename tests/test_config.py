from pathlib import Path

import pytest

from conftest import REQUIRED_ENV
from voice_note_intake.config import Config


def test_config_loads_environment_and_is_immutable(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("VOICE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VOICE_ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("VOICE_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("VOICE_INBOX", "Voice Inbox")
    monkeypatch.setenv("VOICE_ASR_URL", "http://asr.test/transcribe")
    config = Config.from_env()
    assert config.state_dir == tmp_path / "state"
    assert config.archive_dir == tmp_path / "archive"
    assert config.asr_url == "http://asr.test/transcribe"
    with pytest.raises((AttributeError, TypeError)):
        config.max_upload_bytes = 1


@pytest.mark.parametrize(
    "inbox",
    ["/tmp/elsewhere", "../escape", "Voice Inbox/../../escape", ".", "Other Inbox"],
)
def test_config_rejects_unsafe_inbox(monkeypatch, tmp_path: Path, inbox: str):
    monkeypatch.setenv("VOICE_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("VOICE_INBOX", inbox)
    with pytest.raises(ValueError):
        Config.from_env()


@pytest.mark.parametrize("name", sorted(REQUIRED_ENV))
def test_config_requires_deployment_specific_settings(monkeypatch, name: str):
    monkeypatch.delenv(name)
    with pytest.raises(ValueError, match=name):
        Config.from_env()


def test_vault_sync_requires_repository_and_remote(monkeypatch):
    monkeypatch.setenv("VOICE_VAULT_SYNC", "true")
    with pytest.raises(ValueError, match="VOICE_VAULT_REPO_DIR"):
        Config.from_env()


def test_portable_defaults():
    config = Config.from_env()
    assert config.bind_host == "127.0.0.1"
    assert config.bind_port == 8791
    assert config.inbox == Path("Voice Inbox")
    assert config.max_upload_bytes == 50 * 1024 * 1024
    assert config.require_nfs_mount is False
    assert config.archive_max_bytes == 5 * 1024**3
    assert config.state_dir == Path.home() / ".local/state/voice-note-intake"
    assert config.vault_sync is False
    assert config.vault_branch == "main"
