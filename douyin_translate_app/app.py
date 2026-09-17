from __future__ import annotations

import os
import json
import base64
import hashlib
import hmac
import html
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Literal
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
import requests

from .bgm import (
    MAX_BGM_UPLOAD_BYTES,
    delete_bgm_track,
    get_bgm_track,
    list_bgm_tracks,
    match_bgm_tracks,
    mix_bgm_into_video,
    resolve_mixed_variant,
    save_bgm_upload,
    select_bgm_track,
)
from .content_store import (
    default_library_root,
    delete_douyin_item,
    discover_douyin_items,
    save_translation,
    save_workflow_status,
    set_library_root,
)
from .douyin_capture import capture_douyin_video
from .job_store import WorkflowJobStore
from .tiktok_client import (
    TikTokAPIError,
    active_tokens,
    authorization_url,
    creator_info as query_creator_info,
    exchange_code,
    fetch_publish_status,
    generate_pkce_verifier,
    initialize_direct_post,
    initialize_direct_post_from_url,
    revoke as revoke_tiktok,
    upload_video,
    user_info as query_user_info,
    utf16_length,
)
from .tiktok_store import (
    TikTokConfig,
    clear_tokens,
    consume_oauth_context,
    create_oauth_state,
    load_publish_job,
    load_publish_jobs,
    load_tokens,
    save_publish_job,
)
from .tiktok_studio import launch_studio_assist, studio_health, studio_job
from .translator import translate_item, translation_health
from .us_music import (
    ai_music_health,
    load_us_hot_songs,
    recommend_us_hot_songs,
    search_us_hot_songs,
)
from .video_dubber import create_dubbed_video, probe_video_duration, video_pipeline_health
from .workflow import NoSpeechDetected, WorkflowServices, run_workflow


APP_DIR = Path(__file__).resolve().parent
INDEX_HTML = APP_DIR / "templates" / "index.html"
STUDIO_V2_HTML = APP_DIR / "templates" / "studio_v2.html"
STATIC_DIR = APP_DIR / "static"
STUDIO_CSS = STATIC_DIR / "studio.css"
STUDIO_JS = STATIC_DIR / "studio.js"
LANDING_HTML = APP_DIR / "templates" / "landing.html"
PRIVACY_HTML = APP_DIR / "templates" / "privacy.html"
TERMS_HTML = APP_DIR / "templates" / "terms.html"
VERIFICATION_DIR = APP_DIR / "verification"
TIKTOK_VERIFICATION_FILE = re.compile(r"^tiktok[A-Za-z0-9_-]+\.txt$")
DUB_LOCK = threading.Lock()
DUB_JOBS_LOCK = threading.RLock()
DUB_JOBS: dict[str, dict[str, Any]] = {}
CAPTURE_LOCK = threading.Lock()
CAPTURE_JOBS_LOCK = threading.RLock()
CAPTURE_JOBS: dict[str, dict[str, Any]] = {}
PUBLISH_LOCK = threading.Lock()
PUBLISH_RECONCILE_LOCK = threading.Lock()
COMPLETED_RETENTION_LOCK = threading.Lock()
PUBLISH_RECONCILE_AT: dict[str, float] = {}
COMPLETED_RETENTION_LIMIT = 20
SANDBOX_AUTO_PUBLISH_JOBS_LOCK = threading.RLock()
SANDBOX_AUTO_PUBLISH_JOBS: dict[str, dict[str, Any]] = {}
LIBRARY_CACHE_LOCK = threading.RLock()
LIBRARY_CACHE_TTL_SECONDS = 30.0
LIBRARY_CACHE_ROOT = ""
LIBRARY_CACHE_AT = 0.0
LIBRARY_CACHE_ITEMS: list[Any] = []
ITEM_LOCKS_GUARD = threading.Lock()
ITEM_LOCKS: dict[str, threading.Lock] = {}
DEFAULT_TRANSLATE_WORKERS = max(1, min(6, int(os.getenv("TRANSLATE_WORKERS", "3"))))
TRANSLATION_JOBS_LOCK = threading.RLock()
TRANSLATION_JOBS: dict[str, dict[str, Any]] = {}
app = FastAPI(title="视频翻译工作台", version="1.9.9")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
WORKFLOW_DB_PATH = Path(
    os.getenv("WORKFLOW_DB_PATH") or (APP_DIR.parent / "workflow_jobs.sqlite3")
)
WORKFLOW_STORE = WorkflowJobStore(WORKFLOW_DB_PATH)
WORKFLOW_STORE.mark_running_interrupted()


def _invalidate_library_cache() -> None:
    global LIBRARY_CACHE_ROOT, LIBRARY_CACHE_AT, LIBRARY_CACHE_ITEMS
    with LIBRARY_CACHE_LOCK:
        LIBRARY_CACHE_ROOT = ""
        LIBRARY_CACHE_AT = 0.0
        LIBRARY_CACHE_ITEMS = []


def _library_items(*, force: bool = False, root: Path | None = None) -> list[Any]:
    """Share one directory scan across list, health and every media request."""
    global LIBRARY_CACHE_ROOT, LIBRARY_CACHE_AT, LIBRARY_CACHE_ITEMS
    selected_root = (root or default_library_root()).resolve()
    root_key = str(selected_root)
    now = time.monotonic()
    with LIBRARY_CACHE_LOCK:
        cache_fresh = (
            not force
            and LIBRARY_CACHE_ROOT == root_key
            and now - LIBRARY_CACHE_AT < LIBRARY_CACHE_TTL_SECONDS
        )
        if cache_fresh:
            return LIBRARY_CACHE_ITEMS
        values = discover_douyin_items(selected_root)
        LIBRARY_CACHE_ROOT = root_key
        LIBRARY_CACHE_AT = time.monotonic()
        LIBRARY_CACHE_ITEMS = values
        return values


def _library_item(video_id: str, *, force: bool = False) -> Any | None:
    wanted = str(video_id)
    return next((item for item in _library_items(force=force) if item.video_id == wanted), None)


def _item_lock(video_id: str) -> threading.Lock:
    key = str(video_id)
    with ITEM_LOCKS_GUARD:
        return ITEM_LOCKS.setdefault(key, threading.Lock())


def _admin_credentials() -> tuple[str, str]:
    return (
        os.getenv("STUDIO_ADMIN_USER", "admin").strip() or "admin",
        os.getenv("STUDIO_ADMIN_PASSWORD", ""),
    )


@app.middleware("http")
async def protect_studio(request: Request, call_next):
    path = request.url.path
    public_callback = path == "/api/tiktok/oauth/callback"
    if public_callback or not (path.startswith("/studio") or path.startswith("/api/")):
        return await call_next(request)

    expected_user, expected_password = _admin_credentials()
    if not expected_password:
        return PlainTextResponse(
            "管理后台尚未配置访问密码。",
            status_code=503,
        )

    authorization = request.headers.get("authorization", "")
    supplied_user = ""
    supplied_password = ""
    if authorization.lower().startswith("basic "):
        try:
            raw = base64.b64decode(authorization.split(" ", 1)[1]).decode("utf-8")
            supplied_user, supplied_password = raw.split(":", 1)
        except (ValueError, UnicodeDecodeError):
            pass

    valid = secrets.compare_digest(supplied_user, expected_user) and secrets.compare_digest(
        supplied_password, expected_password
    )
    if not valid:
        return PlainTextResponse(
            "请输入视频翻译工作台管理账号。",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Video Translation Workbench", charset="UTF-8"'},
        )
    return await call_next(request)


class TranslateRequest(BaseModel):
    asr_model: Literal["auto", "small", "medium", "turbo"] = "auto"
    force: bool = False
    workers: int = Field(default=DEFAULT_TRANSLATE_WORKERS, ge=1, le=6)


class BatchTranslateRequest(TranslateRequest):
    video_ids: list[str] = Field(min_length=1, max_length=500)


class DubRequest(BaseModel):
    voice_name: str = Field(default="en-US-AriaNeural-Female", min_length=3, max_length=200)
    voice_rate: float = Field(default=1.12, ge=0.6, le=1.8)
    quality: Literal["standard", "high", "ultra"] = "high"
    subtitle_mode: Literal["speech", "caption"] = "speech"
    asr_model: Literal["auto", "small", "medium", "turbo"] = "auto"
    encoder: Literal["auto", "gpu", "cpu"] = "auto"
    preserve_original_audio: bool = True
    original_audio_volume: float = Field(default=0.28, ge=0.0, le=1.0)
    duck_original_audio: bool = True
    force: bool = False


class BatchDubRequest(DubRequest):
    video_ids: list[str] = Field(min_length=1, max_length=100)


class BatchDeleteRequest(BaseModel):
    video_ids: list[str] = Field(min_length=1, max_length=100)


class ManualTranslation(BaseModel):
    caption_en: str = Field(min_length=1, max_length=2200)
    transcript_en: str = ""
    hashtags: list[str] = Field(default_factory=list, max_length=10)


class LibraryRootRequest(BaseModel):
    path: str = Field(min_length=1, max_length=1000)


class VideoStatusRequest(BaseModel):
    status: Literal["auto", "published"]


class CaptureRequest(BaseModel):
    share_text: str = Field(min_length=1, max_length=10000)
    force: bool = False
    strategy: str = Field(default="balanced", pattern="^(fast|balanced|browser)$")
    download_workers: int = Field(default=4, ge=1, le=8)


class CreateWorkflowRequest(BaseModel):
    share_text: str = Field(min_length=1, max_length=10000)
    mode: Literal["smart", "original", "trending"] = "smart"


class TikTokPublishRequest(BaseModel):
    title: str = Field(default="", max_length=2200)
    privacy_level: str = Field(min_length=3, max_length=100)
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    brand_content_toggle: bool = False
    brand_organic_toggle: bool = False
    commercial_disclosure: bool = False
    is_aigc: bool = True
    bgm_mode: str = Field(default="none", pattern="^(none|auto|track)$")
    bgm_track_id: str = Field(default="", max_length=64)
    bgm_volume: float = Field(default=0.12, ge=0.01, le=0.5)
    bgm_ducking: bool = True
    ownership_confirmed: bool
    publish_consent: bool
    music_usage_confirmed: bool
    branded_content_policy_confirmed: bool = False


class BgmPreviewRequest(BaseModel):
    bgm_mode: str = Field(default="auto", pattern="^(none|auto|track)$")
    bgm_track_id: str = Field(default="", max_length=64)
    bgm_volume: float = Field(default=0.12, ge=0.01, le=0.5)
    bgm_ducking: bool = True
    force: bool = False


class TikTokStudioRequest(BaseModel):
    caption: str = Field(default="", max_length=2200)
    visibility: str = Field(default="everyone", pattern="^(everyone|self_only)$")
    music_query: str = Field(default="", max_length=240)
    music_title: str = Field(default="", max_length=160)
    music_artist: str = Field(default="", max_length=160)


