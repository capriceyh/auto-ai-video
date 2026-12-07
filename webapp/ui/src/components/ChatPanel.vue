<script setup>
// 对话面板：把 agent 的循环过程摊开给人看。
// 这是和"假 agent"最大的区别——每一步调了什么工具、参数是什么、耗时多少、
// 返回了什么摘要，全在消息里逐条出现，而不是只给一个最终回答。
import { nextTick, onMounted, reactive, ref } from "vue";
import { chatStream } from "../api.js";

const props = defineProps({
  model: { type: String, default: "" },
});
const emit = defineEmits(["done"]);

const msgs = ref([]);
const text = ref("");
const running = ref(false);
const box = ref(null);
let ctrl = null;
let greeted = false;

const QUICK = [
  "还差哪几段没生成？",
  "看看片段有没有问题",
  "现在有几段，顺序是什么？",
  "把现有的合成一版",
  "画面对得上分镜吗",
];

function scroll() {
  nextTick(() => {
    if (box.value) box.value.scrollTop = box.value.scrollHeight;
  });
}

function greet() {
  // 两个守卫缺一不可：greeted 防重复调用，msgs.length 防"晚到的欢迎语"
  // 插到用户提问后面（#ask 自动提问比 refresh 先跑完时就会出现）。
  if (greeted || msgs.value.length) return;
  greeted = true;
  push({
    role: "agent",
    steps: [],
    answer:
      "把分镜和片段传上来就能出片。\n" +
      "我是按工具调用的方式工作的：你说目标，我自己决定查什么、做哪一步，过程会显示在下面。\n" +
      "试试「还差哪几段没生成？」或者「把现有的合成一版」。",
    stats: null,
    running: false,
  });
}

function push(m) {
  msgs.value.push(m);
  scroll();
}

function history() {
  // 只回灌"用户说了什么 + 我最后怎么答的"，工具中间过程不进历史：
  // 一是省上下文，二是避免模型把上一轮的旧数据当成本轮事实。
  const out = [];
  for (const m of msgs.value) {
    if (m.role === "user") out.push({ role: "user", content: m.text });
    else if (m.answer) out.push({ role: "assistant", content: m.answer });
  }
  return out.slice(-6);
}

async function ask(q) {
  const t = (q ?? text.value).trim();
  if (!t || running.value) return;
  text.value = "";
  push({ role: "user", text: t });

  // 必须是 reactive 的：后面要靠流式事件不停改它。
  // 如果这里用普通对象、push 进 ref 数组后再改字段，就会绕过代理——
  // 数据变了界面不动，是最难查的那类 bug。
  const cur = reactive({
    role: "agent",
    steps: [],
    answer: "",
    err: "",
    stats: null,
    running: true,
  });
  push(cur);
  running.value = true;
  ctrl = new AbortController();

  try {
    await chatStream({
      text: t,
      model: props.model,
      history: history().slice(0, -1), // 去掉刚推进去的这条
      signal: ctrl.signal,
      onEvent(ev) {
        if (ev.type === "tool_call") {
          cur.steps.push({ kind: "call", name: ev.name, args: ev.args });
        } else if (ev.type === "tool_result") {
          cur.steps.push({
            kind: "res",
            name: ev.name,
            ok: ev.ok,
            summary: ev.summary,
            ms: ev.ms,
          });
        } else if (ev.type === "say") {
          cur.steps.push({ kind: "say", text: ev.text });
        } else if (ev.type === "final") {
          cur.answer = ev.text;
          cur.stats = { steps: ev.steps, seconds: ev.seconds };
        } else if (ev.type === "error") {
          cur.err = ev.text;
        }
        scroll();
      },
    });
  } catch (e) {
    cur.err = e.name === "AbortError" ? "已中断" : e.message;
  } finally {
    cur.running = false;
    running.value = false;
    ctrl = null;
    scroll();
    emit("done");
  }
}

function stop() {
  if (ctrl) ctrl.abort();
}

function onKey(e) {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    ask();
  }
}

function argText(a) {
  if (!a) return "";
  const keep = Object.entries(a).filter(
    ([, v]) => v !== null && v !== "" && v !== false && v !== 0
  );
  if (!keep.length) return "";
  return keep.map(([k, v]) => `${k}=${Array.isArray(v) ? v.join("/") : v}`).join(", ");
}

defineExpose({ greet, ask });

// 支持 #ask=问题 直接开跑：既可以分享一个"一句话直达"的链接，
// 也方便在无头浏览器里验证"流式步骤能不能渲染出来"。
onMounted(() => {
  const m = /^#ask=(.+)$/.exec(location.hash || "");
  if (m) {
    const q = decodeURIComponent(m[1]);
    setTimeout(() => ask(q), 300);
  }
});
</script>

<template>
  <section class="chat">
    <div class="pane-head">
      <h2>对话</h2>
      <span class="count">{{ model }}</span>
      <span class="spacer"></span>
      <span class="count" style="font-size: 11px">工具调用循环 · 只读 + 合成</span>
    </div>

    <div ref="box" class="msgs">
      <div v-for="(m, i) in msgs" :key="i" class="msg" :class="m.role">
        <div class="who">{{ m.role === "user" ? "你" : "助手" }}</div>

        <div v-if="m.role === 'user'" class="bub">{{ m.text }}</div>

        <div v-else class="bub">
          <div v-if="m.steps.length" class="steps">
            <div
              v-for="(s, k) in m.steps"
              :key="k"
              class="step"
              :class="{ call: s.kind === 'call', res: s.kind === 'res', say: s.kind === 'say' }"
            >
              <template v-if="s.kind === 'call'">
                <span class="ic">⚙</span>
                <span class="nm">{{ s.name }}</span>
                <span class="args">{{ argText(s.args) }}</span>
              </template>
              <template v-else-if="s.kind === 'res'">
                <span class="ic" :class="s.ok ? 'ok' : 'no'">{{ s.ok ? "✓" : "✗" }}</span>
                <span>{{ s.summary }}</span>
                <span class="ms">{{ s.ms }}ms</span>
              </template>
              <template v-else>
                <span class="ic">…</span>
                <span>{{ s.text }}</span>
              </template>
            </div>
          </div>

          <div v-if="m.answer" class="answer">{{ m.answer }}</div>
          <div v-if="m.err" style="color: var(--bad); white-space: pre-wrap">{{ m.err }}</div>
          <div v-if="m.running" class="foot-stats"><span class="spin"></span> 进行中…</div>
          <div v-else-if="m.stats" class="foot-stats">
            {{ m.stats.steps }} 步 · {{ m.stats.seconds }}s
          </div>
        </div>
      </div>
    </div>

    <div class="chips">
      <button v-for="q in QUICK" :key="q" class="chip" :disabled="running" @click="ask(q)">
        {{ q }}
      </button>
    </div>

    <div class="composer">
      <input
        v-model="text"
        :disabled="running"
        placeholder="直接说目标，例如：把第三段和第五段单独合一下"
        autocomplete="off"
        @keydown="onKey"
      />
      <button v-if="!running" :disabled="!text.trim()" @click="ask()">发送</button>
      <button v-else class="stop" @click="stop">停止</button>
    </div>
  </section>
</template>
