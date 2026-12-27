import importlib.machinery
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "bin" / "vault-sync-alert"


def load_alert():
    loader = importlib.machinery.SourceFileLoader("vault_sync_alert", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture
def ntfy(monkeypatch, tmp_path):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            received.append(
                {
                    "title": self.headers["Title"],
                    "priority": self.headers["Priority"],
                    "body": body,
                }
            )
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"id":"test"}')

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("VOICE_NTFY_URL", f"http://127.0.0.1:{server.server_port}/topic")
    monkeypatch.setenv("VOICE_STATE_DIR", str(tmp_path))
    yield received
    server.shutdown()


def test_failure_streak_alerts_once_then_reminds_then_recovers(ntfy, tmp_path):
    alert = load_alert()
    start = 1_000_000.0

    assert alert.on_failed("vault lint failed: AGENTS.md", start) == "sent"
    for offset in (30, 60, alert.REMIND_SECONDS - 1):
        assert (
            alert.on_failed("vault lint failed: AGENTS.md", start + offset)
            == "suppressed"
        )
    assert (
        alert.on_failed("vault lint failed: AGENTS.md", start + alert.REMIND_SECONDS)
        == "sent"
    )
    assert alert.on_succeeded(start + alert.REMIND_SECONDS + 30) == "sent"
    assert alert.on_succeeded(start + alert.REMIND_SECONDS + 60) == "idle"

    assert [message["title"] for message in ntfy] == [
        "Vault publication refused",
        "Vault publication still refused (6 h)",
        "Vault publication recovered",
    ]
    assert "AGENTS.md" in ntfy[0]["body"] and ntfy[0]["priority"] == "high"
    assert not (tmp_path / "vault-sync-alert.json").exists()


def test_success_without_failure_sends_nothing(ntfy):
    assert load_alert().on_succeeded(1_000_000.0) == "idle"
    assert ntfy == []


def test_unreachable_ntfy_keeps_streak_unsent_so_next_failure_retries(
    monkeypatch, tmp_path
):
    alert = load_alert()
    monkeypatch.setenv("VOICE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("VOICE_NTFY_URL", "http://127.0.0.1:9/unreachable")

    with pytest.raises(OSError):
        alert.on_failed("vault lint failed", 1_000_000.0)
    assert not (tmp_path / "vault-sync-alert.json").exists()


def test_unreachable_ntfy_keeps_recovery_pending(monkeypatch, tmp_path):
    alert = load_alert()
    state = tmp_path / "vault-sync-alert.json"
    state.write_text(json.dumps({"first_failed": 1.0, "last_sent": 1.0}))
    monkeypatch.setenv("VOICE_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("VOICE_NTFY_URL", "http://127.0.0.1:9/unreachable")

    with pytest.raises(OSError):
        alert.on_succeeded(100.0)
    assert state.exists()
