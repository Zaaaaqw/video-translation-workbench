from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO


DEFAULT_MAX_UPLOAD_BYTES = 500 * 1024 * 1024
MIN_VIDEO_BYTES = 1024
CHUNK_BYTES = 1024 * 1024
ALLOWED_CONTENT_TYPES = {
    ".mp4": {"video/mp4", "application/mp4", "application/octet-stream"},
    ".mov": {
        "video/quicktime",
        "video/mov",
        "video/x-quicktime",
        "application/octet-stream",
    },
    ".webm": {"video/webm", "application/octet-stream"},
}


class OriginalUploadError(ValueError):
    """A creator upload failed validation before it entered the library."""


class OriginalUploadTooLarge(OriginalUploadError):
    """The upload exceeded the configured byte limit."""


@dataclass(frozen=True)
class OriginalUploadResult:
    video_id: str
    video_path: Path
    info_path: Path
    script_path: Path
    bytes_saved: int
    sha256: str
    original_filename: str

    def public_dict(self) -> dict[str, object]:
        data = asdict(self)
        for key in ("video_path", "info_path", "script_path"):
            data[key] = str(data[key])
        return data


def configured_max_upload_bytes() -> int:
    raw = str(os.getenv("ORIGINAL_UPLOAD_MAX_BYTES") or "").strip()
    if not raw:
        return DEFAULT_MAX_UPLOAD_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_UPLOAD_BYTES
    return min(max(value, MIN_VIDEO_BYTES), 2 * 1024 * 1024 * 1024)


def _clean_original_filename(filename: str) -> str:
    # The browser-supplied filename is metadata only. The saved path is generated
    # server-side, so drive letters, traversal components and control characters
    # never influence the destination.
    leaf = str(filename or "video").replace("\\", "/").rsplit("/", 1)[-1]
    leaf = re.sub(r"[\x00-\x1f\x7f]", "", leaf).strip(" .")
    if not leaf:
        return "video"
    return leaf[:180]


def _validate_file_declaration(filename: str, content_type: str) -> tuple[str, str]:
    clean_name = _clean_original_filename(filename)
    suffix = Path(clean_name).suffix.lower()
    if suffix not in ALLOWED_CONTENT_TYPES:
        raise OriginalUploadError("仅支持 MP4、MOV 或 WEBM 视频")
    normalized_type = str(content_type or "application/octet-stream").split(";", 1)[0].lower()
    if normalized_type not in ALLOWED_CONTENT_TYPES[suffix]:
        raise OriginalUploadError("文件类型与视频扩展名不匹配")
    return clean_name, suffix


def _looks_like_video(header: bytes, suffix: str) -> bool:
    if suffix == ".webm":
        return header.startswith(b"\x1aE\xdf\xa3")
    # ISO Base Media files (MP4 and modern MOV) expose an atom name at bytes 4-8.
    # Older QuickTime MOV files may start with a media or movie atom instead of ftyp.
    return len(header) >= 12 and header[4:8] in {
        b"ftyp",
        b"moov",
        b"mdat",
        b"free",
        b"wide",
        b"skip",
    }


def _new_video_id(upload_root: Path) -> str:
    for _ in range(20):
        milliseconds = int(time.time() * 1000)
        candidate = f"{milliseconds:013d}{secrets.randbelow(1_000_000):06d}"
        if not (upload_root / candidate).exists():
            return candidate
    raise OriginalUploadError("生成素材 ID 失败，请重试")


def _safe_upload_root(library_root: Path) -> Path:
    root = library_root.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    uploads = root / "original_uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    try:
        uploads.resolve().relative_to(root)
    except (OSError, RuntimeError, ValueError) as exc:
        raise OriginalUploadError("原创视频目录路径异常") from exc
    if uploads.is_symlink() or not uploads.is_dir():
        raise OriginalUploadError("原创视频目录路径异常")
    return uploads


