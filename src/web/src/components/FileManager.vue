<script setup>
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import FileActions from './FileActions.vue'
import FileVersions from './FileVersions.vue'
const emit = defineEmits(['edit', 'scan', 'changed', 'remove'])
const query = new URLSearchParams(location.search)
const page = Number(query.get('page'))
const filters = reactive({ search: query.get('q') || '', kind: ['media', 'knowledge_base'].includes(query.get('kind')) ? query.get('kind') : '', health: query.get('health') || '', created_from: query.get('from') || '', created_to: query.get('to') || '', page: Number.isSafeInteger(page) && page > 0 ? page : 1, page_size: 20 })
const result = ref({ items: [], total: 0 })
const busy = ref(false), error = ref(''), selected = ref(null), content = ref(''), comparison = ref(''), diff = ref(''), preview = ref(false)
let sequence = 0
async function request(path, options) {
  const response = await fetch(path, options)
  const payload = await response.json()
  if (!response.ok) throw new Error(typeof payload.detail === 'string' ? payload.detail : '请求失败')
  return payload
}
function remember() {
  const url = new URL(location.href)
  for (const [key, value] of Object.entries({ q: filters.search, kind: filters.kind, health: filters.health, from: filters.created_from, to: filters.created_to, page: filters.page })) {
    if (value) url.searchParams.set(key, value); else url.searchParams.delete(key)
  }
  history.replaceState(null, '', url)
}
async function reload(reset = false) {
  if (reset) filters.page = 1
  const token = ++sequence
  busy.value = true; error.value = ''; remember()
  try {
    const values = Object.fromEntries(Object.entries(filters).filter(([, value]) => value !== null && value !== ''))
    if (filters.created_from) values.created_from = new Date(`${filters.created_from}T00:00:00`).toISOString()
    if (filters.created_to) { const end = new Date(`${filters.created_to}T00:00:00`); end.setDate(end.getDate() + 1); values.created_to = end.toISOString() }
    const data = await request(`/api/files?${new URLSearchParams(values)}`)
    if (token !== sequence) return
    result.value = data
    if (!data.items.length && data.total && filters.page > 1) { filters.page = Math.ceil(data.total / filters.page_size); return reload() }
  } catch (err) { if (token === sequence) error.value = err.message }
  finally { if (token === sequence) busy.value = false }
}
function stamp(value) { return value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '时间未知' }
const labels = { extraction_failed: '解析失败', normal: '正常', active: '正常', processed: '已确认', pending_review: '待复核', unscanned: '待扫描', ready: '正常', healthy: '正常', scan_error: '扫描失败', duplicate: '重复', pending_delete: '待删除', conflict: '冲突', succeeded: '扫描完成' }
function label(value) { return labels[value] || value || '待检查' }
function publishedLabel(row) { return row.published_version_id === row.current.version_id ? '当前版已发布' : row.published_version_id ? '旧版持续生效' : '尚未发布' }
function action(type, item) { if (type === 'approve') approve(item); else emit(type, item) }
async function approve(group) {
  try {
    await ElMessageBox.confirm('确认已经核对当前版与历史版差异，并将此版对下游生效？', '人工确认发布')
    await request(`${base(group, group.current)}/approve`, { method: 'POST' })
    ElMessage.success('已发布'); await reload()
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message) }
}
function base(group, version) { return `/api/files/${group.kind}/${group.document_id}/${version.version_id}` }
async function inspect(group, version) {
  try { selected.value = { group, version }; content.value = (await request(`${base(group, version)}/content`)).content; comparison.value = ''; diff.value = ''; preview.value = true }
  catch (err) { ElMessage.error(err.message) }
}
async function compare(versionId) {
  if (!versionId) { comparison.value = ''; diff.value = ''; return }
  const { group, version } = selected.value
  try { comparison.value = (await request(`${base(group, { version_id: versionId })}/content`)).content; diff.value = (await request(`${base(group, version)}/compare?other_version_id=${encodeURIComponent(versionId)}`)).diff || '正文完全一致' }
  catch (err) { ElMessage.error(err.message) }
}
async function rollback(group, version) {
  try {
    await ElMessageBox.confirm('将从历史内容创建新版本，并重新经过健康检查和发布门禁。继续？', '恢复为新版本')
    const path = group.kind === 'media' ? `/api/docflow/documents/${group.document_id}/rollback` : `/api/documents/${group.document_id}/rollback`
    await request(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(group.kind === 'media' ? { target_version_id: version.version_id } : { version: version.version_number }) })
    ElMessage.success('已恢复为新版本'); await reload(); emit('changed')
  } catch (err) { if (err !== 'cancel' && err !== 'close') ElMessage.error(err.message) }
}
defineExpose({ reload })
onMounted(() => reload())
</script>

