"use strict";

const API = "/internal/v1/agent-runtime";
const MAX_ATTACHMENTS = 5;
const MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024;

const state = {
  identity: { user: "dev-user", tenant: "dev-tenant", workspace: "dev-workspace" },
  modelConfigId: "",
  sessions: [],
  sessionId: null,
  session: null,
  attachments: [],
  busy: false,
};

const $ = (id) => document.getElementById(id);

function identityHeaders(extra) {
  return Object.assign(
    {
      "X-User-Id": state.identity.user,
      "X-Tenant-Id": state.identity.tenant,
      "X-Workspace-Id": state.identity.workspace,
    },
    extra || {}
  );
}

function showError(message) {
  const banner = $("error-banner");
  banner.textContent = String(message);
  banner.classList.remove("hidden");
  clearTimeout(showError.timer);
  showError.timer = setTimeout(() => banner.classList.add("hidden"), 6000);
}

async function api(path, options) {
  const opts = Object.assign({ method: "GET" }, options || {});
  opts.headers = identityHeaders(opts.headers);
  const response = await fetch(API + path, opts);
  const text = await response.text();
  let payload = null;
  try {
    payload = text ? JSON.parse(text) : null;
  } catch {
    throw new Error(`接口返回非 JSON（HTTP ${response.status}）：${text.slice(0, 200)}`);
  }
  if (!response.ok || !payload || payload.code !== 0) {
    const msg = payload && (payload.msg || payload.error);
    throw new Error(msg || `请求失败（HTTP ${response.status}）`);
  }
  return payload.data;
}

function setBusy(busy) {
  state.busy = busy;
  $("btn-send").disabled = busy || !state.sessionId;
  $("btn-cancel").disabled = !state.session || state.session.runtime_session_status !== "running";
  $("btn-delete").disabled = busy || !state.sessionId;
  $("btn-approve").disabled = busy;
  $("btn-reject").disabled = busy;
}

function statusClass(status) {
  return ["idle", "running", "waiting_approval", "hibernated", "failed"].includes(status)
    ? status
    : "";
}

function renderSessionHeader() {
  const session = state.session;
  $("session-title").textContent = session ? session.title : "未选择会话";
  const badge = $("session-status");
  const status = session ? session.runtime_session_status : "";
  badge.textContent = status || "-";
  badge.className = "badge " + statusClass(status);
  $("btn-hibernate").disabled = !session || state.busy || !["idle", "failed"].includes(status);
  $("btn-wake").disabled = !session || state.busy || status !== "hibernated";
  $("btn-files").disabled = !session;
  $("btn-cancel").disabled = !session || status !== "running";
  $("btn-delete").disabled = state.busy || !session;
  $("btn-send").disabled = state.busy || !session;
}

function renderSessions() {
  const list = $("session-list");
  list.textContent = "";
  for (const item of state.sessions) {
    const li = document.createElement("li");
    if (item.runtime_session_id === state.sessionId) li.classList.add("active");
    const info = document.createElement("div");
    const title = document.createElement("div");
    title.textContent = item.title;
    const meta = document.createElement("div");
    meta.className = "meta";
    meta.textContent = `${item.runtime_session_status} · ${item.model_config_id}`;
    info.appendChild(title);
    info.appendChild(meta);
    li.appendChild(info);
    li.addEventListener("click", () => selectSession(item.runtime_session_id));
    list.appendChild(li);
  }
}

function renderModels(models) {
  const select = $("model-select");
  select.textContent = "";
  for (const model of models) {
    const option = document.createElement("option");
    option.value = String(model.id);
    option.textContent = model.display_name || model.name || String(model.id);
    select.appendChild(option);
  }
  const known = models.some((model) => String(model.id) === state.modelConfigId);
  if (!known && models.length) {
    state.modelConfigId = String(models[0].id);
  }
  select.value = state.modelConfigId;
}

function renderAttachments() {
  const wrap = $("attachment-chips");
  wrap.textContent = "";
  state.attachments.forEach((item, index) => {
    const chip = document.createElement("span");
    chip.className = "chip";
    chip.textContent = item.file_name;
    const remove = document.createElement("button");
    remove.textContent = "×";
    remove.title = "移除";
    remove.addEventListener("click", () => {
      state.attachments.splice(index, 1);
      renderAttachments();
    });
    chip.appendChild(remove);
    wrap.appendChild(chip);
  });
}

