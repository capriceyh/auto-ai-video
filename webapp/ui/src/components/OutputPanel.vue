<script setup>
// 成片播放器。v 参数带 mtime，重新合成后 URL 变了才不会被浏览器缓存住。
defineProps({
  out: { type: Object, required: true },
});
</script>

<template>
  <div class="outbox">
    <div class="outcard">
      <div class="outhead">
        <span class="t">成片</span>
        <span class="spacer"></span>
        <span>{{ out.meta }}</span>
        <a :href="`/api/output?dl=1&v=${out.mtime}`" download="final.mp4">下载</a>
      </div>
      <div class="outstage">
        <video
          class="outvid"
          controls
          playsinline
          preload="metadata"
          :poster="`/api/outposter?v=${out.mtime}`"
        >
          <source :src="`/api/output?v=${out.mtime}`" type="video/mp4" />
        </video>
      </div>
    </div>
  </div>
</template>