class USMusicRecommendRequest(BaseModel):
    query: str = Field(default="", max_length=120)
    refresh: bool = False
    limit: int = Field(default=5, ge=1, le=10)


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _translate_many(video_ids: list[str], *, force: bool, workers: int, asr_model: str = "auto") -> list[dict[str, Any]]:
    unique_ids = list(dict.fromkeys(str(value).strip() for value in video_ids if str(value).strip()))

    def work(video_id: str) -> dict[str, Any]:
        try:
            result = _translate_one(video_id, force=force, refresh_result=False, asr_model=asr_model)
            return {
                "video_id": video_id,
                "ok": True,
                "cached": result.get("cached", False),
            }
        except HTTPException as exc:
            return {"video_id": video_id, "ok": False, "error": exc.detail}

    selected_workers = max(1, min(6, int(workers), len(unique_ids) or 1))
    if selected_workers == 1:
        results = [work(video_id) for video_id in unique_ids]
    else:
        with ThreadPoolExecutor(max_workers=selected_workers, thread_name_prefix="translate") as executor:
            results = list(executor.map(work, unique_ids))
    _invalidate_library_cache()
    if unique_ids:
        _library_items(force=True)
    return results


def _translation_job_public(job_id: str) -> dict[str, Any]:
    with TRANSLATION_JOBS_LOCK:
        job = TRANSLATION_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="翻译任务不存在或已过期")
        return {key: value for key, value in job.items() if not key.startswith("_")}


def _update_translation_job(job_id: str, **values: Any) -> None:
    with TRANSLATION_JOBS_LOCK:
        job = TRANSLATION_JOBS.get(job_id)
        if job is not None:
            job.update(values)


def _prune_translation_jobs() -> None:
    cutoff = time.monotonic() - 24 * 60 * 60
    with TRANSLATION_JOBS_LOCK:
        expired = [
            job_id
            for job_id, job in TRANSLATION_JOBS.items()
            if float(job.get("_created_monotonic") or 0) < cutoff
            and job.get("status") in {"completed", "failed"}
        ]
        for job_id in expired:
            TRANSLATION_JOBS.pop(job_id, None)


def _run_translation_job(
    job_id: str,
    video_ids: list[str],
    *,
    force: bool,
    workers: int,
    asr_model: str = "auto",
) -> None:
    _update_translation_job(
        job_id,
        status="running",
        message=f"正在识别并翻译 {len(video_ids)} 条视频口播……",
        started_at=_now_iso(),
    )

    def work(video_id: str) -> dict[str, Any]:
        try:
            result = _translate_one(video_id, force=force, refresh_result=False, asr_model=asr_model, progress_callback=lambda p, m: _update_translation_job(job_id, message=f"视频 {video_id}：{m}", stage_progress=p))
            return {
                "video_id": video_id,
                "ok": True,
                "cached": bool(result.get("cached")),
            }
        except HTTPException as exc:
            return {"video_id": video_id, "ok": False, "error": str(exc.detail)}
        except Exception as exc:
            return {"video_id": video_id, "ok": False, "error": str(exc)}

    results: list[dict[str, Any]] = []
    try:
        selected_workers = max(1, min(6, int(workers), len(video_ids) or 1))
        with ThreadPoolExecutor(
            max_workers=selected_workers,
            thread_name_prefix=f"translation-job-{job_id[:6]}",
        ) as executor:
            futures = {executor.submit(work, video_id): video_id for video_id in video_ids}
            for future in as_completed(futures):
                result = future.result()
                results.append(result)
                success_count = sum(1 for value in results if value["ok"])
                failure_count = len(results) - success_count
                _update_translation_job(
                    job_id,
                    completed_count=len(results),
                    success_count=success_count,
                    failure_count=failure_count,
                    progress=int(len(results) * 100 / max(1, len(video_ids))),
                    results=list(results),
                    errors=[
                        str(value.get("error") or "翻译失败")
                        for value in results
                        if not value["ok"]
                    ][:20],
                    message=f"翻译进度：{len(results)}/{len(video_ids)}",
                )
        _invalidate_library_cache()
        _library_items(force=True)
        success_count = sum(1 for value in results if value["ok"])
        failure_count = len(results) - success_count
        _update_translation_job(
            job_id,
            status="completed",
            progress=100,
            completed_count=len(results),
            success_count=success_count,
            failure_count=failure_count,
            results=results,
            message=f"翻译完成：{success_count} 条成功，{failure_count} 条失败",
            completed_at=_now_iso(),
        )
    except Exception as exc:
        _update_translation_job(
            job_id,
            status="failed",
            message=f"翻译任务失败：{exc}",
            errors=[str(exc)],
            completed_at=_now_iso(),
        )


def _start_translation_job(
    video_ids: list[str],
    *,
    force: bool,
    workers: int,
    asr_model: str = "auto",
) -> dict[str, Any]:
    unique_ids = list(dict.fromkeys(str(value).strip() for value in video_ids if str(value).strip()))
    if not unique_ids:
        raise HTTPException(status_code=400, detail="请选择至少一条视频")
    _prune_translation_jobs()
    job_id = secrets.token_urlsafe(12)
    job = {
        "job_id": job_id,
        "status": "queued",
        "message": "翻译任务已进入后台队列",
        "total": len(unique_ids),
        "completed_count": 0,
        "success_count": 0,
        "failure_count": 0,
        "progress": 0,
        "results": [],
        "errors": [],
        "created_at": _now_iso(),
        "started_at": "",
        "completed_at": "",
        "_created_monotonic": time.monotonic(),
    }
    with TRANSLATION_JOBS_LOCK:
        TRANSLATION_JOBS[job_id] = job
    threading.Thread(
        target=_run_translation_job,
        args=(job_id, unique_ids),
        kwargs={"force": force, "workers": workers, "asr_model": asr_model},
        name=f"translation-job-{job_id[:6]}",
        daemon=True,
    ).start()
    return _translation_job_public(job_id)


def _capture_job_public(job_id: str) -> dict[str, Any]:
    with CAPTURE_JOBS_LOCK:
        job = CAPTURE_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="抓取任务不存在或已过期")
        return {key: value for key, value in job.items() if not key.startswith("_")}


def _update_capture_job(job_id: str, **values: Any) -> None:
    with CAPTURE_JOBS_LOCK:
        job = CAPTURE_JOBS.get(job_id)
        if job is not None:
            job.update(values)


def _prune_capture_jobs() -> None:
    cutoff = time.monotonic() - 24 * 60 * 60
    with CAPTURE_JOBS_LOCK:
        expired = [
            job_id
            for job_id, job in CAPTURE_JOBS.items()
            if float(job.get("_created_monotonic") or 0) < cutoff
            and job.get("status") in {"completed", "failed"}
        ]
        for job_id in expired:
            CAPTURE_JOBS.pop(job_id, None)


def _run_capture_job(job_id: str, request: CaptureRequest) -> None:
    _update_capture_job(
        job_id,
        status="running",
        progress=10,
        message="正在解析抖音链接……",
        started_at=_now_iso(),
    )
    try:
        with CAPTURE_LOCK:
            _update_capture_job(job_id, progress=30, message="正在解析作品并下载原视频……")
            result = capture_douyin_video(
                request.share_text,
                root=default_library_root(),
                force=request.force,
                strategy=request.strategy,
                download_workers=request.download_workers,
            )
        _update_capture_job(job_id, progress=90, message="视频已下载，正在更新素材库……")
        _invalidate_library_cache()
        item = _library_item(result.video_id, force=True)
        payload = {
            "capture": result.as_dict(),
            "item": item.public_dict() if item else {},
            "message": "视频已在素材库中" if result.cached else "视频已下载并写入素材库",
        }
        _update_capture_job(
            job_id,
            status="completed",
            progress=100,
            message=payload["message"],
            result=payload,
            completed_at=_now_iso(),
        )
    except Exception as exc:
        _update_capture_job(
            job_id,
            status="failed",
            progress=100,
            message=f"抖音视频抓取失败：{exc}",
            error=str(exc),
            completed_at=_now_iso(),
        )


def _start_capture_job(request: CaptureRequest) -> dict[str, Any]:
    _prune_capture_jobs()
    job_id = secrets.token_urlsafe(12)
    job = {
        "job_id": job_id,
        "status": "queued",
        "progress": 0,
        "message": "抓取任务已进入后台队列",
        "result": None,
        "error": "",
        "created_at": _now_iso(),
        "started_at": "",
        "completed_at": "",
        "_created_monotonic": time.monotonic(),
    }
    with CAPTURE_JOBS_LOCK:
        CAPTURE_JOBS[job_id] = job
    threading.Thread(
        target=_run_capture_job,
        args=(job_id, request),
        name=f"capture-job-{job_id[:6]}",
        daemon=True,
    ).start()
    return _capture_job_public(job_id)


def _dub_job_public(job_id: str) -> dict[str, Any]:
    with DUB_JOBS_LOCK:
        job = DUB_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="成片任务不存在或已过期")
        return {key: value for key, value in job.items() if not key.startswith("_")}


def _update_dub_job(job_id: str, **values: Any) -> None:
    with DUB_JOBS_LOCK:
        job = DUB_JOBS.get(job_id)
        if job is not None:
            job.update(values)


def _prune_dub_jobs() -> None:
    cutoff = time.monotonic() - 24 * 60 * 60
    with DUB_JOBS_LOCK:
        expired = [
            job_id
            for job_id, job in DUB_JOBS.items()
            if float(job.get("_created_monotonic") or 0) < cutoff
            and job.get("status") in {"completed", "failed"}
        ]
        for job_id in expired:
            DUB_JOBS.pop(job_id, None)


def _run_dub_job(job_id: str, video_ids: list[str], request: DubRequest) -> None:
    _update_dub_job(
        job_id,
        status="running",
        message=f"正在生成 {len(video_ids)} 条英文成片……",
        started_at=_now_iso(),
    )
    results: list[dict[str, Any]] = []
    try:
        for video_id in video_ids:
            _update_dub_job(
                job_id,
                message=f"正在生成视频 {video_id}（{len(results) + 1}/{len(video_ids)}）……",
            )
            try:
                def on_progress(percent: int, message: str) -> None:
                    overall = int((len(results) * 100 + max(0, min(100, percent))) / max(1, len(video_ids)))
                    _update_dub_job(
                        job_id,
                        progress=min(99, max(1, overall)),
                        message=f"视频 {video_id}：{message}（{len(results) + 1}/{len(video_ids)}）",
                        last_activity_at=_now_iso(),
                    )

                result = _dub_one(video_id, request, progress_callback=on_progress)
                results.append(
                    {
                        "video_id": video_id,
                        "ok": True,
                        "output_video": result["manifest"].get("output_video"),
                    }
                )
            except HTTPException as exc:
                results.append({"video_id": video_id, "ok": False, "error": str(exc.detail)})
            except Exception as exc:
                results.append({"video_id": video_id, "ok": False, "error": str(exc)})
            success_count = sum(1 for value in results if value["ok"])
            failure_count = len(results) - success_count
            _update_dub_job(
                job_id,
                completed_count=len(results),
                success_count=success_count,
                failure_count=failure_count,
                progress=int(len(results) * 100 / max(1, len(video_ids))),
                results=list(results),
                errors=[str(value.get("error") or "成片生成失败") for value in results if not value["ok"]][:20],
            )
        _invalidate_library_cache()
        _library_items(force=True)
        success_count = sum(1 for value in results if value["ok"])
        failure_count = len(results) - success_count
        _update_dub_job(
            job_id,
            status="completed",
            progress=100,
            completed_count=len(results),
            success_count=success_count,
            failure_count=failure_count,
            results=results,
            message=f"英文成片完成：{success_count} 条成功，{failure_count} 条失败",
            completed_at=_now_iso(),
        )
    except Exception as exc:
        _update_dub_job(
            job_id,
            status="failed",
            message=f"成片任务失败：{exc}",
            errors=[str(exc)],
            completed_at=_now_iso(),
        )


