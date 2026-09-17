from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .job_store import WorkflowJobStore


class NoSpeechDetected(RuntimeError):
    """Signals that smart processing should preserve the original audio."""


class _WorkflowCancelled(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkflowServices:
    capture: Callable[[str], Any]
    translate_speech: Callable[[str], Any]
    translate_caption: Callable[[str], Any]
    dub: Callable[[str], Any]
    get_item: Callable[[str], Any]
    recommend_music: Callable[[Any], list[dict[str, Any]]] | None = None


def _value(source: Any, *names: str, default: Any = None) -> Any:
    if source is None:
        return default
    for name in names:
        if isinstance(source, dict) and name in source:
            return source[name]
        if hasattr(source, name):
            return getattr(source, name)
    return default


def _path_value(source: Any, *names: str) -> str:
    value = _value(source, *names, default="")
    if isinstance(value, Path):
        return str(value)
    return str(value or "")


def _ensure_active(store: WorkflowJobStore, job_id: str) -> None:
    current = store.get(job_id)
    if current is not None and current["status"] == "cancelled":
        raise _WorkflowCancelled(job_id)


def run_workflow(
    store: WorkflowJobStore,
    job_id: str,
    services: WorkflowServices,
) -> dict[str, Any]:
    job = store.get(job_id)
    if job is None:
        raise KeyError(job_id)
    if job["status"] == "cancelled":
        return {}
    mode = job["mode"]
    if mode not in {"smart", "original", "trending"}:
        raise ValueError(f"不支持的处理模式: {mode}")

    stage = "capture"
    try:
        store.update(
            job_id,
            status="running",
            stage=stage,
            progress=5,
            message="正在抓取原视频",
            error="",
        )
        video_id = str(job.get("video_id") or "")
        existing_item = services.get_item(video_id) if video_id else None
        original_path = _path_value(existing_item, "video_path", "media_path")
        if video_id and original_path and Path(original_path).is_file():
            capture = existing_item
            store.update(job_id, progress=25, message="已读取本地原视频，跳过重复抓取")
        else:
            capture = services.capture(job["share_text"])
            _ensure_active(store, job_id)
            video_id = str(_value(capture, "video_id", default="") or "")
            if not video_id:
                raise RuntimeError("抓取结果缺少视频 ID")
            original_path = _path_value(capture, "video_path", "media_path")
            store.update(
                job_id,
                video_id=video_id,
                progress=25,
                message="原视频已就绪",
            )

        effective_mode = "original"
        speech_detected = False
        translated = None
        rendered = None

        if mode == "original":
            stage = "caption"
            store.update(
                job_id,
                stage=stage,
                progress=30,
                message="正在翻译发布文案",
            )
            translated = services.translate_caption(video_id)
            _ensure_active(store, job_id)
            store.update(job_id, progress=60, message="英文发布文案已生成")
        else:
            stage = "speech"
            store.update(
                job_id,
                stage=stage,
                progress=30,
                message="正在识别并翻译中文口播",
            )
            try:
                speech = services.translate_speech(video_id)
                _ensure_active(store, job_id)
                speech_detected = bool(
                    _value(speech, "speech_detected", default=True)
                )
                if not speech_detected:
                    raise NoSpeechDetected("未检测到清晰口播")
                store.update(job_id, progress=60, message="英文口播与字幕已生成")
            except NoSpeechDetected:
                stage = "caption"
                store.update(
                    job_id,
                    stage=stage,
                    progress=40,
                    message="未检测到口播，正在翻译发布文案",
                )
                translated = services.translate_caption(video_id)
                _ensure_active(store, job_id)
                store.update(job_id, progress=60, message="已自动保留原声")
            else:
                stage = "dub"
                store.update(
                    job_id,
                    stage=stage,
                    progress=65,
                    message="正在生成英文配音字幕成片",
                )
                rendered = services.dub(video_id)
                _ensure_active(store, job_id)
                effective_mode = "dubbed"
                store.update(job_id, progress=95, message="英文成片已生成")

        stage = "prepare"
        store.update(
            job_id,
            stage=stage,
            progress=98,
            message="正在准备发布信息",
        )
        item = services.get_item(video_id)
        _ensure_active(store, job_id)

        if effective_mode == "dubbed":
            media_path = _path_value(rendered, "media_path", "video_path", "dubbed_video_path")
        else:
            media_path = _path_value(item, "video_path", "media_path") or original_path
        if not media_path:
            raise RuntimeError("处理结果缺少视频文件路径")

        caption = str(
            _value(
                item,
                "caption_en",
                "tiktok_caption_en",
                "translated_caption",
                default="",
            )
            or _value(translated, "caption", "caption_en", default="")
            or ""
        )
        recommendations: list[dict[str, Any]] = []
        if mode == "trending" and services.recommend_music is not None:
            recommendations = list(services.recommend_music(item) or [])[:3]
            _ensure_active(store, job_id)

        result = {
            "video_id": video_id,
            "effective_mode": effective_mode,
            "speech_detected": speech_detected,
            "media_kind": "dubbed" if effective_mode == "dubbed" else "original",
            "media_path": media_path,
            "caption": caption,
            "music_recommendations": recommendations,
        }
        store.update(
            job_id,
            status="ready",
            stage="publish",
            progress=100,
            message="可以发布",
            error="",
            result=result,
        )
        return result
    except _WorkflowCancelled:
        return {}
    except Exception as exc:
        store.update(
            job_id,
            status="failed",
            stage=stage,
            message="处理失败，可从当前阶段重试",
            error=str(exc),
        )
        raise
