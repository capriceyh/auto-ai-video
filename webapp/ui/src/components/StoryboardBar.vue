<script setup>
// 分镜条：一行说清"当前生效的是哪份剧本"。
// 它决定对账和画面验收的口径，所以放在片段区顶部而不是藏进设置里。
defineProps({
  info: { type: Object, default: null },
});

const emit = defineEmits(["pick"]);

function stamp(ts) {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
</script>

<template>
  <div class="sbline">
    <span class="t">分镜</span>

    <template v-if="!info || !info.exists">
      <span>未上传 —— 对账和画面验收都靠它，拖 .json 进来也行</span>
    </template>
    <template v-else-if="info.error">
      <span class="bad">{{ info.error }}</span>
    </template>
    <template v-else>
      <span>
        {{ info.episode || "未命名" }} · {{ info.shots }} 段 · 改于 {{ stamp(info.mtime) }}
        <template v-if="info.backups"> · 历史 {{ info.backups }} 版</template>
      </span>
    </template>

    <span class="spacer"></span>
    <a class="chip sm" href="/api/storyboard/template" download>模板</a>
    <button class="chip sm" @click="emit('pick')">
      {{ info && info.exists && !info.error ? "换一份" : "上传分镜" }}
    </button>
  </div>
</template>
