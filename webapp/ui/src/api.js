// 后端接口封装。SSE 那段手写解析，因为 EventSource 发不了 POST。

export async function api(path, opt) {
  const r = await fetch(path, opt);
  if (!r.ok) {
    const body = await r.json().catch(() => ({}));
    throw new Error(body.detail || `HTTP ${r.status}`);
  }
  return r.json();
}

export const getState = () => api("/api/state");
export const getStoryboard = () => api("/api/storyboard");
export const getTools = () => api("/api/tools").catch(() => ({ tools: [] }));
export const getTask = (tid) => api(`/api/task/${tid}`);
export const getGaps = () => api("/api/gaps");

export const delClip = (name) =>
  api(`/api/clip/${encodeURIComponent(name)}`, { method: "DELETE" });

export const saveOrder = (order) =>
  api("/api/order", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ order }),
  });

export const resetOrder = () => api("/api/order", { method: "DELETE" });

export const render = (payload) =>
  api("/api/render", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload || {}),
  });

// 视频片段上传：走 XHR 才能拿到进度（fetch 没有上传进度事件）
export function uploadClip(file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/upload?name=" + encodeURIComponent(file.name));
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable && onProgress) {
        onProgress(Math.round((e.loaded / e.total) * 100));
      }
    };
    xhr.onload = () => {
      if (xhr.status >= 200 && xhr.status < 300) return resolve(xhr.responseText);
      let msg = `HTTP ${xhr.status}`;
      try {
        msg = JSON.parse(xhr.responseText).detail || msg;
      } catch (_) {}
      reject(new Error(msg));
    };
    xhr.onerror = () => reject(new Error("网络中断"));
    xhr.send(file);
  });
}

export async function uploadStoryboard(file) {
  const r = await fetch("/api/storyboard?name=" + encodeURIComponent(file.name), {
    method: "POST",
    body: file,
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
  return d;
}

/**
 * 和 agent 对话：POST /api/chat，逐条读 SSE。
 * 每个事件直接回调，界面边收边渲染——这是"能看到它在想什么"的关键。
 */
export async function chatStream({ text, model, history, signal, onEvent }) {
  const r = await fetch("/api/chat", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ text, model, history }),
    signal,
  });
  if (!r.ok) {
    const d = await r.json().catch(() => ({}));
    throw new Error(d.detail || `HTTP ${r.status}`);
  }

  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, i).trim();
      buf = buf.slice(i + 2);
      if (!chunk || chunk.startsWith(":")) continue; // ping 注释行
      if (chunk.startsWith("data: ")) {
        try {
          onEvent(JSON.parse(chunk.slice(6)));
        } catch (_) {
          /* 半包/坏包忽略 */
        }
      }
    }
  }
}
