from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from .translator import load_translation_config, parse_json_response


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MUSIC_DIR = PROJECT_ROOT / "deployment" / "tiktok_music"
CACHE_FILE = MUSIC_DIR / "us_hot_songs.json"
MODEL_SETTINGS_FILE = PROJECT_ROOT / "deployment" / "browser-use" / "ai_model.json"
APPLE_US_CHART_URL = "https://rss.marketingtools.apple.com/api/v2/us/music/most-played/100/songs.json"
TIKTOK_US_TRENDS_URL = "https://ads.tiktok.com/business/creativecenter/inspiration/popular/music/pc/en?countryCode=US&period=7"
CACHE_TTL_SECONDS = 6 * 60 * 60
_CACHE_LOCK = threading.RLock()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat()


def _read_model_settings() -> dict[str, Any]:
    try:
        value = json.loads(MODEL_SETTINGS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        value = {}
    return value if isinstance(value, dict) else {}


def music_model_name() -> str:
    settings = _read_model_settings()
    return str(os.getenv("MUSIC_MATCH_MODEL") or settings.get("music_match_model") or "qwen-flash").strip()


def ai_music_health() -> dict[str, Any]:
    settings = _read_model_settings()
    try:
        config = load_translation_config()
        configured = True
        provider = "DashScope OpenAI-compatible"
        source = config.source
    except Exception as exc:
        configured = False
        provider = ""
        source = str(exc)
    return {
        "configured": configured,
        "provider": provider,
        "music_match_model": music_model_name(),
        "browser_use_model": str(settings.get("browser_use_model") or "qwen-vl-max"),
        "credential_source": source,
        "region": "US",
        "cache_exists": CACHE_FILE.is_file(),
    }


def _normalize_apple_song(value: dict[str, Any], rank: int) -> dict[str, Any]:
    song_id = str(value.get("id") or f"apple-us-{rank}")
    genres = [str(item.get("name") or "").strip() for item in value.get("genres") or [] if isinstance(item, dict)]
    return {
        "id": song_id[:100],
        "rank": rank,
        "title": re.sub(r"\s+", " ", str(value.get("name") or "").strip())[:160],
        "artist": re.sub(r"\s+", " ", str(value.get("artistName") or "").strip())[:160],
        "genres": [item for item in genres if item][:8],
        "artwork_url": str(value.get("artworkUrl100") or ""),
        "chart_url": str(value.get("url") or ""),
        "tiktok_search_query": re.sub(
            r"\s+", " ", f"{value.get('name') or ''} {value.get('artistName') or ''}".strip()
        )[:240],
        "region": "US",
        "source": "Apple Music US Top Songs",
    }


def _read_cache() -> dict[str, Any]:
    try:
        value = json.loads(CACHE_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        value = {}
    if not isinstance(value, dict) or not isinstance(value.get("songs"), list):
        return {}
    return value


def _write_cache(value: dict[str, Any]) -> None:
    MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    temporary = CACHE_FILE.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(CACHE_FILE)


def refresh_us_hot_songs(*, timeout: int = 25) -> dict[str, Any]:
    headers = {"User-Agent": "VideoWorkbench/1.8 (+US music discovery)"}
    # Apple RSS is reachable directly on this host; inherited desktop proxy settings
    # can stall during TLS negotiation. Prefer direct access and retain the normal
    # environment-aware request as a fallback for other deployments.
    direct = requests.Session()
    direct.trust_env = False
    try:
        response = direct.get(APPLE_US_CHART_URL, headers=headers, timeout=(8, timeout))
    except requests.RequestException:
        response = requests.get(APPLE_US_CHART_URL, headers=headers, timeout=(8, timeout))
    response.raise_for_status()
    payload = response.json()
    results = ((payload.get("feed") or {}).get("results") or [])
    songs = [_normalize_apple_song(item, rank) for rank, item in enumerate(results, 1) if isinstance(item, dict)]
    songs = [song for song in songs if song["title"] and song["artist"]]
    if not songs:
        raise RuntimeError("美国区音乐榜返回为空")
    value = {
        "version": 1,
        "region": "US",
        "fetched_at": _now_iso(),
        "fetched_unix": int(time.time()),
        "source": "Apple Music US Top Songs",
        "source_url": APPLE_US_CHART_URL,
        "tiktok_trends_url": TIKTOK_US_TRENDS_URL,
        "usage_note": "用于发现美国当前热歌；发布前在 TikTok Studio 原生音乐搜索中核对可用版本。",
        "songs": songs,
    }
    _write_cache(value)
    return value


def load_us_hot_songs(*, refresh: bool = False, max_age_seconds: int = CACHE_TTL_SECONDS) -> dict[str, Any]:
    with _CACHE_LOCK:
        cached = _read_cache()
        age = time.time() - float(cached.get("fetched_unix") or 0) if cached else float("inf")
        if cached and not refresh and age <= max(60, int(max_age_seconds)):
            cached["cache_age_seconds"] = max(0, int(age))
            return cached
        try:
            value = refresh_us_hot_songs()
            value["cache_age_seconds"] = 0
            return value
        except Exception as exc:
            if cached:
                cached["cache_age_seconds"] = max(0, int(age))
                cached["refresh_warning"] = str(exc)
                return cached
            raise RuntimeError(f"美国区热歌更新失败：{exc}") from exc


def search_us_hot_songs(songs: list[dict[str, Any]], query: str = "", *, limit: int = 50) -> list[dict[str, Any]]:
    terms = [term for term in re.split(r"\s+", str(query or "").strip().lower()) if term]
    result: list[dict[str, Any]] = []
    for song in songs:
        haystack = " ".join(
            [str(song.get("title") or ""), str(song.get("artist") or ""), " ".join(song.get("genres") or [])]
        ).lower()
        if terms and not all(term in haystack for term in terms):
            continue
        result.append(dict(song))
        if len(result) >= max(1, min(100, int(limit))):
            break
    return result


def _extract_message(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError("AI 选曲服务没有返回 choices")
    content = ((choices[0].get("message") or {}).get("content"))
    if isinstance(content, str) and content.strip():
        return content.strip()
    raise RuntimeError("AI 选曲服务返回格式异常")


def _merge_ai_choices(
    songs: list[dict[str, Any]], choices: list[dict[str, Any]], *, limit: int
) -> list[dict[str, Any]]:
    by_id = {str(song.get("id")): song for song in songs}
    ranked: list[dict[str, Any]] = []
    seen: set[str] = set()
    for choice in choices:
        song_id = str(choice.get("id") or "")
        if song_id not in by_id or song_id in seen:
            continue
        value = dict(by_id[song_id])
        try:
            value["match_score"] = max(0, min(100, int(float(choice.get("score") or 0))))
        except (TypeError, ValueError):
            value["match_score"] = 0
        value["match_reason"] = re.sub(r"\s+", " ", str(choice.get("reason") or "内容氛围匹配").strip())[:180]
        ranked.append(value)
        seen.add(song_id)
        if len(ranked) >= limit:
            return ranked
    for song in songs:
        song_id = str(song.get("id") or "")
        if song_id in seen:
            continue
        value = dict(song)
        value["match_score"] = max(1, 72 - int(song.get("rank") or 100) // 3)
        value["match_reason"] = "美国榜单热度优先，建议在 TikTok 中试听后确认"
        ranked.append(value)
        if len(ranked) >= limit:
            break
    return ranked


def recommend_us_hot_songs(
    content_text: str,
    songs: list[dict[str, Any]],
    *,
    limit: int = 5,
    timeout: int = 60,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    candidates = songs[:40]
    if not candidates:
        return [], {"used": False, "error": "候选歌曲为空"}
    config = load_translation_config()
    model = music_model_name()
    prompt = {
        "task": "Select US-chart songs that best fit a short TikTok travel video.",
        "target_audience": "United States TikTok viewers",
        "video_content": str(content_text or "")[:6500],
        "candidates": [
            {
                "id": song["id"],
                "rank": song["rank"],
                "title": song["title"],
                "artist": song["artist"],
                "genres": song.get("genres") or [],
            }
            for song in candidates
        ],
        "rules": [
            "Match mood, pacing, imagery, destination and voice-over tone.",
            "Use chart rank only as a weak popularity prior.",
            "Do not invent song facts, TikTok availability or licensing claims.",
            f"Return exactly {min(limit, len(candidates))} unique choices from the candidate ids.",
            "Return JSON only: {\"choices\":[{\"id\":\"...\",\"score\":0-100,\"reason\":\"short Chinese reason\"}]}",
        ],
    }
    response = requests.post(
        f"{config.base_url}/chat/completions",
        headers={"Authorization": f"Bearer {config.api_key}", "Content-Type": "application/json"},
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": "You are a precise music supervisor. Use only supplied candidates."},
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
            "temperature": 0.1,
        },
        timeout=timeout,
    )
    response.raise_for_status()
    parsed = parse_json_response(_extract_message(response.json()))
    raw_choices = parsed.get("choices") or []
    choices = [item for item in raw_choices if isinstance(item, dict)]
    return _merge_ai_choices(candidates, choices, limit=max(1, min(10, int(limit)))), {
        "used": True,
        "provider": "DashScope OpenAI-compatible",
        "model": model,
    }