function clearTranscript() {
  $("transcript").textContent = "";
  $("approval-card").classList.add("hidden");
}

function scrollTranscript() {
  const el = $("transcript");
  el.scrollTop = el.scrollHeight;
}

function addUserMessage(text, attachmentNames) {
  const box = document.createElement("div");
  box.className = "msg user";
  const names = attachmentNames && attachmentNames.length
    ? `\n[附件] ${attachmentNames.join(", ")}`
    : "";
  box.textContent = text + names;
  $("transcript").appendChild(box);
  scrollTranscript();
}

function beginAssistantTurn() {
  const box = document.createElement("div");
  box.className = "msg assistant";
  const reasoning = document.createElement("details");
  reasoning.className = "reasoning hidden";
  const summary = document.createElement("summary");
  summary.textContent = "推理过程";
  const reasoningBody = document.createElement("div");
  reasoning.appendChild(summary);
  reasoning.appendChild(reasoningBody);
  const content = document.createElement("div");
  content.className = "content";
  box.appendChild(reasoning);
  box.appendChild(content);
  $("transcript").appendChild(box);
  scrollTranscript();
  return { reasoning, reasoningBody, content };
}

function appendToolCard(entry) {
  const card = document.createElement("div");
  card.className = "tool-card" + (entry.isError ? " error" : "");
  const head = document.createElement("div");
  head.textContent = entry.heading;
  card.appendChild(head);
  if (entry.body) {
    const pre = document.createElement("pre");
    pre.textContent = entry.body;
    card.appendChild(pre);
  }
  $("transcript").appendChild(card);
  scrollTranscript();
}

function addTurnNote(text, failed) {
  const note = document.createElement("div");
  note.className = "turn-note" + (failed ? " failed" : "");
  note.textContent = text;
  $("transcript").appendChild(note);
  scrollTranscript();
}

function formatUsage(usage) {
  if (!usage) return "";
  return `tokens: prompt ${usage.prompt_tokens || 0} / completion ${usage.completion_tokens || 0} / cached ${usage.cached_tokens || 0}`;
}

function handleTurnEvent(turn, evt) {
  if (evt.event === ":") return;
  const data = evt.data || {};
  if (evt.event === "message_delta") {
    if (data.reasoning_delta) {
      turn.reasoning.classList.remove("hidden");
      turn.reasoningBody.textContent += data.reasoning_delta;
    }
    if (data.content_delta) {
      turn.content.textContent += data.content_delta;
    }
    scrollTranscript();
    return;
  }
  if (evt.event === "tool_call") {
    appendToolCard({
      heading: `工具调用 · ${data.tool_name || "?"} (${data.tool_call_id || "-"})`,
      body: data.arguments_json || "",
    });
    return;
  }
  if (evt.event === "tool_result") {
    appendToolCard({
      heading: `工具结果 · ${data.tool_name || "?"}${data.is_error ? " · 失败" : ""}`,
      body: data.output || "",
      isError: Boolean(data.is_error),
    });
    return;
  }
  if (evt.event === "approval_required") {
    $("approval-detail").textContent =
      `工具：${data.tool_name || "?"}\n调用：${data.tool_call_id || "-"}\n风险：${data.risk_reason || "-"}\n参数：${data.arguments_json || "-"}`;
    $("approval-feedback").value = "";
    $("approval-card").classList.remove("hidden");
    addTurnNote("等待人工审批…");
    return;
  }
  if (evt.event === "turn_finished") {
    addTurnNote(`回合结束：${data.turn_status}${formatUsage(data.usage) ? " · " + formatUsage(data.usage) : ""}`, data.turn_status === "failed");
    $("approval-card").classList.add("hidden");
    return;
  }
  if (evt.event === "error") {
    addTurnNote(`运行错误：${data.msg || ""} ${data.error || ""}`.trim(), true);
    $("approval-card").classList.add("hidden");
  }
}

