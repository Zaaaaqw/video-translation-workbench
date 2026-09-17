from __future__ import annotations

import json
import base64
import math
import re
import shutil
import socket
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin
from urllib.request import urlopen

import requests

EDGE_PATHS = (
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
)
VIDEO_LINK_RE = re.compile(r"/(?:video|note)/(\d{12,24})(?:[/?#]|$)")
COUNT_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)\s*([万wW]?)")
TOURISM_TERMS = (
    "上海",
    "旅游",
    "旅行",
    "攻略",
    "citywalk",
    "景点",
    "打卡",
    "路线",
    "外滩",
    "陆家嘴",
    "南京路",
    "豫园",
    "迪士尼",
    "美食",
    "酒店",
)
DEFAULT_KEYWORDS = ["上海旅游", "上海旅行攻略", "上海Citywalk"]
SETTINGS_PATH = Path(__file__).resolve().parent / "crawler_settings.json"
PERSISTENT_PROFILE = Path(__file__).resolve().parents[1] / "deployment" / "crawler-edge-profile"


@dataclass(frozen=True)
class DiscoveryCandidate:
    video_id: str
    url: str
    keyword: str
    text: str
    source_order: int
    popularity: float
    score: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CrawlerSettings:
    enabled: bool = False
    keywords: tuple[str, ...] = tuple(DEFAULT_KEYWORDS)
    interval_minutes: int = 60
    max_items_per_run: int = 5
    search_limit_per_keyword: int = 24
    scroll_rounds: int = 4
    ranking: str = "balanced"
    capture_strategy: str = "balanced"
    capture_workers: int = 2
    download_workers: int = 4
    translate_workers: int = 3
    auto_translate: bool = True

    def as_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["keywords"] = list(self.keywords)
        return value


def normalize_crawler_settings(value: dict[str, Any] | None) -> CrawlerSettings:
    raw = value if isinstance(value, dict) else {}
    keywords_value = raw.get("keywords", DEFAULT_KEYWORDS)
    if isinstance(keywords_value, str):
        keywords_value = re.split(r"[,，\n]+", keywords_value)
    keywords = tuple(
        dict.fromkeys(
            cleaned
            for item in (keywords_value or [])
            if (cleaned := str(item).strip().lstrip("#").strip())
        )
    )[:10]
    if not keywords:
        keywords = tuple(DEFAULT_KEYWORDS)

    def bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
        try:
            result = int(raw.get(name, default))
        except (TypeError, ValueError):
            result = default
        return max(minimum, min(maximum, result))

    ranking = str(raw.get("ranking") or "balanced").strip().lower()
    if ranking not in {"balanced", "relevance", "popular", "latest"}:
        ranking = "balanced"
    capture_strategy = str(raw.get("capture_strategy") or "balanced").strip().lower()
    if capture_strategy not in {"fast", "balanced", "browser"}:
        capture_strategy = "balanced"
    return CrawlerSettings(
        enabled=bool(raw.get("enabled", False)),
        keywords=keywords,
        interval_minutes=bounded_int("interval_minutes", 60, 1, 1440),
        max_items_per_run=bounded_int("max_items_per_run", 5, 1, 30),
        search_limit_per_keyword=bounded_int("search_limit_per_keyword", 24, 5, 100),
        scroll_rounds=bounded_int("scroll_rounds", 4, 1, 12),
        ranking=ranking,
        capture_strategy=capture_strategy,
        capture_workers=bounded_int("capture_workers", 2, 1, 3),
        download_workers=bounded_int("download_workers", 4, 1, 8),
        translate_workers=bounded_int("translate_workers", 3, 1, 6),
        auto_translate=bool(raw.get("auto_translate", True)),
    )


