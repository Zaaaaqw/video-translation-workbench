from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue


_PROGRESS_BASE = 0
_PROGRESS_SPAN = 100


def _escape_filter_path(path: str | Path) -> str:
    value = Path(path).resolve().as_posix()
    value = value.replace("\\", "/")
    value = value.replace(":", r"\:")
    value = value.replace("'", r"\'")
    value = value.replace(",", r"\,")
    value = value.replace("[", r"\[").replace("]", r"\]")
    return value


def _quality_profile(value: str) -> dict[str, str]:
    quality = str(value or "high").strip().lower()
    profiles = {
        "standard": {"quality": "standard", "preset": "veryfast", "crf": "21", "nvenc_preset": "p3", "cq": "22", "audio_bitrate": "192k"},
        "high": {"quality": "high", "preset": "medium", "crf": "14", "nvenc_preset": "p6", "cq": "15", "audio_bitrate": "256k"},
        "ultra": {"quality": "ultra", "preset": "slow", "crf": "12", "nvenc_preset": "p7", "cq": "13", "audio_bitrate": "320k"},
    }
    if quality not in profiles:
        raise ValueError("Unknown rendering quality: " + quality)
    return profiles[quality]


def _atempo_filter(rate: float) -> str:
    """Build a legal FFmpeg atempo chain for any positive playback rate."""
    remaining = float(rate)
    if remaining <= 0:
        raise ValueError("Audio playback rate must be positive")
    factors: list[float] = []
    while remaining < 0.5:
        factors.append(0.5)
        remaining /= 0.5
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    if not factors or abs(remaining - 1.0) > 0.0000001:
        factors.append(remaining)
    return ",".join(f"atempo={factor:.8f}" for factor in factors)


def _original_audio_mix_filter(playback_rate: float, volume: float, ducking: bool) -> str:
    """Mix time-aligned source audio below the English voice track."""
    level = max(0.0, min(1.0, float(volume)))
    source = (
        f"[0:a:0]{_atempo_filter(playback_rate)},aresample=48000,"
        f"aformat=sample_fmts=fltp:channel_layouts=stereo,volume={level:.4f}[original]"
    )
    voice_format = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    if ducking:
        return ";".join(
            (
                source,
                f"[1:a:0]{voice_format},asplit=2[voice_mix][voice_sidechain]",
                "[original][voice_sidechain]sidechaincompress=threshold=0.020:ratio=6:attack=20:release=350[original_ducked]",
                "[voice_mix][original_ducked]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,alimiter=limit=0.95[aout]",
            )
        )
    return ";".join(
        (
            source,
            f"[1:a:0]{voice_format}[voice_mix]",
            "[voice_mix][original]amix=inputs=2:duration=first:dropout_transition=2:normalize=0,alimiter=limit=0.95[aout]",
        )
    )


def _emit_progress(percent: int, message: str) -> None:
    mapped = _PROGRESS_BASE + int(_PROGRESS_SPAN * max(0, min(100, int(percent))) / 100)
    payload = {"progress": max(0, min(100, mapped)), "message": str(message)}
    print("DUB_PROGRESS=" + json.dumps(payload, ensure_ascii=False), flush=True)


