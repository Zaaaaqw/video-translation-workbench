from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable


VIDEO_ID_RE = re.compile(r"(?<!\d)(\d{12,24})(?!\d)")
LEGACY_SCRIPT_RE = re.compile(r"^script_(\d{12,24})\.md$", re.IGNORECASE)
LEGACY_TRANSCRIPT_RE = re.compile(
    r"^douyin_video_(\d{12,24})_transcript\.txt$", re.IGNORECASE
)
VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
SETTINGS_PATH = Path(__file__).resolve().parent / "settings.json"
SKIP_DIRS = {
    ".git",
    ".buildvenv",
    ".packvenv",
    ".venv",
    "venv",
    "node_modules",
    "deployment",
    "__pycache__",
    ".edge-douyin-profile",
    ".edge-douyin-profile-0VsK",
    ".edge-douyin-profile-JNbK",
}


@dataclass
class DouyinItem:
    video_id: str
    source_kind: str = "douyin"
    ownership_confirmed: bool = False
    original_filename: str = ""
    caption_zh: str = ""
    transcript_zh: str = ""
    source_url: str = ""
    script_path: str = ""
    info_path: str = ""
    transcript_path: str = ""
    video_path: str = ""
    translation_path: str = ""
    translated: bool = False
    translation: dict[str, Any] | None = None
    source_fingerprint: str = ""
    dubbed_video_path: str = ""
    dub_manifest_path: str = ""
    dubbed: bool = False
    dub_manifest: dict[str, Any] | None = None

    workflow_status: str = "auto"
    workflow_status_updated_at: str = ""

    def public_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["has_video"] = bool(self.video_path)
        data["video_version"] = _file_version(self.video_path)
        data["dubbed_version"] = _file_version(self.dubbed_video_path)
        actual_status = "pending_publish" if self.dubbed else (
            "pending_generation" if self.translated and (self.translation or {}).get("transcript_source") == "video_speech"
            else "pending_translation"
        )
        data["workflow_status_effective"] = actual_status if self.workflow_status == "auto" else self.workflow_status
        data["workflow_status_manual"] = self.workflow_status != "auto"
        return data


def _file_version(path_value: str) -> str:
    """Return a stable browser-cache version without reading the media file."""
    if not path_value:
        return ""
    try:
        stat = Path(path_value).stat()
    except OSError:
        return ""
    return f"{stat.st_mtime_ns:x}-{stat.st_size:x}"


