from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import posixpath
import shutil
import sqlite3
from urllib.parse import quote, unquote, urlsplit, urlunsplit


def _safe_folder(value: str, option: str) -> Path:
    path = Path(value)
    if (
        path.is_absolute()
        or len(path.parts) != 1
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise ValueError(f"{option} must be a single safe vault-relative folder name")
    return path


def _rewrite_target(target: str, source: str, destination: str) -> str:
    prefix, path = "", target
    if path.startswith("<") and path.endswith(">"):
        prefix, path = "<", path[1:-1]
        suffix = ">"
    else:
        suffix = ""
    decoded = unquote(path)
    if decoded == source or decoded.startswith(source + "/"):
        rewritten = destination + decoded[len(source) :]
        path = quote(rewritten, safe="/") if "%" in path else rewritten
    return prefix + path + suffix


def _rewrite_markdown_target(
    target: str, source: str, destination: str, base: str
) -> str:
    prefix, value = "", target
    if value.startswith("<") and value.endswith(">"):
        prefix, value = "<", value[1:-1]
        suffix = ">"
    else:
        suffix = ""
    url = urlsplit(value)
    if url.scheme or url.netloc:
        return target
    decoded_path = unquote(url.path)
    rooted = decoded_path.startswith("/")
    normalized = posixpath.normpath(
        decoded_path.lstrip("/") if rooted else posixpath.join(base, decoded_path)
    )
    if normalized != source and not normalized.startswith(source + "/"):
        return target
    rewritten_path = destination + normalized[len(source) :]
    if not rooted:
        rewritten_path = posixpath.relpath(rewritten_path, base or ".")
    if "%" in url.path:
        rewritten_path = quote(rewritten_path, safe="/")
    rewritten = urlunsplit(("", "", rewritten_path, url.query, url.fragment))
    return prefix + rewritten + suffix


def rewrite_links(
    text: str, source: str, destination: str, relative: Path = Path()
) -> str:
    def wiki(match: re.Match[str]) -> str:
        parts = match[1].split("|", 1)
        parts[0] = _rewrite_target(parts[0], source, destination)
        return "[[" + "|".join(parts) + "]]"

    def markdown(match: re.Match[str]) -> str:
        return (
            match[1]
            + _rewrite_markdown_target(
                match[2], source, destination, relative.parent.as_posix()
            )
            + match[3]
        )

    text = re.sub(r"\[\[([^\]]+)\]\]", wiki, text)
    return re.sub(r"(!?\[[^\]]*\]\()([^\)]+)(\))", markdown, text)


def _tree(root: Path) -> dict[str, bytes]:
    result = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in dirs:
            if (base / name).is_symlink():
                raise ValueError(f"folder contains a symlink: {base / name}")
        for name in files:
            path = base / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"folder contains a non-regular file: {path}")
            result[path.relative_to(root).as_posix()] = path.read_bytes()
    return result


def _add_form(text: str) -> str:
    match = re.match(r"\A---\n(.*?)\n(---|\.\.\.)(?:\n|$)", text, re.S)
    if not match or re.search(r"(?m)^form\s*:", match[1]):
        return text
    close = match.start(2)
    return text[:close] + "form: voice\n" + text[close:]


