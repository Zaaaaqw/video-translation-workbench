from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import requests

from .content_store import DouyinItem


AGENT_REACH_ROOT = Path(
    os.getenv("AGENT_REACH_SOCIAL_PROJECT", r"external/social-post-extractor-mcp")
)
AGENT_REACH_ENV = AGENT_REACH_ROOT / "config" / "social-post-extractor.env"
LOCAL_TRANSLATION_ENV = (
    Path(__file__).resolve().parents[1]
    / "deployment"
    / "cloudflare"
    / "translation_credentials.env"
)


@dataclass(frozen=True)
class TranslationConfig:
    api_key: str
    base_url: str
    model: str
    source: str


def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip("'\"")
    return values


def load_translation_config() -> TranslationConfig:
    file_values = read_env_file(AGENT_REACH_ENV)
    # The standalone workbench keeps only the small translation credential file.
    # Local values intentionally override the optional Agent Reach fallback.
    file_values.update(read_env_file(LOCAL_TRANSLATION_ENV))

    def value(*keys: str, default: str = "") -> str:
        for key in keys:
            configured = os.getenv(key) or file_values.get(key)
            if configured:
                return configured
        return default

    api_key = value("TRANSLATE_API_KEY", "BAILIAN_API_KEY", "DASHSCOPE_API_KEY")
    base_url = value(
        "TRANSLATE_BASE_URL",
        "BAILIAN_BASE_URL",
        default="https://dashscope.aliyuncs.com/compatible-mode/v1",
    )
    model = value("TRANSLATE_MODEL", "CLEAN_MODEL", default="qwen-flash")
    if not api_key:
        raise RuntimeError("翻译凭据未配置，请检查 translation_credentials.env")
    source = LOCAL_TRANSLATION_ENV if LOCAL_TRANSLATION_ENV.exists() else AGENT_REACH_ENV
    return TranslationConfig(
        api_key=api_key,
        base_url=base_url.rstrip("/"),
        model=model,
        source=str(source),
    )


def translation_health() -> dict[str, Any]:
    try:
        config = load_translation_config()
        return {
            "configured": True,
            "model": config.model,
            "base_url": config.base_url,
            "config_source": config.source,
        }
    except Exception as exc:
        return {"configured": False, "error": str(exc)}


SYSTEM_PROMPT = """你是一名面向英语 TikTok 受众的短视频本地化编辑。
把输入的中文抖音文案和口播稿转换为自然的美式英语，而不是逐字硬译。

要求：
1. 不增加原文没有的事实、数据、优惠、账号或流行趋势。
2. 人名、地名、学校名、班型等专有名词保持一致；没有通行译名时使用拼音，并在首次出现时用简短英文解释。
3. caption_en 简洁、有吸引力，适合 TikTok；保留必要的语气和表情。
4. transcript_en 完整对应中文口播，保留段落，不要总结或删减事实。
5. 生成 3 到 5 个相关英文 hashtags；不要使用中文话题，也不要虚构 @mention。
6. caption_en 中不要放 hashtag；所有 hashtag 只放在 hashtags 数组中。
7. 只返回一个 JSON 对象，字段严格为 caption_en、transcript_en、hashtags。
"""

LOCALIZATION_GLOSSARY = {
    "萧山": "Xiaoshan (a district of Hangzhou; never translate as Shaoxing)",
    "萧中": "Xiaoshan High School",
    "萧北": "Xiaoshan North",
    "三中": "Xiaoshan No. 3 High School",
    "二中": "Xiaoshan No. 2 High School",
    "钱学森班": "Qian Xuesen Class",
    "博雅班": "Boya Class",
    "奔竞班": "Benjing Class",
    "科创班": "Science and Innovation Class",
    "文科实验班": "Humanities Experimental Class",
    "理科实验班": "Science Experimental Class",
    "平行班": "regular class",
    "军训": "military training",
}