def _start_dub_job(video_ids: list[str], request: DubRequest) -> dict[str, Any]:
    unique_ids = list(dict.fromkeys(str(value).strip() for value in video_ids if str(value).strip()))
    if not unique_ids:
        raise HTTPException(status_code=400, detail="请选择至少一条视频")
    _prune_dub_jobs()
    job_id = secrets.token_urlsafe(12)
    job = {
        "job_id": job_id,
        "status": "queued",
        "message": "高清成片任务已进入后台队列",
        "quality": request.quality,
        "subtitle_mode": request.subtitle_mode,
        "asr_model": request.asr_model,
        "encoder": request.encoder,
        "preserve_original_audio": request.preserve_original_audio,
        "original_audio_volume": request.original_audio_volume,
        "duck_original_audio": request.duck_original_audio,
        "total": len(unique_ids),
        "completed_count": 0,
        "success_count": 0,
        "failure_count": 0,
        "progress": 0,
        "results": [],
        "errors": [],
        "created_at": _now_iso(),
        "started_at": "",
        "completed_at": "",
        "_created_monotonic": time.monotonic(),
    }
    with DUB_JOBS_LOCK:
        DUB_JOBS[job_id] = job
    threading.Thread(
        target=_run_dub_job,
        args=(job_id, unique_ids, request),
        name=f"dub-job-{job_id[:6]}",
        daemon=True,
    ).start()
    return _dub_job_public(job_id)


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse(LANDING_HTML.read_text(encoding="utf-8"))


@app.get("/studio", response_class=HTMLResponse)
def studio() -> HTMLResponse:
    return HTMLResponse(
        STUDIO_V2_HTML.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/studio/legacy", response_class=HTMLResponse)
def legacy_studio() -> HTMLResponse:
    return HTMLResponse(
        INDEX_HTML.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/healthz")
def public_health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/tiktok-media/{video_id}.mp4", include_in_schema=False)
def tiktok_public_media(
    video_id: str,
    expires: int,
    signature: str,
    variant: str = "",
) -> FileResponse:
    config = TikTokConfig.load()
    now = int(time.time())
    if (
        not config.media_signing_secret
        or expires < now
        or expires > now + 86_400
    ):
        raise HTTPException(status_code=403, detail="TikTok 媒体链接已失效")
    expected = _tiktok_media_signature(
        video_id,
        expires,
        config.media_signing_secret,
        variant=variant,
    )
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=403, detail="TikTok 媒体签名无效")
    _, path = _resolve_dubbed_video(video_id)
    if variant:
        try:
            path = resolve_mixed_variant(path, variant)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(path, media_type="video/mp4")


def _tiktok_config() -> TikTokConfig:
    config = TikTokConfig.load()
    if not config.configured:
        raise HTTPException(
            status_code=503,
            detail="TikTok 凭据尚未配置，请填写 deployment/cloudflare/tiktok_credentials.env",
        )
    return config


def _tiktok_error(exc: Exception) -> HTTPException:
    # TikTok authorization is separate from the workbench's HTTP Basic login.
    # A 409 carries the recovery action without a gateway page or login prompt.
    if getattr(exc, "action", "") == "reconnect_tiktok":
        return HTTPException(status_code=409, detail={
            "code": getattr(exc, "code", "") or "tiktok_reconnect_required",
            "message": "TikTok 登录授权待恢复，请点击“重新连接 TikTok”完成授权；已生成的视频保留。",
            "action": "reconnect_tiktok",
        })
    if getattr(exc, "code", "") == "unaudited_client_can_only_post_to_private_accounts":
        return HTTPException(status_code=409, detail={
            "code": "tiktok_private_account_required",
            "message": (
                "检测到当前 TikTok 账号是公开账号。未审核的 Sandbox 应用要求目标账号在发布时开启私人账号。"
                "请在 TikTok 手机端依次打开：个人资料 → ☰ → 设置与隐私 → 隐私 → 开启‘私人账号’，"
                "然后回到工作台重新提交；视频仍使用 SELF_ONLY。"
            ),
            "action": "make_tiktok_account_private",
        })
    if isinstance(exc, requests.RequestException):
        # Do not echo upstream URLs, proxy credentials or request headers.
        return HTTPException(status_code=503, detail={
            "code": "tiktok_network_error",
            "message": "工作台连接 TikTok 服务超时或中断，请检查网络后重试；这不代表成片生成失败。",
        })
    if getattr(exc, "code", "") == "rate_limit_exceeded":
        return HTTPException(status_code=429, detail="TikTok 请求频率过高，请稍后重试。")
    return HTTPException(status_code=502, detail=str(exc))


def _resolve_dubbed_video(video_id: str) -> tuple[Any, Path]:
    item = _library_item(video_id)
    if not item or not item.dubbed_video_path:
        raise HTTPException(status_code=404, detail="该条目还没有英文配音字幕成片")
    path = Path(item.dubbed_video_path).resolve()
    root = default_library_root().resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="英文成片不在当前素材目录内")
    return item, path


def _bgm_content_text(item: Any) -> str:
    translation = item.translation or {}
    hashtags = translation.get("hashtags") or []
    parts = [
        item.caption_zh,
        item.transcript_zh,
        item.original_filename,
        str(translation.get("caption_en") or ""),
        str(translation.get("transcript_en") or ""),
        str(translation.get("tiktok_caption") or ""),
        " ".join(str(tag) for tag in hashtags),
    ]
    return "\n".join(part for part in parts if str(part).strip())


def _prepare_bgm_video(
    item: Any,
    path: Path,
    *,
    mode: str,
    track_id: str,
    volume: float,
    ducking: bool,
    force: bool = False,
) -> tuple[Path, dict[str, Any]]:
    track = select_bgm_track(mode, track_id, _bgm_content_text(item))
    if track is None:
        return path, {"mode": "none", "variant": ""}
    output, info = mix_bgm_into_video(
        path,
        track,
        volume=volume,
        ducking=ducking,
        force=force,
    )
    info["mode"] = mode
    return output, info


@app.get("/api/music/us-hot")
def us_hot_music(query: str = "", refresh: bool = False, limit: int = 50) -> dict[str, Any]:
    try:
        chart = load_us_hot_songs(refresh=refresh)
    except (RuntimeError, OSError, ValueError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    songs = search_us_hot_songs(chart.get("songs") or [], query, limit=max(1, min(100, int(limit))))
    return {
        "songs": songs,
        "count": len(songs),
        "region": "US",
        "source": chart.get("source"),
        "source_url": chart.get("source_url"),
        "tiktok_trends_url": chart.get("tiktok_trends_url"),
        "fetched_at": chart.get("fetched_at"),
        "cache_age_seconds": chart.get("cache_age_seconds", 0),
        "refresh_warning": chart.get("refresh_warning", ""),
        "usage_note": chart.get("usage_note"),
        "ai": ai_music_health(),
    }


@app.post("/api/music/us-hot/recommend/{video_id}")
def us_hot_music_recommend(video_id: str, request: USMusicRecommendRequest) -> dict[str, Any]:
    item = _library_item(video_id)
    if not item:
        raise HTTPException(status_code=404, detail="未找到该视频")
    try:
        chart = load_us_hot_songs(refresh=request.refresh)
        songs = search_us_hot_songs(chart.get("songs") or [], request.query, limit=50)
        recommendations, ai = recommend_us_hot_songs(
            _bgm_content_text(item), songs, limit=request.limit
        )
    except (RuntimeError, OSError, ValueError, requests.RequestException) as exc:
        raise HTTPException(status_code=502, detail=f"AI 美国区选曲失败：{exc}") from exc
    return {
        "recommendations": recommendations,
        "count": len(recommendations),
        "region": "US",
        "source": chart.get("source"),
        "fetched_at": chart.get("fetched_at"),
        "tiktok_trends_url": chart.get("tiktok_trends_url"),
        "ai": ai,
    }


@app.get("/api/bgm/tracks/{video_id}")
def bgm_tracks(video_id: str) -> dict[str, Any]:
    item = _library_item(video_id)
    if not item:
        raise HTTPException(status_code=404, detail="未找到该视频")
    tracks = list_bgm_tracks()
    recommendations = match_bgm_tracks(_bgm_content_text(item), limit=5) if tracks else []
    return {
        "tracks": tracks,
        "recommendations": recommendations,
        "recommended_track_id": str(recommendations[0]["track_id"]) if recommendations else "",
    }


@app.post("/api/bgm/tracks")
async def bgm_upload(
    request: Request,
    filename: str,
    title: str = "",
    moods: str = "",
    keywords: str = "",
    energy: float = 0.5,
    rights_confirmed: bool = False,
) -> dict[str, Any]:
    try:
        content_length = int(request.headers.get("content-length") or 0)
    except ValueError:
        content_length = 0
    if content_length > MAX_BGM_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="单个 BGM 文件最大 80MB")
    payload = await request.body()
    try:
        track = save_bgm_upload(
            filename,
            payload,
            title=title,
            moods=moods,
            keywords=keywords,
            energy=energy,
            rights_confirmed=rights_confirmed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"track": track, "message": "BGM 已加入曲库"}


@app.delete("/api/bgm/tracks/{track_id}")
def bgm_delete(track_id: str) -> dict[str, Any]:
    try:
        delete_bgm_track(track_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"deleted": True, "track_id": track_id}