function parseSseFrame(raw) {
  let event = "message";
  const dataLines = [];
  for (const line of raw.split("\n")) {
    if (line.startsWith(":")) {
      return { event: ":", data: null };
    }
    const idx = line.indexOf(":");
    const field = idx < 0 ? line : line.slice(0, idx);
    let value = idx < 0 ? "" : line.slice(idx + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") event = value;
    else if (field === "data") dataLines.push(value);
  }
  if (!dataLines.length) return null;
  try {
    return { event, data: JSON.parse(dataLines.join("\n")) };
  } catch {
    return null;
  }
}

async function streamResponse(response, onEvent) {
  if (!response.body) throw new Error("当前浏览器不支持流式响应");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buffer.indexOf("\n\n")) >= 0) {
      const raw = buffer.slice(0, idx);
      buffer = buffer.slice(idx + 2);
      const evt = parseSseFrame(raw);
      if (evt) onEvent(evt);
    }
  }
}

async function runTurn(path, body) {
  if (!state.sessionId) return;
  setBusy(true);
  const turn = beginAssistantTurn();
  try {
    const response = await fetch(`${API}/sessions/${state.sessionId}/${path}`, {
      method: "POST",
      headers: identityHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify(body),
    });
    if (!response.ok || !String(response.headers.get("content-type") || "").includes("text/event-stream")) {
      const text = await response.text();
      let message = text;
      try {
        const payload = JSON.parse(text);
        message = payload.msg || payload.error || text;
      } catch {
        /* keep raw text */
      }
      throw new Error(message || `请求失败（HTTP ${response.status}）`);
    }
    if (state.session) {
      state.session.runtime_session_status = "running";
      renderSessionHeader();
    }
    await streamResponse(response, (evt) => handleTurnEvent(turn, evt));
  } catch (error) {
    showError(error.message);
    addTurnNote(`请求中断：${error.message}`, true);
  } finally {
    setBusy(false);
    if (state.sessionId) {
      await selectSession(state.sessionId, { keepTranscript: true });
    }
    await loadSessions();
  }
}

async function send() {
  if (state.busy || !state.sessionId) return;
  const prompt = $("prompt").value.trim();
  const attachments = state.attachments.slice();
  if (!prompt && !attachments.length) return;
  const body = {};
  if (prompt) body.prompt = prompt;
  if (attachments.length) {
    body.attachments = attachments.map((item) => ({
      file_name: item.file_name,
      media_type: item.media_type,
      data_base64: item.data_base64,
    }));
  }
  addUserMessage(prompt, attachments.map((item) => item.file_name));
  $("prompt").value = "";
  state.attachments = [];
  renderAttachments();
  $("approval-card").classList.add("hidden");
  await runTurn("chat", body);
}

async function submitApproval(approved) {
  if (state.busy || !state.sessionId) return;
  $("approval-card").classList.add("hidden");
  addTurnNote(approved ? "已批准，继续执行…" : "已拒绝，继续执行…");
  await runTurn("approve", {
    approved,
    feedback: $("approval-feedback").value.trim(),
  });
}

async function loadModels() {
  try {
    const models = await api("/models");
    renderModels(models);
  } catch (error) {
    showError(`加载模型失败：${error.message}`);
  }
}

async function loadSessions() {
  try {
    const data = await api("/sessions");
    state.sessions = data.items || [];
    renderSessions();
  } catch (error) {
    showError(`加载会话失败：${error.message}`);
  }
}

async function createSession() {
  if (!state.modelConfigId) {
    showError("请先选择模型");
    return;
  }
  try {
    const session = await api("/sessions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        title: $("new-title").value || "验证会话",
        model_config_id: state.modelConfigId,
      }),
    });
    state.sessionId = session.runtime_session_id;
    state.session = session;
    clearTranscript();
    renderSessionHeader();
    await loadSessions();
  } catch (error) {
    showError(`创建会话失败：${error.message}`);
  }
}

async function selectSession(runtimeSessionId, options) {
  try {
    const session = await api(`/sessions/${runtimeSessionId}`);
    state.sessionId = runtimeSessionId;
    state.session = session;
    if (!options || !options.keepTranscript) {
      clearTranscript();
    }
    renderSessionHeader();
    renderSessions();
  } catch (error) {
    showError(`加载会话失败：${error.message}`);
  }
}

async function deleteSession() {
  if (!state.sessionId) return;
  if (!window.confirm("确认删除当前会话？")) return;
  try {
    await api(`/sessions/${state.sessionId}`, { method: "DELETE" });
    state.sessionId = null;
    state.session = null;
    clearTranscript();
    $("files-panel").classList.add("hidden");
    renderSessionHeader();
    await loadSessions();
  } catch (error) {
    showError(`删除失败：${error.message}`);
  }
}

