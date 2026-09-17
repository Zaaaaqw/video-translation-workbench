from __future__ import annotations

import hashlib
import math
import mimetypes
import secrets
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

import requests

from .tiktok_store import TikTokConfig, clear_tokens, load_tokens, save_tokens


AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
REVOKE_URL = "https://open.tiktokapis.com/v2/oauth/revoke/"
USER_INFO_URL = "https://open.tiktokapis.com/v2/user/info/"
CREATOR_INFO_URL = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"
DIRECT_POST_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"
HTTP_TIMEOUT = (15, 90)


class TikTokAPIError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", action: str = ""):
        super().__init__(message)
        self.code = code
        self.action = action


def _api_error(action: str, code: str, message: str) -> TikTokAPIError:
    reconnect = code in {
        "access_token_invalid", "invalid_grant", "scope_not_authorized",
    }
    return TikTokAPIError(
        f"{action}失败：{code} · {message}",
        code=code,
        action="reconnect_tiktok" if reconnect else "",
    )


def generate_pkce_verifier() -> str:
    # token_urlsafe uses only RFC 3986 unreserved characters and produces
    # 86 characters for 64 random bytes (TikTok accepts 43-128).
    return secrets.token_urlsafe(64)


def pkce_challenge(code_verifier: str) -> str:
    return hashlib.sha256(code_verifier.encode("ascii")).hexdigest()


def authorization_url(
    config: TikTokConfig,
    state: str,
    *,
    code_verifier: str = "",
) -> str:
    if not config.configured:
        raise TikTokAPIError("TikTok Client Key/Secret 尚未配置")
    params = {
        "client_key": config.client_key,
        "response_type": "code",
        "scope": config.scopes,
        "redirect_uri": config.redirect_uri,
        "state": state,
        "disable_auto_auth": "1",
    }
    if config.use_pkce:
        if not code_verifier:
            raise TikTokAPIError("TikTok 本地桌面授权缺少 PKCE 校验码")
        params["code_challenge"] = pkce_challenge(code_verifier)
        params["code_challenge_method"] = "S256"
    query = urlencode(params)
    return f"{AUTH_URL}?{query}"


def _json_response(response: requests.Response, action: str) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise TikTokAPIError(f"{action}返回了非 JSON 响应（HTTP {response.status_code}）") from exc
    if not isinstance(payload, dict):
        raise TikTokAPIError(f"{action}返回格式异常")
    error = payload.get("error")
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        if code and code != "ok":
            message = str(error.get("message") or code)
            raise _api_error(action, code, message)
    elif response.status_code >= 400 or payload.get("error_description"):
        code = str(payload.get("error") or response.status_code)
        message = str(payload.get("error_description") or payload.get("message") or "请求失败")
        raise _api_error(action, code, message)
    if response.status_code >= 400:
        raise TikTokAPIError(f"{action}失败：HTTP {response.status_code}")
    return payload


def exchange_code(
    config: TikTokConfig,
    code: str,
    *,
    code_verifier: str = "",
) -> dict[str, Any]:
    form = {
        "client_key": config.client_key,
        "client_secret": config.client_secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": config.redirect_uri,
    }
    if config.use_pkce:
        if not code_verifier:
            raise TikTokAPIError("TikTok 本地桌面授权缺少 PKCE 校验码")
        form["code_verifier"] = code_verifier
    response = requests.post(
        TOKEN_URL,
        data=form,
        timeout=HTTP_TIMEOUT,
    )
    payload = _json_response(response, "交换 TikTok 授权令牌")
    now = int(time.time())
    payload["expires_at"] = now + int(payload.get("expires_in") or 0)
    payload["refresh_expires_at"] = now + int(payload.get("refresh_expires_in") or 0)
    payload["connected_at"] = now
    save_tokens(payload)
    return payload