@app.get("/api/bgm/media/{track_id}")
def bgm_media(track_id: str) -> FileResponse:
    try:
        track = get_bgm_track(track_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    suffix = Path(track["path"]).suffix.lower()
    media_types = {
        ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
        ".wav": "audio/wav", ".flac": "audio/flac", ".ogg": "audio/ogg", ".opus": "audio/ogg",
    }
    return FileResponse(track["path"], media_type=media_types.get(suffix, "application/octet-stream"))


@app.post("/api/bgm/preview/{video_id}")
def bgm_preview(video_id: str, request: BgmPreviewRequest) -> dict[str, Any]:
    item, path = _resolve_dubbed_video(video_id)
    try:
        output, info = _prepare_bgm_video(
            item,
            path,
            mode=request.bgm_mode,
            track_id=request.bgm_track_id,
            volume=request.bgm_volume,
            ducking=request.bgm_ducking,
            force=request.force,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if output == path:
        media_url = f"/api/dubbed-media/{quote(video_id, safe='')}"
    else:
        media_url = f"/api/bgm/preview-media/{quote(video_id, safe='')}/{quote(output.name, safe='')}"
    return {"media_url": media_url, "bgm": info}


@app.get("/api/bgm/preview-media/{video_id}/{filename}")
def bgm_preview_media(video_id: str, filename: str) -> FileResponse:
    _, path = _resolve_dubbed_video(video_id)
    try:
        mixed = resolve_mixed_variant(path, filename)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(mixed, media_type="video/mp4")


def _tiktok_media_signature(
    video_id: str,
    expires: int,
    secret: str,
    variant: str = "",
) -> str:
    message = f"{video_id}:{expires}:{variant}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _signed_tiktok_media_url(
    config: TikTokConfig,
    video_id: str,
    *,
    lifetime_seconds: int = 21_600,
    variant: str = "",
) -> str:
    if not config.media_base_url.lower().startswith("https://"):
        raise TikTokAPIError("TikTok 媒体基础地址必须使用 HTTPS")
    if not config.media_signing_secret:
        raise TikTokAPIError("TikTok 媒体签名密钥尚未配置")
    expires = int(time.time()) + lifetime_seconds
    signature = _tiktok_media_signature(
        video_id,
        expires,
        config.media_signing_secret,
        variant=variant,
    )
    url = (
        f"{config.media_base_url}/{quote(video_id, safe='')}.mp4"
        f"?expires={expires}&signature={signature}"
    )
    if variant:
        url += f"&variant={quote(variant, safe='')}"
    return url


@app.get("/api/tiktok/oauth/start")
def tiktok_oauth_start() -> RedirectResponse:
    config = _tiktok_config()
    state = secrets.token_urlsafe(32)
    code_verifier = generate_pkce_verifier() if config.use_pkce else ""
    create_oauth_state(state, code_verifier=code_verifier)
    try:
        url = authorization_url(config, state, code_verifier=code_verifier)
    except (TikTokAPIError, requests.RequestException) as exc:
        raise _tiktok_error(exc) from exc
    return RedirectResponse(url=url, status_code=302)


@app.get("/api/tiktok/oauth/callback", response_class=HTMLResponse)
def tiktok_oauth_callback(
    code: str = "",
    state: str = "",
    error: str = "",
    error_description: str = "",
) -> HTMLResponse:
    if error:
        message = html.escape(error_description or error)
        return HTMLResponse(
            f"<h1>TikTok 授权未完成</h1><p>{message}</p><p><a href='/studio'>返回工作台</a></p>",
            status_code=400,
        )
    oauth_context = consume_oauth_context(state) if code and state else None
    if not oauth_context:
        return HTMLResponse(
            "<h1>TikTok 授权状态无效或已过期</h1><p><a href='/studio'>返回工作台重新连接</a></p>",
            status_code=400,
        )
    config = TikTokConfig.load()
    if not config.configured:
        return HTMLResponse("<h1>TikTok 凭据尚未配置</h1>", status_code=503)
    try:
        exchange_code(
            config,
            code,
            code_verifier=str(oauth_context.get("code_verifier") or ""),
        )
    except (TikTokAPIError, requests.RequestException) as exc:
        detail = _tiktok_error(exc).detail
        escaped = html.escape(detail.get("message", "") if isinstance(detail, dict) else str(detail))
        return HTMLResponse(
            f"<h1>TikTok 令牌交换失败</h1><p>{escaped}</p><p><a href='/studio'>返回工作台</a></p>",
            status_code=502,
        )
    return HTMLResponse(
        """<!doctype html><meta charset='utf-8'><title>TikTok 已连接</title>
        <style>body{font:18px/1.6 sans-serif;padding:60px;background:#f4f7f4;color:#17231e}
        a{color:#0f8b67;font-weight:700}</style>
        <h1>TikTok 测试账号已连接</h1><p>授权令牌已安全保存到服务器。</p>
        <p><a href='/studio?tiktok=connected'>返回视频翻译工作台</a></p>"""
    )


@app.get("/api/tiktok/account")
def tiktok_account() -> dict[str, Any]:
    config = TikTokConfig.load()
    tokens = load_tokens()
    result: dict[str, Any] = {
        "configured": config.configured,
        "oauth_mode": config.oauth_mode,
        "redirect_uri": config.redirect_uri,
        "scopes_requested": config.scopes,
        "transfer_mode": config.transfer_mode,
        "media_url_prefix": f"{config.media_base_url}/",
        "connected": bool(tokens.get("access_token")),
        "scope": str(tokens.get("scope") or ""),
        "open_id": str(tokens.get("open_id") or ""),
    }
    if result["connected"] and config.configured:
        try:
            current = active_tokens(config)
            result["profile"] = query_user_info(str(current["access_token"]))
            result["scope"] = str(current.get("scope") or "")
        except (TikTokAPIError, requests.RequestException) as exc:
            failure = _tiktok_error(exc)
            detail = failure.detail
            result["connection_error"] = detail.get("message", "") if isinstance(detail, dict) else str(detail)
            if getattr(exc, "action", "") == "reconnect_tiktok" or not load_tokens().get("access_token"):
                result["connected"] = False
                result["needs_reconnect"] = True
                result["scope"] = ""
                result["open_id"] = ""
    return result


@app.get("/api/tiktok/studio-health")
def tiktok_studio_health() -> dict[str, Any]:
    return studio_health()


@app.post("/api/tiktok/studio-assist/{video_id}")
def tiktok_studio_assist(video_id: str, request: TikTokStudioRequest) -> dict[str, Any]:
    item = _library_item(video_id)
    if not item or not item.dubbed_video_path:
        raise HTTPException(status_code=404, detail="该条目还没有英文配音字幕成片")
    path = Path(item.dubbed_video_path).resolve()
    root = default_library_root().resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="英文成片不在当前素材目录内")
    caption = request.caption.strip()
    if utf16_length(caption) > 2200:
        raise HTTPException(status_code=400, detail="TikTok 文案超过 2200 个 UTF-16 字符")
    try:
        job = launch_studio_assist(
            video_id=video_id,
            video_path=path,
            caption=caption,
            visibility=request.visibility,
            music_query=request.music_query.strip(),
            music_title=request.music_title.strip(),
            music_artist=request.music_artist.strip(),
        )
    except (RuntimeError, ValueError, OSError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {
        "job": job,
        "message": "已启动独立 Edge。首次使用请在浏览器中登录 TikTok；完成后核对页面并手动点击 Post。",
    }


@app.get("/api/tiktok/studio-status/{job_id}")
def tiktok_studio_status(job_id: str) -> dict[str, Any]:
    job = studio_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="未找到 Studio 辅助发布任务")
    return {"job": job}


@app.post("/api/tiktok/disconnect")
def tiktok_disconnect() -> dict[str, Any]:
    config = TikTokConfig.load()
    tokens = load_tokens()
    access_token = str(tokens.get("access_token") or "")
    if config.configured and access_token:
        try:
            revoke_tiktok(config, access_token)
        except TikTokAPIError:
            pass
    clear_tokens()
    return {"connected": False, "message": "TikTok 账号连接已移除"}


@app.post("/api/tiktok/creator-info")
def tiktok_creator_info() -> dict[str, Any]:
    config = _tiktok_config()
    try:
        tokens = active_tokens(config)
        creator = query_creator_info(str(tokens["access_token"]))
    except (TikTokAPIError, requests.RequestException) as exc:
        raise _tiktok_error(exc) from exc
    return {"creator": creator}


