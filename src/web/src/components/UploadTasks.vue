<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { apiFetch } from '../api.js'
const items = ref([]), error = ref(''), retrying = ref('')
const labels = { queued: '排队中', running: '处理中', completed: '已完成', failed: '失败，可重试' }
let timer, busy = false
async function load() {
  if (busy) return
  busy = true
  try {
    const response = await apiFetch('/api/docflow/jobs?limit=20')
    if (!response.ok) throw new Error('读取上传任务失败')
    items.value = (await response.json()).items || []
    error.value = ''
  } catch (err) { error.value = err.message }
  finally { busy = false }
}
async function retry(item) {
  retrying.value = item.job_id
  try {
    const response = await apiFetch(`/api/docflow/jobs/${encodeURIComponent(item.job_id)}/retry`, { method: 'POST' })
    const result = await response.json()
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : result.detail?.message || '重试失败')
    await load()
  } catch (err) { error.value = err.message }
  finally { retrying.value = '' }
}
onMounted(() => { load(); timer = window.setInterval(load, 2500) })
onUnmounted(() => window.clearInterval(timer))
</script>

<template>
  <section class="upload-task-list">
    <header><h3>最近上传任务</h3><span>刷新页面后仍可追踪处理结果</span></header>
    <el-alert v-if="error" :title="error" type="error" :closable="false" />
    <el-table :data="items" row-key="job_id" empty-text="暂无上传任务">
      <el-table-column prop="filename" label="文件" min-width="240" show-overflow-tooltip />
      <el-table-column label="状态" width="150"><template #default="{ row }"><el-tag :type="row.status === 'failed' ? 'danger' : row.status === 'completed' ? 'success' : 'info'">{{ row.result?.health_check?.pending_review_count ? '待人工审核' : labels[row.status] || row.status }}</el-tag></template></el-table-column>
      <el-table-column label="进度与结果" min-width="260"><template #default="{ row }"><span>{{ row.error || row.progress?.label || '' }}</span><el-progress v-if="['queued', 'running'].includes(row.status)" :percentage="row.progress?.percent || 0" /></template></el-table-column>
      <el-table-column label="操作" width="110"><template #default="{ row }"><el-button v-if="row.status === 'failed' && row.request" link type="primary" :loading="retrying === row.job_id" @click="retry(row)">重试</el-button></template></el-table-column>
    </el-table>
  </section>
</template>

<style scoped>
.upload-task-list { margin: 24px 0; padding: 20px; border: 1px solid var(--border); border-radius: 12px; background: white; }
header { display: flex; align-items: baseline; gap: 16px; margin-bottom: 12px; }
h3 { margin: 0; } header span { color: #64748b; font-size: 13px; }
</style>