async function sessionAction(action) {
  if (!state.sessionId || state.busy) return;
  try {
    const data = await api(`/sessions/${state.sessionId}/${action}`, { method: "POST" });
    if (action === "cancel") addTurnNote(`已取消：${data.cancelled}`);
    await selectSession(state.sessionId, { keepTranscript: true });
    await loadSessions();
  } catch (error) {
    showError(`${action} 失败：${error.message}`);
  }
}

async function toggleFiles() {
  const panel = $("files-panel");
  if (!panel.classList.contains("hidden")) {
    panel.classList.add("hidden");
    return;
  }
  try {
    const data = await api(`/sessions/${state.sessionId}/files`);
    const list = $("file-list");
    list.textContent = "";
    const files = (data && data.files) || [];
    if (!files.length) {
      const li = document.createElement("li");
      li.textContent = "（暂无文件）";
      list.appendChild(li);
    }
    for (const file of files) {
      const path = typeof file === "string" ? file : file.path || file.name || "";
      const li = document.createElement("li");
      li.textContent = path;
      li.addEventListener("click", () => downloadFile(path));
      list.appendChild(li);
    }
    panel.classList.remove("hidden");
  } catch (error) {
    showError(`加载文件失败：${error.message}`);
  }
}

async function downloadFile(path) {
  try {
    const response = await fetch(
      `${API}/sessions/${state.sessionId}/files?path=${encodeURIComponent(path)}&raw=1&download=1`,
      { headers: identityHeaders() }
    );
    if (!response.ok) {
      const text = await response.text();
      throw new Error(text.slice(0, 200) || `HTTP ${response.status}`);
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = path.split("/").pop() || "download";
    anchor.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (error) {
    showError(`下载失败：${error.message}`);
  }
}

function addFiles(fileList) {
  const remaining = MAX_ATTACHMENTS - state.attachments.length;
  const files = Array.from(fileList).slice(0, Math.max(remaining, 0));
  if (!files.length) {
    showError(`每回合最多 ${MAX_ATTACHMENTS} 个附件`);
    return;
  }
  for (const file of files) {
    if (file.size > MAX_ATTACHMENT_BYTES) {
      showError(`${file.name} 超过 10MiB 限制`);
      continue;
    }
    const reader = new FileReader();
    reader.onload = () => {
      const dataUrl = String(reader.result || "");
      const base64 = dataUrl.slice(dataUrl.indexOf(",") + 1);
      state.attachments.push({
        file_name: file.name,
        media_type: file.type || "application/octet-stream",
        data_base64: base64,
      });
      renderAttachments();
    };
    reader.onerror = () => showError(`读取 ${file.name} 失败`);
    reader.readAsDataURL(file);
  }
}

function applyIdentity() {
  state.identity.user = $("identity-user").value.trim() || "dev-user";
  state.identity.tenant = $("identity-tenant").value.trim() || "dev-tenant";
  state.identity.workspace = $("identity-workspace").value.trim() || "dev-workspace";
  state.sessionId = null;
  state.session = null;
  clearTranscript();
  renderSessionHeader();
  loadModels();
  loadSessions();
}

function bindEvents() {
  $("btn-apply-identity").addEventListener("click", applyIdentity);
  $("btn-load-models").addEventListener("click", loadModels);
  $("model-select").addEventListener("change", () => {
    state.modelConfigId = $("model-select").value;
  });
  $("btn-create").addEventListener("click", createSession);
  $("btn-send").addEventListener("click", send);
  $("btn-cancel").addEventListener("click", () => sessionAction("cancel"));
  $("btn-hibernate").addEventListener("click", () => sessionAction("hibernate"));
  $("btn-wake").addEventListener("click", () => sessionAction("wake"));
  $("btn-delete").addEventListener("click", deleteSession);
  $("btn-files").addEventListener("click", toggleFiles);
  $("btn-approve").addEventListener("click", () => submitApproval(true));
  $("btn-reject").addEventListener("click", () => submitApproval(false));
  $("file-input").addEventListener("change", (event) => {
    addFiles(event.target.files || []);
    event.target.value = "";
  });
  $("prompt").addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      send();
    }
  });
}

async function boot() {
  bindEvents();
  renderSessionHeader();
  await loadModels();
  await loadSessions();
}

boot();
