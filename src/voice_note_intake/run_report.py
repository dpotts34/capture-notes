from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen


def _token_from_file(path: str) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("runner report token must be a regular file")
        with os.fdopen(fd, "r", encoding="ascii", closefd=False) as stream:
            token = stream.read().strip()
    finally:
        os.close(fd)
    if not token:
        raise ValueError("runner report token is empty")
    return token


def _write_status_file(path: str, status: str) -> None:
    target = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            stream.write(status)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Report a proposal run result to the local voice-note intake"
    )
    parser.add_argument("--status", choices=("done", "failed"), required=True)
    parser.add_argument("--result-note-path")
    parser.add_argument("--reason")
    args = parser.parse_args()
    try:
        report_url = os.environ["VOICE_RUNNER_REPORT_URL"]
        token_path = os.environ["VOICE_RUNNER_REPORT_TOKEN_FILE"]
        token = _token_from_file(token_path)
        payload = {"status": args.status}
        if args.status == "done":
            if not args.result_note_path:
                parser.error("--result-note-path is required when status is done")
            payload["result_note_path"] = args.result_note_path
        else:
            if not args.reason:
                parser.error("--reason is required when status is failed")
            payload["error"] = args.reason
        request = Request(
            report_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(request, timeout=15) as response:
            if response.status < 200 or response.status >= 300:
                raise RuntimeError(f"intake returned HTTP {response.status}")
            result = json.loads(response.read().decode("utf-8"))
        if not isinstance(result, dict) or result.get("status") not in {
            "done",
            "failed",
        }:
            raise ValueError("intake returned an invalid terminal run status")
        status_file = os.environ.get("VOICE_RUNNER_REPORT_STATUS_FILE")
        if status_file:
            _write_status_file(status_file, result["status"])
        sys.stdout.write(json.dumps(result))
        sys.stdout.write("\n")
    except (KeyError, OSError, UnicodeError, ValueError, RuntimeError) as error:
        parser.exit(1, f"proposal run report failed: {error}\n")


if __name__ == "__main__":
    main()
