from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
from importlib import metadata
from pathlib import Path
from queue import Empty, Queue
from typing import Any, Callable

from .content_store import DouyinItem, _file_version


APP_ROOT = Path(__file__).resolve().parents[1]
ASR_SCRIPT = Path(__file__).resolve().parent / "local_whisper_transcribe.py"
TRANSLATE_SCRIPT = Path(__file__).resolve().parent / "translate_asr_segments.py"
MODEL_ROOT = APP_ROOT / ".models" / "faster-whisper"
PROGRESS_PREFIX = "SPEECH_PROGRESS="


def _media_has_audio(path: Path) -> bool | None:
    """Return False for a valid media container with no audio; None if probing itself fails."""
    try:
        import av

        with av.open(str(path.resolve())) as container:
            return any(stream.type == "audio" for stream in container.streams)
    except Exception:
        return None


def speech_pipeline_health() -> dict[str, Any]:
    installed = importlib.util.find_spec("faster_whisper") is not None
    version = ""
    gpu_devices = 0
    if installed:
        try:
            version = metadata.version("faster-whisper")
        except metadata.PackageNotFoundError:
            pass
        try:
            import ctranslate2

            gpu_devices = int(ctranslate2.get_cuda_device_count())
        except Exception:
            pass
    return {
        "configured": installed,
        "faster_whisper": version,
        "gpu_devices": gpu_devices,
        "default_model": "turbo" if gpu_devices else "small",
        "model_cache": str(MODEL_ROOT.resolve()),
    }


