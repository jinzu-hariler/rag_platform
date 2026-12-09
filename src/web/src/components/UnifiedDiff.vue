<script setup>
import { computed } from 'vue'

const props = defineProps({ text: { type: String, default: '' } })
const lines = computed(() => props.text.split('\n').map((text, index) => ({
  text: text || ' ',
  key: index,
  kind: text.startsWith('+++ ') || text.startsWith('--- ') ? 'file'
    : text.startsWith('+') ? 'added'
      : text.startsWith('-') ? 'removed'
        : text.startsWith('@@') ? 'hunk' : '',
})))
</script>

<template>
  <div class="unified-diff" role="figure" aria-label="正文行级差异">
    <div v-for="line in lines" :key="line.key" :class="['diff-line', line.kind]">{{ line.text }}</div>
  </div>
</template>

<style scoped>
.unified-diff { max-height: 360px; overflow: auto; border: 1px solid #dfe7eb; border-radius: 4px; background: #f8fafc; padding: 10px 0; color: #435669; font: 12px/1.8 ui-monospace, Consolas, monospace; }
.diff-line { min-height: 1.8em; padding: 0 12px; white-space: pre-wrap; overflow-wrap: anywhere; }
.diff-line.added { border-left: 3px solid #18735c; background: #e3f5eb; color: #124f3d; }
.diff-line.removed { border-left: 3px solid #a22733; background: #fbe8e9; color: #7e2029; }
.diff-line.hunk { background: #eaf0f5; color: #526b87; font-weight: 600; }
.diff-line.file { color: #657b97; font-weight: 600; }
</style>
