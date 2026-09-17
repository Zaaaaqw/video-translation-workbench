(() => {
  "use strict";

  const state = { jobs: [], filter: "all", pollTimer: 0, delay: 2000 };
  const $ = (selector, root = document) => root.querySelector(selector);
  const list = $("#taskList");
  const message = $("#composerMessage");
  const start = $("#startWorkflow");
  const drawer = $("#jobDrawer");

  const labels = {
    smart: "智能处理",
    original: "保留原声",
    trending: "热点音乐",
    queued: "排队中",
    running: "处理中",
    ready: "待发布",
    failed: "需重试",
    cancelled: "已取消",
    interrupted: "已中断",
    completed: "已完成"
  };

  async function api(path, options = {}) {
    const response = await fetch(path, {
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options
    });
    let body = {};
    try { body = await response.json(); } catch (_) { /* response may be empty */ }
    if (!response.ok) {
      const detail = body.detail;
      throw new Error(typeof detail === "string" ? detail : detail?.message || `请求失败：${response.status}`);
    }
    return body;
  }

  function selectedMode() {
    return $("input[name='workflowMode']:checked")?.value || "smart";
  }

  function rememberMode() {
    localStorage.setItem("video-workflow-mode", selectedMode());
  }

  function restoreMode() {
    const saved = localStorage.getItem("video-workflow-mode");
    const radio = saved && $(`input[name='workflowMode'][value='${saved}']`);
    if (radio) radio.checked = true;
  }

  function groupFor(job) {
    if (["queued", "running", "interrupted"].includes(job.status)) return "processing";
    if (job.published_manually && ["ready", "completed"].includes(job.status)) return "completed";
    if (job.status === "ready") return "ready";
    if (job.status === "completed") return "completed";
    return "all";
  }

  function updateCounts() {
    $("#countAll").textContent = state.jobs.length;
    $("#countProcessing").textContent = state.jobs.filter(j => groupFor(j) === "processing").length;
    $("#countReady").textContent = state.jobs.filter(j => groupFor(j) === "ready").length;
    $("#countCompleted").textContent = state.jobs.filter(j => groupFor(j) === "completed").length;
  }

  function taskTitle(job) {
    const result = job.result || {};
    if (result.caption) return result.caption.split(/\r?\n/)[0].slice(0, 80);
    return job.share_text.replace(/https?:\/\/\S+/g, "抖音视频").trim().slice(0, 80) || "抖音视频";
  }

  function makeButton(text, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = text;
    button.addEventListener("click", event => { event.stopPropagation(); action(); });
    return button;
  }

  function render() {
    updateCounts();
    const visible = state.jobs.filter(job => state.filter === "all" || groupFor(job) === state.filter);
    list.replaceChildren();
    if (!visible.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.innerHTML = "<span>◇</span><strong>这里暂时没有任务</strong><p>开始一个新任务，处理进度会自动更新。</p>";
      list.append(empty);
      return;
    }

    visible.forEach(job => {
      const row = $("#taskTemplate").content.firstElementChild.cloneNode(true);
      $(".task-title", row).textContent = taskTitle(job);
      const time = job.created_at ? new Date(job.created_at).toLocaleString("zh-CN", { hour12: false }) : "";
      $(".task-meta", row).textContent = `${labels[job.mode] || job.mode} · ${time}`;
      $(".task-progress i", row).style.width = `${Math.max(0, Math.min(100, Number(job.progress || 0)))}%`;
      $(".task-progress small", row).textContent = job.message || labels[job.stage] || "等待处理";
      const status = $(".task-status", row);
      const pendingPublish = ["QUEUED", "PROCESSING_UPLOAD", "PROCESSING_DOWNLOAD", "SEND_TO_USER_INBOX"].includes(job.publish_status);
      const manualCompleted = job.published_manually && ["ready", "completed"].includes(job.status);
      status.textContent = job.published_via_api ? "已发布 · TikTok API"
        : manualCompleted ? "已发布 · 手动标记"
        : pendingPublish ? "TikTok 发布处理中"
        : job.publish_status === "FAILED" ? "TikTok 发布失败 · 可重试"
        : labels[job.status] || job.status;
      status.classList.add(job.published_via_api || manualCompleted ? "completed" : job.publish_status === "FAILED" ? "failed" : job.status);
      if (job.publish_fail_reason) status.title = job.publish_fail_reason;
      const actions = $(".task-actions", row);
      if (["failed", "cancelled", "interrupted"].includes(job.status)) {
        actions.append(makeButton("重新处理", () => retry(job.job_id)));
      }
      if (["queued", "running"].includes(job.status)) {
        actions.append(makeButton("取消", () => cancel(job.job_id)));
      }
      addVideoActions(job, actions);
      $(".task-main", row).addEventListener("click", () => openJob(job));
      list.append(row);
    });
  }

  function addVideoActions(job, actions) {
    if (["queued", "running"].includes(job.status)) return;
    if ((job.video_id || job.result?.video_id) && !job.published_via_api && (["ready", "completed"].includes(job.status) || job.published_manually)) {
      const mark = makeButton(job.published_manually ? "取消已发布标记" : "标记已发布", () => markPublished(job, mark));
      mark.className = "mark-published";
      mark.setAttribute("aria-pressed", String(Boolean(job.published_manually)));
      mark.title = "仅记录本地状态，不修改 TikTok 发布结果";
      actions.append(mark);
    }
    const remove = makeButton("删除视频", () => deleteVideo(job, remove));
    remove.className = "delete-video";
    actions.append(remove);
  }

  async function markPublished(job, button) {
    button.disabled = true;
    try {
      const response = await api(`/api/workflows/${encodeURIComponent(job.job_id)}/status`, {
        method: "PUT", body: JSON.stringify({status:job.published_manually ? "auto" : "published"})
      });
      replaceJob(response.job);
      if (drawer.open) openJob(response.job);
      message.textContent = response.job.published_manually ? "已标记为已发布（本地记录）" : "已取消已发布标记";
    } catch(error) { message.textContent = error.message; message.className = "error"; }
    finally { button.disabled = false; }
  }

  async function deleteVideo(job, button) {
    if (!window.confirm(`确定删除“${taskTitle(job)}”吗？原视频、英文成片、字幕、翻译和相关任务记录将从本地删除；TikTok 上已发布的视频保持不变。此操作不可撤销。`)) return;
    button.disabled = true;
    try {
      const response = await api(`/api/workflows/${encodeURIComponent(job.job_id)}/video`, {method:"DELETE"});
      const removed = new Set(response.deleted_job_ids || [job.job_id]);
      state.jobs = state.jobs.filter(value => !removed.has(value.job_id));
      drawer.close();
      render();
      message.textContent = response.message || "本地视频已删除";
    } catch(error) { message.textContent = error.message; message.className = "error"; }
    finally { button.disabled = false; }
  }

  function detailBlock(label, content) {
    const block = document.createElement("section");
    block.className = "detail-card";
    const heading = document.createElement("label");
    heading.textContent = label;
    const value = document.createElement("p");
    value.textContent = content || "—";
    block.append(heading, value);
    return block;
  }

  function checkboxControl(labelText, checked = false) {
    const label = document.createElement("label");
    label.className = "publish-check";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.checked = checked;
    const text = document.createElement("span");
    text.textContent = labelText;
    label.append(input, text);
    return { label, input };
  }

  function privacyLabel(value) {
    return {
      PUBLIC_TO_EVERYONE: "所有人可见",
      MUTUAL_FOLLOW_FRIENDS: "互相关注好友",
      FOLLOWER_OF_CREATOR: "关注者可见",
      SELF_ONLY: "仅自己可见"
    }[value] || value;
  }

  function publishControls(job, packageValue, creatorState = {}) {
    const panel = document.createElement("section");
    panel.className = "publish-panel";
    const heading = document.createElement("label");
    heading.textContent = "发布到 TikTok";
    const preview = document.createElement("video");
    preview.controls = true;
    preview.preload = "metadata";
    preview.src = packageValue.media_url;
    const caption = document.createElement("textarea");
    caption.rows = 5;
    caption.value = packageValue.caption || "";
    caption.setAttribute("aria-label", "TikTok 英文发布文案");

    const music = packageValue.music_recommendations?.[0] || {};
    const musicNote = document.createElement("p");
    musicNote.className = "publish-music";
    musicNote.textContent = music.title
      ? `热点音乐建议：${music.title}${music.artist ? ` — ${music.artist}` : ""}（请使用 Studio 路径添加）`
      : "API 直发将保留当前视频声音";

    const settings = document.createElement("details");
    settings.className = "direct-settings";
    const summary = document.createElement("summary");
    summary.textContent = "API 直发设置";
    const creator = creatorState.creator || null;
    const privacy = document.createElement("select");
    privacy.setAttribute("aria-label", "TikTok 隐私范围");
    const privacyOptions = creator?.privacy_level_options || [];
    privacyOptions.forEach(value => {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = privacyLabel(value);
      privacy.append(option);
    });
    if (privacyOptions.includes("PUBLIC_TO_EVERYONE")) privacy.value = "PUBLIC_TO_EVERYONE";
    const comment = checkboxControl("允许评论", creator ? !creator.comment_disabled : false);
    comment.input.disabled = Boolean(creator?.comment_disabled);
    const confirm = checkboxControl("我确认拥有内容发布权，并同意立即发布及音乐使用声明");
    const connection = document.createElement("p");
    connection.className = "publish-connection";
    if (creator) {
      connection.textContent = `已连接：${creator.creator_nickname || creator.display_name || "TikTok 账号"}`;
    } else {
      connection.textContent = creatorState.error || "TikTok API 授权待连接";
      const reconnect = document.createElement("a");
      reconnect.href = "/api/tiktok/oauth/start";
      reconnect.textContent = "连接 TikTok";
      connection.append(" · ", reconnect);
    }
    settings.append(summary, connection, privacy, comment.label, confirm.label);

    const actions = document.createElement("div");
    actions.className = "publish-actions";
    const direct = makeButton(
      "API 直发",
      () => directPublish(job, packageValue, caption.value, privacy, comment.input, confirm.input, direct)
    );
    direct.className = "publish-primary";
    direct.disabled = !creator || !privacyOptions.length;
    const studio = makeButton(
      window.matchMedia("(max-width: 760px)").matches ? "手机 TikTok 发布" : "Studio 添加音乐",
      () => handoff(job, packageValue, caption.value, studio)
    );
    const download = document.createElement("a");
    download.href = packageValue.media_url;
    download.download = packageValue.download_filename;
    download.textContent = "下载视频";
    const copy = makeButton("复制文案", async () => {
      await navigator.clipboard.writeText(caption.value);
      copy.textContent = "已复制";
    });
    actions.append(direct, studio, download, copy);
    const result = document.createElement("p");
    result.className = "publish-result";
    panel.append(heading, preview, caption, musicNote, settings, actions, result);
    return panel;
  }

  async function waitForDirectPublish(job, result) {
    for (let attempt = 0; attempt < 90; attempt += 1) {
      await new Promise(resolve => window.setTimeout(resolve, 2000));
      const response = await api(`/api/workflows/${encodeURIComponent(job.job_id)}/publish-status`);
      const publishJob = response.job || {};
      const status = String(publishJob.status || "").toUpperCase();
      if (status === "FAILED") throw new Error(publishJob.fail_reason || "TikTok 发布失败");
      if (["PUBLISH_COMPLETE", "SUCCESS"].includes(status)) {
        result.textContent = "TikTok 已发布完成。";
        await loadJobs();
        return;
      }
      const uploaded = Number(publishJob.uploaded_bytes || 0);
      const total = Number(publishJob.total_bytes || 0);
      const percent = total ? Math.min(100, Math.round(uploaded * 100 / total)) : 0;
      result.textContent = status === "QUEUED"
        ? "API 直发已排队，可关闭页面。"
        : `TikTok 正在处理${percent ? ` · 上传 ${percent}%` : ""}……`;
    }
    result.textContent = "视频已提交 TikTok，平台仍在处理，可稍后回来查看。";
  }

  async function directPublish(job, packageValue, caption, privacy, comment, confirm, button) {
    const result = $(".publish-result", button.closest(".publish-panel"));
    if (!confirm.checked) {
      result.textContent = "请先勾选一次发布确认。";
      confirm.focus();
      return;
    }
    button.disabled = true;
    result.textContent = "正在创建 API 直发任务……";
    try {
      const response = await api(`/api/workflows/${encodeURIComponent(job.job_id)}/publish`, {
        method: "POST",
        body: JSON.stringify({
          title: caption,
          privacy_level: privacy.value,
          allow_comment: comment.checked,
          allow_duet: false,
          allow_stitch: false,
          brand_content_toggle: false,
          brand_organic_toggle: false,
          commercial_disclosure: false,
          is_aigc: packageValue.media_kind === "dubbed",
          bgm_mode: "none",
          ownership_confirmed: confirm.checked,
          publish_consent: confirm.checked,
          music_usage_confirmed: confirm.checked,
          branded_content_policy_confirmed: false
        })
      });
      result.textContent = response.message || "API 直发已进入后台队列。";
      await waitForDirectPublish(job, result);
    } catch (error) {
      result.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  async function shareOnMobile(packageValue, caption, result) {
    const response = await fetch(packageValue.media_url, { credentials: "same-origin" });
    if (!response.ok) throw new Error(`视频下载失败：${response.status}`);
    const blob = await response.blob();
    const file = new File([blob], packageValue.download_filename, { type: blob.type || "video/mp4" });
    const shareData = { files: [file], text: caption, title: "发布到 TikTok" };
    if (navigator.share && navigator.canShare?.(shareData)) {
      await navigator.share(shareData);
      result.textContent = "已打开手机分享菜单，请选择 TikTok。";
      return;
    }
    const link = document.createElement("a");
    link.href = packageValue.media_url;
    link.download = packageValue.download_filename;
    document.body.append(link);
    link.click();
    link.remove();
    await navigator.clipboard.writeText(caption);
    result.textContent = "视频已下载、文案已复制。现在打开 TikTok 上传即可。";
  }

  async function handoff(job, packageValue, caption, button) {
    const panel = button.closest(".publish-panel");
    const result = $(".publish-result", panel);
    button.disabled = true;
    result.textContent = "正在准备发布……";
    try {
      const mobile = window.matchMedia("(max-width: 760px)").matches || navigator.maxTouchPoints > 1;
      if (mobile) {
        await shareOnMobile(packageValue, caption, result);
      } else {
        const music = packageValue.music_recommendations?.[0] || {};
        const response = await api(`/api/workflows/${encodeURIComponent(job.job_id)}/studio`, {
          method: "POST",
          body: JSON.stringify({
            caption,
            visibility: "everyone",
            music_query: music.tiktok_search_query || "",
            music_title: music.title || "",
            music_artist: music.artist || ""
          })
        });
        result.textContent = response.message || "TikTok Studio 已打开，请确认后发布。";
      }
    } catch (error) {
      result.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  async function loadPublishControls(job, body) {
    const loading = detailBlock("发布准备", "正在读取视频……");
    body.append(loading);
    try {
      const [packageResponse, creatorResult] = await Promise.all([
        api(`/api/workflows/${encodeURIComponent(job.job_id)}/publish-package`),
        api("/api/tiktok/creator-info", { method: "POST" })
          .then(value => ({ creator: value.creator }))
          .catch(error => ({ error: error.message }))
      ]);
      loading.replaceWith(publishControls(job, packageResponse.package, creatorResult));
    } catch (error) {
      loading.replaceWith(detailBlock("发布准备失败", error.message));
    }
  }

  function openJob(job) {
    const result = job.result || {};
    $("#drawerTitle").textContent = taskTitle(job);
    const body = $("#drawerBody");
    body.replaceChildren(
      detailBlock("当前状态", `${labels[job.status] || job.status} · ${job.message || ""}`),
      detailBlock("英文发布文案", result.caption),
      detailBlock("处理方式", result.effective_mode === "dubbed" ? "英文配音 + 英文字幕" : labels[job.mode] || job.mode)
    );
    const videoActions = document.createElement("div");
    videoActions.className = "task-actions";
    addVideoActions(job, videoActions);
    body.append(videoActions);
    if (job.error) body.append(detailBlock("错误信息", job.error));
    if (result.music_recommendations?.length) {
      body.append(detailBlock("热点音乐建议", result.music_recommendations.map(song => `${song.title || ""} — ${song.artist || ""}`).join("\n")));
    }
    if (!drawer.open) drawer.showModal();
    if (["ready", "completed"].includes(job.status)) loadPublishControls(job, body);
  }

  async function createWorkflow() {
    const input = $("#shareText");
    const shareText = input.value.trim();
    if (!shareText) {
      message.className = "error";
      message.textContent = "请先粘贴抖音链接或分享文案。";
      input.focus();
      return;
    }
    start.disabled = true;
    message.className = "";
    message.textContent = "正在创建后台任务……";
    rememberMode();
    try {
      const response = await api("/api/workflows", {
        method: "POST",
        body: JSON.stringify({ share_text: shareText, mode: selectedMode() })
      });
      input.value = "";
      state.jobs.unshift(response.job);
      state.filter = "all";
      activateTab("all");
      render();
      schedulePoll(true);
      message.textContent = "任务已开始，可以关闭页面，稍后再回来查看。";
    } catch (error) {
      message.className = "error";
      message.textContent = error.message;
    } finally {
      start.disabled = false;
    }
  }

  async function retry(jobId) {
    try {
      const response = await api(`/api/workflows/${encodeURIComponent(jobId)}/retry`, { method: "POST" });
      replaceJob(response.job);
      schedulePoll(true);
    } catch (error) { message.textContent = error.message; message.className = "error"; }
  }

  async function cancel(jobId) {
    try {
      const response = await api(`/api/workflows/${encodeURIComponent(jobId)}/cancel`, { method: "POST" });
      replaceJob(response.job);
    } catch (error) { message.textContent = error.message; message.className = "error"; }
  }

  function replaceJob(job) {
    const index = state.jobs.findIndex(value => value.job_id === job.job_id);
    if (index >= 0) state.jobs[index] = job; else state.jobs.unshift(job);
    render();
  }

  async function loadJobs() {
    const response = await api("/api/workflows");
    state.jobs = response.jobs || [];
    render();
  }

  function hasActiveJobs() {
    return state.jobs.some(job => ["queued", "running"].includes(job.status)
      || ["QUEUED", "PROCESSING_UPLOAD", "PROCESSING_DOWNLOAD", "SEND_TO_USER_INBOX"].includes(job.publish_status));
  }

  function schedulePoll(immediate = false) {
    clearTimeout(state.pollTimer);
    if (!hasActiveJobs()) { state.delay = 2000; return; }
    state.pollTimer = window.setTimeout(async () => {
      try {
        await loadJobs();
        state.delay = 2000;
      } catch (_) {
        state.delay = Math.min(8000, state.delay * 2);
      }
      schedulePoll();
    }, immediate ? 50 : state.delay);
  }

  function activateTab(filter) {
    document.querySelectorAll(".tab").forEach(tab => tab.classList.toggle("active", tab.dataset.filter === filter));
  }

  document.querySelectorAll("input[name='workflowMode']").forEach(input => input.addEventListener("change", rememberMode));
  document.querySelectorAll(".tab").forEach(tab => tab.addEventListener("click", () => {
    state.filter = tab.dataset.filter;
    activateTab(state.filter);
    render();
  }));
  start.addEventListener("click", createWorkflow);
  $("#shareText").addEventListener("keydown", event => {
    if ((event.ctrlKey || event.metaKey) && event.key === "Enter") createWorkflow();
  });
  $("#refreshJobs").addEventListener("click", () => loadJobs().then(() => schedulePoll(true)).catch(error => { message.textContent = error.message; }));
  $("#closeDrawer").addEventListener("click", () => drawer.close());
  drawer.addEventListener("click", event => { if (event.target === drawer) drawer.close(); });
  window.addEventListener("pagehide", () => clearTimeout(state.pollTimer));

  restoreMode();
  loadJobs().then(schedulePoll).catch(error => {
    message.className = "error";
    message.textContent = error.message;
  });
})();
