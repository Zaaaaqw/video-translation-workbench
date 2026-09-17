from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from douyin_translate_app.translator import (  # noqa: E402
    _extract_message_text,
    load_translation_config,
    parse_json_response,
)


PROGRESS_PREFIX = "SPEECH_PROGRESS="
SYSTEM_PROMPT = """你是短视频字幕校对与美式英语配音翻译专家。
输入是按时间切分的视频真实口播 ASR 片段。发布副标题仅作专有名词参考，严禁把副标题中未被说出的句子添加到口播。

要求：
1. 每个输入 index 必须返回且只返回一次，顺序不变。
2. text_zh 只纠正同音字、繁简体、地名、店名和明显识别错误，不改变事实。
3. text_en 是自然、简洁、可朗读的美式英语，内容对应同一片段。
4. 地铁线路、出口、价格、距离、时间、景点和店名必须保留。
5. 英文应尽量适配 max_words；必要时用短语，禁止增加原文没有的事实。
6. 每段 text_en 必须是非空英文字符串；短句也必须翻译，保留原 index，禁止省略或合并片段。
7. 只返回 JSON：{"segments":[{"index":0,"text_zh":"...","text_en":"..."}]}。
"""


def _progress(percent: int, message: str) -> None:
    payload = {"progress": max(0, min(100, int(percent))), "message": str(message)}
    print(PROGRESS_PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)


def _request_batch(config, reference: str, batch: list[dict], attempts: int = 3) -> dict:
    last_error: Exception | None = None
    for attempt in range(1, max(1, attempts) + 1):
        try:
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
                            "content": json.dumps(
                                {"reference_caption": reference, "segments": batch},
                                ensure_ascii=False,
                            ),
                        },
                    ],
                    "temperature": 0.1,
                },
                timeout=(20, 120),
            )
            response.raise_for_status()
            return parse_json_response(_extract_message_text(response.json()))
        except Exception as exc:
            last_error = exc
            if attempt >= max(1, attempts):
                break
            _progress(2, f"字幕翻译连接波动，正在重试（{attempt + 1}/{attempts}）")
            time.sleep(min(4, attempt * 1.5))
    raise RuntimeError(f"Timed subtitle translation failed: {last_error}")



def _valid_segments(parsed, expected: set[int]) -> dict[int, dict]:
    """Accept only unambiguous, nonempty results tied to original indexes."""
    returned = parsed.get("segments") if isinstance(parsed, dict) else None
    if not isinstance(returned, list):
        return {}
    valid, seen = {}, set()
    for item in returned:
        if not isinstance(item, dict):
            continue
        raw_index = item.get("index")
        if isinstance(raw_index, bool) or not isinstance(raw_index, (int, str)):
            continue
        try:
            index = int(raw_index)
        except ValueError:
            continue
        if index not in expected:
            continue
        if index in seen:
            valid.pop(index, None)
            continue
        seen.add(index)
        english = item.get("text_en")
        if not isinstance(english, str) or not english.strip():
            continue
        if english.strip().lower() in {"null", "none", "n/a", "undefined"}:
            continue
        if not any("a" <= c.lower() <= "z" for c in english):
            continue
        valid[index] = dict(item, text_en=english.strip())
    return valid


def _translate_batch_validated(config, reference: str, batch: list[dict], attempts: int = 3) -> dict[int, dict]:
    completed = {}
    last_issue = "响应缺少有效英文"
    limit = max(1, attempts)
    for attempt in range(limit):
        pending = [source for source in batch if source["index"] not in completed]
        if not pending:
            return completed
        # Repair only bad segments individually; keep successful translations.
        groups = [pending] if attempt == 0 else [[source] for source in pending]
        for group in groups:
            try:
                parsed = _request_batch(config, reference, group, attempts=1)
                valid = _valid_segments(parsed, {source["index"] for source in group})
                completed.update(valid)
                if len(valid) != len(group):
                    last_issue = "响应包含空英文、缺失片段或重复编号"
            except Exception:
                last_issue = "翻译请求未完成"
        missing = [source["index"] for source in batch if source["index"] not in completed]
        if not missing:
            return completed
        if attempt + 1 < limit:
            _progress(2, f"已保留 {len(completed)}/{len(batch)} 段英文；正在补译片段 {missing}（{attempt + 2}/{limit}）")
            time.sleep(min(4, (attempt + 1) * 1.5))
    raise RuntimeError(
        f"英文字幕片段 {missing} 经 {limit} 轮尝试仍未完成（{last_issue}）。"
        "中文口播识别缓存已保留，请稍后重试翻译。"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Correct and translate timed ASR segments")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--voice-rate", type=float, default=1.12)
    parser.add_argument("--batch-size", type=int, default=24)
    parser.add_argument("--source-fingerprint", default="")
    args = parser.parse_args()

    payload = json.loads(args.input.read_text(encoding="utf-8-sig"))
    source_segments = payload.get("segments") or []
    if not source_segments:
        raise RuntimeError("No ASR segments to translate")
    reference = args.reference.read_text(encoding="utf-8-sig")
    config = load_translation_config()
    translated: list[dict] = []

    indexed = []
    for index, segment in enumerate(source_segments):
        duration = max(0.5, float(segment["end"]) - float(segment["start"]))
        indexed.append(
            {
                "index": index,
                "start": segment["start"],
                "end": segment["end"],
                "max_words": max(3, math.ceil(duration * 2.35 * args.voice_rate)),
                "text_zh_raw": str(segment["text_zh"]).strip(),
            }
        )

    batch_size = max(1, int(args.batch_size))
    total_batches = max(1, math.ceil(len(indexed) / batch_size))
    _progress(2, f"正在分段翻译 {len(indexed)} 条字幕")
    for batch_number, offset in enumerate(range(0, len(indexed), batch_size), 1):
        batch = indexed[offset : offset + batch_size]
        by_index = _translate_batch_validated(config, reference, batch)
        for source in batch:
            item = by_index.get(source["index"])
            if not item:
                raise RuntimeError(f"Translation omitted segment {source['index']}")
            text_en = str(item.get("text_en") or "").strip()
            if not text_en:
                raise RuntimeError(f"Translation returned empty English for segment {source['index']}")
            translated.append(
                {
                    "index": source["index"],
                    "start": source["start"],
                    "end": source["end"],
                    "text_zh_raw": source["text_zh_raw"],
                    "text_zh": str(item.get("text_zh") or source["text_zh_raw"]).strip(),
                    "text_en": text_en,
                }
            )
        _progress(
            5 + int(batch_number / total_batches * 90),
            f"英文字幕翻译完成 {batch_number}/{total_batches} 批",
        )

    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            {
                "provider": {"name": "timed-asr-translation", "model": config.model},
                "source_fingerprint": args.source_fingerprint,
                "asr_model_requested": payload.get("requested_model") or payload.get("model"),
                "asr_model": payload.get("model"),
                "asr_device": payload.get("device"),
                "voice_rate": args.voice_rate,
                "segments": translated,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    _progress(100, f"英文时间轴已生成，共 {len(translated)} 段")
    print(
        json.dumps(
            {
                "status": "complete",
                "segments": len(translated),
                "english_words": sum(len(item["text_en"].split()) for item in translated),
                "output": str(output),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
