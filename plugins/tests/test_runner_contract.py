from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from local_voice_proposer import AgentRunners
from test_hermes_runner import _enable_hermes
from test_omp_runner import MODELS, _configure_runner, _fake_tern_and_omp
from voice_note_intake.proposal_runs import ProposalRunError, ProposalRunner
from voice_note_intake.store import JobStore


def test_agent_runners_satisfy_the_apps_generic_runner_contract(
    tmp_path: Path, monkeypatch
):
    config, _vault, _state, _workdir = _configure_runner(tmp_path, monkeypatch)
    _fake_tern_and_omp(tmp_path, monkeypatch)
    _enable_hermes(tmp_path, monkeypatch, "http://127.0.0.1:1/route")
    service = ProposalRunner(config, None, None, AgentRunners(config), None)

    runners = service.capabilities()

    assert list(runners) == ["omp", "hermes"]
    assert runners["omp"]["label"] == "omp"
    assert runners["omp"]["available"] is True
    assert runners["omp"]["models"] == list(MODELS)
    assert runners["omp"]["default_model"] == "anthropic/claude-sonnet-5-6"
    assert runners["omp"]["default_effort"] == "medium"
    assert runners["hermes"] == {
        "label": "Hermes",
        "available": True,
        "models": [],
        "efforts": [],
        "default_model": None,
        "default_effort": None,
    }
    assert service.validate_options("omp", MODELS[1], "high") == (MODELS[1], "high")
    assert service.validate_options("hermes", None, None) == (None, None)
    with pytest.raises(ProposalRunError, match="model is not allowed"):
        service.validate_options("omp", "other/model", "high")
    with pytest.raises(ProposalRunError, match="no model choices"):
        service.validate_options("hermes", MODELS[0], None)


def test_remembered_choices_of_the_live_database_move_to_the_omp_runner(
    tmp_path: Path, monkeypatch
):
    config, _vault, _state, _workdir = _configure_runner(tmp_path, monkeypatch)
    _fake_tern_and_omp(tmp_path, monkeypatch)
    path = tmp_path / "jobs.sqlite3"
    JobStore(path)
    # The live database was created by the first release with runners, which kept
    # the last omp choice in a one-row table of its own.
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TABLE runner_preferences")
        db.execute("""
            CREATE TABLE proposal_preferences (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                omp_model TEXT NOT NULL,
                omp_effort TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)
        db.execute(
            "INSERT INTO proposal_preferences VALUES (1, ?, 'high', ?)",
            (MODELS[1], "2026-12-20T09:00:00+00:00"),
        )
        db.commit()

    migrated = JobStore(path)

    assert migrated.last_runner_options() == {
        "omp": {"model": MODELS[1], "effort": "high"}
    }
    assert set(migrated.last_runner_options()) <= set(
        AgentRunners(config).capabilities()
    )
    with closing(sqlite3.connect(path)) as db:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert "proposal_preferences" not in tables
    assert JobStore(path).last_runner_options() == migrated.last_runner_options()
