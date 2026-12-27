from __future__ import annotations

import argparse
import array
import fcntl
import fnmatch
import hashlib
import json
import os
import re
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

CHUNK_CHARS = 3000
FORMAT_VERSION = 2
DELTA_COMMIT_CHUNKS = 64
# Added to cosine similarity in proportion to a passage's keyword (BM25) score,
# relative to the best keyword match for the query. Large enough for an exact
# name to win, small enough that common words do not outrank meaning.
KEYWORD_WEIGHT = 0.3
DEFAULT_QUERY_PREFIX = "task: search result | query: "
DEFAULT_DOCUMENT_PREFIX = "title: {title} | text: "
Config = tuple[
    list[tuple[str, Path]], Path, str, str, str, str, set[str], tuple[str, ...]
]


def _settings() -> Config:
    raw_vaults = os.environ.get("VOICE_VAULTS")
    if raw_vaults:
        configured = json.loads(raw_vaults)
        if not isinstance(configured, dict) or not configured:
            raise ValueError(
                "VOICE_VAULTS must be a non-empty JSON object of names to paths"
            )
        if any(
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(path, str)
            or not path.strip()
            for name, path in configured.items()
        ):
            raise ValueError("VOICE_VAULTS must map non-empty names to paths")
        vaults = [(name, Path(path).expanduser()) for name, path in configured.items()]
    else:
        vault_dir = os.environ.get("VOICE_VAULT_DIR")
        if not vault_dir or not vault_dir.strip():
            raise ValueError(
                "set VOICE_VAULTS (or VOICE_VAULT_DIR) to the vaults to search"
            )
        vaults = [("vault", Path(vault_dir).expanduser())]
    if len({name for name, _ in vaults}) != len(vaults):
        raise ValueError("vault names must be unique")
    index = Path(
        os.environ.get(
            "VOICE_SEARCH_INDEX_DIR",
            str(
                Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
                / "voice-vault-search"
            ),
        )
    ).expanduser()
    server = os.environ.get("VOICE_EMBEDDING_SERVER", "http://127.0.0.1:8080").rstrip(
        "/"
    )
    model = os.environ.get("VOICE_EMBEDDING_MODEL", "").strip()
    if not model:
        raise ValueError(
            "VOICE_EMBEDDING_MODEL is required: set it to the embedding model name your server expects"
        )
    query_prefix = os.environ.get("VOICE_SEARCH_QUERY_PREFIX", DEFAULT_QUERY_PREFIX)
    document_prefix = os.environ.get(
        "VOICE_SEARCH_DOCUMENT_PREFIX", DEFAULT_DOCUMENT_PREFIX
    )
    excluded = {
        name.strip()
        for name in os.environ.get("VOICE_SEARCH_EXCLUDED_FOLDERS", "").split(",")
        if name.strip()
    }
    excluded_paths = tuple(
        pattern.strip()
        for pattern in os.environ.get("VOICE_SEARCH_EXCLUDED_PATHS", "").split(",")
        if pattern.strip()
    )
    resolved_index = index.resolve()
    if any(
        resolved_index == root.resolve()
        or resolved_index.is_relative_to(root.resolve())
        for _, root in vaults
    ):
        raise ValueError(
            "VOICE_SEARCH_INDEX_DIR must be outside every configured vault"
        )
    return (
        vaults,
        index,
        server,
        model,
        query_prefix,
        document_prefix,
        excluded,
        excluded_paths,
    )


def _chunks(text: str) -> list[str]:
    result = []
    start = 0
    while start < len(text):
        end = min(start + CHUNK_CHARS, len(text))
        if end < len(text):
            boundary = max(text.rfind(" ", start, end), text.rfind("\n", start, end))
            if boundary > start:
                end = boundary + 1
        result.append(text[start:end])
        start = end
    return result or [""]


def _document_text(path: Path, source: str) -> str:
    title = path.stem
    source = source.lstrip("\ufeff").replace("\r\n", "\n")
    frontmatter = re.match(r"\A---\n(.*?)\n---\n", source, re.S)
    tags = ""
    if frontmatter:
        for line in frontmatter.group(1).splitlines():
            key, sep, value = line.partition(":")
            if sep and key.strip() == "title" and value.strip():
                title = value.strip().strip("\"'")
            elif sep and key.strip() == "tags":
                tags = value.strip()
        source = source[frontmatter.end() :]
    return f"title: {title}\ntags: {tags}\n\n{source}"