def store_original_video(
    file_obj: BinaryIO,
    *,
    filename: str,
    content_type: str,
    caption_zh: str,
    transcript_zh: str = "",
    ownership_confirmed: bool,
    root: Path,
    max_bytes: int | None = None,
) -> OriginalUploadResult:
    """Validate and atomically add a creator-owned video to the existing library."""

    if not ownership_confirmed:
        raise OriginalUploadError("请先确认拥有该视频、音频和文案的发布权")
    title = str(caption_zh or "").strip()
    narration = str(transcript_zh or "").strip()
    if len(title) > 2200:
        raise OriginalUploadError("中文标题和文案最多 2200 个字符")
    if len(narration) > 50_000:
        raise OriginalUploadError("中文口播稿最多 50000 个字符")

    original_filename, suffix = _validate_file_declaration(filename, content_type)
    if not title:
        title = Path(original_filename).stem.strip()[:160] or "原创视频"
    # The existing translation/dubbing flow expects a source transcript. Falling
    # back to the creator's caption keeps a silent/text-led video fully usable.
    source_transcript = narration or title
    byte_limit = configured_max_upload_bytes() if max_bytes is None else int(max_bytes)
    if byte_limit < MIN_VIDEO_BYTES:
        raise OriginalUploadError("上传大小配置低于有效视频下限")

    upload_root = _safe_upload_root(root)
    video_id = _new_video_id(upload_root)
    record_dir = upload_root / video_id
    record_dir.mkdir(exist_ok=False)
    part_path = record_dir / f".upload{suffix}.part"
    video_path = record_dir / f"original_video_{video_id}{suffix}"
    info_path = record_dir / "info.json"
    script_path = record_dir / "script.md"
    digest = hashlib.sha256()
    bytes_saved = 0

    try:
        try:
            file_obj.seek(0)
        except (AttributeError, OSError):
            pass
        with part_path.open("xb") as output:
            while True:
                chunk = file_obj.read(CHUNK_BYTES)
                if not chunk:
                    break
                bytes_saved += len(chunk)
                if bytes_saved > byte_limit:
                    raise OriginalUploadTooLarge(
                        f"视频超过上传上限（{byte_limit // 1024 // 1024} MB）"
                    )
                digest.update(chunk)
                output.write(chunk)

        if bytes_saved < MIN_VIDEO_BYTES:
            raise OriginalUploadError("视频文件过小或内容为空")
        with part_path.open("rb") as saved:
            header = saved.read(32)
        if not _looks_like_video(header, suffix):
            raise OriginalUploadError("文件内容不是有效的 MP4、MOV 或 WEBM 视频")

        os.replace(part_path, video_path)
        now = datetime.now(timezone.utc).astimezone().isoformat()
        info = {
            "schema_version": 1,
            "platform": "original_upload",
            "content_type": "video",
            "post_id": video_id,
            "title": title,
            "body": source_transcript,
            "source_url": "",
            "media": {
                "local_video_path": str(video_path.resolve()),
                "original_filename": original_filename,
                "content_type": content_type,
                "bytes": bytes_saved,
                "sha256": digest.hexdigest(),
            },
            "transcript": {
                "text": source_transcript,
                "source": "creator_supplied" if narration else "creator_caption",
            },
            "rights": {
                "ownership_confirmed": True,
                "confirmed_at": now,
            },
            "import_provider": "direct_original_upload",
            "created_at": now,
        }
        info_path.write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        script_path.write_text(
            f"# {title}\n\n"
            "- 来源：创作者本人直接上传\n"
            f"- 作品ID：{video_id}\n"
            "- 权利确认：已确认拥有视频、音频和文案的发布权\n\n"
            f"## 整理稿\n\n{source_transcript}\n\n"
            f"## 原始转写\n\n{source_transcript}\n",
            encoding="utf-8",
        )
        return OriginalUploadResult(
            video_id=video_id,
            video_path=video_path.resolve(),
            info_path=info_path.resolve(),
            script_path=script_path.resolve(),
            bytes_saved=bytes_saved,
            sha256=digest.hexdigest(),
            original_filename=original_filename,
        )
    except Exception:
        shutil.rmtree(record_dir, ignore_errors=True)
        raise
