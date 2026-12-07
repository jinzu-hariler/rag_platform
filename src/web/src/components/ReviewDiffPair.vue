<script setup>
import { computed } from 'vue'
import { reviewDiff } from '../reviewDiff.js'

const props = defineProps({ newText: String, oldText: String, newLabel: String, oldLabel: String })
const diff = computed(() => reviewDiff(props.newText, props.oldText))
const columns = computed(() => [
  { side: 'new', heading: '本次版本', label: props.newLabel, parts: diff.value.new },
  { side: 'old', heading: '对照版本', label: props.oldLabel, parts: diff.value.old },
])
</script>

<template>
  <div v-if="diff.changed" class="diff-legend" aria-label="差异图例"><span class="new">本次内容</span><span class="old">对照内容</span></div>
  <div class="diff-pair">
    <section v-for="column in columns" :key="column.side" :class="column.side">
      <strong>{{ column.heading }}</strong><small>{{ column.label }}</small>
      <p v-if="column.parts.length"><template v-for="(part, index) in column.parts" :key="index"><mark v-if="part.changed">{{ part.text }}</mark><template v-else>{{ part.text }}</template></template></p>
      <p v-else class="empty">暂无引文</p>
    </section>
  </div>
</template>

<style scoped>
.diff-pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 8px; }
.diff-pair section { min-width: 0; padding: 11px 12px; border: 1px solid #dfe7eb; border-top: 3px solid #a22733; border-radius: 4px; background: #fff; }
.diff-pair section.new { border-top-color: #18735c; }
.diff-pair strong, .diff-pair small { display: block; overflow-wrap: anywhere; }
.diff-pair strong { font-size: 12px; }
.diff-pair small { margin-top: 3px; color: #5b6b78; font-size: 11px; }
.diff-pair p { margin: 8px 0 0; color: #344d5b; font-size: 13px; line-height: 1.75; overflow-wrap: anywhere; white-space: pre-wrap; }
.diff-pair p.empty { color: #5b6b78; }
.diff-legend { display: flex; gap: 9px; margin-top: 8px; font-size: 11px; }
.diff-legend span, mark { padding: 1px 4px; border-radius: 3px; border-bottom: 2px solid currentColor; font-weight: 700; }
.diff-legend .new, .new mark { background: #c8f3df; color: #0b5841; }
.diff-legend .old, .old mark { background: #ffe0e3; color: #952333; }
@media (max-width: 680px) { .diff-pair { grid-template-columns: 1fr; } }
</style>
