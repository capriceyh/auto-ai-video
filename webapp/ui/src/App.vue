<script setup>
// 状态都在这层：素材、分镜、成片、任务。子组件只负责画和发事件。
import { computed, onMounted, onUnmounted, ref } from "vue";
import * as API from "./api.js";
import ChatPanel from "./components/ChatPanel.vue";
import ClipGrid from "./components/ClipGrid.vue";
import HelpDialog from "./components/HelpDialog.vue";
import OutputPanel from "./components/OutputPanel.vue";
import StoryboardBar from "./components/StoryboardBar.vue";

const state = ref({
  clips: [],
  models: [],
  model: "",
  order_custom: false,
  output_exists: false,
  output_size: null,
  output_mtime: null,
  output_duration: null,
  output_width: null,
  output_height: null,
});
const sb = ref(null);
const sel = ref(new Set());
const uptip = ref("");
const toast = ref("");
const helpOpen = ref(false);
const task = ref(null);
const chat = ref(null);

let timer = null;
let toastTimer = null;

const clipFile = ref(null);
const sbFile = ref(null);

const HELP_KEY = "ai-video-agent-help-seen";

const online = computed(() => !!state.value.model);
const caps = computed(() => {
  const hasSb = sb.value && sb.value.exists && !sb.value.error;
  return [
    hasSb ? "分镜已就位" : "分镜未上传",
    state.value.clips.length ? `${state.value.clips.length} 段片段` : "还没有片段",
    state.value.output_exists ? "已有成片" : "还没有成片",
  ].join(" · ");
});
const nextStep = computed(() => {
  const hasSb = sb.value && sb.value.exists && !sb.value.error;
  if (!hasSb) return "下「模板」，照格式改成分镜，再传上来";
  if (!state.value.clips.length) return "把片段传上来，文件名按分镜里的 clip 起";
  if (!state.value.output_exists) return "拖卡片排好顺序，点「合成」出片";
  return "问右边的 agent「还差哪几段没生成」";
});
const outMeta = computed(() => {
  const s = state.value;
  const parts = [
    s.output_size ? s.output_size + " MB" : "",
    s.output_duration ? fmt(s.output_duration) : "",
    s.output_width ? `${s.output_width}×${s.output_height}` : "",
  ].filter(Boolean);
  return parts.join(" · ");
});

function fmt(s) {
  if (s == null) return "";
  return s >= 60 ? `${Math.floor(s / 60)}分${(s % 60).toFixed(0)}秒` : `${s.toFixed(1)}秒`;
}

function show(msg) {
  toast.value = msg;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (toast.value = ""), 4200);
}

async function refresh() {
  try {
    const [d, s] = await Promise.all([
      API.getState(),
      API.getStoryboard().catch(() => null),
    ]);
    state.value = d;
    sb.value = s;
    // 已经删掉的片段要从选中集合里清掉，否则会出现"选中了不存在的段"
    const alive = new Set(d.clips.map((c) => c.name));
    const next = new Set([...sel.value].filter((n) => alive.has(n)));
    if (next.size !== sel.value.size) sel.value = next;
  } catch (e) {
    state.value = { ...state.value, model: "" };
  }
}

// ---------------------------------------------------------------- 选中

function toggle(name) {
  const s = new Set(sel.value);
  s.has(name) ? s.delete(name) : s.add(name);
  sel.value = s;
}
function selectAll() {
  sel.value = new Set(state.value.clips.map((c) => c.name));
}
function clearSel() {
  sel.value = new Set();
}

// ---------------------------------------------------------------- 片段

function pickClips() {
  clipFile.value?.click();
}