<template>
  <section class="file-manager" v-loading="busy">
    <div class="manager-heading"><div><h2>文件与版本</h2><p>按最近录入时间排序 · {{ Intl.DateTimeFormat().resolvedOptions().timeZone }} · {{ result.database || '连接中' }}</p></div><el-button @click="reload()">刷新记录</el-button></div>
    <el-alert v-if="error" :title="error" type="error" show-icon :closable="false"><el-button text @click="reload()">重试</el-button></el-alert>
    <form class="file-filters" @submit.prevent="reload(true)">
      <el-input v-model="filters.search" placeholder="搜索文件名称 / ID" clearable aria-label="搜索文件" />
      <el-select v-model="filters.kind" placeholder="全部类型" clearable aria-label="文件类型"><el-option label="媒体资料" value="media" /><el-option label="知识库文档" value="knowledge_base" /></el-select>
      <el-select v-model="filters.health" placeholder="全部健康状态" clearable aria-label="健康状态"><el-option v-for="value in ['normal','processed','pending_review','unscanned','scan_error','extraction_failed','duplicate']" :key="value" :value="value" :label="label(value)" /></el-select>
      <el-date-picker v-model="filters.created_from" value-format="YYYY-MM-DD" placeholder="起始日期" aria-label="起始日期" /><el-date-picker v-model="filters.created_to" value-format="YYYY-MM-DD" placeholder="截止日期" aria-label="截止日期" />
      <el-button type="primary" native-type="submit">筛选</el-button>
    </form>
    <div class="table-panel file-table"><el-table :data="result.items" row-key="id" empty-text="没有符合条件的文件，可以更改筛选或前往文枢分流录入">
      <el-table-column type="expand"><template #default="{ row }"><FileVersions :group="row" :stamp="stamp" :label="label" @inspect="inspect" @rollback="rollback" /></template></el-table-column>
      <el-table-column label="文件" min-width="280"><template #default="{ row }"><div class="file-title"><span class="type-chip">{{ row.kind === 'media' ? '媒' : '知' }}</span><div><b :title="row.title">{{ row.title }}</b><small>当前 v{{ row.current.version_number }} · {{ row.versions.length }} 个版本 · {{ row.document_id.slice(0, 18) }}</small></div></div></template></el-table-column>
      <el-table-column label="最近录入时间" min-width="190"><template #default="{ row }">{{ stamp(row.created_at) }}</template></el-table-column>
      <el-table-column label="健康 / 发布" min-width="180"><template #default="{ row }"><div class="tag-stack"><el-tag :type="['pending_review','scan_error','conflict','extraction_failed'].includes(row.health) ? 'warning' : 'info'" effect="plain">{{ label(row.health) }}</el-tag><el-tag :type="row.published_version_id ? 'success' : 'info'" effect="plain">{{ publishedLabel(row) }}</el-tag></div></template></el-table-column>
      <el-table-column label="操作" min-width="240"><template #default="{ row }"><FileActions :group="row" @action="action" /></template></el-table-column>
    </el-table></div>
    <div class="mobile-files">
      <el-empty v-if="!result.items.length" description="没有符合条件的文件，可以调整筛选" />
      <article v-for="row in result.items" :key="row.id" class="mobile-file">
        <small>{{ row.kind === 'media' ? '媒体资料' : '知识库文档' }} · 当前 v{{ row.current.version_number }}</small>
        <h3>{{ row.title }}</h3>
        <p>最近录入：{{ stamp(row.created_at) }}</p>
        <div class="mobile-state"><el-tag effect="plain">{{ label(row.health) }}</el-tag><el-tag :type="row.published_version_id ? 'success' : 'info'" effect="plain">{{ publishedLabel(row) }}</el-tag></div>
        <FileActions :group="row" @action="action" />
        <details><summary>查看 {{ row.versions.length }} 个版本与差异</summary><FileVersions :group="row" :stamp="stamp" :label="label" @inspect="inspect" @rollback="rollback" /></details>
      </article>
    </div>
    <div class="table-footer"><span>共 {{ result.total }} 个逻辑文件 · 展开查看历史版本</span><el-pagination v-model:current-page="filters.page" :page-size="filters.page_size" :total="result.total" layout="prev, pager, next" @current-change="reload()" /></div>
    <el-dialog v-model="preview" title="版本正文与差异对照" width="90%"><template v-if="selected"><p>当前查看：v{{ selected.version.version_number }} · {{ selected.version.version_id }}</p><el-select placeholder="选择另一版本对照" clearable @change="compare"><el-option v-for="v in selected.group.versions.filter(v => v.version_id !== selected.version.version_id)" :key="v.version_id" :label="`v${v.version_number} · ${stamp(v.created_at)}`" :value="v.version_id" /></el-select><pre v-if="diff" class="version-diff">{{ diff }}</pre><div class="body-comparison"><pre>{{ content }}</pre><pre v-if="comparison">{{ comparison }}</pre></div></template></el-dialog>
  </section>
