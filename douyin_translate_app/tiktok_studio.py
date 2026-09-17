from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any


APP_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = APP_DIR.parent
STUDIO_DIR = PROJECT_ROOT / "deployment" / "tiktok_studio"
JOBS_DIR = STUDIO_DIR / "jobs"
PROFILE_DIR = STUDIO_DIR / "edge_profile"
ACTIVE_STATUSES = {
    "STARTING_BROWSER",
    "WAITING_FOR_LOGIN_OR_UPLOAD_PAGE",
    "VIDEO_SELECTED",
    "AWAITING_USER_CONFIRMATION",
}


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return default


def studio_health() -> dict[str, Any]:
    edge_paths = (
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    )
    edge = next((path for path in edge_paths if path.is_file()), None)
    try:
        import websocket  # noqa: F401

        websocket_ready = True
    except ImportError:
        websocket_ready = False
    return {
        "available": bool(edge and websocket_ready),
        "edge_path": str(edge or ""),
        "websocket_ready": websocket_ready,
        "profile_dir": str(PROFILE_DIR),
        "mode": "visible-browser-assisted",
    }


def _pid_alive(pid: Any) -> bool:
    try:
        numeric_pid = int(pid)
        if numeric_pid <= 0:
            return False
        os.kill(numeric_pid, 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _active_job() -> dict[str, Any]:
    if not JOBS_DIR.is_dir():
        return {}
    candidates = sorted(JOBS_DIR.glob("*.json"), key=lambda path: path.stat().st_mtime, reverse=True)
    for path in candidates[:20]:
        value = _read_json(path, {})
        if (
            isinstance(value, dict)
            and value.get("status") in ACTIVE_STATUSES
            and _pid_alive(value.get("worker_pid"))
        ):
            return value
    return {}


def launch_studio_assist(
    *,
    video_id: str,
    video_path: Path,
    caption: str,
    visibility: str,
    music_query: str = "",
    music_title: str = "",
    music_artist: str = "",
) -> dict[str, Any]:
    health = studio_health()
    if not health["available"]:
        raise RuntimeError("本机缺少 Microsoft Edge 或浏览器控制组件")
    if visibility not in {"everyone", "self_only"}:
        raise ValueError("公开范围参数无效")
    if not video_path.is_file():
        raise FileNotFoundError("英文成片不存在")

    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    active = _active_job()
    if active:
        raise RuntimeError("已有 TikTok Studio 辅助发布窗口正在运行，请先完成或关闭该窗口")
    job_id = uuid.uuid4().hex
    job_path = JOBS_DIR / f"{job_id}.json"
    job = {
        "job_id": job_id,
        "video_id": video_id,
        "video_path": str(video_path),
        "caption": caption,
        "visibility": visibility,
        "music_query": str(music_query or "").strip()[:240],
        "music_title": str(music_title or "").strip()[:160],
        "music_artist": str(music_artist or "").strip()[:160],
        "status": "STARTING_BROWSER",
        "message": "正在启动 TikTok Studio 浏览器…",
        "created_at": int(time.time()),
        "updated_at": int(time.time()),
    }
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")

    log_path = JOBS_DIR / f"{job_id}.log"
    log_stream = log_path.open("a", encoding="utf-8")
    command = [
        sys.executable,
        "-m",
        "douyin_translate_app.tiktok_studio_worker",
        "--job",
        str(job_path),
        "--profile",
        str(PROFILE_DIR),
        "--edge",
        str(health["edge_path"]),
    ]
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    process = subprocess.Popen(
        command,
        cwd=str(PROJECT_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=log_stream,
        stderr=log_stream,
        creationflags=flags,
        close_fds=True,
    )
    log_stream.close()
    job["worker_pid"] = process.pid
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    return {key: value for key, value in job.items() if key not in {"video_path", "caption"}}


def studio_job(job_id: str) -> dict[str, Any]:
    if not job_id or any(character not in "0123456789abcdef" for character in job_id.lower()):
        return {}
    path = JOBS_DIR / f"{job_id}.json"
    value = _read_json(path, {})
    if not isinstance(value, dict):
        return {}
    return {key: item for key, item in value.items() if key not in {"video_path", "caption"}}