def _fallback_srt(script: str, duration: float, output: Path) -> None:
    sentences = [
        part.strip()
        for part in re.split(r"(?<=[.!?])\s+|\n+", script.strip())
        if part.strip()
    ] or [script.strip()]
    total = sum(max(len(part.split()), 1) for part in sentences)
    start = 0.0
    blocks = []

    def stamp(seconds: float) -> str:
        millis = max(0, round(seconds * 1000))
        hours, remainder = divmod(millis, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        secs, ms = divmod(remainder, 1000)
        return f"{hours:02}:{minutes:02}:{secs:02},{ms:03}"

    for index, sentence in enumerate(sentences, 1):
        if index == len(sentences):
            end = duration
        else:
            end = min(duration, start + duration * (max(len(sentence.split()), 1) / total))
        blocks.append(f"{index}\n{stamp(start)} --> {stamp(end)}\n{sentence}\n")
        start = end
    output.write_text("\n".join(blocks), encoding="utf-8")


def _timed_segments_srt(segments: list[dict], duration_ratio: float, duration: float, output: Path) -> None:
    blocks: list[str] = []
    for segment in segments:
        text = str(segment.get("text_en") or "").strip()
        if not text:
            continue
        start = max(0.0, min(duration, float(segment.get("start") or 0) * duration_ratio))
        end = max(start + 0.08, min(duration, float(segment.get("end") or 0) * duration_ratio))
        if start >= duration:
            continue
        end = min(duration, end)
        blocks.append(
            f"{len(blocks) + 1}\n{_format_stamp(start)} --> {_format_stamp(end)}\n{text}\n"
        )
    if not blocks:
        raise RuntimeError("Timed English subtitle segments are empty")
    output.write_text("\n".join(blocks), encoding="utf-8")


def _word_boundaries_srt(boundaries: list[dict], output: Path, max_words: int = 8) -> None:
    cues: list[dict] = []
    current: dict | None = None
    for boundary in boundaries:
        text = str(boundary.get("text") or "").strip()
        if not text:
            continue
        start = max(0.0, float(boundary.get("offset") or 0) / 10_000_000)
        end = max(start + 0.04, float((boundary.get("offset") or 0) + (boundary.get("duration") or 0)) / 10_000_000)
        new_word_count = max(1, len(text.split()))
        should_flush = bool(
            current
            and (
                current["words"] + new_word_count > max_words
                or start - current["end"] > 0.45
                or end - current["start"] > 3.4
                or re.search(r"[.!?]$", current["text"])
            )
        )
        if should_flush and current:
            cues.append(current)
            current = None
        if current is None:
            if cues:
                start = max(start, float(cues[-1]["end"]))
                end = max(start + 0.04, end)
            current = {"start": start, "end": end, "text": text, "words": new_word_count}
        else:
            separator = "" if re.match(r"^[,.;:!?]", text) else " "
            current["text"] += separator + text
            current["end"] = end
            current["words"] += new_word_count
    if current:
        cues.append(current)
    if not cues:
        raise RuntimeError("TTS word boundaries are empty")
    blocks = [
        f"{index}\n{_format_stamp(cue['start'])} --> {_format_stamp(cue['end'])}\n{cue['text']}\n"
        for index, cue in enumerate(cues, 1)
    ]
    output.write_text("\n".join(blocks), encoding="utf-8")


def _parse_stamp(value: str) -> float:
    hours, minutes, remainder = value.replace(".", ",").split(":")
    seconds, millis = remainder.split(",")
    return int(hours) * 3600 + int(minutes) * 60 + int(seconds) + int(millis) / 1000


def _format_stamp(seconds: float) -> str:
    millis = max(0, round(seconds * 1000))
    hours, remainder = divmod(millis, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, ms = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{ms:03}"


def _normalize_srt_for_short_video(path: Path, max_words: int = 9) -> None:
    raw_blocks = re.split(r"\r?\n\s*\r?\n", path.read_text(encoding="utf-8-sig").strip())
    cues: list[dict] = []
    for block in raw_blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if len(lines) < 3 or "-->" not in lines[1]:
            continue
        start_text, end_text = [part.strip() for part in lines[1].split("-->", 1)]
        cues.append(
            {
                "start": _parse_stamp(start_text),
                "end": _parse_stamp(end_text),
                "text": " ".join(lines[2:]),
            }
        )

    merged: list[dict] = []
    index = 0
    while index < len(cues):
        cue = dict(cues[index])
        if (
            cue["text"].rstrip().endswith(" No.")
            and index + 1 < len(cues)
            and re.match(r"^\d+\b", cues[index + 1]["text"])
        ):
            cue["text"] += " " + cues[index + 1]["text"]
            cue["end"] = cues[index + 1]["end"]
            index += 1
        merged.append(cue)
        index += 1

    normalized: list[dict] = []
    for cue in merged:
        # Numeric ranges are a single visual token. A non-breaking hyphen stops
        # libass from wrapping ``11-12`` into ``11`` and ``-12`` across lines.
        cue["text"] = re.sub(r"(?<=\d)[\-–—](?=\d)", "‑", cue["text"])
        words = cue["text"].split()
        chunks = [words[i : i + max_words] for i in range(0, len(words), max_words)] or [[]]
        total_words = max(len(words), 1)
        cursor = cue["start"]
        for chunk_index, chunk in enumerate(chunks):
            if chunk_index == len(chunks) - 1:
                end = cue["end"]
            else:
                end = cursor + (cue["end"] - cue["start"]) * (len(chunk) / total_words)
            normalized.append({"start": cursor, "end": end, "text": " ".join(chunk)})
            cursor = end

    blocks = [
        f"{idx}\n{_format_stamp(cue['start'])} --> {_format_stamp(cue['end'])}\n{cue['text']}\n"
        for idx, cue in enumerate(normalized, 1)
    ]
    path.write_text("\n".join(blocks), encoding="utf-8")


def _edge_voice_name(value: str) -> str:
    return re.sub(r"-(?:Female|Male)$", "", value.strip(), flags=re.IGNORECASE)


def _edge_rate(value: float) -> str:
    percent = round((float(value) - 1.0) * 100)
    return f"{percent:+d}%"


async def _synthesize_edge_tts(
    text: str,
    voice_name: str,
    voice_rate: float,
    output: Path,
) -> list[dict]:
    import edge_tts

    communicator = edge_tts.Communicate(
        text=text,
        voice=_edge_voice_name(voice_name),
        rate=_edge_rate(voice_rate),
    )
    boundaries: list[dict] = []
    with output.open("wb") as audio_file:
        async for chunk in communicator.stream():
            if chunk["type"] == "audio":
                audio_file.write(chunk["data"])
            elif chunk["type"] in {"WordBoundary", "SentenceBoundary"}:
                boundaries.append(dict(chunk))
    return boundaries


async def _synthesize_with_retry(
    text: str,
    voice_name: str,
    voice_rate: float,
    output: Path,
    *,
    timeout_seconds: float = 90,
    attempts: int = 2,
) -> list[dict]:
    last_error: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
            if output.exists():
                output.unlink()
            return await asyncio.wait_for(
                _synthesize_edge_tts(text, voice_name, voice_rate, output),
                timeout=max(10.0, float(timeout_seconds)),
            )
        except Exception as exc:
            last_error = exc
            if attempt >= max(1, attempts):
                break
            _emit_progress(16, f"英文配音连接超时，正在重试（{attempt + 1}/{attempts}）")
            await asyncio.sleep(min(5, attempt * 2))
    raise RuntimeError(f"英文配音生成超时或连接失败：{last_error}")


def _ffmpeg_progress_seconds(line: str) -> float | None:
    key, separator, raw_value = line.strip().partition("=")
    if not separator:
        return None
    try:
        if key in {"out_time_us", "out_time_ms"}:
            return max(0.0, float(raw_value) / 1_000_000)
        if key == "out_time":
            hours, minutes, seconds = raw_value.split(":", 2)
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (TypeError, ValueError):
        return None
    return None


def _probe_media(ffmpeg: str, path: Path) -> dict:
    completed = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    details = completed.stderr or completed.stdout
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", details)
    if not duration_match:
        raise RuntimeError(f"读取媒体时长失败：{path.name}")
    hours, minutes, seconds = duration_match.groups()
    duration = int(hours) * 3600 + int(minutes) * 60 + float(seconds)

    width = height = 0
    fps = 30.0
    video_line = next((line for line in details.splitlines() if "Video:" in line), "")
    size_match = re.search(r"(?<!\d)(\d{2,5})x(\d{2,5})(?!\d)", video_line)
    fps_match = re.search(r"(\d+(?:\.\d+)?)\s*fps", video_line)
    if size_match:
        width, height = (int(value) for value in size_match.groups())
    if fps_match:
        fps = float(fps_match.group(1))
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "fps": fps,
        "has_audio": any("Audio:" in line for line in details.splitlines()),
    }


def _available_encoders(ffmpeg: str) -> set[str]:
    try:
        completed = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
        )
        details = (completed.stdout or "") + (completed.stderr or "")
        return {name for name in ("h264_nvenc", "h264_qsv", "h264_amf", "libx264") if name in details}
    except Exception:
        return {"libx264"}