def _extract_message_text(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError("翻译服务没有返回 choices")
    content = ((choices[0].get("message") or {}).get("content"))
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text") or item.get("content")
                if text:
                    parts.append(str(text))
        if parts:
            return "\n".join(parts).strip()
    raise RuntimeError("翻译服务返回了未知的消息格式")


def parse_json_response(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence:
        cleaned = fence.group(1)
    else:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start >= 0 and end > start:
            cleaned = cleaned[start : end + 1]
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise RuntimeError("翻译结果不是有效 JSON，请重试") from exc
    if not isinstance(value, dict):
        raise RuntimeError("翻译结果必须是 JSON 对象")
    return value


def _sanitize_hashtags(value: Any) -> list[str]:
    if isinstance(value, str):
        candidates = re.findall(r"#[A-Za-z0-9_]+", value)
        if not candidates:
            candidates = re.split(r"[,，\s]+", value)
    elif isinstance(value, list):
        candidates = [str(item) for item in value]
    else:
        candidates = []
    result: list[str] = []
    for candidate in candidates:
        tag = re.sub(r"[^A-Za-z0-9_]", "", candidate.strip().lstrip("#"))
        if tag:
            normalized = f"#{tag}"
            if normalized.lower() not in {item.lower() for item in result}:
                result.append(normalized)
        if len(result) == 5:
            break
    return result


def _truncate_utf16(text: str, max_units: int = 2200) -> str:
    encoded = text.encode("utf-16-le")
    if len(encoded) <= max_units * 2:
        return text
    return encoded[: max_units * 2].decode("utf-16-le", errors="ignore").rstrip()


def normalize_translation(
    *,
    caption_en: str,
    transcript_en: str,
    hashtags: Any,
    source_zh: str,
) -> tuple[str, str, list[str]]:
    # Models occasionally confuse the neighboring names Xiaoshan and Shaoxing.
    # Correct that deterministic error only when Xiaoshan is present in the source.
    if "萧山" in source_zh or "萧中" in source_zh or "萧北" in source_zh:
        caption_en = re.sub(r"shaoxing", "Xiaoshan", caption_en, flags=re.IGNORECASE)
        transcript_en = re.sub(r"shaoxing", "Xiaoshan", transcript_en, flags=re.IGNORECASE)
        caption_en = re.sub(r"shanghai", "Hangzhou", caption_en, flags=re.IGNORECASE)
        transcript_en = re.sub(r"shanghai", "Hangzhou", transcript_en, flags=re.IGNORECASE)

    # Do not let localization introduce an unsupported ranking claim.
    if not any(term in source_zh for term in ("顶尖", "最好", "最佳", "重点")):
        caption_en = re.sub(r"\btop\s+(?=high schools?\b)", "", caption_en, flags=re.IGNORECASE)

    inline_hashtags = re.findall(r"(?<!\w)#[A-Za-z0-9_]+", caption_en)
    caption_en = re.sub(r"\s*(?<!\w)#[A-Za-z0-9_]+", "", caption_en).strip()
    all_hashtags = _sanitize_hashtags([*inline_hashtags, *(_sanitize_hashtags(hashtags))])
    if "萧山" in source_zh or "萧中" in source_zh or "萧北" in source_zh:
        all_hashtags = [
            re.sub(
                r"shanghai",
                "Hangzhou",
                re.sub(r"shaoxing", "Xiaoshan", tag, flags=re.IGNORECASE),
                flags=re.IGNORECASE,
            )
            for tag in all_hashtags
        ]
    return caption_en, transcript_en, all_hashtags


def translate_item(item: DouyinItem, *, timeout: int = 180) -> dict[str, Any]:
    if not item.caption_zh and not item.transcript_zh:
        raise ValueError("这条视频没有可翻译的中文文案或转写稿")
    config = load_translation_config()
    user_payload = {
        "video_id": item.video_id,
        "caption_zh": item.caption_zh,
        "transcript_zh": item.transcript_zh,
        "target_locale": "en-US",
        "required_glossary": {
            source: target
            for source, target in LOCALIZATION_GLOSSARY.items()
            if source in f"{item.caption_zh}\n{item.transcript_zh}"
        },
    }
    response = requests.post(
        f"{config.base_url}/chat/completions",
        headers={
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": config.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            "temperature": 0.2,
        },
        timeout=timeout,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError as exc:
        detail = ""
        try:
            body = response.json()
            detail = str(body.get("message") or body.get("error") or "")
        except Exception:
            detail = response.text[:300]
        raise RuntimeError(f"翻译接口请求失败（HTTP {response.status_code}）：{detail}") from exc

    translated = parse_json_response(_extract_message_text(response.json()))
    caption_en, transcript_en, hashtags = normalize_translation(
        caption_en=str(translated.get("caption_en") or "").strip(),
        transcript_en=str(translated.get("transcript_en") or "").strip(),
        hashtags=translated.get("hashtags"),
        source_zh=f"{item.caption_zh}\n{item.transcript_zh}",
    )
    if not caption_en:
        raise RuntimeError("翻译结果缺少 caption_en")
    if item.transcript_zh and not transcript_en:
        raise RuntimeError("翻译结果缺少 transcript_en")
    tiktok_caption = _truncate_utf16(
        "\n\n".join(part for part in (caption_en, " ".join(hashtags)) if part)
    )
    return {
        "caption_en": caption_en,
        "transcript_en": transcript_en,
        "hashtags": hashtags,
        "tiktok_caption": tiktok_caption,
        "provider": {
            "name": "agent-reach-bailian",
            "model": config.model,
            "base_url": config.base_url,
        },
        "created_at": datetime.now(timezone.utc).astimezone().isoformat(),
    }


def adapt_transcript_for_dubbing(
    item: DouyinItem,
    transcript_en: str,
    *,
    target_duration_seconds: float,
    voice_rate: float,
    timeout: int = 180,
) -> str:
    """Create a time-aware spoken-English script while preserving source facts."""
    source = transcript_en.strip()
    if not source:
        raise ValueError("英文口播稿为空")
    config = load_translation_config()
    target_words = max(12, round(target_duration_seconds * 2.3 * voice_rate))
    minimum_words = max(10, round(target_words * 0.88))
    maximum_words = max(minimum_words + 2, round(target_words * 1.06))
    prompt: dict[str, Any] = {
        "task": "Adapt the English translation into a concise natural voice-over script.",
        "requirements": [
            "Preserve every proper noun, number, route, station or exit, and core fact from the Chinese source.",
            "Remove repetition, filler, parenthetical explanations, hashtags, and visual-only wording.",
            "Compress repeated names and directions after their first mention; use compact list-like phrasing where appropriate.",
            "Use short conversational American-English sentences that sound natural when spoken.",
            "Do not add rankings, locations, opinions, or facts absent from the source.",
            f"Aim for {minimum_words}-{maximum_words} English words so it fits the source video duration.",
            "Return JSON with exactly one field: dub_script_en.",
        ],
        "video_duration_seconds": round(target_duration_seconds, 3),
        "voice_rate": voice_rate,
        "caption_zh": item.caption_zh,
        "transcript_zh": item.transcript_zh,
        "translation_en": source,
        "required_glossary": {
            key: value
            for key, value in LOCALIZATION_GLOSSARY.items()
            if key in f"{item.caption_zh}\n{item.transcript_zh}"
        },
    }
    script = ""
    for attempt in range(3):
        response = requests.post(
            f"{config.base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": config.model,
                "messages": [
                    {
                        "role": "system",
                        "content": "You are an expert English dubbing adapter. Obey the word limit exactly and return JSON only.",
                    },
                    {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
                ],
                "temperature": 0.1,
            },
            timeout=timeout,
        )
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            raise RuntimeError(f"配音文案适配请求失败（HTTP {response.status_code}）") from exc
        value = parse_json_response(_extract_message_text(response.json()))
        script = str(value.get("dub_script_en") or "").strip()
        if not script:
            raise RuntimeError("配音文案适配结果为空")
        word_count = len(re.findall(r"\b[\w’'-]+\b", script))
        if minimum_words <= word_count <= maximum_words:
            break
        prompt["previous_draft"] = script
        prompt["previous_word_count"] = word_count
        prompt["correction"] = (
            f"Rewrite the previous draft to strictly contain {minimum_words}-{maximum_words} words. "
            "Use semicolons and compact allocation lists. Count words before returning."
        )
    _, corrected, _ = normalize_translation(
        caption_en="placeholder",
        transcript_en=script,
        hashtags=[],
        source_zh=f"{item.caption_zh}\n{item.transcript_zh}",
    )
    return corrected.strip()