def load_crawler_settings(path: Path | None = None) -> CrawlerSettings:
    selected = path or SETTINGS_PATH
    try:
        raw = json.loads(selected.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raw = {}
    return normalize_crawler_settings(raw)


def save_crawler_settings(settings: CrawlerSettings, path: Path | None = None) -> Path:
    selected = path or SETTINGS_PATH
    selected.parent.mkdir(parents=True, exist_ok=True)
    temporary = selected.with_suffix(selected.suffix + ".tmp")
    temporary.write_text(
        json.dumps(settings.as_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(selected)
    return selected


def _popularity_from_text(text: str) -> float:
    values: list[float] = []
    for number, suffix in COUNT_RE.findall(text or ""):
        value = float(number)
        if suffix.lower() == "w" or suffix == "万":
            value *= 10_000
        values.append(value)
    return max(values, default=0.0)


def score_candidate(
    *,
    keyword: str,
    text: str,
    source_order: int,
    ranking: str,
) -> tuple[float, float]:
    normalized = (text or "").casefold()
    keyword_normalized = keyword.casefold()
    relevance = 5.0 if keyword_normalized and keyword_normalized in normalized else 0.0
    relevance += sum(1.0 for term in TOURISM_TERMS if term.casefold() in normalized)
    popularity = _popularity_from_text(text)
    popularity_score = math.log10(popularity + 1.0)
    order_score = max(0.0, 3.0 - source_order * 0.04)
    if ranking == "relevance":
        score = relevance * 2.0 + order_score
    elif ranking == "popular":
        score = popularity_score * 2.5 + relevance
    elif ranking == "latest":
        score = order_score * 3.0 + relevance * 0.5
    else:
        score = relevance * 1.5 + popularity_score + order_score
    return round(score, 4), popularity


def rank_candidates(
    raw_candidates: list[dict[str, Any]],
    *,
    ranking: str,
    excluded_ids: set[str] | None = None,
) -> list[DiscoveryCandidate]:
    excluded = excluded_ids or set()
    unique: dict[str, DiscoveryCandidate] = {}
    for order, raw in enumerate(raw_candidates):
        url = str(raw.get("url") or "").strip()
        match = VIDEO_LINK_RE.search(url)
        if not match:
            continue
        video_id = match.group(1)
        if video_id in excluded:
            continue
        keyword = str(raw.get("keyword") or "").strip()
        text = re.sub(r"\s+", " ", str(raw.get("text") or "")).strip()[:1000]
        score, popularity = score_candidate(
            keyword=keyword,
            text=text,
            source_order=int(raw.get("source_order", order)),
            ranking=ranking,
        )
        candidate = DiscoveryCandidate(
            video_id=video_id,
            url=f"https://www.douyin.com/video/{video_id}",
            keyword=keyword,
            text=text,
            source_order=int(raw.get("source_order", order)),
            popularity=popularity,
            score=score,
        )
        previous = unique.get(video_id)
        if previous is None or candidate.score > previous.score:
            unique[video_id] = candidate
    return sorted(unique.values(), key=lambda item: (-item.score, item.source_order, item.video_id))


def extract_search_response_candidates(
    payload: Any,
    *,
    keyword: str,
    start_order: int = 0,
) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    seen: set[str] = set()

    def visit(node: Any) -> None:
        if isinstance(node, list):
            for child in node:
                visit(child)
            return
        if not isinstance(node, dict):
            return
        video_id = str(node.get("aweme_id") or node.get("item_id") or "").strip()
        if re.fullmatch(r"\d{12,24}", video_id) and video_id not in seen:
            seen.add(video_id)
            statistics = node.get("statistics") or {}
            if not isinstance(statistics, dict):
                statistics = {}
            digg_count = int(statistics.get("digg_count") or 0)
            collect_count = int(statistics.get("collect_count") or 0)
            text = str(node.get("desc") or node.get("title") or "").strip()
            if digg_count or collect_count:
                text = f"{text} 点赞{digg_count} 收藏{collect_count}".strip()
            values.append(
                {
                    "url": f"https://www.douyin.com/video/{video_id}",
                    "text": text,
                    "keyword": keyword,
                    "source_order": start_order + len(values),
                }
            )
        for child in node.values():
            if isinstance(child, (dict, list)):
                visit(child)

    visit(payload)
    return values


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def open_douyin_login_window(keyword: str = "上海旅游") -> dict[str, Any]:
    edge = next((path for path in EDGE_PATHS if path.exists()), None)
    if edge is None:
        raise RuntimeError("自动采集需要 Microsoft Edge")
    PERSISTENT_PROFILE.mkdir(parents=True, exist_ok=True)
    search_url = "https://www.douyin.com/search/" + quote(keyword.strip().lstrip("#") or "上海旅游") + "?type=video"
    process = subprocess.Popen(
        [
            str(edge),
            "--new-window",
            "--no-first-run",
            "--no-default-browser-check",
            "--noerrdialogs",
            "--start-maximized",
            "--lang=zh-CN",
            f"--user-data-dir={PERSISTENT_PROFILE}",
            search_url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(0.4)
    if process.poll() is not None:
        raise RuntimeError(
            "Edge 进程已退出；请登录服务器的 RDP 桌面后重试"
        )
    return {"pid": process.pid, "profile": str(PERSISTENT_PROFILE), "url": search_url}


def discover_douyin_candidates(
    settings: CrawlerSettings,
    *,
    excluded_ids: set[str] | None = None,
) -> list[DiscoveryCandidate]:
    try:
        import websocket
    except ImportError as exc:
        raise RuntimeError("搜索组件 websocket-client 未安装") from exc
    edge = next((path for path in EDGE_PATHS if path.exists()), None)
    if edge is None:
        raise RuntimeError("自动采集需要 Microsoft Edge")

    port = _free_port()
    profile = PERSISTENT_PROFILE
    profile.mkdir(parents=True, exist_ok=True)
    process: subprocess.Popen[bytes] | None = None
    ws = None
    raw_candidates: list[dict[str, Any]] = []
    try:
        process = subprocess.Popen(
            [
                str(edge),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--mute-audio",
                "--lang=zh-CN",
                "--window-size=1440,1200",
                f"--remote-debugging-port={port}",
                "--remote-allow-origins=*",
                f"--user-data-dir={profile}",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        targets: list[dict[str, Any]] = []
        for _ in range(48):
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
        page = None
        try:
            created = requests.put(
                f"http://127.0.0.1:{port}/json/new?about%3Ablank",
                timeout=5,
            )
            created.raise_for_status()
            page = created.json()
        except (requests.RequestException, ValueError):
            page = next((value for value in targets if value.get("type") == "page"), None)
        if not page:
            raise RuntimeError("Edge 搜索会话启动超时")
        ws = websocket.create_connection(
            page["webSocketDebuggerUrl"], timeout=8, suppress_origin=True
        )
        sequence = 0
        response_request_ids: list[str] = []
        captured_request_ids: set[str] = set()

        def call(method: str, params: dict[str, Any] | None = None, timeout: float = 20) -> dict[str, Any]:
            nonlocal sequence
            sequence += 1
            command_id = sequence
            ws.send(json.dumps({"id": command_id, "method": method, "params": params or {}}))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                ws.settimeout(max(0.1, deadline - time.monotonic()))
                message = json.loads(ws.recv())
                if message.get("id") == command_id:
                    if message.get("error"):
                        raise RuntimeError(f"Edge DevTools {method} 失败")
                    return message.get("result") or {}
                if message.get("method") == "Network.responseReceived":
                    event = message.get("params") or {}
                    response = event.get("response") or {}
                    response_url = str(response.get("url") or "").lower()
                    mime = str(response.get("mimeType") or "").lower()
                    request_id = str(event.get("requestId") or "")
                    resource_type = str(event.get("type") or "")
                    if (
                        request_id
                        and request_id not in captured_request_ids
                        and "search" in response_url
                        and ("json" in mime or resource_type in {"XHR", "Fetch"})
                    ):
                        captured_request_ids.add(request_id)
                        response_request_ids.append(request_id)
            raise RuntimeError(f"Edge DevTools {method} 超时")

        call("Page.enable")
        call("Network.enable")
        for keyword in settings.keywords:
            search_url = "https://www.douyin.com/search/" + quote(keyword) + "?type=video"
            call("Page.navigate", {"url": search_url})
            time.sleep(2.5)
            seen_for_keyword: set[str] = set()
            for round_index in range(settings.scroll_rounds):
                expression = """JSON.stringify(Array.from(document.querySelectorAll('a[href*="/video/"],a[href*="/note/"]')).map((a,i)=>({url:new URL(a.getAttribute('href'),location.origin).href,text:(a.innerText||a.parentElement?.innerText||'').trim(),order:i})).filter(x=>x.url))"""
                result = call(
                    "Runtime.evaluate",
                    {"expression": expression, "returnByValue": True},
                    timeout=8,
                )
                raw_value = ((result.get("result") or {}).get("value")) or "[]"
                try:
                    page_values = json.loads(raw_value)
                except json.JSONDecodeError:
                    page_values = []
                pending_request_ids = list(response_request_ids)
                response_request_ids.clear()
                for request_id in pending_request_ids:
                    try:
                        body_result = call(
                            "Network.getResponseBody",
                            {"requestId": request_id},
                            timeout=6,
                        )
                        body = str(body_result.get("body") or "")
                        if body_result.get("base64Encoded"):
                            body = base64.b64decode(body).decode("utf-8", errors="replace")
                        response_payload = json.loads(body)
                    except (RuntimeError, ValueError, UnicodeError):
                        continue
                    raw_candidates.extend(
                        extract_search_response_candidates(
                            response_payload,
                            keyword=keyword,
                            start_order=round_index * 100,
                        )
                    )
                for value in page_values:
                    url = urljoin(search_url, str(value.get("url") or ""))
                    match = VIDEO_LINK_RE.search(url)
                    if not match or match.group(1) in seen_for_keyword:
                        continue
                    seen_for_keyword.add(match.group(1))
                    raw_candidates.append(
                        {
                            "url": url,
                            "text": value.get("text") or "",
                            "keyword": keyword,
                            "source_order": round_index * 100 + int(value.get("order") or 0),
                        }
                    )
                    if len(seen_for_keyword) >= settings.search_limit_per_keyword:
                        break
                if len(seen_for_keyword) >= settings.search_limit_per_keyword:
                    break
                call(
                    "Runtime.evaluate",
                    {"expression": "window.scrollBy(0, Math.max(window.innerHeight*1.8,1200)); true", "returnByValue": True},
                    timeout=5,
                )
                time.sleep(1.2)
        ranked = rank_candidates(
            raw_candidates,
            ranking=settings.ranking,
            excluded_ids=excluded_ids,
        )
        if not ranked:
            try:
                page_state = call(
                    "Runtime.evaluate",
                    {
                        "expression": "JSON.stringify({title:document.title,text:(document.body?.innerText||'').slice(0,500)})",
                        "returnByValue": True,
                    },
                    timeout=5,
                )
                raw_state = ((page_state.get("result") or {}).get("value")) or "{}"
                state = json.loads(raw_state)
                summary = re.sub(r"\s+", " ", str(state.get("text") or "")).strip()[:180]
            except Exception:
                summary = ""
            if any(word in summary for word in ("登录", "验证码", "扫码")):
                raise RuntimeError("抖音搜索需要先登录；请点击“打开登录窗口”，登录后关闭 Edge 再重试")
            if summary:
                raise RuntimeError(f"搜索页暂未返回作品：{summary}")
            raise RuntimeError(
                "抖音搜索页暂未返回作品；请先点击“打开登录窗口”登录一次，"
                "关闭 Edge 后重试"
            )
        return ranked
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