def _select_encoder(ffmpeg: str, requested: str) -> str:
    requested = str(requested or "auto").strip().lower()
    encoders = _available_encoders(ffmpeg)
    if requested in {"auto", "gpu"}:
        for candidate in ("h264_nvenc", "h264_qsv", "h264_amf"):
            if candidate in encoders:
                return candidate
    return "libx264"


def _video_codec_args(encoder: str, profile: dict[str, str]) -> list[str]:
    if encoder == "h264_nvenc":
        return ["-c:v", encoder, "-preset", profile["nvenc_preset"], "-rc", "vbr", "-cq", profile["cq"], "-b:v", "0"]
    if encoder == "h264_qsv":
        return ["-c:v", encoder, "-preset", "medium", "-global_quality", profile["cq"]]
    if encoder == "h264_amf":
        return ["-c:v", encoder, "-quality", "quality", "-rc", "cqp", "-qp_i", profile["cq"], "-qp_p", profile["cq"]]
    return ["-c:v", "libx264", "-preset", profile["preset"], "-crf", profile["crf"]]


def _run_ffmpeg_encode(command: list[str], *, audio_duration: float, job: dict) -> tuple[int, str, str]:
    started_at = time.monotonic()
    completed = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    ffmpeg_output: list[str] = []
    output_queue: Queue[str | None] = Queue()

    def read_ffmpeg_output() -> None:
        try:
            assert completed.stdout is not None
            for value in completed.stdout:
                output_queue.put(value)
        finally:
            output_queue.put(None)

    threading.Thread(target=read_ffmpeg_output, name="ffmpeg-progress", daemon=True).start()
    output_closed = False
    last_activity_at = time.monotonic()
    encode_error = ""
    encode_timeout = float(job.get("encode_timeout_seconds") or 1500)
    stall_timeout = float(job.get("encode_stall_timeout_seconds") or 120)
    while completed.poll() is None or not output_closed or not output_queue.empty():
        try:
            line = output_queue.get(timeout=0.5)
        except Empty:
            now = time.monotonic()
            if completed.poll() is None and now - started_at > encode_timeout:
                encode_error = "视频编码达到时间上限，任务已结束；请改用标准清晰度后重试"
                completed.kill()
                break
            if completed.poll() is None and now - last_activity_at > stall_timeout:
                encode_error = "视频编码连续 2 分钟没有进展，任务已结束；请检查视频文件后重试"
                completed.kill()
                break
            continue
        if line is None:
            output_closed = True
            continue
        last_activity_at = time.monotonic()
        ffmpeg_output.append(line)
        if len(ffmpeg_output) > 500:
            del ffmpeg_output[:100]
        encoded_seconds = _ffmpeg_progress_seconds(line)
        if encoded_seconds is not None and audio_duration > 0:
            percent = 45 + int(min(1.0, encoded_seconds / audio_duration) * 47)
            _emit_progress(percent, f"正在编码高清画面，已处理 {min(encoded_seconds, audio_duration):.1f}/{audio_duration:.1f} 秒")
    return completed.wait(), "".join(ffmpeg_output), encode_error