def _publish_tiktok_media(
    item: Any,
    path: Path,
    request: TikTokPublishRequest,
    *,
    video_id: str,
    pull_media_url_factory: Any = None,
) -> dict[str, Any]:
    if not request.ownership_confirmed or not request.publish_consent:
        raise HTTPException(status_code=400, detail="请确认内容权利并明确同意发布")
    if not request.music_usage_confirmed:
        raise HTTPException(status_code=400, detail="请确认 TikTok 音乐使用声明")
    has_commercial_type = request.brand_content_toggle or request.brand_organic_toggle
    if request.commercial_disclosure and not has_commercial_type:
        raise HTTPException(status_code=400, detail="请说明商业内容推广本人、第三方或两者")
    if not request.commercial_disclosure and has_commercial_type:
        raise HTTPException(status_code=400, detail="商业内容类型与披露开关不一致")
    if request.brand_content_toggle and not request.branded_content_policy_confirmed:
        raise HTTPException(status_code=400, detail="请确认 TikTok 品牌内容政策")
    if request.brand_content_toggle and request.privacy_level == "SELF_ONLY":
        raise HTTPException(status_code=400, detail="品牌合作内容的可见范围不可设为仅自己")
    if utf16_length(request.title) > 2200:
        raise HTTPException(status_code=400, detail="TikTok 文案超过 2200 个 UTF-16 字符")
    try:
        path, bgm_info = _prepare_bgm_video(
            item,
            path,
            mode=request.bgm_mode,
            track_id=request.bgm_track_id,
            volume=request.bgm_volume,
            ducking=request.bgm_ducking,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RuntimeError, OSError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    config = _tiktok_config()
    with PUBLISH_LOCK:
        try:
            tokens = active_tokens(config)
            access_token = str(tokens["access_token"])
            creator = query_creator_info(access_token)
            privacy_options = creator.get("privacy_level_options") or []
            if request.privacy_level not in privacy_options:
                raise TikTokAPIError("所选隐私级别不在账号当前允许的选项中")
            if request.allow_comment and creator.get("comment_disabled"):
                raise TikTokAPIError("当前 TikTok 账号已关闭评论权限")
            if request.allow_duet and creator.get("duet_disabled"):
                raise TikTokAPIError("当前 TikTok 账号已关闭 Duet 权限")
            if request.allow_stitch and creator.get("stitch_disabled"):
                raise TikTokAPIError("当前 TikTok 账号已关闭 Stitch 权限")

            duration = float((item.dub_manifest or {}).get("rendered_duration") or 0)
            if duration <= 0:
                duration = probe_video_duration(str(path))
            max_duration = int(creator.get("max_video_post_duration_sec") or 0)
            if max_duration and duration > max_duration + 0.05:
                raise TikTokAPIError(
                    f"视频时长 {duration:.1f} 秒超过该账号允许的 {max_duration} 秒"
                )

            post_kwargs = dict(
                title=request.title.strip(),
                privacy_level=request.privacy_level,
                disable_comment=not request.allow_comment,
                disable_duet=not request.allow_duet,
                disable_stitch=not request.allow_stitch,
                brand_content_toggle=request.brand_content_toggle,
                brand_organic_toggle=request.brand_organic_toggle,
                is_aigc=request.is_aigc,
            )
            if config.transfer_mode == "PULL_FROM_URL":
                initialized = initialize_direct_post_from_url(
                    access_token,
                    video_url=(
                        pull_media_url_factory(str(bgm_info.get("variant") or ""))
                        if pull_media_url_factory
                        else _signed_tiktok_media_url(
                            config,
                            video_id,
                            variant=str(bgm_info.get("variant") or ""),
                        )
                    ),
                    **post_kwargs,
                )
                initial_status = "PROCESSING_DOWNLOAD"
            else:
                initialized = initialize_direct_post(
                    access_token,
                    video_size=path.stat().st_size,
                    **post_kwargs,
                )
                initial_status = "PROCESSING_UPLOAD"
            publish_id = str(initialized["publish_id"])
            now = datetime.now(timezone.utc).isoformat()
            save_publish_job(
                video_id,
                {
                    "publish_id": publish_id,
                    "status": initial_status,
                    "transfer_mode": config.transfer_mode,
                    "title": request.title.strip(),
                    "privacy_level": request.privacy_level,
                    "fail_reason": "",
                    "uploaded_bytes": 0,
                    "total_bytes": path.stat().st_size,
                    "bgm": bgm_info,
                    "created_at": now,
                    "updated_at": now,
                },
            )

            if config.transfer_mode == "FILE_UPLOAD":
                def progress(uploaded: int, total: int) -> None:
                    save_publish_job(
                        video_id,
                        {
                            "uploaded_bytes": uploaded,
                            "total_bytes": total,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        },
                    )

                upload_video(
                    str(initialized["upload_url"]),
                    path,
                    chunk_size=int(initialized["chunk_size"]),
                    total_chunk_count=int(initialized["total_chunk_count"]),
                    progress=progress,
                )
                job = save_publish_job(
                    video_id,
                    {
                        "status": "PROCESSING_UPLOAD",
                        "uploaded_bytes": path.stat().st_size,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
            else:
                job = load_publish_job(video_id)
        except (TikTokAPIError, requests.RequestException) as exc:
            save_publish_job(
                video_id,
                {
                    "status": "FAILED",
                    "fail_reason": str(exc),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
            raise _tiktok_error(exc) from exc
    return {"job": job, "creator": creator}



@app.post("/api/tiktok/publish/{video_id}")
def tiktok_publish(video_id: str, request: TikTokPublishRequest) -> dict[str, Any]:
    item, path = _resolve_dubbed_video(video_id)
    return _publish_tiktok_media(item, path, request, video_id=video_id)

def _save_sandbox_auto_publish_job(video_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    with SANDBOX_AUTO_PUBLISH_JOBS_LOCK:
        current = dict(SANDBOX_AUTO_PUBLISH_JOBS.get(video_id) or {})
        current.update(updates)
        current["video_id"] = video_id
        current["updated_at"] = datetime.now(timezone.utc).isoformat()
        SANDBOX_AUTO_PUBLISH_JOBS[video_id] = current
        return dict(current)


def _sandbox_caption(item: Any) -> str:
    translation = item.translation or {}
    hashtags = " ".join(str(tag) for tag in (translation.get("hashtags") or []))
    caption = str(translation.get("tiktok_caption") or "").strip()
    if not caption:
        caption = "\n\n".join(
            part for part in (str(translation.get("caption_en") or "").strip(), hashtags.strip()) if part
        )
    while utf16_length(caption) > 2200:
        caption = caption[:-1]
    return caption


def _run_sandbox_auto_publish(video_id: str) -> None:
    try:
        _save_sandbox_auto_publish_job(video_id, {
            "status": "running", "progress": 15,
            "message": "正在读取 TikTok Sandbox 创作者参数",
        })
        item, _ = _resolve_dubbed_video(video_id)
        config = _tiktok_config()
        tokens = active_tokens(config)
        creator = query_creator_info(str(tokens["access_token"]))
        privacy_options = creator.get("privacy_level_options") or []
        if "PUBLIC_TO_EVERYONE" in privacy_options:
            raise TikTokAPIError(
                "检测到 TikTok 目标账号是公开账号。请先在 TikTok 手机端进入“设置与隐私 → 隐私”，"
                "开启“私人账号”，再回到工作台粘贴链接；Sandbox 将继续使用 SELF_ONLY。",
                code="unaudited_client_can_only_post_to_private_accounts",
            )
        if "SELF_ONLY" not in privacy_options:
            raise TikTokAPIError("当前 Sandbox 目标账号没有 SELF_ONLY 隐私选项，请重新完成目标用户授权")
        _save_sandbox_auto_publish_job(video_id, {
            "status": "running", "progress": 45,
            "message": "已自动填写 SELF_ONLY、互动设置和发布确认，正在提交",
        })
        request = TikTokPublishRequest(
            title=_sandbox_caption(item),
            privacy_level="SELF_ONLY",
            allow_comment=not bool(creator.get("comment_disabled")),
            allow_duet=False,
            allow_stitch=False,
            commercial_disclosure=False,
            brand_content_toggle=False,
            brand_organic_toggle=False,
            is_aigc=True,
            bgm_mode="none",
            ownership_confirmed=True,
            publish_consent=True,
            music_usage_confirmed=True,
            branded_content_policy_confirmed=False,
        )
        response = tiktok_publish(video_id, request)
        publish_job = response.get("job") or {}
        _save_sandbox_auto_publish_job(video_id, {
            "status": "submitted", "progress": 100,
            "message": "已提交 TikTok Sandbox，平台正在处理",
            "publish_id": str(publish_job.get("publish_id") or ""),
            "privacy_level": "SELF_ONLY",
        })
    except HTTPException as exc:
        detail = exc.detail
        if isinstance(detail, dict):
            detail = detail.get("message") or str(detail)
        _save_sandbox_auto_publish_job(video_id, {
            "status": "failed", "progress": 100, "message": str(detail),
        })
    except Exception as exc:
        _save_sandbox_auto_publish_job(video_id, {
            "status": "failed", "progress": 100, "message": str(exc),
        })


@app.post("/api/tiktok/sandbox-auto-publish/{video_id}")
def start_sandbox_auto_publish(video_id: str) -> dict[str, Any]:
    _resolve_dubbed_video(video_id)
    with SANDBOX_AUTO_PUBLISH_JOBS_LOCK:
        current = dict(SANDBOX_AUTO_PUBLISH_JOBS.get(video_id) or {})
        if current.get("status") in {"queued", "running"}:
            return current
        job = {
            "job_id": f"sandbox-{video_id}-{secrets.token_hex(4)}",
            "video_id": video_id,
            "status": "queued",
            "progress": 0,
            "message": "Sandbox 自动发布任务已进入后台",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        SANDBOX_AUTO_PUBLISH_JOBS[video_id] = job
    threading.Thread(
        target=_run_sandbox_auto_publish,
        args=(video_id,),
        name=f"sandbox-auto-{video_id}",
        daemon=True,
    ).start()
    return dict(job)


@app.get("/api/tiktok/sandbox-auto-publish/{video_id}")
def sandbox_auto_publish_status(video_id: str) -> dict[str, Any]:
    with SANDBOX_AUTO_PUBLISH_JOBS_LOCK:
        job = dict(SANDBOX_AUTO_PUBLISH_JOBS.get(video_id) or {})
    if not job:
        raise HTTPException(status_code=404, detail="未找到该视频的 Sandbox 自动发布任务")
    return job


@app.get("/api/tiktok/publish-status/{video_id}")
def tiktok_publish_status(video_id: str) -> dict[str, Any]:
    job = load_publish_job(video_id)
    publish_id = str(job.get("publish_id") or "")
    if not publish_id:
        return {"job": {}, "message": "该视频还没有 TikTok 发布任务"}
    config = _tiktok_config()
    try:
        tokens = active_tokens(config)
        remote = fetch_publish_status(str(tokens["access_token"]), publish_id)
    except (TikTokAPIError, requests.RequestException) as exc:
        raise _tiktok_error(exc) from exc
    updates = {
        **remote,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if remote.get("fail_reason"):
        updates["fail_reason"] = remote["fail_reason"]
    job = save_publish_job(video_id, updates)
    _complete_workflow_publish(video_id, job)
    return {"job": job}


@app.get("/privacy", response_class=HTMLResponse)
def privacy_policy() -> HTMLResponse:
    return HTMLResponse(PRIVACY_HTML.read_text(encoding="utf-8"))


@app.get("/terms", response_class=HTMLResponse)
def terms_of_service() -> HTMLResponse:
    return HTMLResponse(TERMS_HTML.read_text(encoding="utf-8"))


def _tiktok_verification_file(filename: str) -> FileResponse:
    if not TIKTOK_VERIFICATION_FILE.fullmatch(filename):
        raise HTTPException(status_code=404, detail="验证文件不存在")
    path = VERIFICATION_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="验证文件不存在")
    return FileResponse(path, media_type="text/plain; charset=utf-8", filename=filename)


@app.get("/terms/{filename}")
def terms_verification(filename: str) -> FileResponse:
    return _tiktok_verification_file(filename)


@app.get("/privacy/{filename}")
def privacy_verification(filename: str) -> FileResponse:
    return _tiktok_verification_file(filename)


@app.get("/{filename}")
def root_verification(filename: str) -> FileResponse:
    return _tiktok_verification_file(filename)


@app.get("/api/health")
def health() -> dict[str, Any]:
    items = _library_items()
    return {
        "status": "ok",
        "library_root": str(default_library_root()),
        "item_count": len(items),
        "translated_count": sum(1 for item in items if item.translated),
        "translation_provider": translation_health(),
        "video_pipeline": video_pipeline_health(),
        "ai_music": ai_music_health(),
    }


@app.get("/api/items")
def items(refresh: bool = False) -> dict[str, Any]:
    values = _library_items(force=refresh)
    return {
        "items": [item.public_dict() for item in values],
        "count": len(values),
        "library_root": str(default_library_root()),
        "translated_count": sum(1 for item in values if item.translated),
        "translation_provider": translation_health(),
        "video_pipeline": video_pipeline_health(),
    }


def _delete_one(video_id: str) -> dict[str, Any]:
    try:
        result = delete_douyin_item(video_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"视频删除失败：{exc}") from exc
    if not result:
        raise HTTPException(status_code=404, detail=f"未找到视频 {video_id}")
    _invalidate_library_cache()
    return result


@app.put("/api/items/{video_id}/status")
def update_video_status(video_id: str, request: VideoStatusRequest) -> dict[str, Any]:
    with _item_lock(video_id):
        item = _library_item(video_id)
        if not item:
            raise HTTPException(status_code=404, detail="未找到该视频")
        try:
            save_workflow_status(item, request.status)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except OSError as exc:
            raise HTTPException(status_code=500, detail="视频状态保存失败，请检查素材目录写入权限") from exc
        _invalidate_library_cache()
        return {"item": item.public_dict(), "message": "工作台状态已保存；TikTok 发布状态与实际文件保持不变"}


@app.delete("/api/items/{video_id}")
def delete_item(video_id: str) -> dict[str, Any]:
    with CAPTURE_LOCK, DUB_LOCK, _item_lock(video_id):
        result = _delete_one(video_id)
    return {**result, "message": f"视频 {video_id} 及相关文件已删除"}


@app.post("/api/delete-selected")
def delete_selected(request: BatchDeleteRequest) -> dict[str, Any]:
    results = []
    video_ids = list(dict.fromkeys(str(value).strip() for value in request.video_ids if str(value).strip()))
    with CAPTURE_LOCK, DUB_LOCK:
        for video_id in video_ids:
            try:
                with _item_lock(video_id):
                    result = _delete_one(video_id)
                results.append({"video_id": video_id, "ok": True, **result})
            except HTTPException as exc:
                results.append({"video_id": video_id, "ok": False, "error": exc.detail})
    return {
        "results": results,
        "success_count": sum(1 for result in results if result["ok"]),
        "failure_count": sum(1 for result in results if not result["ok"]),
        "freed_bytes": sum(result.get("freed_bytes", 0) for result in results),
    }


@app.post("/api/settings/library-root")
def update_library_root(request: LibraryRootRequest) -> dict[str, Any]:
    try:
        selected = set_library_root(request.path)
        _invalidate_library_cache()
        values = _library_items(force=True, root=selected)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"目录设置保存失败：{exc}") from exc
    return {
        "library_root": str(selected),
        "item_count": len(values),
        "message": f"目录已切换，发现 {len(values)} 条抖音素材",
    }


@app.post("/api/capture")
def capture(request: CaptureRequest) -> dict[str, Any]:
    with CAPTURE_LOCK:
        try:
            result = capture_douyin_video(
                request.share_text,
                root=default_library_root(),
                force=request.force,
                strategy=request.strategy,
                download_workers=request.download_workers,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"抖音视频抓取失败：{exc}") from exc
    _invalidate_library_cache()
    item = _library_item(result.video_id, force=True)
    return {
        "capture": result.as_dict(),
        "item": item.public_dict() if item else {},
        "message": "视频已在素材库中" if result.cached else "视频已下载并写入素材库",
    }


@app.post("/api/capture-jobs")
def create_capture_job(request: CaptureRequest) -> dict[str, Any]:
    return _start_capture_job(request)


@app.get("/api/capture-jobs/{job_id}")
def capture_job_status(job_id: str) -> dict[str, Any]:
    return _capture_job_public(job_id)


def _translate_one(
    video_id: str,
    *,
    force: bool,
    refresh_result: bool = True,
    asr_model: str = "auto",
    progress_callback: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    item = _library_item(video_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"未找到视频 {video_id}")
    from .spoken_translation import spoken_cache_current

    if item.translated and spoken_cache_current(item, asr_model) and not force:
        return {"cached": True, "item": item.public_dict()}
    with _item_lock(video_id):
        # Recheck after waiting for another request.
        current = _library_item(video_id)
        if current and current.translated and spoken_cache_current(current, asr_model) and not force:
            return {"cached": True, "item": current.public_dict()}
        if not current:
            raise HTTPException(status_code=404, detail=f"未找到视频 {video_id}")
        try:
            from .spoken_translation import translate_spoken_item

            translated = translate_spoken_item(current, model=asr_model, force=force, progress_callback=progress_callback)
            save_translation(current, translated)
            _invalidate_library_cache()
        except HTTPException:
            raise
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not refresh_result:
        return {"cached": False, "item": {}}
    updated = _library_item(video_id, force=True)
    return {"cached": False, "item": updated.public_dict() if updated else {}}


@app.post("/api/translate/{video_id}")
def translate(video_id: str, request: TranslateRequest) -> dict[str, Any]:
    return _translate_one(video_id, force=request.force, asr_model=request.asr_model)


@app.post("/api/translation-jobs")
def create_translation_job(request: BatchTranslateRequest) -> dict[str, Any]:
    return _start_translation_job(
        request.video_ids,
        force=request.force,
        workers=request.workers,
        asr_model=request.asr_model,
    )


@app.get("/api/translation-jobs/{job_id}")
def translation_job_status(job_id: str) -> dict[str, Any]:
    return _translation_job_public(job_id)


@app.post("/api/translate-all")
def translate_all(request: TranslateRequest) -> dict[str, Any]:
    results = _translate_many(
        [item.video_id for item in _library_items()],
        force=request.force,
        workers=request.workers,
        asr_model=request.asr_model,
    )
    return {
        "results": results,
        "success_count": sum(1 for result in results if result["ok"]),
        "failure_count": sum(1 for result in results if not result["ok"]),
    }


@app.post("/api/translate-selected")
def translate_selected(request: BatchTranslateRequest) -> dict[str, Any]:
    video_ids = list(dict.fromkeys(str(value).strip() for value in request.video_ids if str(value).strip()))
    results = _translate_many(video_ids, force=request.force, workers=request.workers, asr_model=request.asr_model)
    return {
        "results": results,
        "success_count": sum(1 for result in results if result["ok"]),
        "failure_count": sum(1 for result in results if not result["ok"]),
    }


def _dub_one(
    video_id: str,
    request: DubRequest,
    *,
    progress_callback: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    item = _library_item(video_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"未找到视频 {video_id}")
    if not item.video_path:
        raise HTTPException(status_code=400, detail="这条素材缺少本地视频文件")
    if not item.translated:
        if progress_callback:
            progress_callback(1, "正在补充英文翻译")
        _translate_one(video_id, force=False, asr_model=request.asr_model, progress_callback=progress_callback)
        item = _library_item(video_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"未找到视频 {video_id}")
    if progress_callback:
        progress_callback(2, "正在等待成片编码资源")
    with DUB_LOCK:
        try:
            manifest = create_dubbed_video(
                item,
                voice_name=request.voice_name,
                voice_rate=request.voice_rate,
                quality=request.quality,
                subtitle_mode=request.subtitle_mode,
                asr_model=request.asr_model,
                encoder=request.encoder,
                preserve_original_audio=request.preserve_original_audio,
                original_audio_volume=request.original_audio_volume,
                duck_original_audio=request.duck_original_audio,
                force=request.force,
                progress_callback=progress_callback,
            )
            _invalidate_library_cache()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    updated = _library_item(video_id, force=True)
    return {"manifest": manifest, "item": updated.public_dict() if updated else {}}


@app.post("/api/dub-jobs")
def create_dub_job(request: BatchDubRequest) -> dict[str, Any]:
    return _start_dub_job(request.video_ids, request)


@app.get("/api/dub-jobs/{job_id}")
def dub_job_status(job_id: str) -> dict[str, Any]:
    return _dub_job_public(job_id)


@app.post("/api/dub/{video_id}")
def dub_video(video_id: str, request: DubRequest) -> dict[str, Any]:
    return _dub_one(video_id, request)


@app.post("/api/dub-selected")
def dub_selected(request: BatchDubRequest) -> dict[str, Any]:
    results = []
    video_ids = list(dict.fromkeys(str(value).strip() for value in request.video_ids if str(value).strip()))
    for video_id in video_ids:
        try:
            result = _dub_one(video_id, request)
            results.append(
                {
                    "video_id": video_id,
                    "ok": True,
                    "output_video": result["manifest"].get("output_video"),
                }
            )
        except HTTPException as exc:
            results.append({"video_id": video_id, "ok": False, "error": exc.detail})
    return {
        "results": results,
        "success_count": sum(1 for result in results if result["ok"]),
        "failure_count": sum(1 for result in results if not result["ok"]),
    }


@app.put("/api/translation/{video_id}")
def edit_translation(video_id: str, edit: ManualTranslation) -> dict[str, Any]:
    item = _library_item(video_id)
    if not item:
        raise HTTPException(status_code=404, detail=f"未找到视频 {video_id}")
    hashtags = [tag if tag.startswith("#") else f"#{tag}" for tag in edit.hashtags]
    tiktok_caption = "\n\n".join(
        part for part in (edit.caption_en.strip(), " ".join(hashtags)) if part
    )
    payload = dict(item.translation or {})
    payload.update({
        "caption_en": edit.caption_en.strip(),
        "transcript_en": edit.transcript_en.strip(),
        "hashtags": hashtags,
        "tiktok_caption": tiktok_caption,
        "provider": ((item.translation or {}).get("provider") or {"name": "manual"}),
        "created_at": ((item.translation or {}).get("created_at")),
        "edited_manually": True,
    })
    save_translation(item, payload)
    _invalidate_library_cache()
    updated = _library_item(video_id, force=True)
    return {"item": updated.public_dict() if updated else {}}


@app.get("/api/media/{video_id}")
def media(video_id: str) -> FileResponse:
    item = _library_item(video_id)
    if not item or not item.video_path:
        raise HTTPException(status_code=404, detail="该条目没有本地视频")
    path = Path(item.video_path).resolve()
    root = default_library_root().resolve()
    if root not in path.parents or not path.exists():
        raise HTTPException(status_code=404, detail="视频文件不在素材目录内")
    stat = path.stat()
    return FileResponse(
        path,
        stat_result=stat,
        headers={"Cache-Control": "private, max-age=86400"},
        content_disposition_type="inline",
    )


@app.get("/api/dubbed-media/{video_id}")
def dubbed_media(video_id: str) -> FileResponse:
    item = _library_item(video_id)
    if not item or not item.dubbed_video_path:
        raise HTTPException(status_code=404, detail="该条目还没有英文成片")
    path = Path(item.dubbed_video_path).resolve()
    root = default_library_root().resolve()
    if root not in path.parents or not path.exists():
        raise HTTPException(status_code=404, detail="英文成片不在当前素材目录内")
    stat = path.stat()
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"{video_id}_en_dubbed.mp4",
        stat_result=stat,
        headers={"Cache-Control": "private, max-age=86400"},
        content_disposition_type="inline",
    )


def _workflow_capture(share_text: str) -> dict[str, Any]:
    with CAPTURE_LOCK:
        result = capture_douyin_video(
            share_text,
            root=default_library_root(),
            force=False,
            strategy="balanced",
            download_workers=4,
        )
    _invalidate_library_cache()
    return result.as_dict()


def _no_speech_detail(detail: Any) -> bool:
    text = str(detail or "").lower()
    return any(
        marker in text
        for marker in (
            "未检测到", "没有清晰口播", "no speech", "speech segments",
            "英文字幕片段", "响应包含空英文", "缺失片段或重复编号",
        )
    )


def _workflow_translate_speech(video_id: str) -> dict[str, Any]:
    try:
        result = _translate_one(video_id, force=False, asr_model="auto")
    except HTTPException as exc:
        if exc.status_code in {400, 502, 503, 504} and _no_speech_detail(exc.detail):
            raise NoSpeechDetected(str(exc.detail)) from exc
        raise RuntimeError(str(exc.detail)) from exc
    return {**result, "speech_detected": True}


def _workflow_translate_caption(video_id: str) -> dict[str, Any]:
    item = _library_item(video_id)
    if not item:
        raise RuntimeError(f"未找到视频 {video_id}")
    if not str(item.caption_zh or "").strip():
        raise RuntimeError("这条视频没有可翻译的发布文案")
    translated = translate_item(replace(item, transcript_zh=""))
    save_translation(item, translated)
    _invalidate_library_cache()
    return {
        "caption": str(translated.get("tiktok_caption") or translated.get("caption_en") or ""),
        "translation": translated,
    }


def _workflow_dub(video_id: str) -> dict[str, Any]:
    # Speech-mode Smart workflow replaces the source voice; mixing the source
    # soundtrack back in also mixes the original Chinese speech back in.
    result = _dub_one(
        video_id,
        DubRequest(preserve_original_audio=False, original_audio_volume=0),
    )
    manifest = result.get("manifest") or {}
    item = result.get("item") or {}
    path = str(
        manifest.get("output_video")
        or item.get("dubbed_video_path")
        or ""
    )
    return {"media_path": path, "manifest": manifest}


def _workflow_get_item(video_id: str) -> dict[str, Any]:
    item = _library_item(video_id, force=True)
    if not item:
        raise RuntimeError(f"未找到视频 {video_id}")
    value = item.public_dict()
    translation = value.get("translation") or {}
    value["caption_en"] = str(
        translation.get("tiktok_caption")
        or translation.get("caption_en")
        or ""
    )
    return value


def _workflow_recommend_music(item: Any) -> list[dict[str, Any]]:
    value = item if isinstance(item, dict) else {}
    translation = value.get("translation") or {}
    content_text = "\n".join(
        str(part).strip()
        for part in (
            value.get("caption_zh"),
            value.get("transcript_zh"),
            translation.get("caption_en"),
            translation.get("transcript_en"),
        )
        if str(part or "").strip()
    )
    chart = load_us_hot_songs(refresh=False)
    songs = list(chart.get("songs") or [])
    recommendations, _ = recommend_us_hot_songs(content_text, songs, limit=3)
    return recommendations


def _workflow_services() -> WorkflowServices:
    return WorkflowServices(
        capture=_workflow_capture,
        translate_speech=_workflow_translate_speech,
        translate_caption=_workflow_translate_caption,
        dub=_workflow_dub,
        get_item=_workflow_get_item,
        recommend_music=_workflow_recommend_music,
    )


def _run_workflow_job(job_id: str) -> None:
    try:
        run_workflow(WORKFLOW_STORE, job_id, _workflow_services())
    except Exception:
        # run_workflow has already persisted the stage and error for the UI.
        pass


def _start_workflow_thread(job_id: str) -> None:
    threading.Thread(
        target=_run_workflow_job,
        args=(job_id,),
        name=f"workflow-{job_id[:8]}",
        daemon=True,
    ).start()


def _workflow_public_label(
    job: dict[str, Any], publish_jobs: dict[str, dict[str, Any]] | None = None
) -> dict[str, Any]:
    job = dict(job)
    video_id = str(job.get("video_id") or (job.get("result") or {}).get("video_id") or "")
    publish_job = (publish_jobs or {}).get(video_id) if publish_jobs is not None else load_publish_job(video_id)
    if str((publish_job or {}).get("workflow_job_id") or "") != job["job_id"]:
        publish_job = {}
    job["publish_status"] = str((publish_job or {}).get("status") or "").upper()
    job["publish_fail_reason"] = str((publish_job or {}).get("fail_reason") or "")
    job["published_via_api"] = job["status"] == "completed" and job["publish_status"] in {"PUBLISH_COMPLETE", "SUCCESS"}
    job["published_manually"] = False
    if re.fullmatch(r"\d{12,24}", video_id):
        root = default_library_root().resolve()
        path = (root / "translations" / video_id / "workflow_status.json").resolve()
        if root in path.parents:
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                job["published_manually"] = isinstance(value, dict) and value.get("status") == "published"
            except (OSError, ValueError, UnicodeError):
                pass
    return job


def _prune_completed_workflows() -> None:
    """Keep the newest 20 API-confirmed local videos; never delete unconfirmed work."""
    with COMPLETED_RETENTION_LOCK:
        all_jobs = WORKFLOW_STORE.list(limit=100000)
        by_video: dict[str, list[dict[str, Any]]] = {}
        for job in all_jobs:
            video_id = str(job.get("video_id") or "")
            if video_id:
                by_video.setdefault(video_id, []).append(job)
        groups = []
        for video_id, related in by_video.items():
            if not all(job["status"] == "completed" for job in related):
                continue
            publish_job = load_publish_job(video_id)
            if str(publish_job.get("status") or "").upper() not in {"PUBLISH_COMPLETE", "SUCCESS"}:
                continue
            if len(related) == 1 and str(publish_job.get("workflow_job_id") or "") not in {"", related[0]["job_id"]}:
                continue
            latest = max(related, key=lambda job: (job["updated_at"], job["job_id"]))
            groups.append(latest)
        groups.sort(key=lambda job: (job["updated_at"], job["job_id"]), reverse=True)
        for old in groups[COMPLETED_RETENTION_LIMIT:]:
            try:
                workflow_delete_video(old["job_id"])
            except (HTTPException, OSError):
                # Keep the record for a later retry instead of silently losing it.
                continue


def _schedule_completed_retention() -> None:
    threading.Thread(target=_prune_completed_workflows, name="workflow-retention", daemon=True).start()


def _complete_workflow_publish(video_id: str, publish_job: dict[str, Any]) -> None:
    if str(publish_job.get("status") or "").upper() not in {"PUBLISH_COMPLETE", "SUCCESS"}:
        return
    workflow_job_id = str(publish_job.get("workflow_job_id") or "")
    if not workflow_job_id:
        return
    changed = False
    for job in WORKFLOW_STORE.list(limit=100000):
        if job["job_id"] != workflow_job_id or str(job.get("video_id") or "") != video_id or job["status"] != "ready":
            continue
        result = dict(job.get("result") or {})
        result["published_at"] = str(publish_job.get("updated_at") or datetime.now(timezone.utc).isoformat())
        WORKFLOW_STORE.update(
            job["job_id"], status="completed", stage="published", progress=100,
            message="TikTok API 已确认发布", result=result,
        )
        changed = True
    if changed:
        _schedule_completed_retention()


def _reconcile_publish_statuses(jobs: list[dict[str, Any]], publish_jobs: dict[str, dict[str, Any]]) -> None:
    """Reconcile saved successes immediately and check pending remote jobs off-request."""
    candidates = []
    now = time.monotonic()
    for job in jobs:
        video_id = str(job.get("video_id") or "")
        publish_job = publish_jobs.get(video_id) or {}
        if str(publish_job.get("workflow_job_id") or "") != job["job_id"]:
            continue
        status = str(publish_job.get("status") or "").upper()
        if job["status"] == "ready" and status == "QUEUED" and not publish_job.get("publish_id"):
            try:
                queued_at = datetime.fromisoformat(str(publish_job.get("updated_at") or ""))
                if queued_at.tzinfo is None:
                    queued_at = queued_at.replace(tzinfo=timezone.utc)
                stale = (datetime.now(timezone.utc) - queued_at).total_seconds() >= 600
            except ValueError:
                stale = False
            active_name = f"workflow-publish-{job['job_id'][:8]}"
            if stale and not any(thread.name == active_name and thread.is_alive() for thread in threading.enumerate()):
                publish_job = save_publish_job(video_id, {
                    "status": "FAILED",
                    "fail_reason": "发布任务在服务重启后未完成，请重新提交",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
                publish_jobs[video_id] = publish_job
                status = "FAILED"
        if job["status"] == "ready" and status in {"PUBLISH_COMPLETE", "SUCCESS"}:
            _complete_workflow_publish(video_id, publish_job)
        elif job["status"] == "ready" and publish_job.get("publish_id") and status in {"PROCESSING_UPLOAD", "PROCESSING_DOWNLOAD", "SEND_TO_USER_INBOX"}:
            if now - PUBLISH_RECONCILE_AT.get(video_id, 0) >= 15:
                candidates.append(video_id)
    if not candidates or not PUBLISH_RECONCILE_LOCK.acquire(blocking=False):
        return
    selected = list(dict.fromkeys(candidates))[:3]
    for video_id in selected:
        PUBLISH_RECONCILE_AT[video_id] = now

    def worker() -> None:
        try:
            for video_id in selected:
                try:
                    tiktok_publish_status(video_id)
                except (HTTPException, OSError):
                    pass
        finally:
            PUBLISH_RECONCILE_LOCK.release()

    threading.Thread(target=worker, name="tiktok-status-reconcile", daemon=True).start()


def _workflow_or_404(job_id: str) -> dict[str, Any]:
    job = WORKFLOW_STORE.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="工作流任务不存在")
    return job


@app.post("/api/workflows")
def create_workflow(request: CreateWorkflowRequest) -> dict[str, Any]:
    job = WORKFLOW_STORE.create(request.share_text.strip(), request.mode)
    _start_workflow_thread(job["job_id"])
    return {"job": job}


@app.get("/api/workflows")
def list_workflows(limit: int = 100) -> dict[str, Any]:
    jobs = WORKFLOW_STORE.list(limit=max(1, min(200, int(limit))))
    publish_jobs = load_publish_jobs()
    _reconcile_publish_statuses(jobs, publish_jobs)
    jobs = WORKFLOW_STORE.list(limit=max(1, min(200, int(limit))))
    return {"jobs": [_workflow_public_label(job, publish_jobs) for job in jobs], "count": len(jobs)}


@app.get("/api/workflows/{job_id}")
def workflow_detail(job_id: str) -> dict[str, Any]:
    return {"job": _workflow_public_label(_workflow_or_404(job_id))}


@app.put("/api/workflows/{job_id}/status")
def workflow_local_status(job_id: str, request: VideoStatusRequest) -> dict[str, Any]:
    job = _workflow_or_404(job_id)
    if job["status"] in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="请等待当前视频处理结束后再标记")
    if request.status == "published" and job["status"] not in {"ready", "completed"}:
        raise HTTPException(status_code=409, detail="只有已完成处理的视频可以标记为已发布")
    video_id = str(job.get("video_id") or (job.get("result") or {}).get("video_id") or "")
    if not video_id:
        raise HTTPException(status_code=409, detail="该任务尚未抓取到视频")
    result = update_video_status(video_id, request)
    return {"job": _workflow_public_label(job), "message": result["message"]}


@app.delete("/api/workflows/{job_id}/video")
def workflow_delete_video(job_id: str) -> dict[str, Any]:
    job = _workflow_or_404(job_id)
    video_id = str(job.get("video_id") or (job.get("result") or {}).get("video_id") or "")
    related = WORKFLOW_STORE.list(limit=100000)
    if job["status"] in {"queued", "running"} or any(
        other.get("video_id") == video_id and video_id and other["status"] in {"queued", "running"}
        for other in related
    ):
        raise HTTPException(status_code=409, detail="请等待视频相关任务处理结束后再删除")
    publish_job = load_publish_job(video_id) if video_id else None
    if publish_job and publish_job.get("status") not in {"FAILED", "PUBLISH_COMPLETE", "SUCCESS"}:
        raise HTTPException(status_code=409, detail="视频发布正在处理或状态待确认，请确认发布结束后再删除")
    result = {"message": "任务记录已删除"}
    if video_id and _library_item(video_id):
        result = delete_item(video_id)
    removed = []
    for other in related:
        if other["job_id"] == job_id or (video_id and other.get("video_id") == video_id):
            if WORKFLOW_STORE.delete(other["job_id"]):
                removed.append(other["job_id"])
    return {**result, "deleted_job_ids": removed}


@app.post("/api/workflows/{job_id}/retry")
def retry_workflow(job_id: str) -> dict[str, Any]:
    job = _workflow_or_404(job_id)
    if job["status"] in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="任务仍在处理中")
    job = WORKFLOW_STORE.update(
        job_id,
        status="queued",
        stage="capture",
        progress=0,
        message="任务已重新进入队列",
        error="",
        video_id=job.get("video_id") or (job.get("result") or {}).get("video_id"),
        result={},
    )
    _start_workflow_thread(job_id)
    return {"job": job}


@app.post("/api/workflows/{job_id}/cancel")
def cancel_workflow(job_id: str) -> dict[str, Any]:
    job = _workflow_or_404(job_id)
    if job["status"] not in {"queued", "running"}:
        raise HTTPException(status_code=409, detail="该任务已结束")
    job = WORKFLOW_STORE.update(
        job_id,
        status="cancelled",
        stage="cancelled",
        message="任务已取消",
        error="",
    )
    return {"job": job}


def _workflow_publish_media(
    job_id: str,
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    job = _workflow_or_404(job_id)
    if job["status"] not in {"ready", "completed"}:
        raise HTTPException(status_code=409, detail="视频仍在处理中")
    result = job.get("result") or {}
    path_value = str(result.get("media_path") or "").strip()
    if not path_value:
        raise HTTPException(status_code=404, detail="任务没有可发布的视频")
    path = Path(path_value).resolve()
    root = default_library_root().resolve()
    if root not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="发布视频不在当前素材目录内")
    return job, result, path


def _workflow_download_filename(result: dict[str, Any], path: Path) -> str:
    video_id = re.sub(r"[^A-Za-z0-9_-]", "", str(result.get("video_id") or "video")) or "video"
    suffix = "en" if result.get("media_kind") == "dubbed" else "original"
    extension = path.suffix.lower() if path.suffix.lower() in {".mp4", ".mov"} else ".mp4"
    return f"{video_id}_{suffix}{extension}"



def _signed_workflow_media_url(
    config: TikTokConfig,
    job_id: str,
    *,
    lifetime_seconds: int = 21_600,
    variant: str = "",
) -> str:
    if not config.media_base_url.lower().startswith("https://"):
        raise TikTokAPIError("TikTok 媒体基础地址必须使用 HTTPS")
    if not config.media_signing_secret:
        raise TikTokAPIError("TikTok 媒体签名密钥尚未配置")
    expires = int(time.time()) + lifetime_seconds
    signature = _tiktok_media_signature(
        f"workflow:{job_id}", expires, config.media_signing_secret, variant=variant
    )
    base = config.media_base_url.rsplit("/", 1)[0]
    url = (
        f"{base}/tiktok-workflow-media/{quote(job_id, safe='')}.mp4"
        f"?expires={expires}&signature={signature}"
    )
    if variant:
        url += f"&variant={quote(variant, safe='')}"
    return url


@app.get("/tiktok-workflow-media/{job_id}.mp4", include_in_schema=False)
def tiktok_workflow_public_media(
    job_id: str,
    expires: int,
    signature: str,
    variant: str = "",
) -> FileResponse:
    config = TikTokConfig.load()
    now = int(time.time())
    if not config.media_signing_secret or expires < now or expires > now + 86_400:
        raise HTTPException(status_code=403, detail="TikTok 媒体链接已失效")
    expected = _tiktok_media_signature(
        f"workflow:{job_id}", expires, config.media_signing_secret, variant=variant
    )
    if not hmac.compare_digest(signature, expected):
        raise HTTPException(status_code=403, detail="TikTok 媒体签名无效")
    _, _, media_path = _workflow_publish_media(job_id)
    if variant:
        try:
            media_path = resolve_mixed_variant(media_path, variant)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(media_path, media_type="video/mp4")


def _run_workflow_direct_publish(job_id: str, request: TikTokPublishRequest) -> None:
    try:
        job, result, media_path = _workflow_publish_media(job_id)
        video_id = str(result.get("video_id") or job.get("video_id") or "").strip()
        item = _library_item(video_id)
        if not item:
            raise HTTPException(status_code=404, detail="发布素材已不在当前视频目录中")
        _publish_tiktok_media(
            item,
            media_path,
            request,
            video_id=video_id,
            pull_media_url_factory=lambda variant: _signed_workflow_media_url(
                _tiktok_config(), job_id, variant=variant
            ),
        )
    except HTTPException as exc:
        current = WORKFLOW_STORE.get(job_id) or {}
        video_id = str(current.get("video_id") or "").strip()
        if video_id:
            detail = exc.detail
            if isinstance(detail, dict):
                detail = detail.get("message") or str(detail)
            save_publish_job(
                video_id,
                {
                    "status": "FAILED",
                    "fail_reason": str(detail),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
    except Exception as exc:
        current = WORKFLOW_STORE.get(job_id) or {}
        video_id = str(current.get("video_id") or "").strip()
        if video_id:
            save_publish_job(
                video_id,
                {
                    "status": "FAILED",
                    "fail_reason": str(exc),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                },
            )


def _start_workflow_direct_publish(job_id: str, request: TikTokPublishRequest) -> None:
    threading.Thread(
        target=_run_workflow_direct_publish,
        args=(job_id, request.model_copy(deep=True)),
        name=f"workflow-publish-{job_id[:8]}",
        daemon=True,
    ).start()


@app.post("/api/workflows/{job_id}/publish", status_code=202)
def workflow_direct_publish(job_id: str, request: TikTokPublishRequest) -> dict[str, Any]:
    job, result, media_path = _workflow_publish_media(job_id)
    video_id = str(result.get("video_id") or job.get("video_id") or "").strip()
    if not video_id:
        raise HTTPException(status_code=404, detail="任务缺少可发布的视频编号")
    current = load_publish_job(video_id)
    if str(current.get("workflow_job_id") or "") == job_id:
        status = str(current.get("status") or "").upper()
        if status in {"QUEUED", "PROCESSING_UPLOAD", "PROCESSING_DOWNLOAD"}:
            return {"job": current, "message": "API 直发任务正在进行"}
        if status in {"PUBLISH_COMPLETE", "SUCCESS"}:
            raise HTTPException(status_code=409, detail="该视频已通过 API 发布，请勿重复提交")
    queued = save_publish_job(
        video_id,
        {
            "status": "QUEUED",
            "workflow_job_id": job_id,
            "publish_id": "",
            "title": request.title.strip(),
            "privacy_level": request.privacy_level,
            "fail_reason": "",
            "uploaded_bytes": 0,
            "total_bytes": media_path.stat().st_size,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    _start_workflow_direct_publish(job_id, request)
    return {"job": queued, "message": "API 直发已进入后台队列，可关闭页面"}


@app.get("/api/workflows/{job_id}/publish-status")
def workflow_direct_publish_status(job_id: str) -> dict[str, Any]:
    job, result, _ = _workflow_publish_media(job_id)
    video_id = str(result.get("video_id") or job.get("video_id") or "").strip()
    current = load_publish_job(video_id)
    if not current:
        return {"job": {}, "message": "该任务还没有 API 直发记录"}
    if not str(current.get("publish_id") or "").strip():
        return {"job": current}
    return tiktok_publish_status(video_id)


@app.get("/api/workflows/{job_id}/publish-package")
def workflow_publish_package(job_id: str) -> dict[str, Any]:
    _, result, path = _workflow_publish_media(job_id)
    package = {
        "video_id": str(result.get("video_id") or ""),
        "caption": str(result.get("caption") or ""),
        "media_kind": str(result.get("media_kind") or "original"),
        "media_url": f"/api/workflows/{quote(job_id, safe='')}/download",
        "download_filename": _workflow_download_filename(result, path),
        "music_recommendations": list(result.get("music_recommendations") or [])[:3],
    }
    return {"package": package}


@app.get("/api/workflows/{job_id}/download")
def workflow_download(job_id: str) -> FileResponse:
    _, result, path = _workflow_publish_media(job_id)
    return FileResponse(
        path,
        media_type="video/mp4" if path.suffix.lower() == ".mp4" else None,
        filename=_workflow_download_filename(result, path),
        content_disposition_type="attachment",
        headers={"Cache-Control": "private, max-age=3600"},
    )


@app.post("/api/workflows/{job_id}/studio")
def workflow_studio(job_id: str, request: TikTokStudioRequest) -> dict[str, Any]:
    job, result, path = _workflow_publish_media(job_id)
    caption = request.caption.strip() or str(result.get("caption") or "").strip()
    if utf16_length(caption) > 2200:
        raise HTTPException(status_code=400, detail="TikTok 文案超过 2200 个 UTF-16 字符")
    suggestions = list(result.get("music_recommendations") or [])
    first = suggestions[0] if suggestions and isinstance(suggestions[0], dict) else {}
    music_query = request.music_query.strip() or str(
        first.get("tiktok_search_query") or ""
    ).strip()
    music_title = request.music_title.strip() or str(first.get("title") or "").strip()
    music_artist = request.music_artist.strip() or str(first.get("artist") or "").strip()
    try:
        studio_job_value = launch_studio_assist(
            video_id=str(result.get("video_id") or job.get("video_id") or ""),
            video_path=path,
            caption=caption,
            visibility=request.visibility,
            music_query=music_query,
            music_title=music_title,
            music_artist=music_artist,
        )
    except (RuntimeError, ValueError, OSError) as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {
        "job": studio_job_value,
        "message": "已打开 TikTok Studio，视频和文案正在自动填入，请确认后发布。",
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "douyin_translate_app.app:app",
        host=os.getenv("TRANSLATE_HOST", "127.0.0.1"),
        port=int(os.getenv("TRANSLATE_PORT", "8765")),
        reload=False,
    )
