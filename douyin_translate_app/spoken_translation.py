from __future__ import annotations

from dataclasses import replace
from threading import Lock

from .content_store import default_library_root, _file_version
from .speech_pipeline import prepare_timed_translation
from .translator import translate_item

SPEECH_LOCK = Lock()


def spoken_cache_current(item, model="auto"):
    t = item.translation or {}
    return bool(t.get("transcript_source") == "video_speech" and t.get("speech_media_version") == _file_version(item.video_path) and t.get("asr_model_requested", "auto") == model and t.get("speech_transcript_en"))


def translate_spoken_item(item, *, model="auto", force=False, progress_callback=None):
    if not item.video_path:
        raise ValueError("请先导入带有说话声音的视频，再识别口播")
    if progress_callback:
        progress_callback(1, "正在等待本地口播识别资源")
    with SPEECH_LOCK:
        timed = prepare_timed_translation(
            item, output_dir=default_library_root() / "translations" / item.video_id,
            model=model, voice_rate=1.12, force=False, refresh_translation=force,
            progress_callback=progress_callback,
        )
    segments = timed.get("segments") or []
    zh = "\n".join(str(s.get("text_zh") or s.get("text_zh_raw") or "").strip() for s in segments).strip()
    en = "\n".join(str(s.get("text_en") or "").strip() for s in segments).strip()
    if not zh or not en:
        raise ValueError("未检测到清晰口播。请检查视频声音或更换识别模型；发布副标题仍保留，不用于代替口播。")
    result = dict(item.translation or {})
    if not result.get("caption_en") and item.caption_zh:
        caption = translate_item(replace(item, transcript_zh=""))
        result.update({k:caption[k] for k in ("caption_en", "hashtags", "tiktok_caption", "provider") if k in caption})
    result.update({
        "transcript_source": "video_speech",
        "speech_media_version": _file_version(item.video_path),
        "speech_transcript_zh": zh, "speech_transcript_en": en,
        "transcript_en": en, "speech_segments_path": str(default_library_root() / "translations" / item.video_id / "asr_segments_en.json"),
        "asr_model_requested": model,
        "asr_model": timed.get("asr_model", ""), "asr_device": timed.get("asr_device", ""),
    })
    return result