def run_job(job_path: Path) -> dict:
    global _PROGRESS_BASE, _PROGRESS_SPAN
    job = json.loads(job_path.read_text(encoding="utf-8-sig"))
    _PROGRESS_BASE = max(0, min(100, int(job.get("progress_base") or 0)))
    _PROGRESS_SPAN = max(1, min(100 - _PROGRESS_BASE, int(job.get("progress_span") or 100)))
    ffmpeg = str(job["ffmpeg"])

    input_video = Path(job["input_video"]).resolve()
    output_dir = Path(job["output_dir"]).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    audio_path = output_dir / "voice_en.mp3"
    subtitle_path = output_dir / "subtitles_en.srt"
    output_video = output_dir / "video_en_dubbed.mp4"
    manifest_path = output_dir / "dub_manifest.json"
    script = str(job["script"]).strip()
    quality_profile = _quality_profile(str(job.get("quality") or "high"))
    preserve_original_audio = bool(job.get("preserve_original_audio", True))
    original_audio_volume = max(0.0, min(1.0, float(job.get("original_audio_volume", 0.28))))
    duck_original_audio = bool(job.get("duck_original_audio", True))
    _emit_progress(8, "正在准备原视频和英文口播稿")
    video_info = _probe_media(ffmpeg, input_video)
    if not int(video_info.get("width") or 0) or not int(video_info.get("height") or 0):
        raise RuntimeError("原素材缺少视频画面流，请重新抓取该视频")

    # A failed MoneyPrinterTurbo subtitle alignment returns without overwriting
    # the SRT. Remove prior intermediates so fallback generation cannot reuse a
    # stale subtitle file from an earlier script.
    for stale_path in (audio_path, subtitle_path, output_video, manifest_path):
        if stale_path.exists():
            stale_path.unlink()

    _emit_progress(14, "正在连接英文配音服务")
    word_boundaries = asyncio.run(
        _synthesize_with_retry(
            script,
            str(job["voice_name"]),
            float(job["voice_rate"]),
            audio_path,
            timeout_seconds=float(job.get("tts_timeout_seconds") or 90),
            attempts=int(job.get("tts_attempts") or 2),
        )
    )
    if not audio_path.exists() or audio_path.stat().st_size == 0:
        raise RuntimeError("英文配音组件没有生成音频")

    _emit_progress(30, "英文配音已生成，正在读取音视频参数")
    audio_info = _probe_media(ffmpeg, audio_path)
    audio_duration = float(audio_info["duration"])
    video_duration = float(video_info["duration"])
    width, height = int(video_info["width"]), int(video_info["height"])
    source_fps = float(video_info["fps"] or 30)
    if video_duration <= 0 or audio_duration <= 0:
        raise RuntimeError("Invalid source video or generated audio duration")
    duration_ratio = audio_duration / video_duration
    timed_segments = list(job.get("timed_segments") or [])
    if word_boundaries:
        _word_boundaries_srt(word_boundaries, subtitle_path)
    elif timed_segments:
        _timed_segments_srt(timed_segments, duration_ratio, audio_duration, subtitle_path)
    else:
        _fallback_srt(script, audio_duration, subtitle_path)
    _normalize_srt_for_short_video(subtitle_path)
    source_has_audio = bool(video_info["has_audio"])
    mix_original_audio = bool(preserve_original_audio and source_has_audio and original_audio_volume > 0)
    if mix_original_audio:
        _emit_progress(42, "英文字幕已生成，正在保留原视频音乐并混合英文旁白")
    else:
        _emit_progress(42, "精确英文字幕已生成，正在启动视频编码")
    # libass uses a virtual ASS canvas (normally 384x288) and then scales that
    # canvas to the video.  These values are therefore ASS units, not output
    # pixels.  Eight units renders at roughly 28 px on a 1024 px-high portrait
    # video; a 60-unit bottom margin keeps English above baked-in source captions.
    font_size = max(7, min(11, round(float(job.get("subtitle_font_size", 8)))))
    margin_v = max(42, min(80, round(float(job.get("subtitle_margin_v", 60)))))
    subtitle_file = _escape_filter_path(subtitle_path)
    force_style = (
        f"FontName=Arial,FontSize={font_size},PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BackColour=&H00000000,"
        f"BorderStyle=1,Outline=1,Shadow=1,Alignment=2,MarginV={margin_v}"
    )
    video_filter = (
        f"setpts={duration_ratio:.10f}*PTS,"
        f"subtitles=filename='{subtitle_file}':force_style='{force_style}'"
    )
    command_prefix = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-progress",
        "pipe:1",
        "-nostats",
        "-i",
        str(input_video),
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
    ]
    if mix_original_audio:
        original_playback_rate = video_duration / audio_duration
        command_prefix.extend(
            [
                "-filter_complex",
                _original_audio_mix_filter(
                    original_playback_rate,
                    original_audio_volume,
                    duck_original_audio,
                ),
                "-map",
                "[aout]",
            ]
        )
    else:
        command_prefix.extend(["-map", "1:a:0"])
    command_prefix.extend(["-vf", video_filter])
    command_suffix = [
        "-c:a",
        "aac",
        "-b:a",
        quality_profile["audio_bitrate"],
        "-pix_fmt",
        "yuv420p",
        "-r",
        f"{source_fps:g}",
        "-movflags",
        "+faststart",
        "-shortest",
        str(output_video),
    ]
    encoder_requested = str(job.get("encoder") or "auto").strip().lower()
    available = _available_encoders(ffmpeg)
    encoder_candidates = ["libx264"]
    if encoder_requested in {"auto", "gpu"}:
        encoder_candidates = [
            value for value in ("h264_nvenc", "h264_qsv", "h264_amf") if value in available
        ] + ["libx264"]
    return_code, ffmpeg_output, encode_error = 1, "", ""
    encoder = "libx264"
    for attempt, candidate in enumerate(encoder_candidates, 1):
        encoder = candidate
        if attempt > 1:
            _emit_progress(44, f"正在切换备用编码器 {encoder}")
        if output_video.exists():
            output_video.unlink()
        _emit_progress(43, f"正在使用 {'GPU' if encoder != 'libx264' else 'CPU'} 编码器 {encoder}")
        command = command_prefix + _video_codec_args(encoder, quality_profile) + command_suffix
        return_code, ffmpeg_output, encode_error = _run_ffmpeg_encode(
            command, audio_duration=audio_duration, job=job
        )
        if return_code == 0 and not encode_error:
            break
    if encode_error:
        raise RuntimeError(encode_error)
    if return_code != 0:
        raise RuntimeError("FFmpeg failed: " + ffmpeg_output[-2000:])
    if not output_video.exists() or output_video.stat().st_size < 10_000:
        raise RuntimeError("FFmpeg output video is missing or empty")

    _emit_progress(95, "视频编码完成，正在校验成片")
    rendered = _probe_media(ffmpeg, output_video)
    rendered_duration = float(rendered["duration"])
    rendered_width = int(rendered["width"] or width)
    rendered_height = int(rendered["height"] or height)
    has_audio = bool(rendered["has_audio"])
    if rendered_width != width or rendered_height != height:
        raise RuntimeError("输出分辨率与原片不一致，校验失败")
    if not has_audio or abs(rendered_duration - audio_duration) > 1.2:
        raise RuntimeError("Rendered video validation failed")

    manifest = {
        "status": "complete",
        "render_recipe": "detail-v2",
        "source_media_version": str(job.get("source_media_version") or ""),
        "source_resolution": [width, height],
        "source_fps": source_fps,
        "video_id": str(job["video_id"]),
        "source_fingerprint": job["source_fingerprint"],
        "input_video": str(input_video),
        "output_video": str(output_video),
        "audio_file": str(audio_path),
        "subtitle_file": str(subtitle_path),
        "voice_name": job["voice_name"],
        "voice_rate": float(job["voice_rate"]),
        "quality": quality_profile["quality"],
        "subtitle_mode": str(job.get("subtitle_mode") or "caption"),
        "speech_fallback": bool(job.get("speech_fallback")),
        "timed_segment_count": len(timed_segments),
        "voice_boundary_count": len(word_boundaries),
        "asr_model_requested": str(job.get("asr_model_requested") or "auto"),
        "encoder_requested": encoder_requested,
        "encoder": encoder,
        "preserve_original_audio": preserve_original_audio,
        "original_audio_volume": original_audio_volume,
        "duck_original_audio": duck_original_audio,
        "source_has_audio": source_has_audio,
        "source_audio_mixed": mix_original_audio,
        "video_crf": int(quality_profile["crf"]),
        "encoder_preset": (
            quality_profile["preset"]
            if encoder == "libx264"
            else quality_profile["nvenc_preset"]
            if encoder == "h264_nvenc"
            else "medium"
            if encoder == "h264_qsv"
            else "quality"
        ),
        "audio_bitrate": quality_profile["audio_bitrate"],
        "script": script,
        "source_duration": video_duration,
        "audio_duration": audio_duration,
        "rendered_duration": rendered_duration,
        "visual_speed_factor": video_duration / audio_duration,
        "resolution": [rendered_width, rendered_height],
        "created_at": datetime.now(timezone.utc).astimezone().isoformat(),
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    completion = "英文配音、英文字幕和原视频音乐成片已生成" if mix_original_audio else "英文配音和英文字幕成片已生成"
    _emit_progress(100, completion)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", required=True)
    args = parser.parse_args()
    result = run_job(Path(args.job))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