def _refresh_access_token(config: TikTokConfig, tokens: dict[str, Any]) -> dict[str, Any]:
    refresh_token = str(tokens.get("refresh_token") or "")
    if not refresh_token:
        raise TikTokAPIError("TikTok 登录已过期，请重新连接账号", code="tiktok_reconnect_required", action="reconnect_tiktok")
    response = requests.post(
        TOKEN_URL,
        data={
            "client_key": config.client_key,
            "client_secret": config.client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        timeout=HTTP_TIMEOUT,
    )
    payload = _json_response(response, "刷新 TikTok 令牌")
    now = int(time.time())
    merged = {**tokens, **payload}
    merged["expires_at"] = now + int(payload.get("expires_in") or 0)
    merged["refresh_expires_at"] = now + int(payload.get("refresh_expires_in") or 0)
    save_tokens(merged)
    return merged


def active_tokens(config: TikTokConfig) -> dict[str, Any]:
    tokens = load_tokens()
    if not tokens.get("access_token"):
        raise TikTokAPIError("TikTok 尚未连接，请重新连接 TikTok；已生成的视频保留。", code="tiktok_reconnect_required", action="reconnect_tiktok")
    if int(tokens.get("expires_at") or 0) <= int(time.time()) + 300:
        try:
            tokens = _refresh_access_token(config, tokens)
        except TikTokAPIError as exc:
            message = str(exc).lower()
            if (
                "invalid_grant" in message
                or "refresh token is invalid or expired" in message
                or not tokens.get("refresh_token")
            ):
                clear_tokens()
                raise TikTokAPIError("TikTok 授权已过期，请重新连接账号", code="tiktok_reconnect_required", action="reconnect_tiktok") from exc
            raise
    return tokens


def revoke(config: TikTokConfig, access_token: str) -> None:
    response = requests.post(
        REVOKE_URL,
        data={
            "client_key": config.client_key,
            "client_secret": config.client_secret,
            "token": access_token,
        },
        timeout=HTTP_TIMEOUT,
    )
    if response.status_code >= 400:
        _json_response(response, "撤销 TikTok 授权")


def user_info(access_token: str) -> dict[str, Any]:
    response = requests.get(
        USER_INFO_URL,
        params={"fields": "open_id,union_id,avatar_url,display_name"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=HTTP_TIMEOUT,
    )
    payload = _json_response(response, "读取 TikTok 账号")
    return payload.get("data", {}).get("user", {}) or {}


def creator_info(access_token: str) -> dict[str, Any]:
    response = requests.post(
        CREATOR_INFO_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json={},
        timeout=HTTP_TIMEOUT,
    )
    payload = _json_response(response, "查询 TikTok 创作者信息")
    return payload.get("data", {}) or {}


def utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def chunk_plan(video_size: int) -> tuple[int, int]:
    if video_size <= 0:
        raise TikTokAPIError("英文成片文件为空")
    # Small files are simpler as a single request. For medium and large files,
    # 10 MB chunks are materially more reliable on slow outbound connections.
    if video_size <= 20_000_000:
        return video_size, 1
    chunk_size = 10_000_000
    total_chunk_count = max(2, math.floor(video_size / chunk_size))
    if total_chunk_count > 1000:
        raise TikTokAPIError("视频文件过大，分片数量超过 TikTok 限制")
    return chunk_size, total_chunk_count


def _post_info(
    *,
    title: str,
    privacy_level: str,
    disable_comment: bool,
    disable_duet: bool,
    disable_stitch: bool,
    brand_content_toggle: bool,
    brand_organic_toggle: bool,
    is_aigc: bool,
) -> dict[str, Any]:
    if utf16_length(title) > 2200:
        raise TikTokAPIError("TikTok 英文文案超过 2200 个 UTF-16 字符")
    return {
        "title": title,
        "privacy_level": privacy_level,
        "disable_comment": disable_comment,
        "disable_duet": disable_duet,
        "disable_stitch": disable_stitch,
        "brand_content_toggle": brand_content_toggle,
        "brand_organic_toggle": brand_organic_toggle,
        "is_aigc": is_aigc,
    }


def _initialize_video_post(access_token: str, payload: dict[str, Any]) -> dict[str, Any]:
    response = requests.post(
        DIRECT_POST_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json=payload,
        timeout=HTTP_TIMEOUT,
    )
    result = _json_response(response, "初始化 TikTok 发布")
    return result.get("data", {}) or {}


def initialize_direct_post(
    access_token: str,
    *,
    video_size: int,
    title: str,
    privacy_level: str,
    disable_comment: bool,
    disable_duet: bool,
    disable_stitch: bool,
    brand_content_toggle: bool,
    brand_organic_toggle: bool,
    is_aigc: bool,
) -> dict[str, Any]:
    chunk_size, total_chunk_count = chunk_plan(video_size)
    payload = {
        "post_info": _post_info(
            title=title,
            privacy_level=privacy_level,
            disable_comment=disable_comment,
            disable_duet=disable_duet,
            disable_stitch=disable_stitch,
            brand_content_toggle=brand_content_toggle,
            brand_organic_toggle=brand_organic_toggle,
            is_aigc=is_aigc,
        ),
        "source_info": {
            "source": "FILE_UPLOAD",
            "video_size": video_size,
            "chunk_size": chunk_size,
            "total_chunk_count": total_chunk_count,
        },
    }
    data = _initialize_video_post(access_token, payload)
    if not data.get("publish_id") or not data.get("upload_url"):
        raise TikTokAPIError("TikTok 没有返回 publish_id 或 upload_url")
    data["chunk_size"] = chunk_size
    data["total_chunk_count"] = total_chunk_count
    return data


def initialize_direct_post_from_url(
    access_token: str,
    *,
    video_url: str,
    title: str,
    privacy_level: str,
    disable_comment: bool,
    disable_duet: bool,
    disable_stitch: bool,
    brand_content_toggle: bool,
    brand_organic_toggle: bool,
    is_aigc: bool,
) -> dict[str, Any]:
    if not video_url.lower().startswith("https://"):
        raise TikTokAPIError("TikTok 拉取视频地址必须使用 HTTPS")
    payload = {
        "post_info": _post_info(
            title=title,
            privacy_level=privacy_level,
            disable_comment=disable_comment,
            disable_duet=disable_duet,
            disable_stitch=disable_stitch,
            brand_content_toggle=brand_content_toggle,
            brand_organic_toggle=brand_organic_toggle,
            is_aigc=is_aigc,
        ),
        "source_info": {
            "source": "PULL_FROM_URL",
            "video_url": video_url,
        },
    }
    data = _initialize_video_post(access_token, payload)
    if not data.get("publish_id"):
        raise TikTokAPIError("TikTok 没有返回 publish_id")
    return data


def upload_video(
    upload_url: str,
    path: Path,
    *,
    chunk_size: int,
    total_chunk_count: int,
    progress: Callable[[int, int], None] | None = None,
) -> None:
    total_size = path.stat().st_size
    mime_type = mimetypes.guess_type(path.name)[0] or "video/mp4"
    if mime_type not in {"video/mp4", "video/quicktime", "video/webm"}:
        mime_type = "video/mp4"
    with path.open("rb") as stream:
        start = 0
        for index in range(total_chunk_count):
            remaining = total_size - start
            if index == total_chunk_count - 1:
                size = remaining
            else:
                size = min(chunk_size, remaining)
            block = stream.read(size)
            if len(block) != size:
                raise TikTokAPIError("读取英文成片分片失败")
            end = start + size - 1
            expected = 201 if index == total_chunk_count - 1 else 206
            response = None
            last_error: Exception | None = None
            for attempt in range(1, 4):
                try:
                    response = requests.put(
                        upload_url,
                        headers={
                            "Content-Type": mime_type,
                            "Content-Length": str(size),
                            "Content-Range": f"bytes {start}-{end}/{total_size}",
                        },
                        data=block,
                        timeout=(30, 600),
                    )
                    if response.status_code == expected:
                        break
                    if response.status_code < 500:
                        raise TikTokAPIError(
                            f"上传视频分片 {index + 1}/{total_chunk_count} 失败：HTTP {response.status_code}"
                        )
                    last_error = TikTokAPIError(
                        f"TikTok 上传服务返回 HTTP {response.status_code}"
                    )
                except requests.RequestException as exc:
                    last_error = exc
                if attempt < 3:
                    time.sleep(2**attempt)
            if response is None or response.status_code != expected:
                reason = str(last_error or "未知网络错误")
                raise TikTokAPIError(
                    f"上传视频分片 {index + 1}/{total_chunk_count} 网络失败，已重试 3 次：{reason}"
                )
            start = end + 1
            if progress:
                progress(start, total_size)


def fetch_publish_status(access_token: str, publish_id: str) -> dict[str, Any]:
    response = requests.post(
        STATUS_URL,
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        },
        json={"publish_id": publish_id},
        timeout=HTTP_TIMEOUT,
    )
    payload = _json_response(response, "查询 TikTok 发布状态")
    return payload.get("data", {}) or {}
