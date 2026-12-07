<script setup>
// 说明窗口。内容是"当前状态 + 下一步"，所以它是引导，不是死文档。
const props = defineProps({
  caps: { type: String, default: "" },
  next: { type: String, default: "" },
});
const emit = defineEmits(["close"]);
</script>

<template>
  <div class="help" @click.self="emit('close')">
    <div class="helpbox" role="dialog" aria-modal="true">
      <div class="helphead">
        <span class="t">这个页面怎么用</span>
        <span class="spacer"></span>
        <button class="x" aria-label="关闭" @click="emit('close')">×</button>
      </div>

      <div class="helpbody">
        <div class="helpstate">
          <div class="now">当前：{{ caps }}</div>
          <div class="next">下一步：<b>{{ next }}</b></div>
        </div>

        <h4>一句话</h4>
        左边管素材和成片，右边是一个会自己调工具的 agent。分镜和片段都由你自己提供，这就是全部输入。

        <h4>1 · 分镜 —— 决定要拍什么</h4>
        <ul>
          <li>点「模板」下载，照它填：<span class="k">id</span> 段号、<span class="k">sec</span> 秒数、
            <span class="k">action</span> 画面动作、<span class="k">clip</span> 对应文件名。</li>
          <li><b>action 必填</b>——画面验收靠它判断"生成的对不对"。</li>
          <li>点「上传分镜」，或直接把 <span class="k">.json</span> 拖进左边。</li>
          <li>格式不对会被挡回去，当前那份不动；旧版自动存进
            <span class="k">build/storyboard_history/</span>。</li>
        </ul>

        <h4>2 · 片段 —— 真正入画的素材</h4>
        <ul>
          <li>「上传」或直接拖视频进来，随时能删。文件名要和分镜里的 <span class="k">clip</span>
            对上（如 <span class="k">s01.mp4</span>），对账才认得出来。</li>
          <li>排序：拖卡片，或用卡片上的 ↑ ↓。调过之后会多出「按名称排序」，一键还原。</li>
          <li>只想合几段：点卡片多选 →「合成选中」。<b>勾选只决定哪些段，不改顺序</b>。</li>
        </ul>

        <h4>3 · 成片</h4>
        合成完直接出现在左侧顶部，能拖进度条、能下载；重新合成会自己换掉旧的。

        <h4>4 · 对话（重点）</h4>
        <ul>
          <li>右边不是"关键词匹配"，是一个工具调用循环：它会自己决定查什么、做哪一步，
            你能看到每一次调用的名字、参数和耗时。</li>
          <li>能说的例子：<span class="k">还差哪几段</span>、<span class="k">看看片段有没有问题</span>、
            <span class="k">把现有的合成一版</span>、<span class="k">第三段和第五段单独合一下</span>。</li>
          <li>权限：<b>只读 + 合成</b>。删片段、改分镜、调顺序它都不会做，只会告诉你怎么在界面上操作。</li>
        </ul>

        <h4>5 · 命令行也能用</h4>
        <ul>
          <li><span class="k">python -m agent.cli</span> 进交互；加 <span class="k">-q "问题"</span> 跑一次性任务。</li>
          <li>同一套 <span class="k">agent/</span> 内核，网页只是把它的步骤可视化。</li>
        </ul>
      </div>

      <div class="helpfoot">
        <span class="tip">Esc 也能关</span>
        <span class="spacer"></span>
        <button class="chip primary" @click="emit('close')">知道了</button>
      </div>
    </div>
  </div>
</template>
