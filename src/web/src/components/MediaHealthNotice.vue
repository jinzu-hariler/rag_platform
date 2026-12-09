<script setup>
import { onMounted, onUnmounted, ref, computed } from 'vue'
import { apiFetch } from '../api.js'
import UnifiedDiff from './UnifiedDiff.vue'
const props = defineProps({ result: Object })
const emit = defineEmits(['review', 'packages'])
const candidates = ref(props.result.candidates || []), state = ref('pending_review'), error = ref('')
const pending = computed(() => candidates.value.filter(item => item.status === 'pending'))
const conflict = computed(() => pending.value.some(item => item.candidate_type === 'conflict'))
const labels = { conflict: '关键字段冲突', near_duplicate: '疑似重复 / 新版本', supplement: '互补信息', low_confidence: '相似正文待核对' }
let timer, stopped = false
async function reload() {
  try {
    const { document_id: doc, version_id: version } = props.result
    const responses = await Promise.all([apiFetch(`/api/docflow/candidates?${new URLSearchParams({ document_id: doc, version_id: version })}`, { cache: 'no-store' }), apiFetch(`/api/library/media/${encodeURIComponent(doc)}/${encodeURIComponent(version)}`, { cache: 'no-store' })])
    if (responses.some(response => !response.ok)) throw new Error('审核状态暂时无法读取，请刷新重试')
    const [items, manifest] = await Promise.all(responses.map(response => response.json()))
    if (stopped) return
    candidates.value = items.items; state.value = manifest.state; error.value = ''
  } catch (err) { if (!stopped) error.value = err.message }
  finally { if (!stopped) timer = setTimeout(reload, 3000) }
}
onMounted(reload)
onUnmounted(() => { stopped = true; clearTimeout(timer) })
</script>

<template>
  <section class="media-health-notice" aria-label="媒体健康检查结果">
    <el-alert :type="error || pending.length || state === 'pending_review' ? 'warning' : 'info'" :closable="false" show-icon :title="error || (conflict ? '发现媒体内容冲突，尚未审核通过' : pending.length || state === 'pending_review' ? '媒体资料待审核，处理完成不代表冲突检查通过' : '媒体处理完成；发布状态以文件库台账为准')" description="生成媒体包、写入存储与健康审核是不同步骤。相似正文、价格等关键差异需核对后确认；不会自动覆盖旧发布版本。" />
    <article v-for="item in pending" :key="item.candidate_id"><div><el-tag type="warning" effect="plain">{{ labels[item.candidate_type] || item.candidate_type }}</el-tag><b>{{ item.matched_filename }} · v{{ item.matched_version_number }}</b></div><p>{{ item.health_reason || item.reason }}</p><details v-if="item.details?.fulltext?.diff"><summary>查看正文差异</summary><UnifiedDiff :text="item.details.fulltext.diff" /></details><small>{{ ({ queued: '正在进行健康复核', processing: '正在进行健康复核', pending_review: '等待人工审核', failed: '复核失败，不能视为通过' })[item.health_status] || '等待核对' }}</small></article>
    <div class="media-health-actions"><el-button v-if="pending.length" type="warning" plain @click="emit('review')">前往人工审核</el-button><el-button @click="emit('packages')">在文件库管理媒体包</el-button></div>
  </section>
</template>

<style scoped>
.media-health-notice { margin: 18px 0; }.media-health-notice article { background: #fff; border: 1px solid #ecdcc4; border-radius: 9px; padding: 16px 18px; margin-top: 10px; }.media-health-notice article > div { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }.media-health-notice b { font-size: 13px; color: #536780; overflow-wrap: anywhere; }.media-health-notice p { font-size: 12px; line-height: 1.9; color: #6a7e98; }.media-health-notice small { display: block; margin-top: 12px; color: #b4833c; }.media-health-notice summary { cursor: pointer; font-size: 12px; color: #6a7e98; }.media-health-notice pre { max-height: 230px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; font-size: 11px; line-height: 1.8; background: #f8fafc; padding: 12px; }.media-health-actions { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 12px; }.media-health-actions .el-button + .el-button { margin-left: 0; }
</style>