async function uploadFiles(files) {
  const list = [...files];
  if (!list.length) return;
  let ok = 0;
  for (let i = 0; i < list.length; i++) {
    const f = list[i];
    uptip.value = `上传 ${i + 1}/${list.length}：${f.name}`;
    try {
      await API.uploadClip(f, (p) => {
        uptip.value = `上传 ${i + 1}/${list.length}：${p}%`;
      });
      ok++;
    } catch (e) {
      show(`「${f.name}」没传上：${e.message}`);
    }
  }
  uptip.value = "";
  if (ok) {
    const hint =
      sb.value?.exists && !sb.value?.error
        ? "（片段名要和分镜里的 clip 对上，对账才认得出来）"
        : "";
    show(`已加入 ${ok} 段，排在列表末尾${hint}`);
  }
  await refresh();
}

async function onClipPicked(e) {
  await uploadFiles(e.target.files);
  e.target.value = "";
}

async function del(name) {
  try {
    await API.delClip(name);
    await refresh();
  } catch (e) {
    show("删除失败：" + e.message);
  }
}

async function move(name, delta) {
  const names = state.value.clips.map((c) => c.name);
  const i = names.indexOf(name);
  const j = i + delta;
  if (i < 0 || j < 0 || j >= names.length) return;
  [names[i], names[j]] = [names[j], names[i]];
  try {
    await API.saveOrder(names);
    await refresh();
  } catch (e) {
    show("排序没保存：" + e.message);
  }
}

async function reorder(from, to) {
  const names = state.value.clips.map((c) => c.name);
  const i = names.indexOf(from);
  const j = names.indexOf(to);
  if (i < 0 || j < 0) return;
  names.splice(j, 0, names.splice(i, 1)[0]);
  try {
    await API.saveOrder(names);
    await refresh();
  } catch (e) {
    show("排序没保存：" + e.message);
  }
}

async function resetOrder() {
  try {
    await API.resetOrder();
    await refresh();
  } catch (e) {
    show("还原失败：" + e.message);
  }
}

// ---------------------------------------------------------------- 渲染

async function poll(tid) {
  while (true) {
    const t = await API.getTask(tid);
    task.value = t;
    if (t.status !== "running") {
      show(t.status === "done" ? "合成完成" : "合成失败：" + (t.error || ""));
      await refresh();
      setTimeout(() => {
        if (task.value === t) task.value = null;
      }, 6000);
      return;
    }
    await new Promise((r) => setTimeout(r, 800));
  }
}

async function renderAll() {
  try {
    const d = await API.render({});
    show("开始合成整片，日志在下方");
    await poll(d.task);
  } catch (e) {
    show("合成失败：" + e.message);
  }
}

async function renderSelected() {
  const only = state.value.clips.map((c) => c.name).filter((n) => sel.value.has(n));
  if (!only.length) return;
  try {
    const d = await API.render({ only });
    show(`开始合成选中的 ${only.length} 段（顺序按卡片排列）`);
    await poll(d.task);
  } catch (e) {
    show("合成失败：" + e.message);
  }
}

// ---------------------------------------------------------------- 分镜

function pickSb() {
  sbFile.value?.click();
}

async function uploadSb(file) {
  if (!file) return;
  try {
    const d = await API.uploadStoryboard(file);
    show(`分镜已换成「${d.episode || file.name}」，共 ${d.shots} 段；旧版存在 build/storyboard_history/`);
    await refresh();
  } catch (e) {
    show("分镜没导入：" + e.message);
  }
}

async function onSbPicked(e) {
  await uploadSb(e.target.files[0]);
  e.target.value = "";
}

function onDropFiles(files) {
  // .json 只可能是分镜，其余当视频片段
  const sbs = files.filter((f) => /\.json$/i.test(f.name));
  const vids = files.filter((f) => !/\.json$/i.test(f.name));
  if (sbs.length) uploadSb(sbs[0]);
  if (vids.length) uploadFiles(vids);
}

// ---------------------------------------------------------------- 生命周期

function onKey(e) {
  if (e.key === "Escape" && helpOpen.value) helpOpen.value = false;
}

