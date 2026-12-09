<script setup>
import { onMounted, onUnmounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Download, Document, Delete, RefreshLeft } from '@element-plus/icons-vue'
import { apiFetch, apiUrl } from '../api.js'
const props = defineProps({ deleted: Boolean })
const emit = defineEmits(['open', 'changed'])
const query = new URLSearchParams(location.search)
const search = ref(query.get('package_q') || ''), page = ref(Math.max(1, Number(query.get('package_page')) || 1))
const result = ref({ items: [], total: 0 }), busy = ref(false), error = ref('')
const changing = ref('')
const states = { active: '未发现冲突', processed: '已人工确认', pending_review: '待审核 · 不代表已发布' }
let sequence = 0
function remember() {
  const url = new URL(location.href)
  for (const [key, value] of Object.entries({ package_q: search.value, package_page: page.value > 1 ? page.value : '' })) {
    if (value) url.searchParams.set(key, value); else url.searchParams.delete(key)
  }
  history.replaceState(null, '', url)
}
async function reload(reset = false) {
  if (reset === true) page.value = 1
  const token = ++sequence
  busy.value = true; error.value = ''; remember()
  try {
    const response = await apiFetch(`/api/files/media-packages?${new URLSearchParams({ search: search.value, page: page.value, deleted: props.deleted })}`, { cache: 'no-store' })
    const data = await response.json()
    if (!response.ok) throw new Error(data.detail || '媒体包加载失败')
    if (token !== sequence) return
    if (!data.items.length && page.value > 1) { page.value = Math.max(1, Math.ceil(data.total / 15)); return reload() }
    result.value = data
  } catch (err) { if (token === sequence) error.value = err.message }
  finally { if (token === sequence) busy.value = false }
}
function size(bytes) { return bytes == null ? '云端副本' : `${(bytes / 1024).toFixed(1)} KB` }
async function changeDeletion(row, restore = false) {
  if (changing.value) return
  changing.value = row.id
  try {
    await ElMessageBox.confirm(restore ? `恢复“${row.filename}”？只恢复该版本包的管理入口，不新增版本、不改变审核或发布状态。` : `将“${row.filename}”移入媒体包回收站？只删除该版本包的管理入口，原文、其他版本包和已发布的云端副本不受影响；可在回收站恢复，不立即清除包内容或 TOS 对象。`, restore ? '恢复媒体包' : '删除媒体包', { type: 'warning', confirmButtonText: restore ? '确认恢复' : '移入回收站', cancelButtonText: '取消' })
    const response = await apiFetch(`/api/files/media-packages/${encodeURIComponent(row.document_id)}/${encodeURIComponent(row.version_id)}${restore ? '/restore' : ''}`, { method: restore ? 'POST' : 'DELETE' })
    const data = await response.json()
    if (!response.ok) throw new Error(data.detail || '媒体包操作失败')
    await reload(); emit('changed')
    ElMessage.success(restore ? '该版本媒体包已恢复' : '该版本媒体包已移入回收站，原文未删除')
  } catch (err) {
    if (err !== 'cancel' && err !== 'close') { ElMessage.error(err.message || '操作失败'); await reload() }
  } finally { changing.value = '' }
}
function restoreQuery() { const q = new URLSearchParams(location.search); search.value = q.get('package_q') || ''; page.value = Math.max(1, Number(q.get('package_page')) || 1); reload() }
defineExpose({ reload })
onMounted(() => { reload(); addEventListener('popstate', restoreQuery) })
onUnmounted(() => { sequence++; removeEventListener('popstate', restoreQuery) })
</script>

