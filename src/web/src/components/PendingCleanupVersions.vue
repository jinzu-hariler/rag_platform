<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { apiFetch } from '../api.js'

const emit = defineEmits(['changed'])
const result = ref({ items: [], total: 0 })
const page = ref(1), busy = ref(false), changing = ref(''), error = ref('')
const tableRef = ref(null), selectedRows = ref([]), batchBusy = ref(false)
let sequence = 0

async function request(path, options = {}) {
  const response = await apiFetch(path, { cache: 'no-store', ...options })
  const raw = await response.text(); let payload = null
  try { payload = raw ? JSON.parse(raw) : null } catch { /* show the actual HTTP failure below */ }
  if (!response.ok) throw new Error(payload?.detail || (raw.trim() && raw.trim() !== 'Internal Server Error' ? `HTTP ${response.status}：${raw.trim()}` : `服务器处理失败（HTTP ${response.status}），请查看后端日志`))
  return payload
}
async function reload() {
  tableRef.value?.clearSelection(); selectedRows.value = []
  const token = ++sequence
  busy.value = true; error.value = ''
  try {
    const data = await request(`/api/docflow/records?${new URLSearchParams({ status: 'pending_delete', page: page.value, page_size: 20 })}`)
    if (token !== sequence) return
    if (!data.items.length && page.value > 1) { page.value = Math.max(1, Math.ceil(data.total / 20)); return reload() }
    result.value = data
  } catch (err) { if (token === sequence) error.value = err.message }
  finally { if (token === sequence) busy.value = false }
}
async function remove(row) {
  if (changing.value) return
  changing.value = row.job_id
  try {
    await ElMessageBox.confirm(`提前移除“${row.filename}”的 v${row.version_number}？该版本会进入 15 天保留期，原件不会立即从 TOS 删除。`, '移除待清理版本', { type: 'warning', confirmButtonText: '确认移除', cancelButtonText: '取消' })
    const data = await request('/api/docflow/records/soft-delete', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ job_ids: [row.job_id] }) })
    await reload(); emit('changed')
    if (data.errors?.length) ElMessage.error(data.errors.join('；'))
    else ElMessage.success('该版本已进入保留期')
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message || '移除失败') }
  finally { changing.value = '' }
}
async function removeSelected() {
  if (!selectedRows.value.length || batchBusy.value) return
  const rows = [...selectedRows.value]
  try {
    await ElMessageBox.confirm(`将所选 ${rows.length} 个待清理版本提前移入回收站？每项仍按版本 ID 校验，原件不会立即从 TOS 删除。`, '批量移除待清理版本', { type: 'warning', confirmButtonText: '批量移除', cancelButtonText: '取消' })
    batchBusy.value = true
    const data = await request('/api/docflow/records/soft-delete', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ job_ids: rows.map(row => row.job_id) }) })
    tableRef.value?.clearSelection(); selectedRows.value = []
    await reload(); emit('changed')
    if (data.errors?.length) ElMessage.warning(`批量移除完成，部分记录失败：${data.errors.join('；')}`)
    else ElMessage.success(`已将 ${rows.length} 个版本移入保留期`)
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message || '批量移除失败') }
  finally { batchBusy.value = false }
}
function stamp(value) { return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '待安排' }
defineExpose({ reload })
onMounted(reload)
onUnmounted(() => { sequence++ })
</script>

<template>
  <section class="cleanup-versions">
    <el-alert title="健康检查或旧录入流程安排清理的版本" description="这些记录按版本管理，区别于整份文件删除。待清理保留 3 天，之后软删除并保留原件 15 天；可提前移除，不会立即删除 TOS 原件。" type="info" show-icon :closable="false" />
    <div class="cleanup-toolbar"><span>{{ result.total }} 条待清理版本</span><el-button :loading="busy" @click="reload">刷新</el-button></div>
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false" />
    <div v-if="selectedRows.length" class="cleanup-bulk-actions"><span>已选 {{ selectedRows.length }} 个版本</span><el-button type="danger" plain :loading="batchBusy" @click="removeSelected">批量移入回收站</el-button><el-button text @click="tableRef?.clearSelection()">清除选择</el-button></div>
    <el-table ref="tableRef" v-loading="busy" :data="result.items" row-key="job_id" empty-text="当前没有待清理版本" @selection-change="selectedRows = $event">
      <el-table-column type="selection" width="48" reserve-selection />
      <el-table-column label="文件 / 版本" min-width="280"><template #default="{ row }"><b>{{ row.filename }}</b><small>{{ row.document_id }} · v{{ row.version_number || '?' }}</small></template></el-table-column>
      <el-table-column label="清理原因" min-width="250"><template #default="{ row }">{{ row.record_state_reason || '健康检查安排清理' }}</template></el-table-column>
      <el-table-column label="计划移除时间" min-width="180"><template #default="{ row }">{{ stamp(row.delete_after) }}</template></el-table-column>
      <el-table-column label="操作" width="130"><template #default="{ row }"><el-button link type="danger" :loading="changing === row.job_id" :disabled="!!changing && changing !== row.job_id" @click="remove(row)">立即移除</el-button></template></el-table-column>
    </el-table>
    <el-pagination v-model:current-page="page" :page-size="20" :total="result.total" layout="prev, pager, next" @current-change="reload" />
  </section>
</template>

<style scoped>
.cleanup-versions { padding: 0 20px 20px; }
.cleanup-toolbar { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin: 16px 0; color: #8292a9; font-size: 12px; }
.cleanup-bulk-actions { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; margin: 0 0 14px; color: #687b94; font-size: 12px; }
small { display: block; margin-top: 6px; color: #8c9bb0; overflow-wrap: anywhere; }
.el-pagination { justify-content: flex-end; margin-top: 18px; }
</style>
