import os

import pytest

REQUIRED_ENV = {
    "VOICE_ARCHIVE_DIR": "/nonexistent/archive",
    "VOICE_VAULT_DIR": "/nonexistent/vault",
    "VOICE_ASR_URL": "http://asr.invalid/v1/audio/transcriptions",
    "VOICE_LLM_URL": "http://llm.invalid/v1/chat/completions",
    "VOICE_LLM_MODEL": "test-model",
    "VOICE_NTFY_URL": "http://ntfy.invalid/voice-notes",
}


@pytest.fixture(autouse=True)
def isolated_voice_env(monkeypatch):
    """Give every test the same minimal environment, independent of the caller's shell."""
    for key in list(os.environ):
        if key.startswith("VOICE_"):
            monkeypatch.delenv(key)
    for key, value in REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)
