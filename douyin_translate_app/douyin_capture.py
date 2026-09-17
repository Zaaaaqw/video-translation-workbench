from __future__ import annotations

import html
import json
import math
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import urlopen

import requests


PUBLIC_PARSE_ENDPOINT = "https://douyin.wtf/api/hybrid/video_data"
URL_RE = re.compile(r"https?://[^\s<>\[\]]+", re.IGNORECASE)
DOUYIN_HOSTS = ("douyin.com", "iesdouyin.com")
MEDIA_HOST_SUFFIXES = (
    ".douyinvod.com",
    ".douyincdn.com",
    ".snssdk.com",
    ".zjcdn.com",
    ".bytecdn.com",
    ".bytefcdn.com",
    ".volccdn.com",
)
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 Chrome/139.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.douyin.com/",
}
MAX_VIDEO_BYTES = 1_500_000_000
BROWSER_CAPTURE_TIMEOUT = 40
EDGE_PATHS = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)


@dataclass(frozen=True)
class CaptureResult:
    video_id: str
    video_path: Path
    info_path: Path
    script_path: Path
    cached: bool
    bytes_downloaded: int
    parser: str = "public-douyin-parser"
    width: int = 0
    height: int = 0
    bitrate: int = 0
    media_quality: str = "source"

    def as_dict(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "video_path": str(self.video_path),
            "info_path": str(self.info_path),
            "script_path": str(self.script_path),
            "cached": self.cached,
            "bytes_downloaded": self.bytes_downloaded,
            "parser": self.parser,
            "width": self.width,
            "height": self.height,
            "bitrate": self.bitrate,
            "media_quality": self.media_quality,
        }


def extract_douyin_url(share_text: str) -> str:
    for match in URL_RE.findall(share_text or ""):
        candidate = match.rstrip(".,，。!！?？;；:'\"”’)]}>")
        parsed = urlparse(candidate)
        host = (parsed.hostname or "").lower().rstrip(".")
        if any(host == suffix or host.endswith(f".{suffix}") for suffix in DOUYIN_HOSTS):
            return candidate
    raise ValueError("分享内容里没有找到有效的抖音链接")


def _media_url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    return parsed.scheme == "https" and any(
        host == suffix.lstrip(".") or host.endswith(suffix)
        for suffix in MEDIA_HOST_SUFFIXES
    )


