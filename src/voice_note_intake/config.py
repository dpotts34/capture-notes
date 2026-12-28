from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from urllib.parse import urlsplit


# The VAPID library rejects any other form of the subject, and then every push fails.
_WEB_PUSH_SUBJECT = re.compile(
    r"mailto:[^@\s]+@(localhost|[\w%-]+(\.[\w%-]+)+)|https://(localhost|[\w-]+(\.[\w-]+)+)",
    re.IGNORECASE,
)


def _env_path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default)).expanduser()


def _required(name: str) -> str:
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise ValueError(f"{name} is required")
    return value


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized not in {"true", "false", "1", "0", "yes", "no"}:
        raise ValueError(f"{name} must be a boolean")
    return normalized in {"true", "1", "yes"}


def _env_optional(name: str) -> str | None:
    return os.environ.get(name, "").strip() or None


def _request_format(name: str) -> str:
    value = _env_optional(name) or "llama.cpp"
    if value not in {"llama.cpp", "openai"}:
        raise ValueError(f"{name} must be llama.cpp or openai")
    return value


@dataclass(frozen=True, slots=True)
class Config:
    state_dir: Path
    archive_dir: Path
    vault_dir: Path
    inbox: Path
    bind_host: str
    bind_port: int
    asr_url: str
    llm_url: str
    llm_model: str
    llm_fallback_url: str | None
    llm_fallback_model: str | None
    llm_primary_timeout_seconds: float
    llm_fallback_timeout_seconds: float
    ntfy_url: str
    max_upload_bytes: int
    http_timeout_seconds: float
    max_retries: int
    require_nfs_mount: bool
    archive_max_bytes: int
    capture_retention_days: int = 30
    threads: Path = Path("Voice Threads")
    max_text_bytes: int = 1024 * 1024
    asr_model: str | None = None
    asr_api_key: str | None = field(default=None, repr=False)
    llm_api_key: str | None = field(default=None, repr=False)
    llm_request_format: str = "llama.cpp"
    llm_fallback_api_key: str | None = field(default=None, repr=False)
    llm_fallback_request_format: str = "llama.cpp"
    terms_file: Path | None = None
    page_fetch_url: str | None = None
    page_fetch_api_key: str | None = field(default=None, repr=False)
    page_fetch_timeout_seconds: float = 30
    vault_sync: bool = False
    vault_repo_dir: Path | None = None
    vault_remote: str | None = None
    vault_branch: str = "main"
    vault_git_ssh_key: Path | None = None
    capture_app_url: str = "http://127.0.0.1:8791"
    proposals_enabled: bool = True
    proposal_run_stale_seconds: int = 3600
    proposal_expiry_days: int = 14
    web_push_enabled: bool = False
    web_push_subject: str | None = None
    web_push_key_file: Path | None = None
    session_link_schemes: tuple[str, ...] = ()

    @property
    def web_push_key_path(self) -> Path:
        return self.web_push_key_file or self.state_dir / "web-push-vapid.pem"

    @classmethod
    def from_env(cls) -> "Config":
        sync = _env_bool("VOICE_VAULT_SYNC", False)
        repo = Path(_required("VOICE_VAULT_REPO_DIR")) if sync else None
        remote = _required("VOICE_VAULT_REMOTE") if sync else None
        inbox_raw = os.environ.get("VOICE_INBOX", "Voice Inbox")
        threads_raw = os.environ.get("VOICE_THREADS", "Voice Threads")
        inbox = Path(inbox_raw)
        threads = Path(threads_raw)
        for name, value, path in (
            ("VOICE_INBOX", inbox_raw, inbox),
            ("VOICE_THREADS", threads_raw, threads),
        ):
            parts = PurePath(value).parts
            if (
                path.is_absolute()
                or len(parts) != 1
                or value in {".", ".."}
                or any(part in {"", ".", ".."} for part in parts)
                or "\x00" in value
            ):
                raise ValueError(
                    f"{name} must be a single safe vault-relative folder name"
                )
        if inbox == threads:
            raise ValueError(
                "VOICE_INBOX and VOICE_THREADS must be different folder names"
            )
        try:
            retention_days = int(os.environ.get("VOICE_CAPTURE_RETENTION_DAYS", "30"))
        except ValueError as error:
            raise ValueError(
                "VOICE_CAPTURE_RETENTION_DAYS must be an integer"
            ) from error
        if retention_days < 1:
            raise ValueError("VOICE_CAPTURE_RETENTION_DAYS must be at least 1")
        session_link_schemes = tuple(
            dict.fromkeys(
                scheme.strip().lower().removesuffix(":")
                for scheme in os.environ.get("VOICE_SESSION_LINK_SCHEMES", "").split(
                    ","
                )
                if scheme.strip()
            )
        )
        for scheme in session_link_schemes:
            if not re.fullmatch(r"[a-z][a-z0-9+.-]*", scheme) or scheme in {
                "javascript",
                "data",
                "vbscript",
                "blob",
            }:
                raise ValueError(
                    "VOICE_SESSION_LINK_SCHEMES must list URL schemes such as myapp; "
                    f"{scheme!r} is not allowed"
                )
        try:
            proposal_run_stale_seconds = int(
                os.environ.get("VOICE_PROPOSAL_RUN_STALE_SECONDS", "3600")
            )
        except ValueError as error:
            raise ValueError(
                "VOICE_PROPOSAL_RUN_STALE_SECONDS must be an integer"
            ) from error
        if proposal_run_stale_seconds < 1:
            raise ValueError("VOICE_PROPOSAL_RUN_STALE_SECONDS must be at least 1")
        try:
            proposal_expiry_days = int(
                os.environ.get("VOICE_PROPOSAL_EXPIRY_DAYS", "14")
            )
        except ValueError as error:
            raise ValueError("VOICE_PROPOSAL_EXPIRY_DAYS must be an integer") from error
        if proposal_expiry_days < 1:
            raise ValueError("VOICE_PROPOSAL_EXPIRY_DAYS must be at least 1")
        page_fetch_timeout = float(
            os.environ.get("VOICE_PAGE_FETCH_TIMEOUT_SECONDS", "30")
        )
        if not 0 < page_fetch_timeout <= 240:
            raise ValueError("VOICE_PAGE_FETCH_TIMEOUT_SECONDS must be > 0 and <= 240")
        capture_app_url = os.environ.get(
            "VOICE_CAPTURE_APP_URL", "http://127.0.0.1:8791"
        ).rstrip("/")
        app_url = urlsplit(capture_app_url)
        if (
            app_url.scheme not in {"http", "https"}
            or not app_url.netloc
            or app_url.username is not None
            or app_url.password is not None
            or app_url.path not in {"", "/"}
            or app_url.query
            or app_url.fragment
        ):
            raise ValueError(
                "VOICE_CAPTURE_APP_URL must be an absolute HTTP(S) origin without credentials or a path"
            )
        web_push_enabled = _env_bool("VOICE_WEB_PUSH_ENABLED", False)
        web_push_subject = os.environ.get("VOICE_WEB_PUSH_SUBJECT", "").strip() or None
        if web_push_enabled:
            if web_push_subject is None:
                raise ValueError(
                    "VOICE_WEB_PUSH_SUBJECT is required when VOICE_WEB_PUSH_ENABLED is true"
                )
            if not _WEB_PUSH_SUBJECT.fullmatch(web_push_subject):
                raise ValueError(
                    "VOICE_WEB_PUSH_SUBJECT must be mailto:you@example.invalid "
                    "or https://example.invalid (host only: no port, path or slash)"
                )
        return cls(
            state_dir=_env_path(
                "VOICE_STATE_DIR", str(Path.home() / ".local/state/voice-note-intake")
            ),
            archive_dir=Path(_required("VOICE_ARCHIVE_DIR")).expanduser(),
            vault_dir=Path(_required("VOICE_VAULT_DIR")).expanduser(),
            inbox=inbox,
            threads=threads,
            bind_host=os.environ.get("VOICE_BIND_HOST", "127.0.0.1"),
            bind_port=int(os.environ.get("VOICE_BIND_PORT", "8791")),
            asr_url=_required("VOICE_ASR_URL"),
            asr_model=_env_optional("VOICE_ASR_MODEL"),
            asr_api_key=_env_optional("VOICE_ASR_API_KEY"),
            llm_url=_required("VOICE_LLM_URL"),
            llm_model=_required("VOICE_LLM_MODEL"),
            llm_api_key=_env_optional("VOICE_LLM_API_KEY"),
            llm_request_format=_request_format("VOICE_LLM_REQUEST_FORMAT"),
            llm_fallback_url=os.environ.get("VOICE_LLM_FALLBACK_URL") or None,
            llm_fallback_model=os.environ.get("VOICE_LLM_FALLBACK_MODEL") or None,
            llm_fallback_api_key=_env_optional("VOICE_LLM_FALLBACK_API_KEY"),
            llm_fallback_request_format=_request_format(
                "VOICE_LLM_FALLBACK_REQUEST_FORMAT"
            ),
            llm_primary_timeout_seconds=float(
                os.environ.get("VOICE_LLM_PRIMARY_TIMEOUT", "30")
            ),
            llm_fallback_timeout_seconds=float(
                os.environ.get("VOICE_LLM_FALLBACK_TIMEOUT", "180")
            ),
            ntfy_url=_required("VOICE_NTFY_URL"),
            max_upload_bytes=int(
                os.environ.get("VOICE_MAX_UPLOAD_BYTES", str(50 * 1024 * 1024))
            ),
            max_text_bytes=int(
                os.environ.get("VOICE_MAX_TEXT_BYTES", str(1024 * 1024))
            ),
            terms_file=Path(terms).expanduser()
            if (terms := _env_optional("VOICE_TERMS_FILE"))
            else None,
            page_fetch_url=os.environ.get("VOICE_PAGE_FETCH_URL", "").rstrip("/")
            or None,
            page_fetch_api_key=os.environ.get("VOICE_PAGE_FETCH_API_KEY") or None,
            page_fetch_timeout_seconds=page_fetch_timeout,
            http_timeout_seconds=float(os.environ.get("VOICE_HTTP_TIMEOUT", "30")),
            max_retries=int(os.environ.get("VOICE_MAX_RETRIES", "3")),
            require_nfs_mount=_env_bool("VOICE_REQUIRE_NFS_MOUNT", False),
            archive_max_bytes=int(
                os.environ.get("VOICE_ARCHIVE_MAX_BYTES", str(5 * 1024**3))
            ),
            capture_retention_days=retention_days,
            session_link_schemes=session_link_schemes,
            capture_app_url=capture_app_url,
            proposals_enabled=_env_bool("VOICE_PROPOSALS_ENABLED", True),
            proposal_run_stale_seconds=proposal_run_stale_seconds,
            proposal_expiry_days=proposal_expiry_days,
            web_push_enabled=web_push_enabled,
            web_push_subject=web_push_subject,
            web_push_key_file=Path(os.environ["VOICE_WEB_PUSH_KEY_FILE"]).expanduser()
            if os.environ.get("VOICE_WEB_PUSH_KEY_FILE")
            else None,
            vault_sync=sync,
            vault_repo_dir=repo,
            vault_remote=remote,
            vault_branch=os.environ.get("VOICE_VAULT_BRANCH", "main"),
            vault_git_ssh_key=Path(os.environ["VOICE_VAULT_GIT_SSH_KEY"])
            if sync and os.environ.get("VOICE_VAULT_GIT_SSH_KEY")
            else None,
        )