<template>
  <section class="media-package-library">
    <el-alert :title="deleted ? '媒体包回收站' : '媒体包按版本保存，刷新页面不会丢失下载入口'" :description="deleted ? '已删除的包及原文件已移除的历史包集中在这里。单独删除的包可以恢复；原文件或版本已进入清理队列时不能在这里绕过审核恢复。保留副本可下载核对。' : '这里只展示未删除、未进入清理队列的媒体包。待审包可下载核对，不代表已发布；删除只影响当前版本包的管理入口，原文与已发布云端副本保留。'" type="info" show-icon :closable="false" />
    <form class="package-search" @submit.prevent="reload(true)"><el-input v-model="search" clearable placeholder="搜索媒体包或原文名称" aria-label="搜索媒体包" @clear="reload(true)" /><el-button native-type="submit">搜索</el-button><span>{{ result.total }} 个版本包</span><el-button @click="reload()">刷新媒体包</el-button></form>
    <el-alert v-if="error" :title="error" type="error" :closable="false"><el-button text @click="reload()">重试</el-button></el-alert>
    <el-table :data="result.items" v-loading="busy" row-key="id" :empty-text="deleted ? '媒体包回收站为空' : '暂无可用媒体包，已移除的包请在回收站查看'">
      <el-table-column label="媒体包 / 原文" min-width="260"><template #default="{ row }"><div class="package-name"><el-icon><Document /></el-icon><div><b :title="row.filename">{{ row.filename }}</b><small :title="row.source_filename">原文：{{ row.source_filename }}</small><small>{{ row.storage === 'database' ? '数据库' : row.storage === 'tos' ? 'TOS' : '包未生成' }} · {{ row.storage !== 'missing' ? size(row.size_bytes) : '请检查处理记录' }} · {{ new Date(row.created_at).toLocaleString('zh-CN', { hour12: false }) }}</small></div></div></template></el-table-column>
      <el-table-column label="版本" width="80"><template #default="{ row }"><b>v{{ row.version_number }}</b><small class="package-sub">{{ row.is_current ? '最新录入' : '历史版本' }}</small></template></el-table-column>
      <el-table-column :label="deleted ? '移除原因' : '审核状态'" :width="deleted ? 210 : 180"><template #default="{ row }"><template v-if="deleted"><el-tag type="info" effect="plain">{{ row.can_restore ? '媒体包已删除' : '原文件 / 版本已移除' }}</el-tag><small class="package-sub">{{ row.removal_reason }}</small></template><el-tag v-else :type="row.health === 'pending_review' ? 'warning' : 'info'" effect="plain">{{ states[row.health] || row.health }}</el-tag></template></el-table-column>
      <el-table-column label="操作" :width="deleted ? 230 : 275" fixed="right"><template #default="{ row }"><div class="package-actions"><el-button tag="a" :href="apiUrl(row.download_url) || undefined" :disabled="!row.download_url" type="primary" plain size="small"><el-icon><Download /></el-icon>{{ deleted ? '下载留存包' : '下载包' }}</el-button><template v-if="!deleted"><el-button size="small" @click="emit('open', row)">查看版本</el-button><el-button type="danger" plain size="small" :loading="changing === row.id" :disabled="!!changing && changing !== row.id" @click="changeDeletion(row)"><el-icon><Delete /></el-icon>删除</el-button></template><el-button v-else-if="row.can_restore" size="small" :loading="changing === row.id" :disabled="!!changing && changing !== row.id" @click="changeDeletion(row, true)"><el-icon><RefreshLeft /></el-icon>恢复包</el-button></div></template></el-table-column>
    </el-table>
    <footer><span>{{ deleted ? '留存不等于对外可用，不自动恢复原文件或发布' : '单独管理版本包，不连带删除原文或其他版本' }}</span><el-pagination v-model:current-page="page" :total="result.total" :page-size="15" layout="prev, pager, next" @current-change="reload()" /></footer>
  </section>
</template>

<style scoped>
.media-package-library { padding: 0 20px 20px; min-width: 0; }.package-search { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin: 20px 0; }.package-search .el-input { max-width: 330px; }.package-search > span { color: #8594a9; font-size: 12px; margin-right: auto; }.package-name { display: flex; align-items: center; gap: 12px; padding: 8px 0; }.package-name > .el-icon { color: #5d9c8c; font-size: 26px; flex-shrink: 0; }.package-name b { font-size: 13px; color: #3b536d; overflow-wrap: anywhere; line-height: 1.7; }.package-name small, .package-sub { display: block; font-size: 11px; color: #8b9bb0; margin-top: 6px; }.package-actions { display: flex; gap: 8px; align-items: center; white-space: nowrap; }.package-actions .el-button + .el-button { margin-left: 0; }.package-actions .el-icon { margin-right: 4px; }footer { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding-top: 20px; color: #8b9bb0; font-size: 11px; }
@media (max-width: 650px) { .media-package-library { padding: 0 10px 15px; }footer { flex-direction: column; align-items: flex-start; } }
.package-name > div { min-width: 0; }.package-name b, .package-name small[title] { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; }
</style>
