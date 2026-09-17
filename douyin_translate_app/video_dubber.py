from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Callable

from .content_store import DouyinItem, default_library_root, save_translation, _file_version
from .speech_pipeline import prepare_timed_translation, speech_pipeline_health
from .translator import adapt_transcript_for_dubbing


WORKER_PATH = Path(__file__).resolve().parent / "video_dubber_worker.py"
WORKER_PROGRESS_PREFIX = "DUB_PROGRESS="


def _parse_worker_progress(line: str) -> tuple[int, str] | None:
    value = str(line or "").strip()
    if not value.startswith(WORKER_PROGRESS_PREFIX):
        return None
    try:
        payload = json.loads(value[len(WORKER_PROGRESS_PREFIX) :])
        return max(0, min(100, int(payload.get("progress") or 0))), str(payload.get("message") or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _notify_progress(callback: Callable[[int, str], None] | None, percent: int, message: str) -> None:
    if callback is None:
        return
    try:
        callback(max(0, min(100, int(percent))), str(message))
    except Exception:
        pass


def find_workbench_ffmpeg() -> Path:
    configured = os.getenv("IMAGEIO_FFMPEG_EXE", "").strip()
    if configured and Path(configured).is_file():
        return Path(configured).resolve()
    try:
        import imageio_ffmpeg

        return Path(imageio_ffmpeg.get_ffmpeg_exe()).resolve()
    except Exception as exc:
        raise RuntimeError("工作台 FFmpeg 运行组件尚未安装") from exc


def video_pipeline_health() -> dict[str, Any]:
    ffmpeg = ""
    error = ""
    try:
        import edge_tts  # noqa: F401

        ffmpeg = str(find_workbench_ffmpeg())
    except Exception as exc:
        error = str(exc)
    return {
        "configured": bool(ffmpeg) and not error,
        "runtime": sys.executable,
        "ffmpeg": ffmpeg,
        "error": error,
        "default_voice": "en-US-AriaNeural-Female",
        "speech_recognition": speech_pipeline_health(),
    }


def probe_video_duration(video_path: str, *, timeout: int = 30) -> float:
    ffmpeg = find_workbench_ffmpeg()
    completed = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-i", str(Path(video_path).resolve())],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", completed.stderr)
    if not match:
        raise RuntimeError("读取原视频时长失败")
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def create_dubbed_video(
    item: DouyinItem,
    *,
    voice_name: str,
    voice_rate: float,
    quality: str = "high",
    subtitle_mode: str = "speech",
    asr_model: str = "auto",
    encoder: str = "auto",
    preserve_original_audio: bool = True,
    original_audio_volume: float = 0.28,
    duck_original_audio: bool = True,
    force: bool = False,
    timeout: int = 1800,
    progress_callback: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    _notify_progress(progress_callback, 2, "正在检查视频和翻译内容")
    if not item.video_path:
        raise ValueError("这条素材缺少本地视频文件")
    if not item.translation or not item.translated:
        raise ValueError("请先生成英文翻译")
    quality = str(quality or "high").strip().lower()
    if quality not in {"standard", "high", "ultra"}:
        raise ValueError("成片清晰度必须是 standard、high 或 ultra")
    subtitle_mode = str(subtitle_mode or "speech").strip().lower()
    if subtitle_mode not in {"speech", "caption"}:
        raise ValueError("字幕来源必须是 speech 或 caption")
    asr_model = str(asr_model or "auto").strip().lower()
    if asr_model not in {"auto", "small", "medium", "turbo"}:
        raise ValueError("本地语音模型必须是 auto、small、medium 或 turbo")
    encoder = str(encoder or "auto").strip().lower()
    if encoder not in {"auto", "gpu", "cpu"}:
        raise ValueError("视频编码器必须是 auto、gpu 或 cpu")
    preserve_original_audio = bool(preserve_original_audio)
    original_audio_volume = max(0.0, min(1.0, float(original_audio_volume)))
    duck_original_audio = bool(duck_original_audio)
    ffmpeg = find_workbench_ffmpeg()
    from .douyin_capture import _probe_downloaded_video

    source_probe = _probe_downloaded_video(Path(item.video_path), ffmpeg=str(ffmpeg))
    if not source_probe["has_video"]:
        if not item.source_url:
            raise ValueError("原素材仅包含音轨，请重新抓取这条视频")
        _notify_progress(progress_callback, 3, "检测到素材仅含音轨，正在自动重新抓取视频画面")
        from .douyin_capture import capture_douyin_video

        try:
            repaired = capture_douyin_video(
                item.source_url,
                root=default_library_root(),
                force=True,
                strategy="balanced",
                download_workers=4,
            )
        except Exception as exc:
            raise RuntimeError(f"原素材仅包含音轨，自动重新抓取未完成：{exc}") from exc
        item.video_path = str(repaired.video_path)
        source_probe = _probe_downloaded_video(Path(item.video_path), ffmpeg=str(ffmpeg))
        if not source_probe["has_video"]:
            raise RuntimeError("重新抓取结果仍缺少视频画面流")
        _notify_progress(progress_callback, 6, "视频画面已修复，继续生成英文成片")
    try:
        import edge_tts  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("工作台英文配音组件尚未安装") from exc

    existing = item.dub_manifest or {}
    if (
        not force
        and item.dubbed
        and existing.get("render_recipe") == "detail-v2"
        and existing.get("source_media_version") == _file_version(item.video_path)
        and existing.get("voice_name") == voice_name
        and float(existing.get("voice_rate") or 0) == float(voice_rate)
        and str(existing.get("quality") or "standard") == quality
        and str(existing.get("subtitle_mode") or "caption") == subtitle_mode
        and str(existing.get("asr_model_requested") or "auto") == asr_model
        and str(existing.get("encoder_requested") or "auto") == encoder
        and bool(existing.get("preserve_original_audio")) == preserve_original_audio
        and abs(float(existing.get("original_audio_volume") or 0.0) - original_audio_volume) < 0.0001
        and bool(existing.get("duck_original_audio")) == duck_original_audio
    ):
        _notify_progress(progress_callback, 100, "相同设置的英文成片已存在")
        return existing

    output_dir = default_library_root() / "translations" / item.video_id
    output_dir.mkdir(parents=True, exist_ok=True)
    _notify_progress(progress_callback, 4, "正在读取原视频时长")
    source_duration = probe_video_duration(item.video_path)
    translated = dict(item.translation)
    timed_segments: list[dict[str, Any]] = []
    if subtitle_mode == "speech":
        timed_translation = prepare_timed_translation(
            item,
            output_dir=output_dir,
            model=asr_model,
            voice_rate=voice_rate,
            # Re-rendering quality/voice settings should reuse the accurate
            # source-audio timeline; source fingerprints invalidate it safely.
            force=False,
            timeout=max(300, int(timeout * 0.65)),
            progress_callback=progress_callback,
        )
        timed_segments = list(timed_translation.get("segments") or [])
        if not timed_segments:
            raise ValueError("未识别到清晰口播；请检查视频声音或选择其他识别模型。副标题保留，不自动代替口播。")
        dub_script = " ".join(
            str(segment.get("text_en") or "").strip()
            for segment in timed_segments
            if str(segment.get("text_en") or "").strip()
        )
        if not dub_script:
            raise ValueError("口播英文为空，请重新识别并翻译视频口播。")
        translated["speech_transcript_zh"] = "\n".join(
            str(segment.get("text_zh") or segment.get("text_zh_raw") or "").strip()
            for segment in timed_segments
        ).strip()
        translated["speech_transcript_en"] = dub_script
        translated["transcript_en"] = dub_script
        translated["transcript_source"] = "video_speech"
        translated["speech_media_version"] = _file_version(item.video_path)
        translated["speech_segments_path"] = (
            str((output_dir / "asr_segments_en.json").resolve()) if timed_segments else ""
        )
        translated["asr_model"] = str(timed_translation.get("asr_model") or asr_model)
        translated["asr_device"] = str(timed_translation.get("asr_device") or "")
        save_translation(item, translated, root=default_library_root())
    else:
        cached_script = str(translated.get("dub_script_en") or "").strip()
        cached_duration = translated.get("dub_target_duration")
        cached_voice_rate = translated.get("dub_voice_rate")
        if (
            not force
            and cached_script
            and cached_duration
            and cached_voice_rate
            and abs(float(cached_duration) - source_duration) < 0.1
            and abs(float(cached_voice_rate) - float(voice_rate)) < 0.001
        ):
            dub_script = cached_script
        else:
            _notify_progress(progress_callback, 8, "正在适配英文口播时长")
            dub_script = adapt_transcript_for_dubbing(
                item,
                str(translated.get("transcript_en") or ""),
                target_duration_seconds=source_duration,
                voice_rate=voice_rate,
            )
            translated["dub_script_en"] = dub_script
            translated["dub_target_duration"] = source_duration
            translated["dub_voice_rate"] = float(voice_rate)
            save_translation(item, translated, root=default_library_root())
    job_path = output_dir / "dub_job.json"
    log_path = output_dir / "dub_worker.log"
    job = {
        "video_id": item.video_id,
        "source_fingerprint": item.source_fingerprint,
        "source_media_version": _file_version(item.video_path),
        "ffmpeg": str(ffmpeg),
        "input_video": item.video_path,
        "output_dir": str(output_dir.resolve()),
        "script": dub_script,
        "voice_name": voice_name,
        "voice_rate": float(voice_rate),
        "quality": quality,
        "subtitle_mode": subtitle_mode,
        "asr_model_requested": asr_model,
        "encoder": encoder,
        "preserve_original_audio": preserve_original_audio,
        "original_audio_volume": original_audio_volume,
        "duck_original_audio": duck_original_audio,
        "timed_segments": timed_segments,
        "speech_fallback": bool(subtitle_mode == "speech" and not timed_segments),
        "progress_base": 50 if subtitle_mode == "speech" else 0,
        "progress_span": 50 if subtitle_mode == "speech" else 100,
        "font_scale": 0.045,
        "tts_timeout_seconds": 90,
        "tts_attempts": 2,
        "encode_timeout_seconds": min(1500, max(300, int(timeout) - 60)),
    }
    job_path.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    _notify_progress(progress_callback, 50 if subtitle_mode == "speech" else 10, "成片工作进程已启动")
    process = subprocess.Popen(
        [sys.executable, str(WORKER_PATH), "--job", str(job_path)],
        cwd=str(Path(__file__).resolve().parents[1]),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        bufsize=1,
    )
    output_queue: Queue[str | None] = Queue()
    output_lines: list[str] = []

    def read_output() -> None:
        try:
            assert process.stdout is not None
            for line in process.stdout:
                output_queue.put(line)
        finally:
            output_queue.put(None)

    threading.Thread(target=read_output, name=f"dub-output-{item.video_id}", daemon=True).start()
    deadline = time.monotonic() + max(60, int(timeout))
    output_closed = False
    timed_out = False
    while process.poll() is None or not output_closed or not output_queue.empty():
        try:
            line = output_queue.get(timeout=0.5)
        except Empty:
            if time.monotonic() > deadline and process.poll() is None:
                timed_out = True
                process.kill()
                break
            continue
        if line is None:
            output_closed = True
            continue
        output_lines.append(line)
        parsed = _parse_worker_progress(line)
        if parsed:
            _notify_progress(progress_callback, parsed[0], parsed[1])
    try:
        return_code = process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        return_code = process.wait(timeout=5)
    worker_output = "".join(output_lines)
    log_path.write_text(worker_output, encoding="utf-8")
    manifest_path = output_dir / "dub_manifest.json"
    if timed_out:
        raise RuntimeError(f"英文成片任务运行超过 {max(1, int(timeout) // 60)} 分钟，任务已结束")
    if return_code != 0:
        details = (worker_output or "unknown worker error")[-2500:]
        raise RuntimeError(f"英文配音视频生成失败：{details}")
    if not manifest_path.exists():
        raise RuntimeError("配音任务结束但未生成清单文件")
    return json.loads(manifest_path.read_text(encoding="utf-8-sig"))
