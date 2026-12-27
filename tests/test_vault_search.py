from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest


class EmbeddingServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.inputs = []
        self.fail_next = False
        self.fail_after: int | None = None


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        size = int(self.headers["Content-Length"])
        payload = json.loads(self.rfile.read(size))
        inputs = payload["input"]
        self.server.inputs.extend(inputs)
        if self.server.fail_after is not None:
            if self.server.fail_after == 0:
                self.server.fail_next = True
            self.server.fail_after -= 1
        if self.server.fail_next:
            self.server.fail_next = False
            self.send_error(503, "injected embedding failure")
            return
        data = []
        for index, text in enumerate(inputs):
            lowered = text.lower()
            vector = [float(lowered.count(word)) for word in ("orchid", "volcano")]
            data.append({"index": index, "embedding": vector})
        body = json.dumps({"data": data}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def run_search(vault: Path, index: Path, server: EmbeddingServer, *args: str):
    env = os.environ | {
        "VOICE_VAULT_DIR": str(vault),
        "VOICE_SEARCH_INDEX_DIR": str(index),
        "VOICE_EMBEDDING_SERVER": f"http://127.0.0.1:{server.server_port}",
        "VOICE_EMBEDDING_MODEL": "test-embedding-model",
    }
    return subprocess.run(
        [sys.executable, "-m", "voice_note_intake.vault_search", "search", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def run_configured(
    vaults: dict[str, Path],
    index: Path,
    server: EmbeddingServer,
    *args: str,
    model: str = "test-embedding-model",
    excluded_paths: str = "",
):
    env = os.environ | {
        "VOICE_VAULTS": json.dumps({name: str(path) for name, path in vaults.items()}),
        "VOICE_SEARCH_INDEX_DIR": str(index),
        "VOICE_EMBEDDING_SERVER": f"http://127.0.0.1:{server.server_port}",
        "VOICE_EMBEDDING_MODEL": model,
        "VOICE_SEARCH_EXCLUDED_FOLDERS": "templates,Threads",
        "VOICE_SEARCH_EXCLUDED_PATHS": excluded_paths,
    }
    return subprocess.run(
        [sys.executable, "-m", "voice_note_intake.vault_search", *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def start_server():
    server = EmbeddingServer()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_search_catches_up_ranks_chunks_and_never_writes_notes(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    long_note = vault / "deep.md"
    long_note.write_text("ordinary words.\n" * 230 + "An orchid grows here.")
    other = vault / "other.md"
    other.write_text("A volcano is loud.")
    index = tmp_path / "index"
    server = start_server()
    try:
        result = run_search(vault, index, server, "orchid", "--json", "--limit", "1")
        assert result.returncode == 0, result.stderr
        results = json.loads(result.stdout)
        assert results[0]["path"] == "deep.md"
        assert results[0]["score"] > 0
        assert "orchid" in results[0]["passages"][0]
        assert {path: path.read_bytes() for path in vault.iterdir()} == {
            long_note: b"ordinary words.\n" * 230 + b"An orchid grows here.",
            other: b"A volcano is loud.",
        }
        plain = run_search(vault, index, server, "orchid", "--limit", "1")
        assert plain.returncode == 0, plain.stderr
        assert "deep.md" in plain.stdout and "orchid" in plain.stdout
        embedded = len(server.inputs)
        result = run_search(vault, index, server, "orchid", "--json")
        assert result.returncode == 0, result.stderr
        assert len(server.inputs) == embedded + 1
        long_note.write_text("A volcano instead.")
        (vault / "other.md").unlink()
        (vault / "new.md").write_text("An orchid was planted.")
        result = run_search(vault, index, server, "orchid", "--json")
        assert result.returncode == 0, result.stderr
        results = json.loads(result.stdout)
        assert {item["path"] for item in results} == {"deep.md", "new.md"}
        assert len(server.inputs) == embedded + 4
    finally:
        server.shutdown()
        server.server_close()


def test_unreachable_embedding_server_names_address_and_error(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("hello")
    address = "http://127.0.0.1:1"
    env = os.environ | {
        "VOICE_VAULT_DIR": str(vault),
        "VOICE_SEARCH_INDEX_DIR": str(tmp_path / "index"),
        "VOICE_EMBEDDING_SERVER": address,
        "VOICE_EMBEDDING_MODEL": "test-embedding-model",
    }
    result = subprocess.run(
        [sys.executable, "-m", "voice_note_intake.vault_search", "search", "hello"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert address in result.stderr
    assert result.stderr.strip()


def test_two_vault_filters_kinds_exclusions_and_machine_output(tmp_path):
    agent, personal = tmp_path / "agent", tmp_path / "personal"
    for vault in (agent, personal):
        (vault / "projects").mkdir(parents=True)
        (vault / "templates").mkdir()
        (vault / "Threads").mkdir()
    (agent / "projects" / "agent.md").write_text("An orchid project.")
    (personal / "projects" / "personal.md").write_text("An orchid plan.")
    (agent / "loose.md").write_text("An orchid root note.")
    (personal / "templates" / "template.md").write_text("An orchid template.")
    (personal / "Threads" / "thread.md").write_text("An orchid thread.")
    server = start_server()
    vaults = {"agent": agent, "personal": personal}
    index = tmp_path / "index"
    try:
        result = run_configured(vaults, index, server, "search", "orchid", "--json")
        assert result.returncode == 0, result.stderr
        results = json.loads(result.stdout)
        assert {(row["vault"], row["path"], row["kind"]) for row in results} == {
            ("agent", "projects/agent.md", "projects"),
            ("personal", "projects/personal.md", "projects"),
            ("agent", "loose.md", None),
        }
        assert all(
            {"path", "vault", "kind", "score", "passages"} <= row.keys()
            for row in results
        )
        assert "template" not in "\n".join(server.inputs)
        assert "thread" not in "\n".join(server.inputs)
        by_kind = run_configured(
            vaults, index, server, "search", "orchid", "--kind", "projects", "--json"
        )
        assert by_kind.returncode == 0, by_kind.stderr
        assert {(row["vault"], row["kind"]) for row in json.loads(by_kind.stdout)} == {
            ("agent", "projects"),
            ("personal", "projects"),
        }
        by_vault = run_configured(
            vaults, index, server, "search", "orchid", "--vault", "personal", "--json"
        )
        assert by_vault.returncode == 0, by_vault.stderr
        assert {row["vault"] for row in json.loads(by_vault.stdout)} == {"personal"}
    finally:
        server.shutdown()
        server.server_close()


def test_index_delta_full_model_change_atomic_failure_and_symlinks(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    base = vault / "base.md"
    base.write_text("An orchid base.")
    outside = tmp_path / "outside.md"
    outside.write_text("A volcano outside.")
    (vault / "outside-link.md").symlink_to(outside)
    server = start_server()
    index = tmp_path / "index"
    vaults = {"one": vault}
    try:
        first = run_configured(vaults, index, server, "index")
        assert first.returncode == 0, first.stderr
        sent = len(server.inputs)
        assert sent == 1
        base.write_text("A volcano updated.")
        (vault / "added.md").write_text("An orchid added.")
        (vault / "removed.md").write_text("remove me")
        assert run_configured(vaults, index, server, "index").returncode == 0
        assert len(server.inputs) == sent + 3  # changed and two new notes
        (vault / "removed.md").unlink()
        sent = len(server.inputs)
        assert run_configured(vaults, index, server, "index").returncode == 0
        assert len(server.inputs) == sent
        assert "A volcano outside" not in "\\n".join(server.inputs)
        remaining = run_configured(vaults, index, server, "search", "remove", "--json")
        assert remaining.returncode == 0, remaining.stderr
        assert "removed.md" not in {row["path"] for row in json.loads(remaining.stdout)}

        server.fail_next = True
        (vault / "changed.md").write_text("An orchid failed update.")
        failed = run_configured(vaults, index, server, "index")
        assert failed.returncode != 0
        (vault / "changed.md").unlink()
        server.fail_next = False
        current = run_configured(vaults, index, server, "search", "volcano", "--json")
        assert current.returncode == 0, current.stderr
        assert "base.md" in {row["path"] for row in json.loads(current.stdout)}

        changed_model = run_configured(
            vaults, index, server, "search", "orchid", model="different-model"
        )
        assert changed_model.returncode != 0 and "index --full" in changed_model.stderr
        delta_model = run_configured(
            vaults, index, server, "index", model="different-model"
        )
        assert delta_model.returncode != 0 and "index --full" in delta_model.stderr
        before_rebuild = len(server.inputs)
        rebuilt = run_configured(
            vaults, index, server, "index", "--full", model="different-model"
        )
        assert rebuilt.returncode == 0, rebuilt.stderr
        assert len(server.inputs) == before_rebuild + 2
        searched = run_configured(
            vaults, index, server, "search", "orchid", "--json", model="different-model"
        )
        assert searched.returncode == 0, searched.stderr
    finally:
        server.shutdown()
        server.server_close()


def test_excluded_path_patterns_skip_and_drop_generated_pages(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Lists").mkdir(parents=True)
    (vault / "Lists" / "_index.md").write_text("Orchid list page.")
    (vault / "Lists" / "import-2026.md").write_text("Orchid import page.")
    (vault / "Lists" / "orchid-care.md").write_text("Orchid care note.")
    (vault / "_index.md").write_text("Orchid root note named like a list page.")
    server = start_server()
    index = tmp_path / "index"
    vaults = {"one": vault}
    patterns = "Lists/_index.md, Lists/import-*.md"
    try:
        assert run_configured(vaults, index, server, "index").returncode == 0
        result = run_configured(
            vaults, index, server, "search", "orchid", "--json", excluded_paths=patterns
        )
        assert result.returncode == 0, result.stderr
        assert {row["path"] for row in json.loads(result.stdout)} == {
            "Lists/orchid-care.md",
            "_index.md",
        }
        sent = len(server.inputs)
        (vault / "Lists" / "import-2027.md").write_text("Orchid newer import page.")
        assert (
            run_configured(
                vaults, index, server, "index", excluded_paths=patterns
            ).returncode
            == 0
        )
        assert len(server.inputs) == sent
    finally:
        server.shutdown()
        server.server_close()


def test_interrupted_catch_up_keeps_finished_notes(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "first.md").write_text("An orchid.")
    server = start_server()
    index = tmp_path / "index"
    vaults = {"one": vault}
    try:
        assert run_configured(vaults, index, server, "index").returncode == 0
        for number in range(200):
            (vault / f"note-{number:03}.md").write_text(f"Volcano note {number}.")
        server.fail_after = 5  # requests of 16 chunks; commits happen every 64
        failed = run_configured(vaults, index, server, "index")
        assert failed.returncode != 0
        server.fail_after = None
        sent = len(server.inputs)
        resumed = run_configured(vaults, index, server, "index")
        assert resumed.returncode == 0, resumed.stderr
        assert len(server.inputs) - sent == 200 - 64
        found = run_configured(
            vaults, index, server, "search", "volcano", "--json", "--limit", "300"
        )
        paths = {row["path"] for row in json.loads(found.stdout)}
        assert {f"note-{number:03}.md" for number in range(200)} <= paths
    finally:
        server.shutdown()
        server.server_close()


def test_concurrent_searches_keep_index_consistent(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "one.md").write_text("An orchid.")
    server = start_server()
    try:
        env = os.environ | {
            "VOICE_VAULTS": json.dumps({"one": str(vault)}),
            "VOICE_SEARCH_INDEX_DIR": str(tmp_path / "index"),
            "VOICE_EMBEDDING_SERVER": f"http://127.0.0.1:{server.server_port}",
            "VOICE_EMBEDDING_MODEL": "test-embedding-model",
        }
        args = [
            sys.executable,
            "-m",
            "voice_note_intake.vault_search",
            "search",
            "orchid",
            "--json",
        ]
        first = subprocess.Popen(
            args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        second = subprocess.Popen(
            args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        first_out, first_err = first.communicate(timeout=30)
        second_out, second_err = second.communicate(timeout=30)
        assert first.returncode == 0, first_err
        assert second.returncode == 0, second_err
        assert json.loads(first_out)[0]["path"] == "one.md"
        assert json.loads(second_out)[0]["path"] == "one.md"
    finally:
        server.shutdown()
        server.server_close()


def test_exact_words_are_found_when_meaning_does_not_match(tmp_path):
    vault = tmp_path / "vault"
    (vault / "work").mkdir(parents=True)
    # The test embedding knows only "orchid" and "volcano", so ctx_parent and
    # the other words below carry no meaning signal at all.
    for number in range(5):
        (vault / f"orchid-{number}.md").write_text("Orchid. Parent of a ctx.")
    (vault / "settings.md").write_text("Set ctx_parent before starting.")
    (vault / "work" / "other.md").write_text("Orchid parents are listed here.")
    server = start_server()
    index = tmp_path / "index"
    vaults = {"one": vault}

    def paths(*args):
        result = run_configured(vaults, index, server, "search", "--json", *args)
        assert result.returncode == 0, result.stderr
        return [row["path"] for row in json.loads(result.stdout)]

    try:
        assert paths("ctx_parent")[0] == "settings.md"
        assert paths("CTX_PARENT")[0] == "settings.md"
        assert paths("where is ctx_parent used?")[0] == "settings.md"
        assert paths("ctx_parent", "--kind", "work") == ["work/other.md"]
        for odd in ('"', "ctx_parent AND (", "*", "_", "-ctx_parent", 'a "b', "  "):
            assert len(paths("--", odd)) == 7

        # Edits and deletions leave no stale words behind.
        (vault / "settings.md").write_text("Nothing here now.")
        (vault / "moved.md").write_text("Set ctx_parent before starting.")
        assert paths("ctx_parent")[0] == "moved.md"
        (vault / "moved.md").unlink()
        assert "moved.md" not in paths("ctx_parent")
        with sqlite3.connect(index / "index.sqlite3") as db:
            db.execute(
                "INSERT INTO passage_words(passage_words, rank) VALUES ('integrity-check', 1)"
            )
    finally:
        server.shutdown()
        server.server_close()


def test_index_from_an_earlier_release_gains_keywords_without_embedding(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "flower.md").write_text("An orchid.")
    (vault / "settings.md").write_text("Set ctx_parent before starting.")
    server = start_server()
    index = tmp_path / "index"
    vaults = {"one": vault}
    try:
        assert run_configured(vaults, index, server, "index").returncode == 0
        with sqlite3.connect(index / "index.sqlite3") as db:
            db.execute("DROP TRIGGER passage_words_insert")
            db.execute("DROP TRIGGER passage_words_delete")
            db.execute("DROP TABLE passage_words")
        sent = len(server.inputs)
        result = run_configured(vaults, index, server, "search", "ctx_parent", "--json")
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)[0]["path"] == "settings.md"
        assert len(server.inputs) == sent + 1  # only the query
        assert run_configured(vaults, index, server, "index", "--full").returncode == 0
        result = run_configured(vaults, index, server, "search", "ctx_parent", "--json")
        assert json.loads(result.stdout)[0]["path"] == "settings.md"
    finally:
        server.shutdown()
        server.server_close()


def test_settings_require_embedding_model(tmp_path, monkeypatch):
    from voice_note_intake.vault_search import _settings

    monkeypatch.setenv("VOICE_VAULTS", json.dumps({"notes": str(tmp_path)}))
    monkeypatch.delenv("VOICE_EMBEDDING_MODEL", raising=False)
    with pytest.raises(ValueError, match="VOICE_EMBEDDING_MODEL is required"):
        _settings()
    monkeypatch.setenv("VOICE_EMBEDDING_MODEL", "  ")
    with pytest.raises(ValueError, match="VOICE_EMBEDDING_MODEL is required"):
        _settings()


def test_settings_explain_missing_vault_configuration(monkeypatch):
    from voice_note_intake.vault_search import _settings

    monkeypatch.setenv("VOICE_EMBEDDING_MODEL", "test-embedding-model")
    monkeypatch.delenv("VOICE_VAULTS", raising=False)
    monkeypatch.delenv("VOICE_VAULT_DIR", raising=False)
    with pytest.raises(ValueError, match="VOICE_VAULTS"):
        _settings()


def test_hidden_files_and_folders_are_not_indexed(tmp_path):
    vault = tmp_path / "vault"
    for hidden in (".obsidian", ".trash", "notes/.cache"):
        (vault / hidden).mkdir(parents=True)
        (vault / hidden / "secret.md").write_text("An orchid in a hidden folder.")
    (vault / ".draft.md").write_text("An orchid in a hidden file.")
    (vault / "notes" / "visible.md").write_text("An orchid you can see.")
    server = start_server()
    try:
        result = run_configured(
            {"notes": vault}, tmp_path / "index", server, "search", "orchid", "--json"
        )
        assert result.returncode == 0, result.stderr
        assert [row["path"] for row in json.loads(result.stdout)] == [
            "notes/visible.md"
        ]
        assert not any("hidden" in text for text in server.inputs)
    finally:
        server.shutdown()
        server.server_close()