def migrate(
    vault: Path,
    database: Path,
    inbox_from: str,
    inbox_to: str,
    threads_from: str,
    threads_to: str,
    *,
    dry_run: bool = False,
) -> int:
    if not vault.is_absolute() or vault.resolve() != vault or not vault.is_dir():
        raise ValueError("vault must be an existing absolute canonical directory")
    inbox_source, inbox_target = (
        _safe_folder(inbox_from, "inbox source"),
        _safe_folder(inbox_to, "inbox target"),
    )
    threads_source, threads_target = (
        _safe_folder(threads_from, "threads source"),
        _safe_folder(threads_to, "threads target"),
    )
    moves = [(inbox_source, inbox_target), (threads_source, threads_target)]
    if inbox_target == threads_target:
        raise ValueError("inbox and threads targets must be different folders")
    if (
        inbox_source != inbox_target
        and threads_source != threads_target
        and (inbox_target == threads_source or threads_target == inbox_source)
    ):
        raise ValueError("folder migration source and target names must not overlap")
    for source, target in moves:
        if source == target:
            continue
        src, dst = vault / source, vault / target
        if src.is_symlink() or dst.is_symlink():
            raise ValueError("source and target folders must not be symlinks")
        if src.exists() and not src.is_dir():
            raise ValueError(f"source is not a directory: {source}")
        if dst.exists() and not dst.is_dir():
            raise ValueError(f"target is not a directory: {target}")
        if dst.exists() and src.exists() and _tree(src) != _tree(dst):
            raise ValueError(
                f"target folder already exists with different content: {target}"
            )
    if not database.is_file():
        raise ValueError(f"job database does not exist: {database}")
    connection = sqlite3.connect(database)
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(jobs)")}
        if "note_path" not in columns:
            raise ValueError("database jobs table has no note_path column")
        rows = connection.execute(
            "SELECT request_id, note_path FROM jobs WHERE note_path IS NOT NULL"
        ).fetchall()
        updates = []
        prefixes = [(str(src), str(dst)) for src, dst in moves if src != dst]
        for request_id, note_path in rows:
            updated = note_path
            for source, target in prefixes:
                if updated == source or updated.startswith(source + "/"):
                    updated = target + updated[len(source) :]
            if updated != note_path:
                updates.append((updated, request_id))
        markdown = []
        for current, dirs, files in os.walk(vault, followlinks=False):
            dirs[:] = [name for name in dirs if not (Path(current) / name).is_symlink()]
            for name in files:
                path = Path(current) / name
                if path.suffix.lower() != ".md" or path.is_symlink():
                    continue
                text = path.read_text(encoding="utf-8")
                changed = text
                for source, target in moves:
                    if source != target:
                        changed = rewrite_links(
                            changed,
                            source.as_posix(),
                            target.as_posix(),
                            path.relative_to(vault),
                        )
                if path.parent == vault / inbox_source:
                    changed = _add_form(changed)
                if changed != text:
                    markdown.append((path, changed))
        actions = (
            len(markdown)
            + len(updates)
            + sum(1 for src, dst in moves if src != dst and (vault / src).exists())
        )
        if dry_run:
            print(
                f"Would update {len(markdown)} Markdown files, {len(updates)} job paths, and move {actions - len(markdown) - len(updates)} folders."
            )
            return 0
        for path, text in markdown:
            path.write_text(text, encoding="utf-8")
        for source, target in moves:
            if source == target:
                continue
            src, dst = vault / source, vault / target
            if not src.exists():
                continue
            if dst.exists():
                for relative in _tree(src):
                    (src / relative).unlink()
                shutil.rmtree(src)
            else:
                src.rename(dst)
        with connection:
            connection.executemany(
                "UPDATE jobs SET note_path = ? WHERE request_id = ?", updates
            )
    finally:
        connection.close()
    print(f"Updated {len(markdown)} Markdown files and {len(updates)} job paths.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Move capture folders and rewrite vault links and job paths."
    )
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument(
        "--database", required=True, type=Path, help="job database path"
    )
    parser.add_argument("--inbox-from", default="Voice Inbox")
    parser.add_argument(
        "--inbox-to",
        default=os.environ.get("VOICE_INBOX"),
        help="new inbox folder (default: VOICE_INBOX; required if unset)",
    )
    parser.add_argument("--threads-from", default="Voice Threads")
    parser.add_argument(
        "--threads-to",
        default=os.environ.get("VOICE_THREADS"),
        help="new threads folder (default: VOICE_THREADS; required if unset)",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    for option, variable, target, source in (
        ("--inbox-to", "VOICE_INBOX", args.inbox_to, args.inbox_from),
        ("--threads-to", "VOICE_THREADS", args.threads_to, args.threads_from),
    ):
        if not target:
            parser.error(f"{option} is required unless {variable} is set")
        if target == source:
            parser.error(f"{option} must differ from the source folder {source!r}")
    try:
        return migrate(
            args.vault,
            args.database,
            args.inbox_from,
            args.inbox_to,
            args.threads_from,
            args.threads_to,
            dry_run=args.dry_run,
        )
    except (OSError, ValueError, sqlite3.Error, UnicodeError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
