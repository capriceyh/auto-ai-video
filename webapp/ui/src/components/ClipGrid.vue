<script setup>
// 片段网格：拖拽排序用原生 HTML5 DnD，够用且不用引入库。
// 拖拽只改"顺序"，点卡片才改"选中"——两个动作别互相干扰。
import { ref } from "vue";

const props = defineProps({
  clips: { type: Array, default: () => [] },
  sel: { type: Set, default: () => new Set() },
});
const emit = defineEmits(["toggle", "del", "move", "reorder", "drop-files"]);

const dragging = ref("");
const overName = ref("");
const dropZone = ref(false);

function fmt(s) {
  if (s == null) return "";
  return s >= 60 ? `${Math.floor(s / 60)}分${(s % 60).toFixed(0)}秒` : `${s.toFixed(1)}秒`;
}

function onDragStart(e, name) {
  dragging.value = name;
  e.dataTransfer.effectAllowed = "move";
  e.dataTransfer.setData("text/plain", name);
}
function onDragOver(e, name) {
  if (!dragging.value || name === dragging.value) return;
  e.preventDefault();
  overName.value = name;
}
function onDrop(e, name) {
  e.preventDefault();
  if (dragging.value && dragging.value !== name) {
    emit("reorder", dragging.value, name);
  }
  dragging.value = "";
  overName.value = "";
}
function onDragEnd() {
  dragging.value = "";
  overName.value = "";
}

// 拖文件进来上传（视频走片段通道，.json 是分镜，由 App 分流）
function onFileDragOver(e) {
  if ([...e.dataTransfer.types].includes("Files")) {
    e.preventDefault();
    dropZone.value = true;
  }
}
function onFileDrop(e) {
  dropZone.value = false;
  if (!e.dataTransfer.files?.length) return;
  e.preventDefault();
  emit("drop-files", [...e.dataTransfer.files]);
}
</script>

<template>
  <div
    class="clips"
    :class="{ drop: dropZone }"
    @dragover="onFileDragOver"
    @dragleave="dropZone = false"
    @drop="onFileDrop"
  >
    <div v-if="!clips.length" class="empty">
      还没有片段。点右上角「上传」，或把视频文件直接拖进来。<br />
      不确定先做什么，看页头的「使用说明」。
    </div>

    <div v-else class="grid">
      <div
        v-for="(c, i) in clips"
        :key="c.name"
        class="card"
        :class="{ sel: sel.has(c.name), dragging: dragging === c.name, over: overName === c.name }"
        draggable="true"
        @dragstart="onDragStart($event, c.name)"
        @dragover="onDragOver($event, c.name)"
        @drop="onDrop($event, c.name)"
        @dragend="onDragEnd"
        @click="emit('toggle', c.name)"
      >
        <div class="phwrap">
          <img class="ph" :src="`/api/thumb/${encodeURIComponent(c.name)}`" loading="lazy" alt="" />
          <span class="idx">{{ i + 1 }}</span>
          <button class="del" title="删除" @click.stop="emit('del', c.name)">×</button>
          <div class="mv">
            <button title="上移" @click.stop="emit('move', c.name, -1)">↑</button>
            <button title="下移" @click.stop="emit('move', c.name, 1)">↓</button>
          </div>
        </div>
        <div class="body">
          <div class="nm" :title="c.name">{{ c.name }}</div>
          <div class="ft">
            <span>{{ fmt(c.duration) }}</span>
            <span>{{ c.has_audio ? "有声" : "无声" }}</span>
            <span v-if="c.transition" class="tag">{{ c.transition.type }} {{ c.transition.duration }}s</span>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