def load_library_settings(settings_path: Path | None = None) -> dict[str, Any]:
    path = settings_path or SETTINGS_PATH
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def set_library_root(path_value: str, settings_path: Path | None = None) -> Path:
    cleaned = os.path.expandvars(path_value.strip().strip("'\""))
    if not cleaned:
        raise ValueError("请输入视频目录")
    path = Path(cleaned).expanduser().resolve()
    if not path.exists():
        raise ValueError(f"目录不存在：{path}")
    if not path.is_dir():
        raise ValueError(f"这不是文件夹：{path}")
    try:
        next(path.iterdir(), None)
    except OSError as exc:
        raise ValueError(f"目录读取失败：{path}") from exc

    target = settings_path or SETTINGS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps({"library_root": str(path)}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return path


def default_library_root() -> Path:
    configured = os.getenv("DOUYIN_LIBRARY_ROOT")
    if configured:
        return Path(configured).expanduser().resolve()
    saved = str(load_library_settings().get("library_root") or "").strip()
    if saved:
        saved_path = Path(os.path.expandvars(saved)).expanduser().resolve()
        if saved_path.exists() and saved_path.is_dir():
            return saved_path
    return Path(__file__).resolve().parents[1]


def _walk_files(root: Path) -> Iterable[Path]:
    for current, dirs, files in os.walk(root):
        dirs[:] = [
            name
            for name in dirs
            if name not in SKIP_DIRS
            and not name.startswith(".edge-douyin-profile")
            and not (Path(current) / name).is_symlink()
        ]
        for name in files:
            yield Path(current) / name


def _safe_read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return ""


def _markdown_section(text: str, heading: str) -> str:
    pattern = re.compile(
        rf"^##\s+{re.escape(heading)}\s*$\s*(.*?)(?=^##\s+|\Z)",
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(text)
    return match.group(1).strip() if match else ""


def parse_script_markdown(path: Path) -> dict[str, str]:
    text = _safe_read_text(path)
    title_match = re.search(r"^#\s+(.+?)\s*$", text, re.MULTILINE)
    url_match = re.search(r"^-\s*原链接[：:]\s*(https?://\S+)", text, re.MULTILINE)
    cleaned = _markdown_section(text, "整理稿")
    raw = _markdown_section(text, "原始转写")
    return {
        "caption": title_match.group(1).strip() if title_match else "",
        "source_url": url_match.group(1).strip() if url_match else "",
        "transcript": cleaned or raw,
    }


def _normalize_info_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    platform = str(data.get("platform", "")).lower()
    if platform not in {"douyin", "original_upload"}:
        return None
    video_id = str(data.get("post_id") or data.get("video_id") or "").strip()
    if not VIDEO_ID_RE.fullmatch(video_id):
        return None
    transcript = data.get("transcript") or {}
    if isinstance(transcript, dict):
        transcript_text = str(transcript.get("text") or "")
    else:
        transcript_text = str(transcript)
    media = data.get("media") or {}
    local_video = ""
    original_filename = ""
    if isinstance(media, dict):
        candidate = media.get("local_video_path") or media.get("video_path")
        if candidate:
            candidate_path = Path(str(candidate)).expanduser()
            if not candidate_path.is_absolute():
                candidate_path = path.parent / candidate_path
            if candidate_path.exists():
                local_video = str(candidate_path.resolve())
        original_filename = str(media.get("original_filename") or "").strip()
    rights = data.get("rights") or {}
    ownership_confirmed = bool(
        isinstance(rights, dict) and rights.get("ownership_confirmed") is True
    )
    return {
        "video_id": video_id,
        "source_kind": platform,
        "ownership_confirmed": ownership_confirmed,
        "original_filename": original_filename,
        "caption": str(data.get("title") or data.get("body") or "").strip(),
        "source_url": str(data.get("source_url") or data.get("resolved_url") or "").strip(),
        "transcript": transcript_text.strip(),
        "video_path": local_video,
    }


def _translation_file(root: Path, video_id: str) -> Path:
    return root / "translations" / video_id / "translation.json"


def _dub_manifest_file(root: Path, video_id: str) -> Path:
    return root / "translations" / video_id / "dub_manifest.json"


def _fingerprint(item: DouyinItem) -> str:
    source = json.dumps(
        {"caption_zh": item.caption_zh, "transcript_zh": item.transcript_zh},
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _load_translation(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def discover_douyin_items(root: Path | None = None) -> list[DouyinItem]:
    root = (root or default_library_root()).resolve()
    records: dict[str, DouyinItem] = {}

    def item_for(video_id: str) -> DouyinItem:
        return records.setdefault(video_id, DouyinItem(video_id=video_id))

    files = list(_walk_files(root))

    # Agent Reach's canonical info.json artifact is the most structured source.
    for path in files:
        if path.name.lower() != "info.json":
            continue
        normalized = _normalize_info_json(path)
        if not normalized:
            continue
        item = item_for(normalized["video_id"])
        item.source_kind = normalized["source_kind"] or item.source_kind
        item.ownership_confirmed = bool(normalized["ownership_confirmed"])
        item.original_filename = normalized["original_filename"] or item.original_filename
        item.info_path = str(path.resolve())
        item.caption_zh = normalized["caption"] or item.caption_zh
        item.transcript_zh = normalized["transcript"] or item.transcript_zh
        item.source_url = normalized["source_url"] or item.source_url
        item.video_path = normalized["video_path"] or item.video_path
        sibling_script = path.parent / "script.md"
        if sibling_script.exists():
            item.script_path = str(sibling_script.resolve())
            parsed = parse_script_markdown(sibling_script)
            item.caption_zh = item.caption_zh or parsed["caption"]
            item.transcript_zh = parsed["transcript"] or item.transcript_zh
            item.source_url = item.source_url or parsed["source_url"]

    # Existing legacy artifacts in this workspace are also supported.
    for path in files:
        script_match = LEGACY_SCRIPT_RE.match(path.name)
        if script_match:
            item = item_for(script_match.group(1))
            parsed = parse_script_markdown(path)
            item.script_path = str(path.resolve())
            item.caption_zh = parsed["caption"] or item.caption_zh
            item.transcript_zh = parsed["transcript"] or item.transcript_zh
            item.source_url = parsed["source_url"] or item.source_url
            continue

        transcript_match = LEGACY_TRANSCRIPT_RE.match(path.name)
        if transcript_match:
            item = item_for(transcript_match.group(1))
            item.transcript_path = str(path.resolve())
            item.transcript_zh = item.transcript_zh or _safe_read_text(path).strip()
            continue

        if path.suffix.lower() in VIDEO_SUFFIXES:
            id_match = VIDEO_ID_RE.search(path.stem)
            if id_match:
                item = item_for(id_match.group(1))
                item.video_path = item.video_path or str(path.resolve())

    result: list[DouyinItem] = []
    for item in records.values():
        if not item.caption_zh and item.transcript_zh:
            first_sentence = re.split(r"[。！？!?\n]", item.transcript_zh, maxsplit=1)[0].strip()
            item.caption_zh = first_sentence[:80]
        item.source_fingerprint = _fingerprint(item)
        translation_path = _translation_file(root, item.video_id)
        item.translation_path = str(translation_path.resolve())
        translation = _load_translation(translation_path)
        if translation:
            item.translation = translation
            item.translated = translation.get("source_fingerprint") == item.source_fingerprint
        manifest_path = _dub_manifest_file(root, item.video_id)
        item.dub_manifest_path = str(manifest_path.resolve())
        manifest = _load_translation(manifest_path)
        if manifest:
            output_path = Path(str(manifest.get("output_video") or "")).expanduser()
            item.dub_manifest = manifest
            if (
                manifest.get("status") == "complete"
                and manifest.get("source_fingerprint") == item.source_fingerprint
                and output_path.exists()
            ):
                item.dubbed = True
                item.dubbed_video_path = str(output_path.resolve())
        workflow = _load_translation(root / "translations" / item.video_id / "workflow_status.json") or {}
        saved_status = workflow.get("status", "auto")
        item.workflow_status = saved_status if isinstance(saved_status, str) and saved_status in WORKFLOW_STATUSES else "auto"
        item.workflow_status_updated_at = str(workflow.get("updated_at") or "")
        result.append(item)

    return sorted(result, key=lambda value: value.video_id, reverse=True)


def find_item(video_id: str, root: Path | None = None) -> DouyinItem | None:
    return next(
        (item for item in discover_douyin_items(root) if item.video_id == str(video_id)),
        None,
    )


def _safe_child_path(path: Path, root: Path) -> Path | None:
    """Return a resolved path only when it is strictly inside the library root."""
    try:
        resolved = path.expanduser().resolve()
        resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    return resolved if resolved != root else None


def _tree_stats(path: Path) -> tuple[int, int]:
    file_count = 0
    byte_count = 0
    for current, dirs, files in os.walk(path, followlinks=False):
        current_path = Path(current)
        # Never count or follow directory links/junctions as part of a video record.
        dirs[:] = [name for name in dirs if not (current_path / name).is_symlink()]
        for name in files:
            candidate = current_path / name
            try:
                file_count += 1
                byte_count += candidate.stat().st_size
            except OSError:
                continue
    return file_count, byte_count


def delete_douyin_item(
    video_id: str,
    *,
    root: Path | None = None,
) -> dict[str, Any] | None:
    """Delete one discovered video's source and generated artifacts from the library."""
    video_id = str(video_id).strip()
    if not VIDEO_ID_RE.fullmatch(video_id):
        raise ValueError("视频 ID 格式不正确")

    root = (root or default_library_root()).resolve()
    item = find_item(video_id, root)
    if not item:
        return None

    directories: set[Path] = set()
    files: set[Path] = set()

    translation_dir = _safe_child_path(root / "translations" / video_id, root)
    if translation_dir and translation_dir.is_dir():
        directories.add(translation_dir)

    # Captured items use a dedicated captures/<video_id> directory. Removing that
    # directory also clears its script, transcript, thumbnails and capture metadata.
    if item.info_path:
        info_path = _safe_child_path(Path(item.info_path), root)
        if info_path:
            capture_dir = info_path.parent
            if capture_dir.name == video_id and capture_dir.is_dir():
                directories.add(capture_dir)

    for value in (
        item.info_path,
        item.script_path,
        item.transcript_path,
        item.video_path,
        item.translation_path,
        item.dub_manifest_path,
        item.dubbed_video_path,
    ):
        if not value:
            continue
        candidate = _safe_child_path(Path(value), root)
        if candidate and (candidate.is_file() or candidate.is_symlink()):
            files.add(candidate)

    # Legacy Agent Reach artifacts live directly under the library root and may
    # include contact/cover images in addition to the MP4 and transcript.
    for pattern in (f"douyin_video_{video_id}*", f"script_{video_id}.*"):
        for candidate in root.glob(pattern):
            safe_candidate = _safe_child_path(candidate, root)
            if safe_candidate and (safe_candidate.is_file() or safe_candidate.is_symlink()):
                files.add(safe_candidate)

    files = {
        path
        for path in files
        if not any(directory == path.parent or directory in path.parents for directory in directories)
    }

    deleted_files = 0
    freed_bytes = 0
    deleted_paths: list[str] = []
    for directory in sorted(directories, key=lambda value: len(value.parts), reverse=True):
        count, size = _tree_stats(directory)
        shutil.rmtree(directory)
        deleted_files += count
        freed_bytes += size
        deleted_paths.append(str(directory.relative_to(root)))

    for path in sorted(files, key=lambda value: str(value).lower()):
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        path.unlink(missing_ok=True)
        deleted_files += 1
        freed_bytes += size
        deleted_paths.append(str(path.relative_to(root)))

    return {
        "video_id": video_id,
        "deleted_files": deleted_files,
        "deleted_directories": len(directories),
        "freed_bytes": freed_bytes,
        "deleted_paths": deleted_paths,
    }


def save_translation(
    item: DouyinItem,
    translation: dict[str, Any],
    *,
    root: Path | None = None,
) -> Path:
    root = (root or default_library_root()).resolve()
    output_dir = root / "translations" / item.video_id
    output_dir.mkdir(parents=True, exist_ok=True)

    hashtags = [str(tag).strip() for tag in translation.get("hashtags", []) if str(tag).strip()]
    normalized_tags = [tag if tag.startswith("#") else f"#{tag}" for tag in hashtags]
    caption_en = str(translation.get("caption_en") or "").strip()
    transcript_en = str(translation.get("transcript_en") or "").strip()
    tiktok_caption = str(translation.get("tiktok_caption") or "").strip()
    if not tiktok_caption:
        tiktok_caption = "\n\n".join(
            part for part in (caption_en, " ".join(normalized_tags)) if part
        )

    payload = {
        "schema_version": 1,
        "video_id": item.video_id,
        "source_fingerprint": item.source_fingerprint,
        "caption_zh": item.caption_zh,
        "transcript_zh": item.transcript_zh,
        "caption_en": caption_en,
        "hashtags": normalized_tags,
        "tiktok_caption": tiktok_caption,
        "transcript_en": transcript_en,
        "dub_script_en": str(translation.get("dub_script_en") or "").strip(),
        "dub_target_duration": translation.get("dub_target_duration"),
        "dub_voice_rate": translation.get("dub_voice_rate"),
        "transcript_source": str(translation.get("transcript_source") or ""),
        "asr_model_requested": str(translation.get("asr_model_requested") or "auto"),
        "speech_media_version": str(translation.get("speech_media_version") or ""),
        "speech_transcript_zh": str(translation.get("speech_transcript_zh") or "").strip(),
        "speech_transcript_en": str(translation.get("speech_transcript_en") or "").strip(),
        "speech_segments_path": str(translation.get("speech_segments_path") or "").strip(),
        "asr_model": str(translation.get("asr_model") or "").strip(),
        "asr_device": str(translation.get("asr_device") or "").strip(),
        "provider": translation.get("provider") or {},
        "created_at": translation.get("created_at"),
        "edited_manually": bool(translation.get("edited_manually", False)),
    }

    json_path = output_dir / "translation.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (output_dir / "caption_en.txt").write_text(caption_en + "\n", encoding="utf-8")
    (output_dir / "tiktok_caption_en.txt").write_text(tiktok_caption + "\n", encoding="utf-8")
    (output_dir / "transcript_en.txt").write_text(transcript_en + "\n", encoding="utf-8")
    return json_path


WORKFLOW_STATUSES = {"auto", "published"}


def save_workflow_status(item: DouyinItem, status: str, *, root: Path | None = None) -> dict[str, Any]:
    """Persist only a workbench label, never change generated files or platform state."""
    from datetime import datetime, timezone
    import uuid

    if status not in WORKFLOW_STATUSES:
        raise ValueError("视频状态无效")
    if not VIDEO_ID_RE.fullmatch(str(item.video_id)):
        raise ValueError("视频 ID 格式不正确")
    selected_root = (root or default_library_root()).resolve()
    path = (selected_root / "translations" / item.video_id / "workflow_status.json").resolve()
    if selected_root not in path.parents:
        raise ValueError("状态文件不在素材目录内")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"status": status, "updated_at": datetime.now(timezone.utc).isoformat()}
    temporary = path.with_name(f".workflow-{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    item.workflow_status = status
    item.workflow_status_updated_at = payload["updated_at"]
    return payload