</template>

<style scoped>
.manager-heading { display:flex; justify-content:space-between; align-items:center; gap:16px; margin-bottom:22px; }
.manager-heading h2 { margin:0; font-size:22px; }
.manager-heading p { color:#64748b; font-size:13px; margin:7px 0 0; }
.file-filters { display:flex; flex-wrap:wrap; gap:10px; margin-bottom:20px; }
.file-filters .el-input { width:230px; }
.file-filters .el-select { width:160px; }
.file-title { display:flex; align-items:center; gap:12px; padding:12px 0; }
.file-title b { display:block; max-width:420px; white-space:normal; overflow-wrap:anywhere; line-height:1.6; }
.file-title small { display:block; color:#75849a; font-size:12px; }
.type-chip { flex-shrink:0; padding:10px 12px; border-radius:12px; background:#edf2ff; color:#3855b9; font-weight:700; }
.body-comparison { display:flex; gap:16px; margin-top:18px; }
.body-comparison pre { flex:1; min-width:0; white-space:pre-wrap; overflow-wrap:anywhere; max-height:60vh; overflow:auto; padding:20px; background:#f5f7fb; border-radius:12px; line-height:1.7; }
.version-diff{white-space:pre-wrap;background:#f0f5ef;color:#264730;padding:18px;border:1px solid #cfe0ca;border-radius:12px;max-height:36vh;overflow:auto;overflow-wrap:anywhere}
.mobile-files{display:none}.mobile-file{padding:20px;background:white;border:1px solid #e1e8f0;border-radius:14px;margin:14px 0;overflow-wrap:anywhere}.mobile-file small,.mobile-file p{font-size:12px;color:#64748b}.mobile-file h3{font-size:15px;line-height:1.7;margin:10px 0}.mobile-state{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}.mobile-file summary{padding-top:18px;color:#3855b9;cursor:pointer;font-size:13px}
@media(max-width:768px){.file-table{display:none}.mobile-files{display:block}.body-comparison{flex-direction:column}.file-filters>*{width:100%!important}.manager-heading{align-items:flex-start}}
</style>
