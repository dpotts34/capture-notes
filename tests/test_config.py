from pathlib import Path

import pytest

from conftest import REQUIRED_ENV
from voice_note_intake.config import Config


def test_config_loads_environment_and_is_immutable(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("VOICE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("VOICE_ARCHIVE_DIR", str(tmp_path / "archive"))
    monkeypatch.setenv("VOICE_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("VOICE_INBOX", "Voice Inbox")
    monkeypatch.setenv("VOICE_MAX_TEXT_BYTES", "2048")
    monkeypatch.setenv("VOICE_ASR_URL", "http://asr.test/transcribe")
    config = Config.from_env()
    assert config.state_dir == tmp_path / "state"
    assert config.archive_dir == tmp_path / "archive"
    assert config.asr_url == "http://asr.test/transcribe"
    assert config.max_text_bytes == 2048
    with pytest.raises((AttributeError, TypeError)):
        config.max_upload_bytes = 1


@pytest.mark.parametrize(
    "name", ["/tmp/elsewhere", "../escape", "Folder/Child", ".", ""]
)
def test_config_rejects_unsafe_threads(monkeypatch, tmp_path: Path, name: str):
    monkeypatch.setenv("VOICE_VAULT_DIR", str(tmp_path / "vault"))
    monkeypatch.setenv("VOICE_THREADS", name)
    with pytest.raises(ValueError, match="VOICE_THREADS"):
        Config.from_env()


@pytest.mark.parametrize("value", ["0", "-1", "many"])
def test_config_rejects_invalid_capture_retention(monkeypatch, value: str):
    monkeypatch.setenv("VOICE_CAPTURE_RETENTION_DAYS", value)
    with pytest.raises(ValueError, match="VOICE_CAPTURE_RETENTION_DAYS"):
        Config.from_env()


def test_config_reads_session_link_schemes(monkeypatch):
    monkeypatch.setenv("VOICE_SESSION_LINK_SCHEMES", " MyApp: ,other-app,myapp")
    assert Config.from_env().session_link_schemes == ("myapp", "other-app")


@pytest.mark.parametrize("value", ["javascript", "data", "1app", "my app"])
def test_config_rejects_unsafe_session_link_schemes(monkeypatch, value: str):
    monkeypatch.setenv("VOICE_SESSION_LINK_SCHEMES", value)
    with pytest.raises(ValueError, match="VOICE_SESSION_LINK_SCHEMES"):
        Config.from_env()


def test_config_accepts_custom_capture_folders(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("VOICE_INBOX", "Captures")
    monkeypatch.setenv("VOICE_THREADS", "Threads")
    config = Config.from_env()
    assert config.inbox == Path("Captures")
    assert config.threads == Path("Threads")


@pytest.mark.parametrize(
    "inbox",
    ["/tmp/elsewhere", "../escape", "Voice Inbox/../../escape", "."],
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
    assert config.threads == Path("Voice Threads")
    assert config.max_upload_bytes == 50 * 1024 * 1024
    assert config.max_text_bytes == 1024 * 1024
    assert config.require_nfs_mount is False
    assert config.archive_max_bytes == 5 * 1024**3
    assert config.capture_retention_days == 30
    assert config.state_dir == Path.home() / ".local/state/voice-note-intake"
    assert config.vault_sync is False
    assert config.vault_branch == "main"
    assert config.proposals_enabled is True
    assert config.proposal_expiry_days == 14


def test_proposals_can_be_disabled(monkeypatch):
    monkeypatch.setenv("VOICE_PROPOSALS_ENABLED", "false")
    assert Config.from_env().proposals_enabled is False


def test_proposal_run_stale_timeout_is_configurable(monkeypatch):
    monkeypatch.setenv("VOICE_PROPOSAL_RUN_STALE_SECONDS", "900")
    assert Config.from_env().proposal_run_stale_seconds == 900


@pytest.mark.parametrize("value", ["0", "-1", "later"])
def test_proposal_run_stale_timeout_rejects_invalid_values(monkeypatch, value):
    monkeypatch.setenv("VOICE_PROPOSAL_RUN_STALE_SECONDS", value)
    with pytest.raises(ValueError, match="VOICE_PROPOSAL_RUN_STALE_SECONDS"):
        Config.from_env()


def test_proposal_expiry_days_can_be_configured(monkeypatch):
    monkeypatch.setenv("VOICE_PROPOSAL_EXPIRY_DAYS", "7")
    assert Config.from_env().proposal_expiry_days == 7


@pytest.mark.parametrize("value", ["0", "-1", "nope", ""])
def test_config_rejects_invalid_proposal_expiry_days(monkeypatch, value: str):
    monkeypatch.setenv("VOICE_PROPOSAL_EXPIRY_DAYS", value)
    with pytest.raises(ValueError, match="VOICE_PROPOSAL_EXPIRY_DAYS"):
        Config.from_env()


@pytest.mark.parametrize("value", ["maybe", ""])
def test_config_rejects_invalid_proposals_enabled(monkeypatch, value: str):
    monkeypatch.setenv("VOICE_PROPOSALS_ENABLED", value)
    with pytest.raises(ValueError, match="VOICE_PROPOSALS_ENABLED"):
        Config.from_env()


def test_config_rejects_nul_in_folder_names(monkeypatch):
    # The OS refuses NUL in real environment variables, so supply a plain mapping.
    import os

    environment = dict(os.environ, VOICE_INBOX="Voice\x00Inbox")
    monkeypatch.setattr(os, "environ", environment)
    with pytest.raises(ValueError, match="VOICE_INBOX"):
        Config.from_env()


def test_service_keys_load_without_appearing_in_the_config_text(monkeypatch):
    names = ["ASR", "LLM", "LLM_FALLBACK", "PAGE_FETCH"]
    for name in names:
        monkeypatch.setenv(f"VOICE_{name}_API_KEY", f" secret-{name} ")
    config = Config.from_env()
    assert config.asr_api_key == "secret-ASR"
    assert config.llm_api_key == "secret-LLM"
    assert config.llm_fallback_api_key == "secret-LLM_FALLBACK"
    assert "secret-" not in repr(config)


@pytest.mark.parametrize(
    "name", ["VOICE_LLM_REQUEST_FORMAT", "VOICE_LLM_FALLBACK_REQUEST_FORMAT"]
)
def test_config_rejects_an_unknown_request_format(monkeypatch, name: str):
    monkeypatch.setenv(name, "other")
    with pytest.raises(ValueError, match=name):
        Config.from_env()
