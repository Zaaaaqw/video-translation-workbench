from __future__ import annotations

import hashlib
import json
import re
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .video_dubber import find_workbench_ffmpeg, probe_video_duration


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BGM_DIR = PROJECT_ROOT / "deployment" / "bgm_library"
TRACKS_FILE = BGM_DIR / "tracks.json"
SUPPORTED_AUDIO_SUFFIXES = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".opus"}
MAX_BGM_UPLOAD_BYTES = 80 * 1024 * 1024
MIXED_VARIANT_RE = re.compile(r"^tiktok_bgm_[a-f0-9]{16}_[a-f0-9]{12}\.mp4$")
_DB_LOCK = threading.RLock()

_CATEGORY_TERMS: dict[str, tuple[str, ...]] = {
    "travel": ("travel", "trip", "tour", "guide", "itinerary", "攻略", "旅行", "旅游", "打卡", "citywalk", "景点"),
    "city": ("city", "urban", "street", "metro", "shanghai", "上海", "城市", "街道", "地铁", "建筑"),
    "night": ("night", "skyline", "lights", "sunset", "evening", "夜", "夜景", "灯光", "日落", "外滩"),
    "food": ("food", "restaurant", "cafe", "coffee", "snack", "美食", "餐厅", "咖啡", "小吃"),
    "nature": ("nature", "garden", "park", "river", "lake", "自然", "公园", "花园", "江", "湖"),
    "culture": ("culture", "museum", "temple", "history", "art", "文化", "博物馆", "寺", "历史", "艺术"),
    "luxury": ("luxury", "fashion", "hotel", "shopping", "premium", "奢华", "时尚", "酒店", "购物"),
    "calm": ("calm", "relax", "slow", "peaceful", "soft", "安静", "放松", "慢", "治愈"),
    "upbeat": ("upbeat", "happy", "fun", "energetic", "bright", "欢乐", "活力", "轻快", "热闹"),
    "cinematic": ("cinematic", "epic", "dramatic", "atmospheric", "电影", "史诗", "氛围", "震撼"),
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def ensure_bgm_library() -> Path:
    BGM_DIR.mkdir(parents=True, exist_ok=True)
    if not TRACKS_FILE.exists():
        _write_db({"version": 1, "tracks": {}})
    readme = BGM_DIR / "README.txt"
    if not readme.exists():
        readme.write_text(
            "视频翻译工作台 BGM 曲库\n"
            "可在 TikTok 发布窗口上传本人创作或已获许可的 MP3/M4A/WAV 等音乐。\n"
            "文件会在发布前与英文旁白混音；TikTok 原生曲库请使用 Studio 辅助发布。\n",
            encoding="utf-8",
        )
    return BGM_DIR


def _load_db() -> dict[str, Any]:
    ensure_bgm_library()
    try:
        value = json.loads(TRACKS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        value = {"version": 1, "tracks": {}}
    if not isinstance(value, dict):
        value = {"version": 1, "tracks": {}}
    if not isinstance(value.get("tracks"), dict):
        value["tracks"] = {}
    return value


def _write_db(value: dict[str, Any]) -> None:
    BGM_DIR.mkdir(parents=True, exist_ok=True)
    temporary = TRACKS_FILE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(TRACKS_FILE)


def _csv_values(value: str | list[str] | tuple[str, ...]) -> list[str]:
    if isinstance(value, str):
        values = re.split(r"[,，;；\n]+", value)
    else:
        values = [str(item) for item in value]
    cleaned: list[str] = []
    for item in values:
        token = re.sub(r"\s+", " ", str(item).strip().lower())
        if token and token not in cleaned:
            cleaned.append(token[:80])
    return cleaned[:20]


def _path_track_id(path: Path) -> str:
    return hashlib.sha256(path.name.lower().encode("utf-8")).hexdigest()[:16]


def _safe_title(value: str, fallback: str) -> str:
    title = re.sub(r"\s+", " ", str(value or "").strip())[:120]
    return title or fallback[:120]


def _energy(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.5


def _public_track(path: Path, metadata: dict[str, Any]) -> dict[str, Any]:
    stat = path.stat()
    track_id = _path_track_id(path)
    return {
        "track_id": track_id,
        "title": _safe_title(metadata.get("title", ""), path.stem),
        "source_name": str(metadata.get("source_name") or path.name),
        "moods": _csv_values(metadata.get("moods") or []),
        "keywords": _csv_values(metadata.get("keywords") or []),
        "energy": _energy(metadata.get("energy", 0.5)),
        "rights_confirmed": bool(metadata.get("rights_confirmed", False)),
        "generated": bool(metadata.get("generated", False)),
        "size_bytes": stat.st_size,
        "version": f"{stat.st_mtime_ns:x}-{stat.st_size:x}",
        "media_url": f"/api/bgm/media/{track_id}",
        "filename": path.name,
    }


def list_bgm_tracks() -> list[dict[str, Any]]:
    with _DB_LOCK:
        db = _load_db()
        metadata_by_id = db.get("tracks") or {}
        tracks: list[dict[str, Any]] = []
        for path in sorted(BGM_DIR.iterdir(), key=lambda item: item.name.lower()):
            if not path.is_file() or path.suffix.lower() not in SUPPORTED_AUDIO_SUFFIXES:
                continue
            track_id = _path_track_id(path)
            metadata = metadata_by_id.get(track_id) or {}
            tracks.append(_public_track(path, metadata))
        return tracks


def get_bgm_track(track_id: str) -> dict[str, Any]:
    track_id = str(track_id or "").strip().lower()
    if not re.fullmatch(r"[a-f0-9]{16}", track_id):
        raise ValueError("BGM 编号格式错误")
    for track in list_bgm_tracks():
        if track["track_id"] == track_id:
            path = (BGM_DIR / track["filename"]).resolve()
            if BGM_DIR.resolve() not in path.parents or not path.is_file():
                break
            result = dict(track)
            result["path"] = str(path)
            return result
    raise ValueError("所选 BGM 已不存在，请刷新曲库")


def save_bgm_upload(
    filename: str,
    payload: bytes,
    *,
    title: str = "",
    moods: str = "",
    keywords: str = "",
    energy: float = 0.5,
    rights_confirmed: bool,
) -> dict[str, Any]:
    if not rights_confirmed:
        raise ValueError("请确认拥有该 BGM 的使用和发布权")
    suffix = Path(str(filename or "")).suffix.lower()
    if suffix not in SUPPORTED_AUDIO_SUFFIXES:
        raise ValueError("BGM 支持 MP3、M4A、AAC、WAV、FLAC、OGG 或 OPUS")
    if not payload:
        raise ValueError("上传的 BGM 文件为空")
    if len(payload) > MAX_BGM_UPLOAD_BYTES:
        raise ValueError("单个 BGM 文件最大 80MB")
    ensure_bgm_library()
    digest = hashlib.sha256(payload).hexdigest()
    target = (BGM_DIR / f"{digest[:24]}{suffix}").resolve()
    if BGM_DIR.resolve() not in target.parents:
        raise ValueError("BGM 保存路径校验失败")
    with _DB_LOCK:
        if not target.exists() or target.stat().st_size != len(payload):
            temporary = target.with_suffix(target.suffix + ".tmp")
            temporary.write_bytes(payload)
            temporary.replace(target)
        track_id = _path_track_id(target)
        db = _load_db()
        db["tracks"][track_id] = {
            "title": _safe_title(title, Path(filename).stem),
            "source_name": Path(filename).name[:200],
            "moods": _csv_values(moods),
            "keywords": _csv_values(keywords),
            "energy": _energy(energy),
            "rights_confirmed": True,
            "generated": False,
            "sha256": digest,
            "updated_at": _now_iso(),
        }
        _write_db(db)
    return get_bgm_track(track_id)


def register_generated_track(
    path: Path,
    *,
    title: str,
    moods: list[str],
    keywords: list[str],
    energy: float,
) -> dict[str, Any]:
    path = path.resolve()
    ensure_bgm_library()
    if BGM_DIR.resolve() not in path.parents or not path.is_file():
        raise ValueError("生成的 BGM 不在曲库目录")
    with _DB_LOCK:
        track_id = _path_track_id(path)
        db = _load_db()
        db["tracks"][track_id] = {
            "title": _safe_title(title, path.stem),
            "source_name": path.name,
            "moods": _csv_values(moods),
            "keywords": _csv_values(keywords),
            "energy": _energy(energy),
            "rights_confirmed": True,
            "generated": True,
            "updated_at": _now_iso(),
        }
        _write_db(db)
    return get_bgm_track(track_id)


def delete_bgm_track(track_id: str) -> None:
    track = get_bgm_track(track_id)
    path = Path(track["path"]).resolve()
    with _DB_LOCK:
        if BGM_DIR.resolve() not in path.parents:
            raise ValueError("BGM 删除路径校验失败")
        path.unlink(missing_ok=True)
        db = _load_db()
        db["tracks"].pop(track_id, None)
        _write_db(db)


def _content_categories(text: str) -> set[str]:
    lowered = str(text or "").lower()
    found: set[str] = set()
    for category, terms in _CATEGORY_TERMS.items():
        if any(term in lowered for term in terms):
            found.add(category)
    return found


def _target_energy(categories: set[str]) -> float:
    if categories & {"upbeat", "food"}:
        return 0.78
    if categories & {"night", "cinematic", "luxury"}:
        return 0.58
    if categories & {"calm", "nature", "culture"}:
        return 0.38
    return 0.62


def score_bgm_track(track: dict[str, Any], content_text: str) -> tuple[float, list[str]]:
    lowered = str(content_text or "").lower()
    categories = _content_categories(lowered)
    track_terms = set(_csv_values(track.get("moods") or [])) | set(_csv_values(track.get("keywords") or []))
    track_terms |= _content_categories(" ".join(track_terms) + " " + str(track.get("title") or ""))
    reasons: list[str] = []
    score = 0.0
    keyword_hits = [term for term in track.get("keywords") or [] if term and str(term).lower() in lowered]
    if keyword_hits:
        score += 12.0 * len(keyword_hits)
        reasons.append("关键词：" + "、".join(keyword_hits[:3]))
    category_hits = sorted(categories & track_terms)
    if category_hits:
        score += 8.0 * len(category_hits)
        reasons.append("氛围：" + "、".join(category_hits[:3]))
    energy_fit = max(0.0, 1.0 - abs(_energy(track.get("energy")) - _target_energy(categories)))
    score += energy_fit * 5.0
    if energy_fit >= 0.82:
        reasons.append("节奏匹配")
    stable = int(hashlib.sha256((lowered + str(track.get("track_id"))).encode("utf-8")).hexdigest()[:8], 16)
    score += (stable % 1000) / 10000.0
    return round(score, 4), reasons or ["通用旅行氛围"]


def match_bgm_tracks(content_text: str, *, limit: int = 5) -> list[dict[str, Any]]:
    ranked: list[dict[str, Any]] = []
    for track in list_bgm_tracks():
        score, reasons = score_bgm_track(track, content_text)
        value = dict(track)
        value["match_score"] = score
        value["match_reasons"] = reasons
        ranked.append(value)
    ranked.sort(key=lambda value: (-float(value["match_score"]), str(value["title"]).lower()))
    return ranked[: max(1, int(limit))]


def select_bgm_track(mode: str, track_id: str, content_text: str) -> dict[str, Any] | None:
    mode = str(mode or "none").strip().lower()
    if mode == "none":
        return None
    if mode == "track":
        track = get_bgm_track(track_id)
        score, reasons = score_bgm_track(track, content_text)
        track["match_score"] = score
        track["match_reasons"] = reasons
        return track
    if mode == "auto":
        matches = match_bgm_tracks(content_text, limit=1)
        if not matches:
            raise ValueError("BGM 曲库为空，请先上传音乐")
        track = get_bgm_track(str(matches[0]["track_id"]))
        track["match_score"] = matches[0]["match_score"]
        track["match_reasons"] = matches[0]["match_reasons"]
        return track
    raise ValueError("BGM 模式必须是 none、auto 或 track")


def _source_has_audio(ffmpeg: Path, video_path: Path) -> bool:
    completed = subprocess.run(
        [str(ffmpeg), "-hide_banner", "-i", str(video_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return "Audio:" in completed.stderr


def _mix_command(
    ffmpeg: Path,
    source_video: Path,
    bgm_path: Path,
    temporary: Path,
    *,
    duration: float,
    volume: float,
    ducking: bool,
    has_audio: bool,
) -> list[str]:
    command = [
        str(ffmpeg), "-y", "-hide_banner", "-loglevel", "warning",
        "-i", str(source_video), "-stream_loop", "-1", "-i", str(bgm_path),
    ]
    if has_audio and ducking:
        filter_graph = (
            "[0:a]aresample=48000,asplit=2[voice_sc][voice_mix];"
            f"[1:a]aresample=48000,volume={volume:.4f}[bg];"
            "[bg][voice_sc]sidechaincompress=threshold=0.025:ratio=8:attack=20:release=400[ducked];"
            "[voice_mix][ducked]amix=inputs=2:duration=first:normalize=0:dropout_transition=2[aout]"
        )
    elif has_audio:
        filter_graph = (
            "[0:a]aresample=48000[voice];"
            f"[1:a]aresample=48000,volume={volume:.4f}[bg];"
            "[voice][bg]amix=inputs=2:duration=first:normalize=0:dropout_transition=2[aout]"
        )
    else:
        filter_graph = f"[1:a]aresample=48000,volume={volume:.4f}[aout]"
    command += [
        "-filter_complex", filter_graph,
        "-map", "0:v:0", "-map", "[aout]",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-t", f"{duration:.3f}", "-movflags", "+faststart", str(temporary),
    ]
    return command


def mix_bgm_into_video(
    source_video: Path,
    track: dict[str, Any],
    *,
    volume: float = 0.12,
    ducking: bool = True,
    force: bool = False,
    timeout: int = 600,
) -> tuple[Path, dict[str, Any]]:
    source_video = Path(source_video).resolve()
    if not source_video.is_file():
        raise ValueError("待发布视频不存在")
    bgm_path = Path(str(track.get("path") or "")).resolve()
    if BGM_DIR.resolve() not in bgm_path.parents or not bgm_path.is_file():
        raise ValueError("所选 BGM 文件不存在")
    volume = max(0.01, min(0.5, float(volume)))
    ffmpeg = find_workbench_ffmpeg()
    duration = probe_video_duration(str(source_video))
    source_stat = source_video.stat()
    bgm_stat = bgm_path.stat()
    cache_data = {
        "source": [source_stat.st_mtime_ns, source_stat.st_size],
        "bgm": [track["track_id"], bgm_stat.st_mtime_ns, bgm_stat.st_size],
        "volume": round(volume, 4),
        "ducking": bool(ducking),
    }
    cache_key = hashlib.sha256(json.dumps(cache_data, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    output = source_video.parent / f"tiktok_bgm_{track['track_id']}_{cache_key}.mp4"
    manifest = output.with_suffix(".json")
    if output.is_file() and output.stat().st_size > 0 and not force:
        return output, {
            "track_id": track["track_id"], "title": track["title"], "volume": volume,
            "ducking": bool(ducking), "variant": output.name, "cached": True,
            "match_score": track.get("match_score"), "match_reasons": track.get("match_reasons") or [],
        }
    temporary = output.with_name(output.stem + ".partial.mp4")
    temporary.unlink(missing_ok=True)
    has_audio = _source_has_audio(ffmpeg, source_video)
    command = _mix_command(
        ffmpeg, source_video, bgm_path, temporary,
        duration=duration, volume=volume, ducking=bool(ducking), has_audio=has_audio,
    )
    completed = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
    )
    if completed.returncode != 0 and has_audio and ducking:
        temporary.unlink(missing_ok=True)
        command = _mix_command(
            ffmpeg, source_video, bgm_path, temporary,
            duration=duration, volume=volume, ducking=False, has_audio=has_audio,
        )
        completed = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    if completed.returncode != 0 or not temporary.is_file() or temporary.stat().st_size <= 0:
        temporary.unlink(missing_ok=True)
        details = (completed.stderr or completed.stdout or "FFmpeg BGM mix failed")[-1800:]
        raise RuntimeError("BGM 混音失败：" + details)
    temporary.replace(output)
    info = {
        "track_id": track["track_id"], "title": track["title"], "volume": volume,
        "ducking": bool(ducking), "variant": output.name, "cached": False,
        "match_score": track.get("match_score"), "match_reasons": track.get("match_reasons") or [],
        "duration": duration, "created_at": _now_iso(),
    }
    manifest.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return output, info


def resolve_mixed_variant(base_video: Path, filename: str) -> Path:
    filename = str(filename or "").strip()
    if not MIXED_VARIANT_RE.fullmatch(filename):
        raise ValueError("BGM 成片名称格式错误")
    base_video = Path(base_video).resolve()
    candidate = (base_video.parent / filename).resolve()
    if candidate.parent != base_video.parent or not candidate.is_file():
        raise ValueError("BGM 成片不存在")
    return candidate