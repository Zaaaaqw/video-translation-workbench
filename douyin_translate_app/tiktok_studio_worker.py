from __future__ import annotations

import argparse
import json
import socket
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import websocket


STUDIO_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload"


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _save(path: Path, job: dict[str, Any], status: str, message: str, **extra: Any) -> None:
    job.update(extra)
    job["status"] = status
    job["message"] = message
    job["updated_at"] = int(time.time())
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class CDP:
    def __init__(self, websocket_url: str):
        self.url = websocket_url
        self.ws = websocket.create_connection(websocket_url, timeout=10, suppress_origin=True)
        self.sequence = 0

    def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20) -> dict[str, Any]:
        self.sequence += 1
        command_id = self.sequence
        self.ws.send(json.dumps({"id": command_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.ws.settimeout(max(0.2, deadline - time.monotonic()))
            message = json.loads(self.ws.recv())
            if message.get("id") == command_id:
                if message.get("error"):
                    raise RuntimeError(f"CDP {method} 失败：{message['error']}")
                return message.get("result") or {}
        raise RuntimeError(f"CDP {method} 超时")

    def evaluate(self, expression: str) -> Any:
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        return (result.get("result") or {}).get("value")

    def close(self) -> None:
        self.ws.close()


def _targets(port: int) -> list[dict[str, Any]]:
    return json.loads(urlopen(f"http://127.0.0.1:{port}/json", timeout=3).read().decode("utf-8"))


def _wait_for_page(port: int, timeout: int = 30) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            pages = [target for target in _targets(port) if target.get("type") == "page"]
            if pages:
                return pages[0]
        except Exception:
            pass
        time.sleep(0.3)
    raise RuntimeError("Edge DevTools 启动超时")


def _best_tiktok_page(port: int, fallback: dict[str, Any]) -> dict[str, Any]:
    pages = [target for target in _targets(port) if target.get("type") == "page"]
    if not pages:
        return fallback
    return max(
        pages,
        key=lambda item: (
            2 if "/tiktokstudio/upload" in str(item.get("url")) else 0,
            1 if "tiktok.com" in str(item.get("url")) else 0,
        ),
    )


def _file_input_node(cdp: CDP) -> int:
    document = cdp.call("DOM.getDocument", {"depth": -1, "pierce": True})
    root_id = int((document.get("root") or {}).get("nodeId") or 0)
    if not root_id:
        return 0
    result = cdp.call("DOM.querySelector", {"nodeId": root_id, "selector": "input[type=file]"})
    return int(result.get("nodeId") or 0)


CAPTION_SCRIPT = r"""(() => {
  const caption = __CAPTION__;
  const visible = el => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 80 && r.height > 20 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const textOf = el => [
    el.getAttribute('placeholder'), el.getAttribute('aria-label'),
    el.getAttribute('data-e2e'), el.getAttribute('data-testid'), el.className
  ].filter(Boolean).join(' ').toLowerCase();
  const candidates = [...document.querySelectorAll('textarea,[contenteditable="true"],[role="textbox"]')]
    .filter(visible)
    .map(el => {
      const hint = textOf(el);
      let score = 0;
      if (/caption|description|描述|标题|文案/.test(hint)) score += 20;
      if (el.tagName === 'TEXTAREA') score += 4;
      if (el.isContentEditable) score += 5;
      if (/search|搜索/.test(hint)) score -= 50;
      return {el, score};
    }).sort((a,b) => b.score-a.score);
  if (!candidates.length) return {ok:false, reason:'caption-field-not-found'};
  const el = candidates[0].el;
  el.focus();
  if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') {
    const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value')?.set;
    if (setter) setter.call(el, caption); else el.value = caption;
  } else {
    el.textContent = '';
    document.execCommand('insertText', false, caption);
    if (!el.textContent) el.textContent = caption;
  }
  el.dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText', data:caption}));
  el.dispatchEvent(new Event('change', {bubbles:true}));
  return {ok:true, tag:el.tagName, hint:textOf(el), score:candidates[0].score};
})()"""


MUSIC_SEARCH_SCRIPT = r"""(async () => {
  const query = __MUSIC_QUERY__;
  const title = __MUSIC_TITLE__.toLowerCase();
  const artist = __MUSIC_ARTIST__.toLowerCase();
  const visible = el => { const r=el.getBoundingClientRect(); const s=getComputedStyle(el); return r.width>20&&r.height>15&&s.visibility!=='hidden'&&s.display!=='none'; };
  const text = el => (el.innerText || el.textContent || '').trim().replace(/\s+/g,' ');
  const hint = el => [el.placeholder,el.getAttribute('aria-label'),el.getAttribute('data-e2e'),el.getAttribute('data-testid')].filter(Boolean).join(' ').toLowerCase();
  let search = [...document.querySelectorAll('input,textarea,[role="searchbox"],[contenteditable="true"]')]
    .filter(visible).find(el => /search.*(sound|music)|搜索.*(音乐|歌曲)|sound.*search|music.*search/.test(hint(el)));
  if (!search) {
    const triggers = [...document.querySelectorAll('button,[role="button"],a,div')].filter(visible);
    const trigger = triggers.find(el => /^(add sound|add music|sounds?|music|添加音乐|添加歌曲|音乐)$/.test(text(el).toLowerCase()));
    if (trigger) { trigger.click(); await new Promise(r=>setTimeout(r,900)); }
    search = [...document.querySelectorAll('input,textarea,[role="searchbox"],[contenteditable="true"]')]
      .filter(visible).find(el => /search|搜索/.test(hint(el)));
  }
  if (!search) return {ok:false, reason:'music-search-not-ready'};
  search.focus();
  if ('value' in search) {
    const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(search), 'value')?.set;
    if (setter) setter.call(search, query); else search.value=query;
  } else search.textContent=query;
  search.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:query}));
  search.dispatchEvent(new Event('change',{bubbles:true}));
  await new Promise(r=>setTimeout(r,1600));
  const options = [...document.querySelectorAll('[role="option"],button,[data-e2e*="sound"],[data-testid*="sound"],li')].filter(visible);
  const exact = options.find(el => { const t=text(el).toLowerCase(); return title && t.includes(title) && (!artist || t.includes(artist)); });
  const titleOnly = options.find(el => title && text(el).toLowerCase().includes(title));
  const selected = exact || titleOnly;
  if (selected) { selected.click(); await new Promise(r=>setTimeout(r,700)); return {ok:true,searched:true,selected:true,label:text(selected)}; }
  return {ok:true,searched:true,selected:false,query};
})()"""


VISIBILITY_SCRIPT = r"""(async () => {
  const wanted = __WANTED__;
  const visible = el => { const r=el.getBoundingClientRect(); return r.width>20&&r.height>15&&getComputedStyle(el).visibility!=='hidden'; };
  const elements = () => [...document.querySelectorAll('button,[role="button"],[role="combobox"],[role="option"],label,div,span')].filter(visible);
  const normalized = el => (el.innerText || el.textContent || '').trim().replace(/\s+/g,' ');
  const wantedTexts = wanted === 'everyone' ? ['Everyone','所有人','公开'] : ['Only you','仅自己','私密'];
  let direct = elements().find(el => wantedTexts.includes(normalized(el)));
  if (direct) { direct.click(); await new Promise(r=>setTimeout(r,600)); return {ok:true, selected:normalized(direct)}; }
  const labels = ['Who can view this video','Who can watch this video','谁可以观看','可见范围','隐私设置'];
  const label = elements().find(el => labels.some(v => normalized(el).includes(v)));
  if (label) {
    const box = label.closest('div');
    const trigger = box?.querySelector('[role="combobox"],button,[role="button"]');
    if (trigger) { trigger.click(); await new Promise(r=>setTimeout(r,700)); }
  }
  direct = elements().find(el => wantedTexts.includes(normalized(el)));
  if (direct) { direct.click(); return {ok:true, selected:normalized(direct)}; }
  return {ok:false, reason:'visibility-control-not-found'};
})()"""


def run(job_path: Path, profile: Path, edge: Path) -> None:
    job = _load(job_path)
    video_path = Path(job["video_path"]).resolve()
    caption = str(job.get("caption") or "")
    visibility = str(job.get("visibility") or "everyone")
    music_query = str(job.get("music_query") or "").strip()
    music_title = str(job.get("music_title") or "").strip()
    music_artist = str(job.get("music_artist") or "").strip()
    port = _free_port()
    profile.mkdir(parents=True, exist_ok=True)
    command = [
        str(edge),
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile}",
        STUDIO_UPLOAD_URL,
    ]
    _save(job_path, job, "STARTING_BROWSER", "正在打开 TikTok Studio…")
    process = subprocess.Popen(command, cwd=str(profile.parent))
    cdp: CDP | None = None
    try:
        page = _wait_for_page(port)
        cdp = CDP(str(page["webSocketDebuggerUrl"]))
        cdp.call("Page.enable")
        cdp.call("DOM.enable")
        current_url = ""
        upload_deadline = time.monotonic() + 900
        _save(
            job_path,
            job,
            "WAITING_FOR_LOGIN_OR_UPLOAD_PAGE",
            "如页面要求，请在可见 Edge 中正常登录；程序正在等待上传页面。",
        )
        node_id = 0
        while time.monotonic() < upload_deadline and process.poll() is None:
            page = _best_tiktok_page(port, page)
            page_ws_url = str(page.get("webSocketDebuggerUrl") or "")
            if page_ws_url and page_ws_url != cdp.url:
                cdp.close()
                cdp = CDP(page_ws_url)
                cdp.call("Page.enable")
                cdp.call("DOM.enable")
            current_url = str(cdp.evaluate("location.href") or "")
            node_id = _file_input_node(cdp)
            if node_id:
                break
            time.sleep(1)
        if not node_id:
            raise RuntimeError("等待 TikTok Studio 上传页面超时")

        cdp.call("DOM.setFileInputFiles", {"nodeId": node_id, "files": [str(video_path)]})
        _save(job_path, job, "VIDEO_SELECTED", "英文成片已选中，正在等待上传表单…", page_url=current_url)

        caption_result: Any = None
        deadline = time.monotonic() + 180
        caption_expression = CAPTION_SCRIPT.replace("__CAPTION__", json.dumps(caption, ensure_ascii=False))
        while time.monotonic() < deadline and process.poll() is None:
            caption_result = cdp.evaluate(caption_expression)
            if isinstance(caption_result, dict) and caption_result.get("ok"):
                break
            time.sleep(1)

        visibility_expression = VISIBILITY_SCRIPT.replace("__WANTED__", json.dumps(visibility))
        visibility_result = cdp.evaluate(visibility_expression)
        caption_ok = bool(isinstance(caption_result, dict) and caption_result.get("ok"))
        visibility_ok = bool(isinstance(visibility_result, dict) and visibility_result.get("ok"))
        music_result: Any = {"ok": False, "reason": "not-requested"}
        if music_query:
            music_expression = (
                MUSIC_SEARCH_SCRIPT
                .replace("__MUSIC_QUERY__", json.dumps(music_query, ensure_ascii=False))
                .replace("__MUSIC_TITLE__", json.dumps(music_title, ensure_ascii=False))
                .replace("__MUSIC_ARTIST__", json.dumps(music_artist, ensure_ascii=False))
            )
            music_deadline = time.monotonic() + 60
            while time.monotonic() < music_deadline and process.poll() is None:
                music_result = cdp.evaluate(music_expression)
                if isinstance(music_result, dict) and music_result.get("ok"):
                    break
                time.sleep(1.5)
        music_selected = bool(isinstance(music_result, dict) and music_result.get("selected"))
        music_searched = bool(isinstance(music_result, dict) and music_result.get("searched"))
        if caption_ok and visibility_ok and music_selected:
            message = f"视频、文案、公开范围及音乐“{music_title}”已预填；请试听核对后点击 Post。"
        elif caption_ok and visibility_ok and music_searched:
            message = f"视频、文案和公开范围已预填，音乐搜索已输入“{music_query}”；请选择准确版本、试听后点击 Post。"
        elif caption_ok and visibility_ok:
            suffix = f" 请在 Add sound 中搜索：{music_query}。" if music_query else ""
            message = "视频、文案和公开范围已预填；请在 Edge 中核对预览并点击 Post。" + suffix
        elif caption_ok:
            message = "视频和文案已预填；请手动选择公开范围，核对预览后点击 Post。"
        else:
            message = "视频已选中；页面结构未匹配文案框，请手动粘贴文案、选择公开范围并点击 Post。"
        _save(
            job_path,
            job,
            "AWAITING_USER_CONFIRMATION",
            message,
            caption_filled=caption_ok,
            visibility_selected=visibility_ok,
            visibility_result=visibility_result,
            music_query=music_query,
            music_searched=music_searched,
            music_selected=music_selected,
            music_result=music_result,
        )

        while process.poll() is None:
            time.sleep(2)
    except Exception as exc:
        _save(job_path, job, "FAILED", str(exc))
        raise
    finally:
        if cdp is not None:
            try:
                cdp.close()
            except Exception:
                pass


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--job", type=Path, required=True)
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--edge", type=Path, required=True)
    args = parser.parse_args()
    run(args.job.resolve(), args.profile.resolve(), args.edge.resolve())


if __name__ == "__main__":
    main()