def _parse_progress(line: str) -> tuple[int, str] | None:
    value = str(line or "").strip()
    if not value.startswith(PROGRESS_PREFIX):
        return None
    try:
        payload = json.loads(value[len(PROGRESS_PREFIX) :])
        return max(0, min(100, int(payload.get("progress") or 0))), str(payload.get("message") or "")
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def _run_stage(
    command: list[str],
    *,
    timeout: int,
    progress_start: int,
    progress_end: int,
    progress_callback: Callable[[int, str], None] | None,
) -> str:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    process = subprocess.Popen(
        command,
        cwd=str(APP_ROOT),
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

    threading.Thread(target=read_output, name="speech-stage-output", daemon=True).start()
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
        parsed = _parse_progress(line)
        if parsed and progress_callback:
            local_percent, message = parsed
            mapped = progress_start + int((progress_end - progress_start) * local_percent / 100)
            progress_callback(mapped, message)
    try:
        return_code = process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        return_code = process.wait(timeout=5)
    output = "".join(output_lines)
    if timed_out:
        raise RuntimeError(f"语音识别或分段翻译运行超过 {max(1, int(timeout) // 60)} 分钟")
    if return_code != 0:
        raise RuntimeError((output or "speech stage error")[-2500:])
    return output


def _cache_matches(payload: dict, item: DouyinItem, model: str, voice_rate: float) -> bool:
    requested = str(payload.get("asr_model_requested") or "")
    return (
        payload.get("source_fingerprint") == item.source_fingerprint
        and str(payload.get("source_media_version") or "") == _file_version(item.video_path)
        and (model == "auto" and requested == "auto" or requested == model)
        and abs(float(payload.get("voice_rate") or 0) - float(voice_rate)) < 0.001
        and bool(payload.get("segments"))
    )


def prepare_timed_translation(
    item: DouyinItem,
    *,
    output_dir: Path,
    model: str = "auto",
    voice_rate: float = 1.12,
    force: bool = False,
    refresh_translation: bool = False,
    timeout: int = 1200,
    progress_callback: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    health = speech_pipeline_health()
    if not health["configured"]:
        raise RuntimeError("本地语音识别组件尚未安装，请运行新版一键更新 EXE")
    output_dir = output_dir.resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    asr_path = output_dir / "asr_segments_zh.json"
    translated_path = output_dir / "asr_segments_en.json"
    reference_path = output_dir / "asr_reference_zh.txt"

    if not force and not refresh_translation and translated_path.is_file():
        try:
            cached = json.loads(translated_path.read_text(encoding="utf-8-sig"))
            if _cache_matches(cached, item, model, voice_rate):
                if progress_callback:
                    progress_callback(48, "已读取本地精确字幕缓存")
                return cached
        except (OSError, ValueError, TypeError):
            pass

    reference = "\n\n".join(
        part for part in (str(item.caption_zh or "").strip(), str(item.transcript_zh or "").strip()) if part
    )
    reference_path.write_text(reference + "\n", encoding="utf-8")
    asr_cached = False
    if not force and asr_path.is_file():
        try:
            existing_asr = json.loads(asr_path.read_text(encoding="utf-8-sig"))
            requested = str(existing_asr.get("requested_model") or "")
            asr_cached = (
                existing_asr.get("source_fingerprint") == item.source_fingerprint
                and str(existing_asr.get("source_media_version") or "") == _file_version(item.video_path)
                and (model == "auto" and requested == "auto" or requested == model)
                and (
                    bool(existing_asr.get("segments"))
                    or existing_asr.get("speech_detected") is False
                )
            )
        except (OSError, ValueError, TypeError):
            asr_cached = False

    if not asr_cached and _media_has_audio(Path(item.video_path)) is False:
        if progress_callback:
            progress_callback(49, "源视频没有音轨，已跳过口播识别并保留画面")
        asr_payload = {
            "source_fingerprint": item.source_fingerprint,
            "source_media_version": _file_version(item.video_path),
            "requested_model": model,
            "model": "none",
            "device": "none",
            "speech_detected": False,
            "no_audio_stream": True,
            "segments": [],
        }
        asr_path.write_text(json.dumps(asr_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        asr_cached = True

    if not asr_cached:
        if progress_callback:
            progress_callback(5, "正在启动本地原声识别")
        _run_stage(
            [
                sys.executable,
                str(ASR_SCRIPT),
                "--input",
                str(Path(item.video_path).resolve()),
                "--output-dir",
                str(output_dir),
                "--model",
                model,
                "--device",
                "auto",
                "--download-root",
                str(MODEL_ROOT.resolve()),
                "--source-fingerprint",
                item.source_fingerprint,
            ],
            timeout=max(300, int(timeout * 0.7)),
            progress_start=5,
            progress_end=34,
            progress_callback=progress_callback,
        )
    elif progress_callback:
        progress_callback(34, "已读取中文原声识别缓存")

    asr_payload = json.loads(asr_path.read_text(encoding="utf-8-sig"))
    if not asr_cached:
        asr_payload["source_media_version"] = _file_version(item.video_path)
        asr_path.write_text(json.dumps(asr_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if not asr_payload.get("segments"):
        if progress_callback:
            progress_callback(49, "未检测到清晰中文口播，发布副标题保留")
        return {
            "provider": {"name": "no-speech"},
            "source_fingerprint": item.source_fingerprint,
            "asr_model_requested": asr_payload.get("requested_model") or model,
            "asr_model": asr_payload.get("model") or model,
            "asr_device": asr_payload.get("device") or "",
            "voice_rate": float(voice_rate),
            "speech_detected": False,
            "fallback_to_caption": False,
            "segments": [],
        }

    if progress_callback:
        progress_callback(35, "正在把时间轴字幕翻译成英文")
    _run_stage(
        [
            sys.executable,
            str(TRANSLATE_SCRIPT),
            "--input",
            str(asr_path),
            "--reference",
            str(reference_path),
            "--output",
            str(translated_path),
            "--voice-rate",
            str(float(voice_rate)),
            "--source-fingerprint",
            item.source_fingerprint,
        ],
        timeout=max(180, int(timeout * 0.3)),
        progress_start=35,
        progress_end=49,
        progress_callback=progress_callback,
    )
    result = json.loads(translated_path.read_text(encoding="utf-8-sig"))
    if not result.get("segments"):
        raise RuntimeError("英文时间轴为空")
    result["source_media_version"] = _file_version(item.video_path)
    translated_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result