def _integer(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _source_quality_key(value: dict[str, Any]) -> tuple[int, int, int, int, int]:
    """Rank an encoded source by image detail before compatibility."""
    return (
        _integer(value.get("width")) * _integer(value.get("height")),
        _integer(value.get("bitrate")),
        _integer(value.get("data_size")),
        _integer(value.get("priority")),
        int(bool(value.get("h264"))),
    )


def _ranked_media_sources(video: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    fallback_width = int(video.get("width") or 0)
    fallback_height = int(video.get("height") or 0)

    def add_address(
        address: Any,
        *,
        bitrate: int = 0,
        stream_width: int = 0,
        stream_height: int = 0,
        gear: str = "",
        priority: int = 0,
        is_h265: bool = False,
        codec: str = "",
    ) -> None:
        if isinstance(address, str):
            address = {"url_list": [address]}
        elif isinstance(address, (list, tuple)):
            address = {"url_list": list(address)}
        if not isinstance(address, dict):
            return
        width = _integer(address.get("width") or stream_width or fallback_width)
        height = _integer(address.get("height") or stream_height or fallback_height)
        data_size = _integer(
            address.get("data_size")
            or address.get("file_size")
            or address.get("size")
        )
        urls = address.get("url_list") or address.get("urls") or []
        if isinstance(urls, str):
            urls = [urls]
        direct_url = address.get("url")
        if direct_url:
            urls = [*urls, direct_url]
        normalized_codec = str(codec or address.get("codec_type") or "").lower()
        hevc = is_h265 or any(token in normalized_codec for token in ("265", "hevc", "bytevc1"))
        for url in urls:
            value = str(url).strip()
            if value and _media_url_allowed(value):
                candidates.append(
                    {
                        "url": value,
                        "width": width,
                        "height": height,
                        "bitrate": _integer(bitrate),
                        "data_size": data_size,
                        "gear": str(gear or "source"),
                        "priority": priority,
                        "h264": not hevc,
                        "codec": "h265" if hevc else (normalized_codec or "h264"),
                    }
                )

    for index, stream in enumerate(video.get("bit_rate") or []):
        if not isinstance(stream, dict):
            continue
        bitrate = _integer(stream.get("bit_rate") or stream.get("bitrate"))
        gear = str(stream.get("gear_name") or stream.get("quality_type") or f"stream-{index}")
        stream_codec = str(stream.get("codec_type") or stream.get("format") or "")
        for key, address in stream.items():
            lowered = str(key).lower()
            if "addr" not in lowered or not any(
                token in lowered for token in ("play", "download", "video", "original")
            ):
                continue
            h265 = bool(stream.get("is_h265")) or any(
                token in lowered for token in ("h265", "265", "hevc", "bytevc1")
            )
            h264 = "h264" in lowered or "avc" in lowered
            add_address(
                address,
                bitrate=bitrate,
                stream_width=_integer(stream.get("width")),
                stream_height=_integer(stream.get("height")),
                gear=f"{gear}-{key}",
                priority=(130 if "original" in lowered else 110) - index,
                is_h265=h265 and not h264,
                codec="h264" if h264 else stream_codec,
            )

    # Parser payloads evolve frequently. Discover top-level encoded address
    # variants instead of limiting selection to three fixed field names.
    for key, address in video.items():
        lowered = str(key).lower()
        if "addr" not in lowered or not any(
            token in lowered for token in ("play", "download", "video", "original")
        ):
            continue
        h265 = any(token in lowered for token in ("h265", "265", "hevc", "bytevc1"))
        h264 = "h264" in lowered or "avc" in lowered
        priority = 120 if "original" in lowered else (90 if "play" in lowered else 20)
        add_address(
            address,
            bitrate=_integer(video.get("bitrate")),
            gear=key,
            priority=priority,
            is_h265=h265 and not h264,
            codec="h264" if h264 else "",
        )
    if candidates:
        # Deduplicate signed URL variants, keeping the richest metadata, then
        # prefer pixels, bitrate and source size. H.264 is only a final tie-break.
        deduplicated: dict[str, dict[str, Any]] = {}
        for candidate in candidates:
            current = deduplicated.get(candidate["url"])
            if current is None or _source_quality_key(candidate) > _source_quality_key(current):
                deduplicated[candidate["url"]] = candidate
        return sorted(deduplicated.values(), key=_source_quality_key, reverse=True)
    raise RuntimeError("解析结果没有可下载的抖音视频地址")


def _best_media_source(video: dict[str, Any]) -> dict[str, Any]:
    return _ranked_media_sources(video)[0]


def _first_media_url(video: dict[str, Any]) -> str:
    return str(_best_media_source(video)["url"])


def parse_capture_payload(payload: dict[str, Any]) -> dict[str, Any]:
    if int(payload.get("code") or 0) != 200 or not isinstance(payload.get("data"), dict):
        raise RuntimeError(str(payload.get("message") or payload.get("msg") or "抖音解析失败"))
    data = payload["data"]
    video_id = str(data.get("aweme_id") or data.get("id") or "").strip()
    if not re.fullmatch(r"\d{12,24}", video_id):
        raise RuntimeError("解析结果缺少有效的抖音作品 ID")
    video = data.get("video") or {}
    author = data.get("author") or {}
    description = str(data.get("desc") or "").strip()
    duration_ms = float(video.get("duration") or data.get("duration") or 0)
    ranked = _ranked_media_sources(video)
    source = ranked[0]
    return {
        "video_id": video_id,
        "description": description,
        "title": (description.splitlines()[0].strip() if description else f"抖音视频 {video_id}")[:120],
        "author_name": str(author.get("nickname") or "").strip(),
        "author_id": str(author.get("uid") or author.get("sec_uid") or "").strip(),
        "duration_seconds": round(duration_ms / 1000, 3) if duration_ms > 1000 else round(duration_ms, 3),
        "width": int(source.get("width") or video.get("width") or 0),
        "height": int(source.get("height") or video.get("height") or 0),
        "bitrate": int(source.get("bitrate") or 0),
        "data_size": int(source.get("data_size") or 0),
        "codec": str(source.get("codec") or ""),
        "media_quality": str(source.get("gear") or "source"),
        "media_url": str(source["url"]),
        "media_urls": [candidate["url"] for candidate in ranked],
        "media_candidates": ranked,
    }


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _resolve_video_id(session: requests.Session, source_url: str) -> str:
    response = session.get(source_url, headers=HEADERS, timeout=30, allow_redirects=True)
    response.raise_for_status()
    match = re.search(r"/(?:video|note)/(\d{12,24})(?:/|\?|$)", response.url)
    if not match:
        match = re.search(r"(?<!\d)(\d{12,24})(?!\d)", response.url)
    if not match:
        raise RuntimeError("短链跳转结果缺少抖音作品 ID")
    return match.group(1)


def _browser_state_metadata(video_id: str, state: dict[str, Any]) -> dict[str, Any]:
    media_urls: list[str] = []
    for value in (
        state.get("videoCurrentSrc"),
        state.get("videoSrc"),
        *(state.get("mediaResponses") or []),
    ):
        candidate = str(value or "").strip()
        if _media_url_allowed(candidate) and candidate not in media_urls:
            media_urls.append(candidate)
    if not media_urls:
        raise RuntimeError("浏览器已打开作品，但没有捕获到可下载的视频地址")
    media_url = media_urls[0]

    page_title = html.unescape(str(state.get("title") or "")).strip()
    page_title = re.sub(r"\s*-\s*抖音\s*$", "", page_title).strip()
    description = page_title or f"抖音视频 {video_id}"
    meta_description = html.unescape(str(state.get("description") or ""))
    author_match = re.search(r"\s-\s(.+?)于\d{8}发布在抖音", meta_description)
    duration = float(state.get("duration") or 0)
    if duration < 0 or duration > 86_400:
        duration = 0
    return {
        "video_id": video_id,
        "description": description,
        "title": (description.splitlines()[0].strip() or f"抖音视频 {video_id}")[:120],
        "author_name": author_match.group(1).strip() if author_match else "",
        "author_id": "",
        "duration_seconds": round(duration, 3),
        "width": int(state.get("videoWidth") or 0),
        "height": int(state.get("videoHeight") or 0),
        "bitrate": 0,
        "media_quality": "browser-source",
        "media_url": media_url,
        "media_urls": media_urls,
    }


def _parse_with_edge(
    source_url: str,
    *,
    root: Path,
    session: requests.Session | None = None,
) -> dict[str, Any]:
    try:
        import websocket
    except ImportError as exc:
        raise RuntimeError("浏览器解析组件 websocket-client 未安装") from exc

    edge = next((path for path in EDGE_PATHS if path.exists()), None)
    if edge is None:
        raise RuntimeError("本机未找到 Microsoft Edge，浏览器解析通道未启动")
    client = session or requests.Session()
    video_id = _resolve_video_id(client, source_url)
    port = _free_local_port()
    profile = Path(tempfile.mkdtemp(prefix=f"douyin-edge-{video_id}-"))
    process: subprocess.Popen[bytes] | None = None
    ws = None
    try:
        command = [
            str(edge),
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--autoplay-policy=no-user-gesture-required",
            "--mute-audio",
            "--lang=zh-CN",
            "--window-size=1280,900",
            f"--remote-debugging-port={port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={profile}",
            "about:blank",
        ]
        process = subprocess.Popen(
            command,
            cwd=str(root),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        targets: list[dict[str, Any]] = []
        launch_deadline = time.monotonic() + 12
        while time.monotonic() < launch_deadline:
            try:
                targets = json.loads(
                    urlopen(f"http://127.0.0.1:{port}/json", timeout=2)
                    .read()
                    .decode("utf-8")
                )
                if any(value.get("type") == "page" for value in targets):
                    break
            except (OSError, UnicodeError, json.JSONDecodeError):
                time.sleep(0.25)
        page = next((value for value in targets if value.get("type") == "page"), None)
        if not page:
            raise RuntimeError("Edge DevTools 启动超时")

        ws = websocket.create_connection(
            page["webSocketDebuggerUrl"],
            timeout=5,
            suppress_origin=True,
        )
        sequence = 0
        media_responses: list[str] = []

        def call(method: str, params: dict[str, Any] | None = None, timeout: float = 15) -> dict[str, Any]:
            nonlocal sequence
            sequence += 1
            command_id = sequence
            ws.send(json.dumps({"id": command_id, "method": method, "params": params or {}}))
            call_deadline = time.monotonic() + timeout
            while time.monotonic() < call_deadline:
                ws.settimeout(max(0.1, call_deadline - time.monotonic()))
                message = json.loads(ws.recv())
                if message.get("id") == command_id:
                    if message.get("error"):
                        raise RuntimeError(f"Edge DevTools {method} 失败")
                    return message.get("result") or {}
                if message.get("method") == "Network.responseReceived":
                    response = (message.get("params") or {}).get("response") or {}
                    response_url = str(response.get("url") or "")
                    mime = str(response.get("mimeType") or "")
                    resource_type = str((message.get("params") or {}).get("type") or "")
                    looks_audio = mime.startswith("audio/") or bool(
                        re.search(r"(?:mime_type=audio|audio_mp4|/audio/)", response_url, re.IGNORECASE)
                    )
                    if (
                        _media_url_allowed(response_url)
                        and not looks_audio
                        and (mime.startswith("video/") or resource_type in {"Media", "Fetch", "XHR"})
                        and response_url not in media_responses
                    ):
                        media_responses.append(response_url)
            raise RuntimeError(f"Edge DevTools {method} 超时")

        call("Page.enable")
        call("Network.enable")
        call("Page.navigate", {"url": f"https://www.douyin.com/video/{video_id}"})
        expression = """JSON.stringify({
          title: document.title,
          description: document.querySelector('meta[name=description]')?.content || '',
          videoCurrentSrc: document.querySelector('video')?.currentSrc || '',
          videoSrc: document.querySelector('video')?.src || '',
          duration: document.querySelector('video')?.duration || 0,
          videoWidth: document.querySelector('video')?.videoWidth || 0,
          videoHeight: document.querySelector('video')?.videoHeight || 0
        })"""
        state: dict[str, Any] = {}
        capture_deadline = time.monotonic() + BROWSER_CAPTURE_TIMEOUT
        while time.monotonic() < capture_deadline:
            time.sleep(1)
            runtime = call(
                "Runtime.evaluate",
                {"expression": expression, "returnByValue": True},
                timeout=5,
            )
            raw_value = ((runtime.get("result") or {}).get("value")) or "{}"
            state = json.loads(raw_value)
            current_url = str(state.get("videoCurrentSrc") or state.get("videoSrc") or "")
            if _media_url_allowed(current_url):
                break
        state["mediaResponses"] = media_responses
        return _browser_state_metadata(video_id, state)
    finally:
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
        shutil.rmtree(profile, ignore_errors=True)


def _probe_downloaded_video(path: Path, *, ffmpeg: str | None = None) -> dict[str, Any]:
    result = {"has_video": False, "has_audio": False, "width": 0, "height": 0, "duration": 0.0}
    if not path.exists() or path.stat().st_size < 1024:
        return result
    if not ffmpeg:
        try:
            import imageio_ffmpeg

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            return result
    try:
        completed = subprocess.run(
            [str(ffmpeg), "-hide_banner", "-i", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return result
    details = (completed.stderr or "") + (completed.stdout or "")
    video_lines = [line for line in details.splitlines() if "Video:" in line and "Stream #" in line]
    audio_lines = [line for line in details.splitlines() if "Audio:" in line and "Stream #" in line]
    duration_match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", details)
    if duration_match:
        hours, minutes, seconds = duration_match.groups()
        result["duration"] = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    if video_lines:
        size_match = re.search(r"(?<!\d)(\d{2,5})x(\d{2,5})(?!\d)", video_lines[0])
        if size_match:
            result["width"], result["height"] = (int(value) for value in size_match.groups())
    result["has_video"] = bool(video_lines)
    result["has_audio"] = bool(audio_lines)
    return result


def _download_validated_video(
    session: requests.Session,
    media_urls: list[str],
    destination: Path,
    *,
    workers: int,
) -> tuple[int, dict[str, Any], str]:
    unique_urls = list(dict.fromkeys(str(value).strip() for value in media_urls if str(value).strip()))
    errors: list[str] = []
    for index, media_url in enumerate(unique_urls, 1):
        candidate = destination.with_name(
            f".{destination.stem}.{os.getpid()}.{threading.get_ident()}.{index}.candidate{destination.suffix}"
        )
        try:
            downloaded = _download_video(session, media_url, candidate, workers=workers)
            probe = _probe_downloaded_video(candidate)
            if not probe["has_video"]:
                stream_type = "纯音频" if probe["has_audio"] else "未知媒体"
                raise RuntimeError(f"候选地址返回{stream_type}")
            if destination.is_file():
                previous = _probe_downloaded_video(destination)
                old_pixels = int(previous.get("width") or 0) * int(previous.get("height") or 0)
                new_pixels = int(probe.get("width") or 0) * int(probe.get("height") or 0)
                if previous.get("has_video") and old_pixels > new_pixels:
                    probe = dict(previous, kept_existing=True)
                    return destination.stat().st_size, probe, ""
            os.replace(candidate, destination)
            return downloaded, probe, media_url
        except Exception as exc:
            errors.append(f"候选 {index}: {exc}")
        finally:
            if candidate.exists():
                candidate.unlink()
    details = "；".join(errors[-3:]) or "没有媒体候选地址"
    raise RuntimeError("下载结果缺少视频画面流：" + details)


def _download_video(
    session: requests.Session,
    media_url: str,
    destination: Path,
    *,
    workers: int = 1,
) -> int:
    workers = max(1, min(8, int(workers)))
    if workers > 1:
        try:
            return _download_video_parallel(media_url, destination, workers=workers)
        except Exception:
            # Some signed media URLs reject byte ranges. Fall back to one stream.
            pass
    return _download_video_single(session, media_url, destination)


def _download_video_single(
    session: requests.Session,
    media_url: str,
    destination: Path,
) -> int:
    part = destination.with_suffix(destination.suffix + ".part")
    try:
        with session.get(
            media_url,
            headers=HEADERS,
            stream=True,
            allow_redirects=True,
            timeout=(20, 900),
        ) as response:
            response.raise_for_status()
            expected = int(response.headers.get("Content-Length") or 0)
            if expected > MAX_VIDEO_BYTES:
                raise RuntimeError("视频文件超过 1.5GB 上限")
            downloaded = 0
            with part.open("wb") as file_obj:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > MAX_VIDEO_BYTES:
                        raise RuntimeError("视频文件超过 1.5GB 上限")
                    file_obj.write(chunk)
            if downloaded < 1024:
                raise RuntimeError("下载结果不是有效的视频文件")
        os.replace(part, destination)
        return downloaded
    finally:
        if part.exists():
            part.unlink()


def _download_video_parallel(media_url: str, destination: Path, *, workers: int) -> int:
    probe_headers = {**HEADERS, "Range": "bytes=0-0"}
    with requests.get(
        media_url,
        headers=probe_headers,
        stream=True,
        allow_redirects=True,
        timeout=(15, 30),
    ) as probe:
        if probe.status_code != 206:
            raise RuntimeError("媒体服务器未启用分段下载")
        content_range = str(probe.headers.get("Content-Range") or "")
        match = re.search(r"/(\d+)$", content_range)
        if not match:
            raise RuntimeError("媒体服务器未返回文件大小")
        total = int(match.group(1))
    if total < 8 * 1024 * 1024:
        raise RuntimeError("小文件使用单连接更快")
    if total > MAX_VIDEO_BYTES:
        raise RuntimeError("视频文件超过 1.5GB 上限")

    part = destination.with_suffix(destination.suffix + ".part")
    chunk_size = math.ceil(total / workers)
    ranges = [
        (index, index * chunk_size, min(total - 1, (index + 1) * chunk_size - 1))
        for index in range(workers)
        if index * chunk_size < total
    ]
    part_paths = [part.with_suffix(part.suffix + f".{index}") for index, _, _ in ranges]

    def download_range(value: tuple[int, int, int]) -> tuple[int, int]:
        index, start, end = value
        selected = part.with_suffix(part.suffix + f".{index}")
        expected = end - start + 1
        with requests.get(
            media_url,
            headers={**HEADERS, "Range": f"bytes={start}-{end}"},
            stream=True,
            allow_redirects=True,
            timeout=(20, 900),
        ) as response:
            if response.status_code != 206:
                raise RuntimeError(f"分段 {index + 1} 未返回 HTTP 206")
            written = 0
            with selected.open("wb") as file_obj:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        file_obj.write(chunk)
                        written += len(chunk)
            if written != expected:
                raise RuntimeError(f"分段 {index + 1} 大小不完整")
        return index, written

    try:
        with ThreadPoolExecutor(max_workers=len(ranges)) as executor:
            downloaded = sum(size for _, size in executor.map(download_range, ranges))
        with part.open("wb") as output:
            for selected in part_paths:
                with selected.open("rb") as source:
                    shutil.copyfileobj(source, output, length=1024 * 1024)
        if downloaded != total or part.stat().st_size != total:
            raise RuntimeError("分段合并后的文件大小不完整")
        os.replace(part, destination)
        return downloaded
    finally:
        if part.exists():
            part.unlink()
        for selected in part_paths:
            if selected.exists():
                selected.unlink()


def _write_capture_artifacts(
    *,
    root: Path,
    source_url: str,
    metadata: dict[str, Any],
    video_path: Path,
) -> tuple[Path, Path]:
    video_id = metadata["video_id"]
    capture_dir = root / "captures" / video_id
    capture_dir.mkdir(parents=True, exist_ok=True)
    info_path = capture_dir / "info.json"
    script_path = capture_dir / "script.md"
    transcript_path = capture_dir / f"douyin_video_{video_id}_transcript.txt"
    description = metadata["description"]
    title = metadata["title"]
    info = {
        "platform": "douyin",
        "content_type": "video",
        "post_id": video_id,
        "title": title,
        "body": description,
        "source_url": source_url,
        "resolved_url": f"https://www.douyin.com/video/{video_id}",
        "author": {
            "nickname": metadata["author_name"],
            "uid": metadata["author_id"],
        },
        "media": {
            "local_video_path": str(video_path.resolve()),
            "duration_seconds": metadata["duration_seconds"],
            "width": metadata["width"],
            "height": metadata["height"],
            "bitrate": int(metadata.get("bitrate") or 0),
            "source_data_size": int(metadata.get("data_size") or 0),
            "codec": str(metadata.get("codec") or ""),
            "quality": str(metadata.get("media_quality") or "source"),
        },
        "transcript": {"text": description, "source": "douyin_share_caption"},
        "capture_provider": str(metadata.get("parser") or "unknown"),
    }
    info_path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    script_path.write_text(
        f"# {title}\n\n"
        f"- 原链接：{source_url}\n"
        f"- 作品ID：{video_id}\n\n"
        f"## 整理稿\n\n{description}\n\n"
        f"## 原始转写\n\n{description}\n",
        encoding="utf-8",
    )
    transcript_path.write_text(description + "\n", encoding="utf-8")
    return info_path, script_path


def capture_douyin_video(
    share_text: str,
    *,
    root: Path,
    force: bool = False,
    session: requests.Session | None = None,
    strategy: str = "balanced",
    download_workers: int = 4,
) -> CaptureResult:
    source_url = extract_douyin_url(share_text)
    root = root.resolve()
    client = session or requests.Session()
    parser = "public-douyin-parser"

    strategy = str(strategy or "balanced").strip().lower()
    if strategy not in {"fast", "balanced", "browser"}:
        raise ValueError("抓取算法必须是 fast、balanced 或 browser")

    def parse_public() -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                response = client.get(
                    PUBLIC_PARSE_ENDPOINT,
                    params={"url": source_url},
                    headers=HEADERS,
                    timeout=25,
                )
                response.raise_for_status()
                return parse_capture_payload(response.json())
            except (requests.RequestException, ValueError, RuntimeError) as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(0.8 * attempt)
        assert last_error is not None
        raise last_error

    if strategy == "browser":
        try:
            metadata = _parse_with_edge(source_url, root=root, session=client)
            parser = "edge-browser-cdp"
        except Exception as edge_error:
            try:
                metadata = parse_public()
            except Exception as public_error:
                raise RuntimeError(
                    f"浏览器解析失败（{edge_error}）；公共解析器也失败（{public_error}）"
                ) from public_error
    elif strategy == "fast":
        try:
            metadata = parse_public()
        except Exception as public_error:
            raise RuntimeError(f"快速解析失败（{public_error}）") from public_error
    else:
        try:
            metadata = parse_public()
        except Exception as public_error:
            try:
                metadata = _parse_with_edge(source_url, root=root, session=client)
                parser = "edge-browser-cdp"
            except Exception as edge_error:
                raise RuntimeError(
                    f"公共解析器失败（{public_error}）；浏览器兜底也失败（{edge_error}）"
                ) from edge_error
    metadata["parser"] = parser
    video_id = metadata["video_id"]
    video_path = root / f"douyin_video_{video_id}.mp4"
    info_path = root / "captures" / video_id / "info.json"
    script_path = root / "captures" / video_id / "script.md"

    if not force and video_path.exists() and video_path.stat().st_size >= 1024 and info_path.exists():
        cached_probe = _probe_downloaded_video(video_path)
        if not cached_probe["has_video"]:
            force = True
        existing: dict[str, Any] = {}
        try:
            existing_info = json.loads(info_path.read_text(encoding="utf-8-sig"))
            media = existing_info.get("media") if isinstance(existing_info, dict) else {}
            if isinstance(media, dict):
                existing = {
                    "width": media.get("width"),
                    "height": media.get("height"),
                    "bitrate": media.get("bitrate"),
                    "data_size": video_path.stat().st_size,
                    "priority": 0,
                    "h264": str(media.get("codec") or "h264").lower() != "h265",
                }
        except (OSError, UnicodeError, json.JSONDecodeError):
            existing = {}
        available = {
            "width": metadata.get("width"),
            "height": metadata.get("height"),
            "bitrate": metadata.get("bitrate"),
            "data_size": metadata.get("data_size"),
            "priority": 0,
            "h264": str(metadata.get("codec") or "h264").lower() != "h265",
        }
        # Upgrade an older low-resolution/low-bitrate cached file automatically.
        if _source_quality_key(available) > _source_quality_key(existing):
            force = True

    if not force and video_path.exists() and video_path.stat().st_size >= 1024 and info_path.exists():
        return CaptureResult(
            video_id=video_id,
            video_path=video_path.resolve(),
            info_path=info_path.resolve(),
            script_path=script_path.resolve(),
            cached=True,
            bytes_downloaded=0,
            parser=parser,
            width=int(metadata.get("width") or 0),
            height=int(metadata.get("height") or 0),
            bitrate=int(metadata.get("bitrate") or 0),
            media_quality=str(metadata.get("media_quality") or "source"),
        )

    root.mkdir(parents=True, exist_ok=True)
    media_urls = [metadata.get("media_url"), *(metadata.get("media_urls") or [])]
    try:
        downloaded, media_probe, selected_media_url = _download_validated_video(
            client,
            media_urls,
            video_path,
            workers=download_workers,
        )
    except Exception as initial_error:
        if parser != "edge-browser-cdp":
            raise
        public_metadata = parse_public()
        downloaded, media_probe, selected_media_url = _download_validated_video(
            client,
            [public_metadata.get("media_url"), *(public_metadata.get("media_urls") or [])],
            video_path,
            workers=download_workers,
        )
        metadata = public_metadata
        parser = "public-douyin-parser-after-browser"
        metadata["capture_recovery"] = str(initial_error)
    selected = next((c for c in metadata.get("media_candidates", []) if c.get("url") == selected_media_url), {})
    if selected:
        metadata.update({"bitrate": selected.get("bitrate", 0), "codec": selected.get("codec", ""), "media_quality": selected.get("gear", "source")})
    if media_probe.get("kept_existing"):
        metadata["bitrate"] = 0
        metadata["media_quality"] = "kept-higher-resolution-source"
    metadata["parser"] = parser
    metadata["media_url"] = selected_media_url
    metadata["data_size"] = downloaded
    metadata["width"] = int(media_probe.get("width") or metadata.get("width") or 0)
    metadata["height"] = int(media_probe.get("height") or metadata.get("height") or 0)
    if not int(metadata.get("bitrate") or 0) and float(media_probe.get("duration") or 0) > 0:
        metadata["bitrate"] = round(downloaded * 8 / float(media_probe["duration"]))
    info_path, script_path = _write_capture_artifacts(
        root=root,
        source_url=source_url,
        metadata=metadata,
        video_path=video_path,
    )
    return CaptureResult(
        video_id=video_id,
        video_path=video_path.resolve(),
        info_path=info_path.resolve(),
        script_path=script_path.resolve(),
        cached=False,
        bytes_downloaded=downloaded,
        parser=parser,
        width=int(metadata.get("width") or 0),
        height=int(metadata.get("height") or 0),
        bitrate=int(metadata.get("bitrate") or 0),
        media_quality=str(metadata.get("media_quality") or "source"),
    )
