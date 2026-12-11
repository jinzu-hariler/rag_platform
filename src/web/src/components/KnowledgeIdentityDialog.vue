<script setup>
import { computed, ref } from 'vue'
import UnifiedDiff from './UnifiedDiff.vue'
const opened = ref(false), details = ref(null), selected = ref('')
const candidate = computed(() => details.value?.candidates.find(item => item.document_id === selected.value))
let settle
let choices = Promise.resolve()
let pendingValue = null
function openChoice(payload) {
  pendingValue = null
  details.value = payload
  selected.value = payload.candidates[0]?.document_id || ''
  opened.value = true
  return new Promise(resolve => { settle = resolve })
}
function choose(payload) {
  const result = choices.then(() => openChoice(payload))
  choices = result.catch(() => null)
  return result
}
function finish(value) { pendingValue = value; opened.value = false }
function closed() { const resolve = settle; settle = null; resolve?.(pendingValue); pendingValue = null }
defineExpose({ choose })
</script>

<template>
  <el-dialog :model-value="opened" title="核对文档归属与版本差异" width="min(850px, 94vw)" :close-on-click-modal="false" @update:model-value="opened = $event" @closed="closed">
    <template v-if="details">
      <p v-if="details.filename" class="identity-reasons">本次上传文件 · {{ details.filename }}</p>
      <el-alert title="内容不同，发现可能的修订关系" description="相似不等于同一文档。请核对证据：确认为修订稿才追加版本，否则保留为独立文档。新增版本仍需健康检查，不会自动替换已发布版本。" type="warning" show-icon :closable="false" />
      <el-select v-model="selected" class="identity-selector" aria-label="选择修订归属文档"><el-option v-for="item in details.candidates" :key="item.document_id" :value="item.document_id" :label="`${item.filename} · v${item.version_number}`" /></el-select>
      <template v-if="candidate">
        <p class="identity-reasons">{{ candidate.reasons.join(' · ') }}</p>
        <p v-if="candidate.numeric_difference.length" class="identity-warning">关键数值存在变化：{{ candidate.numeric_difference.join('、') }}。版本归属不代表新值正确。</p>
        <p v-if="candidate.can_append === false" class="identity-warning">正文相似度未达到追加版本的条件。可选择作为独立文档保留。</p>
        <h4>已有 v{{ candidate.version_number }} → 本次上传的正文差异</h4>
        <UnifiedDiff v-if="candidate.diff" :text="candidate.diff" />
        <p v-else class="identity-diff-empty">正文没有检测到行级差异。</p>
      </template>
    </template>
    <template #footer><div class="identity-actions"><el-button @click="finish(null)">{{ details?.filename ? '稍后处理' : '取消' }}</el-button><el-button @click="finish({ independent: true })">作为独立文档</el-button><el-button type="primary" :disabled="!candidate || candidate.can_append === false" @click="finish({ document_id: candidate.document_id, expected_version_id: candidate.version_id })">确认归入此文档的新版本</el-button></div></template>
  </el-dialog>
</template>

<style scoped>
.identity-selector { width: 100%; margin-top: 20px; }.identity-reasons { color: #526b87; font-size: 13px; line-height: 1.8; }.identity-warning { color: #b36a26; font-size: 12px; }h4 { color: #526b87; font-size: 13px; }.identity-diff-empty { padding: 16px; color: #52647c; background: #f7f9fc; border: 1px solid #e2e9f2; border-radius: 4px; }.identity-actions { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; }.identity-actions .el-button { margin: 0; }
</style>