onMounted(async () => {
  await refresh();
  chat.value?.greet();
  let seen = true;
  try {
    seen = !!localStorage.getItem(HELP_KEY);
  } catch (_) {}
  if (!seen) {
    helpOpen.value = true;
    try {
      localStorage.setItem(HELP_KEY, "1");
    } catch (_) {}
  }
  document.addEventListener("keydown", onKey);
  timer = setInterval(() => {
    if (!task.value) refresh();
  }, 15000);
});

onUnmounted(() => {
  clearInterval(timer);
  document.removeEventListener("keydown", onKey);
});
</script>

<template>
  <div class="app">
    <header>
      <span class="dot" :class="{ off: !online }"></span>
      <span class="title">AI 短剧流水线</span>
      <span class="spacer"></span>
      <button class="chip" @click="helpOpen = true">使用说明</button>
      <select v-model="state.model" title="对话用的本地模型">
        <option v-if="!state.models.length">无可用模型</option>
        <option v-for="m in state.models" :key="m" :value="m">{{ m }}</option>
      </select>
      <span class="meta">{{ state.output_exists ? `成片 ${state.output_size} MB` : "尚无成片" }}</span>
    </header>

    <main>
      <section>
        <div class="pane-head">
          <h2>片段</h2>
          <span class="count">{{ state.clips.length ? `${state.clips.length} 段` : "" }}</span>
          <span class="uptip">{{ uptip }}</span>
          <span class="spacer"></span>
          <button v-if="state.order_custom" class="chip" @click="resetOrder">按名称排序</button>
          <button class="chip" :disabled="!state.clips.length" @click="renderAll">合成整片</button>
          <button class="chip" @click="pickClips">上传</button>
          <button class="chip" @click="refresh">刷新</button>
        </div>

        <input
          ref="clipFile"
          type="file"
          multiple
          hidden
          accept="video/mp4,video/quicktime,video/x-matroska,video/webm,.mp4,.mov,.mkv,.webm,.m4v,.avi"
          @change="onClipPicked"
        />
        <input ref="sbFile" type="file" hidden accept=".json,application/json" @change="onSbPicked" />

        <StoryboardBar :info="sb" @pick="pickSb" />

        <OutputPanel v-if="state.output_exists" :out="{ meta: outMeta, mtime: state.output_mtime }" />

        <div v-if="sel.size" class="selbar">
          <span>已选 <b>{{ sel.size }}</b> 段</span>
          <span class="spacer"></span>
          <button class="chip" @click="selectAll">全选</button>
          <button class="chip" @click="clearSel">清空</button>
          <button class="chip primary" @click="renderSelected">合成选中</button>
        </div>

        <ClipGrid
          :clips="state.clips"
          :sel="sel"
          @toggle="toggle"
          @del="del"
          @move="move"
          @reorder="reorder"
          @drop-files="onDropFiles"
        />
      </section>

      <ChatPanel ref="chat" :model="state.model" @done="refresh" />
    </main>

    <div v-if="task" class="logbar">
      <div class="hd">
        <span v-if="task.status === 'running'" class="spin"></span>
        <span>{{ task.status === "running" ? "渲染中" : task.status === "done" ? "渲染完成" : "渲染失败" }}</span>
        <span class="spacer"></span>
        <button class="chip" @click="task = null">收起</button>
      </div>
      <pre>{{ (task.log || []).join("\n") }}</pre>
    </div>

    <HelpDialog v-if="helpOpen" :caps="caps" :next="nextStep" @close="helpOpen = false" />

    <div v-if="toast" class="toast">{{ toast }}</div>
  </div>
</template>

<style scoped>
.toast {
  position: fixed; left: 20px; bottom: 20px; z-index: 60; max-width: 60%;
  background: #292D35; color: #fff; font-size: 12px; line-height: 1.6;
  padding: 8px 12px; border-radius: 4px; box-shadow: 0 6px 20px rgba(0, 0, 0, .18);
}
</style>
