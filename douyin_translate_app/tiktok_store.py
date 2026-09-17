from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
DEPLOY_DIR = PROJECT_ROOT / "deployment" / "cloudflare"
DATA_DIR = PROJECT_ROOT / "deployment" / "tiktok"
CREDENTIALS_FILE = DEPLOY_DIR / "tiktok_credentials.env"
TOKENS_FILE = DATA_DIR / "tokens.json"
JOBS_FILE = Path(os.getenv("TIKTOK_JOBS_FILE") or (DATA_DIR / "publish_jobs.json"))
OAUTH_STATES_FILE = DATA_DIR / "oauth_states.json"
STORE_LOCK = threading.RLock()


def _env_file_values(path: Path = CREDENTIALS_FILE) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return values
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


@dataclass(frozen=True)
class TikTokConfig:
    client_key: str
    client_secret: str
    redirect_uri: str
    scopes: str
    oauth_mode: str = "WEB"
    transfer_mode: str = "FILE_UPLOAD"
    media_base_url: str = "https://media.example.com/tiktok-media"
    media_signing_secret: str = ""

    @property
    def configured(self) -> bool:
        return bool(self.client_key and self.client_secret and self.redirect_uri)

    @property
    def use_pkce(self) -> bool:
        return self.oauth_mode == "DESKTOP"

    @classmethod
    def load(cls) -> "TikTokConfig":
        file_values = _env_file_values()

        def value(name: str, default: str = "") -> str:
            return os.getenv(name, file_values.get(name, default)).strip()

        client_secret = value("TIKTOK_CLIENT_SECRET")
        transfer_mode = value("TIKTOK_TRANSFER_MODE", "FILE_UPLOAD").upper()
        if transfer_mode not in {"FILE_UPLOAD", "PULL_FROM_URL"}:
            transfer_mode = "FILE_UPLOAD"
        redirect_uri = value(
            "TIKTOK_REDIRECT_URI",
            "http://127.0.0.1:8765/api/tiktok/oauth/callback",
        )
        oauth_mode = value("TIKTOK_OAUTH_MODE").upper()
        if oauth_mode not in {"WEB", "DESKTOP"}:
            oauth_mode = (
                "DESKTOP"
                if redirect_uri.startswith(("http://127.0.0.1:", "http://localhost:"))
                else "WEB"
            )
        return cls(
            client_key=value("TIKTOK_CLIENT_KEY"),
            client_secret=client_secret,
            redirect_uri=redirect_uri,
            scopes=value("TIKTOK_SCOPES", "user.info.basic,video.publish"),
            oauth_mode=oauth_mode,
            transfer_mode=transfer_mode,
            media_base_url=value(
                "TIKTOK_MEDIA_BASE_URL",
                "https://media.example.com/tiktok-media",
            ).rstrip("/"),
            media_signing_secret=value("TIKTOK_MEDIA_SIGNING_SECRET") or client_secret,
        )


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return default


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(value, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


def load_tokens() -> dict[str, Any]:
    with STORE_LOCK:
        value = _read_json(TOKENS_FILE, {})
        return value if isinstance(value, dict) else {}


def save_tokens(value: dict[str, Any]) -> None:
    with STORE_LOCK:
        _write_json(TOKENS_FILE, value)


def clear_tokens() -> None:
    with STORE_LOCK:
        try:
            TOKENS_FILE.unlink()
        except FileNotFoundError:
            pass


def _active_oauth_states(states: Any, now: int) -> dict[str, dict[str, Any]]:
    active: dict[str, dict[str, Any]] = {}
    if not isinstance(states, dict):
        return active
    for key, raw in states.items():
        if isinstance(raw, dict):
            try:
                expires = int(raw.get("expires") or 0)
            except (TypeError, ValueError):
                continue
            verifier = str(raw.get("code_verifier") or "")
        else:
            try:
                expires = int(raw or 0)
            except (TypeError, ValueError):
                continue
            verifier = ""
        if expires > now:
            active[str(key)] = {
                "expires": expires,
                "code_verifier": verifier,
            }
    return active


def create_oauth_state(
    state: str,
    *,
    code_verifier: str = "",
    lifetime_seconds: int = 600,
) -> None:
    now = int(time.time())
    with STORE_LOCK:
        states = _active_oauth_states(_read_json(OAUTH_STATES_FILE, {}), now)
        states[state] = {
            "expires": now + lifetime_seconds,
            "code_verifier": code_verifier,
        }
        _write_json(OAUTH_STATES_FILE, states)


def consume_oauth_context(state: str) -> dict[str, Any] | None:
    now = int(time.time())
    with STORE_LOCK:
        states = _active_oauth_states(_read_json(OAUTH_STATES_FILE, {}), now)
        context = states.pop(state, None)
        _write_json(OAUTH_STATES_FILE, states)
        return context


def consume_oauth_state(state: str) -> bool:
    """Compatibility wrapper for callers that only need CSRF validation."""
    return consume_oauth_context(state) is not None


def save_publish_job(video_id: str, job: dict[str, Any]) -> dict[str, Any]:
    with STORE_LOCK:
        jobs = _read_json(JOBS_FILE, {})
        if not isinstance(jobs, dict):
            jobs = {}
        current = jobs.get(video_id) if isinstance(jobs.get(video_id), dict) else {}
        current = {**current, **job, "video_id": video_id}
        jobs[video_id] = current
        _write_json(JOBS_FILE, jobs)
        return current


def load_publish_jobs() -> dict[str, dict[str, Any]]:
    """Read the small publish ledger once for workflow list/reconciliation."""
    with STORE_LOCK:
        jobs = _read_json(JOBS_FILE, {})
        return {
            str(video_id): dict(value)
            for video_id, value in jobs.items()
            if isinstance(value, dict)
        } if isinstance(jobs, dict) else {}


def load_publish_job(video_id: str) -> dict[str, Any]:
    return load_publish_jobs().get(video_id, {})