def _embed(server: str, model: str, inputs: list[str]) -> list[list[float]]:
    url = server + "/v1/embeddings"
    payload = json.dumps({"model": model, "input": inputs}).encode()
    request = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    if api_key := os.environ.get("VOICE_EMBEDDING_API_KEY", "").strip():
        # Unredirected, so a redirect cannot carry the key to another host.
        request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
    except (OSError, urllib.error.URLError, json.JSONDecodeError, TimeoutError) as exc:
        raise RuntimeError(f"embedding server {server}: {exc}") from exc
    try:
        rows = sorted(data["data"], key=lambda row: row["index"])
        vectors = [row["embedding"] for row in rows]
        if len(vectors) != len(inputs) or any(
            not isinstance(vector, list) for vector in vectors
        ):
            raise ValueError("unexpected embedding response")
        return vectors
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(
            f"embedding server {server}: invalid response: {exc}"
        ) from exc


def _connect(index_dir: Path) -> sqlite3.Connection:
    index_dir.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(index_dir / "index.sqlite3", timeout=30)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS notes (note_id TEXT PRIMARY KEY, vault TEXT NOT NULL, path TEXT NOT NULL, kind TEXT, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, digest TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS chunks (note_id TEXT NOT NULL REFERENCES notes(note_id) ON DELETE CASCADE, position INTEGER NOT NULL, passage TEXT NOT NULL, vector BLOB NOT NULL, PRIMARY KEY(note_id, position));
    """)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def _ensure_keyword_index(db: sqlite3.Connection) -> None:
    """Create the full-text index over stored passages, filling it from them.

    Triggers keep it current, including for writes by releases that predate it.
    """
    if db.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'passage_words'"
    ).fetchone():
        return
    db.execute("BEGIN IMMEDIATE")
    db.execute(
        "CREATE VIRTUAL TABLE passage_words USING fts5(passage, content='chunks', tokenize='porter unicode61')"
    )
    db.execute("""
        CREATE TRIGGER passage_words_insert AFTER INSERT ON chunks BEGIN
            INSERT INTO passage_words(rowid, passage) VALUES (new.rowid, new.passage);
        END
    """)
    db.execute("""
        CREATE TRIGGER passage_words_delete AFTER DELETE ON chunks BEGIN
            INSERT INTO passage_words(passage_words, rowid, passage) VALUES ('delete', old.rowid, old.passage);
        END
    """)
    db.execute("INSERT INTO passage_words(passage_words) VALUES ('rebuild')")
    db.commit()


def _keyword_scores(db: sqlite3.Connection, query: str) -> dict[int, float]:
    """BM25 score (higher is better) by chunk rowid, for passages sharing a word."""
    # Quoting makes each term a phrase, so `ctx_parent` matches as a unit and
    # nothing the user types is read as full-text query syntax.
    terms = [
        '"' + term.replace('"', '""') + '"'
        for term in query.split()
        if any(character.isalnum() for character in term)
    ]
    if not terms:
        return {}
    return {
        rowid: -rank
        for rowid, rank in db.execute(
            "SELECT rowid, bm25(passage_words) FROM passage_words WHERE passage_words MATCH ?",
            (" OR ".join(terms),),
        )
    }


def _sync(config: Config, full: bool = False) -> None:
    vaults, index_dir, server, model, _, document_prefix, excluded, excluded_paths = (
        config
    )
    index_dir.mkdir(parents=True, exist_ok=True)
    with (index_dir / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        db = _connect(index_dir)
        try:
            metadata = dict(db.execute("SELECT key, value FROM metadata"))
            columns = {row[1] for row in db.execute("PRAGMA table_info(notes)")}
            # Indexes written before notes had a note_id use an older schema;
            # `index --full` replaces it. Kept so existing indexes keep working.
            legacy_schema = "note_id" not in columns
            if not legacy_schema:
                _ensure_keyword_index(db)
            if full:
                metadata = {}
            if metadata and (
                metadata.get("model") != model
                or metadata.get("format") != str(FORMAT_VERSION)
            ):
                raise RuntimeError(
                    "search index model or format changed; run index --full"
                )
            old = (
                {}
                if full or legacy_schema
                else {
                    row[0]: row[1:]
                    for row in db.execute(
                        "SELECT note_id, size, mtime_ns, digest FROM notes"
                    )
                }
            )
            found: dict[str, tuple[int, int, str]] = {}
            to_embed: list[
                tuple[str, str, str, str | None, int, int, str, list[str]]
            ] = []
            for vault_name, vault_root in vaults:
                vault = vault_root.resolve()
                for directory, dirs, files in os.walk(vault, followlinks=False):
                    dirs[:] = [
                        name
                        for name in dirs
                        if not name.startswith(".")
                        and not (Path(directory) / name).is_symlink()
                    ]
                    for filename in files:
                        path = Path(directory) / filename
                        if (
                            filename.startswith(".")
                            or path.suffix.lower() != ".md"
                            or path.is_symlink()
                            or not path.is_file()
                        ):
                            continue
                        rel = path.relative_to(vault).as_posix()
                        parts = Path(rel).parts
                        if len(parts) > 1 and parts[0] in excluded:
                            continue
                        if any(fnmatch.fnmatchcase(rel, p) for p in excluded_paths):
                            continue
                        stat = path.stat()
                        data = path.read_bytes()
                        digest = hashlib.sha256(data).hexdigest()
                        note_id = json.dumps(
                            [vault_name, rel], ensure_ascii=False, separators=(",", ":")
                        )
                        record = (stat.st_size, stat.st_mtime_ns, digest)
                        found[note_id] = record
                        if old.get(note_id) != record:
                            passages = _chunks(
                                _document_text(
                                    path, data.decode("utf-8", errors="replace")
                                )
                            )
                            kind = parts[0] if len(parts) > 1 else None
                            to_embed.append(
                                (note_id, vault_name, rel, kind, *record, passages)
                            )
            stored_dimension = metadata.get("dimensions")

            def embed_entries(entries: list) -> list[list[float]]:
                pending = [
                    (entry, passage) for entry in entries for passage in entry[7]
                ]
                vectors: list[list[float]] = []
                for offset in range(0, len(pending), 16):
                    batch = pending[offset : offset + 16]
                    vectors.extend(
                        _embed(
                            server,
                            model,
                            [
                                document_prefix.format(title=Path(item[0][2]).stem)
                                + item[1]
                                for item in batch
                            ],
                        )
                    )
                if (
                    stored_dimension
                    and vectors
                    and stored_dimension != str(len(vectors[0]))
                ):
                    raise RuntimeError("embedding dimensions changed; run index --full")
                return vectors

            if not full and not legacy_schema and metadata:
                # Delta catch-up: commit every few notes so an interrupted run
                # keeps its progress; notes not reached yet keep their old entries.
                db.execute("BEGIN IMMEDIATE")
                for note_id in old.keys() - found.keys():
                    db.execute("DELETE FROM notes WHERE note_id=?", (note_id,))
                db.commit()
                group: list = []
                group_chunks = 0
                for position, entry in enumerate(to_embed):
                    group.append(entry)
                    group_chunks += len(entry[7])
                    if (
                        group_chunks < DELTA_COMMIT_CHUNKS
                        and position < len(to_embed) - 1
                    ):
                        continue
                    vectors = embed_entries(group)
                    db.execute("BEGIN IMMEDIATE")
                    _store_notes(db, group, vectors)
                    db.commit()
                    group, group_chunks = [], 0
                return
            vectors = embed_entries(to_embed)
            dimension = len(vectors[0]) if vectors else None
            db.execute("BEGIN IMMEDIATE")
            if full and not legacy_schema:
                db.execute("DELETE FROM chunks")
                db.execute("DELETE FROM notes")
                db.execute("DELETE FROM metadata")
            if full and legacy_schema:
                db.execute("DROP TABLE IF EXISTS chunks")
                db.execute("DROP TABLE IF EXISTS notes")
                db.execute("DROP TABLE IF EXISTS metadata")
                db.execute(
                    "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE notes (note_id TEXT PRIMARY KEY, vault TEXT NOT NULL, path TEXT NOT NULL, kind TEXT, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, digest TEXT NOT NULL)"
                )
                db.execute(
                    "CREATE TABLE chunks (note_id TEXT NOT NULL REFERENCES notes(note_id) ON DELETE CASCADE, position INTEGER NOT NULL, passage TEXT NOT NULL, vector BLOB NOT NULL, PRIMARY KEY(note_id, position))"
                )
            for note_id in old.keys() - found.keys():
                db.execute("DELETE FROM notes WHERE note_id=?", (note_id,))
            _store_notes(db, to_embed, vectors)
            db.execute("INSERT OR REPLACE INTO metadata VALUES ('model', ?)", (model,))
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES ('format', ?)",
                (str(FORMAT_VERSION),),
            )
            if dimension is not None:
                db.execute(
                    "INSERT OR REPLACE INTO metadata VALUES ('dimensions', ?)",
                    (str(dimension),),
                )
            db.commit()
            _ensure_keyword_index(db)
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()


def _store_notes(
    db: sqlite3.Connection, entries: list, vectors: list[list[float]]
) -> None:
    vector_i = 0
    for note_id, vault_name, rel, kind, size, mtime_ns, digest, passages in entries:
        db.execute("DELETE FROM notes WHERE note_id=?", (note_id,))
        db.execute(
            "INSERT INTO notes VALUES (?, ?, ?, ?, ?, ?, ?)",
            (note_id, vault_name, rel, kind, size, mtime_ns, digest),
        )
        for pos, passage in enumerate(passages):
            vector = array.array("f", vectors[vector_i])
            vector_i += 1
            db.execute(
                "INSERT INTO chunks VALUES (?, ?, ?, ?)",
                (note_id, pos, passage, vector.tobytes()),
            )


def search(
    query: str,
    limit: int,
    config: Config,
    kind: str | None = None,
    vault_filter: str | None = None,
) -> list[dict]:
    vaults, index_dir, server, model, query_prefix, _, _, _ = config
    _sync(config)
    names = {name for name, _ in vaults}
    if vault_filter is not None and vault_filter not in names:
        raise ValueError(
            f"unknown vault {vault_filter!r}; configured vaults: {', '.join(sorted(names))}"
        )
    query_vector = _embed(server, model, [query_prefix + query.strip()])[0]
    db = _connect(index_dir)
    try:
        metadata = dict(db.execute("SELECT key, value FROM metadata"))
        if metadata.get("dimensions") and metadata["dimensions"] != str(
            len(query_vector)
        ):
            raise RuntimeError("embedding dimensions changed; run index --full")
        sql = "SELECT n.path, n.vault, n.kind, c.passage, c.vector, c.rowid FROM notes n JOIN chunks c USING(note_id)"
        filters = []
        values = []
        if kind is not None:
            filters.append("n.kind = ?")
            values.append(kind)
        if vault_filter is not None:
            filters.append("n.vault = ?")
            values.append(vault_filter)
        if filters:
            sql += " WHERE " + " AND ".join(filters)
        grouped: dict[tuple[str, str], dict] = {}
        query_norm = sum(a * a for a in query_vector) ** 0.5
        # One read snapshot, so rowids in the scores and the rows agree.
        db.execute("BEGIN")
        keyword_scores = _keyword_scores(db, query)
        rows = db.execute(sql, values).fetchall()
        best_keyword = max((keyword_scores.get(row[5], 0.0) for row in rows), default=0)
        for path, vault, note_kind, passage, blob, rowid in rows:
            vector = array.array("f")
            vector.frombytes(blob)
            dot = sum(a * b for a, b in zip(query_vector, vector))
            vector_norm = sum(a * a for a in vector) ** 0.5
            score = (
                dot / (query_norm * vector_norm) if query_norm and vector_norm else 0.0
            )
            if best_keyword > 0:
                score += KEYWORD_WEIGHT * keyword_scores.get(rowid, 0.0) / best_keyword
            key = (vault, path)
            item = grouped.setdefault(
                key,
                {
                    "path": path,
                    "vault": vault,
                    "kind": note_kind,
                    "score": score,
                    "_passages": [],
                },
            )
            item["_passages"].append((score, passage))
            item["score"] = max(item["score"], score)
        ranked = []
        for item in grouped.values():
            matches = sorted(
                item.pop("_passages"), key=lambda match: match[0], reverse=True
            )
            item["passages"] = [passage for _, passage in matches[:3]]
            ranked.append(item)
        return sorted(ranked, key=lambda item: item["score"], reverse=True)[:limit]
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="voice-vault-search")
    subparsers = parser.add_subparsers(dest="operation", required=True)
    search_parser = subparsers.add_parser("search")
    search_parser.add_argument("query")
    search_parser.add_argument("--limit", type=int, default=10)
    search_parser.add_argument("--kind")
    search_parser.add_argument("--vault")
    search_parser.add_argument("--json", action="store_true")
    index_parser = subparsers.add_parser("index")
    index_parser.add_argument("--full", action="store_true")
    args = parser.parse_args(argv)
    try:
        config = _settings()
        if args.operation == "index":
            _sync(config, full=args.full)
            print("Index rebuilt." if args.full else "Index updated.")
            return 0
        if args.limit < 1:
            raise ValueError("--limit must be positive")
        results = search(args.query, args.limit, config, args.kind, args.vault)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(results, ensure_ascii=False))
    else:
        for result in results:
            kind_label = result["kind"] if result["kind"] is not None else "(root)"
            print(
                f"{result['vault']}\t{kind_label}\t{result['path']}\t{result['score']:.4f}"
            )
            for passage in result["passages"]:
                print(f"  {passage}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
